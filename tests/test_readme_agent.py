"""Checks for the README section on the agent application (``ostack-agent``).

The section documents provider choice and setup, data egress and the
security model per provider. Facts are checked against the code where the
code is the source of truth (tool allowlist, ``config.py`` validation).
"""

import re
from pathlib import Path
from typing import List

import pytest

from ostack_agent.agent.tools import ALLOWED_SUBCOMMANDS
from ostack_agent.config import ConfigError, parse_config
from tests.test_readme_setup import HOSTNAME_RE, URL_HOST_RE
from tests.test_skills import DOC_NETS, IPV4_RE, SECRET_RE

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
SKILLS_DIR = ROOT / ".claude" / "skills"

AGENT_HEADING = "## Agent application (ostack-agent)"
AGENT_ANCHOR = "#agent-application-ostack-agent"
SETUP_HEADING = "### Choosing and setting up a provider"
EGRESS_HEADING = "### Data egress"
SECURITY_HEADING = "### Security model per provider"
SUBSECTIONS = (SETUP_HEADING, EGRESS_HEADING, SECURITY_HEADING)
RUN_HEADING = "### 7. Run the agent"
SKILLS_HEADING = "## Skills"
COMMANDS_HEADING = "## Commands"

EGRESS_WARNING = (
    "**Data leaves the host with every provider: whatever the model sees is sent "
    "to the model endpoint.**"
)
LOOPBACK_URL_RE = re.compile(r"`base_url: (http://127\.0\.0\.1:\d+/v1)`")
API_KEY_ENV_RE = re.compile(r"`api_key_env`\s+\(for example `([A-Z0-9_]+)`\)")
SUBCOMMANDS_RE = re.compile(r"it runs only these subcommands:([^.]*)\.")
# Key-like values: an "sk-" key or a long run of letters mixed with digits
# (API keys, tokens, hashes); hyphenated anchors and words do not match.
KEY_LIKE_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9]{8,}|(?=[A-Za-z0-9+/]*[0-9])(?=[A-Za-z0-9+/]*[A-Za-z])[A-Za-z0-9+/]{24,})"
)


def _readme() -> str:
    return README.read_text(encoding="utf-8")


def _normalized(text: str) -> str:
    return " ".join(text.split())


def _section(heading: str) -> str:
    """A level-2 section, up to the next level-2 heading."""
    text = _readme()
    start = text.index("\n" + heading + "\n") + 1
    end = text.find("\n## ", start)
    return text[start:] if end == -1 else text[start:end]


def _agent_section() -> str:
    return _section(AGENT_HEADING)


def _subsection(heading: str) -> str:
    section = _agent_section()
    start = section.index("\n" + heading + "\n") + 1
    end = section.find("\n### ", start)
    return section[start:] if end == -1 else section[start:end]


def _agent_config(base_url: str, api_key_env: str = "") -> dict:
    agent = {"provider": "openai-compat", "base_url": base_url, "model": "example-model"}
    if api_key_env:
        agent["api_key_env"] = api_key_env
    return {"agent": agent}


# --------------------------------------------------------------------------
# 1. Layout
# --------------------------------------------------------------------------


def test_agent_section_once_and_before_commands() -> None:
    lines = _readme().splitlines()
    assert lines.count(AGENT_HEADING) == 1
    assert lines.index(AGENT_HEADING) < lines.index(COMMANDS_HEADING)


def test_agent_section_has_exactly_three_subsections_in_order() -> None:
    section = _agent_section()
    headings = [line for line in section.splitlines() if line.startswith("### ")]
    assert headings == list(SUBSECTIONS)
    assert not [line for line in section.splitlines() if line.startswith("#### ")]


def test_run_step_links_to_agent_section() -> None:
    text = _readme()
    start = text.index(RUN_HEADING)
    run = text[start : text.index("\n### ", start + 1)]
    assert f"]({AGENT_ANCHOR})" in run


def test_anchor_matches_heading() -> None:
    title = AGENT_HEADING[3:].lower()
    slug = re.sub(r"[^a-z0-9 -]", "", title).replace(" ", "-")
    assert "#" + slug == AGENT_ANCHOR


# --------------------------------------------------------------------------
# 2. Provider choice and setup
# --------------------------------------------------------------------------


def _table_rows() -> List[List[str]]:
    rows = []
    for line in _subsection(SETUP_HEADING).splitlines():
        if line.startswith("|"):
            rows.append([cell.strip() for cell in line.strip().strip("|").split("|")])
    return rows


