"""Tests for the line-mode chat spinner (``ostack_agent.tui.line_spinner``).

No real terminal, no real thread and no sleeping: the clock, the redraw
interval and the thread maker are injected and :meth:`LineSpinner.tick` is
called by hand. :class:`SpinnerProbe` is also used by the line-mode chat
tests of both providers.
"""

import math
from typing import Any, Callable, List, Optional, Tuple

import pytest

from ostack_agent import agent_app
from ostack_agent.agent_app import Console, OutputFailed, turn_spinner
from ostack_agent.tui import line_spinner
from ostack_agent.tui.line_spinner import (
    JOIN_SECONDS,
    PHASE,
    LineSpinner,
    _interval,
    make_line_spinner,
)
from ostack_agent.tui.progress import FRAME_SECONDS, progress_line

COLUMNS = 40


class FakeThread:
    """Thread stand-in: records the call, never runs ``target``."""

    def __init__(self, target: Callable[[], None], daemon: bool) -> None:
        self.target = target
        self.daemon = daemon
        self.started = False
        self.joins: List[Optional[float]] = []

    def start(self) -> None:
        self.started = True

    def join(self, timeout: Optional[float] = None) -> None:
        self.joins.append(timeout)


class Clock:
    def __init__(self, value: Any = 100.0) -> None:
        self.value = value

    def __call__(self) -> Any:
        if isinstance(self.value, BaseException):
            raise self.value
        return self.value


class SpinnerProbe:
    """Spinner factory for chat tests: every write goes to one shared ``log``.

    ``log`` holds ``("spin", text)`` for spinner writes; the chat tests add
    their own ``("err", ...)``/``("out", ...)``/``("read", ...)`` entries.
    """

    def __init__(self, columns: int = COLUMNS) -> None:
        self.log: List[Tuple[str, Any]] = []
        self.spinners: List[LineSpinner] = []
        self.threads: List[FakeThread] = []
        self.clock = Clock()
        self.columns = columns

    def _thread(self, target: Callable[[], None], daemon: bool) -> FakeThread:
        thread = FakeThread(target, daemon)
        self.threads.append(thread)
        return thread

    def __call__(self) -> LineSpinner:
        spinner = LineSpinner(
            lambda text: self.log.append(("spin", text)),
            lambda: self.columns,
            clock=self.clock,
            thread_factory=self._thread,
        )
        self.spinners.append(spinner)
        return spinner

    def err(self, text: str) -> None:
        self.log.append(("err", text))

    def out(self, text: str) -> None:
        self.log.append(("out", text))

    def active(self) -> bool:
        return any(s.active for s in self.spinners)

    def assert_all_stopped(self) -> None:
        assert self.spinners, "no spinner was made"
        for spinner, thread in zip(self.spinners, self.threads):
            assert not spinner.active
            assert thread.started and thread.daemon
            assert thread.joins == [JOIN_SECONDS]
        assert len(self.threads) == len(self.spinners)
        # The screen is clean: the last spinner write of every turn erases.
        spins = [text for kind, text in self.log if kind == "spin"]
        assert spins and is_erase(spins[-1])


def is_erase(text: str) -> bool:
    """``\\r`` + spaces + ``\\r``: the erase of a spinner line."""
    return len(text) >= 2 and text[0] == text[-1] == "\r" and not text[1:-1].strip(" ")


def frame(elapsed: float, columns: int = COLUMNS) -> str:
    return "\r" + progress_line(PHASE, elapsed, columns - 1)


def erase(width: int) -> str:
    return "\r" + " " * width + "\r"


def _spinner(columns: Any = COLUMNS, clock: Any = None, writer: Any = None, **kw: Any):
    written: List[str] = []
    threads: List[FakeThread] = []

    def thread(target: Callable[[], None], daemon: bool) -> FakeThread:
        made = FakeThread(target, daemon)
        threads.append(made)
        return made

    spinner = LineSpinner(
        writer if writer is not None else written.append,
        columns if callable(columns) else (lambda: columns),
        clock=clock if clock is not None else Clock(),
        thread_factory=kw.pop("thread_factory", thread),
        **kw,
    )
    return spinner, written, threads


# --------------------------------------------------------------------------
# 1. activation: stderr TTY and TERM not dumb only
# --------------------------------------------------------------------------


def _make(isatty: Any, environ: Any) -> Optional[LineSpinner]:
    return make_line_spinner(
        lambda text: pytest.fail("no write"), lambda: COLUMNS, isatty=isatty, environ=environ
    )


def test_tty_and_term_make_a_spinner():
    spinner = _make(lambda: True, {"TERM": "xterm-256color"})
    assert isinstance(spinner, LineSpinner) and not spinner.active


