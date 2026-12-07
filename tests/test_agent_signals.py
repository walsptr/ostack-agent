"""Tests for SIGHUP/SIGTERM on the claude-code paths (TUI part 4c-2b-1).

:class:`ostack_agent.exit_signals.ExitSignals` turns the first SIGHUP or
SIGTERM into a ``KeyboardInterrupt`` subclass in the main thread, so the
Ctrl-C cleanup of the runner ends the ``claude`` process group.
``ostack-agent ask``/``chat`` with ``claude-code`` run inside it
(:func:`ostack_agent.agent_cli.run_guarded`) and exit ``128 + signum``.

Every test runs with recording handlers for SIGHUP and SIGTERM installed
(fixture ``parent``), so a broken guard can never end the pytest process;
those handlers also are the "previous" handlers the guard must restore. The
real-process tests reuse the fake ``claude`` of
``tests/test_claude_process_group.py`` (it starts one long-sleeping child,
then hangs) and send the signal to this process from a helper thread once
the child exists. Every test is bounded in time.
"""

import ast
import errno
import os
import signal
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, cli, exit_signals
from ostack_agent.config import load_config
from ostack_agent.exit_signals import ExitSignals, SignalInterrupt, signal_exit_code
from ostack_agent.launcher import SECRET_ENV_VARS
from tests.test_claude_process_group import Group, _dead
from tests.test_claude_process_group import group as group  # noqa: F401  # pytest fixture
from tests.test_claude_runner import _watchdogs

PKG = Path(__file__).resolve().parent.parent / "src" / "ostack_agent"
QUESTION = "why is server 11111111-2222-4333-8444-555555555555 in ERROR?"
GUARDED = (signal.SIGHUP, signal.SIGTERM)
SIGNALS = pytest.mark.parametrize("sig", GUARDED, ids=["SIGHUP", "SIGTERM"])
INTERRUPTED = "ostack-agent: interrupted"

runner = CliRunner()


# --------------------------------------------------------------------------
# fixtures and helpers
# --------------------------------------------------------------------------


class Parent:
    """Recording SIGHUP/SIGTERM handlers standing in for the process's own."""

    def __init__(self) -> None:
        self.received: List[int] = []

    def __call__(self, signum: int, frame: Any) -> None:
        self.received.append(signum)


@pytest.fixture()
def parent() -> Iterator[Parent]:
    assert threading.current_thread() is threading.main_thread()
    handler = Parent()
    saved = {sig: signal.getsignal(sig) for sig in GUARDED}
    for sig in GUARDED:
        signal.signal(sig, handler)
    try:
        yield handler
    finally:
        for sig, old in saved.items():
            signal.signal(sig, signal.SIG_DFL if old is None else old)


def _handlers() -> Dict[int, Any]:
    return {sig: signal.getsignal(sig) for sig in (*GUARDED, signal.SIGINT)}


def _deliver(sig: int) -> None:
    """Send ``sig`` to this process and give the main thread time to run its handler."""
    os.kill(os.getpid(), sig)
    for _ in range(200):
        time.sleep(0.005)


def _is_guard(handler: Any) -> bool:
    return isinstance(getattr(handler, "__self__", None), ExitSignals)


# --------------------------------------------------------------------------
# 1. install only in the main thread, always restore
# --------------------------------------------------------------------------


def test_guard_installs_and_restores(parent: Parent) -> None:
    before = _handlers()
    with ExitSignals() as guard:
        assert guard.installed == GUARDED
        for sig in GUARDED:
            assert _is_guard(signal.getsignal(sig))
        assert signal.getsignal(signal.SIGINT) == before[signal.SIGINT]  # Ctrl-C untouched
    assert _handlers() == before
    assert guard.installed == () and guard.signum is None
    assert guard.exit_code(7) == 7


def test_guard_restores_after_an_exception(parent: Parent) -> None:
    before = _handlers()
    with pytest.raises(RuntimeError):
        with ExitSignals():
            raise RuntimeError("boom")
    assert _handlers() == before


