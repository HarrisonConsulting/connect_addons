import hashlib
import hmac
import json
import re
from urllib.parse import urlsplit
from xml.etree.ElementTree import Element, SubElement, fromstring, tostring
from .client import ProviderError, call_uuid, wire
from .dial_policy import DEFAULT_RING, DEFAULT_TALK, refusal
from .route import falls_through
from . import wire as carrier

# Script-fetch parameter that carries the call UUID.
CALL_KEY = 'session_id'
# How often one application's script fetches may cost a GET to the carrier, and how many
# one call's fetches may cost at each stage of its life.
SCRIPT_GETS_PER_MINUTE = 120
# The most a script fetch may carry: keys, and a key's and a value's length.
FETCH_KEYS = 24
STAGE_FETCHES = 3
# How long Connect waits past each limit before acting on its own, in seconds.
DEADLINE_GRACE = 30  # A call past its limits is told to end.
NO_CALL_GRACE = 60  # A call nobody ever named is closed, since nothing can be asked about it.
WATCHDOG_GRACE = 900  # A call the carrier will not confirm is closed without an answer.
UNREADABLE_ENDING = 'unreadable'
# How long a parked caller may wait for the carrier to confirm the call, and how soon Connect asks again, in seconds.
CONFIRM_SECONDS = 20
CONFIRM_RETRY = 2
# How long a held caller hears ringing before the carrier fetches the script again, in seconds.
HOLD_SECONDS = 2
# How long past a held caller's window its fetch is still answered, and the look waits before refusing it, in seconds:
# a fetch the last hold sent is on its way when the window closes, and its GET may take the whole of its budget.
HELD_GRACE = 10
# The status the carrier answers a GET of an incoming call with until the call's script has answered it.
SCRIPT_PENDING = 422
# The conference attribute that bounds how long a caller stays in a room. See ring_room.
ROOM_BOUND = 'max-call-duration'
# How many forwards the stored route may ring per application per hour, while Connect cannot answer.
STORED_FORWARDS_PER_HOUR = 4
# How long a browser's one-time join token stays good after Accept, in seconds.
JOIN_SECONDS = 20
# What a browser seat is called on the carrier's side: one per person.
BROWSER_IDENTITY = 'browser-%d'
# The carrier's browser socket: the default host, and the regional hosts by the plan's region.
WSS_DEFAULT = 'wss://webrtc.apidaze.io:4062'
REGION_HOSTS = {'US-EAST': 'us1', 'US-WEST': 'us2', 'EU-CENTRAL': 'eu1', 'EU-WEST': 'eu2', 'AP-SOUTHEAST': 'ap1'}
# A SIP address as the carrier shows one: user@domain, with no scheme and no parameters.
SIP_ADDRESS = r'[A-Za-z0-9_.+-]{1,64}@[A-Za-z0-9.-]{1,190}'


def digest(value):
    return hashlib.sha256(value.encode('ascii')).hexdigest()