@pytest.mark.parametrize(
    "isatty, environ",
    [
        (lambda: False, {"TERM": "xterm"}),
        (lambda: True, {"TERM": "dumb"}),
        (lambda: False, {"TERM": "dumb"}),
        (lambda: 1, {"TERM": "xterm"}),  # not a bool True
    ],
)
def test_no_spinner_without_tty_or_with_dumb_term(isatty, environ):
    assert _make(isatty, environ) is None


@pytest.mark.parametrize("error", [ValueError("closed"), OSError("bad fd"), AttributeError("x")])
def test_isatty_failure_means_no_spinner(error):
    def isatty() -> bool:
        raise error

    assert _make(isatty, {"TERM": "xterm"}) is None


def test_making_writes_nothing():
    written: List[str] = []
    make_line_spinner(written.append, lambda: COLUMNS, isatty=lambda: True, environ={})
    assert written == []


# --------------------------------------------------------------------------
# 2. drawing: stderr text, fixed phase, width, no ANSI
# --------------------------------------------------------------------------


def test_start_draws_first_frame_and_starts_daemon_thread():
    spinner, written, threads = _spinner()
    spinner.start()
    assert spinner.active
    assert written == [frame(0)]
    assert len(threads) == 1 and threads[0].started and threads[0].daemon
    spinner.start()  # idempotent while active
    assert len(threads) == 1 and written == [frame(0)]


def test_tick_advances_frame_and_elapsed():
    clock = Clock(100.0)
    spinner, written, _t = _spinner(clock=clock)
    spinner.start()
    clock.value = 100.3
    assert spinner.tick() is True
    clock.value = 165.0
    assert spinner.tick() is True
    assert written == [frame(0), frame(0.3), frame(65)]
    assert written[1].startswith("\r/ 0s  working")
    assert written[2] == "\r" + progress_line(PHASE, 65, COLUMNS - 1)
    assert "1m05s" in written[2]


def test_phase_is_fixed_ascii_and_no_ansi():
    assert PHASE == "working" and PHASE.isascii() and PHASE.isprintable()
    spinner, written, _t = _spinner()
    spinner.start()
    spinner.tick()
    spinner.stop()
    for text in written:
        assert "\x1b" not in text and "\n" not in text
        assert text.isascii()


@pytest.mark.parametrize("columns", [2, 3, 5, 9, 12, 80])
def test_line_never_wider_than_columns_minus_one(columns):
    clock = Clock(0.0)
    spinner, written, _t = _spinner(columns=columns, clock=clock)
    spinner.start()
    for value in (1.0, 61.0, 3700.0, 10.0**8):
        clock.value = value
        spinner.tick()
    spinner.stop()
    for text in written:
        if not is_erase(text):
            assert len(text) - 1 <= columns - 1


@pytest.mark.parametrize("columns", [1, 0, -3])
def test_one_column_terminal_draws_nothing_visible(columns):
    spinner, written, _t = _spinner(columns=columns)
    if columns == 1:
        spinner.start()
        spinner.tick()
        spinner.stop()
        assert written == []
    else:  # an invalid width is the default (80)
        spinner.start()
        assert written == ["\r" + progress_line(PHASE, 0, 79)]


@pytest.mark.parametrize("bad", ["80", None, True, 2.5])
def test_invalid_columns_use_default(bad):
    spinner, written, _t = _spinner(columns=lambda: bad)
    spinner.start()
    assert written == ["\r" + progress_line(PHASE, 0, 79)]


def test_columns_failure_uses_default():
    def columns() -> int:
        raise OSError("no terminal")

    spinner, written, _t = _spinner(columns=columns)
    spinner.start()
    assert written == ["\r" + progress_line(PHASE, 0, 79)]


def test_shrinking_width_erases_before_shorter_line():
    width = {"value": 40}
    spinner, written, _t = _spinner(columns=lambda: width["value"])
    spinner.start()
    first = written[0]
    width["value"] = 5
    spinner.tick()
    assert written[1] == erase(len(first) - 1)
    assert written[2] == "\r" + progress_line(PHASE, 0, 4)


# --------------------------------------------------------------------------
# 3. clock and interval
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value", [RuntimeError("clock"), math.nan, math.inf, -math.inf, "x", None, True]
)
def test_bad_clock_shows_zero_seconds(value):
    clock = Clock(value)
    spinner, written, _t = _spinner(clock=clock)
    spinner.start()
    spinner.tick()
    assert written[0] == frame(0) and "0s" in written[0]
    assert written[1] == frame(0)


