"""Pure markdown block styling of the answer lines of the full-screen chat.

:func:`style_lines` maps every display line of one answer block to exactly
one ``(style class, text)`` pair; the number of pairs is the number of input
lines, so a line never moves while an answer streams. Only block syntax is
recognized, one line at a time (no inline markup, no tables):

- an ATX heading (``#`` .. ``######`` and a space) -> :data:`STYLE_MD_HEADING`
  with the ``#`` markers (and an optional closing ``#`` run) removed;
  ``#word`` and ``\\#`` stay plain text;
- a bullet (``-``, ``*``, ``+`` and a space, indented by at most
  :data:`MAX_LIST_INDENT` spaces) -> :data:`STYLE_ANSWER` with the bullet
  shown as ``-`` and its indentation kept; numbered items are unchanged;
- a code fence (``````` or ``~~~``, at least three, optional info string)
  opens a code block until a closing fence of the same character that is at
  least as long and has no info string: the fence lines are
  :data:`STYLE_MD_CODE_FENCE` (text as given), the lines inside are
  :data:`STYLE_MD_CODE` with their exact text (nothing is parsed inside).
  A fence that is still open (a streaming answer) keeps every later line of
  the same call in the code block; the state never outlives one call;
- a blockquote (``>``) -> :data:`STYLE_MD_QUOTE` shown as ``| <text>``;
- a horizontal rule (``---``, ``***``, ``___``: three or more of one of
  these and spaces) -> :data:`STYLE_MD_RULE` shown as :data:`RULE_TEXT`,
  except a line that contains :data:`REDACTION_MARKER` (``***``, what the
  redaction leaves of a secret, e.g. ``***``, ``* ***``, ``******``): it is
  never a rule, so a redaction is never hidden (asterisk rules must be
  spaced, ``* * *``);
- anything else -> :data:`STYLE_ANSWER` unchanged.

The input lines must already be display lines (cleaned, redacted and
scrubbed); this module adds only ASCII characters, never removes a
redaction marker and cuts every text to ``max_chars``. Every line is cut to
``max_chars`` plus a small prefix allowance before any matching and every
pattern is linear, so a very long model line costs no more than a short one.
It never raises: a
non-iterable input gives no pairs and an item that is not a string gives
``(STYLE_ANSWER, "")``.

Pure module: standard library only, no I/O and no UI library.
"""

import re
from typing import Any, List, Optional, Tuple

# Style classes of an answer line (the full-screen chat has a rule for each).
STYLE_ANSWER = "class:answer"
STYLE_MD_HEADING = "class:md-heading"
STYLE_MD_CODE = "class:md-code"
STYLE_MD_CODE_FENCE = "class:md-code-fence"
STYLE_MD_QUOTE = "class:md-quote"
STYLE_MD_RULE = "class:md-rule"
MD_STYLES = (
    STYLE_MD_HEADING,
    STYLE_MD_CODE,
    STYLE_MD_CODE_FENCE,
    STYLE_MD_QUOTE,
    STYLE_MD_RULE,
)

# Same value as agent_app.MAX_LINE_CHARS (a test keeps them equal).
DEFAULT_MAX_CHARS = 200
MAX_LIST_INDENT = 6
BULLET = "- "
QUOTE_MARK = "| "
RULE_TEXT = "-" * 40
# Same value as redact.REDACTED and agent_app.SCRUBBED (a test keeps them equal).
REDACTION_MARKER = "***"

# Longest prefix a recognized line can lose (heading indent and markers,
# bullet indent): a line is cut to ``max_chars`` plus this before any
# matching, so every regex works on a bounded string.
_PREFIX_SLACK = 16

# Only the opening marker is a regex; the closing ``#`` run is removed with
# plain string operations (linear, no backtracking on long lines).
_HEADING_OPEN_RE = re.compile(r" {0,3}#{1,6} +")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_BULLET_RE = re.compile(r"^( {0,6})[-*+] (.*)$")  # MAX_LIST_INDENT
_QUOTE_RE = re.compile(r"^ {0,3}> ?(.*)$")
_RULE_RE = re.compile(r"^ {0,3}([-*_])(?: *\1){2,} *$")


def _open_fence(line: str) -> Optional[str]:
    """The fence run of an opening fence line, else ``None``."""
    match = _FENCE_RE.match(line)
    if match is None:
        return None
    run, info = match.group(1), match.group(2)
    # CommonMark: the info string of a backtick fence has no backtick.
    if run[0] == "`" and "`" in info:
        return None
    return run


def _closes(line: str, fence: str) -> bool:
    match = _FENCE_RE.match(line)
    if match is None:
        return False
    run, rest = match.group(1), match.group(2)
    return run[0] == fence[0] and len(run) >= len(fence) and not rest.strip()


def _heading(line: str) -> Optional[str]:
    """The text of an ATX heading line, else ``None``."""
    match = _HEADING_OPEN_RE.match(line)
    if match is None:
        return None
    rest = line[match.end() :].rstrip(" ")
    body = rest.rstrip("#")
    if not body:
        return ""  # "# #": an empty heading (CommonMark)
    if body != rest and body.endswith(" "):
        return body.rstrip(" ")  # closing "#" run after a space
    return rest


def _block_line(line: str) -> Tuple[str, str]:
    """The style and text of one line outside a code block."""
    if REDACTION_MARKER not in line and _RULE_RE.match(line):
        return STYLE_MD_RULE, RULE_TEXT
    heading = _heading(line)
    if heading is not None:
        return STYLE_MD_HEADING, heading
    match = _BULLET_RE.match(line)
    if match is not None:
        return STYLE_ANSWER, match.group(1) + BULLET + match.group(2)
    match = _QUOTE_RE.match(line)
    if match is not None:
        return STYLE_MD_QUOTE, QUOTE_MARK + match.group(1)
    return STYLE_ANSWER, line


def style_lines(lines: Any, max_chars: int = DEFAULT_MAX_CHARS) -> List[Tuple[str, str]]:
    """One ``(style class, text)`` pair per line of one answer block."""
    if isinstance(lines, (str, bytes)):
        return []
    try:
        items = list(lines)
    except Exception:  # any failing iterable: no lines, never raise
        return []
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or max_chars < 0:
        max_chars = DEFAULT_MAX_CHARS
    out: List[Tuple[str, str]] = []
    fence: Optional[str] = None
    cap = max_chars + _PREFIX_SLACK
    for line in items:
        if not isinstance(line, str):
            out.append((STYLE_ANSWER, ""))
            continue
        line = line[:cap]  # bounded input for every match below
        if fence is not None:
            if _closes(line, fence):
                fence = None
                out.append((STYLE_MD_CODE_FENCE, line[:max_chars]))
            else:
                out.append((STYLE_MD_CODE, line[:max_chars]))
            continue
        run = _open_fence(line)
        if run is not None:
            fence = run
            out.append((STYLE_MD_CODE_FENCE, line[:max_chars]))
            continue
        style, text = _block_line(line)
        out.append((style, text[:max_chars]))
    return out
