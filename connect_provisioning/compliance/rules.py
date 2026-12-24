"""Registration rules as code.

Each Rule has a code, the kind of record it applies to, a severity, the
source it cites and a check. A check reads the record through plain
attributes and the context's page fetcher, and returns the failure messages
as a list: an empty list means the rule passes. Facts that need a search
(a duplicate EIN, a number count, the spend cap) are methods on the record, so
a check never touches the database itself.

Kinds: brand, campaign, page and opt_in_form (both read through a campaign),
number_request.
"""
import re
from collections import namedtuple
from html.parser import HTMLParser
from urllib.parse import urlsplit

Rule = namedtuple('Rule', ['code', 'applies_to', 'severity', 'source', 'check'])

ENTITY_TYPES = ('PRIVATE_PROFIT', 'PUBLIC_PROFIT', 'NON_PROFIT', 'GOVERNMENT', 'SOLE_PROPRIETOR')
USE_CASES = (
    '2FA', 'ACCOUNT_NOTIFICATION', 'AGENTS_FRANCHISES', 'CHARITY', 'CUSTOMER_CARE',
    'DELIVERY_NOTIFICATION', 'EMERGENCY', 'LOW_VOLUME', 'MARKETING', 'MIXED',
    'POLITICAL', 'POLLING_VOTING', 'SECURITY_ALERT', 'SWEEPSTAKES',
)
VERIFIED_STATES = ('verified', 'vetted_verified')
OPT_OUT_KEYWORDS = frozenset({'STOP', 'END', 'UNSUBSCRIBE', 'CANCEL', 'QUIT'})
TOLL_FREE_NPAS = frozenset({'800', '833', '844', '855', '866', '877', '888'})
FREE_MAIL = frozenset({
    'gmail.com', 'googlemail.com', 'yahoo.com', 'outlook.com', 'hotmail.com', 'live.com',
    'msn.com', 'aol.com', 'icloud.com', 'me.com', 'proton.me', 'protonmail.com',
    'gmx.com', 'mail.com', 'yandex.com',
})
SHORTENERS = frozenset({
    'bit.ly', 'tinyurl.com', 't.co', 'goo.gl', 'ow.ly', 'is.gd', 'buff.ly', 'rebrand.ly',
})
MAX_NUMBERS_PER_CAMPAIGN = 49

EIN_RE = re.compile(r'^\d{2}-\d{7}$')
PHONE_RE = re.compile(r'^\+1\d{10}$')
URL_RE = re.compile(r'https?://[^\s<>"\']+', re.I)
EMAIL_RE = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')
PHONE_IN_TEXT_RE = re.compile(r'(?<!\d)(?:\+?1[\s.\-]?)?\(?\d{3}\)?[\s.\-]?\d{3}[\s.\-]?\d{4}(?!\d)')
STOP_RE = re.compile(r'(?i)\bstop\b')
HELP_RE = re.compile(r'(?i)\bhelp\b')
RATES_RE = re.compile(r'(?i)msg.*data rates|message and data rates')
FREQUENCY_RE = re.compile(r'(?i)(msgs?|messages?)\s*/?\s*(per|a)?\s*(month|week)|frequency|vary')
NEGATION_RE = re.compile(r'(?i)\b(not|never|no|neither)\b')
NOT_CONDITION_RE = re.compile(r'(?i)not (a )?(required|condition).{0,40}(purchase|service)')
PRIVACY_NO_SHARE_RE = re.compile(
    r'(?is)(mobile|text messag\w*|sms).{0,200}(not|never).{0,60}(shared|sold)'
    r'.{0,80}(third.part\w+|affiliates).{0,120}(marketing|promotional)')
PRIVACY_EXCLUDE_RE = re.compile(r'(?i)exclude.{0,40}(opt-?in|consent)')
NOT_FOR_MARKETING_RE = re.compile(r'(?i)(not|never).{0,40}(used )?for marketing')
SHARE_MARKETING_RE = re.compile(r'(?i)share.{0,60}third.part.{0,60}marketing')
TEST_SAMPLE_RE = re.compile(r'(?i)this is a test|lorem ipsum|test message')
LENDING_RE = re.compile(r'(?i)loan|lending|\bapr\b|credit line')
REFUSED_RE = re.compile(r'(?i)debt collection|lead generation|affiliate')
PROHIBITED_RE = re.compile(r'(?i)\b(cannabis|cbd|hemp|gambling|casino|sexual|illegal drugs?)\b')
AGE_GATED_RE = re.compile(
    r'(?i)\b(alcohol|beer|wine|liquor|tobacco|cigars?|cigarettes?|vape\w*|firearms?|sexual wellness)\b')
CHARITY_RE = re.compile(r'(?i)\b(donat\w+|charity|fundrais\w+)\b')
POLITICAL_RE = re.compile(r'(?i)\b(vote|election|candidate|ballot)\b')
PROMO_RE = re.compile(r'(?i)\b(discount|coupon|promo\w*|limited time|% off)')
OPT_IN_METHOD_RE = re.compile(
    r'(?i)https?://|web form|website|online form|verbal|by phone|over the phone|keyword|text [A-Z]+ to|paper')
