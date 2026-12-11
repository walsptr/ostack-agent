"""Checks the example sudoers rules for operators (R4-e6) and their README part.

``runtime/sudoers-ostack-agent-operators.example`` lets a placeholder group
run only ``/home/ostack-agent/venv/bin/ostack-agent`` as ``ostack-agent``
with an explicit argument list; nothing installs it. These tests parse every
rule line, refuse anything that could open a shell or widen the rules, run
``visudo -cf`` on a copy when ``visudo`` is available (never on ``/etc``),
and bind the README commands to the rules.
"""

import fnmatch
import re
import shutil
import subprocess  # nosec B404 - test runs visudo with a fixed argv list
from pathlib import Path
from typing import List, Tuple

import pytest

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "runtime" / "sudoers-ostack-agent-operators.example"
README = ROOT / "README.md"
HEADING = "### Operator access without a shell as `ostack-agent`"
ANCHOR = "#operator-access-without-a-shell-as-ostack-agent"

GROUP = "%ostack-operators"
RUNAS = "(ostack-agent)"
COMMAND = "/home/ostack-agent/venv/bin/ostack-agent"
RULE_RE = re.compile(
    r"^(?P<who>\S+) (?P<host>\S+) = (?P<runas>\([^)]*\)) (?P<cmd>/\S+)(?: (?P<args>.*))?$"
)
EXPECTED_ARGS = [
    '""',
    "chat",
    "ask *",
    "status",
    "doctor",
    "doctor --json",
    "audit",
    "audit *",
    "--version",
]
WILDCARD_ARGS = ("ask *", "audit *")


def _text() -> str:
    return EXAMPLE.read_text(encoding="utf-8")


def _rule_lines() -> List[str]:
    lines = []
    for line in _text().splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            lines.append(line)
    return lines


def _comment_lines() -> List[str]:
    return [line for line in _text().splitlines() if line.strip().startswith("#")]


def _rules() -> List[Tuple[str, str, str, str, str]]:
    rules = []
    for line in _rule_lines():
        match = RULE_RE.match(line)
        assert match, line
        rules.append(
            (
                match.group("who"),
                match.group("host"),
                match.group("runas"),
                match.group("cmd"),
                match.group("args") or "",
            )
        )
    return rules


def _allowed_args() -> List[str]:
    return [args for _, _, _, _, args in _rules()]


# --- the example file -------------------------------------------------------


def test_example_exists_and_is_plain_ascii() -> None:
    raw = EXAMPLE.read_bytes()
    assert raw.endswith(b"\n")
    raw.decode("ascii")
    assert b"\r" not in raw and b"\t" not in raw


def test_every_line_is_a_comment_blank_or_rule() -> None:
    for line in _text().splitlines():
        stripped = line.strip()
        assert not stripped or stripped.startswith("#") or RULE_RE.match(line), line
    # No line continuation, alias or Defaults line: one rule per line.
    for line in _rule_lines():
        assert not line.rstrip().endswith("\\"), line
        assert "Defaults" not in line and "_Alias" not in line, line


def test_rules_are_exactly_the_expected_ones() -> None:
    rules = _rules()
    assert [args for *_, args in rules] == EXPECTED_ARGS
    for who, host, runas, cmd, _ in rules:
        assert who == GROUP
        assert host == "ALL"
        assert runas == RUNAS  # only ostack-agent, no ALL, no root, no ":" group
        assert cmd == COMMAND


def test_runas_is_only_the_agent_user() -> None:
    for _, _, runas, _, _ in _rules():
        assert ":" not in runas and "ALL" not in runas and "root" not in runas


def test_login_and_logout_are_not_allowed() -> None:
    for args in _allowed_args():
        first = args.split(" ", 1)[0]
        assert first not in ("login", "logout"), args
    assert "login" not in " ".join(_rule_lines())


def test_command_is_never_all_and_only_the_venv_entry_point() -> None:
    for line in _rule_lines():
        command_part = line.split(RUNAS, 1)[1]
        assert "ALL" not in command_part, line
        assert command_part.strip().startswith(COMMAND + " "), line
        assert command_part.count("/") == COMMAND.count("/"), line


