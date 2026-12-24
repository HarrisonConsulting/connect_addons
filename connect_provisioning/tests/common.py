"""Shared fixtures for the connect_provisioning tests.

Nothing here talks to a network or a carrier. A carrier is a FakeAdapter, a
plain object that records every call and answers from a script, installed
through the request model's _adapter. Public pages come from canned HTML that
replaces tools.public_fetch.fetch.
"""
import html
import re
from collections import defaultdict
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import TransactionCase, new_test_user

from odoo.addons.connect_provisioning.tools import public_fetch

WEBSITE = 'https://www.harrison.consulting'
PRIVACY_URL = WEBSITE + '/sms-privacy'
TERMS_URL = WEBSITE + '/sms-terms'
BRAND = 'Harrison Consulting, LLC'
EMAIL = 'matt@harrison.consulting'
PHONE = '+13125550123'
E164 = '+13125550199'

VALUES = {
    'brand': BRAND, 'program': BRAND, 'frequency': 'Message frequency varies',
    'support_phone': PHONE, 'support_email': EMAIL, 'website': WEBSITE,
    'optin_url': WEBSITE + '/sms-opt-in/1', 'privacy_url': PRIVACY_URL, 'terms_url': TERMS_URL,
}

PRIVACY_HTML = (
    '<p>Mobile information, including phone numbers and text message consent, will not be shared with or sold to '
    'third parties or affiliates for marketing or promotional purposes.</p>'
    '<p>We exclude text messaging opt-in data and consent from any other sharing described in this policy, and that '
    'includes sharing with our affiliates.</p>'
    '<p>Message types and frequency: {frequency}. Reply STOP at any time to cancel. Reply HELP for help.</p>'
    '<p>Retention: we keep your number and your consent record while you receive messages.</p>'
    '<p>Questions: email {support_email} or call {support_phone}.</p>')
TERMS_HTML = (
    '<h1>{brand} text messaging terms</h1>'
    '<p>{brand} sends text messages for the {program} program to people who opt in. {frequency}. '
    'Message and data rates may apply.</p>'
    '<p>Reply STOP to stop receiving messages. Reply HELP for help, or call {support_phone} or email {support_email}.</p>'
    '<p>You opt in and opt out on the same phone number that receives the messages. Consent is not a condition of any '
    'purchase or service.</p>'
    '<p>No mobile information is shared with third parties or affiliates for marketing or promotional purposes. '
    'Read our <a href="{privacy_url}">privacy policy</a>.</p>')
OPTIN_DISCLOSURE = (
    'By checking this box, I agree to receive {program} text messages from {brand} at the mobile number I entered. '
    '{frequency}. Message and data rates may apply. Reply HELP for help or STOP to cancel. Consent is not a condition '
    'of any purchase or service. See our <a href="{terms_url}">terms</a> and '
    '<a href="{privacy_url}">privacy policy</a>.')
OPTIN_HTML = (
    '<form action="/sms-opt-in/1" method="post"><input type="tel" name="phone"/>'
    '<label><input type="checkbox" name="sms_consent" id="sms_consent"/>' + OPTIN_DISCLOSURE + '</label>'
    '<button>Sign up</button></form>')
SITE_HTML = '<p>' + BRAND + ' home page</p>'

_SCRIPT = re.compile(r'(?is)<(script|style)\b.*?</\1>')
_TAG = re.compile(r'(?s)<[^>]+>')


def fill(template, **overrides):
    return template.format_map(defaultdict(str, dict(VALUES, **overrides)))


def page(url, markup, status=200):
    """A fetched page as the engine's Context hands it to a rule."""
    text = re.sub(r'\s+', ' ', html.unescape(_TAG.sub(' ', _SCRIPT.sub(' ', markup)))).strip()
    return SimpleNamespace(url=url, status=status, html=markup, text=text, error='', ok=status == 200)


