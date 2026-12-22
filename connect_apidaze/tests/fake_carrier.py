"""A fake carrier at Client._request. Nothing here is read from a real carrier.

A mode exists so the code can be tested against each possible answer.

    carrier = FakeCarrier('delete_not_propagating')
    with carrier:
        ...  # Every Client in the process now talks to this carrier.

A request the fake does not know is recorded, refused, and raised again when the
carrier stops, because production code swallows provider exceptions.
"""
from collections import namedtuple
import copy
from dataclasses import dataclass
import re
from unittest.mock import patch
from uuid import uuid4

from ..tools import wire
from ..tools.client import HOST, Client, ProviderError
from ..tools.policy import SCRIPT_PENDING
from .fixtures import (
    BEARER, INBOUND_CALLER, OTHER_CONFIG_NUMBER, call_record, child_record, post_ack, script_fetch)

# Invented values for a call that is not this call: another phone, another one-time value.
FOREIGN_LEG = 'someone.else@sip.connect.invalid'
FOREIGN_VALUE = 'f' * 43
FLOOD_FETCHES = 50
OVERFLOW_CHILDREN = 17

Request = namedtuple('Request', 'api_key method path body')
_UUID = '[0-9a-fA-F-]{36}'
# Invented, after the carrier's SDK mocks.
SCRIPT_URL = 'https://connect.invalid/connect_apidaze/xml/1/' + BEARER
SMS_URL = 'https://texts.invalid/in?key=synthetic-sms-key'
ACCOUNT_READS = {
    'validates': {'status': 'ok', 'message': 'synthetic'},
    'numbers': [{'number': OTHER_CONFIG_NUMBER, 'application': 'synthetic'}],
    'externalscripts': [{'id': 1, 'name': 'Synthetic', 'url': SCRIPT_URL, 'sms_url': SMS_URL}],
}


@dataclass(frozen=True)
class Mode:
    post_ok_is_uuid: bool = False
    post_times_out: bool = False  # The call is placed, the read times out.
    non_json: bool = False  # A 2xx body that does not parse, on everything but DELETE.
    unreachable: bool = False  # Nothing arrives, so no call is placed.
    bridge_status: str = None  # The refetch that follows the first fetch carries this.
    refetch_without_destination: bool = False
    forged_session: bool = False  # The only fetch names a session the carrier never had.
    another_live_call: bool = False  # A first fetch names another live call, which the GET shows with foreign values.
    # What a GET shows of the leg and of the one-time value.
    # leg_endpoint: 'as_sent', 'user' (only the part before @), 'caller_id' (the number the call shows),
    # 'user_host_port' (user@10.0.0.1:5060), 'absent' or 'other'.
    leg_endpoint: str = 'as_sent'
    leg_nonce: str = 'as_sent'  # 'as_sent', 'absent' or 'other'.
    flood: bool = False
    foreign_number: bool = False  # The call reports a number from another configuration.
    absent_before_ready: int = 0  # GETs that answer 404 before a new call is visible.
    gets_after_delete: int = 0  # GETs that still find the call after DELETE; None is forever.
    children: str = 'list'  # The shape of GET calls/children.
    placed_children: int = 0  # Child legs each new call starts with.


