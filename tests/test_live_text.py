"""Tests for the redacted live text buffer (``agent/live_text.py``).

Pure in-memory tests. Every secret below is fake; hosts use reserved
``.invalid`` names.
"""

import random
import time
from pathlib import Path
from typing import List, Sequence, Tuple

import pytest

from ostack_agent import agent_app
from ostack_agent.agent import live_text
from ostack_agent.agent.live_text import (
    EAGER_TAIL_CHARS,
    FINISHED,
    MAX_LIVE_CHARS,
    NOT_TEXT,
    SCRUBBED,
    SECRETS_NOT_TEXT,
    TRUNCATED_LINE,
    LiveText,
)
from ostack_agent.agent.transcript import clean_text
from ostack_agent.redact import redact_text
from tests.test_agent_cli import _imported_modules

FAKE_KEY = "sk-live-FAKEKEY-0123456789abcdef"
FAKE_URL = "https://llm.example.invalid/v1"
SECRETS: Tuple[str, ...] = (FAKE_KEY, FAKE_URL)

# Values that must never appear in a returned line.
LEAK_VALUES = (
    FAKE_KEY,
    FAKE_URL,
    "FAKEKEY",
    "llm.example.invalid",
    "MIIEfakePEMbody1",
    "fakePEMbody2",
    "b3BlbnNzaFAKEbody",
    "openFakeBody2",
    "hunter2-fake-yaml",
    "second-fake-line",
    "fake-token-value",
    "FakePass123",
    "fakeApiKey999",
    "fakeBearerToken123",
    "fakeXauth456",
    "FakeTablePw",
    "fakeEnvSecret",
    "fakeRabbitPw",
    "fakeGuestPw",
)

CORPUS: Tuple[str, ...] = (
    # plain multi-line text with blank lines inside and at the end
    "Server web-1 is ACTIVE.\n\nHypervisor: compute-0\n  - item one\n\tTabbed\n\n",
    # leading/trailing blank and whitespace-only lines
    "\n\n  \nfirst\n\n\nlast\n  \n\n",
    "\n\nonly\n",
    "no newline at all",
    "",
    "\n\n",
    "   \n\t\n",
    # PEM private key with and without END
    "Key follows:\n-----BEGIN RSA PRIVATE KEY-----\nMIIEfakePEMbody1\nfakePEMbody2\n"
    "-----END RSA PRIVATE KEY-----\nafter the key\n",
    "before\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaFAKEbody\nopenFakeBody2\n",
    "inline -----BEGIN PRIVATE KEY-----MIIEfakePEMbody1-----END PRIVATE KEY----- done\nnext\n",
    # sensitive YAML block scalars
    "config:\n  password: |\n    hunter2-fake-yaml\n    second-fake-line\n\n"
    "  user: admin\nnext: 1\n",
    "token: >-\n  fake-token-value\nend\n",
    "secret: |\n  hunter2-fake-yaml\n",
    # inline key/value, headers, table, env pairs, URL credentials
    "Set password=FakePass123 and api_key: fakeApiKey999 now\nok\n",
    "Authorization: Bearer fakeBearerToken123\nX-Auth-Token: fakeXauth456\ndone\n",
    "+----------+-------------+\n| password | FakeTablePw |\n| user     | admin       |\n",
    "env:\n- name: OS_PASSWORD\n  value: fakeEnvSecret\n- name: X\n  value: y\n",
    "transport_url=rabbit://user:fakeRabbitPw@host.example.invalid:5672/\n"
    "see rabbit://guest:fakeGuestPw@rabbit.example.invalid/ now\n",
    # the configured key value and base_url
    f"key is {FAKE_KEY} at {FAKE_URL}/chat\n{FAKE_KEY}\nend {FAKE_URL}",
    # ANSI / CSI / OSC / C1 escapes, also with line breaks inside
    "\x1b[31mred\x1b[0m text\n\x9b1mbold\x9b0m\n\x1b]0;title\x07after osc\nplain\n",
    "\x1b]2;multi\nline\ntitle\x07visible\nnext\n",
    "\x90dcs data\nmore\x9cshown\n\x9dosc\x07x\n\x1b(Bcharset\n",
    "start \x1b]8;;\nunterminated osc\nstill hidden\n",
    # CRLF and Unicode line/paragraph separators
    "one\r\ntwo\r\n\r\nthree\r\nfour",
    "a\u2028b\u2029c\nd\u2028",
    "bell\x07 and zero\u200bwidth\n\u202ebidi\n",
)