@pytest.mark.parametrize(
    "word",
    ["NOPASSWD", "SETENV", "env_keep", "!env_reset", "secure_path", "NOEXEC", "EXEC:", "PASSWD:"],
)
def test_no_tag_or_defaults_word_anywhere(word: str) -> None:
    assert word not in _text()


@pytest.mark.parametrize(
    "word",
    [
        "runuser",
        "su",
        "sh",
        "bash",
        "zsh",
        "ksh",
        "csh",
        "tcsh",
        "fish",
        "dash",
        "sudoedit",
        "python",
        "python3",
        "claude",
        "vi",
        "vim",
        "env",
        "login",
        "logout",
    ],
)
def test_no_shell_or_other_program_in_rules(word: str) -> None:
    pattern = re.compile(r"(?<![\w-])" + re.escape(word) + r"(?![\w-])")
    for line in _rule_lines():
        assert not pattern.search(line), (word, line)
    # The words that open a shell or run another program are not even in the
    # comments (so nobody copies them into a rule).
    if word in ("runuser", "su", "sudoedit", "python", "claude", "bash"):
        for line in _comment_lines():
            assert not pattern.search(line), (word, line)


def test_no_tool_cli_ostack() -> None:
    assert not re.search(r"ostack(?![\w-])", _text())
    assert "bin/ostack " not in _text()


def test_wildcard_only_on_ask_and_audit() -> None:
    for args in _allowed_args():
        if args in WILDCARD_ARGS:
            assert args.count("*") == 1 and args.endswith(" *")
        else:
            assert "*" not in args and "?" not in args and "[" not in args, args
    for line in _comment_lines():
        assert "*" not in line, line
    assert _text().count("*") == len(WILDCARD_ARGS)


def test_no_relative_path_home_tilde_or_variable() -> None:
    text = _text()
    assert "~" not in text and "$" not in text and "`" not in text
    for _, _, _, cmd, args in _rules():
        assert cmd.startswith("/") and ".." not in cmd and "./" not in cmd
        assert "/" not in args, args


def test_no_real_ip_or_hostname() -> None:
    text = _text()
    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text)
    assert not re.search(r"\b[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{0,4}){2,}\b", text)
    # No dotted host or domain name (a sentence period is followed by a space).
    assert not re.search(r"[A-Za-z0-9-]+\.[A-Za-z][A-Za-z0-9-]*", text)


def test_example_is_not_installed_by_any_script() -> None:
    name = EXAMPLE.name
    for path in list((ROOT / "runtime").glob("*")) + list((ROOT / "node-wrapper").rglob("*")):
        if path.is_file() and path != EXAMPLE and path.suffix != ".pyc":
            assert name not in path.read_text(encoding="utf-8", errors="replace"), path


def _visudo() -> str:
    found = shutil.which("visudo")
    if found:
        return found
    for candidate in ("/usr/sbin/visudo", "/usr/bin/visudo"):
        if Path(candidate).is_file():
            return candidate
    return ""