MODES = {
    'default': Mode(),
    'bare_ack': Mode(),
    'post_ok_uuid': Mode(post_ok_is_uuid=True),
    'post_blocks': Mode(post_times_out=True),
    'non_json': Mode(non_json=True),
    'bridge_success': Mode(bridge_status='SUCCESS'),
    'bridge_answer': Mode(bridge_status='ANSWER'),
    'destination_absent_on_refetch': Mode(refetch_without_destination=True),
    'delete_not_propagating': Mode(gets_after_delete=None),
    'absent_late_after_delete': Mode(gets_after_delete=2),
    'absent_before_ready': Mode(absent_before_ready=2),
    'children_one': Mode(placed_children=1),
    'children_absent': Mode(children='absent', placed_children=1),
    'children_wrapped': Mode(children='wrapped', placed_children=1),
    'children_foreign_parent': Mode(children='foreign_parent', placed_children=1),
    'children_malformed_uuid': Mode(children='malformed_uuid', placed_children=1),
    'children_include_parent': Mode(children='include_parent', placed_children=1),
    'children_duplicate': Mode(children='duplicate', placed_children=1),
    'children_overflow': Mode(children='overflow', placed_children=1),
    'unreachable': Mode(unreachable=True),
    'flood': Mode(flood=True),
    'forged_session': Mode(forged_session=True),
    'another_live_call': Mode(another_live_call=True),
    'sip_user_only': Mode(leg_endpoint='user'),
    'sip_caller_id': Mode(leg_endpoint='caller_id'),
    'sip_user_host_port': Mode(leg_endpoint='user_host_port'),
    'sip_bare': Mode(leg_endpoint='absent', leg_nonce='absent'),
    'sip_address_only': Mode(leg_nonce='absent'),
    'sip_other_leg': Mode(leg_endpoint='other'),
    'sip_other_leg_no_value': Mode(leg_endpoint='other', leg_nonce='absent'),
    'sip_other_nonce': Mode(leg_nonce='other'),
    'number_on_another_config': Mode(foreign_number=True),
}


_UNSET = object()


