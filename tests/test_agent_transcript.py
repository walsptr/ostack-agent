"""Tests for the in-memory transcript, its markdown rendering and the export writer.

Pure in-memory tests plus file tests under ``tmp_path``; no network.
"""

import ast
import os
import re
import stat
from pathlib import Path
from typing import Any, Iterator, List

import pytest

from ostack_agent import export
from ostack_agent.agent import transcript as transcript_mod
from ostack_agent.agent.loop import TurnResult
from ostack_agent.agent.provider import Message, ToolCall, Usage
from ostack_agent.agent.transcript import (
    BLOCK_TOO_LARGE,
    DEFAULT_TITLE,
    MAX_EXPORT_CHARS,
    MAX_FIELD_CHARS,
    MAX_TRANSCRIPT_MESSAGES,
    NOT_CONTINUATION,
    SYSTEM_OMITTED,
    Transcript,
    clean_text,
    render_markdown,
)
from ostack_agent.export import (
    ERR_DIRECTORY,
    ERR_EXISTS,
    ERR_NAME,
    ExportError,
    ExportExistsError,
    write_export,
)
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
FAKE_SECRET = "hunter2"  # noqa: S105  # fake value, must be redacted
FAKE_TOKEN = "gAAAAABfaketoken0123456789"  # noqa: S105  # fake value, must be redacted


def _user(text: str) -> Message:
    return Message(role="user", content=text)


def _assistant(text: str, *calls: ToolCall) -> Message:
    return Message(role="assistant", content=text, tool_calls=tuple(calls))


def _tool(text: str, call_id: str = "c1") -> Message:
    return Message(role="tool", content=text, tool_call_id=call_id)


def _turn(messages: List[Message]) -> TurnResult:
    return TurnResult(messages=tuple(messages), text="", stop_reason="done", steps=1, usage=Usage())


def _fence_lines(document: str) -> List[str]:
    return [line for line in document.split("\n") if re.fullmatch(r"`{3,}", line)]


def _blocks(document: str) -> Iterator[str]:
    """Yield the body of every fenced block, checking each fence closes."""
    lines = document.split("\n")
    index = 0
    while index < len(lines):
        line = lines[index]
        if re.fullmatch(r"`{3,}", line):
            body = []
            index += 1
            while lines[index] != line:
                # nothing inside may be a line that closes the fence
                assert not re.fullmatch(" {0,3}`{" + str(len(line)) + r",}[ \t]*", lines[index])
                body.append(lines[index])
                index += 1
            yield "\n".join(body)
        index += 1


# --------------------------------------------------------------------------
# 1. Transcript
# --------------------------------------------------------------------------


def test_extend_and_messages_copy() -> None:
    t = Transcript()
    t.extend([_user("a"), _assistant("b")])
    got = t.messages()
    assert isinstance(got, tuple)
    assert [m.content for m in got] == ["a", "b"]
    assert len(t) == 2 and t.dropped == 0 and t.total == 2
    t.extend([_user("c")])
    assert len(got) == 2  # earlier copy unchanged


def test_extend_rejects_non_messages() -> None:
    t = Transcript()
    with pytest.raises(TypeError):
        t.extend([_user("a"), "not a message"])  # type: ignore[list-item]
    assert len(t) == 0


def test_append_adds_only_new_messages() -> None:
    t = Transcript()
    first = [_user("q1"), _assistant("a1")]
    t.append(_turn(first))
    second = first + [_user("q2"), _assistant("", ToolCall("c1", "ostack", {"argv": ["detect"]}))]
    second += [_tool("exit_code: 0\nrhosp"), _assistant("a2")]
    t.append(_turn(second))
    assert t.messages() == tuple(second)


def test_append_after_extend_of_user_message() -> None:
    t = Transcript()
    question = _user("q1")
    t.extend([question])
    t.append(_turn([question, _assistant("a1")]))
    assert [m.content for m in t.messages()] == ["q1", "a1"]


