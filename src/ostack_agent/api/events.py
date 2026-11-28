"""Shape server instance actions into the compact rows ``ostack events`` prints.

Accepts raw Nova ``os-instance-actions`` keys and openstacksdk
``ServerAction`` attribute names (they are the same names). Only the selected
fields are returned; per-action ``events`` (with ``traceback``/``details``),
``host`` and anything else in the record never reach the output.
"""

from typing import Any, Dict, Iterable, List, Mapping

# Columns of the default text table.
TEXT_COLUMNS = ("start_time", "action", "request_id", "user_id", "message")

# Fields of each ``--json`` row (text columns plus project_id).
JSON_FIELDS = ("start_time", "action", "request_id", "user_id", "project_id", "message")

# Never cut in text output: request IDs are grepped in logs.
FULL_COLUMNS = ("request_id",)


def _value(record: Mapping[str, Any], key: str) -> Any:
    value = record.get(key)
    return None if value in ("", [], {}) else value


def action_row(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Selected fields of one instance action."""
    return {name: _value(record, name) for name in JSON_FIELDS}


def _sort_key(row: Mapping[str, Any]) -> str:
    # ISO 8601 strings sort chronologically; a missing start_time sorts first.
    start = row.get("start_time")
    return "" if start is None else str(start)


def action_rows(records: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Rows sorted by ``start_time`` ascending (oldest first, newest last)."""
    return sorted((action_row(record) for record in records), key=_sort_key)
