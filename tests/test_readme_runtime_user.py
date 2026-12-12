"""Checks that the README setup documents the dedicated ``ostack-agent`` user.

The README must match ``runtime/setup-runtime-user.sh`` (user name, key path,
modes) and tell the operator how to verify the isolation of that user.
"""

import re
from pathlib import Path
from typing import Dict, List

import pytest

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
SCRIPT = ROOT / "runtime" / "setup-runtime-user.sh"
REMOVE_SCRIPT = ROOT / "runtime" / "remove-runtime-user.sh"
INSTALL_MD = ROOT / "node-wrapper" / "INSTALL.md"
SETUP_HEADING = "## Setup (RHOSP 17.1)"
ASSIGN_RE = re.compile(r'^readonly ([A-Z_]+)=("?)([^"\n]*)\2$', re.MULTILINE)
VAR_RE = re.compile(r"\$([A-Z_]+)")
NEGATION_RE = re.compile(r"\b(not|never|no)\b", re.IGNORECASE)


def _normalized(text: str) -> str:
    return " ".join(text.split())


def _setup_section() -> str:
    text = README.read_text(encoding="utf-8")
    start = text.index(SETUP_HEADING)
    end = text.index("\n## ", start + len(SETUP_HEADING))
    return text[start:end]


def _subsection(prefix: str) -> str:
    section = _setup_section()
    start = section.index(prefix)
    end = section.find("\n### ", start + len(prefix))
    return section[start:] if end == -1 else section[start:end]


def _script_constants(script: Path = SCRIPT) -> Dict[str, str]:
    """Simple ``readonly NAME=value`` constants of the script, $VARs expanded."""
    values: Dict[str, str] = {}
    for name, _, raw in ASSIGN_RE.findall(script.read_text(encoding="utf-8")):
        values[name] = VAR_RE.sub(lambda m: values[m.group(1)], raw)
    return values


def _script_key_path() -> str:
    """The script's SSH_KEY as a ``~/`` path relative to the agent home."""
    constants = _script_constants()
    home, key = constants["AGENT_HOME"], constants["SSH_KEY"]
    assert key.startswith(home + "/"), key
    return "~" + key[len(home) :]


def _readme_key_paths(text: str) -> List[str]:
    paths = re.findall(r"ssh-keygen\b[^\n]*?\s-f\s+(\S+)", text)
    paths += re.findall(r"^\s*IdentityFile\s+(\S+)\s*$", text, flags=re.MULTILINE)
    return paths


def test_script_constants_parsed() -> None:
    constants = _script_constants()
    assert constants["AGENT_USER"] == "ostack-agent"
    assert constants["AGENT_HOME"] == "/home/ostack-agent"
    assert _script_key_path() == "~/.ssh/id_ed25519_ostack_ro"


def test_readme_key_path_matches_script() -> None:
    step5 = _subsection("### 5. ssh access to the nodes")
    paths = _readme_key_paths(step5)
    # One ssh-keygen -f and one IdentityFile at least.
    assert len(paths) >= 2, paths
    assert set(paths) == {_script_key_path()}
    assert "already created" in _normalized(step5)


def test_readme_has_no_old_key_name() -> None:
    assert "ostack-ro_ed25519" not in README.read_text(encoding="utf-8")


def test_readme_key_paths_helper() -> None:
    text = (
        "ssh-keygen -t ed25519 -f ~/.ssh/a -C x\n"
        'ssh-keygen -lf "$keyfile"\n'
        "    IdentityFile ~/.ssh/b\n"
    )
    assert _readme_key_paths(text) == ["~/.ssh/a", "~/.ssh/b"]


STEP1_PHRASES = (
    "`ostack-agent`",
    "never as `stack`",
    "sudo runtime/setup-runtime-user.sh",
    "`0700`",
    "`600`",
    "Deploy copy `~/ostack-agent`",
    "Virtualenv `~/venv`",
    "`~/.ssh/id_ed25519_ostack_ro`",
    "`~/.config/openstack/clouds.yaml`",
    "never creates, reads or prints its content",
    "no sudo rule or extra group is ever added",
    "safe to run again",
    "`0` ok, `1` stopped for safety or final check failed, `2` usage error",
)