def test_append_rejects_diverging_history() -> None:
    t = Transcript()
    t.append(_turn([_user("q1"), _assistant("a1")]))
    with pytest.raises(ValueError, match=NOT_CONTINUATION):
        t.append(_turn([_user("other"), _assistant("a1"), _user("q2")]))
    with pytest.raises(ValueError, match=NOT_CONTINUATION):
        t.append(_turn([_user("q1")]))
    assert len(t) == 2


def test_append_rejects_non_turn_result() -> None:
    with pytest.raises(TypeError):
        Transcript().append([_user("a")])  # type: ignore[arg-type]


def test_clear() -> None:
    t = Transcript()
    t.extend([_user(str(i)) for i in range(MAX_TRANSCRIPT_MESSAGES + 3)])
    t.clear()
    assert t.messages() == () and t.dropped == 0 and t.total == 0
    t.append(_turn([_user("new")]))
    assert len(t) == 1


def test_cap_drops_oldest_and_counts() -> None:
    t = Transcript()
    t.extend([_user(str(i)) for i in range(MAX_TRANSCRIPT_MESSAGES)])
    assert t.dropped == 0
    t.extend([_user("x"), _user("y")])
    assert len(t) == MAX_TRANSCRIPT_MESSAGES
    assert t.dropped == 2
    assert t.messages()[0].content == "2"
    assert t.messages()[-1].content == "y"


def test_append_continues_after_drops() -> None:
    t = Transcript()
    history = [_user(str(i)) for i in range(MAX_TRANSCRIPT_MESSAGES + 5)]
    t.append(_turn(history))
    assert t.dropped == 5
    t.append(_turn(history + [_assistant("next")]))
    assert t.messages()[-1].content == "next"
    assert t.dropped == 6


# --------------------------------------------------------------------------
# 2. render_markdown structure
# --------------------------------------------------------------------------


def test_render_headings_and_order() -> None:
    call = ToolCall("c1", "ostack", {"argv": ["info", "server", "x"], "b": 1})
    doc = render_markdown(
        [
            Message(role="system", content="internal system prompt"),
            _user("why did it fail?"),
            _assistant("checking", call),
            _tool("exit_code: 1\nnot found"),
            _assistant("done"),
        ]
    )
    assert doc.startswith("# " + DEFAULT_TITLE + "\n")
    assert "internal system prompt" not in doc
    assert SYSTEM_OMITTED in doc
    order = [
        "### User",
        "why did it fail?",
        "### Assistant",
        "checking",
        "### Tool call",
        'ostack\n{"argv": ["info", "server", "x"], "b": 1}',
        "### Tool output (exit 1)",
        "not found",
        "### Assistant",
        "done",
    ]
    position = 0
    for piece in order:
        found = doc.find(piece, position)
        assert found >= 0, piece
        position = found + len(piece)
    assert "exit_code:" not in doc


def test_tool_call_json_is_canonical() -> None:
    call = ToolCall("c1", "ostack", {"z": "é", "a": ["x"]})
    doc = render_markdown([_assistant("", call)])
    assert '{"a": ["x"], "z": "\\u00e9"}' in doc
    assert "### Assistant" not in doc  # no empty assistant section before a call


def test_tool_call_unserializable_arguments() -> None:
    loop: Any = {}
    loop["self"] = loop
    doc = render_markdown([_assistant("", ToolCall("c1", "ostack", loop))])
    assert transcript_mod.ARGS_UNSERIALIZABLE in doc


def test_tool_output_without_exit_line() -> None:
    doc = render_markdown([_tool("plain text")])
    assert "### Tool output\n" in doc and "plain text" in doc


def test_empty_content() -> None:
    doc = render_markdown([_user(""), _assistant("")])
    assert doc.count(transcript_mod.EMPTY_CONTENT) == 2


