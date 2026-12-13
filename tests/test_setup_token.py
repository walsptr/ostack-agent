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
# R4-a2h: written by clean_output before a soft break between two value characters
M = st.SPLIT_MARK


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
        # SGR leaves nothing; R4-a2g: every other CSI (private marker,
        # intermediates, cursor move, erase) is a soft line break; R4-a2h:
        # one between two token/URL characters gets SPLIT_MARK (M) first
        (f"{ESC}[1;31mred{ESC}[0m", "red"),
        (f"{ESC}[?25lx{ESC}[?25h", "\nx\n"),
        (f"a{ESC}[2Kb{ESC}[1A{ESC}[Gc", f"a{M}\nb{M}\nc"),
        (f"a{ESC}[1 qb", f"a{M}\nb"),
        # CSI without a final character, ended by a control or non-ASCII
        # char or by the end of the text: a soft line break too (R4-a2g)
        (f"a{ESC}[12\nb", "a\nb"),
        # R4-a2i: any visible character after the break is marked
        (f"a{ESC}[12é", f"a{M}\né"),
        (f"a{ESC}[12", "a\n"),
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
        # two character escapes and nF escapes: soft line breaks (R4-a2g)
        (f"a{ESC}7b{ESC}8c{ESC}=d{ESC}>e{ESC}Mf", f"a{M}\nb{M}\nc{M}\nd{M}\ne{M}\nf"),
        (f"a{ESC}(Bb{ESC})0c{ESC}#8d", f"a{M}\nb{M}\nc{M}\nd"),
        # a broken escape (ESC before a control character or another ESC)
        # is a soft line break, then the char is handled (R4-a2g)
        (f"a{ESC}\nb", "a\nb"),
        (f"a{ESC}{ESC}[1mb", f"a{M}\nb"),
        # unterminated string swallows the rest (fail closed)
        (f"a{ESC}]0;never ended {TOKEN}", "a"),
        # ESC inside a string that is not ST starts a new escape
        (f"a{ESC}]0;t{ESC}[1mb", "ab"),
        # 8-bit C1 forms
        ("a\x9b1;31mb\x9b0mc", "abc"),
        ("a\x9d0;title\x07b", "ab"),
        ("a\x9d8;;https://evil.example/\x9cb", "ab"),
        ("a\x90dcs\x9cb\x98sos\x9cc\x9epm\x9cd\x9fapc\x9ce", "abcde"),
        # NEL (U+0085) is a line break (R4-a2f); other C1 controls are soft
        # line breaks (R4-a2g)
        ("a\x85b\x8fc", f"a\nb{M}\nc"),
        # newlines and other control characters
        ("a\r\nb\rc\n", "a\nb\nc\n"),
        ("a\r\r\nb", "a\n\nb"),
        # BS is a soft line break (R4-a2g); NUL, DEL, BEL are dropped
        ("a\tb\x00c\x08d\x7fe\x07f", f"a bc{M}\ndef"),
        # R4-a2f: TAB is a space; VT, FF, NEL, LS, PS are line breaks
        ("a\tb\x0bc\x0cd\x85e\u2028f\u2029g", "a b\nc\nd\ne\nf\ng"),
        ("a\r\x0bb", "a\n\nb"),
        # inside a control string they are swallowed like before
        (f"a{ESC}]0;t\tx\x0by\x85z\u2028{chr(7)}b", "ab"),
        ("a\x90d\tc\x0bs\x85\u2029\x9cb", "ab"),
        # ending a CSI or an ESC, they are read again as text
        (f"a{ESC}[12\tb", f"a{M}\n b"),
        (f"a{ESC}\x0bb", "a\nb"),
        (f"a{ESC}\x85b", "a\nb"),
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


def test_wrapped_url_makes_the_result_none():
    # R4-a2e: a wrapped candidate is never cut and never skipped in favour of
    # another URL; the whole result is None (fail closed, like ambiguity).
    other = "https://claude.com/oauth/authorize?x=1"
    assert st.find_login_url(f"{URL_HEAD}\n{URL_REST}\n\nor {other} here\n") is None
    assert st.find_login_url(f"or {other} here\n{URL_HEAD}\n{URL_REST}\n") is None
    assert st.find_login_url(f"{URL_HEAD}\n{URL_REST}\n") is None
    # A wrapped candidate on a host that is not allowed refuses too.
    assert st.find_login_url(f"{other} here\nhttps://example.com/a\nrest\n") is None


def test_wider_gap_never_turns_ambiguity_into_a_result():
    # Tester reproducer: before R4-a2e two different URLs = None; the second
    # now looks wrapped (NBSP stripped, "=" is a URL character) and must not
    # leave the first one as the answer.
    text = (
        "https://claude.ai/oauth/author\nDone.sk-ant- "
        "https://claude.ai/oauth/authorize?code=true&client_id=x&state=y\n\xa0="
    )
    assert st.find_login_url(text) is None
    assert st.find_login_url(st.clean_output(text.encode("utf-8"))) is None
    # Token analog: find_token already returns None on any wrapped candidate.
    token_text = f"{TOKEN} done\nDone. {LONG_TOKEN}\n\xa0="
    assert st.find_token(token_text) is None
    assert st.find_token(f"{LONG_TOKEN}\n\xa0=\n{LONG_TOKEN} ok\n") is None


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


# --------------------------------------------------------------------------
# more frame and gap characters (R4-a2e): ASCII box, blocks, arrows, Unicode
# spaces; only ever more fail closed
# --------------------------------------------------------------------------


def test_frame_and_gap_sets_are_locked():
    expected_frame = (
        {chr(c) for c in range(0x2500, 0x2580)}
        | {chr(c) for c in range(0x2580, 0x25A0)}
        | {chr(c) for c in range(0x2190, 0x2200)}
        | {"|", "+"}
    )
    assert st.FRAME_CHARS == expected_frame
    expected_gap = (
        {" ", "\t", "\u00a0", "\u1680", "\u202f", "\u205f", "\u3000"}
        | {chr(c) for c in range(0x2000, 0x200B)}
        | {"\u200b", "\u2060", "\ufeff"}
    )
    assert st.GAP_CHARS == expected_gap
    assert isinstance(st.FRAME_CHARS, frozenset) and isinstance(st.GAP_CHARS, frozenset)
    # "-", "=", "_" and every token/URL character except "+" stay out of the frame.
    for ch in "-=_" + "abcXYZ019.~/:?#[]@!$&*,;%":
        assert ch not in st.FRAME_CHARS
    token_chars = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._~+/=-")
    assert st.FRAME_CHARS & token_chars == {"+"}
    assert not st.GAP_CHARS & st.FRAME_CHARS
    assert "\n" not in st.GAP_CHARS and "\n" not in st.FRAME_CHARS


