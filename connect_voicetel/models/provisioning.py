# -*- coding: utf-8 -*-
"""VoiceTel numbers and messaging registration, as a registry adapter.

Another module finds this model by its registry name and calls it with
JSON-able arguments. Every carrier method returns one result dict and makes
at most the one HTTP request it names. Nothing here imports another module
or writes its records.
"""
import logging
import re

from odoo import api, models
from odoo.exceptions import UserError
from voiceml.exceptions import ApiError

from ..rest_client import RestClient, VoiceTelRestError

logger = logging.getLogger(__name__)

# Route 6 puts the DID on the VoiceML listing, which is where land finds it.
ORDER_ROUTE = 6
MAX_ORDER_NUMBERS = 100
CAMPAIGN_IDS_PER_GET = 100
FIRST_EXTENSION = 100
MAX_EXTENSION = 9999

RE_E164 = re.compile(r'^\+1([2-9][0-9]{2}[2-9][0-9]{6})$')
RE_TEN = re.compile(r'^[2-9][0-9]{2}[2-9][0-9]{6}$')
RE_BRAND_ID = re.compile(r'^B[A-Za-z0-9]+$')
RE_CAMPAIGN_ID = re.compile(r'^[A-Z0-9]+$')
RE_USE_CASE = re.compile(r'^[A-Za-z0-9_]+$')
RE_REQUEST_KEY = re.compile(r'^[A-Za-z0-9_-]{1,128}$')

CAMPAIGN_STATES = {
    'CAMPAIGN_DCA_COMPLETE': 'approved',
    'CAMPAIGN_DCA_COMPLETE_NO_NUMBERS_ASSIGNED': 'approved',
    'PENDING_DCA': 'in_review',
    'DCA_REJECTED': 'rejected',
    'CAMPAIGN_EXPIRED': 'expired',
    'CAMPAIGN_DEACTIVATED': 'deactivated',
}
CAMPAIGN_FINAL = ('approved', 'rejected', 'expired', 'deactivated')
BAD_CARRIER_STATUSES = ('SUSPENDED', 'TERMINATED')
BRAND_STATES = {
    'VERIFIED': 'verified',
    'VETTED_VERIFIED': 'vetted_verified',
    'UNVERIFIED': 'unverified',
    'SELF_DECLARED': 'submitted',
}
BRAND_FINAL = ('verified', 'vetted_verified', 'unverified', 'deleted')
ATTACH_PENDING_STATES = ('queued', 'hosting', 'assigning', 'routing')

BRAND_FIELDS = (
    'entityType', 'displayName', 'companyName', 'ein', 'phone', 'street', 'city',
    'state', 'postalCode', 'country', 'email', 'website', 'vertical', 'stockSymbol',
    'stockExchange', 'brandRelationship', 'einIssuingCountry', 'altBusinessId',
    'altBusinessIdType', 'firstName', 'lastName', 'mobilePhone', 'businessContactEmail')
CAMPAIGN_FIELDS = (
    'brandId', 'usecase', 'subUsecases', 'resellerId', 'description', 'messageFlow',
    'sample1', 'sample2', 'sample3', 'sample4', 'sample5', 'helpMessage', 'helpKeywords',
    'optinMessage', 'optinKeywords', 'optoutMessage', 'optoutKeywords',
    'subscriberOptin', 'subscriberOptout', 'subscriberHelp', 'embeddedLink',
    'embeddedPhone', 'numberPool', 'ageGated', 'directLending', 'affiliateMarketing',
    'privacyPolicyLink', 'termsAndConditionsLink', 'autoRenewal')
CAMPAIGN_REQUIRED = ('brandId', 'usecase', 'resellerId', 'description', 'messageFlow')

EXECUTE_ACTIONS = (
    'order', 'release', 'brand_submit', 'brand_register', 'campaign_submit',
    'campaign_register', 'attach', 'detach')


