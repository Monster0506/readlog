from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import unquote, urlsplit

URL_START = re.compile(r'https?://', re.IGNORECASE)
URL_TOKEN = re.compile(r'''[^\s<>"`]+''')
MARKDOWN_LABEL = re.compile(r'\[[^\[\]]*\]\($')
MARKDOWN_TITLE = re.compile(r'''(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'))?[ \t]*\)''')
BAD_URL_CHAR = re.compile(r'[\s\\\x00-\x1f\x7f]|%(?![a-fA-F0-9]{2})')
TRACKING_KEYS = frozenset({
    'dclid', 'fbclid', 'gbraid', 'gclid', 'igshid', 'mc_cid', 'mc_eid', 'msclkid', 'srsltid',
    'ttclid', 'twclid', 'wbraid',
})

UrlKey = tuple[str, str, str, str | None, str]


def strip_tracking(url: str) -> str:
    before_fragment, hash_mark, fragment = url.partition('#')
    base, question, query = before_fragment.partition('?')
    if not question or not query:
        return url
    kept = []
    for field in query.split('&'):
        name = unquote(field.partition('=')[0]).lower()
        if not name.startswith('utm_') and name not in TRACKING_KEYS:
            kept.append(field)
    return base + ('?' + '&'.join(kept) if kept else '') + hash_mark + fragment


def url_key(url: str) -> UrlKey | None:
    if BAD_URL_CHAR.search(url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in ('http', 'https') or not host:
        return None

    userinfo, at, authority = parts.netloc.rpartition('@')
    if authority.startswith('['):
        end = authority.index(']') + 1
        address, zone, scope = authority[1:end - 1].partition('%')
        hostname, port_text = f'[{address.lower()}{zone}{scope}]', authority[end:]
        if port_text and not port_text.startswith(':'):
            return None
    else:
        raw_host, colon, raw_port = authority.partition(':')
        if not any(ch.isalnum() for ch in raw_host) or any(
            ch.isascii() and not (ch.isalnum() or ch in '._-') for ch in raw_host
        ):
            return None
        hostname, port_text = raw_host.lower(), colon + raw_port
    if port_text == ':':
        return None
    if port == (80 if parts.scheme == 'http' else 443):
        port_text = ''

    _, question, query = strip_tracking(url).partition('#')[0].partition('?')
    return parts.scheme, userinfo + at + hostname + port_text, parts.path, query if question else None, parts.fragment


def _bare_end(line: str, start: int, end: int) -> int:
    limit = end
    opened = {'(': 0, '[': 0, '{': 0}
    closing = {')': '(', ']': '[', '}': '{'}
    for i in range(start, end):
        ch = line[i]
        if ch in opened:
            opened[ch] += 1
        elif ch in closing:
            opener = closing[ch]
            if not opened[opener]:
                limit = i
                break
            opened[opener] -= 1
    return limit


def line_links(line: str) -> Iterable[tuple[str, UrlKey, int, int]]:
    offset = 0
    for match in URL_START.finditer(line):
        start = match.start()
        if start < offset or (start and (line[start - 1].isalnum() or line[start - 1] in '_@')):
            continue
        token = URL_TOKEN.match(line, start)
        if token is None:
            continue
        angled = start > 0 and line[start - 1] == '<' and line[token.end():token.end() + 1] == '>'
        span_start = start - angled
        end = token.end() if angled else _bare_end(line, start, token.end())
        offset = end + angled
        label = MARKDOWN_LABEL.search(line, 0, span_start)
        if label and (title := MARKDOWN_TITLE.match(line, offset)):
            span_start, offset = label.start(), title.end()
        elif not angled:
            while end > start and line[end - 1] in '.,;:!?':
                end -= 1
            offset = end
        url = line[start:end]
        if (key := url_key(url)) is not None:
            yield url, key, span_start, offset


def note_text(body: str) -> str:
    first, _, rest = body.strip().partition('\n')
    chunks: list[str] = []
    offset = 0
    for _, _, start, end in line_links(first):
        chunks.append(first[offset:start])
        offset = end
    chunks.append(first[offset:])
    inline = ''.join(chunks).strip()
    if offset and not inline.strip(' \t.,;:!?()[]{}<>|'):
        inline = ''
    return '\n'.join(part for part in (inline, rest.strip()) if part)


