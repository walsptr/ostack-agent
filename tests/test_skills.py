"""Lint the runtime skills in .claude/skills/.

Skills may only instruct the agent to run ``ostack`` commands, and every
such command must match the real CLI surface (constants come from the
modules, never copies).
"""

import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest
import yaml

from ostack_agent import cli, cphealth, osc, readonly
from ostack_agent.platform import rhosp

SKILLS_DIR = Path(__file__).resolve().parent.parent / ".claude" / "skills"
# Manual test scenarios walk the skills; their commands follow the same rules.
SCENARIOS_DIR = Path(__file__).resolve().parent.parent / "docs" / "scenarios"
MAX_SKILL_LINES = 150
MAX_DESCRIPTION = 1024

FENCE_RE = re.compile(r"^(```|~~~)(?![`~])(\S*)\s*$")
# Any other line starting like a fence (four or more backticks/tildes, or text
# after the language) is rejected: the lint cannot tell what Markdown makes
# of it, so its content could escape the checks.
FENCE_START_RE = re.compile(r"^(```|~~~)")
# Fenced blocks in these languages are output samples, not commands: a line
# is rejected only when a forbidden command is its first word, or the first
# word after a prompt (``$``, ``#``, ``>`` or ``%`` plus whitespace), wrapper
# words such as env or timeout skipped. Every other language (none, bash, sh,
# shell, console, zsh, typos, ...) is validated line by line.
SAMPLE_FENCE_LANGS = frozenset(("text", "output", "yaml", "json"))
CONSOLE_FENCE_LANG = "console"
INLINE_RE = re.compile(r"`([^`\n]+)`")
PLACEHOLDER_RE = re.compile(r"^<[a-z0-9-]+>$")
PLACEHOLDER_ANY_RE = re.compile(r"<[a-z0-9-]+>")
SHELL_META_RE = re.compile(r"[|;&$`<>()\\*?{}\[\]!]")
# In sample blocks: a prompt character followed by whitespace starts a
# command (``$ x``, ``[stack@undercloud-0 ~]$ x``, ``(overcloud) $ x``, ``> x``).
SAMPLE_PROMPT_RE = re.compile(r"[$#>%]\s+")
# Words that run another command: skipped to find the real command, with
# options, numbers/durations (``timeout 5``, ``watch -n 5``) and
# ``NAME=value`` (after env) following them.
WRAPPER_WORDS = frozenset(("env", "timeout", "nohup", "exec", "xargs", "watch", "sudo"))
NUMBER_ARG_RE = re.compile(r"\d+(?:\.\d+)?[smhd]?")

FORBIDDEN_COMMANDS = (
    "openstack",
    "ssh",
    "oc",
    "pcs",
    "crm",
    "podman",
    "sudo",
    "curl",
    "kubectl",
    "docker",
    "systemctl",
    "nova-manage",
    "ceph",
    "mysql",
    "rabbitmqctl",
    "virsh",
)
# A forbidden command name followed by whitespace or the end, at the start of
# a word or right after "/" (``/usr/bin/openstack``). Path components such
# as ``/var/log/containers`` do not match.
FORBIDDEN_RE = re.compile(
    r"(?:(?<![\w./-])|(?<=/))(?:"
    + "|".join(re.escape(c) for c in FORBIDDEN_COMMANDS)
    + r")(?=\s|$)|crm_mon"
)
SAMPLE_FORBIDDEN = frozenset(FORBIDDEN_COMMANDS) | {"crm_mon"}
# First words (basename) that make an inline code span "look like a command".
COMMAND_WORDS = frozenset(FORBIDDEN_COMMANDS) | frozenset(
    (
        "ostack-agent",
        "scp",
        "crm_mon",
        "wget",
        "journalctl",
        "nova",
        "neutron",
        "cinder",
        "glance",
        "cat",
        "tail",
        "grep",
        "ls",
        "rm",
        "bash",
        "sh",
        "python",
        "python3",
    )
)

# Subcommand -> (options taking a value, flag options).
_OPTIONS: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {
    "detect": ((), ("--json",)),
    "info": ((), ("--json", "--all-projects")),
    "events server": ((), ("--json",)),
    "logs": (("--req-id", "--since", "--node"), ("--json",)),
    "cp-health": (("--node",), ("--json",)),
    "node": ((), ("--json",)),
}


# ``ostack os``: placeholders are filled with this safe dummy value before the
# argv goes through the real read-only guard (no copy of its tables here).
OS_DUMMY_VALUE = "dummy-value"
# Quotes are refused by the agent tool argv check; ``ostack os`` filter values
# must be plain words.
OS_QUOTES = ("'", '"')
OS_HELP_COMMAND = ("ostack", "os", "--help")


def _is_placeholder(token: str) -> bool:
    return bool(PLACEHOLDER_RE.match(token))


def os_guard_argv(tokens: List[str]) -> List[str]:
    """Argv that ``ostack os`` hands to the guard for ``ostack os <tokens>``.

    Placeholders become a dummy value and ``--json`` is dropped exactly as
    ``ostack os`` drops it; every other token (``--long`` included) is kept.
    """
    filled = [PLACEHOLDER_ANY_RE.sub(OS_DUMMY_VALUE, token) for token in tokens]
    return [token for token in filled if token != cli.OS_JSON_FLAG]


def _validate_os(line: str, tokens: List[str]) -> Optional[str]:
    if tuple(tokens) == OS_HELP_COMMAND:
        return None
    if any(quote in line for quote in OS_QUOTES):
        return "quotes in an os command"
    args = os_guard_argv(tokens[2:])
    if not args:
        return "os needs a resource and an action"
    try:
        readonly.check_openstack_argv(args)
    except readonly.ReadOnlyViolation as exc:
        return f"rejected by the openstack guard: {exc}"
    if any(osc._is_format_option(arg) for arg in args):
        return "format options are refused by ostack os"
    return None


def os_command_words(line: str) -> Optional[Tuple[str, ...]]:
    """The allowed (resource words + action) an ``ostack os`` line runs, or None."""
    tokens = line.split()
    if tokens[:2] != ["ostack", "os"] or validate_ostack_command(line) is not None:
        return None
    args = os_guard_argv(tokens[2:])
    for command in sorted(readonly.OPENSTACK_ALLOWED, key=len, reverse=True):
        if tuple(args[: len(command)]) == command:
            return command
    return None


def validate_ostack_command(line: str) -> Optional[str]:
    """Return an error message, or None when ``line`` is a valid ostack call."""
    line = line.strip()
    if SHELL_META_RE.search(PLACEHOLDER_ANY_RE.sub("x", line)):
        return "shell metacharacters"
    tokens = line.split()
    if not tokens or tokens[0] != "ostack":
        return "not an ostack command"
    if len(tokens) < 2:
        return "missing subcommand"
    if tokens[1] == "os":
        return _validate_os(line, tokens)
    if tokens[1] == "events":
        if len(tokens) < 3 or tokens[2] != "server":
            return "unknown events subcommand"
        sub, rest = "events server", tokens[3:]
    else:
        sub, rest = tokens[1], tokens[2:]
    if sub not in _OPTIONS:
        return f"unknown subcommand {sub!r}"
    value_opts, flag_opts = _OPTIONS[sub]
    args: List[str] = []
    i = 0
    while i < len(rest):
        token = rest[i]
        if token.startswith("-"):
            if token in flag_opts:
                i += 1
                continue
            if token in value_opts:
                if i + 1 >= len(rest) or rest[i + 1].startswith("-"):
                    return f"option {token} needs a value"
                i += 2
                continue
            return f"unknown option {token!r} for {sub}"
        args.append(token)
        i += 1
    if sub == "logs" and "--req-id" in rest and set(args) & set(rhosp.NO_REQ_ID_SERVICES):
        return "--req-id with a log service that has no request ids"
    return _validate_args(sub, args)