def _expected(text: str, secrets: Sequence[str] = SECRETS) -> List[str]:
    printed = agent_app._scrub(agent_app._answer_text(agent_app._scrub(text, secrets)), secrets)
    return printed.split("\n") if printed else []


def _assert_no_leak(lines: Sequence[str]) -> None:
    for line in lines:
        for value in LEAK_VALUES:
            assert value not in line, (value, line)


def _run(chunks: Sequence[str], secrets: Sequence[str] = SECRETS) -> Tuple[List[str], LiveText]:
    buffer = LiveText(secrets)
    shown: List[str] = []
    for chunk in chunks:
        new = buffer.feed(chunk)
        assert isinstance(new, list)
        shown.extend(new)
        _assert_no_leak(shown)  # after every feed, not only at the end
    shown.extend(buffer.finish())
    _assert_no_leak(shown)
    return shown, buffer


def _random_chunks(text: str, rng: random.Random, largest: int) -> List[str]:
    chunks = []
    pos = 0
    while pos < len(text):
        size = rng.randint(1, largest)
        chunks.append(text[pos : pos + size])
        pos += size
    return chunks


def test_corpus_has_no_leak_in_expected_output() -> None:
    # The reference itself redacts every fake value (otherwise the no-leak
    # checks below would test nothing).
    for text in CORPUS:
        _assert_no_leak(_expected(text))


@pytest.mark.parametrize("text", CORPUS)
def test_every_single_split_point_matches_printed_answer(text: str) -> None:
    expected = _expected(text)
    for cut in range(len(text) + 1):
        shown, buffer = _run([text[:cut], text[cut:]])
        assert shown == expected, cut
        assert not buffer.diverged, cut


@pytest.mark.parametrize("text", CORPUS)
def test_one_character_deltas_match_printed_answer(text: str) -> None:
    shown, buffer = _run(list(text))
    assert shown == _expected(text)
    assert not buffer.diverged