def test_clock_failing_later_shows_zero_seconds():
    clock = Clock(10.0)
    spinner, written, _t = _spinner(clock=clock)
    spinner.start()
    clock.value = ValueError("broken")
    spinner.tick()
    clock.value = math.nan
    spinner.tick()
    assert written == [frame(0), frame(0), frame(0)]


def test_clock_going_back_shows_zero_seconds():
    clock = Clock(50.0)
    spinner, written, _t = _spinner(clock=clock)
    spinner.start()
    clock.value = 10.0
    spinner.tick()
    assert written[-1] == frame(0)


@pytest.mark.parametrize(
    "value, expected",
    [
        (0.5, 0.5),
        (2, 2.0),
        (0, FRAME_SECONDS),
        (-1, FRAME_SECONDS),
        (math.nan, FRAME_SECONDS),
        (math.inf, FRAME_SECONDS),
        (True, FRAME_SECONDS),
        ("1", FRAME_SECONDS),
    ],
)
def test_interval_validation(value, expected):
    assert _interval(value) == expected


class Waits:
    """Stop event stand-in: ``wait`` returns the scripted results; records timeouts."""

    def __init__(self, results: List[bool]) -> None:
        self.results = list(results)
        self.timeouts: List[float] = []

    def wait(self, timeout: float) -> bool:
        self.timeouts.append(timeout)
        return self.results.pop(0)

    def set(self) -> None:
        self.results = [True]


def test_run_loop_redraws_each_interval_until_stopped():
    spinner, written, _t = _spinner(interval=0.125)
    spinner.start()
    waits = Waits([False, False, True])
    spinner._stop = waits  # type: ignore[assignment]
    spinner._run()
    assert waits.timeouts == [0.125, 0.125, 0.125]
    assert len(written) == 3  # first frame + two ticks


def test_run_loop_ends_when_spinner_turns_off():
    spinner, written, _t = _spinner()

    def failing(text: str) -> None:
        if written:
            raise OSError("gone")
        written.append(text)

    spinner._write = failing  # type: ignore[assignment]
    spinner.start()
    waits = Waits([False, False, False])
    spinner._stop = waits  # type: ignore[assignment]
    spinner._run()
    assert waits.timeouts == [FRAME_SECONDS]  # stopped after the failed tick
    assert not spinner.active


# --------------------------------------------------------------------------
# 4. hold: erase -> write -> next redraw
# --------------------------------------------------------------------------


def test_hold_erases_then_next_tick_redraws():
    probe = SpinnerProbe()
    console = Console(probe.out, probe.err, ())
    spinner = probe()
    console.spinner = spinner
    spinner.start()
    console.err("> ostack detect")
    console.out("answer")
    probe.clock.value += 1.0
    spinner.tick()
    console.err("  exit 0")
    width = len(frame(0)) - 1
    assert probe.log == [
        ("spin", frame(0)),
        ("spin", erase(width)),
        ("err", "> ostack detect"),
        ("out", "answer"),  # nothing drawn in between: nothing to erase
        ("spin", frame(1.0)),
        ("spin", erase(len(frame(1.0)) - 1)),
        ("err", "  exit 0"),
    ]


def test_hold_holds_the_redraw_lock():
    spinner, written, _t = _spinner()
    spinner.start()
    with spinner.hold():
        assert spinner._lock._is_owned()  # type: ignore[attr-defined]
        assert written == [frame(0), erase(len(frame(0)) - 1)]
    assert not spinner._lock._is_owned()  # type: ignore[attr-defined]


def test_hold_on_stopped_spinner_writes_nothing():
    spinner, written, _t = _spinner()
    with spinner.hold():
        pass
    assert written == []


def test_console_write_error_under_hold_is_output_failed():
    probe = SpinnerProbe()

    def broken(text: str) -> None:
        raise BrokenPipeError()

    console = Console(probe.out, broken, ())
    spinner = probe()
    console.spinner = spinner
    spinner.start()
    with pytest.raises(OutputFailed):
        console.err("line")
    assert console.failed
    # The lock is released: the spinner can still be stopped.
    spinner.stop()
    assert not spinner.active


# --------------------------------------------------------------------------
# 5. stop and write failures
# --------------------------------------------------------------------------


def test_stop_erases_joins_and_silences():
    spinner, written, threads = _spinner()
    spinner.start()
    spinner.stop()
    assert written == [frame(0), erase(len(frame(0)) - 1)]
    assert threads[0].joins == [JOIN_SECONDS]
    assert spinner.tick() is False
    spinner.stop()  # idempotent
    assert written == [frame(0), erase(len(frame(0)) - 1)]
    assert threads[0].joins == [JOIN_SECONDS]


