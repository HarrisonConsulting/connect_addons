# -*- coding: utf-8 -*-
"""Read a speech-presence determination from a transcription response, and turn it into a state.

The transcription route can return a determination next to the text: speech,
no_speech or could_not_ascertain, with a confidence and some evidence. This
module has two jobs and nothing else.

parse(raw_response)
    Finds the determination in a raw transcription client response. Sources, in order:
    the body field ``speech_presence``, the header
    ``llm_provider-x-gdo-speech-presence`` (a routing gateway keeps the upstream
    header under that name), then the header ``x-gdo-speech-presence``. Header
    names are case-insensitive. It returns None when no source is present, a
    dict with status ``ok`` for a readable determination, status ``conflict``
    when readable sources disagree, and status ``unreadable`` when sources are
    present but none can be read.

derive(text, presence, error)
    Returns the values to write on the call, as field names. First match wins:
    an error is failed, and only a route
    determination can give no_speech. No transcript text and no phrase list
    ever decides that a voicemail is blank.

Standard library only (json and re). No Odoo import and no relative import, so
the pure tests can load this file by path.
"""

import json
import re

SCHEMA = 'gdo.speech_presence/1'
DETERMINATIONS = ('speech', 'no_speech', 'could_not_ascertain')
BODY_FIELD = 'speech_presence'
# (lower-case header name, source label), in precedence order after the body.
HEADERS = (
    ('llm_provider-x-gdo-speech-presence', 'provider_header'),
    ('x-gdo-speech-presence', 'header'),
)
SOURCES = ('body', 'provider_header', 'header')

# The server writes a header of at most 256 bytes. Anything far past that is not ours.
MAX_HEADER = 512
MAX_EVIDENCE_JSON = 4096
MAX_SUPPRESSED_TEXT = 4000
MAX_STRING = 200
MAX_PHRASES = 10

TOKEN = re.compile(r'^[a-z0-9_]{1,64}$')
NUMBER = re.compile(r'^-?\d{1,9}(\.\d{1,9})?$')

INF = float('inf')
EVIDENCE_SECTIONS = ('audio', 'vad', 'transient', 'decode', 'params', 'service')
# Names inside a section that hold free text from the decoder. They are not evidence of the audio.
LEFT_OUT = ('suppressed_text',)


def _number(value):
    """A finite int or float, or None. A bool is not a number here."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (INF, -INF):
        return None
    return value


def _confidence(value):
    number = _number(value)
    if number is None or number < 0 or number > 1:
        return None
    return round(float(number), 3)


def _scalar(value):
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return _number(value) is not None
    return isinstance(value, str) and len(value) <= MAX_STRING


def _compact_section(value):
    if not isinstance(value, dict):
        return None
    out = {}
    for key, item in value.items():
        if not isinstance(key, str) or key in LEFT_OUT:
            continue
        if key == 'phrase_matches' and isinstance(item, list):
            out[key] = [p[:80] for p in item if isinstance(p, str)][:MAX_PHRASES]
        elif _scalar(item):
            out[key] = item
    return out


def _compact_evidence(evidence):
    """Keep the scalar facts of each known section. Drop free text, lists and anything bulky."""
    out = {}
    if isinstance(evidence, dict):
        for name in EVIDENCE_SECTIONS:
            if name not in evidence:
                continue
            section = evidence[name]
            if section is None:
                out[name] = None
            elif isinstance(section, dict):
                out[name] = _compact_section(section)
    if len(json.dumps(out, default=str)) > MAX_EVIDENCE_JSON:
        out.pop('params', None)
    if len(json.dumps(out, default=str)) > MAX_EVIDENCE_JSON:
        return {}
    return out


def _reason(value):
    if isinstance(value, str) and TOKEN.match(value):
        return value
    return None


def _from_body(value):
    """A readable determination from the body field, or None when it cannot be read."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict) or value.get('schema') != SCHEMA:
        return None
    determination = value.get('determination')
    if not isinstance(determination, str) or determination not in DETERMINATIONS:
        return None
    confidence = _confidence(value.get('confidence'))
    if confidence is None:
        return None
    suppressed = value.get('text_suppressed')
    evidence = _compact_evidence(value.get('evidence'))
    if value.get('rule') is not None and isinstance(value.get('rule'), str):
        evidence['rule'] = value['rule'][:8]
    if isinstance(value.get('decoded'), bool):
        evidence['decoded'] = value['decoded']
    return {
        'status': 'ok', 'source': 'body', 'determination': determination, 'confidence': confidence,
        'reason': _reason(value.get('reason')),
        'text_suppressed': suppressed if isinstance(suppressed, bool) else False,
        'evidence': evidence,
    }


