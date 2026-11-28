"""Compact, redacted output for everything ``ostack`` prints.

Output is fed to an LLM: plain text, no colors, one line per field or row,
at most :data:`DEFAULT_MAX_LINES` lines by default. Every renderer redacts
first (:func:`redact_obj` on the structured data, before any truncation that
could cut a secret out of reach of the patterns) and runs
:func:`redact_text` over the final text again.
"""

import json
from typing import Any, Collection, List, Mapping, Sequence

from ostack_agent.redact import redact_obj, redact_text

DEFAULT_MAX_LINES = 40
MAX_VALUE_LEN = 300
MAX_CELL_LEN = 60
EMPTY = "-"


def _one_line(text: str) -> str:
    # Collapses newlines, tabs and other whitespace; drops control characters
    # so a value can never start a new output line or inject terminal escapes.
    cleaned = "".join(ch if ch.isprintable() or ch.isspace() else " " for ch in text)
    return " ".join(cleaned.split())


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(limit - 3, 0)] + "..."


def format_value(value: Any) -> str:
    """Render one (already redacted) value as a single short line."""
    if value is None or value == "" or value == [] or value == {}:
        return EMPTY
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Mapping):
        text = " ".join(f"{key}={format_value(item)}" for key, item in value.items())
    elif isinstance(value, (list, tuple)):
        text = ",".join(format_value(item) for item in value)
    else:
        text = str(value)
    return _one_line(text)


def _limit_lines(lines: List[str], max_lines: int, keep_head: int = 0) -> List[str]:
    """Cap ``lines`` at ``max_lines``; the overflow becomes ``... N more``.

    ``keep_head`` lines (e.g. a table header) are always kept and not counted
    as hidden items.
    """
    if max_lines <= 0 or len(lines) <= max_lines:
        return lines
    shown = max(max_lines - 1, keep_head)
    hidden = len(lines) - shown
    return lines[:shown] + [f"... {hidden} more"]


def _limit_lines_keep_tail(lines: List[str], max_lines: int, keep_head: int = 0) -> List[str]:
    """Like :func:`_limit_lines` but drops the oldest items (right after the
    ``keep_head`` lines) and keeps the last ones, with ``... N earlier``."""
    if max_lines <= 0 or len(lines) <= max_lines:
        return lines
    tail = max(max_lines - keep_head - 1, 0)
    hidden = len(lines) - keep_head - tail
    kept_tail = lines[len(lines) - tail :] if tail else []
    return lines[:keep_head] + [f"... {hidden} earlier"] + kept_tail


def render_record(
    record: Mapping[str, Any],
    fields: Sequence[str],
    max_lines: int = DEFAULT_MAX_LINES,
) -> str:
    """One record as ``key: value`` lines, only for ``fields``."""
    safe = redact_obj({field: record.get(field) for field in fields})
    lines = [f"{field}: {_truncate(format_value(safe[field]), MAX_VALUE_LEN)}" for field in fields]
    return redact_text("\n".join(_limit_lines(lines, max_lines)))


def render_list(
    records: Sequence[Mapping[str, Any]],
    columns: Sequence[str],
    max_lines: int = DEFAULT_MAX_LINES,
    empty: str = "(none)",
    full_columns: Collection[str] = (),
    keep_last: bool = False,
) -> str:
    """Records as an aligned table with a header row, only for ``columns``.

    Cells are cut at :data:`MAX_CELL_LEN`; ``full_columns`` (e.g. request
    IDs that must stay greppable) use the larger :data:`MAX_VALUE_LEN`.
    When the table is too long the last rows are dropped, or with
    ``keep_last`` the first rows are dropped instead (``... N earlier``
    follows the header).
    """
    if not records:
        return empty
    safe = redact_obj([{column: record.get(column) for column in columns} for record in records])
    rows = [
        [
            _truncate(
                format_value(row[column]),
                MAX_VALUE_LEN if column in full_columns else MAX_CELL_LEN,
            )
            for column in columns
        ]
        for row in safe
    ]
    widths = [
        max([len(column)] + [len(row[i]) for row in rows]) for i, column in enumerate(columns)
    ]

    def _line(cells: Sequence[str]) -> str:
        return "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(cells)).rstrip()

    lines = [_line(columns)] + [_line(row) for row in rows]
    limit = _limit_lines_keep_tail if keep_last else _limit_lines
    return redact_text("\n".join(limit(lines, max_lines, keep_head=1)))


def _json_default(obj: Any) -> str:
    # Non-JSON types (datetime, SDK objects) are stringified; redact that text too.
    return redact_text(str(obj))


def render_json(data: Any) -> str:
    """Valid JSON (no line limit); callers pass only the selected fields."""
    return json.dumps(redact_obj(data), sort_keys=False, default=_json_default)
