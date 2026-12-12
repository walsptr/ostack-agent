"""Tests for the pure ``claude setup-token`` output parser (M5.5 R4-a1).

Every URL and token below is a fake planted value; no real output of
``claude setup-token`` is used (the format is an assumption recorded in
docs/DECISIONS.md).
"""

import ast
import random
import time
from pathlib import Path

import pytest

from ostack_agent import provider_token
from ostack_agent import setup_token as st

PKG = Path(__file__).resolve().parent.parent / "src" / "ostack_agent"
MODULE = PKG / "setup_token.py"

TOKEN = "sk-ant-oat01-LEAKMARK0123456789abcdefABCDEF_-xyz"  # noqa: S105 - fake value
TOKEN2 = "sk-ant-oat01-OTHERMARK0123456789abcdefABCDEF-xyz"  # noqa: S105 - fake value
URL = "https://claude.ai/oauth/authorize?code=true&client_id=fake-id&state=LEAKMARK"
ESC = "\x1b"


def _b(text):
    return text.encode("utf-8")


# --------------------------------------------------------------------------
# clean_output
# --------------------------------------------------------------------------


def test_clean_plain_text_unchanged():
    assert st.clean_output(b"hello world\nsecond line\n") == "hello world\nsecond line\n"


@pytest.mark.parametrize("data", [None, "text", 12, ["a"], memoryview(b"x")])
def test_clean_non_bytes_is_none(data):
    assert st.clean_output(data) is None


def test_clean_bytearray_accepted():
    assert st.clean_output(bytearray(b"ab")) == "ab"


def test_clean_size_limit():
    assert st.clean_output(b"a" * st.MAX_SCAN_BYTES) == "a" * st.MAX_SCAN_BYTES
    assert st.clean_output(b"a" * (st.MAX_SCAN_BYTES + 1)) is None


def test_clean_invalid_utf8_replaced():
    assert st.clean_output(b"a\xffb") == "a�b"


@pytest.mark.parametrize(
    "raw,expected",
    [
        # CSI with parameters, private marker, intermediates
        (f"{ESC}[1;31mred{ESC}[0m", "red"),
        (f"{ESC}[?25lx{ESC}[?25h", "x"),
        (f"a{ESC}[2Kb{ESC}[1A{ESC}[Gc", "abc"),
        (f"a{ESC}[1 qb", "ab"),
        # CSI without a final character, ended by a control or non-ASCII char
        (f"a{ESC}[12\nb", "a\nb"),
        (f"a{ESC}[12é", "aé"),
        (f"a{ESC}[12", "a"),
        # OSC ended by BEL and by ST
        (f"{ESC}]0;title{chr(7)}text", "text"),
        (f"{ESC}]0;title{ESC}\\text", "text"),
        # OSC 8 hyperlink: only the visible text is left
        (f"{ESC}]8;;https://evil.example/{ESC}\\click{ESC}]8;;{ESC}\\ here", "click here"),
        (f"{ESC}]8;id=1;https://evil.example/{chr(7)}click{ESC}]8;;{chr(7)}", "click"),
        # DCS, SOS, PM, APC
        (f"a{ESC}Pq#0;2;0;0;0{ESC}\\b", "ab"),
        (f"a{ESC}Xsos{ESC}\\b", "ab"),
        (f"a{ESC}^pm{ESC}\\b", "ab"),
        (f"a{ESC}_apc{ESC}\\b", "ab"),
        # two character escapes and with intermediates
        (f"a{ESC}7b{ESC}8c{ESC}=d{ESC}>e{ESC}Mf", "abcdef"),
        (f"a{ESC}(Bb{ESC})0c{ESC}#8d", "abcd"),
        # ESC followed by a control character: ESC dropped, the char handled
        (f"a{ESC}\nb", "a\nb"),
        (f"a{ESC}{ESC}[1mb", "ab"),
        # unterminated string swallows the rest (fail closed)
        (f"a{ESC}]0;never ended {TOKEN}", "a"),
        # ESC inside a string that is not ST starts a new escape
        (f"a{ESC}]0;t{ESC}[1mb", "ab"),
        # 8-bit C1 forms
        ("a\x9b1;31mb\x9b0mc", "abc"),
        ("a\x9d0;title\x07b", "ab"),
        ("a\x9d8;;https://evil.example/\x9cb", "ab"),
        ("a\x90dcs\x9cb\x98sos\x9cc\x9epm\x9cd\x9fapc\x9ce", "abcde"),
        ("a\x85b\x8fc", "abc"),
        # newlines and other control characters
        ("a\r\nb\rc\n", "a\nb\nc\n"),
        ("a\r\r\nb", "a\n\nb"),
        ("a\tb\x00c\x08d\x7fe\x07f", "abcdef"),
    ],
)
def test_clean_strips_escapes(raw, expected):
    assert st.clean_output(_b(raw)) == expected


