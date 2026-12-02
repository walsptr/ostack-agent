"""``/model`` in the line-based ``ostack-agent chat`` (``openai-compat``).

Scripted fake providers (and one local fake HTTP server for the request
body), injected ``read_line``/``out``/``err``: no real network, no
``claude``. All keys, URLs and model names are fake values.
"""

import dataclasses
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

from ostack_agent import agent_app
from ostack_agent.agent.prompt import build_messages
from ostack_agent.agent.provider import ROLE_ASSISTANT, ROLE_USER, ProviderError, TextDelta
from ostack_agent.config import AgentConfig
from ostack_agent.providers.openai_compat import OpenAICompatProvider
from tests.test_agent_app import ENV_NAME, FAKE_KEY, FAKE_URL, Scripted, _config, make_env
from tests.test_agent_app_chat import Q1, Q2, _chat
from tests.test_provider_openai_compat import (  # noqa: F401 - pytest fixtures
    FakeServer,
    _no_proxy_env,
    _ok,
    server,
)

MODELS = "  models:\n    - big-model\n    - example-model\n    - small-model\n"
HEADER = "provider: openai-compat, model: example-model"
FIXED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
EXPORT_NAME = "ostack-agent-20260102T030405Z.md"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    return make_env(tmp_path, monkeypatch)


class Providers:
    """Provider factory: the n-th call returns ``providers[n]``; records the configs."""

    def __init__(self, *providers: Any, raises: Optional[BaseException] = None) -> None:
        self.providers = list(providers)
        self.raises = raises
        self.configs: List[AgentConfig] = []
        self.environs: List[Any] = []

    def __call__(self, agent_cfg: AgentConfig, environ: Any) -> Any:
        self.configs.append(agent_cfg)
        self.environs.append(environ)
        if self.raises is not None and len(self.configs) > 1:
            raise self.raises
        return self.providers[len(self.configs) - 1]


def _answers(*texts: str) -> Scripted:
    return Scripted([[TextDelta(t)] for t in texts])


def _fixed_only(err: Sequence[str], *extra: str) -> None:
    allowed = {HEADER, agent_app.CHAT_READY, *extra}
    assert [line for line in err if line not in allowed] == []


# --------------------------------------------------------------------------
# listing
# --------------------------------------------------------------------------


@pytest.mark.parametrize("line", ["/model", "  /model   "])
def test_model_lists_active_and_available(env, line):
    first = _answers()
    factory = Providers(first)
    code, out, err, _r = _chat(_config(env, extra=MODELS), [line], factory)
    assert code == 0 and out == [] and first.calls == []
    assert err[-2:] == [
        "model: example-model",
        "available: example-model, big-model, small-model",
    ]
    assert len(factory.configs) == 1  # listing builds no provider


def test_without_models_only_the_configured_model(env):
    first, again = _answers(), _answers("a")
    factory = Providers(first, again)
    code, out, err, _r = _chat(
        _config(env), ["/model", "/model big-model", "/model example-model", Q1], factory
    )
    assert code == 0 and out == ["a"]
    assert "model: example-model" in err
    assert "available: example-model" in err
    assert err.count(agent_app.UNKNOWN_MODEL) == 1
    assert agent_app.MODEL_SET.format(model="example-model") in err
    assert [cfg.model for cfg in factory.configs] == ["example-model", "example-model"]


def test_model_lines_unit_dash_and_long_list():
    console = agent_app.Console(lambda t: None, lambda t: None, ())
    assert agent_app.model_lines(console, AgentConfig(provider="openai-compat")) == [
        "model: -",
        "available: -",
    ]
    names = tuple(f"m{i:02d}" + "x" * 124 for i in range(16))
    cfg = AgentConfig(provider="openai-compat", model=names[0], models=names[1:])
    listed = agent_app.model_lines(console, cfg)[1]
    assert listed == "available: " + ", ".join(names)  # 16 x 128 chars, not cut


# --------------------------------------------------------------------------
# switching
# --------------------------------------------------------------------------