WEB_OPTIN_RE = re.compile(
    r'(?i)\b(?:web|website|online|sign-?up)\s+(?:form|page|opt-?in)\b'
    r'|\bopt(?:ing)?[\s-]?in\b.{0,30}\b(?:on|at|through|via)\b.{0,20}\b(?:website|web|online)\b')
VERBAL_RE = re.compile(r'(?i)\bverbal(ly)?\b|over the phone|by phone')
EIN_IN_TEXT_RE = re.compile(r'\d{2}-\d{7}')
FEC_RE = re.compile(r'C\d{8}')
WEBSITE_IN_TEXT_RE = re.compile(r'(?i)https?://|www\.')


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _lower(text):
    return (text or '').lower()


def _contains(text, needle):
    return bool(needle) and _lower(needle) in _lower(text)


def _host(url):
    host = (urlsplit(url or '').hostname or '').lower()
    return host[4:] if host.startswith('www.') else host


def _samples(campaign):
    values = (campaign.sample_1, campaign.sample_2, campaign.sample_3, campaign.sample_4, campaign.sample_5)
    return [s.strip() for s in values if s and s.strip()]


def _sub_use_cases(campaign):
    return [s.strip().upper() for s in (campaign.sub_use_cases or '').split(',') if s.strip()]


def _keywords(text):
    return {k.strip().upper() for k in re.split(r'[,\s]+', text or '') if k.strip()}


def _all_text(campaign):
    return '\n'.join([campaign.description or ''] + _samples(campaign))


def _normal_url(url):
    return (url or '').strip().rstrip('/').lower()


def _brand_name(campaign):
    return campaign.brand_id.display_name or ''


def _sentences(text):
    return [p for p in re.split(r'[.!?]\s', (text or '').strip()) if p.strip()]


def _care_contact(text, brand_email=None):
    """The messages that say a customer-care contact is missing or wrong."""
    emails = EMAIL_RE.findall(text or '')
    if not (emails or PHONE_IN_TEXT_RE.search(text or '') or URL_RE.search(text or '')):
        return ['It gives no phone number, email address or web address.']
    if brand_email and emails and any(e.lower() != brand_email.lower() for e in emails):
        return ['The email address is not the brand email address.']
    return []


def _page(ctx, url):
    """The fetched page for a URL, or None when no URL is set or it cannot be read."""
    if not url:
        return None
    page = ctx.page(url)
    return page if page.ok else None


def _negated_share(text):
    """The sharing-for-marketing statements that carry no negation."""
    bad = []
    for match in SHARE_MARKETING_RE.finditer(text):
        sentence_start = max(text.rfind(mark, 0, match.start()) for mark in '.!?\n') + 1
        if not NEGATION_RE.search(text[sentence_start:match.end()]):
            bad.append(match.group(0))
    return bad


# --------------------------------------------------------------------------
# brand
# --------------------------------------------------------------------------

def br_01(ctx, brand):
    if brand.entity_type not in ENTITY_TYPES:
        return ['Pick the type of business.']
    if brand.entity_type == 'SOLE_PROPRIETOR' and brand.ein:
        return ['A sole proprietor has no EIN. Clear the EIN or pick another type of business.']
    return []


def br_02(ctx, brand):
    if brand.entity_type == 'SOLE_PROPRIETOR':
        return []
    messages = []
    if not EIN_RE.match(brand.ein or ''):
        messages.append('The EIN must look like 12-3456789.')
    if not brand.attest_legal_name:
        messages.append('Confirm that the legal name matches the EIN record.')
    return messages


def br_03(ctx, brand):
    required = (
        ('display_name', 'display name'), ('company_name', 'company name'),
        ('street', 'street'), ('city', 'city'), ('state', 'state'),
        ('postal_code', 'postal code'), ('email', 'email'), ('website', 'website'),
        ('vertical', 'industry'),
    )
    messages = ['The %s is not set.' % label for name, label in required if not getattr(brand, name)]
    if not PHONE_RE.match(brand.phone or ''):
        messages.append('The phone must look like +15551234567.')
    if brand.country not in ('US', 'CA'):
        messages.append('The country must be US or CA.')
    return messages


def br_04(ctx, brand):
    messages = []
    if brand.entity_type == 'PUBLIC_PROFIT' and not (brand.stock_symbol and brand.stock_exchange):
        messages.append('A public company needs its stock symbol and exchange.')
    if brand.alt_business_id and brand.alt_business_id_type not in ('DUNS', 'GIIN', 'LEI'):
        messages.append('The alternative business ID type must be DUNS, GIIN or LEI.')
    return messages


def br_05(ctx, brand):
    if not brand.website:
        return []
    if urlsplit(brand.website).scheme != 'https':
        return ['The website address must start with https://.']
    page = ctx.page(brand.website)
    if not page.ok:
        return ['The website did not answer with a page (%s).' % (page.error or 'status %s' % page.status)]
    if not (_contains(page.text, brand.company_name) or _contains(page.text, brand.display_name)):
        return ['The website does not show the company name.']
    return []


def br_06(ctx, brand):
    domain = _lower((brand.email or '').rpartition('@')[2])
    host = _host(brand.website)
    if not domain or not host:
        return []
    if domain in FREE_MAIL:
        return ['The email address is on a free mail service.']
    if domain != host and not host.endswith('.' + domain):
        return ['The email domain is not the website domain.']
    return []


