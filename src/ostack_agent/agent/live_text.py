"""Redacted live text buffer for an answer that arrives in pieces.

:class:`LiveText` takes the text deltas of one answer (``feed``) and returns
the display lines that may be shown now; ``finish`` returns the rest. Every
line ever returned is a line of the answer exactly as the line-based chat
prints it today (with the configured secrets scrubbed before and after),
and is never changed afterwards:

- the pipeline is the same: scrub ``secrets`` (provider key value,
  ``base_url``) -> :func:`clean_text` -> :func:`redact_text` -> scrub again,
  always run on the joined text (never on one delta alone);
- lines are split AFTER :func:`clean_text`, so ``\\r\\n``, U+2028 and U+2029
  are line breaks; only complete lines are returned, the last line is held
  until :meth:`LiveText.finish`;
- fail-closed holds: nothing is returned from the line holding an open
  ``-----BEGIN ... PRIVATE KEY-----`` until its ``-----END ...`` line, nor
  from a sensitive YAML block header (``password: |``) until a complete line
  that ends the block; blank lines are held until later text shows that they
  are not trailing (the printed answer drops leading and trailing blank
  lines); an incomplete last line does not count as such text while it
  holds an escape start character or ends with the start of a secret (both
  can still make it vanish);
- a secret that contains a line break disables live output entirely: every
  line is returned by ``finish``;
- stability: before more lines are returned, the redaction of the new text
  must start with the lines already returned. If it does not, the buffer
  stops returning lines (``feed`` -> ``[]``), :attr:`LiveText.diverged`
  becomes True and ``finish`` returns only the lines of the final redaction
  after the number already returned;
- the accepted text is capped at :data:`MAX_LIVE_CHARS`: a delta that does
  not fit is dropped (with every later one), ``finish`` scrubs a trailing
  partial secret and adds the line :data:`TRUNCATED_LINE`.

Cost: the pipeline is re-run only when a delta brings a line break, and only
on the text after a safe split point (a line start whose split was checked
to give the same result), keeping the last returned line as context. A run
is skipped when only whitespace arrived since the previous run and that run
ended on a blank line (blank lines alone can never be returned). When a run
returns nothing new and the pending text is larger than
:data:`EAGER_TAIL_CHARS`, the next run waits until the pending text has
doubled, so a long held block or blank run costs linear time overall.
Skipping or delaying a run only makes lines appear later: what is returned
and :meth:`LiveText.finish` are unchanged.

Pure module: no I/O, no processes, no UI library.
"""

import re
from typing import List, Optional, Sequence, Tuple

from ostack_agent.agent.transcript import clean_text
from ostack_agent.redact import _PEM_RE, _YAML_BLOCK_RE, REDACTED, redact_text

MAX_LIVE_CHARS = 1_000_000
# Above this pending size, a run that returns nothing doubles the wait.
EAGER_TAIL_CHARS = 256
# The split point moves once this many lines after it were handled (the
# last one stays as context); fewer runs of the search, small re-runs.
ADVANCE_LINES = 4
TRUNCATED_LINE = "[answer truncated]"
# Same value as the scrub marker of the line-based chat (pinned by a test).
SCRUBBED = REDACTED

FINISHED = "live text already finished"
NOT_FINISHED = "live text not finished yet"
NOT_TEXT = "delta must be a string"
SECRETS_NOT_TEXT = "secrets must be strings"

# Characters that end a line after clean_text (``\r\n`` ends with ``\n``).
_BREAKS = ("\n", "\u2028", "\u2029")
# First characters of every escape sequence clean_text removes.
_ESCAPE_STARTS = "\x1b\x90\x98\x9b\x9d\x9e\x9f"
# Text without any other character is returned unchanged by clean_text.
_NEEDS_CLEANING = r"[^\x20-\x7e\n\t]"
# The END marker of a PEM private key block (the BEGIN..END block itself is
# the redactor's own pattern, so the hold always agrees with the redaction).
_PEM_END = "-----END "
_PEM_END_TAIL = "PRIVATE KEY-----"


def _clean(text: str) -> str:
    """:func:`clean_text`, skipping the per-character pass on plain ASCII text."""
    if re.search(_NEEDS_CLEANING, text) is None:
        return text
    return clean_text(text)


def _scrub(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, SCRUBBED)
    return text


def _common_prefix(first: Sequence[str], second: Sequence[str]) -> int:
    count = 0
    for left, right in zip(first, second):
        if left != right:
            break
        count += 1
    return count