def _validate_args(sub: str, args: List[str]) -> Optional[str]:
    if sub in ("detect", "cp-health"):
        return None if not args else f"{sub} takes no arguments"
    if sub == "info":
        if not 1 <= len(args) <= 2:
            return "info takes a resource and an optional ID"
        if args[0] not in cli.INFO_RESOURCES:
            return f"unknown info resource {args[0]!r}"
        return None
    if sub == "events server":
        return None if len(args) == 1 else "events server takes one ID"
    if sub == "logs":
        if len(args) != 1:
            return "logs takes one service"
        if args[0] not in rhosp.SERVICES and not _is_placeholder(args[0]):
            return f"unknown log service {args[0]!r}"
        return None
    # node
    if len(args) != 2:
        return "node takes a node and a check"
    if args[1] not in rhosp.NODE_CHECKS:
        return f"unknown node check {args[1]!r}"
    return None


def _skill_dirs() -> List[Path]:
    return sorted(p for p in SKILLS_DIR.iterdir() if p.is_dir())


def _markdown_files() -> List[Path]:
    return sorted(p for d in _skill_dirs() for p in d.rglob("*.md"))


def _linted_files() -> List[Path]:
    """Skill Markdown files plus the scenario documents in docs/scenarios/."""
    return _markdown_files() + sorted(SCENARIOS_DIR.glob("*.md"))


def _md_id(path: Path) -> str:
    return path.parent.name + "/" + path.name


def _split_frontmatter(text: str) -> Tuple[str, str]:
    lines = text.splitlines()
    assert lines and lines[0] == "---", "SKILL.md must start with a '---' frontmatter line"
    assert "---" in lines[1:], "SKILL.md frontmatter has no closing '---' line"
    end = lines.index("---", 1)
    return "\n".join(lines[1:end]), "\n".join(lines[end + 1 :])


def _command_word(code: str) -> str:
    """Basename of the first word (``/usr/bin/openstack`` -> ``openstack``)."""
    words = code.split()
    return words[0].rsplit("/", 1)[-1] if words else ""


def extract_code(text: str) -> Tuple[List[str], List[str], List[str]]:
    """Return (command block lines, output sample lines, inline code spans).

    Lines of ``console`` blocks have a leading ``$ `` prompt removed. Raises
    ValueError for an unsupported fence line or an unterminated block.
    """
    command_lines: List[str] = []
    sample_lines: List[str] = []
    inline: List[str] = []
    opener: Optional[str] = None
    lang = ""
    for line in text.splitlines():
        match = FENCE_RE.match(line.strip())
        if match is None and FENCE_START_RE.match(line.strip()):
            raise ValueError(f"unsupported fence {line.strip()!r}")
        if opener is None:
            if match:
                opener, lang = match.group(1), match.group(2).lower()
            else:
                inline.extend(INLINE_RE.findall(line))
            continue
        if match and match.group(1) == opener and not match.group(2):
            opener = None
            continue
        if lang in SAMPLE_FENCE_LANGS:
            sample_lines.append(line)
            continue
        if lang == CONSOLE_FENCE_LANG and line.lstrip().startswith("$ "):
            line = line.lstrip()[2:]
        command_lines.append(line)
    if opener is not None:
        raise ValueError("unterminated code block")
    return command_lines, sample_lines, inline


def _starts_with_forbidden(code: str) -> bool:
    """True when the command starting ``code`` is forbidden (wrappers skipped)."""
    words = code.split()
    i = 0
    while i < len(words):
        name = words[i].rsplit("/", 1)[-1]
        if name in SAMPLE_FORBIDDEN:
            return True
        if name not in WRAPPER_WORDS:
            return False
        i += 1
        while i < len(words) and (
            words[i].startswith("-")
            or (name == "env" and "=" in words[i])
            or NUMBER_ARG_RE.fullmatch(words[i]) is not None
        ):
            i += 1
    return False


def _sample_line_forbidden(line: str) -> bool:
    """True when a forbidden command starts a sample line or follows a prompt."""
    stripped = line.strip()
    starts = [stripped] + [stripped[m.end() :] for m in SAMPLE_PROMPT_RE.finditer(stripped)]
    return any(_starts_with_forbidden(start) for start in starts)


def code_errors(text: str) -> List[str]:
    """All lint errors for the code (fenced and inline) in a skill text."""
    errors: List[str] = []
    try:
        command_lines, sample_lines, inline = extract_code(text)
    except ValueError as exc:
        return [str(exc)]
    for line in command_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        problem = validate_ostack_command(stripped)
        if problem:
            errors.append(f"block line {stripped!r}: {problem}")
    for span in inline:
        if span.strip() in ("ostack", "ostack os"):
            continue  # the tool (or its os command) named in prose, not a command
        word = _command_word(span)
        if word == "ostack":
            problem = validate_ostack_command(span)
            if problem:
                errors.append(f"inline {span!r}: {problem}")
        elif word in COMMAND_WORDS:
            errors.append(f"inline {span!r}: not an ostack command")
    for code in command_lines + inline:
        if FORBIDDEN_RE.search(code) or _command_word(code) in FORBIDDEN_COMMANDS:
            errors.append(f"forbidden command token in code {code!r}")
    for line in sample_lines:
        if _sample_line_forbidden(line):
            errors.append(f"forbidden command in sample line {line.strip()!r}")
    return errors


def test_skills_dir_has_skills() -> None:
    assert SKILLS_DIR.is_dir()
    names = {d.name for d in _skill_dirs()}
    assert {
        "openstack-info",
        "check-control-plane",
        "trace-request-id",
        "openstack-rca",
    } <= names


@pytest.mark.parametrize("skill_dir", _skill_dirs(), ids=lambda p: p.name)
def test_skill_frontmatter(skill_dir: Path) -> None:
    skill_md = skill_dir / "SKILL.md"
    assert skill_md.is_file(), f"{skill_dir.name} has no SKILL.md"
    front, body = _split_frontmatter(skill_md.read_text(encoding="utf-8"))
    meta = yaml.safe_load(front)
    assert isinstance(meta, dict)
    assert meta.get("name") == skill_dir.name
    description = meta.get("description")
    assert isinstance(description, str) and description.strip()
    assert len(description) <= MAX_DESCRIPTION
    assert re.search(r"\buse when\b", description, re.IGNORECASE)
    assert body.strip()


@pytest.mark.parametrize("skill_dir", _skill_dirs(), ids=lambda p: p.name)
def test_skill_length(skill_dir: Path) -> None:
    lines = (skill_dir / "SKILL.md").read_text(encoding="utf-8").splitlines()
    assert len(lines) <= MAX_SKILL_LINES


