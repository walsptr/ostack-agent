"""Tests of the markdown block styling of answers (``ostack_agent.tui.markdown``).

Every key and password below is a fake value that must never appear in a
rendered line.
"""

import ast
import time
from pathlib import Path
from typing import List, Tuple

import pytest

from ostack_agent import agent_app
from ostack_agent.agent.loop import STOP_DONE, TurnResult
from ostack_agent.agent.provider import TextDelta, ToolCall, Usage
from ostack_agent.tui import markdown as md
from ostack_agent.tui import view
from ostack_agent.tui.markdown import (
    QUOTE_MARK,
    RULE_TEXT,
    STYLE_ANSWER,
    STYLE_MD_CODE,
    STYLE_MD_CODE_FENCE,
    STYLE_MD_HEADING,
    STYLE_MD_QUOTE,
    STYLE_MD_RULE,
    style_lines,
)
from ostack_agent.tui.view import (
    LIVE_REPLACED,
    STYLE_NOTE,
    STYLE_TOOL,
    STYLE_USER,
    ChatView,
)
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
MARKDOWN = PKG / "tui" / "markdown.py"

FAKE_KEY = "sk-md-FAKEKEY-0123456789abcdef"  # noqa: S105  # fake
SECRETS = (FAKE_KEY,)

ANSWER = """# Summary of nova
Text with C# and #tag and \\# escaped.
## Steps ##
- check the service
  * nested item
      + deep item
       - too deep stays
1. first numbered
2) second numbered
> quoted text
>no space quote
---
* * *
___
***
-- not a rule
```bash
# not a heading
- not a list
> not a quote
```
~~~
inside tilde
```
still tilde
~~~
####### seven hashes
#nospace
"""


def _style(text: str) -> List[Tuple[str, str]]:
    return style_lines(text.splitlines())


def _result(text: str = "") -> TurnResult:
    return TurnResult(
        messages=(), text=text, stop_reason=STOP_DONE, steps=1, usage=Usage(), error=None
    )


# --------------------------------------------------------------------------
# style_lines
# --------------------------------------------------------------------------


def test_style_lines_full_example() -> None:
    assert _style(ANSWER) == [
        (STYLE_MD_HEADING, "Summary of nova"),
        (STYLE_ANSWER, "Text with C# and #tag and \\# escaped."),
        (STYLE_MD_HEADING, "Steps"),
        (STYLE_ANSWER, "- check the service"),
        (STYLE_ANSWER, "  - nested item"),
        (STYLE_ANSWER, "      - deep item"),
        (STYLE_ANSWER, "       - too deep stays"),
        (STYLE_ANSWER, "1. first numbered"),
        (STYLE_ANSWER, "2) second numbered"),
        (STYLE_MD_QUOTE, QUOTE_MARK + "quoted text"),
        (STYLE_MD_QUOTE, QUOTE_MARK + "no space quote"),
        (STYLE_MD_RULE, RULE_TEXT),
        (STYLE_MD_RULE, RULE_TEXT),
        (STYLE_MD_RULE, RULE_TEXT),
        (STYLE_ANSWER, "***"),
        (STYLE_ANSWER, "-- not a rule"),
        (STYLE_MD_CODE_FENCE, "```bash"),
        (STYLE_MD_CODE, "# not a heading"),
        (STYLE_MD_CODE, "- not a list"),
        (STYLE_MD_CODE, "> not a quote"),
        (STYLE_MD_CODE_FENCE, "```"),
        (STYLE_MD_CODE_FENCE, "~~~"),
        (STYLE_MD_CODE, "inside tilde"),
        (STYLE_MD_CODE, "```"),
        (STYLE_MD_CODE, "still tilde"),
        (STYLE_MD_CODE_FENCE, "~~~"),
        (STYLE_ANSWER, "####### seven hashes"),
        (STYLE_ANSWER, "#nospace"),
    ]


