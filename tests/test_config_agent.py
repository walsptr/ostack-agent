"""Validation of the optional ``agent:`` section of config.yaml (no network)."""

import math
from pathlib import Path

import pytest
import yaml

from ostack_agent import config as config_mod
from ostack_agent.agent import loop
from ostack_agent.config import AgentConfig, Config, ConfigError, load_config, parse_config

REPO = Path(__file__).resolve().parent.parent
EXAMPLE = REPO / "config.example.yaml"
MARK = "Zq9MarkerXy7"  # unique marker that must never appear in an error

OPENAI = {
    "provider": "openai-compat",
    "base_url": "https://llm.example.com/v1",
    "model": "example-model",
}


def agent(**overrides):
    data = dict(OPENAI)
    data.update(overrides)
    return data


def parse_agent(data):
    return parse_config({"agent": data}).agent


def rejected(data, match=None):
    with pytest.raises(ConfigError, match=match) as info:
        parse_config({"agent": data})
    return str(info.value)


# --------------------------------------------------------------------------
# absent / shape
# --------------------------------------------------------------------------


def test_absent_or_null_is_none():
    assert parse_config({}).agent is None
    assert parse_config({"agent": None}).agent is None
    assert Config().agent is None
    assert parse_config({"platform": "rhosp", "nodes": []}) == Config(platform="rhosp")


def test_openai_compat_minimal_defaults():
    cfg = parse_agent(dict(OPENAI))
    assert cfg == AgentConfig(
        provider="openai-compat",
        model="example-model",
        base_url="https://llm.example.com/v1",
        api_key_env=None,
        max_steps=20,
        timeout_s=600,
    )


def test_openai_compat_full():
    cfg = parse_agent(agent(api_key_env="OSTACK_LLM_API_KEY", max_steps=50, timeout_s=0.5))
    assert cfg.api_key_env == "OSTACK_LLM_API_KEY"
    assert cfg.max_steps == 50
    assert cfg.timeout_s == 0.5


def test_agent_config_is_frozen():
    cfg = parse_agent(dict(OPENAI))
    with pytest.raises(AttributeError):
        cfg.model = "other"  # type: ignore[misc]


def test_null_optional_values_use_defaults():
    cfg = parse_agent(agent(api_key_env=None, max_steps=None, timeout_s=None))
    assert (cfg.api_key_env, cfg.max_steps, cfg.timeout_s) == (None, 20, 600)


@pytest.mark.parametrize("value", [[], "openai-compat", 1, True, [OPENAI]])
def test_agent_must_be_mapping(value):
    rejected(value, "agent: must be a mapping")


def test_unknown_key_rejected():
    msg = rejected(agent(temperature=0.2), "agent: unknown key 'temperature'")
    assert "provider" in msg  # allowed keys are listed


def test_unknown_key_unsafe_text_not_echoed():
    msg = rejected(agent(**{f"x {MARK}": 1}), "unknown key '<unprintable key>'")
    assert MARK not in msg


@pytest.mark.parametrize("key", ["api_key", "apikey", "token", "secret", "password", "key"])
def test_secret_like_agent_key_rejected_as_secret(key):
    msg = rejected(agent(**{key: MARK}), "must not contain secrets")
    assert MARK not in msg


# --------------------------------------------------------------------------
# api_key_env secret exemption: exact path only
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        {"api_key": MARK},
        {"api_key_env": "OSTACK_LLM_API_KEY"},
        {"agent": agent(apikey="OSTACK_LLM_API_KEY")},
        {"agent": agent(api_key_env_x="OSTACK_LLM_API_KEY")},
        {"agent": agent(extra={"api_key_env": "OSTACK_LLM_API_KEY"})},
        {"nodes": [{"name": "n1", "address": "192.0.2.1", "api_key_env": "OSTACK_X_KEY"}]},
        {"nodes": [{"name": "n1", "address": "192.0.2.1", "roles": [{"api_key_env": "A_B"}]}]},
    ],
)
def test_api_key_env_exemption_is_exact_path(data):
    with pytest.raises(ConfigError, match="must not contain secrets") as info:
        parse_config(data)
    assert MARK not in str(info.value)


def test_secret_under_api_key_env_value_still_rejected():
    # The exemption covers the key name only; its value is still scanned.
    with pytest.raises(ConfigError, match="must not contain secrets") as info:
        parse_config({"agent": agent(api_key_env={"token": MARK})})
    assert MARK not in str(info.value)


