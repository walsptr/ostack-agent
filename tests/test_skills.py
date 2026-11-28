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

from ostack_agent import cli
from ostack_agent.platform import rhosp

SKILLS_DIR = Path(__file__).resolve().parent.parent / ".claude" / "skills"
MAX_SKILL_LINES = 150
MAX_DESCRIPTION = 1024

FENCE_RE = re.compile(r"^(```|~~~)(\S*)\s*$")
# Fenced blocks in these languages are output samples, not commands: they are
# only scanned for forbidden command tokens. Every other language (none, bash,
# sh, shell, console, zsh, typos, ...) is validated line by line.
SAMPLE_FENCE_LANGS = frozenset(("text", "output", "yaml", "json"))
CONSOLE_FENCE_LANG = "console"
INLINE_RE = re.compile(r"`([^`\n]+)`")
PLACEHOLDER_RE = re.compile(r"^<[a-z0-9-]+>$")
PLACEHOLDER_ANY_RE = re.compile(r"<[a-z0-9-]+>")
SHELL_META_RE = re.compile(r"[|;&$`<>()\\*?{}\[\]!]")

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
    "info": ((), ("--json",)),
    "events server": ((), ("--json",)),
    "logs": (("--req-id", "--since", "--node"), ("--json",)),
    "cp-health": (("--node",), ("--json",)),
    "node": ((), ("--json",)),
}


def _is_placeholder(token: str) -> bool:
    return bool(PLACEHOLDER_RE.match(token))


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

    Lines of ``console`` blocks have a leading ``$ `` prompt removed.
    """
    command_lines: List[str] = []
    sample_lines: List[str] = []
    inline: List[str] = []
    opener: Optional[str] = None
    lang = ""
    for line in text.splitlines():
        match = FENCE_RE.match(line.strip())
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
    assert opener is None, "unterminated code block"
    return command_lines, sample_lines, inline


def code_errors(text: str) -> List[str]:
    """All lint errors for the code (fenced and inline) in a skill text."""
    errors: List[str] = []
    command_lines, sample_lines, inline = extract_code(text)
    for line in command_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        problem = validate_ostack_command(stripped)
        if problem:
            errors.append(f"block line {stripped!r}: {problem}")
    for span in inline:
        if span.strip() == "ostack":
            continue  # the tool name in prose, not a command
        word = _command_word(span)
        if word == "ostack":
            problem = validate_ostack_command(span)
            if problem:
                errors.append(f"inline {span!r}: {problem}")
        elif word in COMMAND_WORDS:
            errors.append(f"inline {span!r}: not an ostack command")
    for code in command_lines + sample_lines + inline:
        if FORBIDDEN_RE.search(code) or _command_word(code) in FORBIDDEN_COMMANDS:
            errors.append(f"forbidden command token in code {code!r}")
    return errors


def test_skills_dir_has_skills() -> None:
    assert SKILLS_DIR.is_dir()
    names = {d.name for d in _skill_dirs()}
    assert {"openstack-info", "check-control-plane"} <= names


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


@pytest.mark.parametrize("md", _markdown_files(), ids=lambda p: p.parent.name + "/" + p.name)
def test_skill_code_only_valid_ostack(md: Path) -> None:
    assert code_errors(md.read_text(encoding="utf-8")) == []


IPV4_RE = re.compile(r"(?<![\d.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\d.])")
DOC_NETS = ("192.0.2.", "198.51.100.", "203.0.113.")
SECRET_RE = re.compile(r"(password|token)\s*=", re.IGNORECASE)


@pytest.mark.parametrize("md", _markdown_files(), ids=lambda p: p.parent.name + "/" + p.name)
def test_skill_has_no_real_addresses_or_secrets(md: Path) -> None:
    text = md.read_text(encoding="utf-8")
    for match in IPV4_RE.finditer(text):
        assert match.group(0).startswith(DOC_NETS), match.group(0)
    assert not SECRET_RE.search(text)


def test_skills_use_real_cli_values() -> None:
    """Every ostack command line in the skills names a real subcommand."""
    seen = set()
    for md in _markdown_files():
        blocks, _, inline = extract_code(md.read_text(encoding="utf-8"))
        for code in blocks + inline:
            words = code.split()
            if len(words) >= 2 and words[0] == "ostack":
                seen.add(words[1])
    assert seen <= {"detect", "info", "events", "logs", "cp-health", "node"}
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
    ],
)
def test_validator_accepts(line: str) -> None:
    assert validate_ostack_command(line) is None


@pytest.mark.parametrize(
    "line",
    [
        "ostack info flavor",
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
    ],
)
def test_validator_rejects(line: str) -> None:
    assert validate_ostack_command(line) is not None


@pytest.mark.parametrize(
    "text",
    [
        "```bash\nopenstack server list\n```\n",
        "```\nostack info flavor\n```\n",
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
        "```zsh\nostack info flavor\n```\n",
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