T_HEAD, T_REST = LONG_TOKEN[:40], LONG_TOKEN[40:]
ASCII_BORDER = "+" + "-" * 60 + "+"
NBSP = "\u00a0"
EM_SPACE = "\u2003"
IDEO_SPACE = "\u3000"


def _layouts(head, rest):
    return [
        # ASCII box
        f"| {head} |\n| {rest} |\n",
        f"|{head}|\n|{rest}|\n",
        # ASCII border above/below a wrapped ASCII box
        f"{ASCII_BORDER}\n| {head} |\n| {rest} |\n{ASCII_BORDER}\n",
        # block elements
        f"\u258c {head} \u2590\n\u258c {rest} \u2590\n",
        f"\u2588{head}\u2588\n\u2588{rest}\u2588\n",
        # arrow border
        f"\u2192 {head} \u2190\n\u2192 {rest} \u2190\n",
        f"{head}\u21b5\n{rest}\n",
        # Unicode spaces between the candidate and the newline
        f"{head}{NBSP}\n{rest}\n",
        f"{head}{IDEO_SPACE}\n{rest}\n",
        f"{head} {NBSP}{IDEO_SPACE}\t\n{rest}\n",
        # continuation line starting with Unicode spaces
        f"{head}\n{NBSP}{rest}\n",
        f"{head}\n{EM_SPACE}{EM_SPACE}{rest}{NBSP}\n",
    ]


@pytest.mark.parametrize("index", range(len(_layouts("h", "r"))))
def test_new_frame_layouts_refuse_a_wrapped_token(index):
    text = _layouts(T_HEAD, T_REST)[index]
    assert provider_token.valid_token(T_HEAD)
    assert st.find_token(text) is None


@pytest.mark.parametrize("index", range(len(_layouts("h", "r"))))
def test_new_frame_layouts_refuse_a_wrapped_url(index):
    text = _layouts(URL_HEAD, URL_REST)[index]
    assert st.find_login_url(text) is None


@pytest.mark.parametrize("value,func", [(LONG_TOKEN, st.find_token), (URL, st.find_login_url)])
def test_new_frame_characters_keep_the_usual_layouts(value, func):
    # Whole value on one box-drawing line.
    assert func(f"{BOX_TOP}\n{V} {value} {V}\n{BOX_BOTTOM}\n") == value
    assert func(f"{V} {value} {V}\n{V}{' ' * 10}{V}\n") == value
    # Followed by an empty line, a sentence with spaces, the end of the text.
    assert func(f"{value}\n\nStore it safely.\n") == value
    assert func(f"{value}\n{NBSP}\nDone.") == value
    assert func(f"{value}\nStore this value securely.\n") == value
    assert func(f"{value}\n  Paste code here if prompted > ") == value
    assert func(value) == value
    assert func(f"{value} ") == value
    # A box of new frame characters closing after a whole value.
    assert func(f"\u258c {value} \u2590\n\u2580\u2580\u2580\u2580\n") == value
    assert func(f"| {value} |\n|{' ' * 10}|\n") == value
    assert func(f"\u2192 {value}\n\u2190\u2190\u2190\n") == value


def test_url_in_a_one_line_box_drawing_box_with_its_closing_box_is_kept():
    assert st.find_login_url(f"{V} {URL} {V}\n{BOX_BOTTOM}\n") == URL
    assert st.find_login_url(f"{BOX_TOP}\n{V} {URL} {V}\n{BOX_BOTTOM}\n\n") == URL


def test_ascii_border_after_a_one_line_ascii_box_is_fail_closed():
    # Documented false positive (docs/DECISIONS.md): "+" is stripped and
    # "----" is a line of token/URL characters, so it looks like a wrapped
    # rest: None, login falls back to --manual.
    assert st.find_token(f"| {LONG_TOKEN} |\n{ASCII_BORDER}\n") is None
    assert st.find_login_url(f"| {URL} |\n{ASCII_BORDER}\n") is None
    assert st.find_token(f"{ASCII_BORDER}\n| {LONG_TOKEN} |\n{ASCII_BORDER}\n") is None
    assert st.find_login_url(f"{ASCII_BORDER}\n| {URL} |\n{ASCII_BORDER}\n") is None


@pytest.mark.parametrize("value,func", [(LONG_TOKEN, st.find_token), (URL, st.find_login_url)])
def test_wider_strip_never_accepts_what_the_narrow_one_refused(value, func):
    # A line of "+" only, or "+" in front of the own prefix, was a wrapped
    # rest before R4-a2e; it still is.
    assert func(f"{value}\n+\n") is None
    assert func(f"{value}\n  ++  \n") is None
    prefix = st.TOKEN_PREFIX if func is st.find_token else "https://"
    assert func(f"{value}\n+{prefix}abc\n") is None


def test_new_frame_layouts_never_raise_or_leak():
    for text in _layouts(T_HEAD, T_REST) + _layouts(URL_HEAD, URL_REST):
        for func in (st.find_token, st.find_login_url):
            try:
                result = func(text)
            except Exception as exc:  # pragma: no cover - must not happen
                assert "LEAKMARK" not in str(exc) and "LEAKMARK" not in repr(exc)
                raise
            assert result is None
            assert "LEAKMARK" not in repr(result)
    for name in dir(st):
        assert "LEAKMARK" not in repr(getattr(st, name))


@pytest.mark.parametrize(
    "unit",
    [
        f"| {TOKEN} |\n| {'a' * 40} |\n",
        f"{ASCII_BORDER}\n| {URL} |\n{ASCII_BORDER}\n",
        f"{TOKEN}{NBSP}\u2590 " * 20 + "\n" + IDEO_SPACE + "b" * 200 + "\n",
        f"\u2192 {URL} \u2190" * 20 + "\n" + "+" * 200 + "\n",
        f"sk-ant-{NBSP}+https://claude.ai/ \u2588\n",
        ("|+" + NBSP) * 100 + "\n",
    ],
)
def test_new_frame_wrap_checks_are_linear(unit):
    text = _pathological(unit)
    assert st.MAX_SCAN_BYTES - 2048 < len(text.encode("utf-8")) <= st.MAX_SCAN_BYTES
    start = time.monotonic()
    st.find_token(text)
    st.find_login_url(text)
    assert time.monotonic() - start < 1.0


def test_token_after_cleaning_escapes():
    raw = _b(f"{ESC}[1mToken:{ESC}[0m {ESC}[32m{TOKEN}{ESC}[0m\r\n")
    assert st.find_token(st.clean_output(raw)) == TOKEN


@pytest.mark.parametrize("text", [None, TOKEN.encode(), 7])
def test_token_non_str_is_none(text):
    assert st.find_token(text) is None