def test_api_key_env_from_file(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(
        "agent:\n"
        "  provider: openai-compat\n"
        "  base_url: http://127.0.0.1:8080/v1\n"
        "  model: llama3:8b\n"
        "  api_key_env: OSTACK_LLM_API_KEY\n",
        encoding="utf-8",
    )
    cfg = load_config(str(path))
    assert cfg.agent.api_key_env == "OSTACK_LLM_API_KEY"
    assert cfg.agent.model == "llama3:8b"


# --------------------------------------------------------------------------
# provider
# --------------------------------------------------------------------------


def test_provider_required():
    rejected({"model": "m"}, "missing required key 'provider'")
    rejected({}, "missing required key 'provider'")
    rejected({"provider": None}, "missing required key 'provider'")


@pytest.mark.parametrize("value", ["openai", "OpenAI-compat", f"x{MARK}", 1, True, ["claude-code"]])
def test_provider_invalid(value):
    msg = rejected({"provider": value}, r"agent\.provider: must be one of")
    assert MARK not in msg


@pytest.mark.parametrize("missing", ["base_url", "model"])
def test_openai_compat_requires_base_url_and_model(missing):
    data = dict(OPENAI)
    del data[missing]
    rejected(data, f"requires '{missing}'")
    data[missing] = None
    rejected(data, f"requires '{missing}'")


def test_claude_code_minimal():
    cfg = parse_agent({"provider": "claude-code"})
    assert cfg == AgentConfig(provider="claude-code")
    assert (cfg.model, cfg.base_url, cfg.api_key_env) == (None, None, None)
    assert parse_agent({"provider": "claude-code", "model": "sonnet"}).model == "sonnet"


@pytest.mark.parametrize(
    "extra",
    [
        {"base_url": "https://llm.example.com/v1"},
        {"api_key_env": "OSTACK_LLM_API_KEY"},
    ],
)
def test_claude_code_refuses_base_url_and_api_key_env(extra):
    data = {"provider": "claude-code"}
    data.update(extra)
    rejected(data, "provider claude-code does not accept")


# --------------------------------------------------------------------------
# base_url
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://llm.example.com/v1",
        "https://llm.example.com",
        "https://llm.example.com:8443/v1/",
        "HTTPS://llm.example.com/v1",
        "https://192.0.2.10/v1",
        "https://[2001:db8::1]:8443/v1",
        "http://127.0.0.1:8080/v1",
        "http://127.0.0.2/v1",
        "http://[::1]:8080/v1",
        "http://localhost:11434/v1",
        "http://LOCALHOST:11434/v1",
    ],
)
def test_base_url_accepted(url):
    assert parse_agent(agent(base_url=url)).base_url == url


@pytest.mark.parametrize(
    "url",
    [
        "http://192.0.2.10/v1",
        "http://llm.example.com/v1",
        "http://[2001:db8::1]/v1",
        "http://[::ffff:192.0.2.10]/v1",
        "http://[::ffff:127.0.0.1]/v1",
        "http://localhost.example.com/v1",
        "https://u:p@h/v1",
        "https://u@h/v1",
        "https://h/v1?api_key=x",
        "https://h/v1?",
        "https://h/v1#x",
        "https://h/v1#",
        "ftp://h",
        "file:///x",
        "https:///v1",
        "https:h/v1",
        "//h/v1",
        "h/v1",
        "",
        "https://h:/v1",
        "https://h:0/v1",
        "https://h:65536/v1",
        "https://h:abc/v1",
        "https://h /v1",
        "https://h/v 1",
        "https://h/v1\n",
        "https://h/\x00",
        "https://h/\x7f",
        "https://h\\@evil/v1",
        "https://h\u00e9.example.com/v1",
        "https://-h.example.com/v1",
        "https://h_x.example.com/v1",
        "https://[::1/v1",
        "https://[fe80::1%25eth0]/v1",
        "https://::1/v1",
        "https://[llm.example.com]/v1",
        "https://999.1.1.1/v1",
        "https://h/" + "a" * 2048,
    ],
)
def test_base_url_rejected(url):
    rejected(agent(base_url=url), r"agent\.base_url: must be an https:// URL")


@pytest.mark.parametrize("value", [1, True, ["https://h/v1"], {"u": "https://h/v1"}])
def test_base_url_wrong_type(value):
    rejected(agent(base_url=value), r"agent\.base_url")


@pytest.mark.parametrize(
    "url",
    [
        f"https://user:{MARK}@llm.example.com/v1",
        f"https://llm.example.com/v1?api_key={MARK}",
        f"https://llm.example.com/v1#{MARK}",
        f"http://{MARK}.example.com/v1",
        f"ftp://{MARK}",
        f"https://{MARK} /v1",
    ],
)
def test_base_url_error_never_echoes_value(url):
    assert MARK not in rejected(agent(base_url=url))


