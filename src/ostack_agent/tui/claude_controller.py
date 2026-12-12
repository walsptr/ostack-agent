"""UI-less controller of the full-screen ``ostack-agent`` chat (claude-code).

:class:`ClaudeChatController` has the interface of
:class:`~ostack_agent.tui.controller.ChatController` (``submit``,
``cancel``, ``wait``, ``lines``, ``progress``, ``add_note``, ``toggle_last_tool``,
``set_on_change``, ``busy``, ``last_turn`` and the same ``RESULT_*`` values;
the elapsed time of ``progress`` and the duration of ``last_turn`` come from
the injected monotonic ``clock``, the usage of ``last_turn`` is
``ClaudeTurn.usage``; a cancelled, failed or refused turn leaves
``last_turn`` unchanged and ``/clear`` resets it), so
:mod:`ostack_agent.tui.app` drives either one. The Claude session is
injected (duck-typed: ``turn(question, *, cancel)`` returning an iterator
of stream items, and ``reset()``); this module starts no process itself.

Input rules are those of the line-based claude-code chat:

- blank -> ignored; ``/exit``, ``/quit`` -> the active turn is cancelled,
  then :data:`RESULT_EXIT`;
- ``/help`` -> the lines of :data:`~ostack_agent.agent_app.CLAUDE_CHAT_HELP`;
- ``/clear`` -> ``session.reset()``, view and export history cleared,
  ``conversation cleared`` (refused with a static note while a turn runs,
  ``reset()`` not called);
- ``/export [FILE.md]`` -> the exporter of the line-based chat with
  provider ``claude-code`` and the model of the first ``SessionInfo``
  (empty before), writing :class:`~ostack_agent.agent_app.ShownHistory`
  and its ``omitted`` count;
- ``/model`` (with or without NAME) -> the static lines of the line-based
  claude-code chat: ``model: <the model of the first SessionInfo or ->``
  and :data:`~ostack_agent.agent_app.CLAUDE_MODEL_FIXED` (NAME never
  echoed, no turn, no process);
- ``/copy [FILE.md]`` -> :func:`~ostack_agent.tui.controller.copy_answer`
  as in :class:`~ostack_agent.tui.controller.ChatController` (clipboard
  writer injected, set with :meth:`set_clipboard_writer`);
- any other command -> ``unknown command``;
- a question -> refused with a static note while a turn runs
  (:data:`RESULT_BUSY`) or when :func:`ostack_agent.cli.question_problem`
  refuses it (never echoed); otherwise a turn starts.

A turn runs in one daemon thread named :data:`THREAD_NAME`: ``session.turn``
gets a fresh ``threading.Event`` as ``cancel``, the iterator is always
closed (``contextlib.closing``) and the iteration stops at a ``result``
that is an error or a message of the Claude CLI itself
(``ProviderNotice``: the stop line is its fixed neutral message, its text
is never shown), when ``cancel`` is set, or on a ``ProviderError``. Every
item is shown through :class:`~ostack_agent.tui.view.ChatView` (texts
joined like the line-based chat with the deploy root and ``$HOME`` aliased
as in ``/export``, tool uses and results as tool blocks,
nothing for ``SessionInfo``, ``Usage`` and ``ResultInfo``); at the end the
answer is the whole final answer of the line-based chat (paths aliased) and a turn that
stopped adds its stop line. The export messages are those of the
line-based chat; a cancelled turn, a turn that did not start (``ValueError``
/``RuntimeError`` from ``session.turn``: :data:`TURN_NOT_STARTED` with the
type name only) and a failed turn (any other exception: :data:`TURN_FAILED`)
are not recorded. :meth:`~ClaudeChatController.wait` returns True only
after the last turn thread, including its final ``on_change``, finished.

Audit log (M5.4 item 1e): with ``audit`` (an
:class:`~ostack_agent.agent_app.AuditSession`, one id for the whole chat,
kept across ``/clear``) the turn thread writes the ``question`` record of
each started turn (the model of the first ``SessionInfo`` when known, else
``agent_cfg.model``) before ``session.turn`` is called, outside the lock;
when it fails ``session.turn`` is never called and the turn is closed with
the fixed note :data:`~ostack_agent.agent_app.AUDIT_QUESTION_FAILED`
(history and :attr:`~ClaudeChatController.last_turn` unchanged). Each tool
result of a seen tool use is written as one ``tool`` record by a
:class:`~ostack_agent.agent_app.ClaudeAuditRecorder` (never the output); a
failed write closes the stream (``claude`` ended and reaped), no further
item is handled and the turn stops (``error``) with the fixed note
:data:`~ostack_agent.agent_app.AUDIT_TOOL_FAILED`. Refused questions,
commands and blank lines are never written.

No terminal, no UI library, no child process, no network access.
"""

