"""The carrier's field names. Names only, and no authority of their own: a name says where to look.

A call POST acknowledges the request and names no call. The script fetch names it, by the uuid
under `session_id`, and a GET of that uuid confirms it. A SIP leg shows its address, and a read that
leaves its one-time value out is confirmed by the address alone, while one that shows another value
refuses it.
"""
CALL_UUID = 'call_uuid'
NONCE = 'dest'
ENDPOINT = 'cid_num'
STATUS = 'callstate'
ANSWERED = 'ACTIVE'

# The child leg's id and its parent. Both are None, so a children list holding anything is
# unverified and the call stays open until the watchdog closes it.
CHILD_UUID = None
CHILD_PARENT = None

# The field that names a number in `GET numbers`. A sync that finds anything else refuses in words
# and changes nothing.
NUMBER = 'number'

# The fields of `externalscripts`. Anything else makes setup refuse in words.
SCRIPT_ID = 'id'
SCRIPT_URL = 'url'
SCRIPT_SMS_URL = 'sms_url'

# A GET of an incoming call uses the outbound fields, with the number called in place of the nonce
# and the caller in place of the endpoint. See policy.verified_inbound.
INBOUND_CALLED = NONCE
INBOUND_CALLER = ENDPOINT
INBOUND_LIVE = ANSWERED

# A GET of a call Connect parked: the conference it is held in sits in the nonce's field, and the source
# names the kind of leg. A call from the telephone network comes from a trunk; a browser's call does not.
PARKED_ROOM = NONCE
SOURCE = 'caller_source'
TRUNK = 'Trunk'

# The name a browser's one-time join pass is forwarded under: a user key on the browser's call.
JOIN = 'connect_join'
