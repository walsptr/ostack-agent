"""Resolve resource IDs to display names for ``ostack info`` detail views.

One :class:`NameResolver` per resource kind (flavor, volume), created once per
command. The lookup is an injected read method of a read-only facade (such as
``compute.get_flavor`` or ``block_storage.get_volume``), so no new API calls
exist here. Results are cached per ID (failures too), and at most ``limit``
lookups are made per resolver; IDs past the limit stay plain IDs.

A failed lookup (:class:`ApiError`, including :class:`NotFound` and a 403) only
means "no name": the caller shows the ID. :class:`ReadOnlyViolation` is not an
:class:`ApiError` and always propagates.

Names are cleaned like any other output value (one line, redacted, cut).
"""

from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

from ostack_agent.api.client import ApiError
from ostack_agent.output import one_line, truncate
from ostack_agent.redact import redact_text

# Volume lookups per command; attached volumes past this stay plain IDs.
MAX_VOLUME_LOOKUPS = 20
# Server lookups per command (``info volume <ID>``); servers past this stay IDs.
MAX_SERVER_LOOKUPS = 20
# Items of one list field in a detail view, including the ``... N more`` marker.
MAX_LIST_ITEMS = 50
MAX_NAME_LEN = 100


def clean_name(value: Any) -> Optional[str]:
    """A name as one short redacted line; ``None`` when empty."""
    if value is None:
        return None
    text = truncate(one_line(redact_text(str(value))), MAX_NAME_LEN)
    return text or None


def cap_items(items: Sequence[str], limit: int = MAX_LIST_ITEMS) -> List[str]:
    """At most ``limit`` items; the overflow becomes a final ``... N more`` item.

    ``limit`` counts the marker, like the line caps of :mod:`ostack_agent.output`.
    """
    if limit < 2 or len(items) <= limit:
        return list(items)
    shown = limit - 1
    return list(items[:shown]) + [f"... {len(items) - shown} more"]


def label(name: Optional[str], resource_id: str) -> str:
    """``name (id)``, or the ID alone when there is no name."""
    return f"{name} ({resource_id})" if name else resource_id


class NameResolver:
    """Cached, capped ``ID -> name`` lookups through one injected read method."""

    def __init__(
        self,
        lookup: Callable[[str], Mapping[str, Any]],
        limit: Optional[int] = None,
        accept: Optional[Callable[[str], bool]] = None,
    ) -> None:
        self._lookup = lookup
        self._limit = limit
        self._accept = accept
        self._cache: Dict[str, Optional[str]] = {}
        self.lookups = 0

    def name(self, resource_id: str) -> Optional[str]:
        """Cleaned name of ``resource_id``, or ``None`` (no name, failed, capped)."""
        if resource_id in self._cache:
            return self._cache[resource_id]
        if self._accept is not None and not self._accept(resource_id):
            self._cache[resource_id] = None
            return None
        if self._limit is not None and self.lookups >= self._limit:
            # Not cached: the cap is not a lookup result.
            return None
        self.lookups += 1
        try:
            record = self._lookup(resource_id)
        except ApiError:
            record = None
        name = clean_name(record.get("name")) if isinstance(record, Mapping) else None
        self._cache[resource_id] = name
        return name

    def names(self, resource_ids: Iterable[str]) -> Dict[str, str]:
        """``{id: name}`` for the IDs that resolved to a name."""
        found: Dict[str, str] = {}
        for resource_id in resource_ids:
            name = self.name(resource_id)
            if name:
                found[resource_id] = name
        return found