# --------------------------------------------------------------------------
# separators and zero-width characters (R4-a2f): never a joined or cut value
# --------------------------------------------------------------------------

ZERO_WIDTH = ["\u200b", "\u2060", "\ufeff"]
LINE_SEPARATORS = ["\x0b", "\x0c", "\x85", "\u2028", "\u2029"]
SEPARATORS = ["\t"] + LINE_SEPARATORS


@pytest.mark.parametrize("sep", SEPARATORS)
def test_separator_never_joins_a_token_with_the_next_word(sep):
    for follow in ("Done.", "Done", "abc"):
        result = st.find_token(st.clean_output(_b(f"{LONG_TOKEN}{sep}{follow}")))
        assert result in (None, LONG_TOKEN)
    # NEL as UTF-8 bytes, the way a terminal program writes it
    if sep == "\x85":
        assert st.clean_output(_b(LONG_TOKEN) + b"\xc2\x85Done.") == f"{LONG_TOKEN}\nDone."


@pytest.mark.parametrize("sep", LINE_SEPARATORS)
def test_line_separator_ends_the_value_like_a_newline(sep):
    # followed by a sentence with spaces: the whole value is found
    for value, func in ((LONG_TOKEN, st.find_token), (URL, st.find_login_url)):
        text = st.clean_output(_b(f"{value}{sep}Store it safely.\n"))
        assert func(text) == value
        # followed by a one-word line of value characters: the wrap rule says None
        assert func(st.clean_output(_b(f"{value}{sep}Done.\n"))) is None
        assert func(st.clean_output(_b(f"{value}{sep}abc"))) is None


def test_tab_is_a_space_after_cleaning():
    assert st.find_token(st.clean_output(_b(f"{LONG_TOKEN}\tDone."))) == LONG_TOKEN
    assert st.find_login_url(st.clean_output(_b(f"{URL}\tDone."))) == URL
    # a TAB is a gap: TAB then newline then a one-word line is still a wrap
    assert st.find_token(st.clean_output(_b(f"{T_HEAD}\t\n{T_REST}\n"))) is None


@pytest.mark.parametrize("zw", ZERO_WIDTH)
def test_zero_width_before_newline_or_frame_is_a_gap(zw):
    for head, rest, func in (
        (T_HEAD, T_REST, st.find_token),
        (URL_HEAD, URL_REST, st.find_login_url),
    ):
        assert func(f"{head}{zw}\n{rest}\n") is None
        assert func(f"{head} {zw}{NBSP}\n{rest}\n") is None
        assert func(f"{V} {head}{zw}{V}\n{V} {rest} {V}\n") is None
        assert func(f"| {head}{zw}|\n| {rest} |\n") is None
        # continuation line starting with a zero-width character
        assert func(f"{head}\n{zw}{rest}{zw}\n") is None
        # through clean_output too
        assert func(st.clean_output(_b(f"{head}{zw}\r\n{rest}\r\n"))) is None


@pytest.mark.parametrize("zw", ZERO_WIDTH)
def test_zero_width_inside_a_value_never_cuts_it(zw):
    # An invisible split of one token on one line: refused, not cut short.
    assert st.find_token(f"{T_HEAD}{zw}{T_REST}\n") is None
    assert st.find_token(f"{T_HEAD}{zw}{zw}{T_REST}") is None
    # A URL candidate followed by a non-delimiter is ignored, never cut.
    assert st.find_login_url(f"{URL_HEAD}{zw}{URL_REST}\n") is None
    # A zero-width character followed by a sentence keeps the whole value.
    assert st.find_token(f"{LONG_TOKEN}{zw} Store it safely.") == LONG_TOKEN
    assert st.find_token(f"{LONG_TOKEN}{zw}\n\nDone.") == LONG_TOKEN


@pytest.mark.parametrize("gap", [NBSP, IDEO_SPACE, "\u200b", "\ufeff", V, f"{NBSP}{V}", "\u2590"])
def test_wrapped_url_before_a_non_delimiter_refuses_the_result(gap):
    # Reviewer reproducer: URL A wrapped after a gap/frame that is not a
    # delimiter, URL B whole on another line: None (before R4-a2f: B).
    other = "https://claude.com/oauth/authorize?x=1"
    text = f"{URL_HEAD}{gap}\n{URL_REST}\n\nor open {other} here\n"
    assert st.find_login_url(text) is None
    text = f"or open {other} here\n{URL_HEAD}{gap}\n{URL_REST}\n"
    assert st.find_login_url(text) is None


def test_url_followed_by_plain_non_ascii_is_still_only_ignored():
    other = "https://claude.com/oauth/authorize?x=1"
    assert st.find_login_url(f"{URL}é {other}") == other
    assert st.find_login_url(f"{URL}é\n{URL_REST}\n{other} here") == other
    assert st.find_login_url(f"{URL}{NBSP}é {other}") == other


VALUE_ENDS = [" ", "\t", NBSP, IDEO_SPACE, EM_SPACE] + ZERO_WIDTH + SEPARATORS
# R4-a2g: cursor-move/erase escapes and characters that may not end a token
ESCAPE_SEPARATORS = [f"{ESC}E", f"{ESC}D", f"{ESC}M", f"{ESC}7", f"{ESC}8", f"{ESC}(B"]
ESCAPE_SEPARATORS += ["\x9bK", f"{ESC}[2K{ESC}[1A{ESC}[2K{ESC}[G", "\x08", "\x84"]
ESCAPE_SEPARATORS += [f"{ESC}[{final}" for final in "ABCDEFGHfdKJ"]
ESCAPE_SEPARATORS += [f"{ESC}[2;7{final}" for final in "ABCDEFGHfdKJ"]
# R4-a2h: every soft-break escape of R4-a2g, also CSI without a final
# character, a broken ESC and the other C1 controls
BREAK_ESCAPES_ALL = ESCAPE_SEPARATORS + [f"{ESC}[12\x01", f"{ESC}\x01", "\x8d", "\x9b2G", "\x8f"]
ODD_SEPARATORS = ["\u200c", "\u200d", "\u00ad", "\u2061", "\u180e", "\u034f", "é"]
WRAP_GAPS = ["", " ", "\t", NBSP, IDEO_SPACE, EM_SPACE] + ZERO_WIDTH
# R4-a2i: visible non-value characters that may follow a soft break inside a
# value: every FRAME_CHARS class, non-ASCII, soft hyphen, ASCII, U+FFFD
AFTER_BREAK = [V, "\u258c", "\u2192", "|", "+", "é", "\u00ad", "!", ".", "\ufffd"]
WRAP_BREAKS = ["\n", "\r\n", "\r"] + LINE_SEPARATORS
FRAMES = ["", "|", "+", V, "\u2588", "\u258c", "\u2192", "\u21b5"]
INDENTS = ["", " ", "    ", "\t", NBSP, EM_SPACE, IDEO_SPACE] + ZERO_WIDTH
FOLLOWS = [
    "",
    "Done.",
    "Store it safely.",
    "\nStore it safely.",
    "\n\nPaste code here if prompted > ",
    "\nDone.",
    "abc",
    "=",
]


