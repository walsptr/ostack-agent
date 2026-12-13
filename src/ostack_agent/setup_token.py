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
import unicodedata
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


# --- Screen rendering (R5: `claude setup-token` of the Claude CLI 2.1.3xx) ---
#
# The Ink renderer of the Claude CLI does not print plain lines: it moves the
# cursor (``CSI n G``, ``CSI n C``, ``CSI n A``, ...) instead of writing
# spaces and only rewrites the cells that changed since the previous frame.
# Turning every cursor move into a line break (``clean_output``) then cuts
# words and can cut the token, so the stream parser alone never finds it.
# ``render_screen`` replays the output on a small virtual terminal instead
# and returns the text a person would see on the screen; the ``find_*``
# functions then run on that text (it holds no escape or control character).

# Rows of the virtual terminal kept at most (scrollback included); past it
# the result is None (fail closed).
MAX_SCREEN_ROWS = 20000
# Largest count of one cursor-move parameter that is honoured; larger ones
# are clamped (the cursor never leaves the screen).
_MAX_PARAM = 100000
_TAB = 8


def _params(raw: str) -> List[int]:
    values: List[int] = []
    for part in raw.split(";"):
        digits = "".join(ch for ch in part if "0" <= ch <= "9")
        values.append(min(int(digits), _MAX_PARAM) if digits else 0)
    return values


def _cell_width(ch: str) -> int:
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


class _Screen:
    """A minimal VT100 screen: enough for the Ink renderer of the CLI."""

    def __init__(self, rows: int, cols: int) -> None:
        self.rows = rows
        self.cols = cols
        self.lines: List[List[str]] = [[]]
        self.row = 0
        self.col = 0
        self.saved = (0, 0)
        self.overflow = False

    # Rows -----------------------------------------------------------------
    def top(self) -> int:
        """First row of the visible screen (rows above it are scrollback)."""
        return max(0, len(self.lines) - self.rows)

    def goto_row(self, row: int) -> None:
        row = max(0, row)
        if row >= MAX_SCREEN_ROWS:
            self.overflow = True
            row = MAX_SCREEN_ROWS - 1
        while len(self.lines) <= row:
            self.lines.append([])
        self.row = row

    def up(self, n: int) -> None:
        self.row = max(self.top(), self.row - max(1, n))

    def down(self, n: int) -> None:
        self.goto_row(self.row + max(1, n))

    # Cells ----------------------------------------------------------------
    def line(self) -> List[str]:
        return self.lines[self.row]

    def put(self, ch: str) -> None:
        width = _cell_width(ch)
        if width == 0:
            return
        if self.col + width > self.cols:
            self.col = 0
            self.down(1)
        line = self.line()
        while len(line) < self.col + width:
            line.append(" ")
        line[self.col] = ch
        if width == 2:
            line[self.col + 1] = ""
        self.col += width

    def erase_line(self, mode: int) -> None:
        line = self.line()
        if mode == 0:
            del line[self.col :]
        elif mode == 1:
            for i in range(min(self.col + 1, len(line))):
                line[i] = " "
        else:
            line.clear()

    def erase_display(self, mode: int) -> None:
        if mode == 0:
            self.erase_line(0)
            for line in self.lines[self.row + 1 :]:
                line.clear()
        elif mode == 1:
            for line in self.lines[self.top() : self.row]:
                line.clear()
            self.erase_line(1)
        else:
            for line in self.lines[self.top() :]:
                line.clear()

    def csi(self, raw: str, final: str) -> None:
        if raw[:1] in ("?", ">", "<", "="):
            return  # private modes and queries: no effect on the text
        params = _params(raw)
        first = params[0]
        if final == "A":
            self.up(first)
        elif final in ("B", "e"):
            self.down(first)
        elif final in ("C", "a"):
            self.col = min(self.cols - 1, self.col + max(1, first))
        elif final == "D":
            self.col = max(0, self.col - max(1, first))
        elif final == "E":
            self.down(first)
            self.col = 0
        elif final == "F":
            self.up(first)
            self.col = 0
        elif final in ("G", "`"):
            self.col = min(self.cols - 1, max(1, first) - 1)
        elif final in ("H", "f"):
            row = max(1, first)
            col = max(1, params[1]) if len(params) > 1 else 1
            self.goto_row(self.top() + min(row, self.rows) - 1)
            self.col = min(self.cols - 1, col - 1)
        elif final == "d":
            self.goto_row(self.top() + min(max(1, first), self.rows) - 1)
        elif final == "K":
            self.erase_line(first)
        elif final == "J":
            self.erase_display(first)
        elif final == "X":
            line = self.line()
            for i in range(self.col, min(len(line), self.col + max(1, first))):
                line[i] = " "
        elif final == "P":
            del self.line()[self.col : self.col + max(1, first)]
        elif final == "@":
            line = self.line()
            if self.col < len(line):
                line[self.col : self.col] = [" "] * min(max(1, first), self.cols)
                del line[self.cols :]
        elif final == "s":
            self.saved = (self.row, self.col)
        elif final == "u":
            self.goto_row(self.saved[0])
            self.col = self.saved[1]
        # Everything else (SGR "m", scroll regions, device queries ...) does
        # not change the text of the screen.

    def text(self) -> str:
        return "\n".join("".join(line).rstrip(" ") for line in self.lines)