def br_07(ctx, brand):
    if brand.ein and brand._ein_clash_count():
        return ['Another brand in this database has the same EIN.']
    return []


def br_08(ctx, brand):
    if not brand.attest_actual_sender:
        return ['Confirm that the company is the one sending the texts.']
    return []


def br_09(ctx, brand):
    if brand.entity_type != 'SOLE_PROPRIETOR':
        return []
    messages = ['A sole proprietor gets low throughput and one campaign with one number.']
    if brand._campaign_count() > 1:
        messages.append('A sole proprietor may have one campaign.')
    if brand._number_count() > 1:
        messages.append('A sole proprietor may have one number.')
    return messages


def br_11(ctx, brand):
    if brand.registry_state != 'vetted_verified':
        return ['No vetting is recorded, so throughput starts at the lowest tier.']
    return []


def cr_01(ctx, brand):
    if brand.registration_route == 'voicetel_csp' and not brand.attest_csp_of_record:
        return ['Confirm that VoiceTel is the CSP of record for this brand, or register through the provider portal.']
    return []


# --------------------------------------------------------------------------
# campaign
# --------------------------------------------------------------------------

def br_10(ctx, campaign):
    brand = campaign.brand_id
    if not brand or brand.registry_state in VERIFIED_STATES:
        return []
    if not ctx.strict and campaign._brand_in_plan():
        return []
    return ['The brand is not verified yet (%s).' % (brand.registry_state or 'draft')]


def cp_01(ctx, campaign):
    messages = []
    if not campaign.brand_id:
        messages.append('Pick the brand.')
    if campaign.use_case not in USE_CASES:
        messages.append('Pick a use case from the registry list.')
    return messages


def cp_02(ctx, campaign):
    messages = []
    count = len(_sentences(campaign.description))
    if not 2 <= count <= 4:
        messages.append('The description needs 2 to 4 sentences (it has %d).' % count)
    if not _contains(campaign.description, _brand_name(campaign)):
        messages.append('The description must name the brand.')
    return messages


def cp_03(ctx, campaign):
    samples = _samples(campaign)
    messages = []
    if not 2 <= len(samples) <= 5:
        messages.append('Give 2 to 5 sample messages (there are %d).' % len(samples))
    for index, text in enumerate(samples, 1):
        if not 20 <= len(text) <= 1024:
            messages.append('Sample %d must be 20 to 1024 characters.' % index)
        if TEST_SAMPLE_RE.search(text):
            messages.append('Sample %d reads like a test message.' % index)
    if campaign.use_case == 'MIXED':
        needed = min(len(_sub_use_cases(campaign)), 5)
        if len(samples) < needed:
            messages.append('A mixed campaign needs a sample for each of its %d sub use cases.' % needed)
    return messages


def cp_04(ctx, campaign):
    name = _brand_name(campaign)
    return ['Sample %d does not name the brand.' % index
            for index, text in enumerate(_samples(campaign), 1) if not _contains(text, name)]


def cp_05(ctx, campaign):
    if not any(STOP_RE.search(text) for text in _samples(campaign)):
        return ['No sample message tells people to reply STOP.']
    return []


def cp_06(ctx, campaign):
    flow = campaign.message_flow or ''
    messages = []
    if not 40 <= len(flow) <= 4096:
        messages.append('The message flow must be 40 to 4096 characters.')
    if not OPT_IN_METHOD_RE.search(flow):
        messages.append('The message flow does not say how people opt in.')
    return messages


def cp_07(ctx, campaign):
    flow = campaign.message_flow or ''
    if not (URL_RE.search(flow) or WEB_OPTIN_RE.search(flow) or campaign.optin_published):
        return []
    url = campaign.optin_url
    if not url:
        return ['The opt-in page address is not available.']
    messages = []
    if url not in flow:
        messages.append('The message flow does not contain the opt-in page address.')
    if urlsplit(url).scheme != 'https':
        messages.append('The opt-in page address must start with https://.')
    else:
        page = ctx.page(url)
        if not page.ok:
            messages.append('The opt-in page did not answer (%s).' % (page.error or 'status %s' % page.status))
    return messages


def cp_08(ctx, campaign):
    flow = campaign.message_flow or ''
    if not VERBAL_RE.search(flow):
        return []
    brand_ok = _contains(flow, _brand_name(campaign))
    parts = (
        (brand_ok, 'the brand'),
        (bool(campaign.frequency_text) and _contains(flow, campaign.frequency_text), 'the message frequency'),
        (bool(re.search(r'(?i)rates', flow)), 'message and data rates'),
        (bool(STOP_RE.search(flow)), 'STOP'),
        (bool(HELP_RE.search(flow)), 'HELP'),
        (bool(re.search(r'(?i)privacy|terms', flow)), 'the privacy policy or terms'),
    )
    missing = [label for ok, label in parts if not ok]
    return ['The verbal opt-in script does not mention %s.' % ', '.join(missing)] if missing else []


def cp_09(ctx, campaign):
    text = campaign.help_message or ''
    messages = []
    if not _contains(text, _brand_name(campaign)):
        messages.append('The HELP message does not name the brand.')
    messages += ['The HELP message: ' + m[0].lower() + m[1:]
                 for m in _care_contact(text, campaign.brand_id.email)]
    return messages