def _break_positions(text: str) -> List[int]:
    """Offsets just after every line break character of ``text``."""
    return [index + 1 for index, ch in enumerate(text) if ch in _BREAKS]


def _hold_cut(cleaned: str) -> Optional[str]:
    """The cleaned text before the first open sensitive block, or None.

    An open PEM private key block (BEGIN without END) holds from the start of
    its line. Then, on the text with closed PEM blocks replaced (as the
    redactor sees it), a sensitive YAML block scalar holds from its header
    line while no complete line has ended the block. The returned text ends
    at a line start; the redactor's PEM substitution already applied to it
    is idempotent.
    """
    cut = len(cleaned)
    for match in _PEM_RE.finditer(cleaned):
        block = match.group(0)
        if not (_PEM_END in block and block.endswith(_PEM_END_TAIL)):
            cut = cleaned.rfind("\n", 0, match.start()) + 1
            break
    seen = _PEM_RE.sub(REDACTED, cleaned[:cut])
    for match in _YAML_BLOCK_RE.finditer(seen):
        if "\n" not in seen[match.end() :]:
            return seen[: match.start()]
    if cut < len(cleaned):
        return seen
    return None


class LiveText:
    """Line-wise, redacted, never-changing view of a growing answer."""

    def __init__(self, secrets: Sequence[str] = ()) -> None:
        if isinstance(secrets, str):
            raise TypeError(SECRETS_NOT_TEXT)
        items = tuple(secrets)
        if any(not isinstance(item, str) for item in items):
            raise TypeError(SECRETS_NOT_TEXT)
        self._secrets: Tuple[str, ...] = tuple(item for item in items if item)
        # A secret with a line break could be cut by a returned line.
        self._hold_all = any(ch in item for item in self._secrets for ch in _BREAKS)
        self._parts: List[str] = []  # every accepted delta
        self._size = 0
        self._tail: List[str] = []  # accepted text after the split point
        self._tail_len = 0
        self._tail_lines: List[str] = []  # handled lines after the split point
        self._released: List[str] = []
        self._started = False  # a line was returned (leading blanks dropped)
        self._next_run = 0  # pending size needed before the next run
        self._fresh = False  # non-whitespace text arrived since the last run
        self._open_text = False  # the last run ended on a non-blank partial line
        self._diverged = False
        self._truncated = False
        self._finished = False
        self._final: Tuple[str, ...] = ()

    @property
    def diverged(self) -> bool:
        """True once a new redaction disagreed with the lines already returned."""
        return self._diverged

    @property
    def final_lines(self) -> Tuple[str, ...]:
        """Every display line of the final redaction (after :meth:`finish`).

        The whole answer as the line-based chat prints it (configured
        secrets scrubbed), plus :data:`TRUNCATED_LINE` when the text was
        capped; also when the buffer :attr:`diverged`. RuntimeError before
        :meth:`finish`.
        """
        if not self._finished:
            raise RuntimeError(NOT_FINISHED)
        return self._final

    def _pipeline(self, raw: str) -> str:
        return _scrub(redact_text(_clean(_scrub(raw, self._secrets))), self._secrets)

    def feed(self, delta: str) -> List[str]:
        """Add ``delta``; return the new display lines that may be shown."""
        if not isinstance(delta, str):
            raise TypeError(NOT_TEXT)
        if self._finished:
            raise RuntimeError(FINISHED)
        if not delta:
            return []
        if self._truncated or self._size + len(delta) > MAX_LIVE_CHARS:
            self._truncated = True
            return []
        self._size += len(delta)
        self._parts.append(delta)
        if self._diverged or self._hold_all:
            return []
        self._tail.append(delta)
        self._tail_len += len(delta)
        if not delta.isspace():
            self._fresh = True
        if self._tail_len < self._next_run:
            return []
        if "\n" not in delta and "\u2028" not in delta and "\u2029" not in delta:
            return []
        if not (self._fresh or self._open_text):
            return []  # only blank lines arrived: nothing new to return
        return self._run()

    def _run(self) -> List[str]:
        raw = "".join(self._tail)
        self._tail = [raw]
        self._fresh = False
        cleaned = _clean(_scrub(raw, self._secrets))
        shown = _scrub(redact_text(cleaned), self._secrets)
        lines = shown.split("\n")
        # A partial line that may still vanish (an escape start can swallow
        # the next characters, a secret start can be scrubbed together with
        # them) is not content yet: blank lines before it stay held.
        unsure = self._unsure_partial(raw)
        self._open_text = bool(lines[-1].strip()) or unsure
        complete = lines[:-1]
        known = self._tail_lines
        if complete[: len(known)] != known:
            self._diverged = True
            return []
        limit = len(complete)
        held = _hold_cut(cleaned)
        if held is not None:
            held_lines = _scrub(redact_text(held), self._secrets).split("\n")[:-1]
            limit = _common_prefix(held_lines, complete)
            if limit < len(known):
                self._diverged = True
                return []
        last = len(lines) - 1 if unsure else len(lines)
        last_content = max((i for i in range(last) if lines[i].strip()), default=-1)
        out: List[str] = []
        first = len(known)
        for line in complete[first : min(limit, last_content + 1)]:
            known.append(line)
            if self._started or line:  # leading blank lines are dropped
                self._started = True
                out.append(line)
        self._released.extend(out)
        handled = len(known) > first
        if handled and len(known) >= ADVANCE_LINES:
            self._advance(raw, shown)
        if not handled and self._tail_len > EAGER_TAIL_CHARS:
            self._next_run = 2 * self._tail_len
        else:
            self._next_run = 0
        return out

    def _unsure_partial(self, raw: str) -> bool:
        """True when the raw text after the last line break may still change.

        It holds an escape start character (the escape can swallow the
        characters that follow), or it ends with the start of a configured
        secret (the whole secret is scrubbed once it arrives).
        """
        start = max(raw.rfind(ch) for ch in _BREAKS) + 1
        partial = _scrub(raw[start:], self._secrets)
        if any(ch in partial for ch in _ESCAPE_STARTS):
            return True
        for secret in self._secrets:
            for size in range(min(len(secret) - 1, len(partial)), 0, -1):
                if partial.endswith(secret[:size]):
                    return True
        return False

    def _advance(self, raw: str, shown: str) -> None:
        """Move the split point to a checked line start, keeping one line of context.

        The cut is a line start after which the handled lines but the last
        one are left behind. Tried first where one raw line gives one shown
        line, else found by bisection over the raw line starts. It is taken
        only when its last line break survives cleaning and the two halves,
        each run through the pipeline alone, give exactly ``shown``.
        """
        known = self._tail_lines
        target = len(known) - 1
        breaks = _break_positions(raw)
        cut = breaks[target - 1] if target - 1 < len(breaks) else 0
        head = self._pipeline(raw[:cut])
        if not 1 <= head.count("\n") <= target:
            cut, head = 0, ""
            low, high = 0, len(breaks) - 1
            while low <= high:
                mid = (low + high) // 2
                candidate = self._pipeline(raw[: breaks[mid]])
                if candidate.count("\n") <= target:
                    cut, head = breaks[mid], candidate
                    low = mid + 1
                else:
                    high = mid - 1
        count = head.count("\n")
        if count < 1 or not head.endswith("\n") or not self._clean_cut(raw[:cut]):
            return
        rest = raw[cut:]
        if head + self._pipeline(rest) != shown:
            return
        self._tail = [rest]
        self._tail_len = len(rest)
        del known[:count]

    def _clean_cut(self, head: str) -> bool:
        """True when the last line break of ``head`` survives cleaning.

        A line break inside an escape string (OSC, DCS, ...) is removed with
        it, and the string may go on after the cut. Only text with an escape
        start character can hold one.
        """
        scrubbed = _scrub(head, self._secrets)
        if not any(ch in scrubbed for ch in _ESCAPE_STARTS):
            return True
        return clean_text(scrubbed) == clean_text(scrubbed[:-1]) + "\n"

    def finish(self) -> List[str]:
        """Return the remaining display lines (plus the truncation marker)."""
        if self._finished:
            raise RuntimeError(FINISHED)
        self._finished = True
        raw = _scrub("".join(self._parts), self._secrets)
        text = redact_text(clean_text(raw)).strip("\n")
        text = _scrub(text if text.strip() else "", self._secrets)
        if self._truncated:
            text = self._scrub_partial(text)
        final = text.split("\n") if text else []
        count = len(self._released)
        if final[:count] != self._released:
            self._diverged = True
        out = final[count:]
        if self._truncated:
            out.append(TRUNCATED_LINE)
            final.append(TRUNCATED_LINE)
        self._final = tuple(final)
        return out

    def _scrub_partial(self, text: str) -> str:
        """Replace a trailing start of a secret cut off by the size limit."""
        for secret in self._secrets:
            for size in range(min(len(secret) - 1, len(text)), 0, -1):
                if text.endswith(secret[:size]):
                    text = text[:-size] + SCRUBBED
                    break
        return text