def test_base_url_max_length_accepted():
    url = "https://h/" + "a" * (2048 - len("https://h/"))
    assert len(url) == 2048
    assert parse_agent(agent(base_url=url)).base_url == url


# --------------------------------------------------------------------------
# model
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model",
    ["m", "gpt-4o", "llama3:8b", "org/model-name@v1.2", "Qwen2.5_7B", "a" * 128, "1model"],
)
def test_model_accepted(model):
    assert parse_agent(agent(model=model)).model == model


@pytest.mark.parametrize(
    "model",
    ["", "-m", "--model", "a" * 129, "m m", "m;rm", "m\n", "m\x00", "mé", "m$x", 1, True, ["m"]],
)
def test_model_rejected(model):
    rejected(agent(model=model), r"agent\.model: must be 1-128 chars")


def test_model_error_never_echoes_value():
    assert MARK not in rejected(agent(model=f"{MARK} x"))


# --------------------------------------------------------------------------
# models (/model allowlist)
# --------------------------------------------------------------------------


def test_models_absent_is_empty_and_available_is_model_only():
    cfg = parse_agent(dict(OPENAI))
    assert cfg.models == ()
    assert cfg.available_models() == ("example-model",)
    assert parse_agent(agent(models=None)).models == ()


def test_models_accepted_as_tuple_model_first_without_duplicates():
    cfg = parse_agent(agent(models=["big", "example-model", "org/small@v1"]))
    assert cfg.models == ("big", "example-model", "org/small@v1")
    assert isinstance(cfg.models, tuple)
    assert cfg.model == "example-model"
    assert cfg.available_models() == ("example-model", "big", "org/small@v1")


def test_models_maximum_accepted():
    names = [f"m{index}" for index in range(config_mod.AGENT_MODELS_MAX)]
    assert len(parse_agent(agent(models=names)).models) == 16


def test_available_models_without_model():
    assert AgentConfig(provider="claude-code").available_models() == ()
    assert AgentConfig(provider="x", models=("a", "b")).available_models() == ("a", "b")


@pytest.mark.parametrize(
    "value",
    [
        [],
        "example-model",
        {"a": "b"},
        5,
        True,
        ("a",),
        [f"m{index}" for index in range(17)],
    ],
)
def test_models_shape_rejected(value):
    msg = rejected(agent(models=value), r"agent\.models: must be a list of 1 to 16")
    assert "example-model" not in msg.replace("agent.models", "")


@pytest.mark.parametrize(
    "item",
    ["", "-m", "a" * 129, "m m", "m;rm", "m\n", "mé", 1, None, True, ["m"], {"m": 1}],
)
def test_models_item_rejected(item):
    rejected(agent(models=["ok", item]), r"agent\.models\[1\]: must be 1-128 chars")


def test_models_item_error_never_echoes_value():
    assert MARK not in rejected(agent(models=[f"{MARK} x"]))
    assert MARK not in rejected(agent(models=[MARK, MARK]))


def test_models_duplicate_rejected():
    rejected(agent(models=["a", "b", "a"]), r"agent\.models: must not list the same model twice")


def test_models_from_yaml_tuple(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(
        "agent:\n  provider: openai-compat\n  base_url: https://llm.example.com/v1\n"
        "  model: example-model\n  models:\n    - other-model\n",
        encoding="utf-8",
    )
    assert load_config(str(path)).agent.models == ("other-model",)


def test_claude_code_refuses_models():
    rejected({"provider": "claude-code", "models": ["sonnet"]}, "does not accept 'models'")


@pytest.mark.parametrize(
    "models",
    [
        [{"token": MARK}],
        [{"api_key": MARK}],
        [{"x": {"passphrase": MARK}}],
        {"secret": MARK},
    ],
)
def test_models_does_not_open_the_secret_check(models):
    with pytest.raises(ConfigError, match="must not contain secrets") as info:
        parse_config({"agent": agent(models=models)})
    assert MARK not in str(info.value)


# --------------------------------------------------------------------------
# api_key_env
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["OSTACK_LLM_API_KEY", "OPENAI_API_KEY", "A_B", "LLM_KEY_2", "X" * 62 + "_Y"]
)
def test_api_key_env_accepted(name):
    assert parse_agent(agent(api_key_env=name)).api_key_env == name