def test_switch_keeps_history_and_uses_new_provider(env):
    first, second = _answers("a1"), _answers("a2")
    factory = Providers(first, second)
    code, out, err, _r = _chat(
        _config(env, extra=MODELS), [Q1, " /model   big-model ", Q2, "/model"], factory
    )
    assert code == 0 and out == ["a1", "a2"]
    assert agent_app.MODEL_SET.format(model="big-model") in err
    assert agent_app.MODEL_SET.format(model="big-model") == "ostack-agent: model set to big-model"
    assert err[-2] == "model: big-model"
    assert len(first.calls) == 1 and len(second.calls) == 1
    # Same section and key environment, only the model replaced.
    old, new = factory.configs
    assert new.model == "big-model"
    assert (new.base_url, new.api_key_env, new.models) == (
        old.base_url,
        old.api_key_env,
        old.models,
    )
    assert factory.environs[1] == {ENV_NAME: FAKE_KEY}
    # History kept: the second turn continues the first one.
    sent = list(second.calls[0])
    assert sent[: len(build_messages(Q1))] == build_messages(Q1)
    assert [m.role for m in sent[-2:]] == [ROLE_ASSISTANT, ROLE_USER]
    assert sent[-2].content == "a1" and sent[-1].content == Q2


def test_switch_then_export_header_follows_active_model(env):
    first, second = _answers("a1"), _answers()
    factory = Providers(first, second)
    code, _out, err, _r = _chat(
        _config(env, extra=MODELS),
        [Q1, "/model small-model", "/export"],
        factory,
        now=lambda: FIXED,
    )
    assert code == 0
    assert err[-1] == agent_app.EXPORTED.format(count=2)
    text = (env["tmp"] / EXPORT_NAME).read_text(encoding="utf-8")
    assert "- model: small-model" in text
    assert "- model: example-model" not in text


AVAILABLE = "available: example-model, big-model, small-model"


def test_allowlist_kept_across_switches_back_to_first_model(env):
    first, big, back, small, last = (
        _answers("a1"),
        _answers("a2"),
        _answers(),
        _answers(),
        _answers("a3"),
    )
    factory = Providers(first, big, back, small, last)
    code, out, err, _r = _chat(
        _config(env, extra=MODELS),
        [
            Q1,
            "/model big-model",
            "/model",
            Q2,
            "/model example-model",
            "/model small-model",
            "/model nope",
            "/model example-model",
            "/model",
            "q3",
            "/export",
        ],
        factory,
        now=lambda: FIXED,
    )
    assert code == 0 and out == ["a1", "a2", "a3"]
    # Listing after the switch: the active model, then the allowlist of the start.
    i = err.index("model: big-model")
    assert err[i + 1] == AVAILABLE
    assert err[-3:-1] == ["model: example-model", AVAILABLE]
    assert err.count(AVAILABLE) == 2
    for name in ("big-model", "example-model", "small-model"):
        assert agent_app.MODEL_SET.format(model=name) in err
    assert err.count(agent_app.MODEL_SET.format(model="example-model")) == 2
    assert err.count(agent_app.UNKNOWN_MODEL) == 1
    # Each switch built a provider with the same factory and section.
    assert [cfg.model for cfg in factory.configs] == [
        "example-model",
        "big-model",
        "example-model",
        "small-model",
        "example-model",
    ]
    assert {(c.base_url, c.api_key_env, c.models) for c in factory.configs} == {
        (factory.configs[0].base_url, factory.configs[0].api_key_env, factory.configs[0].models)
    }
    # History kept: the third turn continues the first two; only the last
    # provider answered it.
    assert len(first.calls) == 1 and len(big.calls) == 1 and len(last.calls) == 1
    assert back.calls == [] and small.calls == []
    assert [m.content for m in last.calls[0] if m.role == ROLE_USER][-3:] == [Q1, Q2, "q3"]
    assert len(last.calls[0]) == len(big.calls[0]) + 2
    # The export header names the active model.
    assert err[-1] == agent_app.EXPORTED.format(count=6)
    text = (env["tmp"] / EXPORT_NAME).read_text(encoding="utf-8")
    assert "- model: example-model" in text
    assert "- model: big-model" not in text and "- model: small-model" not in text