def cp_10(ctx, campaign):
    text = campaign.optout_message or ''
    messages = []
    if not _contains(text, _brand_name(campaign)):
        messages.append('The STOP confirmation does not name the brand.')
    if not re.search(r'(?i)no (more|further) messages', text):
        messages.append('The STOP confirmation must say no more messages will be sent.')
    return messages


def cp_11(ctx, campaign):
    optout = _keywords(campaign.optout_keywords)
    messages = []
    if 'STOP' not in optout:
        messages.append('The opt-out keywords must include STOP.')
    extra = sorted(optout - OPT_OUT_KEYWORDS)
    if extra:
        messages.append('Unsupported opt-out keywords: %s.' % ', '.join(extra))
    if 'HELP' not in _keywords(campaign.help_keywords):
        messages.append('The help keywords must include HELP.')
    return messages


def cp_12(ctx, campaign):
    text = campaign.optin_message or ''
    parts = (
        (_contains(text, _brand_name(campaign)), 'the brand'),
        (_contains(text, campaign.program_name), 'the program name'),
        (bool(campaign.frequency_text) and _contains(text, campaign.frequency_text), 'the message frequency'),
        (bool(RATES_RE.search(text)), 'message and data rates'),
        (bool(HELP_RE.search(text)), 'HELP'),
        (bool(STOP_RE.search(text)), 'STOP'),
    )
    missing = [label for ok, label in parts if not ok]
    return ['The opt-in confirmation does not mention %s.' % ', '.join(missing)] if missing else []


def cp_13(ctx, campaign):
    text = '\n'.join(_samples(campaign))
    messages = []
    if bool(URL_RE.search(text)) != bool(campaign.embedded_link):
        messages.append('The embedded link flag does not match the samples.')
    if bool(PHONE_IN_TEXT_RE.search(text)) != bool(campaign.embedded_phone):
        messages.append('The embedded phone flag does not match the samples.')
    return messages


def cp_14(ctx, campaign):
    hosts = set()
    for url in URL_RE.findall('\n'.join(_samples(campaign))):
        host = (urlsplit(url).hostname or '').lower()
        if host in SHORTENERS:
            hosts.add(host)
    return ['A sample uses the link shortener %s.' % host for host in sorted(hosts)]


def cp_15(ctx, campaign):
    text = _all_text(campaign)
    messages = []
    if REFUSED_RE.search(text) or campaign.affiliate_marketing:
        messages.append('Debt collection, lead generation and affiliate marketing are refused by the carriers.')
    lending = bool(LENDING_RE.search(text))
    if lending != bool(campaign.direct_lending):
        messages.append('Direct lending must be marked exactly when the text talks about loans, lending or credit.')
    return messages


def cp_16(ctx, campaign):
    text = _all_text(campaign)
    page = _page(ctx, campaign.brand_id.website)
    if page:
        text += '\n' + page.text
    found = sorted({m.group(0).lower() for m in PROHIBITED_RE.finditer(text)})
    return ['Prohibited content: %s.' % ', '.join(found)] if found else []


def cp_17(ctx, campaign):
    found = sorted({m.group(0).lower() for m in AGE_GATED_RE.finditer(_all_text(campaign))})
    if found and not campaign.age_gated:
        return ['The text mentions %s, so mark the campaign age-gated.' % ', '.join(found)]
    return []


def cp_18(ctx, campaign):
    text = _all_text(campaign)
    use = {campaign.use_case} | set(_sub_use_cases(campaign))
    messages = []
    if CHARITY_RE.search(text) and not use & {'CHARITY', 'MIXED'}:
        messages.append('The text reads like fundraising but the use case is not CHARITY or MIXED.')
    if POLITICAL_RE.search(text) and not use & {'POLITICAL', 'MIXED'}:
        messages.append('The text reads like politics but the use case is not POLITICAL or MIXED.')
    if PROMO_RE.search(text) and not use & {'MARKETING', 'MIXED'}:
        messages.append('The text reads like a promotion but the use case is not MARKETING or MIXED.')
    return messages


def cp_19(ctx, campaign):
    text = campaign.description or ''
    messages = []
    if campaign.use_case == 'CHARITY':
        if not EIN_IN_TEXT_RE.search(text):
            messages.append('A charity description must name its EIN.')
        if not WEBSITE_IN_TEXT_RE.search(text):
            messages.append('A charity description must name its website.')
    if campaign.use_case == 'POLITICAL':
        if not FEC_RE.search(text):
            messages.append('A political description must name its FEC committee ID.')
        if not WEBSITE_IN_TEXT_RE.search(text):
            messages.append('A political description must name its website.')
    return messages


def cp_20(ctx, campaign):
    messages = []
    for label, url in (('privacy policy', campaign.privacy_policy_url), ('terms', campaign.terms_url)):
        if not url:
            messages.append('The %s address is not set.' % label)
            continue
        page = ctx.page(url)
        if not page.ok:
            messages.append('The %s page did not answer (%s).' % (label, page.error or 'status %s' % page.status))
    return messages


def cp_21(ctx, campaign):
    if campaign.use_case != 'MIXED':
        return []
    messages = ['A mixed campaign draws more scrutiny and gets lower throughput.']
    if not 2 <= len(_sub_use_cases(campaign)) <= 5:
        messages.append('A mixed campaign needs 2 to 5 sub use cases.')
    return messages


