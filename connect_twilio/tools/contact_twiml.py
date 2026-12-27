"""External destinations named by inline call instructions (TwiML-shaped XML).

Inside ``<Dial>`` an external destination is bare text, a ``<Number>``, a
``<WhatsApp>`` user, or a ``<Sip>`` whose host is not one of the tenant's own
SIP domains. ``<Client>``, ``<Conference>``, ``<Queue>`` and tenant ``<Sip>``
are internal.
"""
import dataclasses

from lxml import etree

from odoo.addons.connect.tools.contact_contract import normalize_destination

_PARSER = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
_INTERNAL_NOUNS = frozenset({'client', 'conference', 'queue', 'application'})


@dataclasses.dataclass(frozen=True)
class Destination:
    value: str
    channel: str


@dataclasses.dataclass(frozen=True)
class Parsed:
    ok: bool
    destinations: tuple = ()


def _local(tag):
    return tag.rsplit('}', 1)[-1].lower() if isinstance(tag, str) else ''


def _sip_host(uri):
    rest = uri.split(':', 1)[1] if ':' in uri else uri
    return rest.partition('@')[2].split(';')[0].split('?')[0].strip().lower()


def destinations(twiml, tenant_sip_domains=()):
    """Parse ``twiml`` and return its external destinations, normalized."""
    if not twiml:
        return Parsed(ok=True)
    text = twiml.encode() if isinstance(twiml, str) else twiml
    try:
        root = etree.fromstring(text.strip(), _PARSER)
    except (etree.XMLSyntaxError, ValueError):
        return Parsed(ok=False)
    tenant = {d.lower() for d in tenant_sip_domains if d}
    found = []
    for dial in root.iter():
        if _local(dial.tag) != 'dial':
            continue
        bare = (dial.text or '').strip()
        if bare:
            found.append(Destination(normalize_destination(bare) or bare, 'call'))
        for noun in dial:
            name = _local(noun.tag)
            value = (noun.text or '').strip()
            if name in _INTERNAL_NOUNS or not value:
                continue
            if name == 'number':
                found.append(Destination(normalize_destination(value) or value, 'call'))
            elif name == 'whatsapp':
                found.append(Destination(normalize_destination(value) or value, 'whatsapp'))
            elif name == 'sip':
                if _sip_host(value) not in tenant:
                    found.append(Destination(normalize_destination(value) or value, 'call'))
            else:
                found.append(Destination(normalize_destination(value) or value, 'call'))
    return Parsed(ok=True, destinations=tuple(found))
