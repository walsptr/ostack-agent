"""Pure input helpers of the full-screen chat: history, slash completion, height.

No I/O and no UI library: :mod:`ostack_agent.tui.app` binds them to keys.

- :class:`InputHistory`: the questions and commands sent in this session,
  in memory only (never written to a file); blank input is never kept,
  an entry equal to the previous one is not added again and at most
  :data:`HISTORY_MAX` entries are kept (the oldest go first). Up walks it
  from the newest entry, Down back to the draft that was being typed.
- :func:`slash_completions` / :func:`tab_completion`: the commands of
  :data:`SLASH_COMMANDS` that start with the input, only while the input
  is a ``/`` word without any whitespace.
- :func:`slash_hint`: the one-line hint shown under the status bar while
  the input is such a ``/`` word: the matching commands and
  :data:`SLASH_HINT_TAB`, or the fixed :data:`SLASH_HINT_NONE` (the input
  is never echoed).
- :func:`input_rows`: the height of the input window, one row per line up
  to :data:`INPUT_MAX_ROWS`.
- :data:`INPUT_PLACEHOLDER`: the example question shown on an empty input
  (never sent).
"""

from typing import List, Optional, Tuple

HISTORY_MAX = 200
INPUT_MAX_ROWS = 6
# Fictitious example (no real host name or address); ASCII only.
INPUT_PLACEHOLDER = 'Ask about your cloud, e.g. "why is server web-01 in ERROR?"'
# Every command of the full-screen chat (both providers), in the order of /help
# (/copy, full-screen only, is its last line).
SLASH_COMMANDS = ("/help", "/clear", "/export", "/model", "/exit", "/quit", "/copy")
# The end of a slash hint with candidates; fixed ASCII.
SLASH_HINT_TAB = "  (Tab completes)"
# The slash hint without any candidate; fixed, never the typed text.
SLASH_HINT_NONE = "no matching command; /help lists commands"


class InputHistory:
    """In-memory input history with Up/Down navigation.

    :meth:`previous` and :meth:`following` return the text the input shows
    next, or None when there is nothing to move to (the input is kept).
    """

    def __init__(self, limit: int = HISTORY_MAX) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        self._limit = limit
        self._entries: List[str] = []
        # Index into _entries while navigating; None when not navigating.
        self._index: Optional[int] = None
        self._draft = ""

    @property
    def entries(self) -> Tuple[str, ...]:
        """The kept entries, oldest first."""
        return tuple(self._entries)

    def add(self, text: str) -> bool:
        """Remember one sent input; False when it was not kept.

        Navigation always restarts from the newest entry afterwards.
        """
        self.reset()
        if not isinstance(text, str) or not text.strip():
            return False
        if self._entries and self._entries[-1] == text:
            return False
        self._entries.append(text)
        del self._entries[: -self._limit]
        return True

    def reset(self) -> None:
        """Stop navigating (the next Up starts from the newest entry)."""
        self._index = None
        self._draft = ""

    def previous(self, current: str) -> Optional[str]:
        """Up: the next older entry; ``current`` is kept as the draft on the first Up."""
        if not self._entries:
            return None
        if self._index is None:
            self._draft = current if isinstance(current, str) else ""
            self._index = len(self._entries) - 1
            return self._entries[self._index]
        if self._index == 0:
            return None
        self._index -= 1
        return self._entries[self._index]

    def following(self) -> Optional[str]:
        """Down: the next newer entry, then the draft; None when not navigating."""
        if self._index is None:
            return None
        if self._index < len(self._entries) - 1:
            self._index += 1
            return self._entries[self._index]
        draft = self._draft
        self.reset()
        return draft


def slash_completions(text: str) -> List[str]:
    """The commands of :data:`SLASH_COMMANDS` that start with ``text``.

    Only for a ``/`` word: any other text (empty, a question, any
    whitespace or a line break) has no candidates.
    """
    if not isinstance(text, str) or not text.startswith("/"):
        return []
    if any(ch.isspace() for ch in text):
        return []
    return [command for command in SLASH_COMMANDS if command.startswith(text)]


def slash_hint(text: str, columns: int) -> Optional[str]:
    """The hint line for the input ``text``, cut to ``columns``; None: no hint.

    Only for a ``/`` word (the rule of :func:`slash_completions`): the
    matching commands in the order of :data:`SLASH_COMMANDS` followed by
    :data:`SLASH_HINT_TAB`, or :data:`SLASH_HINT_NONE` when none matches.
    Built only from fixed ASCII text, never from ``text``. A ``columns``
    that is not a positive integer gives None.
    """
    if isinstance(columns, bool) or not isinstance(columns, int) or columns < 1:
        return None
    if not isinstance(text, str) or not text.startswith("/"):
        return None
    if any(ch.isspace() for ch in text):
        return None
    candidates = slash_completions(text)
    hint = " ".join(candidates) + SLASH_HINT_TAB if candidates else SLASH_HINT_NONE
    return hint[:columns]


def _common_prefix(words: List[str]) -> str:
    first, last = min(words), max(words)
    size = 0
    while size < len(first) and first[size] == last[size]:
        size += 1
    return first[:size]


def tab_completion(text: str) -> Tuple[Optional[str], List[str]]:
    """Tab: the new input text (None: unchanged) and the candidates.

    One candidate gives that command; several give their longest common
    prefix when it is longer than ``text``.
    """
    candidates = slash_completions(text)
    if not candidates:
        return None, []
    completed = candidates[0] if len(candidates) == 1 else _common_prefix(candidates)
    if completed == text:
        return None, candidates
    return completed, candidates


def input_rows(text: str) -> int:
    """Rows of the input window: one per line, 1 to :data:`INPUT_MAX_ROWS`."""
    lines = text.count("\n") + 1 if isinstance(text, str) else 1
    return max(1, min(lines, INPUT_MAX_ROWS))