@pytest.mark.parametrize(
    "line, expected",
    [
        ("# a", (STYLE_MD_HEADING, "a")),
        ("###### six", (STYLE_MD_HEADING, "six")),
        ("   # three spaces", (STYLE_MD_HEADING, "three spaces")),
        ("    # four spaces", (STYLE_ANSWER, "    # four spaces")),
        ("# closing #", (STYLE_MD_HEADING, "closing")),
        ("# C#", (STYLE_MD_HEADING, "C#")),
        ("# ", (STYLE_MD_HEADING, "")),
        ("# #", (STYLE_MD_HEADING, "")),
        ("## ###  ", (STYLE_MD_HEADING, "")),
        ("# a #x", (STYLE_MD_HEADING, "a #x")),
        ("# a  ##  ", (STYLE_MD_HEADING, "a")),
        ("#", (STYLE_ANSWER, "#")),
        ("- ", (STYLE_ANSWER, "- ")),
        ("-", (STYLE_ANSWER, "-")),
        ("**bold** start", (STYLE_ANSWER, "**bold** start")),
        ("+ plus", (STYLE_ANSWER, "- plus")),
        ("- - -", (STYLE_MD_RULE, RULE_TEXT)),
        ("* * * *", (STYLE_MD_RULE, RULE_TEXT)),
        # The redaction marker alone is never turned into a rule.
        ("***", (STYLE_ANSWER, "***")),
        (" *** ", (STYLE_ANSWER, " *** ")),
        ("* ***", (STYLE_ANSWER, "- ***")),
        ("- ***", (STYLE_ANSWER, "- ***")),
        ("*** ***", (STYLE_ANSWER, "*** ***")),
        ("******", (STYLE_ANSWER, "******")),
        ("****", (STYLE_ANSWER, "****")),
        ("--- ***", (STYLE_ANSWER, "--- ***")),
        ("--- x", (STYLE_ANSWER, "--- x")),
        ("-*-", (STYLE_ANSWER, "-*-")),
        (">", (STYLE_MD_QUOTE, QUOTE_MARK)),
        ("", (STYLE_ANSWER, "")),
    ],
)
def test_style_lines_single(line: str, expected: Tuple[str, str]) -> None:
    assert style_lines([line]) == [expected]


def test_backtick_fence_info_with_backtick_is_not_a_fence() -> None:
    assert style_lines(["``` a`b", "# h"]) == [
        (STYLE_ANSWER, "``` a`b"),
        (STYLE_MD_HEADING, "h"),
    ]


def test_closing_fence_needs_same_char_and_length_and_no_info() -> None:
    lines = ["````", "```", "```` x", "~~~~", "`````", "# after"]
    assert style_lines(lines) == [
        (STYLE_MD_CODE_FENCE, "````"),
        (STYLE_MD_CODE, "```"),
        (STYLE_MD_CODE, "```` x"),
        (STYLE_MD_CODE, "~~~~"),
        (STYLE_MD_CODE_FENCE, "`````"),
        (STYLE_MD_HEADING, "after"),
    ]


def test_unclosed_fence_keeps_code_until_the_end_of_the_call() -> None:
    assert style_lines(["```", "# x", "- y"]) == [
        (STYLE_MD_CODE_FENCE, "```"),
        (STYLE_MD_CODE, "# x"),
        (STYLE_MD_CODE, "- y"),
    ]
    # No state survives the call.
    assert style_lines(["# x"]) == [(STYLE_MD_HEADING, "x")]


@pytest.mark.parametrize("bad", [None, 5, "text", b"bytes", object()])
def test_style_lines_never_raises_on_bad_input(bad) -> None:
    assert style_lines(bad) == []


@pytest.mark.parametrize("error", [ValueError, RuntimeError, KeyError, StopIteration])
def test_style_lines_never_raises_on_a_failing_iterable(error) -> None:
    def failing():
        yield "# a"
        raise error("boom")

    class BadIter:
        def __iter__(self):
            raise error("boom")

    assert style_lines(failing()) == []
    assert style_lines(BadIter()) == []


