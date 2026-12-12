"""UI-less controller of the full-screen ``ostack-agent`` chat (openai-compat).

:class:`ChatController` owns one :class:`~ostack_agent.tui.view.ChatView`,
the conversation history and at most one running turn. A UI calls
:meth:`~ChatController.submit` with each input line, :meth:`cancel` for
Ctrl-C and Esc, :meth:`add_note` for a static note of the UI (e.g. the
Ctrl-D confirmation), :meth:`lines` to draw, :meth:`progress` for the
progress line
(``(phase, elapsed seconds)`` of the running turn from the injected
monotonic ``clock``, None when idle) and :meth:`toggle_last_tool` to expand
the last tool block; ``on_change()`` (optional, set at construction or later
with :meth:`~ChatController.set_on_change`) is called after every change of
the view, outside the lock, from the UI thread or the turn thread (its
exceptions are swallowed: a broken redraw never ends a turn).
:attr:`~ChatController.last_turn` is the :class:`~ostack_agent.tui.view.LastTurn`
of the last turn that finished with a ``TurnResult`` whose ``stop_reason``
is not ``cancelled`` (duration by the injected ``clock`` from the start of
the turn to its end, None when the clock fails, goes backwards or is not
finite; the result's ``usage``); a cancelled, failed or refused turn leaves
it unchanged and ``/clear`` resets it to None.

Input rules are those of the line-based chat (:func:`view.parse_command`):

- blank -> ignored (:data:`RESULT_IGNORED`);
- ``/exit``, ``/quit`` -> :data:`RESULT_EXIT` (an active turn is cancelled
  first; the UI may then :meth:`wait` for it);
- ``/help`` -> the lines of :data:`~ostack_agent.agent_app.CHAT_HELP`;
- ``/clear`` -> history dropped, view cleared, ``conversation cleared``
  (refused with a static note while a turn runs);
- ``/export [FILE.md]`` -> the existing exporter of the line-based chat
  (same messages, new file mode 0600, the path never echoed), shown as
  notes; it writes the history of the finished turns;
- ``/model`` -> the two lines of :func:`~ostack_agent.agent_app.model_lines`
  (also while a turn runs); ``/model NAME`` -> :func:`~ostack_agent.agent_app.model_command`
  of the line-based chat: only a NAME of the allowlist
  (:meth:`AgentConfig.available_models` of the section given at
  construction, fixed for the session: a switch never changes it) builds a
  provider with ``model_provider(NAME)`` (refused with a static note while
  a turn runs, the factory not called). The factory runs outside the lock;
  when a turn started meanwhile the new provider is dropped with the busy
  note. On success the next turn uses it, the history is kept and
  ``/export`` names the new model; any other NAME (or no
  ``model_provider``) gets the fixed ``unknown model`` note, never echoed;
  a failing factory leaves the model unchanged;
- ``/copy [FILE.md]`` (full-screen chat only) -> :func:`copy_answer` of
  :meth:`ChatView.last_answer_text`: without FILE.md the injected
  clipboard writer (:meth:`~ChatController.set_clipboard_writer`) gets the
  OSC 52 sequence of :func:`~ostack_agent.tui.clipboard.osc52_sequence`,
  with FILE.md the text goes to a new file through
  :func:`~ostack_agent.agent_app.copy_to_file` (the ``/export`` writer);
  one fixed note, never the text
  or the path; a running turn goes on and the history is unchanged;
- any other command -> ``unknown command``;
- a question -> refused with a static note while a turn runs
  (:data:`RESULT_BUSY`), when :func:`ostack_agent.cli.question_problem`
  refuses it (never echoed) or when the conversation is too long (the
  provider is not called); otherwise a turn starts (:data:`RESULT_STARTED`).

Audit log (M5.4 item 1c): with ``audit`` (an
:class:`~ostack_agent.agent_app.AuditSession`, one id for the whole chat)
the turn thread writes the ``question`` record of each started turn (the
active model of that turn) before ``run_turn`` is called, outside the
lock; when it fails the provider is never called and the turn is closed
with the fixed note :data:`~ostack_agent.agent_app.AUDIT_QUESTION_FAILED`
(history and :attr:`~ChatController.last_turn` unchanged). Each tool call
that gets an output is written as one ``tool`` record by an
:class:`~ostack_agent.agent_app.AuditToolRecorder` (never the output); a
failed write stops the turn (``error``, no further tool) with the fixed
note :data:`~ostack_agent.agent_app.AUDIT_TOOL_FAILED`. Refused questions,
commands and blank lines are never written.

A turn runs ``run_turn`` (default :func:`ostack_agent.agent.loop.run_turn`,
looked up at call time) in one daemon thread named :data:`THREAD_NAME`
with a fresh ``threading.Event`` as ``cancel``. Every event is applied to
the view under the lock. History as in the line-based chat: the messages
of the result after ``done``, ``max_steps``, ``timeout`` and ``error``; a
``cancelled`` turn leaves the history unchanged (like Ctrl-C). A
``TypeError``/``ValueError`` from ``run_turn`` before any event (turn not
started) or any other exception in the thread closes the turn with a
static note naming only the exception type (``TURN_FAILED`` once an event
was delivered). :meth:`~ChatController.wait` returns True only after the
last turn thread, including its final ``on_change``, has finished.

No terminal, no UI library, no child process, no network access; the
only file written is the new file of ``/export`` or ``/copy FILE.md``.
"""