def _result(ok, state, **values):
    result = {
        'ok': ok, 'state': state, 'carrier_ref': None, 'carrier_status': None,
        'price': None, 'currency': None, 'price_stated_by': 'unknown', 'detail': '',
        'data': {}, 'error_code': None, 'retryable': False, 'final': True,
    }
    result.update(values)
    return result


def _failure(code, detail, retryable=False, **values):
    return _result(False, 'failed', error_code=code, detail=detail, retryable=retryable, **values)


def _money(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ten(e164):
    """The ten digits VoiceTel paths carry, from +1NXXNXXXXXX or the digits alone."""
    value = (e164 or '').strip()
    match = RE_E164.match(value)
    if match:
        return match.group(1)
    return value if RE_TEN.match(value) else None


def _e164(ten):
    return '+1' + ten


def _digits(value):
    return re.sub(r'\D', '', value or '')


def _tn_mask(area_code):
    """The tnMask for a search by area code: VoiceTel takes a digit prefix."""
    digits = _digits(area_code)
    if len(digits) == 4 and digits.startswith('1'):
        digits = digits[1:]
    return digits if re.fullmatch(r'[2-9][0-9]{2}', digits) else None


def _error_detail(exc):
    if exc.http_status == 401 or exc.code == 'no_key':
        return 'VoiceTel did not accept the numbers and messaging key. Check it in Settings.'
    if exc.http_status == 402:
        return 'The VoiceTel balance is too low for this order. Nothing was charged.'
    if exc.http_status == 403:
        return 'The VoiceTel account is not allowed to do this.'
    return (exc.message or 'VoiceTel refused the request.')[:300]


def _from_error(exc, may_have_taken_effect=False):
    """The failure result for a refused request.

    ``may_have_taken_effect`` is set by execute: there a missing answer, a
    redirect or a 5xx leaves the outcome unknown, and the raw code stays in data.
    """
    data = {'http_status': exc.http_status, 'carrier_code': exc.code}
    if may_have_taken_effect and exc.outcome_unknown:
        return _failure('outcome_unknown', 'VoiceTel did not confirm the request, so the outcome '
                        'is not known. Check the account before trying again.', data=data)
    return _failure(exc.code, _error_detail(exc), retryable=exc.nothing_changed, data=data)


class VoiceTelProvisioning(models.AbstractModel):
    _name = 'connect.voicetel.provisioning'
    _description = 'VoiceTel Numbers and Messaging Registration'

    # -- plumbing ---------------------------------------------------------

    @api.model
    def _client(self):
        settings = self.env['connect.settings'].sudo()
        return RestClient(
            settings._voicetel_numbers_host(), settings.get_param('voicetel_rest_api_key'),
            allow_custom_host=settings._voicetel_custom_host_allowed())

    @api.model
    def _key_saved(self):
        return bool(self.env['connect.settings'].sudo().get_param('voicetel_rest_api_key'))

    # -- capabilities, search, quote --------------------------------------

    @api.model
    @api.private
    def capabilities(self, company_id):
        ready = self._key_saved()
        return {
            'search': True, 'preview': True, 'order': True, 'release': True,
            'brand': True, 'campaign': True, 'attach': True, 'status': True,
            'extension': True, 'manual': False,
            'idempotent_actions': ['order', 'attach'],
            'ready': ready,
            'not_ready_reason': None if ready else
            'Save the VoiceTel numbers and messaging key in Settings.',
            'notes': 'SMS enable is not offered. The VoiceML text route set on each number '
                     'stays the one inbound route.',
        }

    @api.model
    @api.private
    def search(self, company_id, area_code, quantity=10):
        mask = _tn_mask(area_code)
        if not mask:
            return _failure('invalid_area_code', 'Enter a three digit area code, such as 312.')
        quantity = max(1, min(int(quantity or 10), 1000))
        try:
            _status, data = self._client().request(
                'GET', '/v2.2/inventory', params={'tnMask': mask, 'quantity': quantity})
        except VoiceTelRestError as exc:
            return _from_error(exc)
        numbers = []
        for row in (data or {}).get('numbers') or []:
            ten = _ten(str(row.get('number') or ''))
            if ten:
                numbers.append({
                    'e164': _e164(ten), 'city': row.get('city') or '',
                    'region': row.get('province') or '', 'rate_center': row.get('rateCenter') or ''})
        return _result(
            True, 'done', carrier_status='searched', data={'numbers': numbers},
            detail='VoiceTel lists {} number(s) for area code {}.'.format(len(numbers), mask))

    @api.model
    @api.private
    def quote(self, company_id, action, payload):
        payload = payload or {}
        if action == 'campaign_submit':
            return self._quote_campaign(payload)
        if action == 'order':
            if not self._order_numbers(payload) or not self._order_route_ok(payload):
                return _failure('invalid_numbers', 'Choose between one and {} VoiceTel numbers.'.format(
                    MAX_ORDER_NUMBERS))
            return _result(True, 'draft', detail='VoiceTel charges the account balance for each '
                           'number. The amount is stated only after the order.')
        if action in EXECUTE_ACTIONS:
            return _result(True, 'draft', detail='VoiceTel states no price for this step.')
        return _failure('unsupported_action', 'VoiceTel does not offer this step.')

    def _quote_campaign(self, payload):
        missing = [name for name in CAMPAIGN_REQUIRED if not payload.get(name)]
        if missing:
            return _failure('missing_fields', 'The campaign needs: {}.'.format(', '.join(missing)))
        brand_id, use_case = str(payload['brandId']), str(payload['usecase'])
        if not (RE_BRAND_ID.match(brand_id) and RE_USE_CASE.match(use_case)):
            return _failure('invalid_reference', 'The brand id or use case is not valid.')
        try:
            _status, data = self._client().request(
                'GET', '/v2/csp/campaignBuilder/brand/{}/usecase/{}'.format(brand_id, use_case))
        except VoiceTelRestError as exc:
            return _from_error(exc)
        data = data or {}
        fees = [(period, _money(data.get(name))) for name, period in (
            ('monthlyFee', 'month'), ('quarterlyFee', 'quarter'), ('annualFee', 'year'))]
        charged = [(period, fee) for period, fee in fees if fee]
        period, price = max(charged, key=lambda item: item[1]) if charged else ('month', 0.0)
        unqualified = sorted(
            meta.get('mno') or key for key, meta in (data.get('mnoMetadata') or {}).items()
            if isinstance(meta, dict) and meta.get('qualify') is False)
        detail = ('VoiceTel states a campaign fee of {:.2f} per {}.'.format(price, period)
                  if price else 'VoiceTel states no fee for this use case.')
        if unqualified:
            detail += ' The brand does not qualify with: {}.'.format(', '.join(unqualified))
        return _result(
            True, 'draft', price=price, currency='USD', price_stated_by='carrier', detail=detail,
            data={'monthlyFee': data.get('monthlyFee'), 'quarterlyFee': data.get('quarterlyFee'),
                  'annualFee': data.get('annualFee'), 'minSubUsecases': data.get('minSubUsecases'),
                  'maxSubUsecases': data.get('maxSubUsecases'), 'not_qualified': unqualified})

    # -- execute ----------------------------------------------------------

    @api.model
    @api.private
    def execute(self, company_id, action, payload, request_key):
        if action not in EXECUTE_ACTIONS:
            return _failure('unsupported_action', 'VoiceTel does not offer this step.')
        if not RE_REQUEST_KEY.match(request_key or ''):
            return _failure('invalid_request_key', 'The request has no usable key.')
        try:
            return getattr(self, '_execute_' + action)(payload or {}, request_key[:64])
        except VoiceTelRestError as exc:
            return _from_error(exc, may_have_taken_effect=True)

    def _send(self, method, path, key, params=None, body=None, safe_502=False):
        return self._client().request(
            method, path, params=params, body=body, headers={'Idempotency-Key': key},
            safe_502=safe_502)

    @api.model
    def _order_numbers(self, payload):
        numbers = payload.get('numbers')
        if not isinstance(numbers, list) or not 0 < len(numbers) <= MAX_ORDER_NUMBERS:
            return []
        tens = [_ten(str(number)) for number in numbers]
        return tens if all(tens) else []

    @api.model
    def _order_route_ok(self, payload):
        return (payload.get('route') or 'voiceml') == 'voiceml'

    def _execute_order(self, payload, key):
        tens = self._order_numbers(payload)
        if not tens or not self._order_route_ok(payload):
            return _failure('invalid_numbers', 'Choose between one and {} VoiceTel numbers.'.format(
                MAX_ORDER_NUMBERS))
        _status, data = self._send(
            'POST', '/v2.2/orders', key,
            body={'numbers': [{'number': ten, 'route': ORDER_ROUTE} for ten in tens]}, safe_502=True)
        data = data or {}
        ordered = [_e164(ten) for ten in (
            _ten(str(item.get('number') if isinstance(item, dict) else item))
            for item in data.get('numbersOrdered') or []) if ten]
        failed = [{'e164': row.get('number'), 'reason': row.get('reason')}
                  for row in data.get('failed') or [] if isinstance(row, dict)]
        values = {
            'carrier_ref': str(data['orderId']) if data.get('orderId') is not None else None,
            'carrier_status': 'ordered', 'currency': 'USD', 'price_stated_by': 'carrier',
            'price': _money(data.get('amountCharged')),
            'data': {'order_id': data.get('orderId'), 'numbers_ordered': ordered, 'failed': failed},
        }
        if failed or not ordered:
            reasons = '; '.join('{}: {}'.format(row['e164'], row['reason']) for row in failed)
            return _failure(
                'partial_failure' if ordered else 'order_failed',
                'VoiceTel did not order every number. {}'.format(reasons).strip(), **values)
        return _result(True, 'done', detail='VoiceTel ordered {} number(s).'.format(len(ordered)),
                       **values)

    def _execute_release(self, payload, key):
        ten = _ten(payload.get('e164'))
        if not ten:
            return _failure('invalid_number', 'The number to release is not valid.')
        self._send('POST', '/v2.2/numbers/{}/release'.format(ten), key)
        return _result(True, 'done', carrier_ref=_e164(ten), carrier_status='released',
                       detail='VoiceTel released the number. It cannot be assigned again.')

    def _execute_brand_submit(self, payload, key):
        body = {name: payload[name] for name in BRAND_FIELDS if payload.get(name) not in (None, '')}
        body.setdefault('brandRelationship', 'BASIC_ACCOUNT')
        missing = [name for name in ('entityType', 'displayName', 'phone', 'country', 'email')
                   if not body.get(name)]
        if missing:
            return _failure('missing_fields', 'The brand needs: {}.'.format(', '.join(missing)))
        _status, data = self._send('POST', '/v2/csp/brand/nonBlocking', key, body=body)
        data = data or {}
        if not data.get('brandId'):
            return _failure('no_brand_id', 'VoiceTel did not return a brand id.')
        return _result(
            True, 'submitted', carrier_ref=data['brandId'],
            carrier_status=data.get('identityStatus') or data.get('status'), final=False,
            detail='VoiceTel took the brand. Vetting follows and can take days.',
            data={'brand_id': data['brandId'], 'identity_status': data.get('identityStatus')})

    def _execute_brand_register(self, payload, key):
        brand_id, name = str(payload.get('brand_id') or ''), payload.get('name')
        if not RE_BRAND_ID.match(brand_id) or not name:
            return _failure('invalid_reference', 'The brand id or name is not valid.')
        _status, data = self._send(
            'POST', '/v2.2/messaging/brands', key,
            body={'messagingBrandName': name, 'messagingBrandId': brand_id})
        result = (data or {}).get('result') or data or {}
        if str(result.get('statusCode', '200')) != '200':
            return _failure('brand_not_registered', 'VoiceTel did not register the brand: {}'.format(
                result.get('status') or result.get('statusCode')))
        return _result(True, 'done', carrier_ref=brand_id, carrier_status=result.get('status'),
                       detail='VoiceTel registered the brand on its network.')

    def _execute_campaign_submit(self, payload, key):
        body = {name: payload[name] for name in CAMPAIGN_FIELDS if payload.get(name) not in (None, '')}
        missing = [name for name in CAMPAIGN_REQUIRED if not body.get(name)]
        if missing:
            return _failure('missing_fields', 'The campaign needs: {}.'.format(', '.join(missing)))
        _status, data = self._send('POST', '/v2/csp/campaignBuilder', key, body=body)
        data = data or {}
        if not data.get('campaignId'):
            return _failure('no_campaign_id', 'VoiceTel did not return a campaign id.')
        return _result(
            True, 'in_review', carrier_ref=data['campaignId'], carrier_status='submitted',
            final=False, detail='VoiceTel took the campaign. Carrier review follows and can take days.',
            data={'campaign_id': data['campaignId']})

    def _execute_campaign_register(self, payload, key):
        campaign_id, brand_id = str(payload.get('campaign_id') or ''), str(payload.get('brand_id') or '')
        if not (RE_CAMPAIGN_ID.match(campaign_id) and RE_BRAND_ID.match(brand_id)):
            return _failure('invalid_reference', 'The campaign id or brand id is not valid.')
        _status, data = self._send(
            'POST', '/v2.2/messaging/campaigns', key,
            body={'externalCampaignId': campaign_id,
                  'campaignDescription': payload.get('description') or '',
                  'messagingBrandId': brand_id})
        result = (data or {}).get('result') or data or {}
        if str(result.get('statusCode', '200')) != '200':
            return _failure('campaign_not_registered', 'VoiceTel did not register the campaign: {}'.format(
                result.get('status') or result.get('statusCode')))
        return _result(True, 'in_review', carrier_ref=campaign_id, carrier_status=result.get('status'),
                       final=False, detail='VoiceTel took the campaign. Carrier review follows.')

    def _execute_attach(self, payload, key):
        ten, campaign_id = _ten(payload.get('e164')), str(payload.get('campaign_id') or '')
        if not ten or not RE_CAMPAIGN_ID.match(campaign_id):
            return _failure('invalid_reference', 'The number or campaign id is not valid.')
        status, data = self._send(
            'PUT', '/v2.2/numbers/{}/messaging-campaign'.format(ten), key,
            body={'campaignId': campaign_id})
        data = data or {}
        state = data.get('status')
        values = {
            'carrier_ref': _e164(ten), 'carrier_status': state,
            'data': {'order_id': data.get('orderId'), 'network': data.get('network'),
                     'upstream_cnp_id': data.get('upstreamCnpId'), 'warning': data.get('warning')},
        }
        if status == 202 or state == 'pending':
            return _result(True, 'waiting', final=False, detail='VoiceTel will attach the number '
                           'once the campaign is approved.', **values)
        if state in ('enabled', 'already'):
            return _result(True, 'done', detail=data.get('warning') or 'The number is attached '
                           'to the campaign.', **values)
        return _failure('unexpected_status', 'VoiceTel answered with an unexpected attach status.', **values)

    def _execute_detach(self, payload, key):
        ten, campaign_id = _ten(payload.get('e164')), str(payload.get('campaign_id') or '')
        if not ten or not RE_CAMPAIGN_ID.match(campaign_id):
            return _failure('invalid_reference', 'The number or campaign id is not valid.')
        _status, data = self._send(
            'DELETE', '/v2.2/numbers/{}/messaging-campaign'.format(ten), key,
            params={'campaignId': campaign_id})
        if (data or {}).get('unassigned') is False:
            return _failure('not_detached', 'VoiceTel did not detach the number.')
        return _result(True, 'done', carrier_ref=_e164(ten), carrier_status='unassigned',
                       detail='The number is detached from the campaign.')

    # -- status -----------------------------------------------------------

    @api.model
    @api.private
    def status(self, company_id, action, carrier_ref):
        try:
            if action == 'brand_submit':
                return self._brand_status(carrier_ref)
            if action == 'attach':
                return self._attach_status(carrier_ref)
        except VoiceTelRestError as exc:
            return _from_error(exc)
        if action in ('campaign_submit', 'campaign_register'):
            return self.status_many(company_id, action, [carrier_ref]).get(carrier_ref)
        return _failure('no_status_endpoint', 'VoiceTel has no status check for this step.')

    def _brand_status(self, brand_id):
        if not RE_BRAND_ID.match(str(brand_id or '')):
            return _failure('invalid_reference', 'The brand id is not valid.')
        _status, data = self._client().request('GET', '/v2/csp/brand/{}'.format(brand_id))
        data = data or {}
        identity = data.get('identityStatus')
        state = 'deleted' if data.get('status') == 'DELETED' else BRAND_STATES.get(identity)
        if not state:
            return _failure('unknown_status', 'VoiceTel returned a brand status this module does '
                            'not know: {}.'.format(identity), carrier_status=identity, final=False)
        details = {
            'verified': 'The brand is verified.',
            'vetted_verified': 'The brand is verified and vetted.',
            'unverified': 'The brand is not verified. Complete identity verification with VoiceTel.',
            'submitted': 'The brand is self declared and waits for vetting.',
            'deleted': 'The brand was deleted at VoiceTel.',
        }
        return _result(True, state, carrier_ref=brand_id, carrier_status=identity,
                       final=state in BRAND_FINAL, detail=details[state],
                       data={'identity_status': identity, 'vetting_score': data.get('evpVettingScore')})

    def _attach_status(self, e164):
        ten = _ten(e164)
        if not ten:
            return _failure('invalid_reference', 'The number is not valid.')
        _status, data = self._client().request('GET', '/v2.2/numbers/{}/messaging'.format(ten))
        data = data or {}
        pending = data.get('pending') or {}
        campaign = data.get('campaign') or {}
        values = {'carrier_ref': _e164(ten), 'data': {'campaign_id': campaign.get('id'),
                                                       'network': data.get('network')}}
        if pending.get('state') in ATTACH_PENDING_STATES:
            return _result(True, 'waiting', carrier_status=pending['state'], final=False,
                           detail='VoiceTel is attaching the number.', **values)
        if pending.get('state') == 'failed':
            return _failure('attach_failed', pending.get('message') or 'VoiceTel could not attach '
                            'the number.', carrier_status='failed', **values)
        if campaign.get('id'):
            return _result(True, 'done', carrier_status=campaign.get('status'),
                           detail='The number is attached to the campaign.', **values)
        return _failure('not_attached', 'The number is not attached to a campaign.', **values)

    @api.model
    @api.private
    def status_many(self, company_id, action, carrier_refs):
        refs = list(dict.fromkeys(carrier_refs or []))
        if action not in ('campaign_submit', 'campaign_register'):
            return {ref: _failure('no_status_endpoint', 'VoiceTel has no status check for this step.')
                    for ref in refs}
        results = {ref: _failure('invalid_reference', 'The campaign id is not valid.')
                   for ref in refs if not RE_CAMPAIGN_ID.match(str(ref))}
        valid = [ref for ref in refs if ref not in results]
        for start in range(0, len(valid), CAMPAIGN_IDS_PER_GET):
            chunk = valid[start:start + CAMPAIGN_IDS_PER_GET]
            try:
                _status, data = self._client().request(
                    'GET', '/v2.2/messaging/campaigns', params={'ids': ','.join(chunk)})
            except VoiceTelRestError as exc:
                results.update({ref: _from_error(exc) for ref in chunk})
                continue
            rows = {row.get('id'): row for row in self._campaign_rows(data)}
            for ref in chunk:
                row = rows.get(ref)
                results[ref] = self._campaign_result(ref, row) if row else _failure(
                    'not_returned', 'VoiceTel returned nothing for this campaign.', final=False)
        return results

    @api.model
    def _campaign_rows(self, data):
        if isinstance(data, list):
            return [row for row in data if isinstance(row, dict)]
        if isinstance(data, dict):
            if isinstance(data.get('campaigns'), list):
                return [row for row in data['campaigns'] if isinstance(row, dict)]
            if 'id' in data:
                return [data]
            return [dict(row, id=row.get('id', key)) for key, row in data.items()
                    if isinstance(row, dict)]
        return []

    @api.model
    def _campaign_result(self, ref, row):
        raw = str(row.get('status') or '')
        carriers = (row.get('dca') or {}).get('carriers') or []
        bad = [item for item in carriers if isinstance(item, dict)
               and str(item.get('status') or '').upper() in BAD_CARRIER_STATUSES]
        values = {'carrier_ref': ref, 'carrier_status': raw, 'data': {
            'numbers': row.get('numbers') or [], 'network': row.get('network'),
            'carriers': [{'carrier': item.get('carrier'), 'status': item.get('status'),
                          'detail': item.get('detail')} for item in carriers if isinstance(item, dict)]}}
        if raw == 'INVALID_ID':
            return _failure('INVALID_ID', 'VoiceTel does not know this campaign id.', **values)
        if bad:
            names = ', '.join('{} ({})'.format(item.get('carrier'), item.get('status')) for item in bad)
            return _result(True, 'suspended', final=False,
                           detail='A carrier stopped this campaign: {}.'.format(names), **values)
        state = CAMPAIGN_STATES.get(raw)
        if not state:
            return _failure('unknown_status', 'VoiceTel returned a campaign status this module does '
                            'not know: {}.'.format(raw), final=False, **values)
        details = {
            'approved': 'The campaign is approved.',
            'in_review': 'The campaign is in carrier review.',
            'rejected': 'The carriers rejected the campaign.',
            'expired': 'The campaign expired.',
            'deactivated': 'The campaign was deactivated.',
        }
        return _result(True, state, final=state in CAMPAIGN_FINAL, detail=details[state], **values)

    # -- land and assign --------------------------------------------------

    @api.model
    def _number_row(self, e164):
        ten = _ten(e164)
        if not ten:
            return self.env['connect.voicetel.number']
        rows = self.env['connect.voicetel.number'].sudo().search([])
        return rows.filtered(lambda row: _digits(row.phone_number)[-10:] == ten)[:1]

    @api.model
    def _land_listed_number(self, e164):
        """Read the account's number list and add only the ordered number as a row.

        The list is one GET. The row is written without pushing webhook routes
        and no other row is touched.
        """
        ten = _ten(e164)
        client = self.env['connect.settings'].sudo().get_voicetel_client()
        for listed in list(client.incoming_phone_numbers.iter()):
            if _digits(listed.phone_number)[-10:] == ten:
                return self.env['connect.voicetel.number'].sudo().with_context(
                    skip_voicetel_sync=True).create({
                        'phone_number': listed.phone_number, 'sid': listed.sid,
                        'friendly_name': listed.friendly_name})
        return self.env['connect.voicetel.number']

    @api.model
    @api.private
    def land(self, company_id, e164, before=None):
        """The ordered number as a row. VoiceTel names the number it ordered, so BEFORE is not read."""
        if not _ten(e164):
            return _failure('invalid_number', 'The number is not valid.')
        try:
            row = self._number_row(e164) or self._land_listed_number(e164)
        except (UserError, ApiError) as exc:
            return _failure('sync_failed', 'The VoiceTel number list could not be read: {}'.format(exc))
        if not row:
            return _failure('not_listed', 'VoiceTel has not listed this number yet. Try again shortly.',
                            final=False)
        return _result(True, 'done', carrier_ref=_e164(_ten(e164)), detail='The number is in Odoo.',
                       data={'res_model': row._name, 'res_id': row.id})

    @api.model
    @api.private
    def assign(self, company_id, e164, line_kind, user_id, agent, extension, agent_id=False):
        row = self._number_row(e164).with_context(skip_voicetel_sync=True)
        if not row:
            return _failure('number_unknown', 'This number is not in Odoo yet.')
        try:
            with self.env.cr.savepoint():
                if agent:
                    if not agent_id:
                        return _failure('no_agent', 'Choose the voice agent')
                    return self._assign_agent(company_id, row, e164, agent_id)
                connect_user = self.env['connect.user'].sudo().search(
                    [('user', '=', user_id)], limit=1) if user_id else self.env['connect.user']
                if not connect_user:
                    return _failure('no_connect_user', 'Add this person to Connect first.')
                if line_kind == 'direct':
                    row.write({'destination': 'user', 'user': connect_user.id})
                    return _result(True, 'done', detail='Calls to this number ring {}.'.format(
                        connect_user.name), data={'res_model': row._name, 'res_id': row.id})
                if line_kind == 'extension':
                    return self._assign_extension(connect_user, extension)
                return _failure('invalid_line_kind', 'Choose a direct line or an extension.')
        except (UserError, ApiError) as exc:
            return _failure('assign_failed', str(exc)[:300])

    @api.model
    def _assign_agent(self, company_id, row, e164, agent_id):
        if 'connect.agent.provisioning' not in self.env:
            return _failure('agent_module_missing', 'Install the voice agent module')
        outcome = self.env['connect.agent.provisioning'].assign_agent_line(company_id, e164, agent_id)
        if not outcome.get('ok'):
            return outcome
        row.write({'destination': 'agent'})
        return _result(True, 'done', detail='Calls to this number reach the voice agent.',
                       data={'res_model': row._name, 'res_id': row.id})

    @api.model
    def _assign_extension(self, connect_user, extension):
        exten_model = self.env['connect.voicetel.exten'].sudo()
        current = connect_user.sudo().voicetel_exten
        if current and (not extension or extension == current.number):
            return _result(True, 'done', detail='Extension {} already reaches this person.'.format(
                current.number), data={'res_model': current._name, 'res_id': current.id})
        if not extension:
            numbers = set(exten_model.search([]).mapped('number'))
            people = self.env['connect.user'].sudo().search([])
            for field in people._pbx_number_fields():
                numbers.update(people.mapped(field))
            taken = {int(number) for number in numbers if number and str(number).isdigit()}
            free = next((n for n in range(FIRST_EXTENSION, MAX_EXTENSION + 1) if n not in taken), None)
            if free is None:
                return _failure('no_free_extension', 'There is no free extension left.')
            extension = str(free)
        if not (extension.isdigit() and len(extension) <= 4):
            return _failure('invalid_extension', 'An extension is up to four digits.')
        exten = exten_model.create(
            {'number': extension, 'model': 'connect.user', 'res_id': connect_user.id})
        return _result(True, 'done', detail='Extension {} reaches this person.'.format(extension),
                       data={'res_model': exten._name, 'res_id': exten.id})

    @api.model
    @api.private
    def unassign(self, company_id, e164):
        row = self._number_row(e164).with_context(skip_voicetel_sync=True)
        if not row:
            return _failure('number_unknown', 'This number is not in Odoo yet.')
        try:
            with self.env.cr.savepoint():
                if row.destination == 'agent' and 'connect.agent.provisioning' in self.env:
                    outcome = self.env['connect.agent.provisioning'].release_agent_line(company_id, e164)
                    if not outcome.get('ok'):
                        return outcome
                row.write({'destination': False})
        except (UserError, ApiError) as exc:
            return _failure('unassign_failed', str(exc)[:300])
        return _result(True, 'done', detail='The number no longer rings anyone.',
                       data={'res_model': row._name, 'res_id': row.id})