def _random_layout(rng, value):
    """Output around ``value``: whole, or wrapped at a random cut point.

    A whole value always ends at a non-value character (gap, separator,
    zero-width). After a wrapped value only gap and frame characters are
    left on the continuation line, then a line break before any other text
    (the R4-a2d contract: the whole next line must look like the rest).
    """
    pre = rng.choice(["", "Token: ", "Open ", "| ", f"{V} ", "\u2192 ", "\t"])
    follow = rng.choice(FOLLOWS)
    if rng.random() < 0.3:
        body = value
        ends = VALUE_ENDS if rng.random() < 0.6 else ESCAPE_SEPARATORS + ODD_SEPARATORS
        end = rng.choice(ends) + rng.choice(FRAMES)
    else:
        end = rng.choice(WRAP_GAPS) + rng.choice(FRAMES)
        if follow:
            end += rng.choice(WRAP_BREAKS)
        cut = rng.randint(len(value) // 2, len(value) - 1)
        head, rest = value[:cut], value[cut:]
        roll = rng.random()
        if roll < 0.15:
            wrap = rng.choice(ZERO_WIDTH)  # invisible split on one line
        elif roll < 0.3:
            wrap = rng.choice(ESCAPE_SEPARATORS)  # a cursor move/erase (R4-a2g)
        elif roll < 0.4:
            # R4-a2h: a cursor move/erase with random gaps around it, cut
            # anywhere (also right after the prefix or before the last char)
            cut = rng.randint(1, len(value) - 1)
            head, rest = value[:cut], value[cut:]
            wrap = rng.choice(WRAP_GAPS) + rng.choice(BREAK_ESCAPES_ALL) + rng.choice(WRAP_GAPS)
            if rng.random() < 0.5:
                wrap += rng.choice(BREAK_ESCAPES_ALL)
            if rng.random() < 0.5:
                # R4-a2i: any visible character after the escape
                wrap += rng.choice(AFTER_BREAK) + rng.choice(WRAP_GAPS)
        elif roll < 0.5:
            wrap = rng.choice(ODD_SEPARATORS + ZERO_WIDTH) + rng.choice(ODD_SEPARATORS)
        else:
            wrap = rng.choice(WRAP_GAPS) + rng.choice(FRAMES) + rng.choice(WRAP_BREAKS)
            wrap += rng.choice(FRAMES) + rng.choice(INDENTS)
        body = head + wrap + rest
    return pre + body + end + follow


def test_random_layouts_never_give_a_cut_or_joined_value():
    rng = random.Random(2026)  # noqa: S311 - test data, not crypto
    values = [
        (LONG_TOKEN, st.find_token),
        ("sk-ant-oat01-" + "LEAKMARK" + "Zz9-_~." * 9 + "+/=", st.find_token),  # noqa: S105
        (URL, st.find_login_url),
        ("https://claude.com/cai/oauth/authorize?code=true&state=LEAKMARK-0_9", st.find_login_url),
    ]
    found = 0
    for _ in range(3000):
        value, func = rng.choice(values)
        text = _random_layout(rng, value)
        candidates = [st.clean_output(_b(text))]
        # find_* read clean_output text (the runner never passes raw output);
        # raw text is checked too when it holds no line break clean_output maps.
        if not any(ch in text for ch in ["\r", ESC, "\x9b", "\x08", "\x84"] + SEPARATORS):
            candidates.append(text)
        for candidate in candidates:
            result = func(candidate)
            assert result in (None, value), repr(text)
            found += result == value
    # the test is not vacuous: whole values are still found in many layouts
    assert found > 300


@pytest.mark.parametrize(
    "unit",
    [
        f"{TOKEN}\u200b\x0b{'a' * 40}\x85",
        f"{URL}\ufeff\u2028{'a' * 40}\u2029",
        "sk-ant-\u200b" * 40 + "\x0c",
        "https://claude.ai/\u2060\t" * 30 + "\x85",
        f"{TOKEN}\t\x0b\u200b\x0c\u2060\x85\ufeff\u2028\u2029",
        ("\u200b\u2060\ufeff" * 50) + f"{URL}\n",
    ],
)
def test_separators_and_zero_width_are_linear(unit):
    data = _b(_pathological(unit))
    assert st.MAX_SCAN_BYTES - 2048 < len(data) <= st.MAX_SCAN_BYTES
    start = time.monotonic()
    text = st.clean_output(data)
    assert text is not None
    for candidate in (text, data.decode("utf-8")):
        st.find_token(candidate)
        st.find_login_url(candidate)
    assert time.monotonic() - start < 1.0


def test_separator_layouts_never_raise_or_leak():
    texts = []
    for sep in ["\t"] + ZERO_WIDTH:
        texts += [f"{T_HEAD}{sep}\n{T_REST}\n", f"{URL_HEAD}{sep}\n{URL_REST}\n"]
    for sep in LINE_SEPARATORS:
        texts += [f"{T_HEAD}{sep}{T_REST}", f"{URL_HEAD}{sep}{URL_REST}"]
    for zw in ZERO_WIDTH:
        texts += [f"{T_HEAD}{zw}{T_REST}", f"{URL_HEAD}{zw}{URL_REST}"]
    for text in texts:
        for func in (st.find_token, st.find_login_url):
            result = func(st.clean_output(_b(text)))
            assert result is None
            assert "LEAKMARK" not in repr(result)
    for name in dir(st):
        assert "LEAKMARK" not in repr(getattr(st, name))


# --------------------------------------------------------------------------
# cursor-move/erase escapes are line breaks; the token end rule (R4-a2g)
# --------------------------------------------------------------------------

INK_REDRAW = f"{ESC}[2K{ESC}[1A{ESC}[2K{ESC}[G"
CSI_FINALS = "ABCDEFGHfdKJ"
BREAK_ESCAPES = (
    [f"{ESC}E", f"{ESC}D", f"{ESC}M", f"{ESC}7", f"{ESC}8", f"{ESC}(B", "\x9bK", INK_REDRAW]
    + [f"{ESC}[{final}" for final in CSI_FINALS]
    + [f"{ESC}[3{final}" for final in CSI_FINALS]
    + [f"{ESC}[1;2{final}" for final in CSI_FINALS]
    + [f"\x9b2{final}" for final in CSI_FINALS]
    # BS, the C1 forms of ESC D / ESC M, a broken escape, an unended CSI
    + ["\x08", "\x84", "\x8d", f"{ESC}\x01", f"{ESC}[12\x01"]
)
VALUES = [(LONG_TOKEN, T_HEAD, T_REST, st.find_token), (URL, URL_HEAD, URL_REST, st.find_login_url)]


@pytest.mark.parametrize("esc", BREAK_ESCAPES)
def test_escape_after_a_value_is_a_line_break(esc):
    for value, _, _, func in VALUES:
        # (a) escape then a one-word rest: never joined (None: fail closed)
        for follow in ("Done.", "Done", "abc", "=", "-id"):
            text = st.clean_output(_b(f"{value}{esc}{follow}"))
            # R4-a2h: both sides are value characters, so the break is marked
            assert text == f"{value}{M}\n{follow}"
            assert func(text) in (None, value)
        assert func(st.clean_output(_b(f"{value}{esc}Done."))) is None
        # R4-a2h: escape then a sentence starting with a value character may
        # be a cut value: refused (fail closed, was the whole value in R4-a2g)
        assert func(st.clean_output(_b(f"{value}{esc}Store it safely.\n"))) is None
        # a real line break or a non-value character keeps the value whole
        assert func(st.clean_output(_b(f"{value}{esc}\r\nStore it safely.\n"))) == value
        assert func(st.clean_output(_b(f"{value} <{esc}Store it safely.\n"))) == value
        assert func(st.clean_output(_b(f"{value}{esc}\r\n\r\nDone.\n"))) is None
        assert func(st.clean_output(_b(f"Token: {value}{esc}"))) == value


@pytest.mark.parametrize("esc", BREAK_ESCAPES)
def test_escape_inside_a_value_never_cuts_or_joins_it(esc):
    for _, head, rest, func in VALUES:
        for tail in ("", "\n", "\r\n", "\nDone.\n", "\n\nStore it safely.\n", esc):
            text = st.clean_output(_b(f"{head}{esc}{rest}{tail}"))
            # one line break, never more (no blank line between the parts),
            # marked as a possible cut (R4-a2h)
            assert text.startswith(f"{head}{M}\n{rest}")
            assert func(text) is None
        # gap characters and line breaks around the escape are merged too
        for around in (" ", "  \n", "\n\n", f"\t{NBSP}\r\n \n"):
            raw = f"{head}{around}{esc}{around}{rest}\n"
            text = st.clean_output(_b(raw))
            assert text.startswith(f"{head}\n") or text.startswith(f"{head}{M}\n")
            assert func(text) is None


def test_sgr_and_control_strings_still_leave_nothing():
    for value, head, rest, func in VALUES:
        for esc in (f"{ESC}[1;32m", f"{ESC}[0m", f"{ESC}[m", "\x9b1m", f"{ESC}]0;t{chr(7)}"):
            assert st.clean_output(_b(f"{head}{esc}{rest}")) == value
            assert func(st.clean_output(_b(f"{head}{esc}{rest}\n"))) == value
        # an OSC 8 hyperlink keeps its visible text whole
        raw = f"{ESC}]8;;https://evil.example/{ESC}\\{value}{ESC}]8;;{ESC}\\ here\n"
        assert func(st.clean_output(_b(raw))) == value
        raw = f"{ESC}]8;;x{chr(7)}{head}{ESC}]8;;{chr(7)}{ESC}]8;;y{chr(7)}{rest}{ESC}]8;;{chr(7)}"
        assert func(st.clean_output(_b(raw + "\n"))) == value
        # DCS, SOS, PM, APC in the middle of a value leave nothing too
        for opener in ("P", "X", "^", "_"):
            raw = f"{head}{ESC}{opener}x{ESC}\\{rest} done\n"
            assert func(st.clean_output(_b(raw))) == value


def test_redrawn_value_is_found_or_refused_never_cut():
    # An Ink-like repaint: the frame is erased and drawn again.
    frame = f"Token:\n{LONG_TOKEN}\n\nStore it safely.\n"
    raw = frame + (INK_REDRAW * 4) + frame
    assert st.find_token(st.clean_output(_b(raw))) == LONG_TOKEN
    raw = f"Token:\n{T_HEAD}" + INK_REDRAW + f"{T_REST}\n\nStore it safely.\n"
    assert st.find_token(st.clean_output(_b(raw))) is None


# Characters that must never end a token (R4-a2g end rule).
NON_ENDS = ["\u200c", "\u200d", "\u00ad", "\u2061", "\u180e", "\u034f", "é", "Ω", "\ufffd"]
NON_ENDS += ["\x00", "\x07", "\x1b", "\x7f", "\x85", "\x9b", "\x84"]


@pytest.mark.parametrize("ch", NON_ENDS)
def test_token_end_rule_refuses_any_other_character(ch):
    assert st.find_token(f"{T_HEAD}{ch}{T_REST}") is None
    assert st.find_token(f"{T_HEAD}{ch}{T_REST}\n") is None
    assert st.find_token(f"{LONG_TOKEN}{ch} Store it safely.") is None
    assert st.find_token(f"{LONG_TOKEN}{ch}") is None
    for zw in ZERO_WIDTH:
        assert st.find_token(f"{T_HEAD}{zw}{ch}{T_REST}") is None
        assert st.find_token(f"{LONG_TOKEN}{zw}{zw}{ch} done") is None


@pytest.mark.parametrize("zw", ZERO_WIDTH)
def test_token_character_after_zero_width_is_never_an_end(zw):
    # "+" is a frame character and a token character: after a zero-width
    # character it is an invisible split of one token (found by the seeded
    # generator), never an end.
    for ch in "+/=-._~aZ9":
        assert st.find_token(f"{LONG_TOKEN}{zw}{ch} done") is None
        assert st.find_token(f"{T_HEAD}{zw}{ch}{T_REST}\n") is None
    assert not st._TOKEN_ENDS & st._TOKEN_CHARSET


def test_token_end_rule_keeps_the_usual_ends():
    for box in (f"{V} {LONG_TOKEN} {V}", f"{V}{LONG_TOKEN}{V}", f"| {LONG_TOKEN} |"):
        assert st.find_token(f"{box}\n") == LONG_TOKEN
        assert st.find_token(f"{BOX_TOP}\n{box}\n{BOX_BOTTOM}\n") == LONG_TOKEN
    for end in [NBSP, IDEO_SPACE, EM_SPACE, "\u202f", "\u1680"] + ZERO_WIDTH:
        assert st.find_token(f"{LONG_TOKEN}{end} done") == LONG_TOKEN
        assert st.find_token(f"{LONG_TOKEN}{end}\n\nDone.") == LONG_TOKEN
    for end in ['"', "'", ")", ">", ",", ":", ";", "!", "?", "]", "}", "\u2588", "\u2192"]:
        assert st.find_token(f"({LONG_TOKEN}{end} done") == LONG_TOKEN
    for zw in ZERO_WIDTH:
        assert st.find_token(f"{LONG_TOKEN}{zw}{V} done") == LONG_TOKEN
        assert st.find_token(f"{LONG_TOKEN}{zw}{zw}{NBSP}done") == LONG_TOKEN
        assert st.find_token(f"{LONG_TOKEN}{zw}") == LONG_TOKEN
    assert st.find_token(f"{LONG_TOKEN}\r\n") == LONG_TOKEN


def test_split_helpers_are_gone():
    assert not hasattr(st, "_split_by_zero_width")
    assert not hasattr(st, "_TOKEN_CHAR_RE")


@pytest.mark.parametrize(
    "unit",
    [
        f"{ESC}[2K",
        "\x9bK",
        f"{ESC}E",
        f"{ESC}(B",
        INK_REDRAW,
        f"a {ESC}[K",
        f"{ESC}[K  \n",
        " " * 200 + f"{ESC}[K",
        "\n" * 200 + f"{ESC}[K",
        f"{TOKEN}{ESC}[K{'a' * 40}\n",
        f"{URL}\x9bK{'a' * 40}\n",
        TOKEN + "\u200b" * 200 + "\n",
        TOKEN + "\u200b" * 50 + "\u200c",
    ],
)
def test_escape_breaks_and_end_rule_are_linear(unit):
    data = _b(_pathological(unit))
    assert st.MAX_SCAN_BYTES - 2048 < len(data) <= st.MAX_SCAN_BYTES
    start = time.monotonic()
    text = st.clean_output(data)
    assert text is not None
    for candidate in (text, data.decode("utf-8")):
        st.find_token(candidate)
        st.find_login_url(candidate)
    assert time.monotonic() - start < 1.0


# --------------------------------------------------------------------------
# R4-a2h: a soft break between two value characters never cuts the value
# --------------------------------------------------------------------------

# R4-a2g soft-break escapes (BREAK_ESCAPES holds CSI K/A/B/C/D/G/H/J, a CSI
# without a final, ESC E/D/M/7, nF ESC ( B, a broken ESC, 0x9B, BS, C1)
SPLIT_ESCAPES = BREAK_ESCAPES + [f"{ESC}[K", "\x8f", "\x9a", f"{ESC}[", f"{ESC}(", INK_REDRAW]


def _cuts(value, prefix):
    return sorted({1, len(prefix), len(prefix) + 1, len(value) // 2, len(value) - 1})


@pytest.mark.parametrize("esc", SPLIT_ESCAPES)
def test_escape_cutting_a_token_gives_none(esc):
    for k in _cuts(LONG_TOKEN, st.TOKEN_PREFIX):
        head, rest = LONG_TOKEN[:k], LONG_TOKEN[k:]
        for raw in (
            f"{head}{esc}{rest} ok",
            f"{head}  {esc} {rest} ok",
            f"{head}{esc}{rest} ok\n",
            f"Token: {head}{INK_REDRAW}{esc}{rest} ok\n\nStore it safely.\n",
        ):
            text = st.clean_output(_b(raw))
            assert st.find_token(text) is None, (k, raw)
            assert "LEAKMARK" not in repr(st.find_token(text))


@pytest.mark.parametrize("esc", SPLIT_ESCAPES)
def test_escape_cutting_a_url_gives_none(esc):
    for k in _cuts(URL, "https://"):
        head, rest = URL[:k], URL[k:]
        for raw in (
            f"{head}{esc}{rest} ok",
            f"{head}  {esc} {rest} ok",
            f"Open {head}{INK_REDRAW}{esc}{rest} ok\n",
        ):
            assert st.find_login_url(st.clean_output(_b(raw))) is None, (k, raw)


def test_split_mark_rules():
    erase = f"{ESC}[K"
    # gap around the soft break is ignored: refused (accepted false positive)
    assert st.find_token(st.clean_output(_b(f"{LONG_TOKEN} {erase}Done."))) is None
    assert st.find_login_url(st.clean_output(_b(f"{URL} {erase}Done."))) is None
    # a real line break after the escape: the token is whole
    raw = f"{LONG_TOKEN}{erase}\r\nStore this token securely."
    assert st.find_token(st.clean_output(_b(raw))) == LONG_TOKEN
    raw = f"{LONG_TOKEN}\r\n{erase}Store this token securely."
    assert st.find_token(st.clean_output(_b(raw))) == LONG_TOKEN
    # a non-value ASCII character before the escape: the token is whole
    assert st.find_token(st.clean_output(_b(f"{LONG_TOKEN} <{erase}Done."))) == LONG_TOKEN
    assert st.find_login_url(st.clean_output(_b(f"{URL} <{erase}Done."))) == URL
    # R4-a2i: a non-value character after the escape is marked too
    assert st.clean_output(_b(f"a{erase}{V}b")) == f"a{st.SPLIT_MARK}\n{V}b"
    assert st.clean_output(_b(f"a{erase} <b")) == f"a{st.SPLIT_MARK}\n <b"
    # a non-value character before the escape: no mark
    assert st.clean_output(_b(f"<{erase}b")) == "<\nb"
    # SGR and control strings are not characters: still marked
    raw = f"a{ESC}[1m{erase}{ESC}]0;t{chr(7)}{ESC}[0m b"
    assert st.clean_output(_b(raw)) == f"a{st.SPLIT_MARK}\n b"
    # the mark is a fixed character, never a token end or URL delimiter
    assert st.SPLIT_MARK == "\ufffd"
    assert st.SPLIT_MARK not in st._TOKEN_ENDS
    assert st.SPLIT_MARK not in st._URL_DELIMITERS


def test_regressions_kept_by_the_split_mark():
    raw = f"{LONG_TOKEN}\r\nStore this token securely.\r\n"
    assert st.find_token(st.clean_output(_b(raw))) == LONG_TOKEN
    # SGR colour in the middle of a token keeps it whole
    raw = f"{T_HEAD}{ESC}[1;32m{T_REST}{ESC}[0m\r\nStore it safely.\r\n"
    assert st.find_token(st.clean_output(_b(raw))) == LONG_TOKEN
    # a token in a one-line box
    for box in (f"{V} {LONG_TOKEN} {V}", f"| {LONG_TOKEN} |"):
        raw = f"{BOX_TOP}\r\n{box}\r\n{BOX_BOTTOM}\r\n"
        assert st.find_token(st.clean_output(_b(raw))) == LONG_TOKEN
    # an Ink repaint on its own lines keeps the token whole
    frame = f"Token:\n{LONG_TOKEN}\n\nStore it safely.\n"
    assert st.find_token(st.clean_output(_b(frame + INK_REDRAW * 3 + frame))) == LONG_TOKEN


def test_random_split_by_escape_is_none_or_whole():
    rng = random.Random(4242)  # noqa: S311 - test data, not crypto
    values = [(LONG_TOKEN, st.find_token), (URL, st.find_login_url)]
    texts = ["", " ok", " Done.", "\nStore it safely.\n", "\r\nDone.", " <x", "abc"]
    for _ in range(2000):
        value, func = rng.choice(values)
        k = rng.randint(1, len(value) - 1)
        esc = "".join(rng.choice(SPLIT_ESCAPES) for _ in range(rng.randint(1, 3)))
        gap_a, gap_b = rng.choice(WRAP_GAPS), rng.choice(WRAP_GAPS)
        if rng.random() < 0.5:
            # R4-a2i: a non-value character after the escape
            gap_b += rng.choice(AFTER_BREAK) + rng.choice(WRAP_GAPS)
        raw = value[:k] + gap_a + esc + gap_b + value[k:] + rng.choice(texts) + rng.choice(texts)
        result = func(st.clean_output(_b(raw)))
        assert result is None, repr(raw)


@pytest.mark.parametrize("unit", [f"a{ESC}[K", f"a {ESC}[K b", f"a{ESC}[K{ESC}[K", "a\x08"])
def test_split_mark_is_linear(unit):
    data = _b(_pathological(unit))
    start = time.monotonic()
    text = st.clean_output(data)
    assert text is not None and st.SPLIT_MARK in text
    st.find_token(text)
    st.find_login_url(text)
    assert time.monotonic() - start < 1.0


# --------------------------------------------------------------------------
# R4-a2i: any visible character after a soft break inside a value
# --------------------------------------------------------------------------

# the soft-break escapes of R4-a2g/R4-a2h: CSI non-SGR K/A/G/H, ESC E/D/M,
# nF ESC ( B, 0x9B, BS, C1
A2I_ESCAPES = [f"{ESC}[{final}" for final in "KAGH"]
A2I_ESCAPES += [f"{ESC}E", f"{ESC}D", f"{ESC}M", f"{ESC}(B", "\x9bK", "\x08", "\x84", "\x8f"]


@pytest.mark.parametrize("esc", A2I_ESCAPES)
@pytest.mark.parametrize("sep", AFTER_BREAK)
def test_any_character_after_a_break_inside_a_token_gives_none(esc, sep):
    for k in _cuts(LONG_TOKEN, st.TOKEN_PREFIX):
        head, rest = LONG_TOKEN[:k], LONG_TOKEN[k:]
        for raw in (
            f"{head}{esc}{sep}{rest} ok",
            f"{head}{esc} {sep} {rest} ok\n",
            f"{head} {esc}{sep}{rest}\r\nStore it safely.\r\n",
            f"Token: {head}{esc}{sep}\r\n",
        ):
            text = st.clean_output(_b(raw))
            result = st.find_token(text)
            assert result is None, (k, raw)
            assert "LEAKMARK" not in repr(result)


@pytest.mark.parametrize("esc", A2I_ESCAPES)
@pytest.mark.parametrize("sep", AFTER_BREAK)
def test_any_character_after_a_break_inside_a_url_gives_none(esc, sep):
    for k in _cuts(URL, "https://"):
        head, rest = URL[:k], URL[k:]
        for raw in (
            f"{head}{esc}{sep}{rest} ok",
            f"Open {head}{esc} {sep} {rest} ok\n",
            f"Open {head}{esc}{sep}\r\n",
        ):
            assert st.find_login_url(st.clean_output(_b(raw))) is None, (k, raw)


def test_a2i_mark_rules():
    erase = f"{ESC}[K"
    # the mark is written for any visible character after the break
    for sep in AFTER_BREAK:
        assert st.clean_output(_b(f"a{erase}{sep}")) == f"a{M}\n{sep}"
        assert st.clean_output(_b(f"a {erase}\t{sep}")) == f"a{M}\n {sep}"
    # a real line break or the end of the text after the break: no mark
    for brk in ("\n", "\r\n", "\r", "\x0b", "\x0c", "\x85", "\u2028", "\u2029"):
        assert st.clean_output(_b(f"a{erase}{brk}{V}")) == f"a\n{V}"
    assert st.clean_output(_b(f"a{erase}")) == "a\n"
    assert M not in st.clean_output(_b(f"a{erase}  "))
    # nothing to cut before the break (not a value character): no mark
    for before in ("<", V, "é", " <"):
        assert M not in st.clean_output(_b(f"{before}{erase}{V}b"))
    # invalid UTF-8 after the break decodes as U+FFFD: marked too
    assert st.clean_output(b"a\x1b[K\xffb") == f"a{M}\n{M}b"


def test_a2i_kept_layouts():
    erase = f"{ESC}[K"
    for value, func in ((LONG_TOKEN, st.find_token), (URL, st.find_login_url)):
        # whole value, escape, real line break, then a sentence
        for raw in (
            f"{value}{erase}\r\nStore it safely.\r\n",
            f"{value}{erase}\n\nStore it safely.\n",
            f"{value}{erase}",
            f"Token: {value} {erase}\r\nStore it safely.\r\n",
        ):
            assert func(st.clean_output(_b(raw))) == value, raw
        # a non-value character before the escape keeps the value whole
        assert func(st.clean_output(_b(f"{value} <{erase}{V} Done."))) == value
        # a whole value in a one-line box, no escape
        for box in (f"{V} {value} {V}", f"| {value} |"):
            raw = f"{BOX_TOP}\r\n{box}\r\n{BOX_BOTTOM}\r\n"
            assert func(st.clean_output(_b(raw))) == value


# Deliberate false positives of R4-a2i (recorded in docs/DECISIONS.md): a
# whole value, a soft break, then a visible non-value character before a
# real line break. Accepted (whole value) up to R4-a2h, refused now: the
# operator falls back to ``--manual``.
A2I_FALSE_POSITIVES = [
    "{v}\x1b[K\u2502",
    "{v}\x1b[K \u2502 Done.",
    "{v}\x1b[K\u258c",
    "{v}\x1b[K\u2192 next",
    "{v}\x1b[K| x",
    "{v}\x1b[K+",
    "{v}\x1b[Ké",
    "{v}\x1b[K!",
    "{v}\x1b[K.",
    "{v}\x1b[K<",
    "{v}\x08\u2502",
    "{v}\x1bE\u2502\r\n",
]


@pytest.mark.parametrize("template", A2I_FALSE_POSITIVES)
def test_a2i_deliberate_false_positives(template):
    for value, func in ((LONG_TOKEN, st.find_token), (URL, st.find_login_url)):
        raw = template.format(v=value)
        assert func(st.clean_output(_b(raw))) is None, raw


@pytest.mark.parametrize("unit", [f"a{ESC}[K{V}", f"a {ESC}[K é ", f"a{ESC}[K{ESC}[K!", "a\x08+"])
def test_a2i_mark_is_linear(unit):
    data = _b(_pathological(unit))
    start = time.monotonic()
    text = st.clean_output(data)
    assert text is not None and M in text
    st.find_token(text)
    st.find_login_url(text)
    assert time.monotonic() - start < 1.0


# --------------------------------------------------------------------------
# never raises, never leaks
# --------------------------------------------------------------------------


def test_fuzz_never_raises_and_never_leaks_in_repr():
    rng = random.Random(7)  # noqa: S311 - test data, not crypto
    pieces = [TOKEN, URL, ESC, "[", "]", "\x07", "\\", "\r", "\n", " ", "https://", "sk-ant-"]
    pieces += ["\x9b", "\x9d", "\xff", "@", ":", "claude.ai", "=", "LEAKMARK", "é"]
    # R4-a2f separators and zero-width characters
    pieces += ["\t", "\x0b", "\x0c", "\x85", "\u2028", "\u2029", "\u200b", "\u2060", "\ufeff"]
    # R4-a2g escapes and characters that may not end a token
    pieces += [f"{ESC}E", f"{ESC}[2K", f"{ESC}[1A", f"{ESC}[G", f"{ESC}(B", "\x9bK", "\x08"]
    pieces += ["\u200c", "\u200d", "\u00ad", "\u034f", f"{ESC}[1;32m", f"{ESC}]8;;x{chr(7)}"]
    # R4-a2h: soft breaks between value characters (SPLIT_MARK)
    pieces += [f"{ESC}[K", f" {ESC}[K ", "\ufffd", TOKEN[:20], TOKEN[20:], URL[:15], URL[15:]]
    # R4-a2i: non-value characters after a soft break
    pieces += ["\u2502", "\u258c", "\u2192", "|", "+", "!", ".", "\u00ad"]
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
        "unicodedata",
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


# --------------------------------------------------------------------------
# R5-1b: virtual screen, find_screen_token, stream_agrees
# --------------------------------------------------------------------------

SCREEN_TOKEN = "sk-ant-oat01-" + "Ab3_" * 22 + "xyzAA"  # noqa: S105 - fake value
OTHER_TOKEN = "sk-ant-oat01-" + "Zz9-" * 22 + "qrsAA"  # noqa: S105 - fake value
E = "\x1b"


def _screen(text):
    return st.screen_text(text.encode("utf-8"))


def _accepted(raw):
    """The runner's rule: screen token that the raw stream agrees with."""
    data = raw.encode("utf-8")
    token = st.find_screen_token(st.screen_text(data))
    if token is None:
        return None
    return token if st.stream_agrees(st.clean_output(data), token) else None


def test_render_screen_cursor_moves_instead_of_spaces():
    raw = "✘" + E + "[4GOAuth error: That code" + E + "[27Gwasn't" + E + "[34Gaccepted.\r\n"
    assert st.render_screen(raw.encode()) == "✘  OAuth error: That code wasn't accepted.\n"


def test_render_screen_overwrite_and_erase():
    raw = "abcdef\r" + "XY" + E + "[K\r\n" + "123" + E + "[1A" + E + "[2G" + "z"
    assert st.render_screen(raw.encode()).split("\n")[0] == "Xz"


@pytest.mark.parametrize(
    "raw",
    [
        "Your OAuth token:\r\n\r\n" + SCREEN_TOKEN + "\r\n\r\nStore this token securely.\r\n",
        "Your" + E + "[6GOAuth" + E + "[12Gtoken:\r\n" + E + "[3G" + SCREEN_TOKEN + "\r\n",
        "Token: " + SCREEN_TOKEN + "\r\n",  # after a label on the same row
        "│ " + SCREEN_TOKEN + " │\r\n",  # inside a box
        "中文 " + SCREEN_TOKEN + "\r\n",  # after wide characters
        # Diff-written row: part of the token was already on the screen.
        SCREEN_TOKEN[:10] + "\r\n" + E + "[1A" + E + "[11G" + SCREEN_TOKEN[10:] + "\r\n",
    ],
)
def test_screen_token_accepted(raw):
    assert _accepted(raw) == SCREEN_TOKEN


@pytest.mark.parametrize(
    "raw",
    [
        SCREEN_TOKEN + " done\r\n",  # a word after the token on its row
        SCREEN_TOKEN[:50] + "\r\n" + SCREEN_TOKEN[50:] + "\r\n",  # cut across rows
        SCREEN_TOKEN + " " + OTHER_TOKEN + "\r\n",  # two on one row
        SCREEN_TOKEN + "\r\n" + OTHER_TOKEN + "\r\n",  # two on separate rows
        # Tail of the token overwritten on the screen.
        SCREEN_TOKEN + "\r" + E + "[60G" + "QQQQ" + "\r\n",
        # A different token printed, then erased from the screen.
        OTHER_TOKEN + "\r" + E + "[2K" + SCREEN_TOKEN + "\r\n",
        # A frame character inside the token.
        SCREEN_TOKEN[:30] + E + "[K │ " + SCREEN_TOKEN[30:] + " ok\r\n",
    ],
)
def test_screen_token_refused(raw):
    assert _accepted(raw) is None


def test_stream_agrees_rules():
    assert st.stream_agrees("x " + SCREEN_TOKEN[:12] + "\n" + SCREEN_TOKEN, SCREEN_TOKEN)
    assert not st.stream_agrees(OTHER_TOKEN, SCREEN_TOKEN)
    assert not st.stream_agrees(None, SCREEN_TOKEN)
    assert not st.stream_agrees("x", None)


@pytest.mark.parametrize(
    "args",
    [
        ("text",),
        (b"x" * (st.MAX_SCAN_BYTES + 1),),
        (b"x", 0, 1000),
        (b"x", 50, 1),
        (b"x", 50.0, 1000),
        ((E + "[30000B").encode(),),
        (("\n" * (st.MAX_SCREEN_ROWS + 1)).encode(),),
    ],
)
def test_render_screen_bounds_fail_closed(args):
    assert st.render_screen(*args) is None


def test_render_screen_huge_parameters_clamp():
    raw = (E + "[" + "9" * 60 + "C" + "Z" + E + "[" + "9" * 60 + "A" + "Y").encode()
    text = st.render_screen(raw, 50, 1000)
    assert text is not None and text.rstrip().endswith("Y")
    assert len(text.split("\n")[0]) <= 1000


def test_render_screen_insert_delete_bounded():
    raw = ("abc" + E + "[1G" + E + "[99999@" + "x" + E + "[99999P").encode()
    assert st.render_screen(raw, 50, 1000) == "x"