def test_clean_output_has_no_control_character_left():
    rng = random.Random(1)  # noqa: S311 - test data, not crypto
    alphabet = [ESC, "[", "]", "\\", "\x07", "\x9b", "\x9c", "\x9d", "\r", "\n", "a", "1", ";"]
    for _ in range(200):
        raw = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 80)))
        out = st.clean_output(_b(raw))
        assert out is not None
        assert all(ch == "\n" or not (ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F) for ch in out)


@pytest.mark.parametrize(
    "unit",
    [ESC + "[", ESC + "[1;", ESC + "]", ESC, "\x9b", ESC + "]0;" + ESC + "x", "\r", ESC + "(" * 3],
)
def test_clean_is_linear_on_pathological_input(unit):
    data = _b(unit * (st.MAX_SCAN_BYTES // len(_b(unit))))
    assert len(data) <= st.MAX_SCAN_BYTES
    start = time.monotonic()
    assert st.clean_output(data) is not None
    assert time.monotonic() - start < 1.0


# --------------------------------------------------------------------------
# find_login_url
# --------------------------------------------------------------------------


def test_url_found_in_text():
    text = f"Browser didn't open? Use the url below to sign in:\n\n{URL}\n\nPaste code here: "
    assert st.find_login_url(text) == URL


@pytest.mark.parametrize("host", sorted(st.LOGIN_URL_HOSTS))
def test_url_every_allowed_host(host):
    url = f"https://{host}/oauth/authorize?x=1"
    assert st.find_login_url(f"open {url} now") == url


def test_url_hosts_constant():
    assert st.LOGIN_URL_HOSTS == frozenset({"claude.ai", "claude.com", "console.anthropic.com"})


def test_url_same_twice_counts_once():
    # OSC 8 hyperlink target plus the visible text, before cleaning.
    assert st.find_login_url(f"{URL}\n{URL}.") == URL
    raw = _b(f"{ESC}]8;;{URL}{ESC}\\{URL}{ESC}]8;;{ESC}\\\n")
    assert st.find_login_url(st.clean_output(raw)) == URL


def test_url_trailing_punctuation_stripped():
    assert st.find_login_url(f"go to {URL}.") == URL
    assert st.find_login_url(f"go to {URL}, then") == URL


@pytest.mark.parametrize(
    "text",
    [
        "",
        "no url here",
        "http://claude.ai/oauth/authorize",
        "HTTPS://claude.ai/oauth",
        "https://claude.ai.evil.example/oauth",
        "https://xclaude.ai/oauth",
        "https://claude.ai@evil.example/oauth",
        "https://user@claude.ai/oauth",
        "https://claude.ai:443/oauth",
        "https://claude.ai./oauth",
        "https://CLAUDE.AI/oauth",
        "https://sub.claude.ai/oauth",
        "https://anthropic.com/oauth",
        "https://[::1]/oauth",
        "https:///oauth",
        "https://",
        "https://claude.ai/a https://claude.com/b",
        "https://claude.ai/a\nhttps://claude.ai/b",
        "https://evil.example/?next=https://claude.ai/oauth",
        "xhttps://claude.ai/oauth",
        "https://claude.ai/" + "a" * st.MAX_URL_CHARS,
    ],
)
def test_url_refused(text):
    assert st.find_login_url(text) is None


def test_url_length_limit():
    prefix = "https://claude.ai/"
    ok = prefix + "a" * (st.MAX_URL_CHARS - len(prefix))
    assert st.find_login_url(ok) == ok
    assert st.find_login_url(ok + "a") is None


def test_url_stops_at_non_url_character():
    assert st.find_login_url(f'"{URL}"') == URL
    assert st.find_login_url(f"'{URL}'") == URL
    assert st.find_login_url(f"<{URL}>") == URL
    assert st.find_login_url(f"({URL})") == URL
    assert st.find_login_url(f"{URL} next") == URL
    assert st.find_login_url(f"{URL}\nnext line") == URL
    # A one-word next line looks like the rest of a wrapped URL (R4-a2d).
    assert st.find_login_url(f"{URL}\nnext") is None
    assert st.find_login_url(URL) == URL
    assert st.find_login_url(f"Open {URL}.") == URL
    # A URL that may continue past a non-URL character is refused, not cut.
    assert st.find_login_url(URL + "étail") is None
    assert st.find_login_url(URL + "\ufffd") is None
    assert st.find_login_url(URL + ".étail") is None


@pytest.mark.parametrize("delimiter", list(" \t\n\r\x0b\x0c\"'<>()`{}|\\^"))
def test_url_every_delimiter_ends_a_url(delimiter):
    assert st.find_login_url(f"{URL}{delimiter}rest of it") == URL


@pytest.mark.parametrize("follower", ["é", "\ufffd", "\u00a0", "\u2028", "\x00", "\x7f", "\x1b"])
def test_url_followed_by_non_delimiter_is_ignored(follower):
    assert st.find_login_url(f"{URL}{follower}") is None
    # Ignored like any other refused candidate: a good URL elsewhere still counts.
    other = "https://claude.com/oauth/authorize?x=1"
    assert st.find_login_url(f"{URL}{follower} {other}") == other


def test_url_ignores_refused_ones_next_to_one_good():
    assert st.find_login_url(f"http://claude.ai/x {URL} https://evil.example/y") == URL


@pytest.mark.parametrize("text", [None, b"https://claude.ai/x", 3])
def test_url_non_str_is_none(text):
    assert st.find_login_url(text) is None


# --------------------------------------------------------------------------
# find_token
# --------------------------------------------------------------------------


def test_token_found():
    text = f"Your OAuth token (valid for 1 year):\n\n{TOKEN}\n\nStore this token securely.\n"
    assert st.find_token(text) == TOKEN
    assert provider_token.valid_token(TOKEN)


def test_token_prefix_constant():
    assert st.TOKEN_PREFIX == "sk-ant-"  # noqa: S105 - a prefix


def test_token_same_twice_counts_once():
    assert st.find_token(f"{TOKEN}\n{TOKEN}") == TOKEN


@pytest.mark.parametrize(
    "text",
    [
        f"{TOKEN} {TOKEN2}",
        f"{TOKEN}\n{TOKEN2}\n{TOKEN}",
        "",
        "no token",
        "sk-ant-short",
        f"{TOKEN} and sk-ant-short",
        "sk-ant-" + "a" * provider_token.MAX_TOKEN_CHARS,
        "SK-ANT-oat01-0123456789abcdefABCDEF",
    ],
)
def test_token_refused(text):
    assert st.find_token(text) is None


@pytest.mark.parametrize(
    "text",
    [
        f"x{TOKEN}",
        f"a-{TOKEN}",
        f"https://claude.ai/{TOKEN}",
        f"={TOKEN}",
    ],
)
def test_token_must_be_bounded_on_the_left(text):
    assert st.find_token(text) is None


@pytest.mark.parametrize(
    "left,right", [(" ", " "), ("\n", "\n"), ('"', '"'), (":", ","), ("(", ")")]
)
def test_token_bounded_by_non_token_characters(left, right):
    assert st.find_token(f"token{left}{TOKEN}{right} all done") == TOKEN
    assert st.find_token(f"{TOKEN}{right}") == TOKEN


LONG_TOKEN = "sk-ant-oat01-" + "LEAKMARK" + "aZ09_-" * 16  # noqa: S105 - fake value


@pytest.mark.parametrize("cut", [20, 40, 100])
def test_wrapped_token_is_refused(cut):
    assert provider_token.valid_token(LONG_TOKEN[:cut])
    wrapped = f"Token:\n{LONG_TOKEN[:cut]}\n{LONG_TOKEN[cut:]}\n\nStore this token securely.\n"
    assert st.find_token(wrapped) is None
    # Spaces at the end of either line do not hide the wrap.
    assert st.find_token(f"{LONG_TOKEN[:cut]}   \n{LONG_TOKEN[cut:]}  \n") is None
    assert st.find_token(f"{LONG_TOKEN[:cut]}\n{LONG_TOKEN[cut:]}") is None


def test_wrap_check_keeps_the_usual_layouts():
    assert st.find_token(f"{LONG_TOKEN}\nStore this token securely.\n") == LONG_TOKEN
    assert st.find_token(f"{LONG_TOKEN}\n  indented line\n") == LONG_TOKEN
    assert st.find_token(f"Token: {LONG_TOKEN}") == LONG_TOKEN
    assert st.find_token(f"{LONG_TOKEN}\n") == LONG_TOKEN
    assert st.find_token(f"{LONG_TOKEN}\n\nDone.") == LONG_TOKEN
    assert st.find_token(f"{LONG_TOKEN}\n   \nDone.") == LONG_TOKEN
    assert st.find_token(f"{LONG_TOKEN} \n") == LONG_TOKEN


def test_next_line_with_its_own_prefix_is_not_a_wrap():
    assert st.find_token(f"{TOKEN}\n{TOKEN}\n") == TOKEN
    assert st.find_token(f"{TOKEN}\n{TOKEN2}\n") is None


def test_wrap_check_false_positive_is_fail_closed():
    # A one-word line right after the token looks like a wrapped rest: None
    # (login then falls back to --manual), never a cut or joined token.
    assert st.find_token(f"{LONG_TOKEN}\nDone.") is None


def test_wrap_check_is_linear():
    text = (f"{TOKEN}\n" + "a" * 50 + "\n") * 2000
    assert st.find_token(text) is None
    text = (f"{TOKEN}\n" + "a b" * 50 + "\n") * 2000
    assert st.find_token(text) == TOKEN


# --------------------------------------------------------------------------
# wrapped / boxed tokens and URLs (R4-a2d): refused, never cut or joined
# --------------------------------------------------------------------------

V = "\u2502"  # box drawing light vertical
BOX_TOP = "\u250c" + "\u2500" * 60 + "\u2510"
BOX_BOTTOM = "\u2514" + "\u2500" * 60 + "\u2518"


@pytest.mark.parametrize("indent", ["    ", "\t", " \t ", "  "])
@pytest.mark.parametrize("cut", [20, 40, 100])
def test_indented_wrapped_token_is_refused(indent, cut):
    head, rest = LONG_TOKEN[:cut], LONG_TOKEN[cut:]
    assert provider_token.valid_token(head)
    assert st.find_token(f"{head}\n{indent}{rest}\n") is None
    assert st.find_token(f"{indent}{head}\n{indent}{rest}{indent}\n\nDone here.\n") is None
    # Spaces or tabs after the candidate do not hide the wrap either.
    assert st.find_token(f"{head}{indent}\n{indent}{rest}") is None


def test_indented_next_line_with_its_own_prefix_is_a_candidate():
    assert st.find_token(f"{TOKEN}\n    {TOKEN}\n") == TOKEN
    assert st.find_token(f"{TOKEN}\n\t{TOKEN}  \n") == TOKEN
    assert st.find_token(f"{TOKEN}\n    {TOKEN2}\n") is None
    assert st.find_token(f"{TOKEN}\n{V} {TOKEN} {V}\n") == TOKEN


@pytest.mark.parametrize("pad", ["", " ", "  \t"])
def test_boxed_wrapped_token_is_refused(pad):
    head, rest = LONG_TOKEN[:40], LONG_TOKEN[40:]
    boxed = f"{BOX_TOP}\n{V} {head}{pad}{V}\n{V} {rest}{pad}{V}\n{BOX_BOTTOM}\n"
    assert st.find_token(boxed) is None
    assert st.find_token(f"{V} {head} {V}\n{V} {rest} {V}") is None
    # Box drawing with no space, and heavy/double box characters too.
    assert st.find_token(f"\u2503{head}\u2503\n\u2503{rest}\u2503\n") is None
    assert st.find_token(f"\u2551 {head} \u2551\n\u2551 {rest} \u2551\n") is None


def test_whole_token_in_a_box_is_kept():
    assert st.find_token(f"{BOX_TOP}\n{V} {LONG_TOKEN} {V}\n{V}{' ' * 10}{V}\n") == LONG_TOKEN
    assert st.find_token(f"{V} {LONG_TOKEN} {V}\n{BOX_BOTTOM}\n") == LONG_TOKEN
    assert st.find_token(f"{V} {LONG_TOKEN} {V}\n{V} Store it safely. {V}\n") == LONG_TOKEN
    assert st.find_token(f"{V} {LONG_TOKEN} {V}") == LONG_TOKEN
    assert st.find_token(f"{V} {LONG_TOKEN} {V}\n") == LONG_TOKEN


def test_token_followed_by_other_text_is_not_suspect():
    # Neither a newline nor box drawing right after the candidate: no wrap check.
    assert st.find_token(f"{TOKEN} (keep it)\nabc\n") == TOKEN


URL_HEAD = "https://claude.ai/oauth/authorize?code=true&client_id=fake"
URL_REST = "-id&state=LEAKMARK"


@pytest.mark.parametrize(
    "text",
    [
        f"{URL_HEAD}\n{URL_REST}\n",
        f"{URL_HEAD}  \n{URL_REST}  \n\nPaste code here if prompted > ",
        f"{URL_HEAD}\n    {URL_REST}\n",
        f"{URL_HEAD}\t\n\t{URL_REST}\n",
        f"  {URL_HEAD}\n  {URL_REST}",
        f"{BOX_TOP}\n{V} {URL_HEAD} {V}\n{V} {URL_REST} {V}\n{BOX_BOTTOM}\n",
        f"{V} {URL_HEAD}\t{V}\n{V}{URL_REST}{V}\n",
    ],
)
def test_wrapped_url_is_refused(text):
    assert st.find_login_url(text) is None


def test_wrapped_url_is_ignored_not_cut():
    # Refused like any other candidate: a whole URL elsewhere still counts.
    other = "https://claude.com/oauth/authorize?x=1"
    assert st.find_login_url(f"{URL_HEAD}\n{URL_REST}\n\nor {other} here\n") == other
    assert st.find_login_url(f"{URL_HEAD}\n{URL_REST}\n") is None


@pytest.mark.parametrize(
    "follow",
    [
        "",
        "\n",
        "\n\n",
        "\n   \n",
        "\n\nPaste code here if prompted > ",
        "\nPaste code here if prompted > ",
        "\n    Paste code here if prompted >",
        f" {V}\n{V}{' ' * 10}{V}\n",
        f" {V}\n{BOX_BOTTOM}\n",
        f" {V}\n{V} Paste code here {V}\n",
    ],
)
def test_url_usual_layouts_are_kept(follow):
    assert st.find_login_url(f"{URL}{follow}") == URL
    assert st.find_login_url(f"{V} {URL}{follow}") == URL


def test_url_next_line_with_its_own_url_is_a_candidate():
    assert st.find_login_url(f"{URL}\n{URL}\n") == URL
    assert st.find_login_url(f"{URL}\n    {URL}\n") == URL
    assert st.find_login_url(f"{URL}\n  https://claude.ai/other\n") is None


def test_one_word_line_after_value_is_fail_closed():
    # Documented false positive (docs/DECISIONS.md): a one-word line right
    # after the value looks like a wrapped rest, so the result is None and
    # login falls back to --manual, never a cut or joined value.
    assert st.find_login_url(f"{URL}\nDone.") is None
    assert st.find_login_url(f"{URL}\n  Done.\n") is None
    assert st.find_login_url(f"{V} {URL} {V}\n{V} Done. {V}\n") is None
    assert st.find_token(f"{LONG_TOKEN}\nDone.") is None
    assert st.find_token(f"{LONG_TOKEN}\n    Done.\n") is None
    assert st.find_token(f"{V} {LONG_TOKEN} {V}\n{V} Done. {V}\n") is None


def _pathological(unit: str) -> str:
    # As many whole units as fit in MAX_SCAN_BYTES (~256 KiB of UTF-8).
    return unit * (st.MAX_SCAN_BYTES // len(unit.encode("utf-8")))


@pytest.mark.parametrize(
    "unit",
    [
        f"{TOKEN}\n    {'a' * 40}\n",
        f"{V} {TOKEN} {V}\n{V} {'a' * 40} {V}\n",
        f"{TOKEN} {V} " * 20 + "\n" + "b" * 200 + "\n",
        f"{V} {TOKEN} {V}\n{V} done here {V}\n",
        f"{URL}\n    {'a' * 40}\n",
        f"{V} {URL} {V}\n{V} {'a' * 40} {V}\n",
        f"https://claude.ai/ {V} " * 20 + "\n" + "c" * 200 + "\n",
        "sk-ant-\t" * 50 + "\n" + "https://claude.ai/ \t" * 50 + "\n",
        f"sk-ant-{V}https://claude.ai/ {V}\n",
    ],
)
def test_wrap_checks_are_linear_on_pathological_input(unit):
    text = _pathological(unit)
    assert st.MAX_SCAN_BYTES - 2048 < len(text.encode("utf-8")) <= st.MAX_SCAN_BYTES
    start = time.monotonic()
    st.find_token(text)
    st.find_login_url(text)
    assert time.monotonic() - start < 1.0


def test_wrap_check_long_lines_full_of_suspect_candidates_is_linear():
    # Many suspect candidates on one long line share one look at the next line.
    line = f"{TOKEN} {V} " * 3000
    text = line + "\n" + "a" * 60000 + "\n"
    assert len(text.encode("utf-8")) <= st.MAX_SCAN_BYTES
    start = time.monotonic()
    assert st.find_token(text) is None
    assert time.monotonic() - start < 1.0
    line = f"{URL} {V} " * 2000
    text = line + "\n" + "a" * 60000 + "\n"
    start = time.monotonic()
    assert st.find_login_url(text) is None
    assert time.monotonic() - start < 1.0


def test_wrapped_values_never_leak_in_exceptions_or_repr():
    head, rest = LONG_TOKEN[:40], LONG_TOKEN[40:]
    for text in (
        f"{V} {head} {V}\n{V} {rest} {V}\n",
        f"{head}\n    {rest}\n",
        f"{V} {URL_HEAD} {V}\n{V} {URL_REST} {V}\n",
    ):
        for func in (st.find_token, st.find_login_url):
            result = func(text)
            assert result is None
            assert "LEAKMARK" not in repr(result)
    for name in dir(st):
        assert "LEAKMARK" not in repr(getattr(st, name))


def test_token_after_cleaning_escapes():
    raw = _b(f"{ESC}[1mToken:{ESC}[0m {ESC}[32m{TOKEN}{ESC}[0m\r\n")
    assert st.find_token(st.clean_output(raw)) == TOKEN


@pytest.mark.parametrize("text", [None, TOKEN.encode(), 7])
def test_token_non_str_is_none(text):
    assert st.find_token(text) is None


# --------------------------------------------------------------------------
# never raises, never leaks
# --------------------------------------------------------------------------


def test_fuzz_never_raises_and_never_leaks_in_repr():
    rng = random.Random(7)  # noqa: S311 - test data, not crypto
    pieces = [TOKEN, URL, ESC, "[", "]", "\x07", "\\", "\r", "\n", " ", "https://", "sk-ant-"]
    pieces += ["\x9b", "\x9d", "\xff", "@", ":", "claude.ai", "=", "LEAKMARK", "é"]
    for _ in range(300):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(0, 30)))
        data = text.encode("utf-8", errors="replace") + bytes([rng.randrange(256)])
        try:
            cleaned = st.clean_output(data)
            st.find_login_url(text)
            st.find_token(text)
            if cleaned is not None:
                st.find_login_url(cleaned)
                st.find_token(cleaned)
        except Exception as exc:  # pragma: no cover - must not happen
            assert "LEAKMARK" not in str(exc) and "LEAKMARK" not in repr(exc)
            raise


def test_module_reprs_do_not_hold_a_token():
    for name in dir(st):
        assert "LEAKMARK" not in repr(getattr(st, name))


# --------------------------------------------------------------------------
# purity
# --------------------------------------------------------------------------


def _imports(path):
    names = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def test_module_imports_only_re_typing_and_provider_token():
    names = _imports(MODULE)
    assert names == {
        "re",
        "typing",
        "typing.List",
        "typing.Optional",
        "ostack_agent",
        "ostack_agent.provider_token",
    }


def test_module_uses_only_valid_token_of_provider_token():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    attrs = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "provider_token"
    }
    assert attrs == {"valid_token"}


def test_module_calls_no_io_or_process_api():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    forbidden = {
        "open",
        "print",
        "eval",
        "exec",
        "__import__",
        "system",
        "popen",
        "Popen",
        "fork",
        "spawn",
        "socket",
        "input",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            assert name not in forbidden and not name.startswith(("exec", "spawn")), name
            if isinstance(func, ast.Name):
                assert func.id != "compile"  # only re.compile
        if isinstance(node, ast.Name):
            assert node.id not in ("os", "subprocess", "socket", "pty", "sys"), node.id


READ_TOOL_PATHS = [
    "cli.py",
    "readonly.py",
    "normalize.py",
    "detect.py",
    "osc.py",
    "osc_inprocess.py",
    "api",
    "platform",
]


def test_read_tool_modules_do_not_import_setup_token():
    files = []
    for rel in READ_TOOL_PATHS:
        path = PKG / rel
        files.extend(sorted(path.rglob("*.py")) if path.is_dir() else [path])
    assert len(files) > len(READ_TOOL_PATHS)
    for path in files:
        assert "setup_token" not in path.read_text(encoding="utf-8"), path