def test_setup_table_compares_both_providers() -> None:
    rows = _table_rows()
    assert rows[0][1:] == ["`openai-compat`", "`claude-code`"]
    by_topic = {row[0]: row[1:] for row in rows[2:]}
    assert "in-process" in by_topic["Who runs the tools"][0]
    assert "Claude CLI" in by_topic["Who runs the tools"][1]
    needs = by_topic["Needs the `claude` binary and `runtime/claude-settings.json`"]
    assert needs[0].startswith("no") and needs[1].startswith("yes")
    model = by_topic["Model"]
    assert "`/model NAME`" in model[0] and "`/model NAME`" not in model[1]
    assert "Claude CLI" in model[1]
    evaluate = by_topic["`ostack-agent eval`"]
    assert evaluate[0].startswith("yes") and evaluate[1].startswith("no")
    assert by_topic["Full-screen chat with the `[tui]` extra"] == ["yes", "yes"]


def test_setup_openai_compat_links_config_without_new_yaml() -> None:
    setup = _subsection(SETUP_HEADING)
    assert "](#agent-llm-provider-of-ostack-agent)" in setup
    assert "```yaml" not in _agent_section()


@pytest.mark.parametrize(
    "phrase",
    (
        "`api_key_env`",
        "never in `config.yaml`",
        "refuses secret-looking keys",
        "accepts only an upper-case variable name",
        "the user `ostack-agent`",
        "read -rs OSTACK_LLM_API_KEY",
        "out of the shell history",
        "`https_proxy` / `no_proxy`",
        "never goes through a proxy",
        "there is no proxy option in `config.yaml`",
        "Install the Claude CLI for the user `ostack-agent`",
        "The preflight is the same as for `ostack ask`",
        "The model is chosen by the Claude CLI",
    ),
)
def test_setup_phrases(phrase: str) -> None:
    assert _normalized(phrase).lower() in _normalized(_subsection(SETUP_HEADING)).lower()


def test_loopback_example_passes_real_config_validation() -> None:
    setup = _subsection(SETUP_HEADING)
    urls = LOOPBACK_URL_RE.findall(setup)
    assert urls, "no loopback base_url example"
    names = API_KEY_ENV_RE.findall(setup)
    assert names, "no api_key_env example name"
    for url in urls:
        cfg = parse_config(_agent_config(url, names[0]), "README")
        assert cfg.agent is not None
        assert cfg.agent.base_url == url
        assert cfg.agent.api_key_env == names[0]
        # The local model example works without a key, too.
        assert parse_config(_agent_config(url), "README").agent.api_key_env is None


def test_non_loopback_http_is_refused_by_real_config() -> None:
    for url in LOOPBACK_URL_RE.findall(_subsection(SETUP_HEADING)):
        for host in ("192.0.2.10", "llm.example.com"):
            with pytest.raises(ConfigError):
                parse_config(_agent_config(url.replace("127.0.0.1", host)), "README")
        https = url.replace("http://127.0.0.1", "https://llm.example.com")
        assert parse_config(_agent_config(https), "README").agent.base_url == https


def test_key_example_is_read_into_the_variable_named_in_config() -> None:
    setup = _subsection(SETUP_HEADING)
    name = API_KEY_ENV_RE.findall(setup)[0]
    assert f"read -rs {name}" in setup
    assert f"export {name}\n" in setup
    assert f"{name}=" not in setup


# --------------------------------------------------------------------------
# 3. Data egress
# --------------------------------------------------------------------------


def test_egress_starts_with_bold_warning() -> None:
    body = _subsection(EGRESS_HEADING)[len(EGRESS_HEADING) :].strip()
    assert _normalized(body).startswith(EGRESS_WARNING)


@pytest.mark.parametrize(
    "phrase",
    (
        "the question",
        "the earlier turns of the chat",
        "every tool output (already redacted)",
        "every skill file the model loads",
        "the system prompt",
        "only hides secrets",
        "Hostnames",
        "IP addresses",
        "server, project and user IDs and names",
        "log text **are still sent**",
        "Air-gapped sites: use `openai-compat` with a local model",
        "loopback `http://` address or an internal `https://` endpoint",
        "`ostack-agent eval` sends only the scenario content",
        "nothing from your cloud",
        "the Claude CLI may also send its own telemetry or session data",
        "The `ostack` tool commands themselves never contact an LLM provider",
    ),
)
def test_egress_phrases(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_subsection(EGRESS_HEADING))


# --------------------------------------------------------------------------
# 4. Security model
# --------------------------------------------------------------------------


def _provider_block(label: str) -> str:
    security = _subsection(SECURITY_HEADING)
    start = security.index(label)
    end = security.find("\n**", start + len(label))
    return security[start:] if end == -1 else security[start:end]


def test_security_lists_exactly_the_allowed_subcommands() -> None:
    block = _normalized(_provider_block("**`openai-compat`:**"))
    match = SUBCOMMANDS_RE.search(block)
    assert match, "no subcommand list in the openai-compat security model"
    listed = re.findall(r"`([a-z-]+)`", match.group(1))
    assert tuple(listed) == ALLOWED_SUBCOMMANDS