@pytest.mark.parametrize(
    "content",
    [
        "```\n# injected\n```",
        "````````",
        "text ``` inline\n   ```` indented\n",
        "~~~\n<script>alert(1)</script>\n~~~",
        "`" * 50,
    ],
)
def test_content_cannot_close_fence(content: str) -> None:
    call = ToolCall("c1", "ostack" + content, {"argv": [content]})
    doc = render_markdown([_user(content), _assistant(content, call), _tool(content)])
    bodies = list(_blocks(doc))
    assert len(bodies) == 4
    # every heading is outside the fenced blocks
    for body in bodies:
        assert "### " not in body


@pytest.mark.parametrize(
    "ending",
    ["password:", "password=", "password: |", "token", "Authorization: Bearer", "x-auth-token:"],
)
def test_final_redaction_keeps_fences(ending: str) -> None:
    messages = [_user("a\n" + ending), _assistant(ending + "\n"), _tool("exit_code: 0\n" + ending)]
    doc = render_markdown(messages * 3)
    fences = _fence_lines(doc)
    assert len(fences) == 18
    assert len(list(_blocks(doc))) == 9


def test_title_and_meta() -> None:
    doc = render_markdown(
        [_user("q")],
        title="Incident\n### fake heading",
        meta={"model": "m1\nsecond", "platform": "rhosp", "exported_at": "2026-01-01T00:00:00Z"},
    )
    head = doc.split("### User", 1)[0]
    assert head.startswith("# Incident ### fake heading\n")
    assert "- platform: rhosp\n- model: m1 second\n- exported_at: 2026-01-01T00:00:00Z\n" in head


@pytest.mark.parametrize(
    "meta, error",
    [
        ({"hostname": "x"}, ValueError),
        ({"model": 1}, ValueError),
        ({"model": None}, ValueError),
        (["model"], TypeError),
    ],
)
def test_meta_validation(meta: Any, error: type) -> None:
    with pytest.raises(error):
        render_markdown([_user("q")], meta=meta)


def test_meta_error_does_not_echo_key() -> None:
    with pytest.raises(ValueError) as info:
        render_markdown([], meta={"evil-marker-1234": "x"})
    assert "evil-marker-1234" not in str(info.value)


@pytest.mark.parametrize("bad", [[_user("q"), "x"], ["x"]])
def test_render_rejects_non_messages(bad: Any) -> None:
    with pytest.raises(TypeError):
        render_markdown(bad)


@pytest.mark.parametrize("omitted", [-1, 1.0, True, "1"])
def test_render_rejects_bad_omitted(omitted: Any) -> None:
    with pytest.raises(ValueError):
        render_markdown([], omitted=omitted)


def test_title_type_checked() -> None:
    with pytest.raises(TypeError):
        render_markdown([], title=1)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# 3. redaction and cleaning
# --------------------------------------------------------------------------

SECRETS = [
    f"password={FAKE_SECRET}",
    f"transport_url=rabbit://u:{FAKE_SECRET}@h:5672/",
    f"X-Auth-Token: {FAKE_TOKEN}",
]


@pytest.mark.parametrize("secret", SECRETS)
def test_secrets_redacted_everywhere(secret: str) -> None:
    call = ToolCall("c1", "ostack", {"argv": ["logs", secret], "note": secret})
    doc = render_markdown(
        [_user("see " + secret), _assistant(secret, call), _tool("exit_code: 0\n" + secret)],
        title=secret,
        meta={"model": secret},
    )
    assert FAKE_SECRET not in doc
    assert FAKE_TOKEN not in doc
    assert "***" in doc


def test_secret_split_by_control_chars_is_redacted() -> None:
    doc = render_markdown([_user("pass​word=" + FAKE_SECRET)])
    assert FAKE_SECRET not in doc


def test_ansi_and_control_chars_removed() -> None:
    dirty = "\x1b[31mred\x1b[0m \x1b]0;title\x07ok\x00\x07\x08\r\n‮evil\x9b2Jx\ttab"
    doc = render_markdown([_user(dirty), _tool("exit_code: 0\n" + dirty)])
    assert "red ok\nevilx\ttab" in doc
    for ch in doc:
        assert ch in "\n\t" or (ord(ch) >= 0x20 and ch != "\x7f" and not 0x80 <= ord(ch) < 0xA0)
    assert "‮" not in doc