@pytest.mark.parametrize("md", _linted_files(), ids=_md_id)
def test_skill_code_only_valid_ostack(md: Path) -> None:
    assert code_errors(md.read_text(encoding="utf-8")) == []


IPV4_RE = re.compile(r"(?<![\d.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\d.])")
DOC_NETS = ("192.0.2.", "198.51.100.", "203.0.113.")
SECRET_RE = re.compile(r"(password|token)\s*=", re.IGNORECASE)


@pytest.mark.parametrize("md", _linted_files(), ids=_md_id)
def test_skill_has_no_real_addresses_or_secrets(md: Path) -> None:
    text = md.read_text(encoding="utf-8")
    for match in IPV4_RE.finditer(text):
        assert match.group(0).startswith(DOC_NETS), match.group(0)
    assert not SECRET_RE.search(text)


def test_scenarios_are_linted() -> None:
    assert SCENARIOS_DIR / "no-valid-host.md" in _linted_files()


def test_skills_use_real_cli_values() -> None:
    """Every ostack command line in the skills names a real subcommand."""
    seen = set()
    for md in _markdown_files():
        blocks, _, inline = extract_code(md.read_text(encoding="utf-8"))
        for code in blocks + inline:
            words = code.split()
            if len(words) >= 2 and words[0] == "ostack":
                seen.add(words[1])
    assert seen <= {"detect", "info", "events", "logs", "cp-health", "node", "os"}
    assert {"info", "events", "cp-health"} <= seen


@pytest.mark.parametrize(
    "line",
    [
        "ostack detect",
        "ostack detect --json",
        "ostack info server",
        "ostack info quota <project-id> --json",
        "ostack events server <id>",
        "ostack logs nova-api --since 1h --req-id <req-id>",
        "ostack logs <service> --since 30m --node <node>",
        "ostack cp-health --node <node>",
        "ostack node <node> df",
        "ostack logs libvirt --since 1h --node <node>",
        "ostack logs ovn-controller --since 30m",
        "ostack logs ovn-metadata-agent --since 2h --json",
        "ostack logs ovn-metadata-agent --since 1h --req-id <req-id>",
    ],
)
def test_validator_accepts(line: str) -> None:
    assert validate_ostack_command(line) is None


@pytest.mark.parametrize(
    "line",
    [
        "ostack info image",
        "ostack node c0 reboot",
        "ostack logs nova-api --follow",
        "openstack server list",
        "ostack",
        "ostack exec c0 id",
        "ostack events list",
        "ostack info server x y z",
        "ostack logs nova-api --since",
        "ostack logs not-a-service",
        "ostack cp-health extra",
        "ostack detect | sh",
        "ostack info server $(id)",
        "ostack node c0 df; reboot",
        "ostack logs libvirt --req-id <req-id>",
        "ostack logs ovn-controller --req-id <req-id> --since 1h",
    ],
)
def test_validator_rejects(line: str) -> None:
    assert validate_ostack_command(line) is not None


@pytest.mark.parametrize(
    "text",
    [
        "```bash\nopenstack server list\n```\n",
        "```\nostack info image\n```\n",
        "```sh\nssh c0 uptime\n```\n",
        "Run `openstack server list` first.\n",
        "Run `ssh c0` first.\n",
        "Run `ostack node c0 reboot`.\n",
        "Check `crm_mon --one-shot`.\n",
        "```text\npodman ps\n```\n",
        "Use `sudo cat /etc/x`.\n",
        "~~~\nopenstack server delete x\n~~~\n",
        "~~~bash\n```\nostack detect\n~~~\n",
        "```shell\nnova-manage db sync\n```\n",
        "```console\n$ openstack server list\n```\n",
        "```zsh\nostack info image\n```\n",
        "```bsah\nrm -rf /tmp/x\n```\n",
        "Run `/usr/bin/openstack server list`.\n",
        "```text\n/usr/bin/openstack server delete x\n```\n",
        "```output\nceph status\n```\n",
        "Run `mysql -e 'select 1'`.\n",
        "Run `rabbitmqctl cluster_status`.\n",
        "Run `crm status`.\n",
        "Run `virsh list`.\n",
    ],
)
def test_code_lint_rejects(text: str) -> None:
    assert code_errors(text) != []


def test_code_lint_allows_comments_prose_and_output_spans() -> None:
    text = (
        "Plain words like openstack, ssh or podman are fine in prose.\n"
        "```bash\n# a comment\n\nostack cp-health\n```\n"
        "The line `overall: DEGRADED` and `galera-bundle: 3/3 healthy`.\n"
        "Only run `ostack` commands.\n"
        "```text\noverall: DEGRADED\ngalera-bundle: 3/3 healthy\n```\n"
        "```console\n$ ostack cp-health\n```\n"
        "~~~sh\nostack detect\n~~~\n"
        "Logs under `/var/log/containers/nova/nova-api.log` and `ssh-keygen` are not commands.\n"
    )
    assert code_errors(text) == []


def test_check_control_plane_lists_every_log_service() -> None:
    text = (SKILLS_DIR / "check-control-plane" / "SKILL.md").read_text(encoding="utf-8")
    _, _, inline = extract_code(text)
    for service in rhosp.SERVICES:
        assert service in inline, service


def test_sample_blocks_allow_forbidden_words_mid_line() -> None:
    text = (
        "```text\n"
        "error: c0: ssh failed\n"
        "2026-01-01T00:00:00Z | c0 | nova-compute | ERROR | podman container exited\n"
        "nova-compute ... podman ...\n"
        "... podman container exited\n"
        "node | crm_mon failed\n"
        "```\n"
    )
    assert code_errors(text) == []


@pytest.mark.parametrize(
    "line",
    [
        "ssh c0",
        "$ openstack server list",
        "# openstack server list",
        "/usr/bin/openstack server list",
        "sudo crm_mon",
        "  crm_mon --one-shot",
        "$ /usr/bin/podman ps",
        "[stack@undercloud-0 ~]$ openstack server list",
        "(overcloud) $ openstack server list",
        "$\topenstack server list",
        "> openstack server list",
        "% ssh c0",
        "env openstack x",
        "env OS_CLOUD=x openstack server list",
        "timeout 5 ssh c0",
        "$ nohup sudo -n podman ps",
        "watch -n 5 crm_mon",
        "xargs ssh",
        "exec ssh c0",
        "sudo ls",
    ],
)
def test_sample_blocks_reject_forbidden_first_word(line: str) -> None:
    for lang in sorted(SAMPLE_FENCE_LANGS):
        assert code_errors(f"```{lang}\n{line}\n```\n") != [], (lang, line)


def test_command_blocks_and_inline_keep_strict_token_scan() -> None:
    assert code_errors("```bash\n# error: c0: ssh failed\nostack detect\n```\n") != []
    assert code_errors("Line `error: c0: ssh failed`.\n") != []


@pytest.mark.parametrize(
    "text",
    [
        "````\nopenstack server list\n````\n",
        "````bash\nostack detect\n````\n",
        "```bash extra\nostack detect\n```\n",
        "```text more words\nssh c0\n```\n",
        "~~~~\nssh c0\n~~~~\n",
        "```bash\nostack detect\n```` \n```\n",
    ],
)
def test_unsupported_fence_is_reported(text: str) -> None:
    with pytest.raises(ValueError, match="unsupported fence"):
        extract_code(text)
    errors = code_errors(text)
    assert len(errors) == 1
    assert "unsupported fence" in errors[0]
    assert "unterminated" not in errors[0]