@pytest.mark.parametrize(
    "name",
    [
        "",
        "PATHX",
        "lower_case",
        "Mixed_Case",
        "_LEADING",
        "TRAILING_",
        "DOUBLE__UNDERSCORE",
        "1ABC_DEF",
        "A-B",
        "A_B ",
        "A_B\n",
        "X" * 63 + "_Y",
        f"sk-{MARK}abc123def456",
        f"sk_{MARK}",
        f"{MARK}aBcD1234",
        "SK" + MARK.upper(),  # no underscore
        1,
        True,
        ["A_B"],
    ],
)
def test_api_key_env_bad_pattern_rejected_without_echo(name):
    msg = rejected(agent(api_key_env=name), r"agent\.api_key_env: must be the NAME")
    assert MARK not in msg
    assert MARK.upper() not in msg


@pytest.mark.parametrize(
    "name",
    [
        "OS_PASSWORD",
        "OS_APPLICATION_CREDENTIAL_SECRET",
        "OS_AUTH_TOKEN",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "PYTHON_PATH",
        "PYTHONSTARTUP_X",
        "SSH_AUTH_SOCK",
        "OSTACK_CONFIG",
    ],
)
def test_api_key_env_denied_names(name):
    rejected(agent(api_key_env=name), r"agent\.api_key_env: this environment variable")


@pytest.mark.parametrize("name", ["PATH", "HOME", "USER", "SHELL"])
def test_api_key_env_common_names_rejected(name):
    # These fail the pattern (no underscore) and are on the deny list too.
    assert name in config_mod._ENV_DENY_NAMES
    rejected(agent(api_key_env=name), r"agent\.api_key_env")


def test_api_key_env_not_required_for_openai_compat():
    assert parse_agent(dict(OPENAI)).api_key_env is None


# --------------------------------------------------------------------------
# max_steps / timeout_s
# --------------------------------------------------------------------------


@pytest.mark.parametrize("value", [1, 20, 50])
def test_max_steps_accepted(value):
    assert parse_agent(agent(max_steps=value)).max_steps == value


@pytest.mark.parametrize("value", [0, -1, 51, 10**100, True, False, 1.0, 20.5, "20", [20]])
def test_max_steps_rejected(value):
    rejected(agent(max_steps=value), r"agent\.max_steps: must be an integer from 1 to 50")


@pytest.mark.parametrize("value", [0.001, 1, 600, 1800, 1800.0, 12.5])
def test_timeout_s_accepted(value):
    assert parse_agent(agent(timeout_s=value)).timeout_s == value


@pytest.mark.parametrize(
    "value",
    [0, 0.0, -1, 1800.01, 1801, 10**400, math.nan, math.inf, -math.inf, True, False, "600", [1]],
)
def test_timeout_s_rejected(value):
    rejected(agent(timeout_s=value), r"agent\.timeout_s: must be a number above 0")


def test_timeout_nan_from_yaml(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(
        "agent:\n  provider: claude-code\n  timeout_s: .nan\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="timeout_s"):
        load_config(str(path))


def test_caps_match_agent_loop():
    assert config_mod.AGENT_MAX_STEPS_CAP == loop.MAX_STEPS_CAP
    assert config_mod.AGENT_TIMEOUT_CAP_S == loop.TIMEOUT_CAP_S
    assert 1 <= config_mod.AGENT_DEFAULT_MAX_STEPS <= loop.MAX_STEPS_CAP
    assert 0 < config_mod.AGENT_DEFAULT_TIMEOUT_S <= loop.TIMEOUT_CAP_S


# --------------------------------------------------------------------------
# example file
# --------------------------------------------------------------------------


def _uncommented_agent_block(text):
    lines = text.splitlines()
    start = lines.index("# agent:")
    block = ["agent:"]
    for line in lines[start + 1 :]:
        if not line.startswith("#   "):
            break
        block.append(line[2:])
    return "\n".join(block) + "\n"


def test_example_agent_block_parses_when_uncommented():
    text = EXAMPLE.read_text(encoding="utf-8")
    block = _uncommented_agent_block(text)
    assert "api_key_env: OSTACK_LLM_API_KEY" in block
    assert "base_url: https://llm.example.com/v1" in block
    base = yaml.safe_load(text)
    assert "agent" not in base  # commented out by default
    base.update(yaml.safe_load(block))
    cfg = parse_config(base)
    assert cfg.agent == AgentConfig(
        provider="openai-compat",
        model="example-model",
        base_url="https://llm.example.com/v1",
        api_key_env="OSTACK_LLM_API_KEY",
        max_steps=20,
        timeout_s=600,
        models=("example-model-large", "example-model-small"),
    )