class FakeCarrier:
    def __init__(self, mode='default', on_post=None, numbers=_UNSET):
        """on_post(carrier, sid) runs while the POST is still open, as a slow carrier would.

        numbers replaces the body of GET numbers.
        """
        self.mode = MODES[mode] if isinstance(mode, str) else mode
        self.on_post = on_post
        self.numbers = numbers
        self.scripts = copy.deepcopy(ACCOUNT_READS['externalscripts'])  # What PUT changes.
        self.script_put_fails = False  # The PUT says nothing useful; it may or may not have landed.
        self.script_put_ignored = False  # The PUT is acknowledged and changes nothing.
        self.script_read_fails_after_put = False
        self.account_errors = {}  # An account read that fails, by path: ProviderError arguments.
        self.names = {}  # Field names of a call's GET, when they are not the ones in tools/wire.py.
        self.requests = []
        self.answers = []  # Recording answers, including an address a browser must never see.
        self.unexpected = []
        self.calls = {}
        self.last_sid = None
        self._patch = None
        self._audio_patch = None

    # Lifecycle
    def start(self):
        carrier = self

        def request(client, method, path, body=None):
            return carrier._request(client, method, path, body)

        def audio(client, method, path):
            return carrier._audio(client, method, path)
        self._patch = patch.object(Client, '_request', request)
        self._audio_patch = patch.object(Client, '_audio', audio)
        self._patch.start()
        self._audio_patch.start()
        return self

    def stop(self):
        self._patch.stop()
        self._audio_patch.stop()
        if self.unexpected:
            raise AssertionError('Requests the fake carrier does not know: %s' % self.unexpected)

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, traceback):
        if exc_type:
            if self._patch:
                self._patch.stop()
            if self._audio_patch:
                self._audio_patch.stop()
        else:
            self.stop()

    # What the carrier does to Connect
    def add_child(self, parent=None):
        parent = parent or self.last_sid
        sid = str(uuid4())
        self.calls[parent]['children'].append(sid)
        self.calls[sid] = self._new_call(self.calls[parent]['record'], sid, parent=parent)
        return sid

    def receive(self, called, caller=INBOUND_CALLER, callstate='ACTIVE'):
        """Someone calls CALLED, in the form a GET shows it."""
        sid = str(uuid4())
        self.calls[sid] = self._new_call(call_record(sid, called, caller, callstate), sid)
        return sid

    def park(self, sid, room, source='Trunk-VI'):
        """The park script reached the carrier: SID is up and held in ROOM, from SOURCE.

        Measured on 2026-11-29: once parked, a GET shows the call id in `call_uuid`, `callstate` ACTIVE, the
        room inside `dest`, and `caller_source` Trunk-VI for a call from the telephone network (RTC for a
        browser's). The text around the room in `dest` is invented. A call still waiting for its script
        is answered SCRIPT_PENDING.
        """
        call = self.calls[sid]
        call['waiting'] = False
        call['record'].update({'callstate': 'ACTIVE', 'dest': room + '@conference', 'caller_source': source})

    def hold(self, sid):
        """The hold script reached the carrier: SID reads as the live incoming call again. Invented until the lab
        confirms what a GET shows of a held call (see policy.hold)."""
        self.calls[sid]['waiting'] = False

    def wait_for_script(self, sid):
        """SID is answered SCRIPT_PENDING until its script parks or holds it, as the carrier answers before then."""
        self.calls[sid]['waiting'] = True

    def join_fetch(self, token, sid=None):
        """The fetch a browser leg makes when its person accepts, carrying TOKEN.

        The leg is registered in `calls`, so a test can see whether Connect ever ends it.
        """
        sid = sid or str(uuid4())
        self.calls[sid] = self._new_call(call_record(sid, 'browser-leg', 'browser'), sid)
        return script_fetch(sid, **{wire.JOIN: token})

    def browser_leg(self, passed, called, caller, key=wire.JOIN, shows='leg'):
        """A browser's call with user keys, and the fetch the carrier makes for it: (its call id, the query).

        The browser forges the number called and the caller, and the carrier forwards them with the pass under KEY.
        SHOWS says what a GET of that call shows as the number called: `leg` a browser leg's own name, or `called`
        the forged number itself.
        """
        sid = str(uuid4())
        seen = called.lstrip('+') if shows == 'called' else 'browser-leg'
        self.calls[sid] = self._new_call(call_record(sid, seen, 'browser'), sid)
        return sid, script_fetch(sid, called, **{key: passed, 'caller': caller})

    def hang_up(self, sid):
        """The caller leaves: the next GET of SID finds nothing, and no DELETE was sent. Invented."""
        if sid in self.calls:
            self._remove(sid)

    def exit_fetch(self, sid=None, **extra):
        """The fetch that says the call is ending."""
        sid = sid or self.last_sid
        nonce = self._nonce(sid)
        return script_fetch(sid, nonce, **dict({
            'exiting': 'true', 'bridge_status': 'SUCCESS', 'hangup_cause': 'NORMAL_CLEARING',
            'bridge_channel': 'sofia/external/12025550101'}, **extra))

    def _nonce(self, sid):
        """The one-time value the call was placed with, whatever its read shows."""
        call = self.calls[sid]
        return call.get('nonce') or call['record'][self.names.get('dest', 'dest')]

    def fetches(self, sid=None):
        """The script fetches this mode sends for a placed call, in order."""
        sid = sid or self.last_sid
        if not sid:
            return []
        nonce = self._nonce(sid)
        first = script_fetch(sid, nonce)
        mode = self.mode
        if mode.forged_session:
            return [script_fetch(str(uuid4()), nonce)]
        if mode.another_live_call:
            stranger = self.receive(FOREIGN_VALUE, caller=FOREIGN_LEG)
            return [script_fetch(stranger, nonce), first]
        if mode.bridge_status:
            return [first, script_fetch(sid, nonce, bridge_status=mode.bridge_status)]
        if mode.refetch_without_destination:
            return [first, script_fetch(sid)]
        return [first] * (FLOOD_FETCHES if mode.flood else 1)

    # What was asked of the carrier
    def sent(self, method):
        return [request for request in self.requests if request.method == method]

    # Client._request
    def _request(self, client, method, path, body):
        self.requests.append(Request(client._key, method, path, copy.deepcopy(body)))
        if self.mode.unreachable:
            raise ProviderError('unreachable')
        if method == 'POST' and path == 'calls':
            return self._post(body)
        script = re.fullmatch('externalscripts/([A-Za-z0-9_-]+)', path)
        if method == 'PUT' and script and script.group(1) != 'test':
            return self._put_script(script.group(1), body)
        if method == 'GET' and path == 'externalscripts/test':
            # The carrier's own self-test answers an error whatever the account holds. Nothing may ask it.
            raise ProviderError('http_error', 500)
        if method == 'GET' and path in ACCOUNT_READS:
            if path in self.account_errors:
                raise ProviderError(*self.account_errors[path])
            if self.mode.non_json:
                raise ProviderError('unknown')
            if path == 'externalscripts':
                if self.script_read_fails_after_put and self.sent('PUT'):
                    raise ProviderError('unknown')
                return copy.deepcopy(self.scripts)
            if path == 'numbers' and self.numbers is not _UNSET:
                return copy.deepcopy(self.numbers)
            return copy.deepcopy(ACCOUNT_READS[path])
        child = re.fullmatch('calls/children/(%s)' % _UUID, path)
        if method == 'GET' and child:
            return self._get_children(child.group(1))
        recorded = re.fullmatch('calls/(%s)/recording' % _UUID, path)
        if recorded and method == 'POST':
            return self._start_recording(client, recorded.group(1))
        if recorded and method == 'DELETE':
            return self._stop_recording(recorded.group(1))
        listed = re.fullmatch('calls/(%s)/recordings' % _UUID, path)
        if listed and method == 'GET':
            return self._list_recordings(client, listed.group(1))
        call = re.fullmatch('calls/(%s)' % _UUID, path)
        if method == 'GET' and call:
            return self._get(call.group(1))
        if method == 'DELETE' and call:
            return self._delete(call.group(1))
        self.unexpected.append((method, path))
        raise ProviderError('unknown')

    def _recording_ref(self, sid):
        return 'rec%s' % sid.replace('-', '')[:12]

    def _carrier_address(self, client, ref):
        """An address a browser must never be given. Tests fail when one leaks."""
        return '%s/%s/recordings/%s?api_secret=%s' % (HOST, client._key, ref, client._secret)

    def _start_recording(self, client, sid):
        call = self.calls.get(sid)
        if not call:
            raise ProviderError('unknown')
        ref = self._recording_ref(sid)
        refs = call.setdefault('recordings', [])
        if ref not in refs:
            refs.append(ref)
        body = {'recording_id': ref, 'url': self._carrier_address(client, ref)}
        self.answers.append(body)
        return body

    def _stop_recording(self, sid):
        if sid not in self.calls:
            raise ProviderError('unknown')
        return None

    def _list_recordings(self, client, sid):
        call = self.calls.get(sid)
        if not call:
            raise ProviderError('absent')
        refs = call.get('recordings') or [self._recording_ref(sid)]
        body = {'recordings': [{'id': ref, 'url': self._carrier_address(client, ref)} for ref in refs]}
        self.answers.append(body)
        return body

    def _audio(self, client, method, path):
        self.requests.append(Request(client._key, method, path, None))
        if self.mode.unreachable:
            raise ProviderError('unknown')
        found = re.fullmatch('calls/(%s)/recordings/([A-Za-z0-9_-]{1,64})' % _UUID, path)
        if method == 'GET' and found and found.group(1) in self.calls:
            return b'RIFF-local-audio'
        self.unexpected.append((method, path))
        raise ProviderError('unknown')

    def _put_script(self, script_id, body):
        if self.script_put_fails:
            raise ProviderError('unknown')
        if not self.script_put_ignored:
            for row in self.scripts:
                if str(row['id']) == script_id:
                    row.update(body)
        # The carrier's SDK mock answers 202; Client takes no body from a PUT.

    def _shaped(self, record):
        """RECORD under the field names this carrier uses, when `names` gives it others."""
        return {self.names.get(key, key): value for key, value in record.items()}

    def _new_call(self, record, sid, parent=None):
        return {'record': self._shaped(dict(record, call_uuid=sid)), 'parent': parent, 'children': [],
                'deleted': False, 'gets_after_delete': self.mode.gets_after_delete,
                'absent_before_ready': self.mode.absent_before_ready}

    def _post(self, body):
        sid = str(uuid4())
        number = OTHER_CONFIG_NUMBER if self.mode.foreign_number else self._leg_shown(body)
        record = call_record(sid, body['webhook_destination'], number)
        if self.mode.leg_nonce == 'absent':
            del record['dest']
        elif self.mode.leg_nonce == 'other':
            record['dest'] = FOREIGN_VALUE
        if self.mode.leg_endpoint == 'absent':
            del record['cid_num']
        self.calls[sid] = dict(self._new_call(record, sid), nonce=body['webhook_destination'])
        self.last_sid = sid
        for _unused in range(self.mode.placed_children):
            self.add_child(sid)
        if self.on_post:
            self.on_post(self, sid)
        if self.mode.post_times_out:
            # Client._request turns a read timeout into this.
            raise ProviderError('unreachable')
        if self.mode.non_json:
            # Client._request turns a parse failure into this.
            raise ProviderError('unknown')
        return post_ack(sid) if self.mode.post_ok_is_uuid else post_ack()

    def _leg_shown(self, body):
        """What a GET of a call placed with BODY shows of the leg that was rung, under this mode."""
        sent = body['webhook_caller_id']
        shown = self.mode.leg_endpoint
        if shown == 'user':
            return sent.split('@')[0]
        if shown == 'caller_id':
            return body['call_from']
        if shown == 'user_host_port':
            return sent.split('@')[0] + '@10.0.0.1:5060'
        if shown == 'other':
            return FOREIGN_LEG
        return sent

    def _get(self, sid):
        if self.mode.non_json:
            raise ProviderError('unknown')
        call = self.calls.get(sid)
        if not call:
            raise ProviderError('absent')
        if call.get('waiting'):
            raise ProviderError('http_error', SCRIPT_PENDING)
        if call['absent_before_ready']:
            call['absent_before_ready'] -= 1
            raise ProviderError('absent')
        if call['deleted'] and call['gets_after_delete'] is not None:
            if not call['gets_after_delete']:
                self._remove(sid)
                raise ProviderError('absent')
            call['gets_after_delete'] -= 1
        return copy.deepcopy(call['record'])

    def _get_children(self, parent):
        if self.mode.non_json:
            raise ProviderError('unknown')
        call = self.calls.get(parent)
        if not call or self.mode.children == 'absent':
            raise ProviderError('absent')
        children = call['children']
        records = [child_record(sid, parent) for sid in children]
        shape = self.mode.children
        if shape == 'wrapped':
            return {'children': records}
        if shape == 'foreign_parent':
            return [child_record(sid, str(uuid4())) for sid in children]
        if shape == 'malformed_uuid':
            return [child_record('not-a-call-uuid', parent) for _sid in children]
        if shape == 'include_parent':
            return records + [child_record(parent, parent)]
        if shape == 'duplicate':
            return records + records
        if shape == 'overflow':
            return [child_record(str(uuid4()), parent) for _unused in range(OVERFLOW_CHILDREN)]
        return records

    def _delete(self, sid):
        call = self.calls.get(sid)
        if not call:
            raise ProviderError('absent')  # Client.hangup absorbs this, as it does a real 404.
        call['deleted'] = True
        if call['gets_after_delete'] == 0:
            self._remove(sid)

    def _remove(self, sid):
        call = self.calls.pop(sid)
        parent = self.calls.get(call['parent'])
        if parent:
            parent['children'].remove(sid)