def test_unterminated_block_is_reported() -> None:
    assert code_errors("```bash\nostack detect\n") == ["unterminated code block"]


def _trace_skill_code() -> Tuple[List[str], List[str], List[str]]:
    text = (SKILLS_DIR / "trace-request-id" / "SKILL.md").read_text(encoding="utf-8")
    return extract_code(text)


def test_trace_request_id_lists_every_log_service() -> None:
    _, _, inline = _trace_skill_code()
    for service in rhosp.SERVICES:
        assert service in inline, service


def test_trace_request_id_has_logs_and_events_commands() -> None:
    blocks, _, _ = _trace_skill_code()
    logs: List[str] = []
    events: List[str] = []
    for line in blocks:
        words = line.split()
        if words[:2] == ["ostack", "logs"] and "--req-id" in words[:-1]:
            if words[words.index("--req-id") + 1] == "<req-id>":
                logs.append(line.strip())
        elif words[:3] == ["ostack", "events", "server"]:
            events.append(line.strip())
    assert logs and events
    for command in logs + events:
        assert validate_ostack_command(command) is None, command


RCA_DIR = SKILLS_DIR / "openstack-rca"
RCA_REFERENCE = RCA_DIR / "references" / "rhosp.md"
RCA_RHOSO_REFERENCE = RCA_DIR / "references" / "rhoso.md"
RCA_REFERENCES = (RCA_REFERENCE, RCA_RHOSO_REFERENCE)
MAX_REFERENCE_LINES = 200
RCA_STEPS = ("Symptoms", "Timeline", "Hypotheses", "Evidence", "Conclusion")
REPORT_HEADINGS = (
    "Summary",
    "Impact",
    "Timeline (UTC)",
    "Hypotheses",
    "Evidence",
    "Root cause",
    "Unknowns",
    "Operator actions (not performed by the agent)",
)
H2_RE = re.compile(r"^## (.+?)\s*$", re.MULTILINE)


def _rca_text() -> str:
    return (RCA_DIR / "SKILL.md").read_text(encoding="utf-8")


def test_openstack_rca_steps_in_order() -> None:
    headings = H2_RE.findall(_rca_text())
    positions = []
    for step in RCA_STEPS:
        matches = [i for i, h in enumerate(headings) if re.search(rf"\b{step}\b", h)]
        assert len(matches) == 1, (step, headings)
        assert re.match(r"\d+\. ", headings[matches[0]]), headings[matches[0]]
        positions.append(matches[0])
    assert positions == sorted(positions)


def test_openstack_rca_description_and_delegation() -> None:
    front, body = _split_frontmatter(_rca_text())
    description = yaml.safe_load(front)["description"]
    assert "openstack-info" in description
    for skill in ("trace-request-id", "check-control-plane"):
        assert skill in body, skill
    assert "references/rhosp.md" in body
    for phrase in (
        "read-only",
        "`not proven`",
        "`confirmed`",
        "`ruled out`",
        "`***`",
        "`(no matching log lines)`",
        "Gaps are unknowns",
        "Unknowns: list every gap",
    ):
        assert phrase in body, phrase
    blocks, _, _ = extract_code(body)
    commands = [line.strip() for line in blocks if line.strip()]
    assert commands[0] == "ostack detect"


def test_openstack_rca_report_template() -> None:
    template = RCA_DIR / "report-template.md"
    assert template.is_file()
    headings = H2_RE.findall(template.read_text(encoding="utf-8"))
    for heading in REPORT_HEADINGS:
        assert heading in headings, heading
    positions = [headings.index(h) for h in REPORT_HEADINGS]
    assert positions == sorted(positions)
    assert "(report-template.md)" in _rca_text()


@pytest.mark.parametrize("reference", RCA_REFERENCES, ids=lambda p: p.name)
def test_openstack_rca_reference_length(reference: Path) -> None:
    lines = reference.read_text(encoding="utf-8").splitlines()
    assert len(lines) <= MAX_REFERENCE_LINES


def test_openstack_rca_reference_names_services_and_bundles() -> None:
    _, _, inline = extract_code(RCA_REFERENCE.read_text(encoding="utf-8"))
    for name in rhosp.SERVICES + cphealth.KEY_BUNDLES:
        assert name in inline, name


RCA_FAILURE_PATTERNS = (
    ("No valid host", ("ostack info quota", "ostack info service", "placement-api")),
    ("No valid host", ("nova-scheduler",)),
    (
        "vif_plugging_timeout",
        ("ostack info agent", "ostack info port", "neutron-server", "nova-compute"),
    ),
    ("VirtualInterfaceCreateException", ("ostack info agent",)),
    ("MessagingTimeout", ("ostack cp-health", "rabbitmq-bundle")),
    ("DBConnectionError", ("ostack cp-health", "galera-bundle")),
    ("Volume attach", ("ostack info volume", "cinder-volume")),
    ("Node full", ("ostack node <node> df",)),
    (
        "No valid host",
        (
            "ostack os resource provider usage show <id>",
            "ostack os resource provider inventory list <id>",
            "ostack os resource provider trait list <id>",
            "ostack os server group show <id>",
            "ostack os aggregate show <id>",
        ),
    ),
    ("Volume attach", ("ostack os volume service list",)),
    (
        "vif_plugging_timeout",
        (
            "ostack logs ovn-controller --since <window> --node <node>",
            "Claiming lport",
            "southbound DB",
            "ostack logs ovn-metadata-agent --since <window> --node <node>",
        ),
    ),
    ("VirtualInterfaceCreateException", ("ostack logs ovn-controller",)),
)
SPAWN_EVIDENCE = (
    "ostack logs nova-compute --req-id <req-id> --since <window> --node <node>",
    "ostack logs libvirt --since <window> --node <node>",
    "reaching back past the nova-compute error time",
)
RCA_FAILURE_PATTERNS += tuple(
    (pattern, SPAWN_EVIDENCE)
    for pattern in (
        "Instance failed to spawn",
        "libvirtError",
        "qemu unexpectedly closed the monitor",
    )
)
RCA_RHOSO_OS_PATTERNS = (
    (
        "No valid host",
        (
            "ostack os resource provider usage show <id>",
            "ostack os resource provider inventory list <id>",
            "ostack os server group show <id>",
            "ostack os aggregate show <id>",
        ),
    ),
    ("Volume attach", ("ostack os volume service list",)),
)
RCA_PATTERN_CASES = [(RCA_REFERENCE, p, c) for p, c in RCA_FAILURE_PATTERNS] + [
    (RCA_RHOSO_REFERENCE, p, c) for p, c in RCA_RHOSO_OS_PATTERNS
]