@pytest.mark.parametrize("seed", range(12))
def test_seeded_random_splits_match_printed_answer(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - reproducible splits, not crypto
    for text in CORPUS:
        for largest in (1, 3, 8):
            shown, buffer = _run(_random_chunks(text, rng, largest))
            assert shown == _expected(text)
            assert not buffer.diverged


@pytest.mark.parametrize("seed", range(4))
def test_seeded_random_splits_of_the_whole_corpus(seed: int) -> None:
    rng = random.Random(1000 + seed)  # noqa: S311 - reproducible splits, not crypto
    texts = list(CORPUS)
    rng.shuffle(texts)
    text = "\n".join(texts * 3)
    shown, buffer = _run(_random_chunks(text, rng, 1 + seed * 5))
    assert shown == _expected(text)
    assert not buffer.diverged


def test_lines_are_released_while_text_arrives() -> None:
    buffer = LiveText()
    assert buffer.feed("first line\nsecond") == ["first line"]
    assert buffer.feed(" part\n") == ["second part"]
    assert buffer.feed("third") == []
    assert buffer.finish() == ["third"]


def test_line_breaks_are_counted_after_cleaning() -> None:
    buffer = LiveText()
    assert buffer.feed("a\r") == []
    assert buffer.feed("\nb\u2028c\u2029d\n") == ["a", "b", "c", "d"]
    assert buffer.feed("\x1b]2;title\nhidden") == []
    assert buffer.feed("\x07shown\n") == ["shown"]
    assert buffer.finish() == []


def test_leading_and_trailing_blank_lines_are_held() -> None:
    buffer = LiveText()
    assert buffer.feed("\n\n  \n") == []
    assert buffer.feed("x\n\n\n") == ["  ", "x"]
    assert buffer.feed("  \n\n") == []
    assert buffer.feed("y") == []
    assert buffer.feed("\n") == ["", "", "  ", "", "y"]
    assert buffer.finish() == []


def test_blank_answer_gives_no_lines() -> None:
    buffer = LiveText()
    assert buffer.feed("  \n\t\n\n") == []
    assert buffer.finish() == []


def test_open_pem_block_is_held_until_end_line() -> None:
    buffer = LiveText()
    assert buffer.feed("intro\n") == ["intro"]
    assert buffer.feed("text -----BEGIN RSA PRIVATE KEY-----\n") == []
    assert buffer.feed("MIIEfakePEMbody1\n") == []
    assert buffer.feed("fakePEMbody2\n") == []
    assert buffer.feed("-----END RSA PRIVATE KEY-----") == []
    assert buffer.feed(" tail\n") == ["text *** tail"]
    assert buffer.feed("after\n") == ["after"]
    assert buffer.finish() == []


def test_pem_block_without_end_is_held_until_finish() -> None:
    buffer = LiveText()
    assert buffer.feed("intro\n-----BEGIN EC PRIVATE KEY-----\n") == ["intro"]
    for _ in range(50):
        assert buffer.feed("b3BlbnNzaFAKEbody\n") == []
    assert buffer.finish() == ["***"]


def test_hold_cut_finds_open_blocks() -> None:
    hold = live_text._hold_cut
    assert hold("plain\ntext\n") is None
    assert hold("a\nx -----BEGIN RSA PRIVATE KEY-----\nbody\n") == "a\n"
    closed = "a\n-----BEGIN RSA PRIVATE KEY-----\nb\n-----END RSA PRIVATE KEY-----\nc\n"
    assert hold(closed) is None
    assert hold("a\npassword: |\n  v\n") == "a\n"
    assert hold("a\n  token: >-\n    v\n  x") == "a\n"  # closing line not complete
    assert hold("a\n  token: >-\n    v\n  x\n") is None
    assert hold("a\npassword: |\n  v\n\n") == "a\n"


def test_sensitive_yaml_block_is_held_until_an_unindented_line() -> None:
    buffer = LiveText()
    assert buffer.feed("intro\n") == ["intro"]
    assert buffer.feed("password: |\n") == []
    assert buffer.feed("  hunter2-fake-yaml\n") == []
    assert buffer.feed("\n") == []
    assert buffer.feed("  second-fake-line\n") == []
    assert buffer.feed("next") == []
    assert buffer.feed(": 1\n") == ["password: ***", "next: 1"]
    assert buffer.finish() == []


def test_nested_yaml_block_ends_at_header_indentation() -> None:
    buffer = LiveText()
    assert buffer.feed("cfg:\n  token: >-\n") == ["cfg:"]
    assert buffer.feed("      fake-token-value\n") == []
    assert buffer.feed("  user: admin\n") == ["  token: ***", "  user: admin"]
    assert buffer.finish() == []


def test_secret_split_between_deltas_is_never_shown() -> None:
    half = len(FAKE_KEY) // 2
    buffer = LiveText(SECRETS)
    assert buffer.feed("key " + FAKE_KEY[:half]) == []
    assert buffer.feed(FAKE_KEY[half:] + " end\nnext\n") == [f"key {SCRUBBED} end", "next"]
    assert buffer.finish() == []


@pytest.mark.parametrize("before", range(9))
def test_env_pair_split_by_the_moving_split_point(before: int) -> None:
    # The name line is the last returned line when the split point moves;
    # its value arrives later and must still be redacted.
    head = "".join(f"line {i}\n" for i in range(before))
    buffer = LiveText()
    shown = buffer.feed(head + "- name: OS_PASSWORD\n")
    shown += buffer.feed("  value: fakeEnvSecret\n")
    shown += buffer.feed("done\n")
    _assert_no_leak(shown)
    shown += buffer.finish()
    assert shown == _expected(head + "- name: OS_PASSWORD\n  value: fakeEnvSecret\ndone\n")
    assert "  value: ***" in shown


def test_clean_cut_refuses_a_line_break_inside_an_escape_string() -> None:
    buffer = LiveText()
    assert buffer._clean_cut("a\nb\n")
    assert buffer._clean_cut("a\x1b[31mb\x1b[0m\n")
    assert buffer._clean_cut("a\x1b]0;t\x07b\r\n")
    assert not buffer._clean_cut("a\n\x1b]0;title\n")
    assert not buffer._clean_cut("a\n\x90dcs\n")


def test_secret_with_line_break_disables_live_lines() -> None:
    secret = "fake-multi\nline-secret"  # noqa: S105 - fake value for tests
    buffer = LiveText([secret])
    assert buffer.feed("a\nfake-multi\n") == []
    assert buffer.feed("line-secret\nb\n") == []
    assert buffer.finish() == ["a", SCRUBBED, "b"]
    assert not buffer.diverged


def test_empty_secrets_are_ignored() -> None:
    shown, _ = _run(["a\nb\n"], secrets=("",))
    assert shown == ["a", "b"]


def test_diverged_redaction_stops_release(monkeypatch: pytest.MonkeyPatch) -> None:
    real = redact_text
    buffer = LiveText()
    assert buffer.feed("alpha\nbeta\n") == ["alpha", "beta"]
    assert not buffer.diverged

    def changed(text: str) -> str:
        # "beta" is the last returned line, so it is always re-checked.
        return real(text).replace("beta", "BETA")

    monkeypatch.setattr(live_text, "redact_text", changed)
    assert buffer.feed("gamma\n") == []
    assert buffer.diverged
    assert buffer.feed("delta\nepsilon\n") == []
    final = changed(clean_text("alpha\nbeta\ngamma\ndelta\nepsilon\nzeta")).split("\n")
    assert buffer.feed("zeta") == []
    # Only the lines of the final redaction after the two already returned.
    assert buffer.finish() == final[2:]
    assert buffer.diverged


def test_divergence_found_at_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    real = redact_text
    buffer = LiveText()
    assert buffer.feed("alpha\nbeta\ngamma") == ["alpha", "beta"]
    monkeypatch.setattr(live_text, "redact_text", lambda text: "new\n" + real(text))
    assert buffer.finish() == ["beta", "gamma"]
    assert buffer.diverged


def test_diverged_is_read_only() -> None:
    buffer = LiveText()
    with pytest.raises(AttributeError):
        buffer.diverged = True  # type: ignore[misc]


def test_truncation_drops_later_deltas_and_adds_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_text, "MAX_LIVE_CHARS", 20)
    buffer = LiveText()
    assert buffer.feed("0123456789\n") == ["0123456789"]
    assert buffer.feed("abcdefgh\n") == ["abcdefgh"]  # 20 characters: still fits
    assert buffer.feed("x") == []
    assert buffer.feed("\n") == []  # dropped too, even though it would fit
    assert buffer.finish() == [TRUNCATED_LINE]