def test_visudo_accepts_a_copy(tmp_path: Path) -> None:
    visudo = _visudo()
    if not visudo:
        pytest.skip("visudo is not installed on this host")
    copy = tmp_path / "ostack-agent-operators"
    copy.write_bytes(EXAMPLE.read_bytes())
    copy.chmod(0o440)
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, file in tmp_path
        [visudo, "-cf", str(copy)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


# --- the README ---------------------------------------------------------------


def _readme() -> str:
    return README.read_text(encoding="utf-8")


def _normalized(text: str) -> str:
    return " ".join(text.split())


def _subsection() -> str:
    text = _readme()
    start = text.index(HEADING)
    end = text.index("\n### ", start + len(HEADING))
    return text[start:end]


def test_readme_subsection_exists_once_and_links_the_example() -> None:
    text = _readme()
    assert text.count(HEADING) == 1
    part = _subsection()
    assert "(runtime/sudoers-ostack-agent-operators.example)" in part
    assert "`runtime/sudoers-ostack-agent-operators.example`" in part


def test_readme_later_release_sentence_is_gone() -> None:
    flat = _normalized(_readme())
    assert "later release (roadmap R4-e6)" not in flat
    assert "R4-e6" not in flat
    # The admin credential section and the TripleO note link the subsection.
    assert flat.count("(" + ANCHOR + ")") >= 2


SUBSECTION_PHRASES = (
    "Do not edit the tracked file in the checkout: copy it out to a root-owned file first",
    "install -m 0600 -o root -g root runtime/sudoers-ostack-agent-operators.example"
    " /root/ostack-agent-operators.sudoers",
    "visudo -cf /root/ostack-agent-operators.sudoers",
    "install -m 0440 -o root -g root /root/ostack-agent-operators.sudoers"
    " /etc/sudoers.d/ostack-agent-operators",
    "replace `ostack-operators` there with the name of a group of operators without root",
    "check what an operator really gets with `sudo -l -U <operator>`",
    "Host-wide `Defaults` in `/etc/sudoers`",
    "(for example `!env_reset` or a broad `env_keep`)",
    "can weaken the isolation, so check every operator with `sudo -l -U <operator>`",
    "an operator could create a new memory file there (such as the local variant of `CLAUDE.md`)"
    " or a file under `.claude/`",
    "may load as instructions in later sessions of every operator",
    "so the risk is misleading answers, not writes to the cloud",
    "restricting the `/export` directory is a planned follow-up",
    "no script installs it",
    "`login` and `logout` are not in it",
    "`sudo runuser -l ostack-agent`",
    "A shell as `ostack-agent` (also through `runuser -l`, `sudo -iu` or"
    " `sudo -u ostack-agent -s`)",
    "that shell is a cloud admin",
    "It only holds for operators without root",
    "Anyone with sudo to root can still become `ostack-agent`, including `stack`"
    " on a TripleO director",
    "`(root) NOPASSWD: ALL`",
    "default `env_reset` of sudo",
    "no `SETENV` tag",
    "no `NOPASSWD` tag",
    "`/export` in the chat writes a new `.md` file as `ostack-agent`",
    "at the path the operator chooses",
    "records the operator from the kernel login uid, which stays the real operator under sudo",
)


@pytest.mark.parametrize("phrase", SUBSECTION_PHRASES)
def test_readme_subsection_phrases(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_subsection())


SUDO_AS_AGENT_RE = re.compile(r"sudo\s+(?:-n\s+)?-i?u\s+ostack-agent\b(?P<rest>[^`\n]*)")


def _sudoers_allows(args: str) -> bool:
    for pattern in _allowed_args():
        if pattern == '""':
            if args == "":
                return True
        elif pattern.endswith(" *"):
            prefix = pattern[:-1]
            if args.startswith(prefix) and fnmatch.fnmatchcase(args, pattern):
                return True
        elif args == pattern:
            return True
    return False


def test_readme_sudo_as_agent_commands_match_the_example() -> None:
    text = _readme()
    part = _subsection()
    start = text.index(HEADING)
    end = start + len(part)
    venv_commands = 0
    for match in SUDO_AS_AGENT_RE.finditer(text):
        assert start <= match.start() < end, match.group(0)
        rest = match.group("rest").strip()
        if rest == "-s":
            continue  # the warning about a shell, not a command to run
        assert rest == COMMAND or rest.startswith(COMMAND + " "), match.group(0)
        args = rest[len(COMMAND) :].strip()
        assert _sudoers_allows(args), match.group(0)
        venv_commands += 1
    assert venv_commands >= 3


@pytest.mark.parametrize(
    "args, allowed",
    [
        ("", True),
        ("chat", True),
        ('ask "why?"', True),
        ("audit --since 1h", True),
        ("audit", True),
        ("doctor --json", True),
        ("login", False),
        ("logout", False),
        ("chat --allow-user stack", False),
        ("ask", False),
        ("doctor --verbose", False),
    ],
)
def test_sudoers_matcher_in_this_test(args: str, allowed: bool) -> None:
    assert _sudoers_allows(args) is allowed


def test_readme_never_documents_login_as_operator() -> None:
    part = _subsection()
    assert f"{COMMAND} login" not in part and f"{COMMAND} logout" not in part