def test_style_lines_non_text_items_keep_the_count() -> None:
    assert style_lines(["# a", None, 3, "- b"]) == [
        (STYLE_MD_HEADING, "a"),
        (STYLE_ANSWER, ""),
        (STYLE_ANSWER, ""),
        (STYLE_ANSWER, "- b"),
    ]
    assert style_lines(iter(["x"])) == [(STYLE_ANSWER, "x")]
    assert style_lines(["x"], max_chars="bad") == [(STYLE_ANSWER, "x")]  # type: ignore[arg-type]
    assert style_lines(["x"], max_chars=-1) == [(STYLE_ANSWER, "x")]


def test_count_and_length_bounds_and_ascii_only() -> None:
    lines = ANSWER.splitlines() + [
        "# " + "h" * 500,
        "      - " + "l" * 500,
        "> " + "q" * 500,
        "```",
        "c" * 500,
        "-" * 500,
        "été café",
    ]
    out = style_lines(lines)
    assert len(out) == len(lines)
    for (_, text), raw in zip(out, lines):
        assert len(text) <= agent_app.MAX_LINE_CHARS
        # Only ASCII characters are added.
        assert {c for c in text if not c.isascii()} <= {c for c in raw if not c.isascii()}
    assert style_lines(["# abcdef"], max_chars=3) == [(STYLE_MD_HEADING, "abc")]
    assert len(RULE_TEXT) <= agent_app.MAX_LINE_CHARS
    assert RULE_TEXT.isascii() and QUOTE_MARK.isascii() and md.BULLET.isascii()


def test_very_long_lines_are_styled_in_linear_time() -> None:
    n = 50_000
    lines = [
        "# a" + " " * n + "#x",  # heading: closing-run backtracking case
        "# " + "h" * n + " #",
        "#" + " " * n,
        "      - " + "b" * n,  # bullet
        "      -" + " " * n + "x",
        "> " + "q" * n,  # quote
        ">" + " " * n + "x",
        "- " * n + "x",  # almost a rule
        "-" * n + "x",
        "-" + " " * n + "-",
        "*" * n,  # rule-like with the redaction marker
        "p" * n,  # plain
        " " * n + "x",
        "```a`" + "a" * n,  # not a fence: a backtick in the info string
        "~~~" + " " * n + "info",  # fence opens
        "c" * n,  # code inside the fence
        "~~~x" + "c" * n,  # not a closing fence (has an info string)
        "~" * n,  # closing fence
    ]
    start = time.monotonic()
    out = style_lines(lines)
    elapsed = time.monotonic() - start
    assert elapsed < 1.0
    assert len(out) == len(lines)
    assert all(len(text) <= agent_app.MAX_LINE_CHARS for _, text in out)
    assert out[0] == (STYLE_MD_HEADING, "a")
    assert out[3][0] == STYLE_ANSWER and out[3][1].startswith("      - b")
    assert out[5][0] == STYLE_MD_QUOTE
    assert out[11] == (STYLE_ANSWER, "p" * agent_app.MAX_LINE_CHARS)
    assert [style for style, _ in out[-4:]] == [
        STYLE_MD_CODE_FENCE,
        STYLE_MD_CODE,
        STYLE_MD_CODE,
        STYLE_MD_CODE_FENCE,
    ]


def test_default_max_chars_matches_agent_app() -> None:
    assert md.DEFAULT_MAX_CHARS == agent_app.MAX_LINE_CHARS


def test_redaction_marker_matches_redact() -> None:
    from ostack_agent import redact

    assert md.REDACTION_MARKER == redact.REDACTED == agent_app.SCRUBBED