def test_truncation_keeps_the_last_incomplete_line(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_text, "MAX_LIVE_CHARS", 12)
    buffer = LiveText()
    assert buffer.feed("line\npart") == ["line"]
    assert buffer.feed("this delta is too long\n") == []
    assert buffer.finish() == ["part", TRUNCATED_LINE]


def test_truncation_scrubs_a_cut_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_text, "MAX_LIVE_CHARS", 30)
    buffer = LiveText(SECRETS)
    assert buffer.feed("ok\n") == ["ok"]
    assert buffer.feed("value " + FAKE_KEY[:12]) == []
    assert buffer.feed(FAKE_KEY[12:]) == []
    rest = buffer.finish()
    assert rest == ["value " + SCRUBBED, TRUNCATED_LINE]
    assert FAKE_KEY[:12] not in "".join(rest)


def test_default_limit_is_one_million_characters() -> None:
    assert MAX_LIVE_CHARS == 1_000_000
    buffer = LiveText()
    assert buffer.feed("x" * (MAX_LIVE_CHARS - 2) + "\n") == ["x" * (MAX_LIVE_CHARS - 2)]
    assert buffer.feed("y") == []
    assert buffer.feed("zz") == []
    assert buffer.finish() == ["y", TRUNCATED_LINE]


def test_feed_rejects_non_text() -> None:
    buffer = LiveText()
    for bad in (None, b"bytes", 1, ["x"]):
        with pytest.raises(TypeError, match=NOT_TEXT):
            buffer.feed(bad)  # type: ignore[arg-type]


def test_secrets_must_be_strings() -> None:
    with pytest.raises(TypeError, match=SECRETS_NOT_TEXT):
        LiveText("not-a-list")
    with pytest.raises(TypeError, match=SECRETS_NOT_TEXT):
        LiveText([b"bytes"])  # type: ignore[list-item]


def test_feed_and_finish_after_finish_raise() -> None:
    buffer = LiveText()
    buffer.feed("a\n")
    buffer.finish()
    with pytest.raises(RuntimeError, match=FINISHED):
        buffer.feed("b")
    with pytest.raises(RuntimeError, match=FINISHED):
        buffer.feed("")
    with pytest.raises(RuntimeError, match=FINISHED):
        buffer.finish()