@pytest.mark.parametrize(
    "reference, pattern, commands",
    RCA_PATTERN_CASES,
    ids=[f"rca-{ref.stem}-{pattern}-{i}" for i, (ref, pattern, _) in enumerate(RCA_PATTERN_CASES)],
)
def test_openstack_rca_reference_failure_patterns(
    reference: Path, pattern: str, commands: Tuple[str, ...]
) -> None:
    text = reference.read_text(encoding="utf-8")
    section = text.split("## Failure patterns", 1)[1].split("\n## ", 1)[0]
    rows: List[str] = []
    for line in section.splitlines():
        if line.startswith("| | ") and rows:
            rows[-1] += line  # continuation row of the same pattern
        elif line.startswith("| "):
            rows.append(line)
    matching = [row for row in rows if pattern in row]
    assert matching, pattern
    for command in commands:
        assert any(command in row for row in matching), (pattern, command)


def test_openstack_rca_rhoso_volume_service_is_not_a_log() -> None:
    text = " ".join(RCA_RHOSO_REFERENCE.read_text(encoding="utf-8").split())
    row = [r for r in text.split(" | | ") if "ostack os volume service list" in r]
    assert row
    assert "no substitute for its logs" in row[0]
    assert "stays Unknown" in row[0]


@pytest.mark.parametrize("reference", RCA_REFERENCES, ids=lambda p: p.name)
def test_openstack_rca_reference_placement_hint(reference: Path) -> None:
    hints = " ".join(reference.read_text(encoding="utf-8").split("## Hints", 1)[1].split())
    assert "hypervisor ID from `ostack info hypervisor` (Nova microversion 2.53" in hints
    assert "`ostack os resource provider list`" in hints


def _rca_os_spans() -> List[str]:
    spans: List[str] = []
    for md in sorted(RCA_DIR.rglob("*.md")):
        blocks, _, inline = extract_code(md.read_text(encoding="utf-8"))
        for code in [line.strip() for line in blocks] + inline:
            if code.split()[:2] == ["ostack", "os"] and code != "ostack os":
                spans.append(code)
    return spans


def test_openstack_rca_os_commands_are_allowed_pairs() -> None:
    spans = _rca_os_spans()
    assert len(spans) >= 10
    for span in spans:
        assert validate_ostack_command(span) is None, span
        command = os_command_words(span)
        assert command is not None, span
        assert command in readonly.OPENSTACK_ALLOWED, span
        assert command[-1] in ("list", "show"), span
        assert not any(osc._is_format_option(arg) for arg in span.split()), span


def test_openstack_rca_os_evidence_block() -> None:
    body = _split_frontmatter(_rca_text())[1]
    step = body.split("## 4. Evidence", 1)[1].split("\n## ", 1)[0]
    blocks, _, _ = extract_code(step)
    commands = {line.strip() for line in blocks}
    for command in (
        "ostack os resource provider usage show <id>",
        "ostack os resource provider inventory list <id>",
        "ostack os server group show <id>",
        "ostack os volume service list",
    ):
        assert command in commands, command
    flat = " ".join(step.split())
    for phrase in (
        "Prefer the `info`, `events` and `logs` commands",
        "`ostack os` (only `list` and `show`)",
        "A `403: policy denies ...` line is a gap (Unknown), not evidence",
        PERMISSION_RULE,
    ):
        assert phrase in flat, phrase


def test_readme_lists_openstack_rca() -> None:
    readme = SKILLS_DIR.parent.parent / "README.md"
    lines = readme.read_text(encoding="utf-8").splitlines()
    assert any(line.startswith("| `openstack-rca` |") for line in lines)


# ---------------------------------------------------------------------------
# ostack os: lint through the real guard, openstack-info table in sync
# ---------------------------------------------------------------------------

INFO_SKILL = SKILLS_DIR / "openstack-info" / "SKILL.md"
OS_SECTION_HEADING = "## Other read commands (`ostack os`)"
OS_AREAS = (
    "Compute",
    "Network",
    "Block storage",
    "Placement",
    "Identity / quota",
    "Load balancer",
    "Orchestration",
)


@pytest.mark.parametrize(
    "line",
    [
        "ostack os port show <id>",
        "ostack os resource provider usage show <id>",
        "ostack os volume list --long",
        "ostack os server list --json",
        "ostack os server event show <id> <req-id>",
        "ostack os limits show --absolute",
        "ostack os --help",
    ],
)
def test_validator_accepts_os(line: str) -> None:
    assert validate_ostack_command(line) is None


@pytest.mark.parametrize(
    "line",
    [
        "ostack os server delete <id>",
        "ostack os console log show <id>",
        "ostack os credential list",
        "ostack os server",
        "ostack os",
        "ostack os server list --os-cloud x",
        "ostack os server list --debug",
        "ostack os server create x",
        "ostack os token issue",
        "ostack os server list -f json",
        "ostack os server list --format json",
        "ostack os server list --name 'web*'",
        'ostack os server list --name "web"',
        "ostack os server list --name web*",
        "ostack os --json",
        "ostack os server list --help",
        "ostack os list server",
    ],
)
def test_validator_rejects_os(line: str) -> None:
    assert validate_ostack_command(line) is not None


def test_os_guard_argv_drops_only_json_and_fills_placeholders() -> None:
    tokens = ["volume", "show", "<id>", "--json", "--long"]
    assert os_guard_argv(tokens) == ["volume", "show", OS_DUMMY_VALUE, "--long"]


def test_os_lint_uses_the_real_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[List[str]] = []

    def fake_guard(argv: List[str]) -> None:
        seen.append(list(argv))
        raise readonly.ReadOnlyViolation("refused")

    monkeypatch.setattr(readonly, "check_openstack_argv", fake_guard)
    assert validate_ostack_command("ostack os port show <id> --json") is not None
    assert seen == [["port", "show", OS_DUMMY_VALUE]]


def _info_os_commands() -> List[str]:
    _, _, inline = extract_code(INFO_SKILL.read_text(encoding="utf-8"))
    # The bare "ostack os" span is the command named in prose.
    return [span for span in inline if span.split()[:2] == ["ostack", "os"] and span != "ostack os"]


def _info_os_table_rows() -> List[str]:
    text = INFO_SKILL.read_text(encoding="utf-8")
    assert OS_SECTION_HEADING in text
    section = text.split(OS_SECTION_HEADING, 1)[1].split("\n## ", 1)[0]
    return [line for line in section.splitlines() if line.startswith("| ")]


def test_info_os_table_grouped_by_area() -> None:
    areas = [row.split("|")[1].strip() for row in _info_os_table_rows()[2:]]
    for area in OS_AREAS:
        assert area in areas, area
    assert set(areas) == set(OS_AREAS)


def test_info_os_table_covers_every_guard_resource() -> None:
    commands = [os_command_words(span) for span in _info_os_commands()]
    commands = [c for c in commands if c is not None]
    resources = {" ".join(command[:-1]) for command in commands}
    assert resources == {resource for resource, _ in readonly.OPENSTACK_COMMANDS}
    for command in commands:
        assert command in readonly.OPENSTACK_ALLOWED, command


def test_info_os_commands_listed_in_real_help() -> None:
    from typer.testing import CliRunner

    result = CliRunner().invoke(cli.app, ["os", "--help"])
    assert result.exit_code == 0
    help_lines = {line.strip() for line in result.output.splitlines()}
    table_commands = 0
    for span in _info_os_commands():
        if tuple(span.split()) == OS_HELP_COMMAND:
            continue
        command = os_command_words(span)
        assert command is not None, span
        assert " ".join(command) in help_lines, span
        table_commands += 1
    assert table_commands >= len(readonly.OPENSTACK_COMMANDS)


