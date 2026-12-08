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
    STYLE_MD_TABLE,
    STYLE_MD_TABLE_HEAD,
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


# --------------------------------------------------------------------------
# GFM tables (M5.2 item 3b)
# --------------------------------------------------------------------------

H = STYLE_MD_TABLE_HEAD
T = STYLE_MD_TABLE
A = STYLE_ANSWER

TABLE = """| Name | Status |
|:---|:---:|
| web-01 | ACTIVE |
|db-10000|ERROR|"""


def test_table_is_aligned() -> None:
    assert _style(TABLE) == [
        (H, "| Name     | Status |"),
        (T, "|----------|--------|"),
        (T, "| web-01   | ACTIVE |"),
        (T, "| db-10000 | ERROR  |"),
    ]


@pytest.mark.parametrize(
    "text, expected",
    [
        # No outer pipes, no colons.
        ("a | b\n---|---\nx | yy", [(H, "| a | b  |"), (T, "|---|----|"), (T, "| x | yy |")]),
        # Delimiter indented by three spaces is still a delimiter.
        ("a|b\n   |-|:-:|", [(H, "| a | b |"), (T, "|---|---|")]),
        # One column.
        ("| a |\n|---|\n| b |", [(H, "| a |"), (T, "|---|"), (T, "| b |")]),
    ],
)
def test_table_variants(text: str, expected: List[Tuple[str, str]]) -> None:
    assert _style(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "a | b",  # command output, no delimiter
        "a | b\nc | d\ne | f",
        "a | b\n\n---|---",  # blank line between header and delimiter
        "a | b\n---|---|---",  # cell count differs
        "a | b | c\n---|---",
        "a | b\n    ---|---",  # delimiter indented by four
        "    a | b\n---|---",  # header indented by four
        "a | b\n--- ---",  # no pipe in the delimiter
        "a | b\n-x-|---",
        "a | b\n:|---",
        "a | b\n***|---",
        "a b\n---|---",  # header without a pipe
    ],
)
def test_lines_without_a_valid_delimiter_are_never_tables(text: str) -> None:
    styles = [style for style, _ in _style(text)]
    assert H not in styles and T not in styles
    assert len(styles) == len(text.splitlines())
    # The would-be header line is shown as given.
    assert _style(text)[0] == (A, text.splitlines()[0])


def test_no_table_inside_a_code_fence() -> None:
    text = "```\na | b\n---|---\nx | y\n```\na | b"
    assert _style(text) == [
        (STYLE_MD_CODE_FENCE, "```"),
        (STYLE_MD_CODE, "a | b"),
        (STYLE_MD_CODE, "---|---"),
        (STYLE_MD_CODE, "x | y"),
        (STYLE_MD_CODE_FENCE, "```"),
        (A, "a | b"),
    ]


@pytest.mark.parametrize(
    "tail, rest",
    [
        ("\n\nx | y", [(A, ""), (A, "x | y")]),  # blank line ends the table
        ("\nno pipe here", [(A, "no pipe here")]),
        ("\n```\nx | y", [(STYLE_MD_CODE_FENCE, "```"), (STYLE_MD_CODE, "x | y")]),
        ("\n   \nx | y", [(A, "   "), (A, "x | y")]),
    ],
)
def test_table_body_ends(tail: str, rest: List[Tuple[str, str]]) -> None:
    out = _style("a | b\n---|---\n1 | 2" + tail)
    assert out[:3] == [(H, "| a | b |"), (T, "|---|---|"), (T, "| 1 | 2 |")]
    assert out[3:] == rest


def test_escaped_pipe_stays_in_the_cell() -> None:
    out = _style("| a | b |\n|---|---|\n| x \\| y | z |")
    assert out == [
        (H, "| a      | b |"),
        (T, "|--------|---|"),
        (T, "| x \\| y | z |"),
    ]


def test_fewer_and_more_cells_in_body_rows() -> None:
    out = _style("| a | b |\n|---|---|\n| x |\n| 1 | 2 | extra | more |")
    assert out == [
        (H, "| a | b |"),
        (T, "|---|---|"),
        (T, "| x |   |"),
        # Extra cells are not aligned but never dropped.
        (T, "| 1 | 2 | extra | more |"),
    ]


def test_too_many_columns_fall_back_to_normalized_rows() -> None:
    cols = md.MAX_TABLE_COLUMNS + 1
    header = "|".join(f"h{i}" for i in range(cols))
    delim = "|".join(["-"] * cols)
    body = "|".join([" x "] * cols)
    out = _style("\n".join([header, delim, body]))
    assert [s for s, _ in out] == [H, T, T]
    assert out[0][1] == "| " + " | ".join(f"h{i}" for i in range(cols)) + " |"
    assert out[1][1] == "|" + "|".join(["---"] * cols) + "|"
    assert out[2][1] == "| " + " | ".join(["x"] * cols) + " |"
    # Exactly at the limit: aligned.
    ok = md.MAX_TABLE_COLUMNS
    out = _style("\n".join(["|".join(["ab"] * ok), "|".join(["-"] * ok), "|".join(["x"] * ok)]))
    assert out[2][1] == "| " + " | ".join(["x "] * ok) + " |"