import math
import threading
import time
from datetime import datetime
from typing import Any, Callable, List, Optional, Sequence, Tuple

from ostack_agent import cli
from ostack_agent.agent import loop
from ostack_agent.agent.loop import STOP_CANCELLED, STOP_DONE, TurnResult
from ostack_agent.agent.prompt import build_messages
from ostack_agent.agent.provider import ROLE_USER, Message, Provider, Usage
from ostack_agent.agent.skills import SkillLibrary
from ostack_agent.agent_app import (
    AUDIT_QUESTION_FAILED,
    AUDIT_TOOL_FAILED,
    CHAT_HELP,
    CONVERSATION_CLEARED,
    CONVERSATION_TOO_LONG,
    PROG,
    TURN_NOT_STARTED,
    UNKNOWN_COMMAND,
    AuditError,
    AuditSession,
    AuditToolRecorder,
    Console,
    Exporter,
    ModelProvider,
    conversation_too_long,
    copy_to_file,
    model_command,
    utc_now,
)
from ostack_agent.config import AgentConfig, Config
from ostack_agent.tui.clipboard import osc52_sequence
from ostack_agent.tui.view import (
    CMD_CLEAR,
    CMD_COPY,
    CMD_EMPTY,
    CMD_EXIT,
    CMD_EXPORT,
    CMD_HELP,
    CMD_MODEL,
    CMD_QUESTION,
    TURN_ACTIVE,
    ChatView,
    LastTurn,
    checked_secrets,
    clock_value,
    parse_command,
)

THREAD_NAME = "ostack-agent-turn"

# Results of ChatController.submit.
RESULT_IGNORED = "ignored"
RESULT_EXIT = "exit"
RESULT_STARTED = "started"
RESULT_HANDLED = "handled"
RESULT_BUSY = "busy"

BUSY_NOTE = f"{PROG}: {TURN_ACTIVE}"
TURN_FAILED = f"{PROG}: the turn failed ({{name}})"
QUESTION_REFUSED = f"{PROG} chat: {{problem}}"

# /copy (full-screen chat only): the extra /help line and its fixed notes.
COPY_HELP = "  /copy [FILE.md]   copy the last answer to the clipboard (OSC 52) or a new file"
NOTHING_TO_COPY = f"{PROG}: nothing to copy"
COPIED_OSC52 = (
    f"{PROG}: copied the last answer via OSC 52; "
    "if your terminal does not support it, use /copy FILE.md"
)
COPY_TOO_LARGE = f"{PROG}: the last answer is too large for OSC 52; use /copy FILE.md"
COPY_NO_TERMINAL = f"{PROG}: cannot write to the terminal; use /copy FILE.md"