def test_stop_before_start_writes_nothing():
    spinner, written, threads = _spinner()
    spinner.stop()
    assert written == [] and threads == []


@pytest.mark.parametrize("error", [OSError("eio"), BrokenPipeError(), BlockingIOError()])
def test_write_error_in_tick_turns_spinner_off(error):
    written: List[str] = []

    def writer(text: str) -> None:
        if written:
            raise error
        written.append(text)

    spinner, _w, threads = _spinner(writer=writer)
    spinner.start()
    assert spinner.tick() is False  # no raise
    assert not spinner.active
    assert spinner.tick() is False
    spinner.stop()
    assert written == [frame(0)]
    assert threads[0].joins == [JOIN_SECONDS]


def test_write_error_on_first_frame_starts_no_thread():
    def writer(text: str) -> None:
        raise OSError("eio")

    spinner, _w, threads = _spinner(writer=writer)
    spinner.start()
    assert not spinner.active and threads == []
    spinner.stop()


def test_write_error_while_erasing_in_hold_is_silent():
    calls: List[str] = []

    def writer(text: str) -> None:
        calls.append(text)
        if len(calls) > 1:
            raise OSError("eio")

    spinner, _w, _t = _spinner(writer=writer)
    spinner.start()
    with spinner.hold():
        pass
    assert not spinner.active


@pytest.mark.parametrize("error", [RuntimeError("can't start new thread"), OSError("eagain")])
def test_thread_start_failure_means_no_spinner(error):
    def thread(target: Callable[[], None], daemon: bool) -> Any:
        raise error

    spinner, written, _t = _spinner(thread_factory=thread)
    spinner.start()
    assert not spinner.active
    assert written == [frame(0), erase(len(frame(0)) - 1)]


def test_join_of_unstarted_thread_is_silent():
    class NeverStarted(FakeThread):
        def join(self, timeout: Optional[float] = None) -> None:
            raise RuntimeError("cannot join thread before it is started")

    spinner, _w, _t = _spinner(thread_factory=NeverStarted)
    spinner.start()
    spinner.stop()


def test_real_thread_is_daemon_and_joined():
    """The default thread maker with a long interval: no redraw happens, no sleep."""
    written: List[str] = []
    spinner = LineSpinner(written.append, lambda: COLUMNS, clock=Clock(), interval=3600)
    spinner.start()
    thread = spinner._thread
    assert thread.daemon and thread.is_alive()
    spinner.stop()
    assert not thread.is_alive()
    assert written == [frame(0), erase(len(frame(0)) - 1)]


# --------------------------------------------------------------------------
# 6. turn_spinner and the default factory of agent_app
# --------------------------------------------------------------------------


def test_turn_spinner_without_factory_or_spinner():
    console = Console(lambda t: None, lambda t: None, ())
    with turn_spinner(console, None):
        assert console.spinner is None
    with turn_spinner(console, lambda: None):
        assert console.spinner is None


@pytest.mark.parametrize(
    "error", [KeyboardInterrupt(), ValueError("x"), RuntimeError("y"), OutputFailed()]
)
def test_turn_spinner_stops_on_exception(error):
    probe = SpinnerProbe()
    console = Console(probe.out, probe.err, ())
    with pytest.raises(type(error)):
        with turn_spinner(console, probe):
            assert console.spinner is probe.spinners[0] and probe.active()
            raise error
    assert console.spinner is None
    probe.assert_all_stopped()


def test_default_factory_only_with_default_stderr(monkeypatch):
    assert agent_app._spinner_factory(None, None) is agent_app.default_line_spinner
    assert agent_app._spinner_factory(None, lambda t: None) is None
    given = SpinnerProbe()
    assert agent_app._spinner_factory(given, lambda t: None) is given


def test_default_line_spinner_checks_stderr(monkeypatch):
    monkeypatch.setattr(agent_app, "_stderr_isatty", lambda: False)
    monkeypatch.setenv("TERM", "xterm")
    assert agent_app.default_line_spinner() is None
    monkeypatch.setattr(agent_app, "_stderr_isatty", lambda: True)
    monkeypatch.setenv("TERM", "dumb")
    assert agent_app.default_line_spinner() is None
    monkeypatch.setenv("TERM", "xterm")
    assert isinstance(agent_app.default_line_spinner(), LineSpinner)


def test_module_uses_standard_library_only():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(line_spinner))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add((node.module or "").split(".")[0])
    assert names <= {"contextlib", "math", "threading", "time", "typing", "ostack_agent"}