def test_too_wide_table_falls_back_and_never_raises() -> None:
    wide = "w" * 95  # aligned width 103 > 100
    out = style_lines(["a | b", "---|---", f"{wide} | x", "1 | 2"], max_chars=100)
    assert out == [
        (H, "| a | b |"),
        (T, "|---|---|"),
        (T, f"{wide} | x"),  # normalized would be 103 > 100: the raw line
        (T, "| 1 | 2 |"),
    ]
    # A "|" beyond the cut (max_chars + slack) does not count: the table ends.
    far = "w" * 150 + " | x"
    out = style_lines(["a | b", "---|---", far], max_chars=100)
    assert out[2] == (A, far[:100])
    # Width exactly max_chars: aligned.
    aligned = style_lines(["a | b", "---|---", "1 | 2"], max_chars=len("| a | b |"))
    assert aligned[0] == (H, "| a | b |")
    for bad in (["|", "|-|"], ["||", "||"], ["\\", "|-|"], ["a|", "|-|\\"]):
        assert len(style_lines(bad)) == len(bad)


def _near_limit_rows(limit: int) -> List[Tuple[List[str], int]]:
    """Fallback tables whose last raw row ends in ``***`` just under ``limit``."""
    # Too wide: a body row whose normalized form is longer than the raw one.
    wide = ["a|b", "-|-", "x" * (limit - 10) + "|y|***"]
    # Too many columns (21): raw header and body rows of 183 chars.
    cells = ["xxxxxxxx"] * 20 + ["***"]
    many = ["|".join(cells), "|".join(["-"] * 21), "|".join(cells)]
    return [(wide, 2), (many, 0), (many, 2)]


@pytest.mark.parametrize("case", [0, 1, 2])
def test_fallback_row_never_cuts_a_trailing_marker(case: int) -> None:
    rows, index = _near_limit_rows(200)[case]
    raw = rows[index]
    assert len(raw) <= 200 and raw.endswith("***")
    out = style_lines(rows, max_chars=200)
    assert [s for s, _ in out] == [H, T, T]
    assert out[index][1].endswith("***")
    assert all(len(text) <= 200 for _, text in out)
    # A short fallback row stays normalized.
    short = style_lines(["|".join(["a"] * 21), "|".join(["-"] * 21), "|".join(["b"] * 21)])
    assert short[2] == (T, "| " + " | ".join(["b"] * 21) + " |")


@pytest.mark.parametrize("case", [0, 1, 2])
def test_fallback_row_keeps_a_trailing_marker_in_the_view(case: int) -> None:
    limit = agent_app.MAX_LINE_CHARS
    rows, index = _near_limit_rows(limit)[case]
    rendered = _whole("\n".join(rows) + "\n")
    assert [s for s, _ in rendered] == [H, T, T]
    assert rendered[index][1].endswith("***")
    # The same line outside a table keeps the marker too.
    plain = _whole(rows[index] + "\n")
    assert plain[0][1].endswith("***")
    for _, text in rendered:
        assert len(text) <= limit


def _strip_added(text: str) -> str:
    return "".join(c for c in text if c not in " |-")


@pytest.mark.parametrize(
    "cell",
    ["***", "* ***", "******", "*** ***", "x***y"],
)
def test_table_keeps_every_redaction_marker(cell: str) -> None:
    lines = [f"| {cell} | b |", "|---|:-:|", f"| a | {cell} |", f"|{cell}|"]
    out = style_lines(lines)
    assert [s for s, _ in out] == [H, T, T, T]
    for (_, text), raw in zip(out, lines):
        assert text.count("***") >= raw.count("***")
        if raw.count("***"):
            assert cell in text
    # Only spaces, "|" and "-" are added (the ":" markers of the delimiter go).
    for i in (0, 2, 3):
        assert _strip_added(out[i][1]) == _strip_added(lines[i])
    assert STYLE_MD_RULE not in [s for s, _ in out]


def test_table_secrets_are_scrubbed_in_the_view() -> None:
    text = f"| key | value |\n|---|---|\n| api | {FAKE_KEY} |\n| pw | password=hunter2 |\n"
    rendered = _whole(text)
    assert [s for s, _ in rendered] == [H, T, T, T]
    joined = "\n".join(t for _, t in rendered)
    assert FAKE_KEY not in joined and "FAKEKEY" not in joined and "hunter2" not in joined
    assert rendered[2][1].startswith("| api | ***")
    for _, t in rendered:
        assert len(t) <= agent_app.MAX_LINE_CHARS


def test_table_line_count_and_no_state_leak_between_calls() -> None:
    lines = TABLE.splitlines()
    assert len(style_lines(lines)) == len(lines)
    # A header alone (the delimiter in the next call) is never a table.
    assert style_lines(lines[:1]) == [(A, lines[0])]
    assert style_lines(lines[1:2]) == [(A, lines[1])]
    assert style_lines(lines[2:]) == [(A, lines[2]), (A, lines[3])]