def test_redacted_private_key_keeps_its_marker_in_the_view() -> None:
    text = (
        f"key {FAKE_KEY}\n-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEfakeBody\n-----END RSA PRIVATE KEY-----\n"
    )
    rendered = _whole(text)
    assert rendered == [(STYLE_ANSWER, "key ***"), (STYLE_ANSWER, "***")]
    joined = "\n".join(t for _, t in rendered)
    assert "MIIEfakeBody" not in joined and FAKE_KEY not in joined
    assert STYLE_MD_RULE not in [s for s, _ in rendered]


def test_answer_style_value_is_shared_with_view() -> None:
    assert view.STYLE_ANSWER == STYLE_ANSWER == "class:answer"
    assert set(view.ANSWER_STYLES) == {STYLE_ANSWER, *md.MD_STYLES}


# --------------------------------------------------------------------------
# purity
# --------------------------------------------------------------------------


def test_markdown_module_is_pure() -> None:
    names = _imported_modules(MARKDOWN)
    assert {n.split(".")[0] for n in names} <= {"re", "typing"}
    tree = ast.parse(MARKDOWN.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        assert not isinstance(node, getattr(ast, "Match", ())), "no match statement"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in ("open", "eval", "exec", "__import__"), node.func.id
        # Python 3.9: no `X | None` annotations.
        if isinstance(node, (ast.arg, ast.AnnAssign)) and node.annotation is not None:
            assert not isinstance(node.annotation, ast.BinOp)
        if isinstance(node, ast.FunctionDef) and node.returns is not None:
            assert not isinstance(node.returns, ast.BinOp)
    assert md.__doc__


def test_no_read_tool_module_imports_tui_markdown() -> None:
    agent_dirs = ("tui", "agent", "providers")
    agent_files = ("agent_cli.py", "agent_app.py", "export.py", "claude_runner.py")
    offenders = []
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG)
        if rel.parts[0] in agent_dirs or rel.as_posix() in agent_files:
            continue
        for name in _imported_modules(path):
            if "tui" in name.split("."):
                offenders.append((rel.as_posix(), name))
    assert offenders == []


# --------------------------------------------------------------------------
# ChatView.render
# --------------------------------------------------------------------------


def _answer_render(v: ChatView) -> List[Tuple[str, str]]:
    return [(s, t) for s, t in v.render() if s not in (STYLE_USER, STYLE_TOOL, STYLE_NOTE)]


def _whole(text: str) -> List[Tuple[str, str]]:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(TextDelta(text))
    v.end_turn(_result(text))
    return _answer_render(v)


STREAMED = "# Head\nintro\n```\n# code\n- code\n```\n- item\n> quote\n---\n"


def test_render_styles_answer_lines() -> None:
    assert _whole(STREAMED) == [
        (STYLE_MD_HEADING, "Head"),
        (STYLE_ANSWER, "intro"),
        (STYLE_MD_CODE_FENCE, "```"),
        (STYLE_MD_CODE, "# code"),
        (STYLE_MD_CODE, "- code"),
        (STYLE_MD_CODE_FENCE, "```"),
        (STYLE_ANSWER, "- item"),
        (STYLE_MD_QUOTE, "| quote"),
        (STYLE_MD_RULE, RULE_TEXT),
    ]


@pytest.mark.parametrize("cut", [1, 2, 3, 5, 7])
def test_streaming_render_has_complete_lines_and_final_matches_whole(cut: int) -> None:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    shown: List[List[Tuple[str, str]]] = []
    for start in range(0, len(STREAMED), cut):
        v.on_event(TextDelta(STREAMED[start : start + cut]))
        rendered = _answer_render(v)
        shown.append(rendered)
        # Only complete lines with their final style (a prefix of the whole).
        assert rendered == _whole(STREAMED)[: len(rendered)]
    # Mid-fence: the open fence already styles the lines after it as code.
    v2 = ChatView(SECRETS)
    v2.begin_turn("q")
    v2.on_event(TextDelta("```\n# co"))
    assert _answer_render(v2) == [(STYLE_MD_CODE_FENCE, "```")]
    v2.on_event(TextDelta("de\n"))
    assert _answer_render(v2) == [(STYLE_MD_CODE_FENCE, "```"), (STYLE_MD_CODE, "# code")]
    v.end_turn(_result(STREAMED))
    assert _answer_render(v) == _whole(STREAMED)