@SIGNALS
def test_guard_restores_after_a_signal(parent: Parent, sig: int) -> None:
    before = _handlers()
    with pytest.raises(SignalInterrupt):
        with ExitSignals():
            _deliver(sig)
    assert _handlers() == before
    assert parent.received == []  # the guard handled it, not the old handler


def test_guard_is_a_no_op_outside_the_main_thread(parent: Parent) -> None:
    before = _handlers()
    seen: List[Any] = []

    def worker() -> None:
        try:
            with ExitSignals() as guard:
                seen.append(guard.installed)
                seen.append(_handlers())
        except BaseException as exc:  # pragma: no cover - reported below
            seen.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join(5)
    assert seen == [(), before]
    assert _handlers() == before


def test_ignored_signal_stays_ignored(parent: Parent) -> None:
    """nohup: SIGHUP ignored before the guard is left ignored."""
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    with ExitSignals() as guard:
        assert guard.installed == (signal.SIGTERM,)
        assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
        _deliver(signal.SIGHUP)  # ignored: nothing raised
    assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
    assert signal.getsignal(signal.SIGTERM) == parent


def test_previous_handler_none_restores_default(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[Tuple[int, Any]] = []
    monkeypatch.setattr(exit_signals.signal, "getsignal", lambda sig: None)
    monkeypatch.setattr(exit_signals.signal, "signal", lambda sig, h: calls.append((sig, h)))
    with ExitSignals():
        pass
    assert [c for c in calls if c[1] is signal.SIG_DFL] == [
        (sig, signal.SIG_DFL) for sig in reversed(GUARDED)
    ]


def test_failed_install_restores_what_was_installed(
    parent: Parent, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = signal.signal
    count = {"n": 0}

    def flaky(sig: int, handler: Any) -> Any:
        count["n"] += 1
        if count["n"] == 2:
            raise OSError(errno.EINVAL, "no")
        return real(sig, handler)

    monkeypatch.setattr(exit_signals.signal, "signal", flaky)
    before = _handlers()
    with pytest.raises(OSError):
        with ExitSignals():
            pytest.fail("not entered")
    monkeypatch.undo()
    assert _handlers() == before


def test_guard_is_not_reentrant(parent: Parent) -> None:
    guard = ExitSignals()
    with guard:
        with pytest.raises(RuntimeError):
            guard.__enter__()
    assert signal.getsignal(signal.SIGTERM) == parent


# --------------------------------------------------------------------------
# 2. first signal raises, later ones do not
# --------------------------------------------------------------------------


@SIGNALS
def test_first_signal_raises_later_ones_do_not(parent: Parent, sig: int) -> None:
    guard = ExitSignals()
    with guard:
        with pytest.raises(SignalInterrupt) as info:
            _deliver(sig)
        assert isinstance(info.value, KeyboardInterrupt)
        assert info.value.signum == sig and info.value.exit_code == 128 + sig
        # The cleanup is running now: further signals must not interrupt it.
        _deliver(signal.SIGTERM)
        _deliver(signal.SIGHUP)
        _deliver(sig)
    assert guard.signum == sig
    assert guard.exit_code(0) == 128 + sig
    assert parent.received == []


def test_signal_while_restoring_is_recorded_not_raised() -> None:
    guard = ExitSignals()
    guard._closing = True
    guard._handle(signal.SIGTERM, None)  # no exception
    assert guard.signum == signal.SIGTERM


def test_exit_codes() -> None:
    assert signal_exit_code(signal.SIGHUP) == 129
    assert signal_exit_code(signal.SIGTERM) == 143
    assert agent_app.interrupted_exit(KeyboardInterrupt()) == 130
    assert agent_app.interrupted_exit(SignalInterrupt(signal.SIGHUP)) == 129
    assert agent_app.interrupted_exit(SignalInterrupt(signal.SIGTERM)) == 143


# --------------------------------------------------------------------------
# 3. run_guarded: exit codes and quiet stderr
# --------------------------------------------------------------------------


def test_run_guarded_passes_the_code_through(parent: Parent) -> None:
    before = _handlers()
    seen: List[Any] = []

    def run() -> int:
        seen.append(_handlers())
        return 4

    assert agent_cli.run_guarded(run) == 4
    assert all(_is_guard(seen[0][sig]) for sig in GUARDED)
    assert seen[0][signal.SIGINT] == before[signal.SIGINT]
    assert _handlers() == before


@SIGNALS
def test_run_guarded_maps_a_handled_signal(parent: Parent, sig: int) -> None:
    def run() -> int:
        try:
            _deliver(sig)
        except KeyboardInterrupt:
            return 130  # what the claude-code runs return for Ctrl-C
        return 0

    assert agent_cli.run_guarded(run) == 128 + sig
    assert parent.received == []


@SIGNALS
def test_run_guarded_escaping_signal_is_quiet(
    parent: Parent, monkeypatch: pytest.MonkeyPatch, sig: int
) -> None:
    lines: List[str] = []

    def broken_tty(text: str) -> None:
        lines.append(text)
        raise OSError(errno.EIO, "gone")

    monkeypatch.setattr(agent_app, "write_stderr", broken_tty)
    before = _handlers()
    assert agent_cli.run_guarded(lambda: _deliver(sig) or 0) == 128 + sig
    assert lines == [INTERRUPTED]
    assert _handlers() == before


def test_run_guarded_keeps_ctrl_c(parent: Parent) -> None:
    def run() -> int:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt) as info:
        agent_cli.run_guarded(run)
    assert not isinstance(info.value, SignalInterrupt)


# --------------------------------------------------------------------------
# 4. which paths run inside the guard
# --------------------------------------------------------------------------


@pytest.fixture()
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[Optional[str]], None]:
    root = tmp_path / "deploy"
    root.mkdir()
    monkeypatch.chdir(tmp_path)

    def write(agent: Optional[str]) -> None:
        path = tmp_path / "config.yaml"
        path.write_text(f"platform: rhosp\ndeploy_root: {root}\n" + (agent or ""), "utf-8")
        monkeypatch.setenv("OSTACK_CONFIG", str(path))

    return write