def cp_22(ctx, campaign):
    messages = []
    if campaign._duplicate_count():
        messages.append('Another campaign of this brand has the same use case and description.')
    if len(campaign._attached_e164s()) > MAX_NUMBERS_PER_CAMPAIGN and not campaign.number_pool:
        messages.append('More than 49 numbers need the number pool setting.')
    return messages


def cp_24(ctx, campaign):
    if campaign.decline_count < 5:
        return []
    reasons = [line for line in (campaign.decline_reasons or '').splitlines() if line.strip()]
    if len(reasons) < campaign.decline_count:
        return ['Record the reason for each of the %d earlier declines before submitting again.' % campaign.decline_count]
    return []


# --------------------------------------------------------------------------
# public pages, read through the campaign
# --------------------------------------------------------------------------

def pg_01(ctx, campaign):
    url = campaign.privacy_policy_url
    if not url:
        return []
    if urlsplit(url).scheme != 'https':
        return ['The privacy address must start with https://.']
    page = ctx.page(url)
    if not page.ok:
        return []
    messages = []
    if '/login' in page.url:
        messages.append('The privacy page asks people to sign in.')
    if _host(page.url) != _host(campaign.brand_id.website):
        messages.append('The privacy page is not on the brand website host.')
    return messages


def pg_02(ctx, campaign):
    page = _page(ctx, campaign.privacy_policy_url)
    if page and not PRIVACY_NO_SHARE_RE.search(page.text):
        return ['The privacy page does not say mobile information is never shared with third parties or '
                'affiliates for marketing or promotional purposes.']
    return []


def pg_03(ctx, campaign):
    page = _page(ctx, campaign.privacy_policy_url)
    if not page:
        return []
    messages = []
    if not PRIVACY_EXCLUDE_RE.search(page.text):
        messages.append('The privacy page does not exclude text opt-in data from other sharing.')
    if 'affiliate' not in page.text.lower():
        messages.append('The privacy page does not name affiliates.')
    return messages


def pg_04(ctx, campaign):
    page = _page(ctx, campaign.privacy_policy_url)
    if not page:
        return []
    text = page.text
    parts = (
        (re.search(r'(?i)reply\s+stop', text), 'how to reply STOP'),
        (re.search(r'(?i)(message|msg)s?\s+(types|frequency)|frequency', text), 'message types and frequency'),
        (re.search(r'(?i)retain|retention', text), 'a retention period'),
        (EMAIL_RE.search(text) or PHONE_IN_TEXT_RE.search(text), 'a contact address'),
    )
    missing = [label for ok, label in parts if not ok]
    return ['The privacy page does not give %s.' % ', '.join(missing)] if missing else []


def pg_05(ctx, campaign):
    privacy = _normal_url(campaign.privacy_policy_url)
    if not privacy:
        return []
    messages = []
    for label, url in (('opt-in', campaign.optin_url), ('terms', campaign.terms_url)):
        page = _page(ctx, url)
        if not page:
            continue
        links = [_normal_url(href) for href in re.findall(r'href=["\']([^"\']+)["\']', page.html)
                 if 'privacy' in href.lower()]
        if privacy not in links:
            messages.append('The %s page does not link the privacy page the campaign uses.' % label)
        elif any(link != privacy for link in links):
            messages.append('The %s page links a second privacy address.' % label)
    return messages


def pg_06(ctx, campaign):
    if campaign._send_use_case() not in ('marketing', 'mixed'):
        return []
    messages = []
    for label, url in (('privacy', campaign.privacy_policy_url), ('terms', campaign.terms_url)):
        page = _page(ctx, url)
        if page and NOT_FOR_MARKETING_RE.search(page.text):
            messages.append('The %s page says texting is never for marketing, but this campaign is.' % label)
    return messages


def tm_01(ctx, campaign):
    page = _page(ctx, campaign.terms_url)
    if not page:
        return []
    messages = []
    if not _contains(page.text, _brand_name(campaign)):
        messages.append('The terms page does not name the brand.')
    if not _contains(page.text, campaign.program_name):
        messages.append('The terms page does not name the program.')
    if not FREQUENCY_RE.search(page.text):
        messages.append('The terms page does not state the message frequency.')
    return messages


def tm_02(ctx, campaign):
    page = _page(ctx, campaign.terms_url)
    if page and not re.search(r'(?i)message and data rates may apply', page.text):
        return ['The terms page does not say message and data rates may apply.']
    return []


def tm_03(ctx, campaign):
    page = _page(ctx, campaign.terms_url)
    if not page:
        return []
    messages = []
    if not STOP_RE.search(page.text) or not HELP_RE.search(page.text):
        messages.append('The terms page does not give both STOP and HELP instructions.')
    messages += ['The terms page: ' + m[0].lower() + m[1:] for m in _care_contact(page.text)]
    return messages


def tm_04(ctx, campaign):
    page = _page(ctx, campaign.terms_url)
    if page and not NOT_CONDITION_RE.search(page.text):
        return ['The terms page does not say consent is not a condition of purchase.']
    return []


