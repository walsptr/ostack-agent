"""Tests for ``/export`` in the line-based ``ostack-agent chat`` (``openai-compat``).

Scripted fake provider, fake tool runner and injected wall clock: no
network, no ``claude`` binary; files only under ``tmp_path``. All keys and
passwords below are fake values.
"""

import ast
import functools
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List

import pytest

from ostack_agent import agent_app, export
from ostack_agent.agent.prompt import SYSTEM_PROMPT
from ostack_agent.agent.provider import ROLE_USER, TextDelta
from ostack_agent.agent.tools import ToolResult
from tests.test_agent_app import FAKE_KEY, FAKE_URL, Factory, Scripted, _call, _config
from tests.test_agent_app_chat import Q1, Q2, _chat

FIXED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
DEFAULT_NAME = "ostack-agent-20260102T030405Z.md"
TOOL_SECRET = "password=hunter2"  # noqa: S105 - fake, must never be exported


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from tests.test_agent_app import make_env

    data = make_env(tmp_path, monkeypatch)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    data["work"] = work
    return data


@pytest.fixture
def fake_tool(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """Replace the ostack tool: returns a fixed output with a fake secret."""
    seen: List[Any] = []

    def runner(argv: Any) -> ToolResult:
        seen.append(argv)
        return ToolResult(0, f"platform: rhosp\n{TOOL_SECRET}\n{FAKE_KEY}\n{FAKE_URL}")

    real = agent_app.run_turn
    monkeypatch.setattr(agent_app, "run_turn", functools.partial(real, tool_runner=runner))
    return seen


def _one_turn() -> Scripted:
    return Scripted(
        [
            [TextDelta("checking"), _call("ostack", {"argv": ["detect"]}, "c1")],
            [TextDelta("the platform is rhosp " + FAKE_KEY)],
        ]
    )


def _export(env: Any, lines: List[Any], provider: Any = None, **kw: Any) -> Any:
    cfg = _config(env)
    kw.setdefault("now", lambda: FIXED)
    provider = provider if provider is not None else _one_turn()
    code, out, err, _r = _chat(cfg, lines, Factory(provider), **kw)
    return code, out, err, provider


def _files(directory: Path) -> List[str]:
    return sorted(p.name for p in directory.iterdir())


# --------------------------------------------------------------------------
# 1. syntax and paths
# --------------------------------------------------------------------------


def test_default_name_in_cwd(env, fake_tool):
    code, out, err, _p = _export(env, [Q1, "/export"])
    assert code == 0 and out == ["the platform is rhosp ***"]
    assert _files(env["work"]) == [DEFAULT_NAME]
    assert err[-1] == "ostack-agent: transcript exported (4 messages)"


def test_naive_and_non_utc_clock_use_utc(env, fake_tool):
    plus7 = FIXED.astimezone(timezone(timedelta(hours=7)))
    _export(env, [Q1, "/export"], now=lambda: plus7)
    assert _files(env["work"]) == [DEFAULT_NAME]


def test_explicit_relative_path_and_spaces(env, fake_tool):
    (env["work"] / "sub").mkdir()
    code, _out, err, _p = _export(env, [Q1, "  /export    sub/my notes.md  "])
    assert code == 0
    assert (env["work"] / "sub" / "my notes.md").is_file()
    assert err[-1] == agent_app.EXPORTED.format(count=4)
    assert not any("my notes" in line for line in err)


def test_home_prefix_expanded_only(env, fake_tool, monkeypatch, tmp_path):
    home = tmp_path / "export-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OSTACK_EXPORT_DIR", str(home))
    _export(env, [Q1, "/export ~/a.md", "/export $OSTACK_EXPORT_DIR/b.md", "/export *.md"])
    assert _files(home) == ["a.md"]
    # No env var expansion, no glob: the literal names fail (no such dir) or
    # are created literally.
    assert _files(env["work"]) == ["*.md"]


@pytest.mark.parametrize("line", ["/exportx", "/EXPORT", "/export\tx.md", "/Export x.md"])
def test_other_spellings_are_unknown_commands(env, fake_tool, line):
    code, _out, err, _p = _export(env, [Q1, line])
    assert code == 0 and err[-1] == agent_app.UNKNOWN_COMMAND
    assert _files(env["work"]) == []