def _header_number(raw, as_int=False):
    if raw is None or raw == '-':
        return None
    if not NUMBER.match(raw):
        raise ValueError(raw)
    number = float(raw)
    if as_int and number == int(number):
        return int(number)
    return number


def _from_header(value, source):
    """A readable determination from a header value, or None when it cannot be read."""
    if not isinstance(value, str) or not value or len(value) > MAX_HEADER or not value.isascii():
        return None
    pairs = {}
    for part in value.split(';'):
        part = part.strip()
        if not part:
            continue
        key, separator, item = part.partition('=')
        key = key.strip()
        if not separator or not key or key in pairs:
            return None
        pairs[key] = item.strip()
    if pairs.get('v') != '1':
        return None
    determination = pairs.get('d')
    if determination not in DETERMINATIONS:
        return None
    try:
        confidence = _confidence(_header_number(pairs['c'])) if 'c' in pairs else 0.0
        if confidence is None:
            return None
        speech_ms = _header_number(pairs.get('sm'), as_int=True)
        max_prob = _header_number(pairs.get('vp'))
        peak = _header_number(pairs.get('pk'))
        no_speech_prob = _header_number(pairs.get('ns'))
    except ValueError:
        return None
    if 'r' in pairs and _reason(pairs['r']) is None:
        return None
    if pairs.get('s') not in (None, '0', '1'):
        return None
    evidence = {}
    if speech_ms is not None or max_prob is not None:
        evidence['vad'] = {}
        if speech_ms is not None:
            evidence['vad']['speech_ms'] = speech_ms
        if max_prob is not None:
            evidence['vad']['max_prob'] = max_prob
    if peak is not None:
        evidence['audio'] = {'peak_dbfs': peak}
    if 'ns' in pairs:
        evidence['decode'] = {'max_no_speech_prob': no_speech_prob}
    return {
        'status': 'ok', 'source': source, 'determination': determination, 'confidence': confidence,
        'reason': pairs.get('r'), 'text_suppressed': pairs.get('s') == '1', 'evidence': evidence,
    }


def _body_value(raw_response):
    """The speech_presence value of the parsed body, or None. Never raises."""
    try:
        body = raw_response.parse()
    except Exception:
        return None
    try:
        extra = getattr(body, 'model_extra', None)
        if isinstance(extra, dict) and extra.get(BODY_FIELD) is not None:
            return extra[BODY_FIELD]
        if isinstance(body, dict):
            return body.get(BODY_FIELD)
        return getattr(body, BODY_FIELD, None)
    except Exception:
        return None


def _header_values(raw_response):
    """{lower-case name: value} for the headers on the response. Never raises."""
    try:
        headers = raw_response.headers
        pairs = headers.items() if hasattr(headers, 'items') else ()
        return {str(k).lower(): v for k, v in pairs if isinstance(k, str)}
    except Exception:
        return {}


def parse(raw_response):
    """The determination on a raw transcription response. See the module doc for the return shapes."""
    readable = []
    unreadable = []
    body = _body_value(raw_response)
    if body is not None:
        got = _from_body(body)
        (readable if got else unreadable).append(got or 'body')
    headers = _header_values(raw_response)
    for name, source in HEADERS:
        if name in headers and headers[name] is not None:
            got = _from_header(headers[name], source)
            (readable if got else unreadable).append(got or source)
    if not readable:
        return {'status': 'unreadable', 'sources': unreadable} if unreadable else None
    first = readable[0]
    if any(item['determination'] != first['determination'] for item in readable[1:]):
        return {'status': 'conflict',
                'sources': [{'source': i['source'], 'determination': i['determination']} for i in readable]}
    if unreadable:
        first = dict(first, unreadable_sources=unreadable)
    return first