def token(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[A-Za-z0-9_-]{43,128}', value))


def matches(value, hashed):
    return token(value) and bool(hashed) and hmac.compare_digest(digest(value), hashed)


def script_ending(params):
    """What a fetch says about how the call ended, in a safe form, or an empty string.

    Anyone holding the script address could send this. It may stop a dial and be written down,
    and it decides nothing else.
    """
    status = params.get('bridge_status')
    if status:
        return status if isinstance(status, str) and re.fullmatch(r'[A-Za-z_]{1,32}', status) else UNREADABLE_ENDING
    return 'exiting' if params.get('exiting') else ''


def xml(destination=None, talk=DEFAULT_TALK, caller=None, ring=DEFAULT_RING):
    """Dial at most once, or just hang up.

    The dial always states how long it may ring and how long it may run.
    """
    root = Element('document')
    work = SubElement(root, 'work')
    if destination:
        attributes = {'timeout': str(max(1, int(ring))), 'max-call-duration': str(max(1, int(talk)))}
        if caller:
            attributes['caller-id-number'] = wire(caller)
        dial = SubElement(work, 'dial', attributes)
        SubElement(dial, 'number').text = wire(destination)
    SubElement(work, 'hangup')
    return tostring(root, encoding='unicode')


def inbound_number(value):
    """The number a fetch says was called, in E.164, or None. It is a claim until a GET agrees.

    As with listed numbers, ten digits with no plus are not guessed at.
    """
    if (not isinstance(value, str) or not re.fullmatch(r'\+?[1-9][0-9]{7,14}', value)
            or re.fullmatch(r'[0-9]{10}', value)):
        return None
    return value if value.startswith('+') else '+' + value


def carrier_digits(value):
    """A number a carrier GET reports, as bare digits, or None. One leading plus is allowed and dropped.

    The call GET carries the number with a plus; wire() sends it without. Nothing else is relaxed:
    the rest must still be digits, so a second plus, spaces or letters never match.
    """
    if not isinstance(value, str):
        return None
    digits = value[1:] if value.startswith('+') else value
    return digits if re.fullmatch(r'[0-9]+', digits) else None


def verified_inbound(raw, sid, called):
    """Whether a GET of SID, under this application's own credentials, says it is a live call to CALLED.

    An outbound call never passes: the same field holds its nonce. See tools/wire.py.
    """
    return (isinstance(raw, dict) and raw.get(carrier.CALL_UUID) == call_uuid(sid)
            and raw.get(carrier.STATUS) == carrier.INBOUND_LIVE
            and carrier_digits(raw.get(carrier.INBOUND_CALLED)) == wire(called))


def in_room(raw, sid, room):
    """Whether a GET of SID says that call is held in ROOM, the conference only this call's script named.

    Such a call is safe to end: it is the one Connect parked, whoever placed it.
    """
    if not isinstance(raw, dict) or not room or raw.get(carrier.CALL_UUID) != call_uuid(sid):
        return False
    return room in re.split(r'[^0-9a-fA-F]+', str(raw.get(carrier.PARKED_ROOM) or ''))


def parked_inbound(raw, sid, room):
    """Whether a GET of SID says it is a live call from the telephone network, held in ROOM.

    The fetch that parked it named the number called, and only the bearer made that fetch count. Anyone
    holding the browser key can also make the carrier fetch, with any number named, but such a call is
    not from a trunk, so it never passes.
    """
    return (in_room(raw, sid, room) and raw.get(carrier.STATUS) == carrier.INBOUND_LIVE
            and str(raw.get(carrier.SOURCE) or '').startswith(carrier.TRUNK))


def inbound_caller(raw):
    """Who a verified GET says is calling, in E.164, or an empty string. Nothing dials it."""
    value = raw.get(carrier.INBOUND_CALLER)
    digits = carrier_digits(value)
    if digits and re.fullmatch(r'[1-9][0-9]{7,14}', digits):
        return '+' + digits
    return ''


def inbound_step(called, ring, talk, seats=(), numbers=(), last=True):
    """Ring these SIP phones and numbers together, one step of an incoming call and never more than one.

    Each phone shows the number that was called, so the caller's claimed number is never
    presented onward. The script holds no address, token or caller and only this step, so
    a stranger who somehow read it could only learn the phones already being rung.

    The last step hangs up. Any other leaves the hangup out, which sends the carrier back for
    what comes next, saying how the dial went in bridge_status.
    """
    root = Element('document')
    work = SubElement(root, 'work')
    dial = SubElement(work, 'dial', {'timeout': str(max(1, int(ring))), 'max-call-duration': str(max(1, int(talk))),
                                     'caller-id-number': wire(called)})
    for seat in seats:
        SubElement(dial, 'sipaccount').text = sip_address(seat)
    for phone in numbers:
        SubElement(dial, 'number').text = wire(phone)
    if last:
        SubElement(work, 'hangup')
    return tostring(root, encoding='unicode')


def browser_identity(user_id):
    """The identity of one person's browser seat. It names the person and nobody else."""
    return BROWSER_IDENTITY % int(user_id)


def wss_url(region):
    """The carrier's browser socket for a plan's region."""
    host = REGION_HOSTS.get(region)
    return 'wss://webrtc.%s.apidaze.io:4062' % host if host else WSS_DEFAULT


def park(room):
    """Hold the caller in a private conference until a person's browser joins it, with ringing to hear."""
    root = Element('document')
    work = SubElement(root, 'work')
    SubElement(work, 'ringback')
    SubElement(work, 'conference').text = room
    SubElement(work, 'hangup')
    return tostring(root, encoding='unicode')


def hold(seconds=HOLD_SECONDS):
    """Hold the caller with ringing for SECONDS, then end with no hangup, so the carrier fetches the script again.

    A call's first fetch gets this. The carrier answers a GET of an incoming call 422 until its script has
    answered it, so the first fetch dials nothing and names nothing, and the fetch that follows is the one a
    GET can confirm. The script holds no room, number or address.

    Built from the documented script verbs and not yet proven on the carrier. The lab has to confirm, on the
    bench application: that <ringback/> then <wait> holds a call from the telephone network for SECONDS; that
    a GET of the call after it reads the call (not 422) with `callstate` ACTIVE, which verified_inbound needs,
    though ringing alone may leave the call unanswered; and that a script ending without <hangup> brings one
    more fetch for the same session_id, carrying no bridge_status.
    """
    root = Element('document')
    work = SubElement(root, 'work')
    SubElement(work, 'ringback')
    SubElement(work, 'wait').text = str(max(1, int(seconds)))
    return tostring(root, encoding='unicode')


def ring_room(room, seconds):
    """Hold the caller in ROOM with ringing for at most SECONDS, then end with no hangup, so the carrier fetches again.

    A browser step with another step after it gets this in place of park(): its ring ends at the carrier, and
    the fetch that follows moves the call on when nobody joined, or puts the caller back in the room when
    someone did.

    Built from the documented script verbs and not yet proven on the carrier. The lab has to confirm: that
    <conference> honours a bound under ROOM_BOUND and lets the caller go at it; that the script then goes on
    without <hangup>, so the carrier fetches again for the same session_id; what a GET of the call shows in
    `dest` once it has left the room (ringing_inbound takes the room or the number called); and whether a
    person who already joined loses the caller at the bound, which Connect answers by serving the room again.
    """
    root = Element('document')
    work = SubElement(root, 'work')
    SubElement(work, 'ringback')
    SubElement(work, 'conference', {ROOM_BOUND: str(max(1, int(seconds)))}).text = room
    return tostring(root, encoding='unicode')


def ringing_inbound(raw, sid, called, room):
    """Whether a GET of SID says the caller of a browser step is still there: held in ROOM, or live to CALLED."""
    return parked_inbound(raw, sid, room) or verified_inbound(raw, sid, called)


def stored_route(called, route, ending, forward_allowed):
    """The script for a fetch Connect could not answer, from a number's stored ROUTE, instead of a hangup.

    The SIP phones and the forward ring together for the ring limit, and the script ends without a hangup.
    The fetch after it is answered here too while the fault lasts: a dial nobody took (ENDING says so, which
    is a claim) takes a message, and any other ending hangs up. A claim can buy no more than a message, and a
    forward rings only when FORWARD_ALLOWED and the destination policy still pass it. A browser is never in a
    stored route, since nothing could tell it to ring.
    """
    if not isinstance(route, dict) or not route:
        return xml()
    talk = route.get('talk') or DEFAULT_TALK
    if ending:
        return voicemail(talk) if falls_through(ending) else xml()
    try:
        seats = [sip_address(seat) for seat in route.get('seats') or ()]
    except ProviderError:
        return xml()
    forward = route.get('forward')
    numbers = [forward] if forward and forward_allowed and not refusal(
        forward, route.get('scope'), tuple(route.get('own') or ())) else []
    if seats or numbers:
        return inbound_step(called, route.get('ring') or DEFAULT_RING, talk, seats=seats, numbers=numbers, last=False)
    return voicemail(talk)


def takes_message(script):
    """Whether SCRIPT asks the caller to leave a message."""
    return fromstring(script).find('./work/record') is not None


def conference(name):
    """Join the one conference this call was moved to."""
    root = Element('document')
    work = SubElement(root, 'work')
    SubElement(work, 'conference').text = name
    SubElement(work, 'hangup')
    return tostring(root, encoding='unicode')


def leg_seen(raw, sid, endpoint):
    """What a call read says about this call, as words only: {'call', 'nonce_field', 'endpoint'}.

    call:        'matched' | 'other'            CALL_UUID equals call_uuid(sid)
    nonce_field: 'present' | 'absent'           carrier.NONCE carries a value
    endpoint:    'matched' | 'absent' | 'other' whether the leg carrier.ENDPOINT names is this SIP phone
    """
    raw = raw if isinstance(raw, dict) else {}
    nonce = raw.get(carrier.NONCE)
    return {'call': 'matched' if raw.get(carrier.CALL_UUID) == call_uuid(sid) else 'other',
            'nonce_field': 'absent' if nonce is None or nonce == '' else 'present',
            'endpoint': sip_user_seen(raw.get(carrier.ENDPOINT), endpoint)}


def sip_address(value):
    """VALUE as a SIP address user@domain, or ProviderError('unexpected_shape')."""
    if not isinstance(value, str) or not re.fullmatch(SIP_ADDRESS, value):
        raise ProviderError('unexpected_shape')
    return value


def sip_user_seen(value, account):
    """'matched', 'absent' or 'other': whether VALUE, as a call read shows a leg, names ACCOUNT.

    A leading sip: (any case) and anything after ';' or '>' are dropped, with surrounding '<' and
    whitespace. Only the user part is compared, without regard to case, host or port: the grammar
    lets a leg show a bare username, and a registered phone is reached through the carrier's own
    host. Empty or missing is 'absent'.
    """
    if value is None or value == '':
        return 'absent'
    if not isinstance(value, str):
        return 'other'
    text = re.split(r'[;>]', value.strip().lstrip('<'), maxsplit=1)[0].strip()
    text = re.sub(r'(?i)^sip:', '', text)
    if not text:
        return 'absent'
    seen = text.split('@')[0].split(':')[0].lower()
    return 'matched' if seen == account.split('@')[0].lower() else 'other'


def nonce_seen(raw, nonce_hash):
    """'matched', 'absent' or 'other': whether a call read carries this call's one-time value."""
    given = raw.get(carrier.NONCE) if isinstance(raw, dict) else None
    if given is None or given == '':
        return 'absent'
    return 'matched' if matches(given, nonce_hash) else 'other'


def verified_call(raw, sid, nonce_hash, endpoint, answered=True):
    """Whether a GET of SID says it is this intent's call, on the field names in tools/wire.py.

    The read needs the uuid and, when answered, the live status. It then needs the nonce, or else the
    user part of the SIP address: the row was found by a nonce that only the carrier and Connect hold,
    and a read that shows another nonce never confirms it. A read that shows neither refuses.
    """
    if not isinstance(raw, dict):
        return False
    if not (raw.get(carrier.CALL_UUID) == call_uuid(sid)
            and (not answered or raw.get(carrier.STATUS) == carrier.ANSWERED)):
        return False
    nonce = nonce_seen(raw, nonce_hash)
    return nonce == 'matched' or (nonce == 'absent' and sip_user_seen(raw.get(carrier.ENDPOINT), endpoint) == 'matched')


def listed_numbers(raw):
    """The E.164 numbers a GET numbers answer lists, sorted, or ProviderError('unexpected_shape').

    One entry out of shape refuses the whole answer. Ten digits with no plus are a US number
    with its country left off or a whole number from elsewhere, and this does not guess which.
    See wire.NUMBER.
    """
    if not isinstance(raw, list):
        raise ProviderError('unexpected_shape')
    found = set()
    for item in raw:
        value = item.get(carrier.NUMBER) if isinstance(item, dict) else None
        if (not isinstance(value, str) or not re.fullmatch(r'\+?[1-9][0-9]{7,14}', value)
                or re.fullmatch(r'[0-9]{10}', value)):
            raise ProviderError('unexpected_shape')
        found.add(value if value.startswith('+') else '+' + value)
    return sorted(found)


def script_row(raw):
    """The one script a GET externalscripts answer holds, with exactly what it said, or ProviderError.

    The answer has to show the texting address, even an empty one. A script changed without
    it could lose it, so a form that hides it refuses.
    """
    if not isinstance(raw, list):
        raise ProviderError('unexpected_shape')
    if not raw:
        raise ProviderError('no_script')
    if len(raw) > 1:
        raise ProviderError('many_scripts')
    row = raw[0]
    if not isinstance(row, dict) or carrier.SCRIPT_SMS_URL not in row or carrier.SCRIPT_URL not in row:
        raise ProviderError('unexpected_shape')
    script_id = row.get(carrier.SCRIPT_ID)
    if isinstance(script_id, bool) or not isinstance(script_id, (int, str)) or script_id == '':
        raise ProviderError('unexpected_shape')
    return {'id': script_id, 'url': row[carrier.SCRIPT_URL], 'sms_url': row[carrier.SCRIPT_SMS_URL]}


def script_fingerprint(row):
    """Whether a script is still the one a person looked at, with no address kept to compare."""
    return hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()


def shown_address(url):
    """An address safe to show and to keep: no query, no login, and no path part that looks like a secret."""
    if not url:
        return ''
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
        host = parts.hostname if parts else None
    except ValueError:
        host = None
    if not host:
        return 'An address Connect cannot read'
    path = '/'.join('[hidden]' if re.fullmatch(r'[A-Za-z0-9_-]{20,}', part) else part
                    for part in parts.path.split('/'))
    return ('%s://%s%s%s' % (parts.scheme, host, path, '?[hidden]' if parts.query else ''))[:200]


def voicemail(seconds=60):
    """Answer, invite a message, record it and hang up. The script holds no address and no secret."""
    root = Element('document')
    work = SubElement(root, 'work')
    SubElement(work, 'answer')
    SubElement(work, 'speak').text = 'Please leave a message.'
    SubElement(work, 'record', {
        'timeout': str(max(1, int(seconds))), 'finishonkey': '#', 'playbeep': 'true'})
    SubElement(work, 'hangup')
    return tostring(root, encoding='unicode')


_RECORDING_REF = re.compile(r'[A-Za-z0-9_-]{1,64}')


def _recording_ref(value):
    if isinstance(value, str) and _RECORDING_REF.fullmatch(value):
        return value
    raise ProviderError('unexpected_shape')


def recording_id(raw):
    """The recording name in one POST answer. An address in the same answer is ignored.

    Any other shape raises unexpected_shape and the answer itself is not repeated.
    """
    if not isinstance(raw, dict):
        raise ProviderError('unexpected_shape')
    return _recording_ref(raw.get('recording_id'))


def recording_ids(raw):
    """The recording names in one GET answer, in order. Addresses on the rows are ignored."""
    items = raw.get('recordings') if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ProviderError('unexpected_shape')
    found = []
    for item in items:
        if not isinstance(item, dict):
            raise ProviderError('unexpected_shape')
        found.append(_recording_ref(item.get('id')))
    return found


def child_ids(raw, parent_sid):
    if not isinstance(raw, list) or len(raw) > 16:
        raise ProviderError('unverified_children')
    if not all(isinstance(item, dict) and item.get(carrier.CHILD_PARENT) == parent_sid
               for item in raw):
        raise ProviderError('unverified_children')
    result = [call_uuid(item.get(carrier.CHILD_UUID)) for item in raw]
    if parent_sid in result or len(set(result)) != len(result):
        raise ProviderError('unverified_children')
    return result