@pytest.mark.parametrize(
    "path",
    [
        "a" * 4094 + ".md",
        "bad\x1bname.md",
        "bad\x00name.md",
        "bad‮name.md",
        "bad\ud800name.md",
        "bad\x7fname.md",
    ],
)
def test_invalid_paths_refused_without_echo(env, fake_tool, path):
    code, _out, err, _p = _export(env, [Q1, "/export " + path])
    assert code == 0
    assert err[-1] == agent_app.EXPORT_BAD_PATH
    assert not any(path in line for line in err)
    assert _files(env["work"]) == []


def test_export_path_problem_rules():
    assert agent_app.export_path_problem("a" * 4093 + ".md") is None
    assert agent_app.export_path_problem("a" * 4094 + ".md") == "too long"
    assert agent_app.export_path_problem("x\ty.md") == "control character"
    assert agent_app.export_path_problem("ok name.md") is None


# --------------------------------------------------------------------------
# 2. content
# --------------------------------------------------------------------------


def test_content_redacted_without_system_prompt_or_secrets(env, fake_tool):
    code, _out, _err, _p = _export(env, [Q1, "/export"])
    assert code == 0
    text = (env["work"] / DEFAULT_NAME).read_text(encoding="utf-8")
    assert fake_tool == [["detect"]]
    assert text.startswith("# OStack Agent transcript\n")
    assert Q1 in text
    assert '{"argv": ["detect"]}' in text
    assert "platform: rhosp" in text
    assert "the platform is rhosp ***" in text
    assert "### Tool output (exit 0)" in text
    assert SYSTEM_PROMPT not in text and SYSTEM_PROMPT[:60] not in text
    assert "(system prompt omitted)" in text
    assert FAKE_KEY not in text and FAKE_URL not in text
    assert "hunter2" not in text
    assert "- provider: openai-compat" in text
    assert "- model: example-model" in text
    assert "- exported_at: 2026-01-02T03:04:05Z" in text
    assert "- platform: rhosp" in text
    assert "base_url" not in text and "api_key_env" not in text


def test_export_reflects_whole_conversation_of_two_turns(env, fake_tool):
    provider = Scripted(
        [
            [TextDelta("checking"), _call("ostack", {"argv": ["detect"]}, "c1")],
            [TextDelta("first answer")],
            [TextDelta("second answer")],
        ]
    )
    _code, _out, err, _p = _export(env, [Q1, Q2, "/export"], provider)
    text = (env["work"] / DEFAULT_NAME).read_text(encoding="utf-8")
    assert text.index(Q1) < text.index("first answer") < text.index(Q2)
    assert text.index(Q2) < text.index("second answer")
    assert err[-1] == agent_app.EXPORTED.format(count=6)


def test_file_mode_0600(env, fake_tool):
    old = os.umask(0)
    try:
        _export(env, [Q1, "/export"])
    finally:
        os.umask(old)
    mode = stat.S_IMODE((env["work"] / DEFAULT_NAME).stat().st_mode)
    assert mode == 0o600


def test_agent_app_never_calls_umask():
    path = Path(agent_app.__file__)
    assert "umask" not in path.read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Attribute):
            assert node.attr != "umask"


# --------------------------------------------------------------------------
# 3. empty history, errors, side effects
# --------------------------------------------------------------------------


@pytest.mark.parametrize("lines", [["/export"], [Q1, "/clear", "/export"]])
def test_nothing_to_export(env, fake_tool, lines):
    code, _out, err, _p = _export(env, lines)
    assert code == 0 and err[-1] == agent_app.NOTHING_TO_EXPORT
    assert _files(env["work"]) == []


def test_interrupted_first_turn_leaves_nothing_to_export(env, fake_tool):
    provider = Scripted([KeyboardInterrupt()])
    _code, _out, err, _p = _export(env, [Q1, "/export"], provider)
    assert err[-1] == agent_app.NOTHING_TO_EXPORT