def result(**kw):
    """A carrier result dict with every key the interface names."""
    base = {
        'ok': True, 'state': None, 'carrier_ref': None, 'carrier_status': None, 'price': None,
        'currency': None, 'price_stated_by': 'unknown', 'detail': '', 'data': {}, 'error_code': None,
        'retryable': False, 'final': True}
    base.update(kw)
    return base


class FakeAdapter:
    """A carrier adapter that records every call.

    script maps a method name to a result dict, a list of result dicts that
    are answered in turn (the last repeats), or a callable.
    """

    CAPABILITIES = {
        'search': True, 'preview': True, 'order': True, 'release': True, 'brand': True, 'campaign': True,
        'attach': True, 'status': True, 'extension': True, 'manual': False,
        'idempotent_actions': ['order', 'attach'], 'ready': True, 'not_ready_reason': None, 'notes': '',
    }

    def __init__(self, capabilities=None, **script):
        self.calls = []
        self.script = script
        self.caps = dict(self.CAPABILITIES, **(capabilities or {}))

    def calls_of(self, method):
        return [args for name, args in self.calls if name == method]

    def _answer(self, method, args, default):
        self.calls.append((method, args))
        answer = self.script.get(method, default)
        if callable(answer):
            return answer(*args)
        if isinstance(answer, list):
            index = min(len(self.calls_of(method)) - 1, len(answer) - 1)
            answer = answer[index]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def capabilities(self, company_id):
        self.calls.append(('capabilities', (company_id,)))
        return dict(self.caps)

    def search(self, company_id, area_code, quantity=10):
        return self._answer('search', (company_id, area_code, quantity), result(
            data={'numbers': [{'e164': E164, 'city': 'Chicago', 'region': 'IL', 'rate_center': 'CHCGO'}]}))

    def quote(self, company_id, action, payload):
        return self._answer('quote', (company_id, action, payload), result(price_stated_by='unknown'))

    def execute(self, company_id, action, payload, request_key):
        return self._answer('execute', (company_id, action, payload, request_key), result(carrier_ref='ref-1'))

    def status(self, company_id, action, carrier_ref):
        return self._answer('status', (company_id, action, carrier_ref), result(final=False))

    def status_many(self, company_id, action, carrier_refs):
        return self._answer('status_many', (company_id, action, list(carrier_refs)), {})

    def sync(self, company_id):
        return self._answer('sync', (company_id,), result())

    def land(self, company_id, e164, before=None):
        return self._answer('land', (company_id, e164, before), result(data={'e164': e164 or E164}))

    def assign(self, company_id, e164, line_kind, user_id, agent, extension, agent_id=False):
        return self._answer(
            'assign', (company_id, e164, line_kind, user_id, agent, extension, agent_id), result())

    def unassign(self, company_id, e164):
        return self._answer('unassign', (company_id, e164), result())

    def project_campaign(self, company_id, e164, values):
        return self._answer('project_campaign', (company_id, e164, dict(values)), result())


# ----------------------------------------------------------------------
# rule fixtures: plain objects, so a rule is tested without a database
# ----------------------------------------------------------------------

class StubContext:
    def __init__(self, pages, strict=False, keyword_replies=True):
        self.pages = pages
        self.strict = strict
        self.keyword_replies = keyword_replies

    def page(self, url):
        return self.pages.get(url) or page(url, '', 404)

    def keyword_replies_enabled(self):
        return self.keyword_replies