def test_empty_delta_returns_nothing() -> None:
    buffer = LiveText()
    assert buffer.feed("") == []
    assert buffer.finish() == []


def test_scrub_marker_matches_line_based_chat() -> None:
    assert SCRUBBED == agent_app.SCRUBBED


def test_fast_clean_path_matches_clean_text() -> None:
    rng = random.Random(7)  # noqa: S311 - reproducible inputs, not crypto
    pool = (
        "ab Z~\n\t\r\x1b[]0;m\x07\x9b\x9d\x90\x9c\x7f\x00\u2028\u2029\u200b\u202e\u00e9\U0001f600"
    )
    for _ in range(2000):
        text = "".join(rng.choice(pool) for _ in range(rng.randint(0, 20)))
        assert live_text._clean(text) == clean_text(text), repr(text)


def test_module_is_pure() -> None:
    path = live_text.__file__
    assert path is not None
    imported = _imported_modules(Path(path))
    roots = {name.split(".")[0] for name in imported}
    assert not roots & {"os", "subprocess", "prompt_toolkit", "textual", "io", "pathlib"}


def test_long_answer_fed_one_character_at_a_time_is_fast() -> None:
    line = "nova-compute host-01 vm 12 ACTIVE ok\n"  # 37 characters
    text = (line * 6000)[:200_000]
    assert len(text) == 200_000 and text.count("\n") >= 5000
    buffer = LiveText(SECRETS)
    shown: List[str] = []
    start = time.perf_counter()
    for ch in text:
        shown.extend(buffer.feed(ch))
    shown.extend(buffer.finish())
    elapsed = time.perf_counter() - start
    assert elapsed < 2.0, elapsed
    assert shown == _expected(text)
    assert not buffer.diverged


def test_long_held_block_stays_cheap() -> None:
    # Above EAGER_TAIL_CHARS the held text is re-run only after it doubled.
    body = "password: |\n" + "  fakeyamlsecretline0123456789abcdef\n" * 5000 + "end\n"
    assert len(body) > 8 * EAGER_TAIL_CHARS
    buffer = LiveText()
    shown: List[str] = []
    start = time.perf_counter()
    for ch in body:
        shown.extend(buffer.feed(ch))
    shown.extend(buffer.finish())
    assert time.perf_counter() - start < 5.0
    assert shown == ["password: ***", "end"]


def _timed_one_character_run(text: str) -> Tuple[float, List[str], LiveText]:
    buffer = LiveText(SECRETS)
    shown: List[str] = []
    start = time.perf_counter()
    for ch in text:
        shown.extend(buffer.feed(ch))
    shown.extend(buffer.finish())
    return time.perf_counter() - start, shown, buffer


PEM_HEADER = "-----BEGIN RSA PRIVATE KEY-----\n"


@pytest.mark.parametrize(
    "text",
    [
        "x\n" + "\n" * 3000 + "y\n",
        "\n" * 8000,
        "\n" * 200_000,
        " \n\t\n" * 50_000,
        ("a" + "\n" * 9) * 20_000,
        PEM_HEADER + "A\n" * 8000,
        PEM_HEADER + "A\n" * 8000 + "-----END RSA PRIVATE KEY-----\nafter\n",
        "password: |\n" + "  s\n" * 8000 + "end\n",
    ],
    ids=[
        "blank-run-3000",
        "blank-only-8000",
        "blank-only-200000",
        "whitespace-lines",
        "a-plus-9-blanks",
        "short-line-open-pem",
        "short-line-closed-pem",
        "short-line-yaml-block",
    ],
)
def test_blank_runs_and_short_held_lines_are_linear(text: str) -> None:
    # Regression: blank lines and short held lines re-ran the pipeline on
    # every line break (quadratic below the old 16 KiB backoff threshold).
    elapsed, shown, buffer = _timed_one_character_run(text)
    assert elapsed < 2.0, elapsed
    assert shown == _expected(text)
    assert not buffer.diverged


def test_blank_lines_after_a_partial_content_line_still_release_it() -> None:
    buffer = LiveText()
    assert buffer.feed("a\nbc") == ["a"]
    assert buffer.feed("\n") == ["bc"]
    assert buffer.feed("\n") == []
    assert buffer.feed(" \n") == []
    assert buffer.feed("d\n") == ["", " ", "d"]
    assert buffer.finish() == []