@pytest.mark.parametrize("phrase", STEP1_PHRASES)
def test_step1_documents_runtime_user(phrase: str) -> None:
    step1 = _subsection("### 1. Install")
    assert _normalized(phrase) in _normalized(step1)


EXTRAS_PHRASES = (
    "The optional extras `[osc]` (python-openstackclient and its plugins"
    " osc-placement, python-octaviaclient and python-heatclient, run in-process"
    " behind the read-only HTTP guard for the `os` reads) and `[tui]` (prompt_toolkit,"
    " full-screen chat)"
    " are installed by default",
    "by default as `.[osc,tui]`",
    "sudo runtime/setup-runtime-user.sh --no-extras",
    "partial venv is removed and the script exits 1 with a hint to rerun with `--no-extras`",
    "An existing `~/venv` is never modified",
    "`openstack_cli`",
)


@pytest.mark.parametrize("phrase", EXTRAS_PHRASES)
def test_step1_documents_default_extras_and_no_extras(phrase: str) -> None:
    step1 = _subsection("### 1. Install")
    assert _normalized(phrase) in _normalized(step1)


def test_readme_extras_match_script() -> None:
    constants = _script_constants()
    assert constants["PIP_EXTRAS"] == "'[osc,tui]'"
    script = SCRIPT.read_text(encoding="utf-8")
    assert "--no-extras)" in script


CLAUDE_CLI_PHRASES = (
    "`~/.local/bin/claude`",
    "An existing one (file or symlink) is never overwritten and never run",
    "owned by root or by the user who ran `sudo` (`SUDO_UID`) and not writable by group or others",
    "in a new session without a terminal (`setsid`",
    "`ln -T`, which fails instead of overwriting",
    "sudo runtime/setup-runtime-user.sh --claude-binary /absolute/path/to/claude",
    "it never echoes the path",
    "Root only reads the file and streams it to `ostack-agent`",
    "`provider CLI: installed (version X.Y.Z)`",
    "This path makes no network access.",
    "no network access is made for it",
    # online install with the official installer (R3-20c)
    "the fixed HTTPS URL `CLAUDE_INSTALLER_URL` in the script",
    "never `curl | bash`, never on stdin",
    "sudo runtime/setup-runtime-user.sh --claude-version latest",
    "sudo runtime/setup-runtime-user.sh --claude-version 2.1.14",
    "`stable` by default",
    "Root never runs or opens the downloaded file.",
    "The installer is expected to verify the checksum of the binary it downloads"
    " (to be confirmed in the lab).",
    "the script stops with exit 1",
    "so a rerun is safe",
    "at most 1 MiB",
    "the raw output of the installer, `curl` or the CLI is never shown",
)


@pytest.mark.parametrize("phrase", CLAUDE_CLI_PHRASES)
def test_step1_documents_claude_cli(phrase: str) -> None:
    step1 = _subsection("### 1. Install")
    assert _normalized(phrase) in _normalized(step1)


def test_readme_claude_cli_matches_script() -> None:
    constants = _script_constants()
    home = constants["AGENT_HOME"]
    assert constants["CLAUDE_BIN"] == home + "/.local/bin/claude"
    assert constants["CLAUDE_MAX_BYTES"] == str(1024**3)
    assert "--claude-binary)" in SCRIPT.read_text(encoding="utf-8")
    assert "--claude-version)" in SCRIPT.read_text(encoding="utf-8")
    assert constants["CLAUDE_INSTALLER_URL"] == "https://claude.ai/install.sh"
    assert constants["CLAUDE_INSTALLER_MAX_BYTES"] == str(1024**2)
    readme = _normalized(README.read_text(encoding="utf-8"))
    assert "Without `--claude-binary` a missing CLI is not an error" not in readme
    assert "The script never downloads anything" not in readme
    assert "Install the Claude CLI for the user `ostack-agent` and sign it in (not covered" not in (
        readme
    )