class RuleFixture:
    """A brand, campaign and number request that pass every rule, and the pages they cite."""

    def __init__(self):
        self.strict = False
        self.keyword_replies = True
        self.pages = {
            WEBSITE: page(WEBSITE, SITE_HTML),
            PRIVACY_URL: page(PRIVACY_URL, '<html><body>%s</body></html>' % fill(PRIVACY_HTML)),
            TERMS_URL: page(TERMS_URL, '<html><body>%s</body></html>' % fill(TERMS_HTML)),
            VALUES['optin_url']: page(VALUES['optin_url'], '<html><body>%s</body></html>' % fill(OPTIN_HTML)),
        }
        self.brand = SimpleNamespace(
            entity_type='PRIVATE_PROFIT', ein='12-3456789', display_name=BRAND, company_name=BRAND, phone=PHONE,
            street='1 Main St', city='Chicago', state='IL', postal_code='60601', country='US', email=EMAIL,
            website=WEBSITE, vertical='PROFESSIONAL', stock_symbol='', stock_exchange='', alt_business_id='',
            alt_business_id_type='', attest_legal_name=True, attest_actual_sender=True,
            registry_state='vetted_verified', registration_route='provider_portal', attest_csp_of_record=False,
            _ein_clash_count=lambda: 0, _campaign_count=lambda: 1, _number_count=lambda: 1)
        self.campaign = SimpleNamespace(
            brand_id=self.brand, use_case='CUSTOMER_CARE', sub_use_cases='', program_name=BRAND,
            frequency_text='Message frequency varies',
            description=fill('{brand} sends customer care text messages to customers who ask for help with their '
                             'orders. Customers opt in on our web form at {optin_url}. Messages answer their questions.'),
            message_flow=fill('Customers opt in on our web form at {optin_url}. They enter their mobile number and tick '
                              'a box. Our privacy policy is at {privacy_url}.'),
            sample_1=fill('{brand}: Hi Jane, your support request 1042 is resolved. Reply STOP to opt out.'),
            sample_2=fill('{brand}: Your technician arrives between 1 and 3 pm today. Reply HELP for help.'),
            sample_3='', sample_4='', sample_5='',
            help_message=fill('{brand}: For help call {support_phone} or email {support_email}. Reply STOP to cancel.'),
            optout_message=fill('{brand}: You are unsubscribed and will receive no further messages.'),
            optin_message=fill('{brand}: You are subscribed to {program} texts. {frequency}. Msg and data rates may '
                               'apply. Reply HELP for help, STOP to cancel.'),
            optin_keywords='START', optout_keywords='STOP,END', help_keywords='HELP',
            embedded_link=False, embedded_phone=False, number_pool=False, age_gated=False, direct_lending=False,
            affiliate_marketing=False, privacy_policy_url=PRIVACY_URL, terms_url=TERMS_URL,
            optin_url=VALUES['optin_url'], optin_published=True, decline_count=0, decline_reasons='',
            registry_state='draft', _duplicate_count=lambda: 0, _attached_e164s=lambda: [],
            _brand_in_plan=lambda: False,
            _send_use_case=lambda: 'transactional')
        self.request = SimpleNamespace(
            action='attach', carrier='voicetel', e164=E164, campaign_id=self.campaign,
            _owns_number=lambda: True, _npas=lambda: {'312'}, _cap_failure=lambda: '')

    def set_page(self, url, markup):
        self.pages[url] = page(url, '<html><body>%s</body></html>' % markup)

    def evaluate(self, rule):
        """The messages a rule gives on this fixture."""
        subject = {'brand': self.brand, 'number_request': self.request}.get(rule.applies_to, self.campaign)
        return rule.check(StubContext(self.pages, self.strict, self.keyword_replies), subject)


def _marketing(fx):
    fx.campaign.use_case = 'MARKETING'
    fx.campaign._send_use_case = lambda: 'marketing'


def _drop_terms_text(old, new=''):
    def mutate(fx):
        fx.set_page(TERMS_URL, fill(TERMS_HTML).replace(old, new))
    return mutate


def _drop_privacy_text(old, new=''):
    def mutate(fx):
        fx.set_page(PRIVACY_URL, fill(PRIVACY_HTML).replace(old, new))
    return mutate


def _set(target, **values):
    def mutate(fx):
        for name, value in values.items():
            setattr(getattr(fx, target), name, value)
    return mutate


def _mixed_privacy_marketing(fx):
    _marketing(fx)
    fx.set_page(PRIVACY_URL, fill(PRIVACY_HTML) + '<p>Texting is never used for marketing.</p>')


def _second_form(fx):
    fx.set_page(VALUES['optin_url'], fill(OPTIN_HTML) + '<form><input type="tel" name="other"/></form>')


