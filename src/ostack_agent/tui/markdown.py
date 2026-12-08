"""Pure markdown block styling of the answer lines of the full-screen chat.

:func:`style_lines` maps every display line of one answer block to exactly
one ``(style class, text)`` pair; the number of pairs is the number of input
lines, so a line never moves while an answer streams. Only block syntax is
recognized, one line at a time (no inline markup), plus GFM tables:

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
- a GFM table: a header line with a ``|`` directly followed by a delimiter
  line (indented by at most three spaces, every cell ``:?-+:?``, at least
  one ``|``) with the same number of cells; the body is every following
  line that is not blank, holds a ``|`` and is not a fence, up to the end
  of the call. The header is :data:`STYLE_MD_TABLE_HEAD`, the delimiter and
  the body :data:`STYLE_MD_TABLE`. Cells are split on ``|`` that is not
  escaped (``\\|`` stays in the cell as written), trimmed, padded with
  spaces to the widest cell of their column (over the table lines of this
  call) and shown as ``| a   | b |``; the delimiter as ``|-----|---|``
  (the ``:`` alignment markers are dropped). A body row with fewer cells
  is padded with empty cells; the cells beyond the header count are not
  aligned but shown as given after the aligned cells (``... | extra |``).
  A table with more than :data:`MAX_TABLE_COLUMNS` columns or an aligned
  row (extra cells included) over ``max_chars`` is shown normalized (trimmed cells, ``| ``
  separators, no padding); a normalized row that would itself be over
  ``max_chars`` is shown as its raw line (cut like any other line), so
  the table never loses text a plain line would keep. A line with ``|`` and no delimiter after it
  (e.g. command output ``a | b``) is never a table, nothing is a table
  inside a code block, and a fence, heading, quote or bullet line is never
  a table header;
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
STYLE_MD_TABLE_HEAD = "class:md-table-head"
STYLE_MD_TABLE = "class:md-table"
MD_STYLES = (
    STYLE_MD_HEADING,
    STYLE_MD_CODE,
    STYLE_MD_CODE_FENCE,
    STYLE_MD_QUOTE,
    STYLE_MD_RULE,
    STYLE_MD_TABLE_HEAD,
    STYLE_MD_TABLE,
)

# Same value as agent_app.MAX_LINE_CHARS (a test keeps them equal).
DEFAULT_MAX_CHARS = 200
MAX_LIST_INDENT = 6
BULLET = "- "
QUOTE_MARK = "| "
RULE_TEXT = "-" * 40
# Tables: more columns than this are shown normalized, without padding.
MAX_TABLE_COLUMNS = 20
TABLE_PIPE = "|"
TABLE_ESCAPE = "\\"
MAX_TABLE_INDENT = 3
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


def _split_cells(line: str) -> List[str]:
    """The trimmed cells of a table line (unescaped ``|`` only, linear)."""
    text = line.strip(" ")
    cells: List[str] = []
    start = 0
    index = 0
    ends_with_pipe = False
    size = len(text)
    while index < size:
        char = text[index]
        if char == TABLE_ESCAPE:
            index += 2  # the escaped character stays in the cell
            continue
        if char == TABLE_PIPE:
            cells.append(text[start:index])
            start = index + 1
            ends_with_pipe = start == size
        index += 1
    if not ends_with_pipe:
        cells.append(text[start:])
    if text.startswith(TABLE_PIPE) and cells:
        cells = cells[1:]  # the optional leading pipe
    return [cell.strip(" ") for cell in cells]


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _delimiter_cells(line: str) -> Optional[int]:
    """The cell count of a table delimiter line, else ``None``."""
    if TABLE_PIPE not in line or _indent(line) > MAX_TABLE_INDENT:
        return None
    cells = _split_cells(line)
    if not cells:
        return None
    for cell in cells:
        core = cell[1:] if cell.startswith(":") else cell
        core = core[:-1] if core.endswith(":") else core
        if not core or core.strip("-"):
            return None
    return len(cells)


def _table_header(line: str, following: Optional[str]) -> Optional[int]:
    """The column count when ``line`` starts a table, else ``None``."""
    if following is None or TABLE_PIPE not in line or _indent(line) > MAX_TABLE_INDENT:
        return None
    # A fence, heading, quote or bullet keeps its own meaning.
    if (
        _open_fence(line) is not None
        or _heading(line) is not None
        or _QUOTE_RE.match(line)
        or _BULLET_RE.match(line)
    ):
        return None
    count = _delimiter_cells(following)
    if count is None or len(_split_cells(line)) != count:
        return None
    return count


def _is_body(line: Optional[str]) -> bool:
    return (
        line is not None and TABLE_PIPE in line and bool(line.strip()) and _open_fence(line) is None
    )


def _row_text(cells: List[str], widths: List[int]) -> str:
    """One aligned table row; cells beyond ``widths`` are shown as given."""
    count = len(widths)
    shown = [cells[i] if i < len(cells) else "" for i in range(count)]
    parts = [shown[i].ljust(widths[i]) for i in range(count)] + cells[count:]
    return "| " + " | ".join(parts) + " |"


def _table(rows: List[str], columns: int, max_chars: int) -> List[Tuple[str, str]]:
    """The styled lines of one table: header, delimiter, then the body."""
    split = [_split_cells(row) for row in rows]
    header, body = split[0], split[2:]
    widths = [1] * columns
    for cells in [header] + body:
        for i in range(min(columns, len(cells))):
            widths[i] = max(widths[i], len(cells[i]))
    head_text = ""
    body_texts: List[str] = []
    fits = columns <= MAX_TABLE_COLUMNS and sum(widths) + 3 * columns + 1 <= max_chars
    if fits:
        delimiter = TABLE_PIPE + TABLE_PIPE.join("-" * (w + 2) for w in widths) + TABLE_PIPE
        head_text = _row_text(header, widths)
        body_texts = [_row_text(cells, widths) for cells in body]
        # Extra cells add width too: padding must never push text past the cut.
        fits = all(len(text) <= max_chars for text in [head_text] + body_texts)
    if not fits:
        # Too wide or too many columns: normalized, no padding. A normalized
        # row over ``max_chars`` is shown as the raw line instead, so the cut
        # never drops text (e.g. a trailing ``***``) the raw line would keep.
        def plain(cells: List[str], raw: str) -> str:
            text = "| " + " | ".join(cells) + " |"
            return text if len(text) <= max_chars else raw

        delimiter = TABLE_PIPE + TABLE_PIPE.join(["---"] * columns) + TABLE_PIPE
        head_text = plain(header, rows[0])
        body_texts = [plain(cells, raw) for cells, raw in zip(body, rows[2:])]
    out = [(STYLE_MD_TABLE_HEAD, head_text), (STYLE_MD_TABLE, delimiter)]
    out.extend((STYLE_MD_TABLE, text) for text in body_texts)
    return out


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
    # Bounded input for every match below; ``None`` is a non-text item.
    cut: List[Optional[str]] = [item[:cap] if isinstance(item, str) else None for item in items]
    index = 0
    total = len(cut)
    while index < total:
        line = cut[index]
        index += 1
        if line is None:
            out.append((STYLE_ANSWER, ""))
            continue
        if fence is None:
            columns = _table_header(line, cut[index] if index < total else None)
            if columns is not None:
                end = index + 1
                while end < total and _is_body(cut[end]):
                    end += 1
                rows = [line] + [row for row in cut[index:end] if row is not None]
                out.extend(
                    (style, text[:max_chars]) for style, text in _table(rows, columns, max_chars)
                )
                index = end
                continue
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