def test_existing_file_not_overwritten_and_session_continues(env, fake_tool):
    target = env["work"] / "t.md"
    target.write_bytes(b"old content\n")
    provider = Scripted(
        [
            [TextDelta("first")],
            [TextDelta("second")],
        ]
    )
    code, out, err, provider = _export(env, [Q1, "/export t.md", Q2], provider)
    assert code == 0 and out == ["first", "second"]
    assert "ostack-agent: " + export.ERR_EXISTS in err
    assert target.read_bytes() == b"old content\n"
    # Same context for the next turn.
    assert [m.content for m in provider.calls[1] if m.role == ROLE_USER] == [Q1, Q2]


def test_symlink_target_not_written(env, fake_tool, tmp_path):
    victim = tmp_path / "victim.md"
    victim.write_bytes(b"keep\n")
    (env["work"] / "link.md").symlink_to(victim)
    (env["work"] / "dangling.md").symlink_to(tmp_path / "nowhere.md")
    _code, _out, err, _p = _export(env, [Q1, "/export link.md", "/export dangling.md"])
    assert err[-2:] == ["ostack-agent: " + export.ERR_EXISTS] * 2
    assert victim.read_bytes() == b"keep\n"
    assert not (tmp_path / "nowhere.md").exists()


@pytest.mark.parametrize(
    ("setup", "path", "message"),
    [
        (lambda w: (w / "d.md").mkdir(), "d.md", export.ERR_EXISTS),
        (lambda w: None, "notes.txt", export.ERR_NAME),
        (lambda w: None, "missing/x.md", export.ERR_DIRECTORY),
        (lambda w: (w / "f").write_text("x"), "f/x.md", export.ERR_DIRECTORY),
    ],
)
def test_export_errors_static(env, fake_tool, setup, path, message):
    setup(env["work"])
    before = _files(env["work"])
    code, _out, err, _p = _export(env, [Q1, "/export " + path])
    assert code == 0 and err[-1] == "ostack-agent: " + message
    assert _files(env["work"]) == before


def test_write_failure_static(env, fake_tool, monkeypatch):
    def fail(path, text):
        raise export.ExportError(export.ERR_WRITE)

    monkeypatch.setattr(agent_app, "write_export", fail)
    code, _out, err, _p = _export(env, [Q1, "/export"])
    assert code == 0 and err[-1] == "ostack-agent: " + export.ERR_WRITE


def test_export_calls_no_provider_and_keeps_history(env, fake_tool):
    provider = Scripted(
        [
            [TextDelta("checking"), _call("ostack", {"argv": ["detect"]}, "c1")],
            [TextDelta("first")],
            [TextDelta("second")],
        ]
    )
    _code, _out, _err, provider = _export(env, [Q1, "/export", "/export again.md", Q2], provider)
    assert len(provider.calls) == 3
    assert fake_tool == [["detect"]]
    third = provider.calls[2]
    assert len(third) == 6 and third[-1].content == Q2
    first = (env["work"] / DEFAULT_NAME).read_text(encoding="utf-8")
    again = (env["work"] / "again.md").read_text(encoding="utf-8")
    assert first == again


def test_stdout_only_answers(env, fake_tool):
    _code, out, _err, _p = _export(env, [Q1, "/export", "/export"])
    assert out == ["the platform is rhosp ***"]


def test_help_lists_export(env, fake_tool):
    _code, _out, err, _p = _export(env, ["/help"])
    assert any(line.lstrip().startswith("/export [FILE.md]") for line in err)


# --------------------------------------------------------------------------
# 4. README
# --------------------------------------------------------------------------


def test_readme_documents_export():
    text = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    start = text.index("### `ostack-agent chat` with `openai-compat`")
    section = text[start : text.index("\n## ", start)]
    flat = " ".join(section.split())
    for phrase in (
        "`/export [FILE.md]`",
        "`ostack-agent-YYYYMMDDTHHMMSSZ.md`",
        "mode 0600",
        "never overwritten",
        "redacted",
        "system prompt is not exported",
        "only the last path component",
        "`nothing to export`",
        "`~/`",
    ):
        assert phrase in flat, phrase