def _no_disclosure(fx):
    fx.set_page(VALUES['optin_url'], '<form><input type="tel" name="phone"/><input type="checkbox" name="sms_consent"/></form>')


def _checked_box(fx):
    fx.set_page(VALUES['optin_url'], fill(OPTIN_HTML).replace('id="sms_consent"', 'id="sms_consent" checked="checked"'))


def _no_privacy_host(fx):
    fx.pages[PRIVACY_URL] = page('https://other.example/privacy', fill(PRIVACY_HTML))


def _toll_free(fx):
    fx.request.action = 'order'
    fx.request._npas = lambda: {'800'}


def _attach_unowned(fx):
    fx.request._owns_number = lambda: False


def _full_campaign(fx):
    fx.campaign._attached_e164s = lambda: ['+1312555%04d' % i for i in range(49)]


def _brand_unverified_strict(fx):
    fx.strict = True
    fx.brand.registry_state = 'submitted'


def _optin_gone(fx):
    fx.pages.pop(VALUES['optin_url'])


def _website_gone(fx):
    fx.pages.pop(WEBSITE)


def _no_privacy_url(fx):
    fx.campaign.privacy_policy_url = ''


def _attach_not_approved(fx):
    fx.strict = True
    fx.campaign.registry_state = 'draft'


def _release(fx):
    fx.request.action = 'release'


def _cap(fx):
    fx.request._cap_failure = lambda: 'The monthly cap is not set.'


def _keyword_replies_off(fx):
    fx.keyword_replies = False


def _charity_without_ein(fx):
    fx.campaign.use_case = 'CHARITY'
    fx.campaign.description = fill('{brand} runs a charity drive for local families. Visit our website for details.')


def _mixed(fx):
    fx.campaign.use_case = 'MIXED'
    fx.campaign.sub_use_cases = 'CUSTOMER_CARE,MARKETING'


