import ipaddress
from urllib.parse import urlsplit

from odoo import http
from odoo.addons.connect_provisioning.compliance import rules
from odoo.addons.connect_textable.models.consent import sanitize_e164
from odoo.exceptions import UserError
from odoo.http import request

TRUSTED_HEADER_PARAM = 'connect_provisioning_website.trusted_proxy_header'
TRUSTED_NETWORKS_PARAM = 'connect_provisioning_website.trusted_proxy_networks'
MAX_USER_AGENT = 1000
MAX_PHONE_INPUT = 32
NO_USER_AGENT = 'not sent'
CLOSED_NOTICE = 'closed'
CAPTCHA_NOTICE = 'captcha_off'
OWN_PAGES = {
    'sms_terms': 'connect_sms_terms_url',
    'privacy_sms': 'connect_sms_privacy_url',
    'call_terms': 'connect_call_terms_url',
}


class SmsPagesController(http.Controller):

    # ------------------------------------------------------------------
    # terms and privacy
    # ------------------------------------------------------------------

    @http.route('/sms-terms', type='http', auth='public', website=True, methods=['GET'], readonly=True)
    def sms_terms(self, **kwargs):
        return self._disclosure_page('sms_terms', 'connect_provisioning_website.sms_terms_page')

    @http.route('/sms-privacy', type='http', auth='public', website=True, methods=['GET'], readonly=True)
    def sms_privacy(self, **kwargs):
        return self._disclosure_page('privacy_sms', 'connect_provisioning_website.sms_privacy_page')

    @http.route('/call-terms', type='http', auth='public', website=True, methods=['GET'], readonly=True)
    def call_terms(self, **kwargs):
        return self._disclosure_page('call_terms', 'connect_provisioning_website.call_terms_page')

    def _disclosure_page(self, kind, template):
        company = request.website.company_id.sudo()
        own = company[OWN_PAGES[kind]]
        # An own page that names this same route is this page; redirecting to it would loop.
        if own and urlsplit(own).path.rstrip('/') != request.httprequest.path.rstrip('/'):
            return request.redirect(own, code=302, local=False)
        disclosure = request.env['connect.provisioning.disclosure']._published_for(
            kind, request.website.company_id)
        if not disclosure:
            raise request.not_found()
        return request.render(template, {'disclosure': disclosure})

    # ------------------------------------------------------------------
    # opt-in
    # ------------------------------------------------------------------

    @http.route('/sms-opt-in/thanks', type='http', auth='public', website=True, methods=['GET'],
                sitemap=False, readonly=True)
    def sms_opt_in_thanks(self, **kwargs):
        return request.render('connect_provisioning_website.sms_opt_in_thanks_page', {})

    @http.route('/sms-opt-in/<int:campaign_id>', type='http', auth='public', website=True,
                methods=['GET', 'POST'], csrf=True, sitemap=False)
    def sms_opt_in(self, campaign_id, **post):
        campaign, disclosure = self._offer(campaign_id)
        if not campaign:
            raise request.not_found()
        if request.httprequest.method != 'POST':
            return self._form(campaign, disclosure)
        return self._sign_up(campaign, disclosure, post)

    def _offer(self, campaign_id):
        """The open campaign of this website's company and the opt-in text it shows, else nothing."""
        company = request.website.company_id
        campaign = request.env['connect.provisioning.campaign'].sudo().search([
            ('id', '=', campaign_id), ('company_id', '=', company.id), ('optin_published', '=', True)])
        disclosure = request.env['connect.provisioning.disclosure']._published_for('optin', company)
        if not campaign or not disclosure:
            return None, None
        return campaign, disclosure

    def _form(self, campaign, disclosure, error=None, notice=None, phone=''):
        return request.render('connect_provisioning_website.sms_opt_in_page', {
            'campaign': campaign, 'disclosure': disclosure, 'error': error, 'notice': notice, 'phone': phone,
        })

    def _sign_up(self, campaign, disclosure, post):
        phone_input = (post.get('phone') or '').strip()[:MAX_PHONE_INPUT]
        if not request.env['connect.provisioning.campaign']._captcha_ready():
            return self._form(campaign, disclosure, notice=CAPTCHA_NOTICE, phone=phone_input)
        try:
            request.env['ir.http']._verify_request_recaptcha_token('sms_opt_in')
        except UserError:
            return self._form(campaign, disclosure, error='captcha', phone=phone_input)
        if not post.get('sms_consent'):
            return self._form(campaign, disclosure, error='consent', phone=phone_input)
        phone = sanitize_e164(phone_input, campaign.company_id)
        if not rules.PHONE_RE.match(phone or ''):
            return self._form(campaign, disclosure, error='phone', phone=phone_input)
        numbers = self._attached_numbers(campaign)
        if not numbers:
            return self._form(campaign, disclosure, notice=CLOSED_NOTICE, phone=phone_input)
        category = 'marketing' if campaign._send_use_case() in ('marketing', 'mixed') else 'transactional'
        request.env['connect.contact.consent'].sudo()._grant_web_form(
            numbers.ids, phone, category, self._evidence(campaign, disclosure))
        return request.redirect('/sms-opt-in/thanks')

    def _attached_numbers(self, campaign):
        e164s = campaign._attached_e164s('textable')
        if not e164s:
            return request.env['connect.textable.number']
        return request.env['connect.textable.number'].sudo().search([
            ('phone_number', 'in', e164s), ('company_id', '=', campaign.company_id.id)])

    def _evidence(self, campaign, disclosure):
        """What the visit proves: the text shown and its hash, the page, the visitor's address and browser."""
        httprequest = request.httprequest
        page = urlsplit(httprequest.url)._replace(query='', fragment='').geturl()
        return {
            'disclosure_ref': '%s,%d' % (disclosure._name, disclosure.id),
            'disclosure_version': disclosure.version,
            'disclosure_sha256': disclosure.sha256,
            'wording': disclosure.body_text,
            'evidence_url': page,
            'evidence_ip': self._visitor_address(),
            'evidence_user_agent': (httprequest.headers.get('User-Agent') or NO_USER_AGENT)[:MAX_USER_AGENT],
            'campaign_ref': '%s,%d' % (campaign._name, campaign.id),
        }

    def _visitor_address(self):
        """The visitor's address. The proxy header is believed only when the request comes from a
        configured proxy network; its list is read from the right, past the proxies, to the first
        address no configured proxy owns, since a client controls the left of the list."""
        peer = request.httprequest.remote_addr
        params = request.env['ir.config_parameter'].sudo()
        header = (params.get_param(TRUSTED_HEADER_PARAM) or '').strip()
        networks = self._networks(params.get_param(TRUSTED_NETWORKS_PARAM))
        if header and self._owned_by(peer, networks):
            for element in reversed((request.httprequest.headers.get(header) or '').split(',')):
                try:
                    address = ipaddress.ip_address(element.strip())
                except ValueError:
                    break
                if not self._owned_by(address, networks):
                    return str(address)
        return peer

    @staticmethod
    def _networks(configured):
        networks = []
        for part in (configured or '').split(','):
            try:
                networks.append(ipaddress.ip_network(part.strip(), strict=False))
            except ValueError:
                continue
        return networks

    @staticmethod
    def _owned_by(address, networks):
        try:
            address = ipaddress.ip_address(address)
        except ValueError:
            return False
        return any(address in network for network in networks if network.version == address.version)