RunTurn = Callable[..., TurnResult]
ClipboardWriter = Callable[[str], None]
Clock = Callable[[], datetime]
Progress = Optional[Tuple[str, float]]


def turn_elapsed(clock: Callable[[], float], started: Optional[float]) -> float:
    """Seconds since ``started`` by ``clock`` (0.0 when unknown, negative or not finite)."""
    now = clock_value(clock)
    if now is None or started is None:
        return 0.0
    elapsed = now - started
    if not math.isfinite(elapsed):  # e.g. 1e308 - -1e308
        return 0.0
    return max(elapsed, 0.0)


def turn_duration(clock: Callable[[], float], started: Optional[float]) -> Optional[float]:
    """Seconds from ``started`` to now by ``clock``; None when unknown.

    None when the clock fails, gives a bad value, went backwards or the
    difference is not finite; never raises.
    """
    now = clock_value(clock)
    if now is None or started is None:
        return None
    seconds = now - started
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def finished_turn(seconds: Optional[float], result: Any) -> Optional[LastTurn]:
    """The :class:`LastTurn` of a finished turn; None for a cancelled or failed one."""
    if not isinstance(result, TurnResult) or result.stop_reason == STOP_CANCELLED:
        return None
    usage = result.usage if isinstance(result.usage, Usage) else Usage()
    return LastTurn(seconds=seconds, usage=usage)


def _check_on_change(on_change: Any) -> None:
    if on_change is not None and not callable(on_change):
        raise TypeError("on_change must be callable")


def check_clipboard_writer(writer: Any) -> None:
    """TypeError unless ``writer`` is None or callable."""
    if writer is not None and not callable(writer):
        raise TypeError("clipboard writer must be callable")


def copy_answer(text: Optional[str], path: str, writer: Optional[ClipboardWriter]) -> str:
    """Run ``/copy [path]`` for the answer ``text``; the one fixed note. Never raises.

    ``text`` is :meth:`ChatView.last_answer_text` (None: nothing to copy).
    An empty ``path`` sends :func:`osc52_sequence` of ``text`` once to
    ``writer`` (from the caller's thread: the UI thread); else ``text``
    goes to the new file ``path`` through
    :func:`~ostack_agent.agent_app.copy_to_file` (the rules and file writer
    of ``/export``: ``.md`` only, new file, no symlink, mode 0600). The
    note never holds the text, the path or an exception text.
    """
    if text is None:
        return NOTHING_TO_COPY
    if path:
        return copy_to_file(text, path)
    sequence = osc52_sequence(text)
    if sequence is None:
        return COPY_TOO_LARGE
    if writer is None:
        return COPY_NO_TERMINAL
    try:
        writer(sequence)
    except Exception:  # a closed or broken terminal: never a traceback on screen
        return COPY_NO_TERMINAL
    return COPIED_OSC52


def _closing_result() -> TurnResult:
    """A result that closes the view's turn without a stop line."""
    return TurnResult(messages=(), text="", stop_reason=STOP_DONE, steps=0, usage=Usage())