def test_allowlist_kept_after_factory_failure(env):
    class FailSmall(Providers):
        def __call__(self, agent_cfg: AgentConfig, environ: Any) -> Any:
            if agent_cfg.model == "small-model":
                self.configs.append(agent_cfg)
                raise ProviderError("openai-compat: environment variable X")
            return super().__call__(agent_cfg, environ)

    # Providers by build order (the failed build takes index 2).
    factory = FailSmall(_answers(), _answers(), None, _answers())
    code, _out, err, _r = _chat(
        _config(env, extra=MODELS),
        ["/model big-model", "/model small-model", "/model", "/model example-model", "/model"],
        factory,
    )
    assert code == 0
    assert "ostack-agent: openai-compat: environment variable X" in err
    assert err.count(AVAILABLE) == 2
    i = err.index("model: big-model")
    assert err[i + 1] == AVAILABLE
    assert err[-2:] == ["model: example-model", AVAILABLE]
    assert agent_app.MODEL_SET.format(model="example-model") in err


def test_model_command_unit_fixed_allowlist():
    lines: List[str] = []
    console = agent_app.Console(lines.append, lines.append, ())
    start = AgentConfig(provider="openai-compat", model="A", models=("B", "C"))
    allowed = start.available_models()
    assert allowed == ("A", "B", "C")
    built: List[str] = []

    def factory(name: str) -> Any:
        built.append(name)
        return object()

    cfg = start
    for name in ("B", "A", "C", "A"):
        switched = agent_app.model_command(console, cfg, name, factory, allowed)
        assert switched is not None
        cfg = switched[1]
        assert cfg.model == name
    assert built == ["B", "A", "C", "A"]
    assert agent_app.model_command(console, cfg, "D", factory, allowed) is None
    assert lines[-1] == agent_app.UNKNOWN_MODEL
    lines.clear()
    cfg = dataclasses.replace(start, model="B")
    assert agent_app.model_command(console, cfg, "", factory, allowed) is None
    assert lines == ["model: B", "available: A, B, C"]
    assert agent_app.model_lines(console, cfg, allowed) == lines
    # Without ``allowed``: the section's own list (4d-1 behaviour).
    assert agent_app.model_lines(console, cfg)[1] == "available: B, C"


@pytest.mark.parametrize(
    "name",
    [
        "nope",
        "BIG-MODEL",
        "big-model x",
        "big",
        "-big-model",
        "sk-not-a-model-" + "x" * 200,
        "big-model\x01",
        FAKE_KEY,
    ],
)
def test_unknown_model_static_unchanged_no_provider(env, name):
    first = _answers("a1")
    factory = Providers(first)
    code, out, err, _r = _chat(
        _config(env, extra=MODELS), ["/model " + name, Q1, "/model"], factory
    )
    assert code == 0 and out == ["a1"]
    assert agent_app.UNKNOWN_MODEL in err
    assert agent_app.UNKNOWN_MODEL == "ostack-agent: unknown model (type /model to list)"
    assert len(factory.configs) == 1  # no provider built for the refused name
    assert len(first.calls) == 1  # the next turn used the configured model
    assert "model: example-model" in err
    assert FAKE_KEY not in "\n".join(err)
    # Only fixed lines: the refused argument is never echoed.
    _fixed_only(
        err,
        agent_app.UNKNOWN_MODEL,
        "model: example-model",
        "available: example-model, big-model, small-model",
    )


def test_unknown_model_calls_no_provider_before_any_turn(env):
    first = _answers()
    code, out, err, _r = _chat(_config(env, extra=MODELS), ["/model nope"], Providers(first))
    assert code == 0 and out == [] and first.calls == []
    assert err[-1] == agent_app.UNKNOWN_MODEL


