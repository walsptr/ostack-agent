"""Pure parser of the terminal output of ``claude setup-token``.

``ostack-agent login`` will run ``claude setup-token`` on a pseudo terminal
(a later step) and must find two things in what it prints: the login URL the
operator opens in a browser, and the long-lived token printed at the end.
This module only turns captured bytes into those two values:

* :func:`clean_output` removes ANSI/VT escape sequences and control
  characters, so only the visible text is left;
* :func:`find_login_url` returns the one ``https://`` URL on an allowed host;
* :func:`find_token` returns the one token with the fixed prefix that passes
  :func:`ostack_agent.provider_token.valid_token`.

Every function fails closed: when the input is too large, ambiguous (two
different URLs or tokens) or does not match exactly, the result is ``None``.
No function raises for any input, so no exception message or traceback can
carry a token. Nothing here opens a file, runs a process or uses a socket;
the module uses the standard library plus ``provider_token.valid_token`` and
must never be imported by a read tool module.
"""

import re
from typing import List, Optional

from ostack_agent import provider_token

# Captured output larger than this is refused (fail closed), not truncated.
MAX_SCAN_BYTES = 256 * 1024
# A login URL longer than this is never accepted.
MAX_URL_CHARS = 2048
# Exact hosts a login URL may point to (no subdomain, no port, no userinfo).
LOGIN_URL_HOSTS = frozenset({"claude.ai", "claude.com", "console.anthropic.com"})
# Fixed prefix of a token printed by `claude setup-token`.
TOKEN_PREFIX = "sk-ant-"  # noqa: S105  # nosec B105  # a prefix, not a secret

_ESC = "\x1b"
_BEL = "\x07"
_C1_CSI = "\x9b"
_C1_ST = "\x9c"
_C1_OSC = "\x9d"
# C1 openers of a control string (DCS, SOS, PM, APC) ended by ST (or BEL).
_C1_STRINGS = frozenset("\x90\x98\x9e\x9f")
# Second character after ESC that opens a control string (OSC, DCS, SOS, PM, APC).
_ESC_STRINGS = frozenset("]PX^_")

_NORMAL, _ESC_SEEN, _ESC_INTERMEDIATE, _CSI, _STRING, _STRING_ESC = range(6)

# RFC 3986 characters of a URL (ASCII, printable, no space or quote).
_URL_CHARS = r"A-Za-z0-9\-._~:/?#\[\]@!$&*+,;=%"
_URL_RE = re.compile(rf"(?<![{_URL_CHARS}])https://[{_URL_CHARS}]*")
_URL_TRAILING_PUNCT = ".,;:!?"

# Characters of a token, the same set as provider_token.valid_token.
_TOKEN_CHARS = r"A-Za-z0-9._~+/=\-"  # noqa: S105  # nosec B105  # a character class
_TOKEN_RE = re.compile(rf"(?<![{_TOKEN_CHARS}]){re.escape(TOKEN_PREFIX)}[{_TOKEN_CHARS}]*")


def _is_control(ch: str) -> bool:
    code = ord(ch)
    return code < 0x20 or 0x7F <= code <= 0x9F