@pytest.mark.parametrize(
    "phrase",
    ["for example `stack` on the director", "Install as an unprivileged user"],
)
def test_step1_no_longer_installs_as_stack(phrase: str) -> None:
    assert phrase not in _normalized(README.read_text(encoding="utf-8"))


def test_every_as_stack_mention_is_negated() -> None:
    flat = _normalized(_setup_section())
    sentences = re.split(r"(?<=[.!?:;])\s+", flat)
    mentions = [s for s in sentences if "as `stack`" in s]
    assert mentions
    for sentence in mentions:
        assert NEGATION_RE.search(sentence), sentence


STEP3_PHRASES = (
    "`/home/ostack-agent/.config/openstack/clouds.yaml`",
    "owned by `ostack-agent`",
    "`chmod 600`",
    "sudo runuser -u ostack-agent -- tee /home/ostack-agent/.config/openstack/clouds.yaml",
    "Do not create it as root and then `chown` it",
    "never changes ownership",
)


@pytest.mark.parametrize("phrase", STEP3_PHRASES)
def test_step3_clouds_yaml_owner_and_mode(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_subsection("### 3. clouds.yaml"))


def test_step3_has_no_root_chown_advice() -> None:
    assert "sudo chown" not in _subsection("### 3. clouds.yaml")


def _verify() -> str:
    return _subsection("### 6. Verify")


def test_verify_runs_as_agent_user() -> None:
    flat = _normalized(_verify())
    assert "as `ostack-agent`" in flat
    assert "`sudo runuser -l ostack-agent`" in flat


# The TripleO default sudoers rule for `stack` only allows `(root)`, so any
# `sudo -u`/`sudo -iu` to the agent user asks for a password (lab round 3).
OLD_SUDO_AS_AGENT_RE = re.compile(r"sudo\s+(?:-n\s+)?-i?u\s+ostack-agent\b")


OPERATOR_ACCESS_HEADING = "### Operator access without a shell as `ostack-agent`"


def _without_operator_access(text: str) -> str:
    """README without the operator sudoers subsection (R4-e6).

    That subsection documents ``sudo -u ostack-agent <venv>/ostack-agent``
    for a group of operators with the example sudoers rules; its commands
    are checked by ``tests/test_runtime_sudoers_example.py``.
    """
    start = text.index(OPERATOR_ACCESS_HEADING)
    end = text.index("\n### ", start + len(OPERATOR_ACCESS_HEADING))
    return text[:start] + text[end:]


def test_readme_has_no_sudo_as_agent_user() -> None:
    text = _without_operator_access(README.read_text(encoding="utf-8"))
    assert not OLD_SUDO_AS_AGENT_RE.search(text), OLD_SUDO_AS_AGENT_RE.search(text)
    # The admin's sudo list check of step 6 is a different form and stays.
    assert "sudo -l -U ostack-agent" in text


@pytest.mark.parametrize(
    "bad",
    ["sudo -iu ostack-agent", "sudo -u ostack-agent tee x", "sudo -n -u ostack-agent id"],
)
def test_old_sudo_pattern_matches_old_forms(bad: str) -> None:
    assert OLD_SUDO_AS_AGENT_RE.search(bad)


@pytest.mark.parametrize(
    "good",
    [
        "sudo -l -U ostack-agent",
        "sudo runuser -l ostack-agent",
        "sudo -n runuser -u ostack-agent -- id",
    ],
)
def test_old_sudo_pattern_ignores_allowed_forms(good: str) -> None:
    assert not OLD_SUDO_AS_AGENT_RE.search(good)


def test_step1_opens_agent_shell_with_runuser() -> None:
    step1 = _normalized(_subsection("### 1. Install"))
    assert "an admin opens a shell with `sudo runuser -l ostack-agent`" in step1


TRIPLEO_NOTE_PHRASES = (
    "TripleO note: on the director the default sudoers rule for `stack` only allows `(root)`",
    "so `sudo -u`/`sudo -iu` to `ostack-agent` asks for a password",
    "this README uses `sudo runuser`",
    "do not add a sudoers rule for it",
)


@pytest.mark.parametrize("phrase", TRIPLEO_NOTE_PHRASES)
def test_step1_tripleo_sudoers_note(phrase: str) -> None:
    assert phrase in _normalized(_subsection("### 1. Install"))