def test_switch_failure_is_static_and_keeps_model(env):
    first = _answers("a1")
    factory = Providers(first, raises=ProviderError("openai-compat: environment variable X"))
    code, out, err, _r = _chat(
        _config(env, extra=MODELS), ["/model big-model", Q1, "/model"], factory
    )
    assert code == 0 and out == ["a1"]
    assert "ostack-agent: openai-compat: environment variable X" in err
    assert agent_app.MODEL_SET.format(model="big-model") not in err
    assert "model: example-model" in err
    assert len(first.calls) == 1


@pytest.mark.parametrize("line", ["/modelx big-model", "/MODEL", "/model\tbig-model"])
def test_other_spellings_are_unknown_commands(env, line):
    first = _answers()
    factory = Providers(first)
    code, out, err, _r = _chat(_config(env, extra=MODELS), [line], factory)
    assert code == 0 and out == []
    assert err[-1] == agent_app.UNKNOWN_COMMAND
    assert len(factory.configs) == 1


def test_help_has_model_line(env):
    code, _out, err, _r = _chat(_config(env), ["/help"], Providers(_answers()))
    assert code == 0
    assert any(line.lstrip().startswith("/model [NAME]") for line in err)


# --------------------------------------------------------------------------
# real provider: request body and no leak of the key or base_url
# --------------------------------------------------------------------------


def test_request_body_model_follows_switch_real_provider(env, server: FakeServer):  # noqa: F811
    base = server.base + "/v1/path-with-KEYPART"
    server.replies.append(_ok({"role": "assistant", "content": "a1"}))
    server.replies.append(_ok({"role": "assistant", "content": "a2"}))
    cfg = _config(env, base_url=base, extra=MODELS)
    code, out, err, _r = _chat(
        cfg,
        [Q1, "/model big-model", Q2, "/model", "/model " + FAKE_KEY, "/model " + base],
        OpenAICompatProvider.from_config,
    )
    assert code == 0 and out == ["a1", "a2"]
    bodies = [request["body"] for request in server.requests]
    assert [body["model"] for body in bodies] == ["example-model", "big-model"]
    # History kept across the switch.
    assert [m["content"] for m in bodies[1]["messages"] if m["role"] == ROLE_USER] == [Q1, Q2]
    # The same key from the same environment variable.
    for request in server.requests:
        assert request["headers"]["authorization"] == "Bearer " + FAKE_KEY
    joined = "\n".join(err)
    for leak in (FAKE_KEY, base, "KEYPART", server.base):
        assert leak not in joined, leak
    assert "model: big-model" in err
    assert err.count(agent_app.UNKNOWN_MODEL) == 2


def test_fake_url_never_in_model_output(env):
    first = _answers()
    code, _out, err, _r = _chat(
        _config(env, extra=MODELS), ["/model", "/model big-model"], Providers(first, _answers())
    )
    assert code == 0
    joined = "\n".join(err)
    assert FAKE_KEY not in joined and FAKE_URL not in joined and "KEYPART" not in joined


# --------------------------------------------------------------------------
# docs
# --------------------------------------------------------------------------


def test_readme_and_example_document_models():
    root = Path(__file__).resolve().parent.parent
    flat = " ".join((root / "README.md").read_text(encoding="utf-8").split())
    for phrase in (
        "`/model [NAME]`",
        "`ostack-agent: model set to NAME`",
        "`ostack-agent: unknown model (type /model to list)`",
        "`/model [NAME]`, `/exit`",
        "switches to a listed model for the next turn",
        "it is refused while a turn runs",
        "cannot be changed here",
        "`claude-code` refuses `base_url`, `api_key_env` and `models`.",
        "list of 1-16 different model names",
    ):
        assert phrase in flat, phrase
    assert "not available in the full-screen chat" not in flat
    example = (root / "config.example.yaml").read_text(encoding="utf-8")
    assert "#   models:" in example and "/model" in example