def _strip(text: str) -> str:
    """Visible text of ``text``: one linear pass of a small VT state machine."""
    out: List[str] = []
    state = _NORMAL
    skip_lf = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        i += 1
        if state == _NORMAL:
            if ch == "\n":
                if not skip_lf:
                    out.append("\n")
                skip_lf = False
                continue
            skip_lf = False
            if ch == "\r":
                out.append("\n")
                skip_lf = True
            elif ch == _ESC:
                state = _ESC_SEEN
            elif ch == _C1_CSI:
                state = _CSI
            elif ch == _C1_OSC or ch in _C1_STRINGS:
                state = _STRING
            elif not _is_control(ch):
                out.append(ch)
            # Any other control character (C0, DEL, C1) is dropped.
        elif state == _ESC_SEEN:
            if ch == "[":
                state = _CSI
            elif ch in _ESC_STRINGS:
                state = _STRING
            elif " " <= ch <= "/":
                state = _ESC_INTERMEDIATE
            elif "0" <= ch <= "~":
                state = _NORMAL  # a two-character escape
            else:
                # Not an escape after all: drop the ESC, read ``ch`` again.
                state = _NORMAL
                i -= 1
        elif state == _ESC_INTERMEDIATE:
            if " " <= ch <= "/":
                continue
            state = _NORMAL
            if not "0" <= ch <= "~":
                i -= 1
        elif state == _CSI:
            if "0" <= ch <= "?" or " " <= ch <= "/":
                continue  # parameter or intermediate character
            state = _NORMAL
            if not "@" <= ch <= "~":
                # A CSI without its final character ends here; read ``ch`` again.
                i -= 1
        elif state == _STRING:
            if ch == _BEL or ch == _C1_ST:
                state = _NORMAL
            elif ch == _ESC:
                state = _STRING_ESC
        else:  # _STRING_ESC
            state = _NORMAL
            if ch != "\\":
                # ESC that is not ST ends the string and starts a new escape.
                state = _ESC_SEEN
                i -= 1
    return "".join(out)


def clean_output(data: object) -> Optional[str]:
    """Visible text of captured terminal output, or ``None``.

    ``None`` when ``data`` is not bytes or is larger than
    :data:`MAX_SCAN_BYTES`. Otherwise the bytes are decoded as UTF-8
    (invalid bytes replaced), every ANSI/VT escape sequence is removed (CSI,
    also without a final character; OSC ended by BEL or ST, including OSC 8
    hyperlinks so only their visible text is left; DCS, SOS, PM, APC; two
    character escapes; their 8-bit C1 forms), ``\\r\\n`` and ``\\r`` become
    ``\\n`` and every other control character is dropped.
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_SCAN_BYTES:
        return None
    try:
        return _strip(bytes(data).decode("utf-8", errors="replace"))
    except Exception:  # fail closed, never raise
        return None


def _url_ok(url: str) -> bool:
    if len(url) > MAX_URL_CHARS:
        return False
    rest = url[len("https://") :]
    end = len(rest)
    for sep in "/?#":
        pos = rest.find(sep)
        if pos != -1:
            end = min(end, pos)
    host = rest[:end]
    # An exact host: no userinfo ("@"), no port (":"), no bracketed address.
    return host in LOGIN_URL_HOSTS


def find_login_url(text: object) -> Optional[str]:
    """The one login URL in ``text``, or ``None``.

    A login URL starts with ``https://`` (not preceded by a URL character),
    has a host listed exactly in :data:`LOGIN_URL_HOSTS` (no userinfo, no
    port), only printable ASCII URL characters and at most
    :data:`MAX_URL_CHARS` characters; trailing sentence punctuation is not
    part of it. The same URL seen twice counts once; no URL or more than one
    different URL gives ``None``.
    """
    if not isinstance(text, str):
        return None
    try:
        found = set()
        for match in _URL_RE.finditer(text):
            url = match.group(0).rstrip(_URL_TRAILING_PUNCT)
            if _url_ok(url):
                found.add(url)
                if len(found) > 1:
                    return None
        return found.pop() if len(found) == 1 else None
    except Exception:  # fail closed, never raise
        return None


def find_token(text: object) -> Optional[str]:
    """The one token in ``text``, or ``None``.

    A candidate starts with :data:`TOKEN_PREFIX`, is bounded on both sides
    by a character that is not a token character (or the start/end of the
    text) and must pass :func:`provider_token.valid_token`. ``None`` when
    there is no candidate, when any candidate is not a valid token, or when
    two different tokens are found; the same token seen twice counts once.
    """
    if not isinstance(text, str):
        return None
    try:
        found = set()
        for match in _TOKEN_RE.finditer(text):
            candidate = match.group(0)
            if not provider_token.valid_token(candidate):
                return None
            found.add(candidate)
            if len(found) > 1:
                return None
        return found.pop() if len(found) == 1 else None
    except Exception:  # fail closed, never raise
        return None