def test_tripleo_sudoers_note_appears_once() -> None:
    text = _normalized(README.read_text(encoding="utf-8"))
    assert text.count("TripleO note: on the director the default sudoers rule") == 1


@pytest.mark.parametrize(
    "command",
    [
        "ostack detect",
        "ostack info server",
        "ostack logs <service> --since 1h",
        "ostack cp-health",
    ],
)
def test_verify_commands_that_must_work(command: str) -> None:
    verify = _verify()
    expectation = verify.index("These must work")
    block = verify.index("```sh\n", expectation)
    assert f"\n{command}\n" in verify[block : verify.index("\n```\n", block) + 1]


@pytest.mark.parametrize("command", ["cat /home/stack/overcloudrc", "ssh tripleo-admin@<node>"])
def test_verify_commands_that_must_fail(command: str) -> None:
    verify = _verify()
    expectation = verify.index("both of these\nmust fail")
    block = verify.index("```sh\n", expectation)
    assert f"\n{command}\n" in verify[block : verify.index("\n```\n", block) + 1]
    assert f"`{command}` must fail" in _normalized(verify)


def test_verify_sudo_list_check_and_limitation() -> None:
    verify = _verify()
    assert "```sh\nsudo -l -U ostack-agent\n```" in verify
    flat = _normalized(verify)
    assert "an admin (not `ostack-agent`) runs" in flat
    assert "not allowed to run sudo" in flat
    assert "only looks for sudoers entries in `/etc/sudoers` and `/etc/sudoers.d/`" in flat
    assert "`@includedir`" in flat
    assert "SSSD/LDAP" in flat


BOUNDARY_PHRASES = (
    "The main boundary is the OS user `ostack-agent`",
    "The runtime permission profile below is the second layer",
    # Step 7 now starts the agent with `ostack chat` (M4.5 part 3).
    "starts Claude Code as `ostack-agent`",
    "from the deploy copy `~/ostack-agent`",
)


@pytest.mark.parametrize("phrase", BOUNDARY_PHRASES)
def test_run_section_names_os_user_as_main_boundary(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_subsection("### 7. Run the agent"))


def test_owner_section_names_os_user_as_main_boundary() -> None:
    flat = _normalized(_subsection("### Server-side read-only on RHOSP 17.1 (cloud owner)"))
    assert "the main boundary on the agent host is the OS user `ostack-agent`" in flat
    assert "The runtime profile is the second layer on top of that user" in flat


PUBKEY_COPY_PHRASES = (
    "`/var/lib/ostack-agent/ostack-ro.pub`",
    "the public key is read as `ostack-agent`",
    "directory `root:root 0755`, file `root:root 0644`",
    "reported `unchanged`",
    "default public key of `node-wrapper/install.yml`",
    "without writing the copy",
)


@pytest.mark.parametrize("phrase", PUBKEY_COPY_PHRASES)
def test_step1_documents_public_key_copy(phrase: str) -> None:
    step1 = _subsection("### 1. Install")
    assert _normalized(phrase) in _normalized(step1)


def test_readme_public_key_copy_matches_script() -> None:
    constants = _script_constants()
    assert constants["PUB_FILE"] == "/var/lib/ostack-agent/ostack-ro.pub"
    step5 = _normalized(_subsection("### 5. ssh access to the nodes"))
    assert f"`{constants['PUB_FILE']}` (written in step 1) by default" in step5
    assert "`-e ostack_agent_pubkey_file=<path>` is only needed" in step5


def _upgrade() -> str:
    section = _subsection("### 1. Install")
    start = section.index("#### Upgrade: `setup-runtime-user.sh --upgrade`")
    end = section.find("\n#### ", start + 1)
    return section[start:] if end == -1 else section[start:end]