import contextlib
import threading
import time
from datetime import datetime
from typing import Any, Callable, List, Optional, Sequence, Tuple

from ostack_agent import cli
from ostack_agent.agent.loop import STOP_CANCELLED, STOP_DONE, TurnResult
from ostack_agent.agent.provider import Message, ProviderError, TextDelta
from ostack_agent.agent_app import (
    AUDIT_QUESTION_FAILED,
    AUDIT_STOP_MESSAGE,
    AUDIT_TOOL_FAILED,
    CLAUDE_CANCELLED,
    CLAUDE_CHAT_HELP,
    CLAUDE_CODE_PROVIDER,
    CLAUDE_MODEL_FIXED,
    CONVERSATION_CLEARED,
    MODEL_LINE,
    TURN_NOT_STARTED,
    UNKNOWN_COMMAND,
    AuditError,
    AuditSession,
    ClaudeAuditRecorder,
    ClaudeTurn,
    Console,
    Exporter,
    PathAliases,
    SessionInfo,
    ShownHistory,
    alias_paths,
    answer_text,
    display_line,
    stops_turn,
    utc_now,
)
from ostack_agent.config import AgentConfig, Config
from ostack_agent.tui.controller import (
    BUSY_NOTE,
    COPY_HELP,
    QUESTION_REFUSED,
    RESULT_BUSY,
    RESULT_EXIT,
    RESULT_HANDLED,
    RESULT_IGNORED,
    RESULT_STARTED,
    TURN_FAILED,
    ClipboardWriter,
    Progress,
    check_clipboard_writer,
    clock_value,
    copy_answer,
    finished_turn,
    turn_duration,
    turn_elapsed,
)
from ostack_agent.tui.view import (
    CMD_CLEAR,
    CMD_COPY,
    CMD_EMPTY,
    CMD_EXIT,
    CMD_EXPORT,
    CMD_HELP,
    CMD_MODEL,
    CMD_QUESTION,
    ChatView,
    LastTurn,
    checked_aliases,
    checked_secrets,
    parse_command,
)

__all__ = [
    "BUSY_NOTE",
    "RESULT_BUSY",
    "RESULT_EXIT",
    "RESULT_HANDLED",
    "RESULT_IGNORED",
    "RESULT_STARTED",
    "THREAD_NAME",
    "TURN_FAILED",
    "TURN_NOT_STARTED",
    "ClaudeChatController",
]

THREAD_NAME = "ostack-agent-claude-turn"
# Texts of one turn are joined like ClaudeTurn.raw_answer joins them.
TEXT_SEPARATOR = "\n\n"
SESSION_INVALID = "session must have callable turn() and reset()"

Clock = Callable[[], datetime]


def _check_on_change(on_change: Any) -> None:
    if on_change is not None and not callable(on_change):
        raise TypeError("on_change must be callable")


def _result(stop_reason: str, error: Optional[str], turn: ClaudeTurn) -> TurnResult:
    steps = turn.result.num_turns if turn.result is not None else 0
    return TurnResult(
        messages=(),
        text="",
        stop_reason=stop_reason,
        steps=steps,
        usage=turn.usage,
        error=error,
    )


def _closing_result() -> TurnResult:
    """A result that closes the view's turn without a stop line."""
    return _result(STOP_DONE, None, ClaudeTurn())