CLAUDE_CODE = "agent:\n  provider: claude-code\n  model: m\n"
OPENAI_COMPAT = "agent:\n  provider: openai-compat\n  base_url: http://127.0.0.1:9/v1\n  model: m\n"


class Probe:
    """Stands in for a run function; records the handlers it ran under."""

    def __init__(self) -> None:
        self.handlers: List[Dict[int, Any]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> int:
        self.handlers.append(_handlers())
        return 0


@pytest.mark.parametrize("args", [["ask", QUESTION], ["chat"], []])
def test_claude_code_paths_run_inside_the_guard(
    parent: Parent, config: Any, monkeypatch: pytest.MonkeyPatch, args: List[str]
) -> None:
    config(CLAUDE_CODE)
    probe = Probe()
    monkeypatch.setattr(agent_app, "run_ask_claude_code", probe)
    monkeypatch.setattr(agent_app, "run_chat_claude_code", probe)
    before = _handlers()
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 0, result.output
    assert len(probe.handlers) == 1
    inside = probe.handlers[0]
    assert all(_is_guard(inside[sig]) for sig in GUARDED)
    assert inside[signal.SIGINT] == before[signal.SIGINT]
    assert _handlers() == before


def _tui(monkeypatch: pytest.MonkeyPatch, probe: Probe) -> None:
    from ostack_agent.tui import run as tui_run

    monkeypatch.setattr(agent_cli, "stdio_isatty", lambda: True)
    monkeypatch.setattr(tui_run, "tui_available", lambda: True)
    monkeypatch.setattr(tui_run, "run_tui", probe)


@pytest.mark.parametrize(
    "agent, args, tui",
    [
        (OPENAI_COMPAT, ["ask", QUESTION], False),
        (OPENAI_COMPAT, ["chat"], False),
        (OPENAI_COMPAT, ["chat"], True),
        (None, ["ask", QUESTION], False),
        (None, ["chat"], False),
        (None, [], False),
    ],
    ids=["oc-ask", "oc-chat", "oc-tui", "launcher-ask", "launcher-chat", "launcher-default"],
)
def test_other_paths_keep_their_handlers(
    parent: Parent,
    config: Any,
    monkeypatch: pytest.MonkeyPatch,
    agent: Optional[str],
    args: List[str],
    tui: bool,
) -> None:
    config(agent)
    probe = Probe()
    monkeypatch.setattr(agent_app, "run_ask", probe)
    monkeypatch.setattr(agent_app, "run_chat", probe)
    monkeypatch.setattr(cli, "run_ask", probe)
    monkeypatch.setattr(cli, "run_chat", probe)
    monkeypatch.setattr(agent_cli, "stdio_isatty", lambda: False)
    if tui:
        _tui(monkeypatch, probe)
    before = _handlers()
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 0, result.output
    assert probe.handlers == [before]  # no guard: the process's own handlers
    assert _handlers() == before


def test_ostack_tool_cli_keeps_its_handlers(parent: Parent) -> None:
    before = _handlers()
    from ostack_agent.cli import app as ostack_app

    result = runner.invoke(ostack_app, ["--help"])
    assert result.exit_code == 0
    assert _handlers() == before


# --------------------------------------------------------------------------
# 5. real processes: the signal ends claude and the tool it started
# --------------------------------------------------------------------------


@pytest.fixture()
def real(group: Group, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Group:  # noqa: F811
    for name in SECRET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    for key, value in group.env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.yaml"
    path.write_text(
        f"platform: rhosp\ndeploy_root: {group.pre.deploy_root}\n"
        "agent:\n  provider: claude-code\n  model: m\n  timeout_s: 20\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OSTACK_CONFIG", str(path))
    monkeypatch.setattr(agent_app, "claude_preflight", lambda root, user: group.pre)
    monkeypatch.setattr(agent_app, "claude_popen", group.rec)
    return group


class Sender(threading.Thread):
    """Sends ``sig`` to this process once the fake's child exists.

    ``check_alive``: after the signal, also record whether the child is
    still running half a second later (negative control).
    """

    def __init__(self, g: Group, sig: int, check_alive: bool = False) -> None:
        super().__init__(daemon=True)
        self.g = g
        self.sig = sig
        self.check_alive = check_alive
        self.sent = False
        self.alive_after: Optional[bool] = None

    def run(self) -> None:
        deadline = time.monotonic() + 10
        while not self.g.child_file.exists():
            if time.monotonic() > deadline:
                return
            time.sleep(0.02)
        time.sleep(0.2)  # the main thread is now waiting for claude's output
        os.kill(os.getpid(), self.sig)
        self.sent = True
        if self.check_alive:
            self.alive_after = not _dead(self.g.child_pid(), within=0.5)


def _assert_group_gone(g: Group) -> None:
    assert len(g.rec.procs) == 1
    assert g.rec.procs[0].poll() is not None  # claude reaped
    assert _dead(g.child_pid())  # the tool claude started is gone too
    assert _watchdogs() == []


@SIGNALS
def test_ask_signal_ends_the_claude_group(real: Group, parent: Parent, sig: int) -> None:
    before = _handlers()
    sender = Sender(real, sig)
    sender.start()
    start = time.monotonic()
    result = runner.invoke(agent_cli.app, ["ask", QUESTION])
    sender.join(5)
    assert sender.sent
    assert time.monotonic() - start < 15
    assert result.exit_code == 128 + sig, result.output
    assert result.stdout == ""
    assert result.stderr.splitlines()[-1] == INTERRUPTED
    assert "Traceback" not in result.output
    _assert_group_gone(real)
    assert parent.received == []
    assert _handlers() == before


@SIGNALS
def test_chat_signal_ends_the_turn_and_the_chat(real: Group, parent: Parent, sig: int) -> None:
    before = _handlers()
    sender = Sender(real, sig)
    sender.start()
    start = time.monotonic()
    # A second line after the question: the chat must not read it.
    result = runner.invoke(agent_cli.app, ["chat"], input=QUESTION + "\n/help\n")
    sender.join(5)
    assert sender.sent
    assert time.monotonic() - start < 15
    assert result.exit_code == 128 + sig, result.output
    lines = result.stderr.splitlines()
    assert lines[-1].endswith(INTERRUPTED)
    assert lines.count(lines[-1]) == 1
    # One prompt only: the chat never read the next line (no /help output).
    assert result.stderr.count(agent_app.CHAT_PROMPT) == 1
    assert "commands:" not in result.stderr
    assert "Traceback" not in result.output
    _assert_group_gone(real)
    assert parent.received == []
    assert _handlers() == before


def test_signal_with_closed_terminal_is_quiet(real: Group, parent: Parent) -> None:
    """SIGHUP after the terminal is gone: stderr writes fail, still 129, no traceback."""
    gone = {"now": False}

    def err(text: str) -> None:
        if gone["now"]:
            raise OSError(errno.EIO, "terminal gone")

    class HangupSender(Sender):
        def run(self) -> None:
            while not self.g.child_file.exists():
                time.sleep(0.02)
            time.sleep(0.2)
            gone["now"] = True
            super().run()

    sender = HangupSender(real, signal.SIGHUP)
    sender.start()
    code = agent_cli.run_guarded(
        lambda: agent_app.run_ask_claude_code(load_config(), QUESTION, out=err, err=err)
    )
    sender.join(5)
    assert code == 129
    _assert_group_gone(real)


def test_negative_control_without_the_guard(real: Group, parent: Parent) -> None:
    """Without the guard a handled SIGTERM leaves claude and its tool running.

    The process's own (recording) handler gets the signal and the turn goes
    on until the deadline: so the tests above really need the guard to end
    the group. A short timeout ends this run.
    """
    sender = Sender(real, signal.SIGTERM, check_alive=True)
    sender.start()
    path = Path(os.environ["OSTACK_CONFIG"])
    path.write_text(path.read_text("utf-8").replace("timeout_s: 20", "timeout_s: 3"), "utf-8")
    lines: List[str] = []
    code = agent_app.run_ask_claude_code(
        load_config(), QUESTION, out=lines.append, err=lines.append
    )
    sender.join(5)
    assert sender.sent
    assert parent.received == [signal.SIGTERM]
    assert sender.alive_after is True  # still running after the signal
    assert code == 1  # ended by the timeout, not by the signal
    assert lines[-1] == "ostack-agent: turn stopped (timeout): claude-code: timed out"
    _assert_group_gone(real)


# --------------------------------------------------------------------------
# 6. import isolation
# --------------------------------------------------------------------------


def _imported(path: Path) -> List[str]:
    names: List[str] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = "." * node.level + (node.module or "")
            names.append(mod)
            names.extend(f"{mod}.{alias.name}" for alias in node.names)
    return names


def test_only_the_agent_app_imports_exit_signals() -> None:
    importers = set()
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        if any("exit_signals" in name for name in _imported(path)):
            importers.add(rel)
    assert importers == {"agent_cli.py", "agent_app.py"}


def test_exit_signals_uses_the_standard_library_only() -> None:
    tops = {name.split(".")[0] for name in _imported(PKG / "exit_signals.py")}
    assert tops <= {"signal", "threading", "types", "typing"}
    text = (PKG / "exit_signals.py").read_text(encoding="utf-8")
    assert "subprocess" not in text and "shell=True" not in text