@pytest.mark.parametrize(
    "phrase",
    (
        "`agent/tools.py`",
        "`readonly` guard",
        "node wrapper",
        "There is no shell",
        "`load_skill`",
        "`read_reference`",
        "`<deploy_root>/.claude/skills`",
        "symlinks are refused below the skills root",
        "checked component by component",
        "`runtime/claude-settings.json` is **not** used on this path",
        "The main boundary is the OS user `ostack-agent`",
    ),
)
def test_security_openai_compat_phrases(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_provider_block("**`openai-compat`:**"))


@pytest.mark.parametrize(
    "phrase",
    (
        "`runtime/claude-settings.json`",
        "sha256",
        "built-in read-only commands",
        "](#7-run-the-agent)",
        "`readonly` guard",
        "node wrapper",
        "The main boundary is the OS user `ostack-agent`",
        "only displays the events",
        "merges the profile with other settings files",
        "only warns about a user-level `~/.claude/settings.json`",
    ),
)
def test_security_claude_code_phrases(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_provider_block("**`claude-code`:**"))


@pytest.mark.parametrize(
    "phrase",
    (
        "`OSTACK_AGENT_SESSION`",
        "`CLAUDECODE`",
        "`openai-compat` gives the model no write tool",
        "denies `Edit`, `Write` and `NotebookEdit`, but only while no other settings file "
        "(user `~/.claude/settings.json`) allows more; the preflight warns about one",
        "`/export`",
        "No secrets in `config.yaml`",
    ),
)
def test_security_both_providers_phrases(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_provider_block("**Both providers:**"))


@pytest.mark.parametrize(
    "phrase",
    (
        "https_proxy",
        "no_proxy",
        "runtime/claude-settings.json",
        "load_skill",
        "read_reference",
        "OSTACK_AGENT_SESSION",
        "Hostnames",
        "IP addresses",
        EGRESS_WARNING,
    ),
)
def test_required_phrases_in_agent_section(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_agent_section())


# --------------------------------------------------------------------------
# 5. Skills section and provider-neutral skills
# --------------------------------------------------------------------------


def test_skills_section_names_both_providers() -> None:
    skills = _normalized(_section(SKILLS_HEADING))
    assert "The runtime agent is Claude Code" not in skills
    for phrase in (
        "`claude-code`",
        "`openai-compat`",
        "by its `description`",
        "`load_skill`",
        "`read_reference`",
        "`<deploy_root>/.claude/skills`",
        "provider-neutral",
        f"]({AGENT_ANCHOR})",
    ):
        assert phrase in skills, phrase


def _skill_files() -> List[Path]:
    return sorted(path for path in SKILLS_DIR.rglob("*") if path.is_file())


def test_skill_files_found() -> None:
    names = {path.name for path in _skill_files()}
    assert "SKILL.md" in names
    assert len(_skill_files()) >= 4


@pytest.mark.parametrize("path", _skill_files(), ids=lambda p: str(p.relative_to(SKILLS_DIR)))
def test_skill_files_are_provider_neutral(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for token in ("Bash(", "load_skill", "read_reference"):
        assert token not in text, token
    assert "claude" not in text.lower()


# --------------------------------------------------------------------------
# 6. Scrub
# --------------------------------------------------------------------------


def test_agent_section_has_no_real_addresses_hosts_or_secrets() -> None:
    section = _agent_section()
    for match in IPV4_RE.finditer(section):
        address = match.group(0)
        assert address.startswith(DOC_NETS) or address.startswith("127."), address
    for match in HOSTNAME_RE.finditer(section):
        assert match.group(0).endswith("example.com"), match.group(0)
    for host in URL_HOST_RE.findall(section):
        assert host in ("127.0.0.1", "localhost") or host.endswith("example.com"), host
    assert not SECRET_RE.search(section)
    assert not KEY_LIKE_RE.search(section)


@pytest.mark.parametrize(
    ("text", "found"),
    (
        ("sk-abcdefgh12345678", True),
        ("0123456789abcdef0123456789abcdef", True),
        ("Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MA", True),
        ("OSTACK_LLM_API_KEY", False),
        ("#agent-llm-provider-of-ostack-agent", False),
        ("runtime/claude-settings.json", False),
    ),
)
def test_key_like_re(text: str, found: bool) -> None:
    assert bool(KEY_LIKE_RE.search(text)) is found


def test_no_unqualified_file_write_claim() -> None:
    # Claude Code merges user settings files, so the claude-code part must stay
    # qualified (reviewer round 1).
    assert "The model cannot write files" not in _normalized(_agent_section())


@pytest.mark.parametrize("key", ("api_key", "token"))
def test_config_refuses_secret_looking_keys_named_in_setup(key: str) -> None:
    assert f"`{key}:`" in _subsection(SETUP_HEADING)
    with pytest.raises(ConfigError):
        parse_config({"cloud": "x", key: "value"}, "README")
    with pytest.raises(ConfigError):
        parse_config({"agent": {"provider": "openai-compat", key: "value"}}, "README")
    with pytest.raises(ConfigError):
        parse_config(_agent_config("https://llm.example.com/v1", "lowercase_name"), "README")