class ClaudeChatController:
    """One claude-code chat session for a UI (see module doc)."""

    def __init__(
        self,
        session: Any,
        cfg: Config,
        agent_cfg: AgentConfig,
        secrets: Sequence[str],
        aliases: PathAliases,
        *,
        now: Optional[Clock] = None,
        on_change: Optional[Callable[[], None]] = None,
        clock: Callable[[], float] = time.monotonic,
        audit: Optional[AuditSession] = None,
        clipboard_writer: Optional[ClipboardWriter] = None,
    ) -> None:
        if not callable(getattr(session, "turn", None)) or not callable(
            getattr(session, "reset", None)
        ):
            raise TypeError(SESSION_INVALID)
        _check_on_change(on_change)
        check_clipboard_writer(clipboard_writer)
        # /copy without FILE.md: called from the UI thread only (in submit).
        self._clipboard_writer = clipboard_writer
        if audit is not None and not isinstance(audit, AuditSession):
            raise TypeError("audit must be an AuditSession")
        # The audit session of the whole chat (one id across /clear).
        self._audit = audit
        self._agent_model = agent_cfg.model
        self._secrets: Tuple[str, ...] = checked_secrets(secrets)
        self._aliases = checked_aliases(aliases)
        self._view = ChatView(self._secrets, self._aliases, clock=clock)
        self._session = session
        self._clock = clock
        # clock() when the active turn started (None: unknown).
        self._turn_started: Optional[float] = None
        # Duration and usage of the last finished turn (None: none yet).
        self._last_turn: Optional[LastTurn] = None
        self._on_change = on_change
        self._lock = threading.Lock()
        self._history = ShownHistory()
        # The cleaned model of the first SessionInfo (never the id or cwd).
        self._model: Optional[str] = None
        self._thread: Optional[threading.Thread] = None
        self._last_thread: Optional[threading.Thread] = None
        self._cancel: Optional[threading.Event] = None
        self._export_notes: List[str] = []
        console = Console(self._export_notes.append, self._export_notes.append, self._secrets)
        self._exporter = Exporter(
            console,
            cfg,
            agent_cfg,
            now if now is not None else utc_now,
            provider=CLAUDE_CODE_PROVIDER,
        )

    # -- state for the UI ---------------------------------------------------

    @property
    def busy(self) -> bool:
        """True while a turn thread runs."""
        with self._lock:
            return self._thread is not None

    @property
    def model(self) -> Optional[str]:
        """The model ``claude`` reported first (cleaned), None before."""
        with self._lock:
            return self._model

    @property
    def last_turn(self) -> Optional[LastTurn]:
        """Duration and usage of the last finished turn; None before any or after ``/clear``.

        A cancelled, failed or refused turn leaves it unchanged.
        """
        with self._lock:
            return self._last_turn

    def lines(self) -> List[Tuple[str, str]]:
        """A copy of the rendered view: ``(style class, text)`` per line."""
        with self._lock:
            return list(self._view.render())

    def progress(self) -> Progress:
        """``(phase, elapsed seconds)`` of the running turn; None when idle."""
        with self._lock:
            phase = self._view.phase
            if phase is None:
                return None
            return phase, turn_elapsed(self._clock, self._turn_started)

    def set_on_change(self, on_change: Optional[Callable[[], None]]) -> None:
        """Install (or remove with None) the redraw callback."""
        _check_on_change(on_change)
        self._on_change = on_change

    def set_clipboard_writer(self, writer: Optional[ClipboardWriter]) -> None:
        """Install (or remove with None) the writer of the ``/copy`` OSC 52 sequence."""
        check_clipboard_writer(writer)
        self._clipboard_writer = writer

    def add_note(self, text: str) -> None:
        """Add one static note line (cleaned, redacted and scrubbed by the view)."""
        self._notes((text,))

    def toggle_last_tool(self) -> Optional[bool]:
        """Expand or collapse the last tool block (None when there is none)."""
        with self._lock:
            state = self._view.toggle_last_tool()
        if state is not None:
            self._changed()
        return state

    # -- input --------------------------------------------------------------

    def submit(self, text: str) -> str:
        """Handle one input line; one of the ``RESULT_*`` constants."""
        command = parse_command(text)
        kind = command.kind
        if kind == CMD_EMPTY:
            return RESULT_IGNORED
        if kind == CMD_EXIT:
            self.cancel()
            return RESULT_EXIT
        if kind == CMD_HELP:
            self._notes(CLAUDE_CHAT_HELP + (COPY_HELP,))
            return RESULT_HANDLED
        if kind == CMD_CLEAR:
            return self._clear()
        if kind == CMD_EXPORT:
            self._export(command.argument)
            return RESULT_HANDLED
        if kind == CMD_COPY:
            self._copy(command.argument)
            return RESULT_HANDLED
        if kind == CMD_MODEL:
            # Static: claude chooses its model; nothing is started.
            self._notes((MODEL_LINE.format(model=self.model or "-"), CLAUDE_MODEL_FIXED))
            return RESULT_HANDLED
        if kind == CMD_QUESTION:
            return self._question(command.argument)
        self._notes((UNKNOWN_COMMAND,))
        return RESULT_HANDLED

    def cancel(self) -> bool:
        """Ask the active turn to stop; False (no effect) when none runs."""
        with self._lock:
            if self._thread is None or self._cancel is None:
                return False
            self._cancel.set()
            return True

    def wait(self, timeout: Optional[float] = None) -> bool:
        """Wait for the last turn thread; True when it has fully finished."""
        with self._lock:
            thread = self._last_thread
        if thread is None:
            return True
        thread.join(timeout)
        if thread.is_alive():
            return False
        with self._lock:
            if self._last_thread is thread:
                self._last_thread = None
        return True

    # -- commands -----------------------------------------------------------

    def _clear(self) -> str:
        with self._lock:
            if self._thread is not None:
                self._view.add_note(BUSY_NOTE)
                result = RESULT_BUSY
            else:
                result = self._reset()
        self._changed()
        return result

    def _reset(self) -> str:
        """``/clear`` with no turn thread (lock held)."""
        try:
            # No turn iterator is open: every turn is closed in _run.
            self._session.reset()
        except RuntimeError:  # the session still holds a turn: keep everything
            self._view.add_note(BUSY_NOTE)
            return RESULT_BUSY
        self._history.clear()
        self._last_turn = None
        self._view.clear()
        self._view.add_note(CONVERSATION_CLEARED)
        return RESULT_HANDLED

    def _export(self, path: str) -> None:
        with self._lock:
            messages = self._history.messages()
            omitted = self._history.omitted
            model = self._model
        # File I/O outside the lock; the exporter never raises ExportError.
        self._export_notes.clear()
        try:
            self._exporter.model = model or ""
            self._exporter.export(messages, path, omitted=omitted)
        finally:
            notes = list(self._export_notes)
            self._export_notes.clear()
        self._notes(notes)

    def _copy(self, path: str) -> None:
        with self._lock:
            text = self._view.last_answer_text()
        # Terminal or file I/O outside the lock (UI thread, like /export).
        self._notes((copy_answer(text, path, self._clipboard_writer),))

    def _question(self, text: str) -> str:
        with self._lock:
            if self._thread is not None:
                self._view.add_note(BUSY_NOTE)
                result = RESULT_BUSY
            else:
                result = self._start(text)
        self._changed()
        return result

    def _start(self, text: str) -> str:
        """Start a turn (lock held); RESULT_HANDLED when refused."""
        problem = cli.question_problem(text)
        if problem is not None:
            self._view.add_note(QUESTION_REFUSED.format(problem=problem))
            return RESULT_HANDLED
        cancel = threading.Event()
        self._turn_started = clock_value(self._clock)
        self._view.begin_turn(text)
        thread = threading.Thread(
            target=self._run, args=(text, cancel), name=THREAD_NAME, daemon=True
        )
        try:
            thread.start()
        except RuntimeError as exc:  # no thread available: close the turn
            self._view.end_turn(_closing_result())
            self._view.add_note(TURN_NOT_STARTED.format(name=type(exc).__name__))
            return RESULT_HANDLED
        self._cancel = cancel
        self._thread = thread
        self._last_thread = thread
        return RESULT_STARTED

    # -- turn thread --------------------------------------------------------

    def _run(self, question: str, cancel: threading.Event) -> None:
        turn = ClaudeTurn()
        result: Optional[TurnResult] = None
        answer: Optional[str] = None
        messages: Optional[List[Message]] = None
        note: Optional[str] = None
        recorder: Optional[ClaudeAuditRecorder] = None
        # Set by the recorder when a tool record cannot be written.
        tool_failed: List[bool] = []
        try:
            audit_session = self._audit
            if audit_session is not None:
                with self._lock:
                    model = self._model or self._agent_model
                # In this thread, outside the lock: claude is started only
                # once the question record was written.
                try:
                    audit_session.question(model, question)
                except AuditError:
                    note = AUDIT_QUESTION_FAILED
                    return
                recorder = ClaudeAuditRecorder(
                    audit_session, self._clock, lambda: tool_failed.append(True)
                )
            try:
                stream = self._session.turn(question, cancel=cancel)
            except (ValueError, RuntimeError) as exc:
                # Fixed runner messages; only the type name is shown.
                note = TURN_NOT_STARTED.format(name=type(exc).__name__)
                stream = None
            if stream is not None:
                cancelled = self._play(stream, turn, cancel, recorder)
                answer = turn.raw_answer()
                if cancelled:
                    result = _result(STOP_CANCELLED, CLAUDE_CANCELLED, turn)
                else:
                    stop_reason, error = turn.stop()
                    result = _result(stop_reason, error, turn)
                    text = answer_text(answer)
                    messages = turn.messages(question, text, stop_reason, self._aliases)
        except Exception as exc:  # never a traceback or exception text on screen
            result, answer, messages = None, None, None
            note = TURN_FAILED.format(name=type(exc).__name__)
        finally:
            if tool_failed and note is None:
                note = AUDIT_TOOL_FAILED
            seconds = turn_duration(self._clock, self._turn_started)
            with self._lock:
                finished = finished_turn(seconds, result)
                if finished is not None:
                    self._last_turn = finished
                if result is not None:
                    shown = None if answer is None else alias_paths(answer, self._aliases)
                    self._view.end_turn(result, answer=shown)
                else:
                    self._view.end_turn(_closing_result())
                if note is not None:
                    self._view.add_note(note)
                if messages is not None:
                    self._history.add(messages)
                self._thread = None
                self._cancel = None
            self._changed()

    def _play(
        self,
        stream: Any,
        turn: ClaudeTurn,
        cancel: threading.Event,
        recorder: Optional[ClaudeAuditRecorder] = None,
    ) -> bool:
        """Show and collect the items of ``stream``; True when cancelled.

        ``recorder`` gets every item after it was shown (outside the lock);
        its :class:`AuditError` stops the iteration and the turn (``error``).
        """
        with contextlib.closing(stream):
            try:
                for item in stream:
                    if cancel.is_set():  # nothing more is shown once cancelled
                        return True
                    self._item(item, turn)
                    if recorder is not None:
                        recorder.on_item(item)
                    if stops_turn(item):
                        break
            except ProviderError as exc:
                if cancel.is_set():
                    return True
                # Fixed messages of the runner and the parser (no output, no path).
                turn.error = str(exc)
            except AuditError:
                # The recorder flagged the failure; no further item is read
                # and closing() ends and reaps claude.
                turn.error = AUDIT_STOP_MESSAGE
        return False

    def _item(self, item: Any, turn: ClaudeTurn) -> None:
        with self._lock:
            if isinstance(item, SessionInfo):
                if self._model is None and isinstance(item.model, str):
                    self._model = display_line(item.model, secrets=self._secrets)
            elif isinstance(item, TextDelta):
                if not isinstance(item.text, str):
                    return
                prefix = TEXT_SEPARATOR if turn.texts else ""
                # Each text is a whole block after a blank line: aliasing it
                # alone gives the same result as aliasing the joined answer.
                shown = alias_paths(prefix + item.text, self._aliases)
                self._view.on_event(TextDelta(shown))
            else:
                self._view.on_event(item)
            turn.add(item, self._aliases)
        self._changed()

    # -- helpers ------------------------------------------------------------

    def _notes(self, notes: Sequence[str]) -> None:
        with self._lock:
            for note in notes:
                self._view.add_note(note)
        self._changed()

    def _changed(self) -> None:
        callback = self._on_change
        if callback is None:
            return
        try:
            callback()
        except Exception:  # noqa: S110  # nosec B110  # a broken redraw must not end a turn
            pass