# Every rule has one mutation that makes it fail on a fixture that passes everything.
FAILING = {
    'BR-01': _set('brand', entity_type='SOLE_PROPRIETOR'),
    'BR-02': _set('brand', ein='123'),
    'BR-03': _set('brand', phone='555'),
    'BR-04': _set('brand', entity_type='PUBLIC_PROFIT'),
    'BR-05': _website_gone,
    'BR-06': _set('brand', email='owner@gmail.com'),
    'BR-07': lambda fx: setattr(fx.brand, '_ein_clash_count', lambda: 1),
    'BR-08': _set('brand', attest_actual_sender=False),
    'BR-09': _set('brand', entity_type='SOLE_PROPRIETOR', ein=''),
    'BR-10': _brand_unverified_strict,
    'BR-11': _set('brand', registry_state='verified'),
    'CR-01': _set('brand', registration_route='voicetel_csp'),
    'CP-01': _set('campaign', use_case='NOPE'),
    'CP-02': _set('campaign', description='One sentence only.'),
    'CP-03': _set('campaign', sample_2=''),
    'CP-04': _set('campaign', sample_1='Hi Jane, your support request is resolved. Reply STOP to opt out.'),
    'CP-05': _set('campaign', sample_1=fill('{brand}: Your request 1042 is resolved today.'),
                  sample_2=fill('{brand}: Your technician arrives between 1 and 3 pm today.')),
    'CP-06': _set('campaign', message_flow='Short.'),
    'CP-07': _optin_gone,
    'CP-08': _set('campaign', message_flow='We ask people to opt in verbally when they call our office about service.'),
    'CP-09': _set('campaign', help_message='Call us'),
    'CP-10': _set('campaign', optout_message='Bye'),
    'CP-11': _set('campaign', optout_keywords='STOP,FOO'),
    'CP-12': _set('campaign', optin_message='Hi'),
    'CP-13': _set('campaign', embedded_link=True),
    'CP-14': _set('campaign', sample_1=fill('{brand}: See https://bit.ly/abc for details. Reply STOP to opt out.')),
    'CP-15': _set('campaign', direct_lending=True),
    'CP-16': _set('campaign', description=fill(
        '{brand} sends text messages to casino guests. Customers opt in on our web form at {optin_url}.')),
    'CP-17': _set('campaign', sample_2=fill('{brand}: Your wine order is ready for pickup today. Reply HELP for help.')),
    'CP-18': _set('campaign', description=fill(
        '{brand} asks you to donate to our drive. Customers opt in on our web form at {optin_url}.')),
    'CP-19': _charity_without_ein,
    'CP-20': _no_privacy_url,
    'CP-21': _mixed,
    'CP-22': lambda fx: setattr(fx.campaign, '_duplicate_count', lambda: 1),
    'CP-24': _set('campaign', decline_count=5),
    'PG-01': _no_privacy_host,
    'PG-02': _drop_privacy_text('will not be shared with or sold to', 'is handled by'),
    'PG-03': _drop_privacy_text('We exclude', 'We keep'),
    'PG-04': _drop_privacy_text('Retention', 'Records'),
    'PG-05': _drop_terms_text('<a href="%s">privacy policy</a>' % PRIVACY_URL, 'privacy policy'),
    'PG-06': _mixed_privacy_marketing,
    'TM-01': _drop_terms_text('Message frequency varies. ', ''),
    'TM-02': _drop_terms_text('Message and data rates may apply.', ''),
    'TM-03': _drop_terms_text('Reply HELP for help, or call {support_phone} or email {support_email}.'.format(
        support_phone=PHONE, support_email=EMAIL), ''),
    'TM-04': _drop_terms_text('Consent is not a condition of any purchase or service.', ''),
    'TM-05': _drop_terms_text('on the same phone number', 'on a number'),
    'TM-06': lambda fx: fx.set_page(TERMS_URL, fill(TERMS_HTML) + '<p>We share your data with third parties for marketing.</p>'),
    'OF-01': _checked_box,
    'OF-02': _second_form,
    'OF-03': _no_disclosure,
    'OF-05': _keyword_replies_off,
    'NR-01': _attach_unowned,
    'NR-02': _full_campaign,
    'NR-03': _attach_not_approved,
    'NR-04': _toll_free,
    'NR-05': _cap,
    'NR-07': _release,
}


# A rule may fail in more than one way; each extra way is one more mutation that must reach it.
EXTRA_FAILING = {
    'CP-07': [_set('campaign', message_flow='Customers opt in on our web form on our website, then confirm by text.',
                   optin_url='', optin_published=False)],
    'TM-06': [lambda fx: fx.set_page(
        TERMS_URL, fill(TERMS_HTML) + '<p>We do not sell your data. We share it with third parties for marketing.</p>')],
}


def fake_fetch(site_pages):
    """A replacement for tools.public_fetch.fetch that answers from a dict of url -> html.

    Any campaign's opt-in page answers with the opt-in form, because a campaign's id is not known beforehand.
    """
    def fetch(url):
        markup = site_pages.get(url)
        if markup is None and url.startswith(WEBSITE + '/sms-opt-in/'):
            markup = '<html><body>%s</body></html>' % fill(OPTIN_HTML)
        if markup is None:
            return public_fetch.Fetched(404, '', url, '')
        return public_fetch.Fetched(200, markup, url, '')
    return fetch