UPGRADE_PHRASES = (
    "sudo runtime/setup-runtime-user.sh --upgrade",
    "sudo runtime/setup-runtime-user.sh --upgrade --no-extras",
    "with `run without --upgrade first` and changes nothing (no `useradd`)",
    "`--claude-binary` and `--claude-version` cannot be combined (exit 2 before any change)",
    "sudo runtime/setup-runtime-user.sh --upgrade --claude-binary /root/claude",
    "Claude CLI `~/.local/bin/claude` offline, only with `--claude-binary PATH`",
    "a failed check exits 1 with `nothing was changed` and the deploy copy and venv are not"
    " touched",
    "That temporary file is run once as `ostack-agent` (`--version`, new session without"
    " terminal, stdin `/dev/null`, output never shown) and must report an `X.Y.Z` version;"
    " only then it is renamed over `~/.local/bin/claude` (`mv -T`, atomic",
    "a symlink left by the official installer is replaced as a link and its target is not"
    " followed; a directory is never replaced",
    "`provider CLI: upgraded (version X.Y.Z, from --claude-binary)`",
    "A missing CLI is installed the same way.",
    "The old CLI is never run, no network access is made (no `curl`, no official installer)"
    " and no copy of the old CLI is kept.",
    "leaves the old CLI exactly as it was and exits 1",
    "rerun --upgrade --claude-binary PATH to retry)`",
    "sudo runtime/setup-runtime-user.sh --upgrade --claude-version 2.1.7",
    "`--claude-version` accepts only an exact version `X.Y.Z`; `stable`, `latest` or anything"
    " else exits 2 before any change, without echoing the value",
    "only with `--claude-version X.Y.Z`, after the deploy copy and the venv were upgraded",
    "a symlink or non-directory stops with exit 1 before any download",
    "never piped into a shell; root never opens it",
    "the temporary file is always removed; its output is never shown",
    "must report exactly the requested version: `provider CLI: upgraded (version X.Y.Z)`",
    "`provider CLI not upgraded (the upgraded deploy copy and venv are kept;",
    "unless `--claude-version X.Y.Z` or `--claude-binary PATH` is given; without them the"
    " script neither runs nor downloads the CLI, only `ostack-agent doctor` at the end checks"
    " its version as `ostack-agent`",
    "`ostack-agent doctor` itself is read-only.",
    "only after every step above and the `/home/stack` check passed, the script runs"
    " `ostack-agent doctor` of the upgraded venv once, as `ostack-agent` (root never runs"
    " `ostack-agent` itself)",
    "with a clean environment (only `HOME`, `PATH` and `LC_ALL`; no `OS_*`,"
    " `OSTACK_AGENT_SESSION`, `CLAUDECODE` or `SUDO_*`)",
    "(no option, no `--json`), stdin `/dev/null`",
    "shown as they are (through a pipe, never your terminal; not parsed",
    "In both cases the upgrade is kept, never rolled back.",
    "A first run (without `--upgrade`) never runs doctor",
    "root only reads the checkout",
    "renamed to `~/ostack-agent.previous` and the new one renamed into place (`mv -T`",
    "the temporary directory is removed and the old copy stays as it was",
    "even when its version did not change",
    "`pip install --force-reinstall --no-deps`",
    "only after pip succeeds",
    "The final check of the `/home/stack` secrets still runs",
    "What `--upgrade` never touches: `~/.config/ostack-agent/`",
    "`~/.config/openstack/clouds.yaml` (neither read nor `chmod`)",
    "`~/.ssh/` (keys, `known_hosts`, `config`; no `ssh-keygen`)",
    "`/var/lib/ostack-agent/ostack-ro.pub`",
    "`~/.local/bin/claude`",
    "`~/.local/state/ostack-agent/`",
)


@pytest.mark.parametrize("phrase", UPGRADE_PHRASES)
def test_step1_documents_upgrade(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_upgrade())