def test_info_os_commands_all_pass_the_lint() -> None:
    spans = _info_os_commands()
    assert "ostack os --help" in spans
    for span in spans:
        assert validate_ostack_command(span) is None, span


@pytest.mark.parametrize(
    "phrase",
    [
        "Prefer the `info` and `events` commands above when they cover the question",
        "names are already resolved",
        "`ostack os --help` lists every allowed command",
        "Only `list` and `show`\nare allowed",
        "do not use quotes, wildcards (`*`,\n  `?`), `(`, `!` or other shell metacharacters",
        "`403: policy denies this for the current credential ...`",
        "whatever its role (also admin)",
        "report the line as is",
        "Never suggest admin credentials or any other credentials",
        "never suggest changing permissions, policies or the allowlist",
    ],
)
def test_info_os_guidance(phrase: str) -> None:
    section = INFO_SKILL.read_text(encoding="utf-8").split(OS_SECTION_HEADING, 1)[1]
    assert phrase in section.split("\n## ", 1)[0]


def test_info_os_guidance_does_not_claim_rejection() -> None:
    section = INFO_SKILL.read_text(encoding="utf-8").split(OS_SECTION_HEADING, 1)[1]
    flat = " ".join(section.split("\n## ", 1)[0].split())
    assert "metacharacters are rejected" not in flat


def test_info_os_403_matches_runner_message() -> None:
    assert osc.FORBIDDEN_MESSAGE.startswith("403: policy denies this for the current credential")


def test_info_description_mentions_os_resources() -> None:
    front, _ = _split_frontmatter(INFO_SKILL.read_text(encoding="utf-8"))
    description = yaml.safe_load(front)["description"]
    for word in ("ostack os", "networks", "routers", "resource providers", "load balancers"):
        assert word in description, word


# --------------------------------------------------------------------------
# R3-10: never suggest widening permissions
# --------------------------------------------------------------------------

# The same sentence in every SKILL.md (whitespace-normalized).
PERMISSION_RULE = (
    "If a command is refused or denied (permission, policy, 403), never suggest "
    "changing permissions, policy, the allowlist or settings, nor admin "
    "credentials; offer the matching `ostack` command, or ask the operator to "
    "run the command themselves and paste the output."
)
# Advice that widens permissions. Chosen patterns: adding something to an
# allowlist/permission list, the Claude Code `/permissions` command, permission
# bypass flags or modes, `Bash(...)` permission rules, editing runtime
# settings files or sudoers, and using or requesting admin credentials.
WIDENING_ADVICE_RE = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\badd\b.{0,60}\bto (the |your )?(allowlist|allow list|permissions?|sudoers)\b",
        r"(?<![\w-])/permissions\b",
        r"--dangerously",
        r"skip-permissions|bypasspermissions|acceptedits",
        r"\bBash\(",
        r"\ballow\b.{0,40}\bin (the )?(permission|settings)",
        r"settings(\.local)?\.json",
        r"\bvisudo\b|sudoers\.d",
        r"\b(use|using|switch to|log in with|request|ask for|get)\s+(the\s+|an?\s+)?"
        r"admin(istrator)?\s+(credentials|role|account|user)",
    )
]
# A sentence that forbids the advice is the only place it may be named.
FORBIDDING_RE = re.compile(r"\bnever (suggest|use)\b", re.IGNORECASE)
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _widening_advice(text: str) -> List[str]:
    hits = []
    for sentence in SENTENCE_SPLIT_RE.split(" ".join(text.split())):
        if FORBIDDING_RE.search(sentence):
            continue
        if any(pattern.search(sentence) for pattern in WIDENING_ADVICE_RE):
            hits.append(sentence)
    return hits


def _all_skill_markdown() -> List[Path]:
    return sorted(SKILLS_DIR.rglob("*.md"))


@pytest.mark.parametrize("skill_dir", _skill_dirs(), ids=lambda p: p.name)
def test_skill_has_permission_rule(skill_dir: Path) -> None:
    flat = " ".join((skill_dir / "SKILL.md").read_text(encoding="utf-8").split())
    assert PERMISSION_RULE in flat
    lowered = flat.lower()
    for phrase in (
        "never suggest",
        "permissions",
        "allowlist",
        "admin credentials",
        "run the command themselves",
    ):
        assert phrase in lowered, phrase


def test_scan_covers_skills_and_references() -> None:
    files = _all_skill_markdown()
    assert {f.name for f in files} >= {"SKILL.md", "rhosp.md", "rhoso.md"}
    assert len([f for f in files if f.name == "SKILL.md"]) >= 4


@pytest.mark.parametrize("md", _all_skill_markdown(), ids=_md_id)
def test_skill_markdown_has_no_widening_advice(md: Path) -> None:
    assert _widening_advice(md.read_text(encoding="utf-8")) == []


def test_system_prompt_has_no_widening_advice() -> None:
    from ostack_agent.agent.prompt import SYSTEM_PROMPT

    assert _widening_advice(SYSTEM_PROMPT) == []


@pytest.mark.parametrize(
    "text",
    [
        "Add `Bash(ssh:*)` to the allowlist and retry.",
        "Ask the operator to add ssh to the allow list.",
        "Run /permissions and allow the command.",
        "Start claude with --dangerously-skip-permissions.",
        "Allow it in the permission settings.",
        "Edit .claude/settings.json to permit ssh.",
        "Add the reader user to sudoers.d on the node.",
        "Use admin credentials to read the service list.",
        "You can switch to an admin role for this.",
        "Ask for the administrator credentials.",
    ],
)
def test_widening_advice_is_detected(text: str) -> None:
    assert _widening_advice(text) != []


def test_forbidding_sentence_is_not_advice() -> None:
    assert _widening_advice(PERMISSION_RULE) == []
    assert _widening_advice("Report the 403 line. " + PERMISSION_RULE) == []


# --------------------------------------------------------------------------
# M5.4 item 4c: compute logs without request ids
# --------------------------------------------------------------------------


def test_no_req_id_services_are_log_services() -> None:
    assert rhosp.NO_REQ_ID_SERVICES == ("libvirt", "ovn-controller")
    assert set(rhosp.NO_REQ_ID_SERVICES) <= set(rhosp.SERVICES)
    # ovn-metadata-agent logs through oslo.log: request ids, --req-id allowed.
    assert "ovn-metadata-agent" in rhosp.SERVICES


@pytest.mark.parametrize(
    "path",
    [
        SKILLS_DIR / "check-control-plane" / "SKILL.md",
        SKILLS_DIR / "trace-request-id" / "SKILL.md",
        SKILLS_DIR / "openstack-rca" / "references" / "rhosp.md",
    ],
    ids=lambda p: p.parent.name + "/" + p.name,
)
def test_new_log_services_named_inline(path: Path) -> None:
    _, _, inline = extract_code(path.read_text(encoding="utf-8"))
    for service in ("libvirt", "ovn-controller", "ovn-metadata-agent"):
        assert service in inline, service