def test_clean_text_keeps_newline_and_tab() -> None:
    assert clean_text("a\tb\nc d") == "a\tb\nc\nd"


def test_surrogates_dropped_so_utf8_export_works() -> None:
    doc = render_markdown([_user("a\ud800b")])
    doc.encode("utf-8")
    assert "ab" in doc


# --------------------------------------------------------------------------
# 4. size cap
# --------------------------------------------------------------------------


def test_size_cap_keeps_newest_messages() -> None:
    big = 200 * 1024
    messages = [_user(f"m{i:03d}" + "x" * big) for i in range(30)]
    doc = render_markdown(messages)
    assert len(doc) <= MAX_EXPORT_CHARS
    match = re.search(r"^\.\.\. (\d+) earlier messages omitted$", doc, re.MULTILINE)
    assert match is not None
    dropped = int(match.group(1))
    assert 0 < dropped < 30
    assert "m029" in doc
    assert f"m{dropped - 1:03d}" not in doc
    assert f"m{dropped:03d}" in doc
    assert doc.index("earlier messages omitted") < doc.index("### User")
    assert len(list(_blocks(doc))) == 30 - dropped


def test_omitted_count_includes_transcript_drops() -> None:
    doc = render_markdown([_user("q")], omitted=7)
    assert "\n... 7 earlier messages omitted\n" in doc


def test_no_marker_when_nothing_omitted() -> None:
    assert "omitted\n" not in render_markdown([_user("q")]).replace(SYSTEM_OMITTED, "")


def test_long_field_is_clipped() -> None:
    doc = render_markdown([_user("y" * (MAX_FIELD_CHARS + 10))])
    assert "[... 10 characters truncated]" in doc
    assert len(doc) < MAX_FIELD_CHARS + 1000


def test_huge_message_block_replaced() -> None:
    calls = [ToolCall(f"c{i}", "ostack", {"argv": ["z" * MAX_FIELD_CHARS]}) for i in range(5)]
    doc = render_markdown([_assistant("", *calls), _user("after")])
    assert BLOCK_TOO_LARGE in doc
    assert "after" in doc
    assert len(doc) <= MAX_EXPORT_CHARS


# --------------------------------------------------------------------------
# 5. export writer
# --------------------------------------------------------------------------


@pytest.fixture()
def umask_022() -> Iterator[None]:
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


def test_write_export_creates_0600_file(tmp_path: Path, umask_022: None) -> None:
    target = tmp_path / "rca.md"
    text = "# t\né ✓\n"
    result = write_export(target, text)
    assert result == target
    assert target.read_bytes() == text.encode("utf-8")
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert os.umask(0o022) == 0o022  # process umask unchanged


def test_write_export_accepts_str_path(tmp_path: Path) -> None:
    target = str(tmp_path / "a.md")
    assert write_export(target, "x") == Path(target)


def test_refuses_existing_file(tmp_path: Path) -> None:
    target = tmp_path / "rca.md"
    target.write_bytes(b"old content\n")
    with pytest.raises(ExportExistsError) as info:
        write_export(target, "new")
    assert str(info.value) == ERR_EXISTS
    assert isinstance(info.value, FileExistsError)
    assert target.read_bytes() == b"old content\n"


def test_refuses_symlink(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"keep me\n")
    link = tmp_path / "rca.md"
    link.symlink_to(victim)
    with pytest.raises(ExportExistsError, match=ERR_EXISTS):
        write_export(link, "new")
    assert victim.read_bytes() == b"keep me\n"
    assert link.is_symlink()


