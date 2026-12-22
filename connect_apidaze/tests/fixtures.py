"""Invented test values: nothing here is read from the carrier."""
import hashlib
import secrets
from datetime import timedelta
from unittest.mock import patch

from odoo import fields

from ..models.config import BROWSER_APPROVAL
from ..tools import words
from ..tools.policy import browser_identity, digest

# Neutral builders. Every value is invented: the numbers are on the reserved 555 exchange.
ENDPOINT = '+12025555073'
SEAT = 'seat5073@sip.connect.invalid'
CELL = '+17035559443'
CALLER = '+12025550101'
DESTINATION = '+12025550102'
OTHER_CONFIG_NUMBER = '12025550199'
INBOUND_CALLER = '13125550111'
BEARER = 'b' * 43
ACK = 'synthetic-acknowledgment'


def post_ack(ok=ACK):
    return {'ok': ok}


def call_record(sid, nonce, number_digits, callstate='ACTIVE'):
    return {'call_uuid': sid, 'dest': nonce, 'cid_num': number_digits, 'callstate': callstate}


def child_record(sid, parent):
    """Invented: the child leg names are not read by the code."""
    return {'uuid': sid, 'parent_uuid': parent}


def script_fetch(sid, nonce=None, **extra):
    """The query a script fetch carries; without a nonce the destination is absent."""
    params = {'session_id': sid}
    if nonce:
        params['destination_number'] = nonce
    return dict(params, **extra)


def live_database(case):
    """Make this test's database a live one, not a neutralized copy, until the test ends.

    The gate database is a neutralized copy. A test of what a live database does must not depend on
    that, and a test of the copy rule sets the flag itself.
    """
    case.env['ir.config_parameter'].sudo().set_param('database.is_neutralized', False)


def live_carrier(case, account=True):
    """Stand in for a live database on a carrier whose child legs are named, until the test ends.

    The child field names are invented: no child leg is read by the code, which leaves them unset.
    ACCOUNT stands in for an account check that passes, so a test can turn calling on with no
    carrier running. Leave it off to test the real check.
    """
    live_database(case)
    active = [patch.multiple('odoo.addons.connect_apidaze.tools.wire', CHILD_UUID='uuid', CHILD_PARENT='parent_uuid')]
    if account:
        active.append(patch.object(type(case.env['connect.apidaze.config']), '_read_account',
                                   lambda self: ('ok', words.ACCOUNT_WORDS['ok'], '')))
    for one in active:
        one.start()
        case.addCleanup(one.stop)


# The address a script fetch came to, without its query.
ACTION_URL = 'https://connect.invalid/connect_apidaze/xml/1/' + BEARER


def make_endpoint(env, values):
    """Create an endpoint the way setup does."""
    return env['connect.apidaze.endpoint'].create(dict(values))


def reapprove(endpoint):
    """Approve ENDPOINT again, as an administrator would after a new address cleared the approval."""
    endpoint.sudo().write({'approved': True})


def sip_phone(env, config, user, identity=SEAT, caller=CALLER):
    """A SIP phone that is not approved, as one made by setup and not yet switched on."""
    return env['connect.apidaze.endpoint'].create({
        'config_id': config.id, 'user_id': user.id, 'endpoint_type': 'sipaccount',
        'identity': identity, 'caller_id': caller})


def record_call(env, endpoint, state='completed', **values):
    """A call on ENDPOINT, as a call placed on it leaves one: closed unless STATE says otherwise."""
    return env['connect.apidaze.intent'].sudo().create(dict({
        'key': secrets.token_urlsafe(32), 'endpoint_id': endpoint.id, 'config_id': endpoint.config_id.id,
        'tool_id': endpoint.config_id.tool_id.id, 'user_id': endpoint.user_id.id,
        'company_id': endpoint.company_id.id, 'endpoint': endpoint.identity,
        'caller': endpoint.caller_id, 'destination': DESTINATION,
        'nonce_hash': digest(secrets.token_urlsafe(32)),
        'expires': fields.Datetime.now() + timedelta(seconds=60), 'state': state}, **values))


def shell_endpoints(env):
    """The endpoint model as the lab's shell sees it: the only path that may approve a browser seat."""
    return env['connect.apidaze.endpoint'].with_context(connect_apidaze_browser_approval=BROWSER_APPROVAL)


def browser_seat(config, user, caller=CALLER):
    """An approved, active browser seat for USER on CONFIG, whose identity is the one its person owns."""
    return shell_endpoints(config.env).create({
        'config_id': config.id, 'user_id': user.id, 'endpoint_type': 'browser',
        'identity': browser_identity(user.id), 'caller_id': caller, 'approved': True})


def build_line(env, user, bearer=BEARER, api_key='synthetic-app', identity=SEAT):
    """A Connect user on a configured application with one approved SIP phone and a stored secret.

    Calling stays off, as on any application nobody has finished setting up.
    """
    connect_user = env['connect.user'].create({'user': user.id})
    tool = env['connect.tool'].create({'name': 'Synthetic ' + api_key, 'adapter': 'apidaze',
                                       'company_id': env.company.id})
    env['connect.user.tool'].create({'user_id': connect_user.id, 'tool_id': tool.id, 'use': 'voice'})
    callback_hash = hashlib.sha256(bearer.encode('ascii')).hexdigest()
    config = env['connect.apidaze.config'].create({
        'name': 'Synthetic ' + api_key, 'tool_id': tool.id, 'company_id': env.company.id,
        'application_hash': hashlib.sha256(api_key.encode('ascii')).hexdigest(),
        'callback_hash': callback_hash, 'script_readback_hash': callback_hash, 'enabled': True})
    seat = env['connect.apidaze.endpoint'].create({
        'config_id': config.id, 'user_id': user.id, 'endpoint_type': 'sipaccount',
        'identity': identity, 'caller_id': CALLER, 'approved': True})
    parameters = env['ir.config_parameter'].sudo()
    parameters.set_param('connect.apidaze.%s.api_key' % config.customer_identity, api_key)
    parameters.set_param('connect.apidaze.%s.secret' % config.customer_identity, 'synthetic-secret')
    return config, seat