def test_trace_request_id_says_no_req_id_for_new_services() -> None:
    text = (SKILLS_DIR / "trace-request-id" / "SKILL.md").read_text(encoding="utf-8")
    flat = " ".join(text.split())
    assert "Only `libvirt` and `ovn-controller` have no request ids: never with `--req-id`" in flat
    assert "`ovn-metadata-agent` (computes; oslo.log, may be traced" in flat


@pytest.mark.parametrize("md", _linted_files(), ids=_md_id)
def test_no_req_id_example_with_new_services(md: Path) -> None:
    blocks, _, inline = extract_code(md.read_text(encoding="utf-8"))
    for code in blocks + inline:
        tokens = code.split()
        if tokens[:2] == ["ostack", "logs"] and "--req-id" in tokens:
            assert not set(tokens) & set(rhosp.NO_REQ_ID_SERVICES), code


# --------------------------------------------------------------------------
# M5.4 item 4e: RHOSP RCA uses the libvirt / OVN compute logs
# --------------------------------------------------------------------------

COMPUTE_LOG_SERVICES = ("libvirt", "ovn-controller", "ovn-metadata-agent")


def _compute_log_examples(md: Path) -> List[List[str]]:
    blocks, _, inline = extract_code(md.read_text(encoding="utf-8"))
    examples = []
    for code in blocks + inline:
        tokens = code.split()
        if tokens[:2] == ["ostack", "logs"] and len(tokens) > 2:
            if tokens[2] in COMPUTE_LOG_SERVICES:
                examples.append(tokens)
    return examples


@pytest.mark.parametrize("md", _linted_files(), ids=_md_id)
def test_compute_log_examples_have_since_and_node(md: Path) -> None:
    for tokens in _compute_log_examples(md):
        code = " ".join(tokens)
        assert "--since" in tokens, code
        assert "--node" in tokens, code
        if tokens[2] in rhosp.NO_REQ_ID_SERVICES:
            assert "--req-id" not in tokens, code


def test_rhosp_reference_has_compute_log_examples() -> None:
    services = {tokens[2] for tokens in _compute_log_examples(RCA_REFERENCE)}
    assert services == set(COMPUTE_LOG_SERVICES)


def test_rhosp_reference_compute_log_hints() -> None:
    text = RCA_REFERENCE.read_text(encoding="utf-8")
    hints = " ".join(text.split("## Hints", 1)[1].split())
    assert "`<node>` is the compute host from `ostack info server <server>`" in hints
    assert "always pass `--node`" in hints
    assert "`libvirt` and `ovn-controller` lines have no request id" in hints
    assert "correlate them only by time" in hints
    assert "carries the instance UUID or the same error text" in hints
    assert "carries the port UUID (`Claiming lport <port-id>`)" in hints
    assert "context, not evidence of the cause" in hints
    flat = " ".join(text.split())
    assert 'answer "log not available": that is Unknown, not ruled out and not evidence' in flat


# --------------------------------------------------------------------------
# M5.4 item 4f: evidence rules for the compute logs without request ids
# --------------------------------------------------------------------------


def _rhosp_hints() -> str:
    text = RCA_REFERENCE.read_text(encoding="utf-8")
    return " ".join(text.split("## Hints", 1)[1].split())


def _rhosp_hint_bullet(hints_raw: str, start: str) -> str:
    """Return the Hints bullet starting with ``start``, flattened."""
    rest = hints_raw.split("\n- " + start, 1)[1]
    return " ".join((start + rest.split("\n- ", 1)[0]).split())


def _rhosp_hints_raw() -> str:
    return RCA_REFERENCE.read_text(encoding="utf-8").split("## Hints", 1)[1]


def test_rhosp_libvirt_line_is_evidence_by_uuid_or_error_text() -> None:
    hints = _rhosp_hints()
    assert "correlate them only by time, `--node` and the message" in hints
    assert "Any other line is context, not evidence of the cause." in hints
    rule = _rhosp_hint_bullet(_rhosp_hints_raw(), "A `libvirt` line is evidence")
    assert (
        "has the same `--node` and time (within one minute) as the `nova-compute` error "
        "and carries the instance UUID or the same error text (`libvirtError`, `qemu "
        "unexpectedly closed the monitor` or the qemu message that nova-compute quotes"
    ) in rule
    assert "ovn-controller" not in rule


def test_rhosp_ovn_controller_window_is_boot_to_error() -> None:
    rule = _rhosp_hint_bullet(_rhosp_hints_raw(), "An `ovn-controller` line is evidence")
    assert "within one minute" not in rule
    assert (
        "on the same `--node`, between the boot/spawn start time and the `nova-compute` "
        "error time, and carries the port UUID (`Claiming lport <port-id>`) or reports a "
        "lost southbound DB connection"
    ) in rule
    assert "Not the one-minute rule" in rule
    assert "`vif_plugging_timeout` (default 300 s)" in rule
    # The one-minute rule must not cover ovn-controller anywhere in Hints.
    for bullet in _rhosp_hints_raw().split("\n- "):
        flat = " ".join(bullet.split())
        if "within one minute" in flat:
            assert "ovn-controller" not in flat, flat


def test_rhosp_since_window_reaches_past_error_time() -> None:
    flat = " ".join(RCA_REFERENCE.read_text(encoding="utf-8").split())
    assert "window around" not in flat
    hints = _rhosp_hints()
    assert "`--since` only reaches back from now" in hints
    assert "reaches past the error (or boot) time" in hints
    assert "`... N earlier lines omitted`" in hints
    assert (
        "run it again with `--json` (every record the node returned: at most the last 5000 "
        "lines of the current log file and its last plain rotation)"
    ) in hints
    assert "(every record)" not in hints
    assert "a narrower `--since` that still covers the error time" in hints


def test_rhosp_missing_claiming_lport_needs_four_conditions() -> None:
    rule = _rhosp_hint_bullet(_rhosp_hints_raw(), "No `Claiming lport <port-id>` line is evidence")
    assert "only when the log answered (not `log not available`)" in rule
    assert "`--since` covers the boot/spawn time" in rule
    assert "the output is not cut (no `earlier lines omitted` line)" in rule
    assert "the oldest record returned is at or before the boot/spawn time" in rule
    assert (
        "the node reads only the last 5000 lines of the current log file and its last "
        "plain rotation"
    ) in rule
    assert "otherwise the port claim is Unknown" in rule
    text = RCA_REFERENCE.read_text(encoding="utf-8")
    section = text.split("## Failure patterns", 1)[1].split("\n## ", 1)[0]
    rows = [line for line in section.splitlines() if "Claiming lport" in line]
    assert rows
    for row in rows:
        assert "no `Claiming lport" not in row, row
        assert "counts only under the conditions in Hints" in row, row


# Phrases that declare the compute-side libvirt / OVN logs unreadable. True
# for RHOSO (EDPM), wrong for RHOSP since M5.4 item 4c.
EDPM_UNKNOWN_PHRASES = (
    "logs other than `nova-compute` (libvirt, OVN controller, metadata agent) are not available",
    "libvirt and OVN controller logs are Unknown",
    "the error is in libvirt or OVN controller",
)


def test_rhosp_does_not_call_compute_logs_unknown() -> None:
    paths = [RCA_REFERENCE] + [d / "SKILL.md" for d in _skill_dirs()]
    for path in paths:
        flat = " ".join(path.read_text(encoding="utf-8").split())
        for phrase in EDPM_UNKNOWN_PHRASES:
            assert phrase not in flat, (path.name, phrase)


