"""Bounded VoiceML collection reads through its public list/next_page API.

Auth mapping responses may put rows in `contents` while the SDK exposes an
empty default `credential_list_mappings`. Unknown shapes fail before adoption,
creation or orphan deletion; absence must come from an actual collection.
"""
from types import SimpleNamespace

MAX_PAGES = 100
MAX_ROWS = 10000


def _page_data(page):
    if isinstance(page, dict):
        return page
    if callable(getattr(page, 'model_dump', None)):
        return page.model_dump(exclude_unset=True)
    return vars(page)


def sdk_page_items(page, collection):
    data = _page_data(page)
    rows = data.get(collection)
    contents = data.get('contents')
    if rows is None or rows == []:
        rows = contents if contents is not None else rows
    elif contents:
        # Conflicting populated envelopes cannot establish the adopted list.
        raise ValueError('VoiceML returned two populated collection envelopes.')
    if not isinstance(rows, list):
        raise ValueError('VoiceML returned no recognized %s collection.' % collection)
    result = []
    for row in rows:
        values = _page_data(row)
        if not isinstance(values.get('sid'), str) or not values['sid']:
            raise ValueError('VoiceML collection row has no durable identity.')
        if collection == 'credentials' and (not isinstance(values.get('username'), str) or not values['username']):
            raise ValueError('VoiceML credential has no username.')
        result.append(SimpleNamespace(**values))
    return result


def sdk_list(resource, collection):
    """Read complete pages before returning any inventory to mutation callers."""
    page = resource.list()
    rows, seen_links, seen_sids = [], set(), set()
    for _ in range(MAX_PAGES):
        for row in sdk_page_items(page, collection):
            if row.sid in seen_sids:
                raise ValueError('VoiceML collection repeated a remote identity.')
            seen_sids.add(row.sid)
            rows.append(row)
        if len(rows) > MAX_ROWS:
            raise ValueError('VoiceML collection exceeds the reconciliation bound.')
        link = _page_data(page).get('next_page_uri')
        if not link:
            return rows
        if not isinstance(link, str) or link in seen_links:
            raise ValueError('VoiceML collection pagination repeated or is invalid.')
        seen_links.add(link)
        # The installed SDK exposes next_page on credential/mapping resources,
        # but no iter on credentials; next_page enforces the configured origin.
        page = resource.next_page(page)
        if page is None:
            raise ValueError('VoiceML collection ended before its advertised next page.')
    raise ValueError('VoiceML collection exceeds the page reconciliation bound.')