def test_readme_upgrade_matches_script() -> None:
    constants = _script_constants()
    home = constants["AGENT_HOME"]
    assert constants["PREV_DEPLOY_DIR"] == home + "/ostack-agent.previous"
    assert constants["DEPLOY_DIR"] == home + "/ostack-agent"
    assert constants["PUB_FILE"] == "/var/lib/ostack-agent/ostack-ro.pub"
    script = SCRIPT.read_text(encoding="utf-8")
    assert "--upgrade)" in script
    assert "run without --upgrade first" in script
    assert "--force-reinstall --no-deps" in script
    assert '--upgrade "$PIP_TARGET"' in script
    assert 'as_agent mv -T -- "$DEPLOY_DIR" "$PREV_DEPLOY_DIR"' in script
    # --upgrade --claude-version X.Y.Z (README text matches the script).
    assert constants["CLAUDE_INSTALLER_URL"] == "https://claude.ai/install.sh"
    assert constants["CLAUDE_BIN"] == home + "/.local/bin/claude"
    assert "readonly CLAUDE_PIN_RE='^[0-9]{1,6}\\.[0-9]{1,6}\\.[0-9]{1,6}$'" in script
    assert '"--upgrade --claude-version must be X.Y.Z (see --help)"' in script
    assert "--upgrade cannot be used with --claude-binary" not in script
    # --upgrade --claude-binary PATH (README text matches the script).
    assert '"--claude-version cannot be used with --claude-binary (see --help)"' in script
    assert 'read_claude_version "$CLAUDE_TMP"' in script
    assert 'as_agent mv -f -T -- "$CLAUDE_TMP" "$CLAUDE_BIN"' in script
    assert (
        'say "provider CLI: upgraded (version $INSTALLED_VERSION, from --claude-binary)"' in script
    )
    assert '[ -z "$CLAUDE_SRC" ] || retry="--claude-binary PATH"' in script
    assert "upgrade_provider_cli_offline" in script
    assert "claude.previous" not in script.replace("no claude.previous copy is kept", "")
    assert 'say "provider CLI: upgraded (version $CLAUDE_VERSION)"' in script
    assert "provider CLI not upgraded (the upgraded deploy copy and venv are" in script
    assert "upgrade_provider_cli" in script
    assert "(see [Upgrade](#upgrade-setup-runtime-usersh---upgrade) below)" in (
        _normalized(_subsection("### 1. Install"))
    )


def test_readme_upgrade_doctor_matches_script() -> None:
    """The doctor command, time limit and messages of the README are the script's."""
    constants = _script_constants()
    seconds = constants["DOCTOR_SECONDS"]
    assert seconds == "300"
    upgrade = _normalized(_upgrade())
    assert (
        f"`/usr/bin/setsid -w /usr/bin/timeout -k 5 {seconds} ~/venv/bin/ostack-agent doctor`"
        in upgrade
    )
    assert f"a time limit of {seconds} seconds" in upgrade
    script = SCRIPT.read_text(encoding="utf-8")
    assert (
        'as_agent /usr/bin/setsid -w /usr/bin/timeout -k 5 "$DOCTOR_SECONDS"'
        ' "$VENV_DIR/bin/ostack-agent" doctor </dev/null 2>&1 |'
    ) in script
    assert constants["VENV_DIR"] == constants["AGENT_HOME"] + "/venv"
    # Messages: the script's fixed lines (fail arguments joined by a space).
    lines = [ln.strip() for ln in script.splitlines()]
    start = lines.index("run_upgrade_doctor() {")
    body = " ".join(lines[start : lines.index("}", start)])
    flat = re.sub(r'" \\ "', " ", body).replace("$AGENT_USER", constants["AGENT_USER"])
    passed = "upgrade: ostack-agent doctor passed"
    failed = (
        "upgrade done, but ostack-agent doctor reported FAIL (see above); fix it, then run"
        " 'ostack-agent doctor' as ostack-agent (the upgrade is not rolled back)"
    )
    incomplete = (
        "upgrade done, but ostack-agent doctor did not complete (time limit or missing"
        " command); run 'ostack-agent doctor' as ostack-agent (the upgrade is not rolled back)"
    )
    assert f'0) say "{passed}" ;;' in flat
    assert f'1) fail 1 "{failed}" ;;' in flat
    assert f'*) fail 1 "{incomplete}" ;;' in flat
    for message in (passed, failed, incomplete):
        assert f"`{message}`" in upgrade, message