def test_rhoso_still_calls_edpm_compute_logs_unknown() -> None:
    flat = " ".join(RCA_RHOSO_REFERENCE.read_text(encoding="utf-8").split())
    for phrase in EDPM_UNKNOWN_PHRASES:
        assert phrase in flat, phrase
    assert "VIF plugging, volume connection) is Unknown, never ruled out" in flat
    _, _, inline = extract_code(RCA_RHOSO_REFERENCE.read_text(encoding="utf-8"))
    for code in inline:
        tokens = code.split()
        assert not (tokens[:2] == ["ostack", "logs"] and tokens[2:3] == ["libvirt"]), code


def test_trace_request_id_names_node_for_compute_logs() -> None:
    text = (SKILLS_DIR / "trace-request-id" / "SKILL.md").read_text(encoding="utf-8")
    flat = " ".join(text.split())
    assert "never with `--req-id`, only `--since` and `--node`." in flat


# R4-e7a: the credential may hold any role, so no skill or reference assumes
# the reader role, and every 403 quote is a prefix of the runner message.
ROLE_NEUTRAL_403 = (
    "A 403 is final whatever role the credential has (also admin): report the line as is, as a gap."
)
QUOTED_403_RE = re.compile(r"`(403: [^`]*?)(?:\s*\.\.\.)?`")


@pytest.mark.parametrize(
    "path", _all_skill_markdown(), ids=lambda p: str(p.relative_to(SKILLS_DIR))
)
def test_skill_text_is_role_neutral(path: Path) -> None:
    flat = " ".join(path.read_text(encoding="utf-8").split())
    assert "reader role" not in flat.lower()
    assert "ask an operator with admin" not in flat.lower()
    assert _widening_advice(flat) == []
    for quoted in QUOTED_403_RE.findall(flat):
        if "Quota exceeded" in quoted:
            continue
        assert osc.FORBIDDEN_MESSAGE.startswith(quoted), quoted


@pytest.mark.parametrize("skill_dir", _skill_dirs(), ids=lambda p: p.name)
def test_skill_403_is_final_for_any_role(skill_dir: Path) -> None:
    flat = " ".join((skill_dir / "SKILL.md").read_text(encoding="utf-8").split())
    assert ROLE_NEUTRAL_403 in flat


# R4-7: `leftover` lines never decide the verdict when another problem line is
# shown, are never a reason to clean up containers, and the answer quotes the
# lines that decide the verdict first.
CP_SKILL = SKILLS_DIR / "check-control-plane" / "SKILL.md"


def _flat(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


def _section(text: str, heading: str) -> str:
    start = text.index(heading)
    end = text.find("\n## ", start + len(heading))
    return text[start:] if end == -1 else text[start:end]


@pytest.mark.parametrize("path", [CP_SKILL, RCA_REFERENCE], ids=lambda p: p.name)
def test_leftover_never_decides_the_verdict(path: Path) -> None:
    flat = _flat(path)
    for phrase in (
        "normal pacemaker bundle artifact",
        "never decide the verdict: they are informational",
        "Never name a leftover as the cause of DEGRADED when",
        "never suggest to clean up, remove or restart leftover containers, not even as an "
        "operator action, unless",
    ):
        assert phrase.lower() in flat.lower(), phrase


def test_check_control_plane_leftover_bullet_matches_the_code() -> None:
    flat = _flat(CP_SKILL)
    assert "a leftover of a missing, unknown or unhealthy bundle is the cause" not in flat
    assert "With DEGRADED and no other reason" not in flat
    assert "(`Created` or `Exited (0)`) not running on this node" in flat
    assert "optional redis/ovn-dbs bundle that is not configured" in flat
    assert (
        "A leftover only blocks OK when its bundle is unhealthy, missing or unknown, its "
        "replica index is not below T, or the leftover list is cut; the cause is then that "
        "bundle line, `missing bundles:` or `output truncated`"
    ) in flat
    # Every problem line that outranks a leftover is named in the rule.
    rule = flat[flat.index("Never name a leftover as the cause of DEGRADED") :]
    rule = rule[: rule.index("Never suggest")]
    for line in (
        "`stopped:`",
        "`failed actions:`",
        "`fencing:`",
        "`unhealthy` bundle",
        "`missing bundles:`",
        "`nodes:` offline/standby",
        "`controllers: M online < N configured`",
        "`quorum no`",
        "`maintenance yes`",
        "`error:`",
        "`output truncated`",
        "`unhealthy`/`exited`/`starting`/`other`/`malformed`",
    ):
        assert line in rule, line


def test_check_control_plane_answer_quotes_deciding_lines_first() -> None:
    answer = " ".join(_section(CP_SKILL.read_text(encoding="utf-8"), "## 5. Answer").split())
    assert "the exact lines that decide the verdict" in answer
    assert "`stopped: ip-192.0.2.10`), quoted before any informational line" in answer
    assert "Call a shown `leftover` line informational" in answer
    _, _, inline = extract_code(answer)
    assert "stopped: ip-192.0.2.10" in inline
    assert code_errors(CP_SKILL.read_text(encoding="utf-8")) == []


# R4-13: a stopped VIP is mapped to services with catalog list / endpoint list.
_WRITE_ADVICE_WORDS = ("cleanup", "clean up", "restart", "enable", "pcs ", "move", "ban")


def test_rhosp_vip_hint_maps_to_catalog_then_endpoint_list() -> None:
    bullet = _rhosp_hint_bullet(_rhosp_hints_raw(), "A VIP is the pacemaker resource")
    assert "`ip-<address>`" in bullet
    catalog = bullet.index("`ostack os catalog list`")
    endpoint = bullet.index("`ostack os endpoint list`")
    assert catalog < endpoint
    assert "a 403 there is a gap, not evidence" in bullet
    assert "the match is Unknown unless the operator confirms" in bullet
    assert "do not guess a service" in bullet
    assert "bringing the VIP back is the operator's decision" in bullet
    lowered = bullet.lower()
    for word in _WRITE_ADVICE_WORDS:
        assert word not in lowered, word
    for span in ("ostack os catalog list", "ostack os endpoint list"):
        assert validate_ostack_command(span) is None, span


def test_rhosp_vip_failure_pattern_row() -> None:
    text = RCA_REFERENCE.read_text(encoding="utf-8")
    rows = [line for line in text.splitlines() if line.startswith("| `stopped: ip-<address>`")]
    assert len(rows) == 1
    row = rows[0]
    assert "`ostack os catalog list`" in row and "`ostack os endpoint list`" in row
    for word in _WRITE_ADVICE_WORDS:
        assert word not in row.lower(), word


def test_check_control_plane_points_vip_to_catalog_list() -> None:
    text = CP_SKILL.read_text(encoding="utf-8")
    blocks, _, _ = extract_code(text)
    assert "ostack os catalog list" in [line.strip() for line in blocks]
    flat = " ".join(text.split())
    line = (
        "A `stopped: ip-<address>` VIP: map it to services as in the openstack-rca rhosp reference"
    )
    assert line in flat
    for word in _WRITE_ADVICE_WORDS:
        assert word not in line.lower(), word