def test_long_pending_text_backs_off_without_changing_output() -> None:
    buffer = LiveText()
    assert buffer.feed("intro\n") == ["intro"]
    assert buffer.feed(PEM_HEADER) == []
    for _ in range(EAGER_TAIL_CHARS):
        assert buffer.feed("A\n") == []
    # The block is closed, but the run waits until the pending text doubled.
    assert buffer.feed("-----END RSA PRIVATE KEY-----\nok\n") == []
    rest: List[str] = []
    for _ in range(4 * EAGER_TAIL_CHARS):
        rest.extend(buffer.feed("z\n"))
    assert rest[:2] == ["***", "ok"]
    assert ["intro"] + rest + buffer.finish() == ["intro", "***", "ok"] + ["z"] * (
        4 * EAGER_TAIL_CHARS
    )


def test_escape_start_in_partial_line_holds_blank_lines() -> None:
    # Regression (4a follow-up): "\x1b" swallows the next character, and the
    # partial "\x1bsec" becomes "\x1b***" -> "" once the secret completes.
    # The blank line before it must not be returned and then dropped.
    secrets = ("secret",)
    buffer = LiveText(secrets)
    shown: List[str] = []
    for chunk in ("a\n", "\n\x1bsec", "ret\n"):
        new = buffer.feed(chunk)
        assert "" not in new
        shown.extend(new)
    shown.extend(buffer.finish())
    assert not buffer.diverged
    assert shown == _expected("a\n\n\x1bsecret\n", secrets) == ["a"]
    assert list(buffer.final_lines) == shown


@pytest.mark.parametrize(
    "chunks",
    [
        ("a\n", "\n\x1b", "x\n"),
        ("a\n", "\n\x9b", "1m\n"),
        ("a\n", "\n\x1b]0;t", "itle\x07\n"),
        ("a\n", "\nse", "cret\n"),
        ("a\n", "\n\x1bsecre", "t\n"),
    ],
)
def test_unsure_partial_line_is_not_content(chunks: Sequence[str]) -> None:
    secrets = ("secret",)
    shown, buffer = _run(chunks, secrets)
    assert not buffer.diverged
    assert shown == _expected("".join(chunks), secrets)


def test_unsure_partial_detection() -> None:
    buffer = LiveText(("secret",))
    assert buffer._unsure_partial("done\nab\x1b")
    assert buffer._unsure_partial("ab\x9dx")
    assert buffer._unsure_partial("done\nwe have sec")
    assert buffer._unsure_partial("s")
    assert not buffer._unsure_partial("done\nsecret")  # whole secret: scrubbed now
    assert not buffer._unsure_partial("\x1b\nplain")
    assert not buffer._unsure_partial("done\nplain text")
    assert not buffer._unsure_partial("done\n")
    assert not LiveText()._unsure_partial("x")


def test_partial_line_with_plain_text_still_releases_blank_lines() -> None:
    buffer = LiveText(("secret",))
    assert buffer.feed("a\n") == ["a"]
    assert buffer.feed("\nplain") == [""]
    assert buffer.feed(" more\n") == ["plain more"]
    assert buffer.finish() == []


def test_final_lines_after_finish_only() -> None:
    buffer = LiveText()
    with pytest.raises(RuntimeError):
        _ = buffer.final_lines
    assert buffer.feed("x\ny") == ["x"]
    assert buffer.finish() == ["y"]
    assert buffer.final_lines == ("x", "y")


def test_final_lines_hold_the_whole_answer_when_diverged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    buffer = LiveText()
    assert buffer.feed("alpha\n") == ["alpha"]
    real = live_text.redact_text
    monkeypatch.setattr(live_text, "redact_text", lambda t: real(t).replace("alpha", "ALPHA"))
    assert buffer.feed("beta\n") == []
    buffer.finish()
    assert buffer.diverged
    assert buffer.final_lines == ("ALPHA", "beta")


def test_final_lines_include_the_truncation_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_text, "MAX_LIVE_CHARS", 8)
    buffer = LiveText()
    buffer.feed("abc\n")
    buffer.feed("too long text\n")
    assert buffer.finish() == [TRUNCATED_LINE]
    assert buffer.final_lines == ("abc", TRUNCATED_LINE)