def _remove() -> str:
    section = _subsection("### 1. Install")
    start = section.index("#### Remove: `runtime/remove-runtime-user.sh`")
    end = section.find("\n#### ", start + 1)
    return section[start:] if end == -1 else section[start:end]


REMOVE_PHRASES = (
    # order of the steps and their commands
    "1. Revoke the reader credential, run as the `stack` user",
    "runtime/create-reader-credential.sh --revoke\n",
    "runtime/create-reader-credential.sh --revoke --dedicated-user <project>",
    "This must come before the OS user is removed: `--revoke` also removes the"
    " `overcloud-reader` entry from the agent's `clouds.yaml`",
    "2. Optional, dedicated mode only: delete the Keystone user `ostack-agent`",
    "(`--revoke` never deletes the Keystone user)",
    "3. On the nodes: run `node-wrapper/uninstall.yml`",
    "log ACL entries of `ostack-ro` that must be removed by hand before `uninstall.yml` runs",
    "4. As root on the agent host, remove the OS user and type `ostack-agent` when asked",
    "sudo runtime/remove-runtime-user.sh\n",
    # behaviour of the script
    "no option skips the confirmation",
    "stops with exit 1 and `nothing was changed` when one check fails",
    "has a uid of at least `1000` (never `0`, never a system user)",
    "the home `/home/ostack-agent`, which must not be a symlink",
    "no process runs as `ostack-agent`",
    "`/var/lib/ostack-agent`, when present, is a root-owned directory (not a symlink)"
    " that holds nothing but the regular file `ostack-ro.pub`",
    "it prints `nothing to remove` and exits 0 without asking",
    "asks `Type ostack-agent to confirm:` and reads one line from stdin",
    "Only exactly `ostack-agent` confirms; any other answer or EOF stops with exit 1 and"
    " `not confirmed; nothing was changed`. The answer is never echoed.",
    "`userdel --remove -- ostack-agent` (never `--force`)",
    "It never runs a recursive `rm` except for those two fixed `/tmp` directories",
    "`/tmp/claude-<uid>` (the uid of the checked passwd entry) and `/tmp/cc-socks`",
    "`not removed (not owned by ostack-agent / not a directory): <path>`",
    "When the user no longer exists, `/tmp` is never touched.",
    "`rm -rf --one-file-system -- <path>`, which never follows a symlink inside it",
    "keeps `/var/lib/ostack-agent` and the `/tmp` directories",
    "when the user no longer exists, only `/var/lib/ostack-agent` is removed",
    "unless `userdel` failed, removes each listed `/tmp` directory, then runs `rm -f` of"
    " `/var/lib/ostack-agent/ostack-ro.pub`",
    "If `userdel` fails or is incomplete",
    "keeps `/var/lib/ostack-agent`",
    "the OS user `ostack-agent` and its private group",
    "its whole home `/home/ostack-agent` (deploy copy, venv, `config.yaml`, provider token,"
    " `clouds.yaml`, ssh keys, Claude CLI and audit log)",
    "its mail spool `/var/spool/mail/ostack-agent`",
    "What it does not touch: the Keystone user and application credential of the agent"
    " (steps 1 and 2), the nodes (step 3) and `/home/stack`",
    "The audit log `~/.local/state/ostack-agent/` is removed with the home: copy it first",
    "If the user no longer exists but `/home/ostack-agent` is still there, the script does"
    " not touch that directory; check it and remove it by hand.",
    "Exit codes: `0` removed or nothing to remove, `1` stopped for safety, not confirmed or a"
    " removal step failed, `2` usage error or not run as root.",
)


@pytest.mark.parametrize("phrase", REMOVE_PHRASES)
def test_readme_documents_remove(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_remove())