def _usable(presence):
    """True for a determination parse() produced. A hand-built dict is not trusted."""
    return (
        isinstance(presence, dict)
        and presence.get('status') == 'ok'
        and presence.get('determination') in DETERMINATIONS
        and presence.get('source') in SOURCES
        and _confidence(presence.get('confidence')) is not None
        and isinstance(presence.get('evidence'), dict)
    )


def _text(value):
    if value is None:
        return ''
    return (value if isinstance(value, str) else str(value)).strip()


def _unset(values):
    values.update({
        'voicemail_speech_presence': False,
        'voicemail_speech_confidence': 0.0,
        'voicemail_speech_reason': False,
        'voicemail_speech_evidence': False,
    })
    return values


def derive(text, presence, error):
    """The values to write for one transcription outcome. First match wins."""
    values = {}
    if error:
        _unset(values)
        values['voicemail_transcription_state'] = 'failed'
        values['voicemail_transcription_error'] = str(error)
        return values

    text = _text(text)
    values['voicemail_transcription_error'] = False
    if _usable(presence):
        determination = presence['determination']
        evidence = dict(presence['evidence'], source=presence['source'])
        if presence.get('unreadable_sources'):
            evidence['unreadable_sources'] = list(presence['unreadable_sources'])
        server_reason = presence.get('reason')
        if determination == 'no_speech':
            evidence['connect_suppressed_text'] = text[:MAX_SUPPRESSED_TEXT]
            values.update(
                voicemail_transcription_state='no_speech', voicemail_transcript='',
                voicemail_speech_presence='no_speech', voicemail_speech_confidence=presence['confidence'],
                voicemail_speech_reason=server_reason or False, voicemail_speech_evidence=evidence)
        elif determination == 'speech' and text:
            values.update(
                voicemail_transcription_state='transcribed', voicemail_transcript=text,
                voicemail_speech_presence='speech', voicemail_speech_confidence=presence['confidence'],
                voicemail_speech_reason=server_reason or False, voicemail_speech_evidence=evidence)
        elif determination == 'speech':
            evidence['server_determination'] = 'speech'
            values.update(
                voicemail_transcription_state='could_not_ascertain', voicemail_transcript='',
                voicemail_speech_presence='could_not_ascertain', voicemail_speech_confidence=0.0,
                voicemail_speech_reason='speech_without_transcript', voicemail_speech_evidence=evidence)
        else:
            values.update(
                voicemail_transcription_state='could_not_ascertain', voicemail_transcript=text,
                voicemail_speech_presence='could_not_ascertain', voicemail_speech_confidence=presence['confidence'],
                voicemail_speech_reason=server_reason or False, voicemail_speech_evidence=evidence)
        return values

    status = presence.get('status') if isinstance(presence, dict) else None
    if status == 'conflict':
        reason, evidence = 'determination_conflict', {'source': None, 'conflict': presence.get('sources') or []}
    elif status == 'unreadable':
        reason, evidence = 'determination_unreadable', {'source': None, 'unreadable_sources': presence.get('sources') or []}
    else:
        reason, evidence = 'route_gave_no_determination', {'source': None}
    # Text without a determination is a transcript, never a verdict. Conflicting
    # sources keep the text but ask a person to listen.
    state = 'transcribed' if text and status != 'conflict' else 'could_not_ascertain'
    values.update(
        voicemail_transcription_state=state, voicemail_transcript=text,
        voicemail_speech_presence='could_not_ascertain', voicemail_speech_confidence=0.0,
        voicemail_speech_reason=reason, voicemail_speech_evidence=evidence)
    return values