TABLE_STREAM = "Intro\n| Name | Status |\n|---|---|\n| web-01 | ACTIVE |\n| db | ERROR |\nEnd\n"


@pytest.mark.parametrize("cut", [1, 3, 8])
def test_streaming_table_keeps_the_line_count(cut: int) -> None:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    seen_plain_header = False
    for start in range(0, len(TABLE_STREAM), cut):
        v.on_event(TextDelta(TABLE_STREAM[start : start + cut]))
        rendered = _answer_render(v)
        complete = TABLE_STREAM[: start + cut].count("\n")
        assert len(rendered) == complete
        if complete == 2:  # header shown, delimiter not yet complete
            assert rendered[1] == (A, "| Name | Status |")
            seen_plain_header = True
        if complete >= 3:
            assert rendered[1][0] == H
    assert seen_plain_header
    v.end_turn(_result(TABLE_STREAM))
    assert _answer_render(v) == _whole(TABLE_STREAM)
    assert _whole(TABLE_STREAM) == [
        (A, "Intro"),
        (H, "| Name   | Status |"),
        (T, "|--------|--------|"),
        (T, "| web-01 | ACTIVE |"),
        (T, "| db     | ERROR  |"),
        (A, "End"),
    ]


def test_table_state_does_not_leak_across_answer_blocks() -> None:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(TextDelta("a | b\n"))
    v.on_event(ToolCall(id="c1", name="ostack", arguments={"argv": ["detect"]}))
    v.on_event(TextDelta("---|---\nx | y\n"))
    v.end_turn(_result())
    assert _answer_render(v) == [(A, "a | b"), (A, "---|---"), (A, "x | y")]


def test_tables_are_styled_in_linear_time() -> None:
    n = 100_000
    lines = [
        "|" * n,
        "a | " + "|" * n,
        "|" + "-|" * n,
        ("\\|" * n),
        "| " + " | ".join(["c"] * (n // 4)) + " |",
    ]
    rows = ["| h | i |", "|---|---|"] + [f"| {i} | {'|' * 50} |" for i in range(1000)]
    start = time.monotonic()
    out = style_lines(lines)
    out_rows = style_lines(rows)
    long_header = style_lines(["a|" * n, "-|" * n, "x|" * n])
    elapsed = time.monotonic() - start
    assert elapsed < 1.0
    assert len(out) == len(lines) and len(out_rows) == len(rows) and len(long_header) == 3
    assert [s for s, _ in out_rows] == [H] + [T] * (len(rows) - 1)
    for _, text in out + out_rows + long_header:
        assert len(text) <= agent_app.MAX_LINE_CHARS


def test_export_and_transcript_keep_the_raw_table() -> None:
    from ostack_agent.agent.provider import Message
    from ostack_agent.agent.transcript import render_markdown

    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(TextDelta(TABLE_STREAM))
    v.end_turn(_result(TABLE_STREAM))
    blocks = [b for b in v._blocks if isinstance(b, view._AnswerBlock)]
    assert blocks[0].lines == TABLE_STREAM.splitlines()
    doc = render_markdown([Message(role="assistant", content=TABLE_STREAM)])
    assert "| Name | Status |" in doc and "|---|---|" in doc
    assert "| Name   | Status |" not in doc


def test_table_styles_are_answer_styles() -> None:
    assert STYLE_MD_TABLE_HEAD == "class:md-table-head"
    assert STYLE_MD_TABLE == "class:md-table"
    assert {STYLE_MD_TABLE_HEAD, STYLE_MD_TABLE} <= set(md.MD_STYLES)
    assert {STYLE_MD_TABLE_HEAD, STYLE_MD_TABLE} <= set(view.ANSWER_STYLES)


def test_extra_cells_never_push_a_marker_past_the_cut() -> None:
    header = "| " + "h" * 190 + " | b |"
    out = style_lines([header, "|---|---|", "| x | y | *** |"])
    # Aligned the row would be 206 characters: normalized instead.
    assert out[2] == (T, "| x | y | *** |")
    assert out[0] == (H, header)
    for _, text in out:
        assert len(text) <= agent_app.MAX_LINE_CHARS
    # Without the extra cell the same table is still aligned.
    out = style_lines([header, "|---|---|", "| x | y |"])
    assert out[2] == (T, "| x" + " " * 189 + " | y |")


@pytest.mark.parametrize(
    "first, expected",
    [
        ("```a|b", (STYLE_MD_CODE_FENCE, "```a|b")),
        ("# Head | x", (STYLE_MD_HEADING, "Head | x")),
        ("> quote | x", (STYLE_MD_QUOTE, "| quote | x")),
        ("- item | x", (A, "- item | x")),
    ],
)
def test_block_lines_are_never_table_headers(first: str, expected: Tuple[str, str]) -> None:
    out = style_lines([first, "---|---", "x | y"])
    assert out[0] == expected
    assert H not in [s for s, _ in out]
