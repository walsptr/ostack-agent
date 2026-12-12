"""Pure parser of the terminal output of ``claude setup-token``.

``ostack-agent login`` will run ``claude setup-token`` on a pseudo terminal
(a later step) and must find two things in what it prints: the login URL the
operator opens in a browser, and the long-lived token printed at the end.
This module only turns captured bytes into those two values:

* :func:`clean_output` removes ANSI/VT escape sequences and control
  characters, so only the visible text is left (a TAB becomes a space; the
  other line or page separators and every escape that may move the cursor
  or erase text become a newline, so two words are never joined);
* :func:`find_login_url` returns the one ``https://`` URL on an allowed host;
* :func:`find_token` returns the one token with the fixed prefix that passes
  :func:`ostack_agent.provider_token.valid_token`.

The two ``find_*`` functions expect text returned by :func:`clean_output`
(where every line break is ``\\n``), which is what the runner gives them.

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

# Outside an escape: characters a terminal shows as a line break (VT, FF,
# NEL, LINE SEPARATOR, PARAGRAPH SEPARATOR) become "\n", so a value never
# runs into the next word; a TAB becomes one space for the same reason.
_LINE_BREAKS = frozenset("\x0b\x0c\x85\u2028\u2029")
# Outside an escape: BS and the C1 controls (0x80..0x9F) not handled on
# their own (NEL, CSI, OSC, the string openers) may move the cursor, like
# the escapes they stand for (ESC + 0x40..0x5F): a soft line break.
_SOFT_CONTROLS = frozenset(["\x08"] + [chr(code) for code in range(0x80, 0xA0)])

_NORMAL, _ESC_SEEN, _ESC_INTERMEDIATE, _CSI, _STRING, _STRING_ESC = range(6)

# RFC 3986 characters of a URL (ASCII, printable, no space or quote).
_URL_CHARS = r"A-Za-z0-9\-._~:/?#\[\]@!$&*+,;=%"
_URL_RE = re.compile(rf"(?<![{_URL_CHARS}])https://[{_URL_CHARS}]*")
_URL_TRAILING_PUNCT = ".,;:!?"
# What may directly follow a URL candidate: ASCII whitespace or a printable
# ASCII character that is not a URL character (the end of the text too).
# Anything else (a non-ASCII or control character) means the URL may be cut
# short, so the candidate is refused, never truncated.
_URL_DELIMITERS = frozenset(" \t\n\r\x0b\x0c\"'<>()`{}|\\^")

# A whole line of URL characters: what the rest of a wrapped URL looks like.
_URL_LINE_RE = re.compile(rf"[{_URL_CHARS}]+")
_URL_PREFIX = "https://"

# "Frame" characters a terminal UI may draw around text: box drawing
# (U+2500..U+257F), block elements (U+2580..U+259F), arrows (U+2190..U+21FF)
# and the ASCII box characters "|" and "+". "-", "=" and "_" are left out on
# purpose: they are token/URL characters, and a "+---+" border is already a
# line of token characters once its "+" corners are stripped (fail closed).
FRAME_CHARS = frozenset(
    [chr(code) for code in range(0x2500, 0x2580)]
    + [chr(code) for code in range(0x2580, 0x25A0)]
    + [chr(code) for code in range(0x2190, 0x2200)]
    + ["|", "+"]
)
# Zero-width characters a terminal UI may print: ZERO WIDTH SPACE, WORD
# JOINER, ZERO WIDTH NO-BREAK SPACE (BOM). Gap characters too.
_ZERO_WIDTH = frozenset(["\u200b", "\u2060", "\ufeff"])
# "Gap" characters between a candidate and a frame or the end of its line:
# space, tab, the Unicode spaces a terminal UI may print (NBSP, OGHAM
# SPACE MARK, EN QUAD..HAIR SPACE, NARROW NBSP, MEDIUM MATHEMATICAL SPACE,
# IDEOGRAPHIC SPACE) and the zero-width characters above.
GAP_CHARS = frozenset(
    [" ", "\t", "\u00a0", "\u1680", "\u202f", "\u205f", "\u3000"]
    + [chr(code) for code in range(0x2000, 0x200B)]
    + sorted(_ZERO_WIDTH)
)
# What is stripped from both ends of the line after a suspect candidate
# before it is compared with the rest of a wrapped value: gap and frame.
_EDGE_CHARS = "".join(sorted(GAP_CHARS | FRAME_CHARS))
# The narrower strip of R4-a2d (spaces, tabs, box drawing), also tried so
# the wider strip never accepts a value the narrower one refused (a line of
# "+" only, or a "+" in front of the prefix).
_BOX_EDGE_CHARS = " \t" + "".join(chr(code) for code in range(0x2500, 0x2580))

# Characters of a token, the same set as provider_token.valid_token.
_TOKEN_CHARS = r"A-Za-z0-9._~+/=\-"  # noqa: S105  # nosec B105  # a character class
_TOKEN_RE = re.compile(rf"(?<![{_TOKEN_CHARS}]){re.escape(TOKEN_PREFIX)}[{_TOKEN_CHARS}]*")
# A whole line of token characters: what the rest of a wrapped token looks like.
_TOKEN_LINE_RE = re.compile(rf"[{_TOKEN_CHARS}]+")
# Every token character (printable ASCII only).
_TOKEN_CHARSET = frozenset(
    chr(code) for code in range(0x21, 0x7F) if _TOKEN_LINE_RE.fullmatch(chr(code)) is not None
)
# Every character that may directly end a token (after optional zero-width
# characters): ASCII whitespace, printable ASCII that is not a token
# character, a frame character or a visible gap character. A token
# character is never an end, even a frame one ("+" after a zero-width
# character is an invisible split of one token).
_TOKEN_ENDS = (
    frozenset(" \t\n\r\x0b\x0c")
    | frozenset(chr(code) for code in range(0x21, 0x7F))
    | FRAME_CHARS
    | (GAP_CHARS - _ZERO_WIDTH)
) - _TOKEN_CHARSET
# Every URL character (printable ASCII only).
_URL_CHARSET = frozenset(
    chr(code) for code in range(0x21, 0x7F) if _URL_LINE_RE.fullmatch(chr(code)) is not None
)
# Characters a soft break may split a value between: token or URL characters.
_VALUE_CHARSET = _TOKEN_CHARSET | _URL_CHARSET
# Fixed mark written right before a "joining" soft break (see _strip). It is
# neither a token end nor a URL delimiter, so a value cut by an escape is
# refused (fail closed); it carries nothing of the value.
SPLIT_MARK = "\ufffd"


def _is_control(ch: str) -> bool:
    code = ord(ch)
    return code < 0x20 or 0x7F <= code <= 0x9F


def _strip(text: str) -> str:
    """Visible text of ``text``: one linear pass of a small VT state machine.

    Outside a control string, every escape that may move the cursor or
    erase text (any escape but SGR and the control strings, also a broken
    one), BS and every C1 control but the string openers is a "soft" line
    break. A soft break never leaves a blank line: the gap characters and
    line breaks right before it are dropped, and so are the gap characters
    and line breaks after it up to the next other character. So two parts
    of one value are never joined and never more than one line apart.

    A soft break right after a value character (the last visible non-gap
    character before it is a token or URL character) followed by ANY
    visible non-gap character before a real line break (another value
    character, a frame character, a non-ASCII letter, a non-value ASCII
    character, U+FFFD, ...; SGR and control strings are not characters)
    may cut a value in two: :data:`SPLIT_MARK` is written right before its
    ``\n``, so neither part is taken as a whole value. Gap characters around
    the break are ignored (fail closed). A real line break or the end of the
    text after the soft break writes no mark.
    """
    out: List[str] = []
    state = _NORMAL
    skip_lf = False
    soft = False  # since the last soft break: only gap characters written
    last = ""  # last visible non-gap character since the last real line break
    soft_at = -1  # index in ``out`` of the pending soft "\n", or -1

    def soft_break() -> None:
        nonlocal soft, soft_at
        # Each pop removes one appended character: still linear.
        while out and (out[-1] == "\n" or out[-1] in GAP_CHARS):
            out.pop()
        out.append("\n")
        soft = True
        soft_at = len(out) - 1

    def hard_break() -> None:
        # Invariant: a real line break ends any pending soft break, so a
        # marked element is never the pending soft "\n" again (``soft_at``
        # is reset) and no mark is written across a real line break.
        nonlocal last, soft_at
        if soft:
            while out[-1] != "\n":
                out.pop()  # gap characters after the soft break
        else:
            out.append("\n")
        last = ""
        soft_at = -1

    def visible(ch: str) -> None:
        nonlocal soft, last, soft_at
        if ch in GAP_CHARS:
            out.append(ch)
            return
        # R4-a2i: any visible non-gap character after a soft break that
        # follows a value character may continue a cut value (fail closed).
        if soft_at >= 0 and last in _VALUE_CHARSET:
            out[soft_at] = SPLIT_MARK + "\n"  # one element: no shift, linear
        out.append(ch)
        soft = False
        last = ch
        soft_at = -1

    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        i += 1
        if state == _NORMAL:
            if ch == "\n":
                if not skip_lf:
                    hard_break()
                skip_lf = False
                continue
            skip_lf = False
            if ch == "\r":
                hard_break()
                skip_lf = True
            elif ch == "\t":
                visible(" ")
            elif ch in _LINE_BREAKS:
                hard_break()
            elif ch == _ESC:
                state = _ESC_SEEN
            elif ch == _C1_CSI:
                state = _CSI
            elif ch == _C1_OSC or ch in _C1_STRINGS:
                state = _STRING
            elif ch in _SOFT_CONTROLS:
                soft_break()
            elif not _is_control(ch):
                visible(ch)
            # Any other control character (C0, DEL) is dropped.
        elif state == _ESC_SEEN:
            if ch == "[":
                state = _CSI
            elif ch in _ESC_STRINGS:
                state = _STRING
            elif " " <= ch <= "/":
                state = _ESC_INTERMEDIATE
            else:
                state = _NORMAL
                soft_break()  # a two-character escape, or a broken one
                if not "0" <= ch <= "~":
                    i -= 1  # not part of the escape: read ``ch`` again
        elif state == _ESC_INTERMEDIATE:
            if " " <= ch <= "/":
                continue
            state = _NORMAL
            soft_break()  # an nF escape such as ESC ( B, or a broken one
            if not "0" <= ch <= "~":
                i -= 1
        elif state == _CSI:
            if "0" <= ch <= "?" or " " <= ch <= "/":
                continue  # parameter or intermediate character
            state = _NORMAL
            if ch == "m":
                continue  # SGR (colour, bold): no effect on the text
            soft_break()  # cursor move, erase, ...: the line ends here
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
    if state in (_ESC_SEEN, _ESC_INTERMEDIATE, _CSI):
        soft_break()  # an escape cut by the end of the text
    return "".join(out)


def clean_output(data: object) -> Optional[str]:
    """Visible text of captured terminal output, or ``None``.

    ``None`` when ``data`` is not bytes or is larger than
    :data:`MAX_SCAN_BYTES`. Otherwise the bytes are decoded as UTF-8
    (invalid bytes replaced) and every ANSI/VT escape sequence is removed:

    * SGR (``ESC [ ... m``, colour or bold) leaves nothing, so a coloured
      part inside a value keeps the value whole;
    * OSC (ended by BEL or ST; an OSC 8 hyperlink leaves only its visible
      text), DCS, SOS, PM and APC leave nothing;
    * every other escape may move the cursor or erase text, so it is a line
      break: a CSI with any other final character (``K``, ``A``, ``G``,
      ``H``, ...) or without a final character, a two-character escape
      (``ESC`` + 0x30..0x7E such as ``ESC E``, ``ESC D``, ``ESC M``,
      ``ESC 7``, ``ESC 8``), an nF escape (``ESC ( B``), a broken escape
      (``ESC`` before a character that cannot follow it), the 8-bit CSI
      (0x9B), BS and every other C1 control. Such a "soft" break never
      leaves a blank line (the gap characters and line breaks around it
      are merged into one ``\\n``), so it neither joins nor separates the
      parts of a value more than one line. When the last visible
      character before such a break is a token or URL character and ANY
      visible character follows it (gap characters skipped, no real line
      break in between: a value character, a frame character, ``é``,
      ``!``, U+FFFD, ...), :data:`SPLIT_MARK` (U+FFFD) is written right
      before the ``\n``: the break may cut a value, so :func:`find_token`
      and :func:`find_login_url` refuse the first part instead of
      returning it cut short. A real line break or the end of the text
      after the break writes no mark.

    Invalid UTF-8 bytes are decoded as U+FFFD, the same character as
    :data:`SPLIT_MARK`. This is harmless: U+FFFD is neither a token end nor
    a URL delimiter, so it can only make a value be refused.

    Outside an escape, ``\\r\\n``, ``\\r``, VT, FF, NEL (U+0085), U+2028 and
    U+2029 become ``\\n``, TAB becomes one space and every other control
    character is dropped. Inside an escape sequence these characters are
    handled by the escape state machine (swallowed by a control string).
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_SCAN_BYTES:
        return None
    try:
        # Decoded in place: no extra immutable copy of the bytes is made.
        return _strip(data.decode("utf-8", errors="replace"))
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
    part of it. A candidate must end at the end of the text, at ASCII
    whitespace or at a printable ASCII character that is not a URL character
    (``"'<>()`{}|\\^``); a candidate followed by anything else (a non-ASCII
    or control character) is ignored like any other refused candidate, never
    cut short. Every candidate is first checked for a wrap, before that
    end check: one that looks wrapped (see :class:`_WrapCheck`: the next
    line, stripped of gap and frame characters, is made of URL characters
    only and does not start with ``https://``; also when a non-delimiter gap
    or frame character such as NBSP or a box-drawing line comes first)
    makes the result ``None``, whatever other URL is found, so a one-word
    line right after the URL refuses it too (fail closed). A URL cut by a
    cursor-move or erase escape ends at :data:`SPLIT_MARK` (see
    :func:`clean_output`), which is not a delimiter: refused. The same URL
    seen twice counts once; no URL or more than one different URL gives
    ``None``.
    """
    if not isinstance(text, str):
        return None
    try:
        found = set()
        size = len(text)
        wrap = _WrapCheck(text, _URL_LINE_RE, _URL_PREFIX)
        for match in _URL_RE.finditer(text):
            end = match.end()
            # Wrap check first: a wrapped candidate refuses the whole result
            # even when the character after it is not a delimiter.
            if wrap.wrapped(end):
                return None
            if end < size and text[end] not in _URL_DELIMITERS:
                continue
            url = match.group(0).rstrip(_URL_TRAILING_PUNCT)
            if _url_ok(url):
                found.add(url)
                if len(found) > 1:
                    return None
        return found.pop() if len(found) == 1 else None
    except Exception:  # fail closed, never raise
        return None


class _WrapCheck:
    """Says whether a candidate ending at a position may go on on the next line.

    A candidate is suspect when it is followed, after optional gap
    characters (:data:`GAP_CHARS`: space, tab, Unicode spaces), by ``\\n``
    or by a frame character (:data:`FRAME_CHARS`: box drawing, block
    elements, arrows, ASCII ``|`` and ``+``; a candidate drawn inside a
    box). A suspect candidate is wrapped when the next line, with gap and
    frame characters stripped from both ends, is not empty, does not start
    with ``own_prefix`` (such a line is a candidate of its own, checked on
    its own) and is made of ``line_re`` characters only. The same test is
    also made on the line stripped of spaces, tabs and box drawing only, so
    the wider strip only ever refuses more (fail closed).

    Candidates must be given in increasing order. The answer for one line
    is kept, so every line is looked at once as "the next line" and once
    while its end is searched, however many candidates it holds: linear.
    """

    def __init__(self, text: str, line_re: "re.Pattern[str]", own_prefix: str) -> None:
        self._text = text
        self._line_re = line_re
        self._own_prefix = own_prefix
        self._newline = -1  # end of the line of the last suspect candidate
        self._result = False

    def wrapped(self, end: int) -> bool:
        text = self._text
        size = len(text)
        pos = end
        while pos < size and text[pos] in GAP_CHARS:
            pos += 1
        if pos >= size:
            return False
        ch = text[pos]
        if ch != "\n" and ch not in FRAME_CHARS:
            return False
        if pos <= self._newline:
            return self._result  # same line as the previous suspect candidate
        newline = pos if ch == "\n" else text.find("\n", pos)
        if newline == -1:
            self._newline = size
            self._result = False
            return False
        start = newline + 1
        stop = text.find("\n", start)
        line = text[start : size if stop == -1 else stop]
        self._newline = newline
        self._result = self._rest_like(line.strip(_EDGE_CHARS)) or self._rest_like(
            line.strip(_BOX_EDGE_CHARS)
        )
        return self._result

    def _rest_like(self, line: str) -> bool:
        return (
            bool(line)
            and not line.startswith(self._own_prefix)
            and self._line_re.fullmatch(line) is not None
        )


def _token_ends(text: str, end: int) -> bool:
    """Whether a token candidate ending at ``end`` really ends there.

    Zero-width characters are skipped; then the end of the text or a
    character of :data:`_TOKEN_ENDS` ends the token. Anything else (a token
    character after an invisible split, any other non-ASCII or control
    character) may hide the rest of the token: never cut short.
    """
    size = len(text)
    pos = end
    while pos < size and text[pos] in _ZERO_WIDTH:
        pos += 1
    return pos >= size or text[pos] in _TOKEN_ENDS


def find_token(text: object) -> Optional[str]:
    """The one token in ``text``, or ``None``.

    A candidate starts with :data:`TOKEN_PREFIX`, is bounded on both sides
    by a character that is not a token character (or the start/end of the
    text) and must pass :func:`provider_token.valid_token`. ``None`` when
    there is no candidate, when any candidate is not a valid token, when a
    candidate looks wrapped (see :class:`_WrapCheck`), when a candidate does
    not end cleanly, or when two different tokens are found; the same token
    seen twice counts once. A candidate ends cleanly when, after optional
    zero-width characters (U+200B, U+2060, U+FEFF), it is followed by the
    end of the text, ASCII whitespace, a printable ASCII character that is
    not a token character, a frame character (:data:`FRAME_CHARS`) or a
    visible gap character (:data:`GAP_CHARS` but the zero-width ones). Any
    other character (a token character after zero-width ones, U+200C,
    U+200D, U+00AD, a letter such as ``é``, a control character) gives
    ``None`` (fail closed: the token may go on). This includes
    :data:`SPLIT_MARK`, written by :func:`clean_output` where a cursor-move
    or erase escape may split a token.
    """
    if not isinstance(text, str):
        return None
    try:
        found = set()
        wrap = _WrapCheck(text, _TOKEN_LINE_RE, TOKEN_PREFIX)
        for match in _TOKEN_RE.finditer(text):
            candidate = match.group(0)
            end = match.end()
            # Wrap check first, then the end rule: either one refuses the
            # whole result, never a cut token.
            if (
                not provider_token.valid_token(candidate)
                or wrap.wrapped(end)
                or not _token_ends(text, end)
            ):
                return None
            found.add(candidate)
            if len(found) > 1:
                return None
        return found.pop() if len(found) == 1 else None
    except Exception:  # fail closed, never raise
        return None