def test_replace_answers_path_matches_whole() -> None:
    from ostack_agent.providers.claude_code import ToolUseView as TUV

    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(TextDelta("```\nopen"))
    v.on_event(TUV("t1", "Bash", "ostack detect"))
    v.on_event(TextDelta("\nmore"))
    v.end_turn(_result(), answer=STREAMED)
    assert _answer_render(v) == _whole(STREAMED)


def test_fence_state_does_not_leak_across_answer_blocks() -> None:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(TextDelta("```\nunclosed\n"))
    v.on_event(ToolCall(id="c1", name="ostack", arguments={"argv": ["detect"]}))
    v.on_event(TextDelta("# Next\n- item\n"))
    v.end_turn(_result())
    assert _answer_render(v) == [
        (STYLE_MD_CODE_FENCE, "```"),
        (STYLE_MD_CODE, "unclosed"),
        (STYLE_MD_HEADING, "Next"),
        (STYLE_ANSWER, "- item"),
    ]


def test_secrets_stay_scrubbed_in_every_markdown_block() -> None:
    text = (
        f"# head {FAKE_KEY}\n"
        f"- item {FAKE_KEY}\n"
        f"* star {FAKE_KEY}\n"
        f"> quote {FAKE_KEY} password=hunter2\n"
        "```\n"
        f"code {FAKE_KEY}\n"
        "export OS_PASSWORD=hunter2\n"
        "```\n"
    )
    rendered = _whole(text)
    styles = [s for s, _ in rendered]
    assert styles == [
        STYLE_MD_HEADING,
        STYLE_ANSWER,
        STYLE_ANSWER,
        STYLE_MD_QUOTE,
        STYLE_MD_CODE_FENCE,
        STYLE_MD_CODE,
        STYLE_MD_CODE,
        STYLE_MD_CODE_FENCE,
    ]
    joined = "\n".join(t for _, t in rendered)
    assert FAKE_KEY not in joined and "FAKEKEY" not in joined
    assert "hunter2" not in joined
    assert joined.count(agent_app.SCRUBBED) >= 5
    assert ("class:answer", "- star " + agent_app.SCRUBBED) in rendered
    for _, t in rendered:
        assert len(t) <= agent_app.MAX_LINE_CHARS


def test_stored_answer_lines_stay_raw() -> None:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(TextDelta(STREAMED))
    v.end_turn(_result(STREAMED))
    blocks = [b for b in v._blocks if isinstance(b, view._AnswerBlock)]
    assert blocks[0].lines == STREAMED.splitlines()
    assert LIVE_REPLACED not in [t for _, t in v.render()]


@pytest.mark.parametrize(
    "line, expected",
    [
        (f"* {FAKE_KEY}", (STYLE_ANSWER, "- ***")),
        (f"{FAKE_KEY} {FAKE_KEY}", (STYLE_ANSWER, "*** ***")),
        (f"{FAKE_KEY}{FAKE_KEY}", (STYLE_ANSWER, "******")),
        (FAKE_KEY, (STYLE_ANSWER, "***")),
    ],
)
def test_scrubbed_secret_lines_are_never_rules(line: str, expected: Tuple[str, str]) -> None:
    assert agent_app.SCRUBBED == "***"
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(TextDelta(line + "\n"))
    rendered = _answer_render(v)
    assert rendered == [expected]
    v.end_turn(_result())
    assert _answer_render(v) == [expected]
    assert STYLE_MD_RULE not in [s for s, _ in _answer_render(v)]