class ChatController:
    """One chat session for a UI: input, turn thread, history (see module doc)."""

    def __init__(
        self,
        provider: Provider,
        skills: Optional[SkillLibrary],
        agent_cfg: AgentConfig,
        cfg: Config,
        secrets: Sequence[str] = (),
        *,
        clock: Callable[[], float] = time.monotonic,
        now: Optional[Clock] = None,
        run_turn: Optional[RunTurn] = None,
        on_change: Optional[Callable[[], None]] = None,
        model_provider: Optional[ModelProvider] = None,
        audit: Optional[AuditSession] = None,
        clipboard_writer: Optional[ClipboardWriter] = None,
    ) -> None:
        _check_on_change(on_change)
        check_clipboard_writer(clipboard_writer)
        # /copy without FILE.md: called from the UI thread only (in submit).
        self._clipboard_writer = clipboard_writer
        if audit is not None and not isinstance(audit, AuditSession):
            raise TypeError("audit must be an AuditSession")
        # The audit session of the whole chat (one id across /clear and /model).
        self._audit = audit
        self._secrets: Tuple[str, ...] = checked_secrets(secrets)
        self._view = ChatView(self._secrets, clock=clock)
        self._provider = provider
        self._skills = skills
        self._agent_cfg = agent_cfg
        self._clock = clock
        self._run_turn = run_turn
        self._model_provider = model_provider
        # The /model allowlist, fixed for the session (a switch replaces only
        # the active model).
        self._models: Tuple[str, ...] = agent_cfg.available_models()
        # Turns started so far: a /model switch built outside the lock is
        # dropped when this changed meanwhile.
        self._turns_started = 0
        self._on_change = on_change
        self._lock = threading.Lock()
        # None: no conversation yet (the next turn starts with build_messages).
        self._history: Optional[List[Message]] = None
        self._thread: Optional[threading.Thread] = None
        # The last turn thread started, kept until joined by wait().
        self._last_thread: Optional[threading.Thread] = None
        # True once the active turn delivered an event to the view.
        self._events_seen = False
        # clock() when the active turn started (None: unknown).
        self._turn_started: Optional[float] = None
        # Duration and usage of the last finished turn (None: none yet).
        self._last_turn: Optional[LastTurn] = None
        self._cancel: Optional[threading.Event] = None
        # Export and /model messages are collected here (UI thread only),
        # then shown as notes.
        self._console_notes: List[str] = []
        self._console = Console(
            self._console_notes.append, self._console_notes.append, self._secrets
        )
        self._exporter = Exporter(
            self._console, cfg, agent_cfg, now if now is not None else utc_now
        )

    # -- state for the UI ---------------------------------------------------

    @property
    def busy(self) -> bool:
        """True while a turn thread runs."""
        with self._lock:
            return self._thread is not None

    @property
    def model(self) -> Optional[str]:
        """The active model name as configured (raw; clean it to show it)."""
        with self._lock:
            return self._agent_cfg.model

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
        """``(phase, elapsed seconds)`` of the running turn; None when idle.

        The phase is :attr:`ChatView.phase` (one redacted line); the elapsed
        time comes from the injected ``clock`` (0.0 when it fails).
        """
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
            self._notes(CHAT_HELP + (COPY_HELP,))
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
            return self._model(command.argument)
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
        """Wait for the last turn thread; True when it has fully finished.

        The thread is joined, so its final ``on_change`` has returned too.
        """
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
                self._history = None
                self._last_turn = None
                self._view.clear()
                self._view.add_note(CONVERSATION_CLEARED)
                result = RESULT_HANDLED
        self._changed()
        return result

    def _export(self, path: str) -> None:
        with self._lock:
            history = None if self._history is None else list(self._history)
        # File I/O outside the lock; the exporter never raises ExportError.
        self._console_notes.clear()
        try:
            self._exporter.export(history, path)
        finally:
            notes = self._take_console_notes()
        self._notes(notes)

    def _copy(self, path: str) -> None:
        with self._lock:
            text = self._view.last_answer_text()
        # Terminal or file I/O outside the lock (UI thread, like /export).
        self._notes((copy_answer(text, path, self._clipboard_writer),))

    def _model(self, name: str) -> str:
        with self._lock:
            if name and self._thread is not None:
                # The running turn keeps its provider; nothing is built.
                self._view.add_note(BUSY_NOTE)
                busy = True
            else:
                busy = False
                agent_cfg = self._agent_cfg
                turns_started = self._turns_started
        if busy:
            self._changed()
            return RESULT_BUSY
        # The factory runs outside the lock (UI thread only, like /export):
        # a slow provider build never blocks the turn thread or a redraw.
        self._console_notes.clear()
        try:
            switched = model_command(
                self._console, agent_cfg, name, self._model_provider, self._models
            )
        finally:
            notes = self._take_console_notes()
        with self._lock:
            if switched is not None and (
                self._thread is not None or self._turns_started != turns_started
            ):
                # A turn started while the provider was built: it is dropped
                # and the model stays unchanged.
                self._view.add_note(BUSY_NOTE)
                result = RESULT_BUSY
            else:
                if switched is not None:
                    # The history is kept: the next turn continues it.
                    self._provider, self._agent_cfg = switched
                    self._exporter.model = self._agent_cfg.model or ""
                for note in notes:
                    self._view.add_note(note)
                result = RESULT_HANDLED
        self._changed()
        return result

    def _take_console_notes(self) -> List[str]:
        notes = list(self._console_notes)
        self._console_notes.clear()
        return notes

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
        if self._history is None:
            messages = build_messages(text)
        else:
            messages = self._history + [Message(role=ROLE_USER, content=text)]
        if conversation_too_long(messages):
            self._view.add_note(CONVERSATION_TOO_LONG)
            return RESULT_HANDLED
        cancel = threading.Event()
        self._events_seen = False
        self._turn_started = clock_value(self._clock)
        self._view.begin_turn(text)
        # The turn keeps the provider and limits it started with.
        thread = threading.Thread(
            target=self._run,
            args=(self._provider, self._agent_cfg, messages, cancel, text),
            name=THREAD_NAME,
            daemon=True,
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
        self._turns_started += 1
        return RESULT_STARTED

    # -- turn thread --------------------------------------------------------

    def _run(
        self,
        provider: Provider,
        agent_cfg: AgentConfig,
        messages: List[Message],
        cancel: threading.Event,
        question: str,
    ) -> None:
        result: Optional[TurnResult] = None
        note: Optional[str] = None
        # Set by the recorder when a tool record cannot be written.
        tool_failed: List[bool] = []
        try:
            on_event = self._on_event
            session = self._audit
            if session is not None:
                # In this thread, outside the lock: the provider is called
                # only once the question record was written.
                try:
                    session.question(agent_cfg.model, question)
                except AuditError:
                    note = AUDIT_QUESTION_FAILED
                    return
                recorder = AuditToolRecorder(session, self._clock, lambda: tool_failed.append(True))

                def on_event(event: Any) -> None:
                    self._on_event(event)
                    recorder.on_event(event)

            run_turn = self._run_turn if self._run_turn is not None else loop.run_turn
            result = run_turn(
                provider,
                messages,
                max_steps=agent_cfg.max_steps,
                timeout_s=agent_cfg.timeout_s,
                clock=self._clock,
                cancel=cancel,
                on_event=on_event,
                skills=self._skills,
            )
            if not isinstance(result, TurnResult):
                result, note = None, TURN_FAILED.format(name=type(result).__name__)
        except (TypeError, ValueError) as exc:
            with self._lock:
                started = self._events_seen
            template = TURN_FAILED if started else TURN_NOT_STARTED
            note = template.format(name=type(exc).__name__)
        except Exception as exc:  # never a traceback or exception text on screen
            note = TURN_FAILED.format(name=type(exc).__name__)
        finally:
            if tool_failed and note is None:
                note = AUDIT_TOOL_FAILED
            seconds = turn_duration(self._clock, self._turn_started)
            with self._lock:
                finished = finished_turn(seconds, result)
                if finished is not None:
                    self._last_turn = finished
                self._view.end_turn(result if result is not None else _closing_result())
                if note is not None:
                    self._view.add_note(note)
                if result is not None and result.stop_reason != STOP_CANCELLED:
                    self._history = list(result.messages)
                self._thread = None
                self._cancel = None
            self._changed()

    def _on_event(self, event: Any) -> None:
        with self._lock:
            self._events_seen = True
            self._view.on_event(event)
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