def tm_05(ctx, campaign):
    page = _page(ctx, campaign.terms_url)
    if not page:
        return []
    messages = []
    privacy = _normal_url(campaign.privacy_policy_url)
    links = [_normal_url(href) for href in re.findall(r'href=["\']([^"\']+)["\']', page.html)]
    if privacy and privacy not in links:
        messages.append('The terms page does not link the privacy page.')
    if not re.search(r'(?i)same (phone )?number', page.text):
        messages.append('The terms page does not say opt-in and opt-out happen on the same number.')
    return messages


def tm_06(ctx, campaign):
    page = _page(ctx, campaign.terms_url)
    if not page:
        return []
    messages = []
    if _negated_share(page.text):
        messages.append('The terms page says information is shared with third parties for marketing.')
    if not re.search(r'(?i)<(html|body|p|div)\b', page.html):
        messages.append('The terms are not served as a page.')
    return messages


# --------------------------------------------------------------------------
# opt-in form, read through the campaign
# --------------------------------------------------------------------------

_VOID_TAGS = frozenset({'input', 'br', 'img', 'meta', 'link', 'hr', 'area', 'base', 'col', 'source', 'wbr'})


class _Node:
    """One element of a parsed page: just what the opt-in rules read."""

    def __init__(self, tag, attrs, parent):
        self.tag = tag
        self.attrs = attrs
        self.parent = parent
        self.children = []
        self.text = ''

    def descendants(self):
        for child in self.children:
            yield child
            yield from child.descendants()

    def text_content(self):
        return self.text + ''.join(child.text_content() for child in self.children)

    def links(self):
        return [n.attrs.get('href') or '' for n in self.descendants() if n.tag == 'a']


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node('#root', {}, None)
        self.current = self.root

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, dict(attrs), self.current)
        self.current.children.append(node)
        if tag not in _VOID_TAGS:
            self.current = node

    def handle_startendtag(self, tag, attrs):
        self.current.children.append(_Node(tag, dict(attrs), self.current))

    def handle_endtag(self, tag):
        node = self.current
        while node is not None and node.tag != tag:
            node = node.parent
        if node is not None and node.parent is not None:
            self.current = node.parent

    def handle_data(self, data):
        self.current.text += data


def _parse(markup):
    builder = _TreeBuilder()
    builder.feed(markup or '')
    builder.close()
    return builder.root


def _form_parts(page):
    root = _parse(page.html)
    nodes = list(root.descendants())
    tel = [n for n in nodes if n.tag == 'input' and n.attrs.get('type') == 'tel']
    forms = [n for n in nodes if n.tag == 'form' and any(
        d.tag == 'input' and d.attrs.get('type') == 'tel' for d in n.descendants())]
    boxes = [n for n in nodes if n.tag == 'input' and n.attrs.get('type') == 'checkbox']
    return tel, forms, boxes


def _is_sms_box(box):
    label = ((box.attrs.get('name') or '') + ' ' + (box.attrs.get('id') or '')).lower()
    return 'sms' in label or 'consent' in label


def _container(box):
    """The nearest enclosing element whose text carries the STOP instruction."""
    node = box.parent
    while node is not None and node.tag not in ('form', '#root'):
        if STOP_RE.search(node.text_content()):
            return node
        node = node.parent
    return box.parent


def of_01(ctx, campaign):
    page = _page(ctx, campaign.optin_url)
    if not page:
        return []
    tel, _forms, boxes = _form_parts(page)
    messages = []
    if not tel:
        messages.append('The opt-in form has no phone field.')
    sms_boxes = [b for b in boxes if _is_sms_box(b)]
    if not sms_boxes:
        messages.append('The opt-in form has no SMS consent checkbox.')
    for box in sms_boxes:
        if 'checked' in box.attrs:
            messages.append('The SMS consent checkbox is already checked.')
        if 'required' in box.attrs:
            messages.append('The SMS consent checkbox is required.')
    return messages


def of_02(ctx, campaign):
    page = _page(ctx, campaign.optin_url)
    if not page:
        return []
    _tel, forms, boxes = _form_parts(page)
    messages = []
    if len(forms) > 1:
        messages.append('The opt-in page has more than one form.')
    if any('terms' in ((b.attrs.get('name') or '') + ' ' + (b.attrs.get('id') or '')).lower()
           for b in boxes if _is_sms_box(b)):
        messages.append('The SMS consent checkbox is combined with the terms checkbox.')
    return messages


def of_03(ctx, campaign):
    page = _page(ctx, campaign.optin_url)
    if not page:
        return []
    _tel, _forms, boxes = _form_parts(page)
    sms = [b for b in boxes if _is_sms_box(b)]
    if not sms:
        return []
    container = _container(sms[0])
    text = container.text_content()
    links = [_normal_url(href) for href in container.links()]
    privacy = _normal_url(campaign.privacy_policy_url)
    terms = _normal_url(campaign.terms_url)
    parts = (
        (_contains(text, _brand_name(campaign)), 'the brand'),
        (bool(FREQUENCY_RE.search(text)), 'the message frequency'),
        (bool(RATES_RE.search(text)), 'message and data rates'),
        (bool(STOP_RE.search(text)), 'STOP'),
        (bool(HELP_RE.search(text)), 'HELP'),
        (bool(NOT_CONDITION_RE.search(text)), 'that consent is not a condition of purchase'),
        (bool(privacy) and privacy in links, 'a link to the privacy page'),
        (bool(terms) and terms in links, 'a link to the terms'),
    )
    missing = [label for ok, label in parts if not ok]
    return ['The text beside the SMS checkbox does not mention %s.' % ', '.join(missing)] if missing else []