def test_refuses_dangling_symlink(tmp_path: Path) -> None:
    link = tmp_path / "rca.md"
    missing = tmp_path / "missing.md"
    link.symlink_to(missing)
    with pytest.raises(ExportExistsError, match=ERR_EXISTS):
        write_export(link, "new")
    assert not missing.exists()


def test_refuses_existing_directory(tmp_path: Path) -> None:
    (tmp_path / "dir.md").mkdir()
    with pytest.raises(ExportExistsError, match=ERR_EXISTS):
        write_export(tmp_path / "dir.md", "x")


def test_missing_parent_directory(tmp_path: Path) -> None:
    with pytest.raises(ExportError) as info:
        write_export(tmp_path / "nope" / "rca.md", "x")
    assert str(info.value) == ERR_DIRECTORY
    assert not isinstance(info.value, FileExistsError)


def test_parent_is_a_file(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("x", encoding="utf-8")
    with pytest.raises(ExportError, match=ERR_DIRECTORY):
        write_export(tmp_path / "file" / "rca.md", "x")


@pytest.mark.parametrize("name", ["rca.txt", "rca", ".md", "rca.md.bak", "rca.MD", "a\x00.md"])
def test_name_must_end_with_md(tmp_path: Path, name: str) -> None:
    with pytest.raises(ExportError) as info:
        write_export(str(tmp_path / name), "x")
    assert str(info.value) == ERR_NAME
    assert list(tmp_path.iterdir()) == []


def test_errors_do_not_echo_path_or_text(tmp_path: Path) -> None:
    marker = "evil-marker-1234"
    target = tmp_path / (marker + ".md")
    target.write_text("old", encoding="utf-8")
    for path in (target, tmp_path / marker / "x.md", tmp_path / (marker + ".txt")):
        with pytest.raises(ExportError) as info:
            write_export(path, marker)
        assert marker not in str(info.value)
        error = info.value
        assert error.__cause__ is None
        assert error.__context__ is None or error.__suppress_context__


@pytest.mark.parametrize("path, text", [(1, "x"), (None, "x"), ("a.md", b"x")])
def test_type_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: Any, text: Any) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(TypeError):
        write_export(path, text)
    assert list(tmp_path.iterdir()) == []


def test_unwritable_directory(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        with pytest.raises(ExportError, match=export.ERR_WRITE):
            write_export(locked / "rca.md", "x")
    finally:
        locked.chmod(0o700)


def test_render_then_export_round_trip(tmp_path: Path) -> None:
    doc = render_markdown([_user(f"password={FAKE_SECRET}"), _assistant("ok")], title="rca")
    target = write_export(tmp_path / "rca.md", doc)
    data = target.read_text(encoding="utf-8")
    assert data == doc and FAKE_SECRET not in data


# --------------------------------------------------------------------------
# 6. static checks
# --------------------------------------------------------------------------

_TRANSCRIPT = PKG / "agent" / "transcript.py"
_EXPORT = PKG / "export.py"


def test_transcript_has_no_file_io_or_logging() -> None:
    tree = ast.parse(_TRANSCRIPT.read_text(encoding="utf-8"))
    for name in _imported_modules(_TRANSCRIPT):
        assert name.split(".")[0] not in ("os", "logging", "io", "pathlib", "shutil", "tempfile")
        assert "export" not in name
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            assert node.id not in ("open", "print", "os", "logging"), node.id
        if isinstance(node, ast.Attribute):
            assert node.attr not in (
                "open",
                "write",
                "write_text",
                "write_bytes",
                "mkdir",
                "touch",
                "unlink",
            ), node.attr


def test_export_imports_only_stdlib_file_modules() -> None:
    for name in _imported_modules(_EXPORT):
        assert name.split(".")[0] in ("errno", "os", "pathlib", "typing"), name


def test_export_never_runs_processes() -> None:
    tree = ast.parse(_EXPORT.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert not node.attr.startswith(("exec", "spawn", "popen", "system", "remove")), (
                node.attr
            )
            assert node.attr not in ("unlink", "rename", "replace", "chmod", "umask"), node.attr