def render_screen(data: object, rows: int = 50, cols: int = 1000) -> Optional[str]:
    """Text of the screen after replaying ``data`` on a ``rows`` x ``cols``
    virtual terminal, or ``None``.

    ``None`` when ``data`` is not bytes, is larger than
    :data:`MAX_SCAN_BYTES` or would need more than :data:`MAX_SCREEN_ROWS`
    rows. Printable characters are written at the cursor (wide characters
    take two cells, combining ones none; a character past the last column
    goes to the next row); ``\\r``, ``\\n``, BS, TAB, the cursor movements
    and erases of CSI (``A B C D E F G H f d K J X P @ s u``), ``ESC 7``/
    ``ESC 8``, ``ESC M``/``ESC D``/``ESC E`` and ``ESC c`` act like on a
    terminal; SGR, private modes, OSC (an OSC 8 link keeps its visible
    text), DCS, SOS, PM and APC leave nothing; every other control
    character is dropped. Cursor movements never leave the visible screen
    (the last ``rows`` rows); rows above it are kept as scrollback. The
    result has one ``\\n`` per row, no trailing spaces and no control
    characters. Never raises.
    """
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_SCAN_BYTES:
        return None
    if type(rows) is not int or type(cols) is not int or rows < 1 or cols < 2:
        return None
    try:
        return _render(data.decode("utf-8", errors="replace"), rows, cols)
    except Exception:  # fail closed, never raise
        return None


def _render(text: str, rows: int, cols: int) -> Optional[str]:
    screen = _Screen(rows, cols)
    state = _NORMAL
    raw: List[str] = []
    for ch in text:
        if state == _NORMAL:
            if ch == "\n" or ch in "\x0b\x0c":
                screen.down(1)
            elif ch == "\r":
                screen.col = 0
            elif ch == "\x08":
                screen.col = max(0, screen.col - 1)
            elif ch == "\t":
                screen.col = min(cols - 1, (screen.col // _TAB + 1) * _TAB)
            elif ch == _ESC:
                state = _ESC_SEEN
            elif ch == _C1_CSI:
                state, raw = _CSI, []
            elif ch == _C1_OSC or ch in _C1_STRINGS:
                state = _STRING
            elif not _is_control(ch):
                screen.put(ch)
        elif state == _ESC_SEEN:
            state = _NORMAL
            if ch == "[":
                state, raw = _CSI, []
            elif ch in _ESC_STRINGS:
                state = _STRING
            elif " " <= ch <= "/":
                state = _ESC_INTERMEDIATE
            elif ch == "7":
                screen.saved = (screen.row, screen.col)
            elif ch == "8":
                screen.goto_row(screen.saved[0])
                screen.col = screen.saved[1]
            elif ch == "M":
                screen.up(1)
            elif ch == "D":
                screen.down(1)
            elif ch == "E":
                screen.down(1)
                screen.col = 0
            elif ch == "c":
                screen.erase_display(2)
                screen.goto_row(screen.top())
                screen.col = 0
        elif state == _ESC_INTERMEDIATE:
            if not " " <= ch <= "/":
                state = _NORMAL  # nF escape such as ESC ( B: no effect on the text
        elif state == _CSI:
            if "0" <= ch <= "?" or " " <= ch <= "/":
                if len(raw) < 64:
                    raw.append(ch)
                continue
            state = _NORMAL
            if "@" <= ch <= "~":
                screen.csi("".join(raw), ch)
        elif state == _STRING:
            if ch == _BEL or ch == _C1_ST:
                state = _NORMAL
            elif ch == _ESC:
                state = _STRING_ESC
        else:  # _STRING_ESC
            state = _NORMAL if ch == "\\" else _STRING
        if screen.overflow:
            return None
    return screen.text()


def screen_text(data: object, rows: int = 50, cols: int = 1000) -> Optional[str]:
    """:func:`render_screen`, then :func:`clean_output` of that text (the
    form the ``find_*`` functions expect), or ``None``."""
    rendered = render_screen(data, rows, cols)
    if rendered is None:
        return None
    return clean_output(rendered.encode("utf-8"))


def stream_agrees(stream: object, token: str) -> bool:
    """True when every :data:`TOKEN_PREFIX` run in ``stream`` (text of
    :func:`clean_output`, where a cursor move cuts a run) is a prefix of
    ``token`` or ``token`` itself after the prefix: a different token
    printed at any time, also one erased from the screen later, refuses."""
    if not isinstance(stream, str) or not isinstance(token, str):
        return False
    try:
        for match in _TOKEN_RE.finditer(stream):
            if not token.startswith(match.group(0)):
                return False
    except Exception:  # fail closed, never raise
        return False
    return True


def find_screen_token(text: object) -> Optional[str]:
    """:func:`find_token` on rendered screen text, stricter: every line that
    holds :data:`TOKEN_PREFIX` holds it once, and ends with the token once
    gap and frame characters are stripped from its end, with the start of
    the line, a gap or a frame character right before the token (the token
    is the last word of its row, maybe after a label or inside a box).
    Anything after it on that line (another word, a second part after a
    frame character) gives ``None`` (fail closed: a token cut or covered
    on the screen is never taken)."""
    token = find_token(text)
    if token is None or not isinstance(text, str):
        return None
    try:
        for line in text.split("\n"):
            if TOKEN_PREFIX not in line:
                continue
            body = line.rstrip(_EDGE_CHARS)
            head = body[: len(body) - len(token)]
            if (
                line.count(TOKEN_PREFIX) != 1
                or not body.endswith(token)
                or (head and head[-1] not in _EDGE_CHARS)
            ):
                return None
    except Exception:  # fail closed, never raise
        return None
    return token