def of_05(ctx, campaign):
    if ctx.keyword_replies_enabled():
        return []
    return ['The opt-in confirmation is not sent from Odoo while keyword replies are off.']


# --------------------------------------------------------------------------
# number requests
# --------------------------------------------------------------------------

def nr_01(ctx, request):
    if request.action == 'attach' and request.e164 and not request._owns_number():
        return ['This number is not recorded as bought or present in the carrier numbers.']
    return []


def nr_02(ctx, request):
    if request.action != 'attach' or not request.campaign_id:
        return []
    campaign = request.campaign_id
    attached = campaign._attached_e164s()
    count = len(attached) + (0 if request.e164 in attached else 1)
    if count > MAX_NUMBERS_PER_CAMPAIGN and not campaign.number_pool:
        return ['A campaign takes at most 49 numbers unless it uses the number pool.']
    return []


def nr_03(ctx, request):
    if request.action != 'attach' or not request.campaign_id:
        return []
    campaign = request.campaign_id
    brand = campaign.brand_id
    messages = []
    if ctx.strict:
        allowed = ['approved'] + (['in_review'] if request.carrier == 'voicetel' else [])
        if campaign.registry_state not in allowed:
            messages.append('The campaign is %s, so numbers cannot be attached yet.' % campaign.registry_state)
        if brand and brand.registry_state not in VERIFIED_STATES:
            messages.append('The brand is not verified yet.')
    if brand and brand.entity_type == 'SOLE_PROPRIETOR' and len(campaign._attached_e164s()) >= 1 \
            and request.e164 not in campaign._attached_e164s():
        messages.append('A sole proprietor may attach one number.')
    return messages


def nr_04(ctx, request):
    if request.action not in ('order', 'attach'):
        return []
    found = sorted({npa for npa in request._npas() if npa in TOLL_FREE_NPAS})
    if found:
        return ['Toll-free numbers (%s) are not supported yet: toll-free verification is not part of this release.'
                % ', '.join(found)]
    return []


def nr_05(ctx, request):
    message = request._cap_failure()
    return [message] if message else []


def nr_07(ctx, request):
    if request.action == 'release':
        return ['Releasing a number cannot be undone.']
    return []