def test_readme_remove_matches_script() -> None:
    constants = _script_constants(REMOVE_SCRIPT)
    user = constants["AGENT_USER"]
    home = constants["AGENT_HOME"]
    pub_dir = constants["PUB_DIR"]
    assert (user, home, pub_dir) == ("ostack-agent", "/home/ostack-agent", "/var/lib/ostack-agent")
    assert constants["PUB_FILE"] == pub_dir + "/ostack-ro.pub"
    assert constants["MIN_UID"] == "1000"
    # The setup script creates the same user, home and key copy.
    setup = _script_constants()
    assert (setup["AGENT_USER"], setup["AGENT_HOME"]) == (user, home)
    assert setup["PUB_FILE"] == constants["PUB_FILE"]
    remove = _normalized(_remove())
    for value in (f"`{user}`", f"`{home}`", f"`{pub_dir}`", f"`{constants['MIN_UID']}`"):
        assert value in remove, value
    assert f"`{constants['PUB_FILE'].rsplit('/', 1)[1]}`" in remove
    assert f"`{constants['PUB_FILE']}`" in remove
    assert f"`/var/spool/mail/{user}`" in remove
    # Fixed messages quoted by the README are the script's.
    script = REMOVE_SCRIPT.read_text(encoding="utf-8")
    assert 'say "nothing to remove"' in script
    assert 'refuse "not confirmed"' in script
    assert 'fail 1 "$*; nothing was changed"' in script
    assert "printf 'Type %s to confirm: ' \"$AGENT_USER\"" in script
    assert f"`Type {user} to confirm:`" in remove
    assert 'userdel --remove -- "$AGENT_USER"' in script
    assert "userdel failed or was incomplete" in script
    assert 'say "  - its mail spool /var/spool/mail/$AGENT_USER"' in script
    assert constants["TMP_ROOT"] == "/tmp"  # noqa: S108  # nosec B108 - fixed path check
    assert 'say "  - not removed (not owned by $AGENT_USER / not a directory): $path"' in script
    assert 'fail 1 "cannot remove $path; remove it manually"' in script
    assert 'fail 1 "$path changed after the checks and was not removed; check it manually"' in (
        script
    )
    assert "--yes" not in [ln.strip() for ln in script.splitlines() if not ln.startswith("#")]


def test_readme_remove_step_order() -> None:
    remove = _remove()
    revoke = remove.index("runtime/create-reader-credential.sh --revoke")
    keystone = remove.index("2. Optional, dedicated mode only")
    nodes = remove.index("node-wrapper/uninstall.yml")
    os_user = remove.index("sudo runtime/remove-runtime-user.sh")
    assert revoke < keystone < nodes < os_user


def _github_anchor(heading: str) -> str:
    text = heading.strip().lstrip("#").strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def _anchors(text: str) -> List[str]:
    return [_github_anchor(m) for m in re.findall(r"^#{1,6} .+$", text, flags=re.MULTILINE)]


def test_github_anchor_helper() -> None:
    assert _github_anchor("#### Create it with the script (primary way)") == (
        "create-it-with-the-script-primary-way"
    )
    assert _github_anchor("#### Upgrade: `setup-runtime-user.sh --upgrade`") == (
        "upgrade-setup-runtime-usersh---upgrade"
    )


def test_readme_remove_links_are_valid() -> None:
    remove = _remove()
    links = re.findall(r"\]\(([^)]+)\)", remove)
    assert "node-wrapper/INSTALL.md#remove" in links
    assert "#create-it-with-the-script-primary-way" in links
    readme_anchors = _anchors(README.read_text(encoding="utf-8"))
    install_text = INSTALL_MD.read_text(encoding="utf-8")
    install_anchors = _anchors(install_text)
    for link in links:
        path, _, anchor = link.partition("#")
        if path == "":
            assert readme_anchors.count(anchor) == 1, link
        else:
            assert path == "node-wrapper/INSTALL.md", link
            assert install_anchors.count(anchor) == 1, link
    # The step 2 target holds the manual Keystone commands the README points to.
    step2 = _subsection("### 2. Reader application credential")
    assert "openstack user delete --domain <domain> ostack-agent" in step2
    assert "openstack role remove --user ostack-agent" in step2
    # The Remove section does not copy other Keystone commands.
    assert "openstack user delete" not in remove
    assert "openstack role remove" not in remove
    # The INSTALL.md Remove section holds the ACL note the README refers to.
    start = install_text.index("\n### Remove\n")
    install_remove = install_text[start : install_text.index("\n### ", start + 1)]
    assert "**before** running `uninstall.yml`" in install_remove