class ProvisioningCase(TransactionCase):
    """A company with a cap, a user and a manager, and helpers that install fake carriers."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        usd = cls.env.ref('base.USD')
        usd.active = True
        us = cls.env.ref('base.us')
        illinois = cls.env['res.country.state'].search([('country_id', '=', us.id), ('code', '=', 'IL')], limit=1)
        cls.company = cls.env.company
        cls.company.write({
            'name': BRAND, 'vat': '12-3456789', 'phone': '(312) 555-0123', 'street': '1 Main St', 'city': 'Chicago',
            'zip': '60601', 'country_id': us.id, 'state_id': illinois.id, 'email': EMAIL, 'website': WEBSITE,
            'currency_id': usd.id, 'connect_provisioning_monthly_cap': 500.0,
            'connect_sms_privacy_url': PRIVACY_URL,
        })
        cls.env['ir.config_parameter'].sudo().set_param('web.base.url', WEBSITE)
        cls.user = new_test_user(
            cls.env, login='provisioning-user', groups='base.group_user,connect_provisioning.group_provisioning_user')
        cls.manager = new_test_user(
            cls.env, login='provisioning-manager',
            groups='base.group_user,connect_provisioning.group_provisioning_manager')
        cls.Request = cls.env['connect.provisioning.request']

    def setUp(self):
        super().setUp()
        # The submit and poll crons commit after each step; a test cursor cannot commit.
        self.patch(
            self.registry['ir.cron'], '_commit_progress',
            lambda cron_model, processed=0, remaining=None, **kwargs: 1)

    @contextmanager
    def adapters(self, **by_carrier):
        """Install fake adapters for the named carriers; any other carrier is not installed."""
        def _adapter(model, carrier):
            if carrier in by_carrier:
                return by_carrier[carrier]
            raise UserError('Install the %s module first.' % carrier)
        with patch.object(type(self.Request), '_adapter', _adapter):
            yield

    @contextmanager
    def pages(self, site_pages):
        with patch.object(public_fetch, 'fetch', fake_fetch(site_pages)):
            yield

    def site_pages(self, campaign=None):
        """Canned pages for the brand site, the privacy and terms pages and the campaign's opt-in page."""
        pages = {
            WEBSITE: SITE_HTML,
            PRIVACY_URL: '<html><body>%s</body></html>' % fill(PRIVACY_HTML),
            TERMS_URL: '<html><body>%s</body></html>' % fill(TERMS_HTML),
        }
        if campaign:
            optin = campaign.optin_url
            pages[optin] = '<html><body>%s</body></html>' % fill(OPTIN_HTML)
        return pages

    @contextmanager
    def terms_page(self):
        """The disclosure URL is empty until a website module serves it, so the terms address is fixed here."""
        Campaign = type(self.env['connect.provisioning.campaign'])
        original = Campaign._compute_urls

        def _compute_urls(campaigns):
            original(campaigns)
            for campaign in campaigns:
                campaign.terms_url = TERMS_URL
        with patch.object(Campaign, '_compute_urls', _compute_urls):
            yield

    def make_brand(self, **values):
        vals = dict(
            self.env['connect.provisioning.brand']._prefill_from_company(self.company),
            vertical='PROFESSIONAL', attest_legal_name=True, attest_actual_sender=True,
            registry_state='vetted_verified')
        vals.update(values)
        return self.env['connect.provisioning.brand'].create(vals)

    def make_campaign(self, brand, template_xmlid='connect_provisioning.campaign_template_customer_care', **values):
        campaign = self.env['connect.provisioning.campaign'].create(dict({
            'company_id': self.company.id, 'brand_id': brand.id, 'program_name': brand.brand_name,
            'carrier': 'textable'}, **values))
        if template_xmlid:
            campaign._apply_template(self.env.ref(template_xmlid))
        return campaign

    def make_request(self, **values):
        vals = dict({'company_id': self.company.id, 'carrier': 'voicetel', 'action': 'order'}, **values)
        return self.Request.create(vals)

    def make_order(self, e164=E164, estimate=2.0, **values):
        return self.make_request(
            payload={'numbers': [e164], 'route': 'voiceml'}, e164=e164, price_estimate=estimate, **values)

    def accept_warns(self, request):
        """A manager accepts every open warning on the request's plan."""
        for finding in request._plan_findings().filtered(lambda f: f.severity == 'warn' and f.state == 'open'):
            finding.with_user(self.manager)._accept('Reviewed in the test.')

    def confirm(self, request):
        """Review, accept the warnings and confirm as the manager."""
        if request.state == 'draft':
            request.action_review()
        self.accept_warns(request)
        request.with_user(self.manager).action_confirm()
        self.env.flush_all()
        return request

    def run_submit(self):
        self.Request._cron_submit()