RULES = (
    Rule('BR-01', 'brand', 'block',
         'https://developers.telnyx.com/docs/messaging/10dlc/brand-registration (Entity types)', br_01),
    Rule('BR-02', 'brand', 'block', 'Telnyx brand reference (Identifier formats); Twilio a2p-10dlc', br_02),
    Rule('BR-03', 'brand', 'block', 'Telnyx brand reference (Required fields, Verticals)', br_03),
    Rule('BR-04', 'brand', 'block', 'Telnyx brand reference (Optional fields)', br_04),
    Rule('BR-05', 'brand', 'block', 'Ringlogix codes 1100, 1101, 1103, 1003, 1004, 807', br_05),
    Rule('BR-06', 'brand', 'warn', 'Ringlogix code 713', br_06),
    Rule('BR-07', 'brand', 'block', 'Telnyx brand reference (Other constraints); Ringlogix 711', br_07),
    Rule('BR-08', 'brand', 'block', 'Ringlogix code 710', br_08),
    Rule('BR-09', 'brand', 'warn', 'Telnyx brand reference; Ringlogix 6100, 801, 802', br_09),
    Rule('BR-10', 'campaign', 'block',
         'VoiceTel 10DLC page; Telnyx brand reference (identityStatus)', br_10),
    Rule('BR-11', 'brand', 'warn', 'Telnyx brand reference (Vetting score tiers)', br_11),
    Rule('CR-01', 'brand', 'block',
         "Commercial split 14468; VoiceTel CSP spec 7.8.0 campaignBuilder 'charged to the CSP account'; R1 question 1",
         cr_01),
    Rule('CP-01', 'campaign', 'block', 'Telnyx campaign reference (Use Cases)', cp_01),
    Rule('CP-02', 'campaign', 'block', 'Telnyx campaign reference; Ringlogix 2002-2006', cp_02),
    Rule('CP-03', 'campaign', 'block',
         'Telnyx campaign reference (Sample Message Rules); CSP spec sample1-5 20-1024; Ringlogix 8102', cp_03),
    Rule('CP-04', 'campaign', 'block', 'Ringlogix codes 8101, 6012', cp_04),
    Rule('CP-05', 'campaign', 'block', 'Ringlogix 8100; Telnyx campaign reference', cp_05),
    Rule('CP-06', 'campaign', 'block',
         'Ringlogix 2100, 804, 3001A; CTIA 5.1.1; CSP spec messageFlow 40-4096', cp_06),
    Rule('CP-07', 'campaign', 'block', 'Ringlogix 2103, 2104, 2120, 3011A', cp_07),
    Rule('CP-08', 'campaign', 'block', 'Ringlogix 2105-2112, 2119', cp_08),
    Rule('CP-09', 'campaign', 'block', 'Ringlogix 6007-6009', cp_09),
    Rule('CP-10', 'campaign', 'block', 'Ringlogix 5100-5102, 6010, 6011; CTIA 5.1.3', cp_10),
    Rule('CP-11', 'campaign', 'block', 'Ringlogix 5101, 5103; CTIA 5.1.3', cp_11),
    Rule('CP-12', 'campaign', 'block', 'CTIA 5.1.2.1; Ringlogix 5104-5108, 6001-6006', cp_12),
    Rule('CP-13', 'campaign', 'block', 'Ringlogix 3105, 3106', cp_13),
    Rule('CP-14', 'campaign', 'block', 'Ringlogix 6013; CTIA 5.3.2', cp_14),
    Rule('CP-15', 'campaign', 'block',
         'Ringlogix 3100-3103, 3107, 7002, 7004, 7010, 708, 709, 712', cp_15),
    Rule('CP-16', 'campaign', 'block', 'Ringlogix 4100, 701-705, 7001, 7003, 7005, 7008, 7012; CTIA 5.3.1', cp_16),
    Rule('CP-17', 'campaign', 'block', 'Ringlogix 1001, 3010A, 3010B, 702, 706, 707; CTIA 5.3.1', cp_17),
    Rule('CP-18', 'campaign', 'warn',
         'Ringlogix 8001-8004 (severity lowered from block: a keyword heuristic gives false positives; '
         'a manager accepts with a reason)', cp_18),
    Rule('CP-19', 'campaign', 'block', 'Ringlogix 9001, 9002', cp_19),
    Rule('CP-20', 'campaign', 'block', 'Ringlogix 7100-7105, 852; Telnyx privacy article', cp_20),
    Rule('CP-21', 'campaign', 'warn', 'Telnyx campaign reference; aggregator summaries', cp_21),
    Rule('CP-22', 'campaign', 'block', 'Ringlogix 6101, 2001', cp_22),
    Rule('CP-24', 'campaign', 'warn', 'Ringlogix 808', cp_24),
    Rule('PG-01', 'page', 'block', 'Telnyx privacy article; Ringlogix 7101, 7102', pg_01),
    Rule('PG-02', 'page', 'block', 'Zoho 10DLC page; Telnyx privacy article; Ringlogix 7103, 805; CTIA 5.2.1', pg_02),
    Rule('PG-03', 'page', 'warn', 'Telnyx privacy article; Customer.io privacy guide', pg_03),
    Rule('PG-04', 'page', 'warn', 'Customer.io SMS privacy guide; Telnyx privacy article', pg_04),
    Rule('PG-05', 'page', 'block', 'Zoho consistency section; aggregator summaries', pg_05),
    Rule('PG-06', 'page', 'block', 'CTIA 5.1.1 consistency', pg_06),
    Rule('TM-01', 'page', 'block', 'Ringlogix 3005A, 2110', tm_01),
    Rule('TM-02', 'page', 'block', 'Ringlogix 3006A, 2111; CTIA 5.1.2.1', tm_02),
    Rule('TM-03', 'page', 'block', 'Ringlogix 3003A, 3004A; CTIA 5.1.1', tm_03),
    Rule('TM-04', 'page', 'block', '47 CFR 64.1200(f)(9); Fla. Stat. 501.059(1)(g); Ringlogix 803', tm_04),
    Rule('TM-05', 'page', 'block', 'Zoho 10DLC page; Ringlogix 3007A', tm_05),
    Rule('TM-06', 'page', 'block', 'Zoho 10DLC page; aggregator summaries', tm_06),
    Rule('OF-01', 'opt_in_form', 'block',
         'Ringlogix 3001B, 3012B, 803, 806; 47 CFR 64.1200(f)(9)', of_01),
    Rule('OF-02', 'opt_in_form', 'block', 'Ringlogix 3012A; CTIA 5.1.2.2', of_02),
    Rule('OF-03', 'opt_in_form', 'block', 'Ringlogix 2113-2118, 3001B-3008B; CTIA 5.1.1', of_03),
    Rule('OF-05', 'opt_in_form', 'warn', 'CTIA 5.1.2.1', of_05),
    Rule('NR-01', 'number_request', 'block', 'CTIA 5.4', nr_01),
    Rule('NR-02', 'number_request', 'block', 'CTIA 5.5.2; Ringlogix 6101', nr_02),
    Rule('NR-03', 'number_request', 'block',
         'Telnyx campaign and brand references; VoiceTel attach description (202 pending until approved)', nr_03),
    Rule('NR-04', 'number_request', 'block',
         'VoiceTel 10DLC page (Registration Rules); Twilio TFV doc', nr_04),
    Rule('NR-05', 'number_request', 'block', 'Operator policy', nr_05),
    Rule('NR-07', 'number_request', 'warn',
         "VoiceTel v2.2 numbersRelease ('cannot be re-assigned', 409 while porting)", nr_07),
)

RULES_BY_CODE = {rule.code: rule for rule in RULES}

# Which rule kinds each model's records are evaluated against.
APPLIES_TO = {
    'connect.provisioning.brand': frozenset({'brand'}),
    'connect.provisioning.campaign': frozenset({'campaign', 'page', 'opt_in_form'}),
    'connect.provisioning.request': frozenset({'number_request'}),
}
