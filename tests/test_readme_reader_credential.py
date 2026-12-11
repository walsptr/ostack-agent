"""README steps 2-3 must match runtime/create-reader-credential.sh.

The options the README shows are tied to the script's real option parsing
(the ``case`` arms of its argument loop) and to its ``--help`` output, the
documented names and output lines to the script's constants and ``say``
lines, and the key safety phrases are locked so they cannot silently go.
"""

import re
import shlex
import shutil
import subprocess  # nosec B404 - test runs a local script with fixed argv
from pathlib import Path
from typing import List, Set

import pytest

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
SCRIPT = ROOT / "runtime" / "create-reader-credential.sh"
SCRIPT_CALL = "runtime/create-reader-credential.sh"
BASH = shutil.which("bash") or "/bin/bash"
SETUP_HEADING = "## Setup (RHOSP 17.1)"
STEP2 = "### 2. Reader application credential"
STEP3 = "### 3. clouds.yaml"
SCRIPT_HEADING = "#### Create it with the script (primary way)"
MANUAL_HEADING = "#### Manual steps (reference)"
RAW = SCRIPT.read_text(encoding="utf-8")
FENCE_RE = re.compile(r"^[ \t]*```sh\n(.*?)^[ \t]*```", re.MULTILINE | re.DOTALL)
ARM_RE = re.compile(r"^\s+(-[-a-z|\s]+)\)\s*$", re.MULTILINE)
INLINE_OPTION_RE = re.compile(r"`(--[a-z][a-z-]*)")
NEGATION_RE = re.compile(r"\b(not|never|no|nothing)\b", re.IGNORECASE)


def _normalized(text: str) -> str:
    return " ".join(text.split())


def _setup_section() -> str:
    text = README.read_text(encoding="utf-8")
    start = text.index(SETUP_HEADING)
    end = text.index("\n## ", start + len(SETUP_HEADING))
    return text[start:end]


def _subsection(heading: str, stop: str = "\n### ") -> str:
    section = _setup_section()
    start = section.index(heading)
    end = section.find(stop, start + len(heading))
    return section[start:] if end == -1 else section[start:end]


def _script_part() -> str:
    """The script subsection of step 2 (up to the manual reference)."""
    step2 = _subsection(STEP2)
    start = step2.index(SCRIPT_HEADING)
    return step2[start : step2.index(MANUAL_HEADING, start)]


def _constants() -> dict:
    return dict(re.findall(r"^readonly ([A-Z_]+)=([A-Za-z0-9_.-]+)$", RAW, flags=re.MULTILINE))


def _script_options() -> Set[str]:
    """Options accepted by the argument loop of the script."""
    loop = RAW[RAW.index("# --- arguments") :]
    loop = loop[: loop.index("\ndone\n")]
    options: Set[str] = set()
    for arm in ARM_RE.findall(loop):
        options.update(part.strip() for part in arm.split("|"))
    return options


def _help() -> str:
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(SCRIPT), "--help"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _readme_calls(text: str) -> List[List[str]]:
    """Argument lists of every script call in the ``sh`` blocks of text."""
    calls = []
    for block in FENCE_RE.findall(text):
        for line in block.replace("\\\n", " ").splitlines():
            words = shlex.split(line, comments=True)
            if words[:1] == [SCRIPT_CALL]:
                calls.append(words[1:])
    return calls


def _sentences(text: str) -> List[str]:
    return [s for s in re.split(r"(?<=[.!?:;])\s+", _normalized(text)) if s]


# --- options -----------------------------------------------------------------


def test_script_options_parsed() -> None:
    assert _script_options() == {
        "-h",
        "--help",
        "--expires-in-days",
        "--access-rules",
        "--dedicated-user",
        "--role",
        "--accept-admin-risk",
        "--revoke",
    }


def test_every_script_option_is_in_help() -> None:
    out = _help()
    for option in _script_options():
        assert option in out, option


def test_readme_calls_use_only_known_options() -> None:
    known = _script_options()
    out = _help()
    calls = _readme_calls(_setup_section())
    assert calls
    for args in calls:
        for word in args:
            if word.startswith("-"):
                assert word in known, word
                assert word in out, word


def test_readme_inline_options_are_known() -> None:
    known = _script_options()
    for option in INLINE_OPTION_RE.findall(_script_part()):
        if option == "--unrestricted":
            continue
        assert option in known, option


def test_readme_shows_every_mode() -> None:
    constants = _constants()
    low, high = int(constants["MIN_DAYS"]), int(constants["MAX_DAYS"])
    calls = _readme_calls(_script_part())
    assert [] in calls
    days = [args for args in calls if args[:1] == ["--expires-in-days"]]
    assert days and all(len(a) == 2 and low <= int(a[1]) <= high for a in days)
    rules = [args for args in calls if args[:1] == ["--access-rules"]]
    assert rules
    for args in rules:
        assert len(args) == 2
        assert args[1].startswith(("/", "$PWD/")), args
        assert args[1].endswith("access-rules.example.yaml"), args
    assert ["--dedicated-user", "<project>"] in calls
    assert ["--revoke"] in calls
    assert ["--revoke", "--dedicated-user", "<project>"] in calls
    admin = ["--role", "admin", "--accept-admin-risk", "--dedicated-user", "<project>"]
    assert admin in calls
    # Every --role admin call in the README carries the consent and the
    # dedicated user, as the script requires.
    for args in _readme_calls(_setup_section()):
        if "--role" not in args:
            continue
        role = args[args.index("--role") + 1]
        assert role in ("reader", "admin")
        if role == "admin":
            assert "--accept-admin-risk" in args and "--dedicated-user" in args


def test_readme_runs_script_after_sourcing_overcloudrc() -> None:
    block = FENCE_RE.findall(_script_part())[0]
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    first_call = next(i for i, line in enumerate(lines) if line.startswith(SCRIPT_CALL))
    assert "source ~/overcloudrc" in lines[:first_call]
    part = _normalized(_script_part())
    assert "as the operator user `stack`" in part
    assert "never as root or `ostack-agent`" in part


def test_help_documents_what_readme_relies_on() -> None:
    out = _normalized(_help())
    assert "source ~/overcloudrc" in out
    assert "Exit codes: 0 ok, 1 failed, 2 usage error, wrong user or OS_AUTH_URL missing." in out
    constants = _constants()
    assert f"{constants['MIN_DAYS']}..{constants['MAX_DAYS']}" in out
    assert f"default {constants['DEFAULT_DAYS']})" in out


# --- names, output, exit codes ------------------------------------------------


def test_readme_names_match_script_constants() -> None:
    part = _normalized(_script_part())
    constants = _constants()
    assert f"`{constants['CRED_NAME']}`" in part
    assert f"`{constants['CLOUD_NAME']}`" in part
    assert f"`{constants['AGENT_USER']}`" in part
    assert f"{constants['MIN_DAYS']} to {constants['MAX_DAYS']}" in part
    assert f"default expiry of {constants['DEFAULT_DAYS']} days" in part
    assert "`ostack-agent read-only`" in part
    assert 'readonly CRED_DESCRIPTION="ostack-agent read-only"' in RAW


def test_readme_output_lines_match_script() -> None:
    labels = re.findall(r'^say "([a-z.]+): ', RAW, flags=re.MULTILINE)
    assert sorted(set(labels)) == ["clouds.yaml", "credential", "expires"]
    part = _normalized(_script_part())
    for label in labels:
        assert f"`{label}:`" in part, label
    assert "prints exactly three lines" in part
    assert "always prints the two lines `credential:` and `clouds.yaml:`" in part
    assert "also when a step failed: check the exit code" in part


def test_readme_exit_codes() -> None:
    part = _normalized(_script_part())
    assert "Exit codes: `0` ok, `1` failed" in part
    assert "`2` usage error" in part
    assert "wrong user (root or `ostack-agent`), `OS_AUTH_URL` missing" in part
    assert "an invalid `OS_REGION_NAME` or `OS_INTERFACE`" in part
    assert "an empty or relative `PATH` entry" in part


# --- safety phrases -----------------------------------------------------------

SCRIPT_PHRASES = (
    # prerequisites and refusals
    "It refuses to run as root or as `ostack-agent` (exit 2)",
    "`~/.config/openstack` directory",
    "virtualenv `~/venv` from step 1",
    "`sudo -n runuser -u ostack-agent` without a password prompt",
    "TripleO default sudoers for `stack` (`(root) NOPASSWD: ALL`)",
    "(via `sudo -n runuser -u ostack-agent`)",
    "`OS_AUTH_URL` must be set (`source ~/overcloudrc`, else exit 2)",
    # fixed name, no silent replace
    "The credential name is fixed: `ostack-agent-reader`, reserved for this script",
    "it stops (exit 1) and tells you to remove it first with `--revoke`",
    "it never replaces a credential silently",
    # secret handling and clouds.yaml
    "`--unrestricted` is never used",
    "The secret is never shown",
    "runs as `ostack-agent`",
    "with mode `600`",
    "other entries in that file are kept, but YAML comments and formatting in it are lost",
    # access rules
    "must be an absolute path to a regular file",
    "only take effect under the conditions of path (a)",
    # cleanup
    "If the create call itself failed, nothing is deleted",
    "both steps are tried even when one fails",
    # honesty
    "The script does not make the credential read-only on the server side",
    # --dedicated-user
    "with only the `reader` role on that one project",
    "reused only if it is enabled",
    "is not a member of any group",
    "remove it first with `--revoke --dedicated-user PROJECT`",
    "password is reset to a new random value on every run",
    "nobody knows it",
    "The Keystone user and its role assignment are never deleted, not even by `--revoke`",
    "openstack role remove --user ostack-agent",
    "openstack user delete --domain <domain> ostack-agent",
    "a newly created user can stay behind",
    "Plain `--revoke` and `--revoke --dedicated-user PROJECT` revoke different credentials",
    "Run the revoke that matches the create mode",
    "`change_password_upon_first_use`",
    "account lockout",
    "PCI password history",
    "not yet verified in a lab",
    # security notes
    "`Defaults log_input`",
    "`/var/log/sudo-io`",
    "Make sure `log_input` is not active for this rule",
    "A signal (Ctrl-C, `TERM`, `HUP`) during create can leave a credential",
    "`OS_CACERT` is not written to the cloud entry",
    "add `cacert:`",
    "The agent never runs this script",
    "denies `openstack` and `sudo`",
)


ADMIN_PHRASES = (
    "`--role reader|admin` (default `reader`) and `--accept-admin-risk` are for create only",
    "`--role admin` needs both `--accept-admin-risk` and `--dedicated-user`",
    "`--accept-admin-risk` needs `--role admin` (else exit 2 before anything runs)",
    "a fourth line `role: admin` follows",
    "Keystone does not limit this credential",
    "it can do everything an admin can, on the whole cloud",
    "Read-only is not enforced by the server but only inside the `ostack` process",
    "Nothing outside that process is guarded",
    "a shell as `ostack-agent`, `claude` started outside the runtime profile",
    "is a cloud admin",
    "see [Operator access without a shell as `ostack-agent`]"
    "(#operator-access-without-a-shell-as-ostack-agent)",
    "Consent is the flag `--accept-admin-risk`; there is no prompt",
    "prints a fixed `WARNING:` (three lines) to stderr",
    "`--expires-in-days` is 1 to 7, the default is 1 day (reader: 1 to 30, default 2)",
    "the credential never belongs to the operator's own admin user",
    "direct `reader` and/or `admin` on `PROJECT`",
    "the reader mode refuses a user that holds `admin`",
    "`--unrestricted` is never used, and `--access-rules FILE` works as above",
    "names stay `ostack-agent-reader` and `overcloud-reader`",
    "`ostack-agent admin (read-only enforced by ostack-agent)`",
    "deletes the credential but never the `admin` role of the user",
    "openstack role remove --user ostack-agent --user-domain <domain> --project <project> admin",
)


@pytest.mark.parametrize("phrase", ADMIN_PHRASES)
def test_script_part_admin_phrases(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_script_part())


def test_admin_facts_behind_phrases() -> None:
    """The admin phrases above match the script's constants and messages."""
    constants = _constants()
    assert constants["ADMIN_MAX_DAYS"] == "7"
    assert constants["ADMIN_DEFAULT_DAYS"] == "1"
    assert constants["MAX_DAYS"] == "30"
    assert constants["DEFAULT_DAYS"] == "2"
    assert (
        'readonly ADMIN_CRED_DESCRIPTION="ostack-agent admin (read-only enforced by ostack-agent)"'
        in RAW
    )
    assert 'say "role: admin"' in RAW
    assert RAW.count("create-reader-credential: WARNING: ") == 3
    out = _normalized(_help())
    assert "--role reader|admin" in out
    assert "--accept-admin-risk" in out
    assert f"{constants['MIN_DAYS']}..{constants['ADMIN_MAX_DAYS']} (default 1)" in out


@pytest.mark.parametrize("phrase", SCRIPT_PHRASES)
def test_script_part_safety_phrases(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_script_part())


def test_script_facts_behind_phrases() -> None:
    """Spot checks that the phrases above describe what the script does."""
    assert "--unrestricted" not in RAW
    assert '"unrestricted": False' in RAW
    assert "os.fchmod(fd, 0o600)" in RAW
    assert "secrets.token_urlsafe(PASSWORD_BYTES)" in RAW
    assert "trap on_signal INT TERM HUP" in RAW
    assert "OS_CACERT" not in RAW.split("\nset +x\n", 1)[1]
    assert 'fail 2 "must not be run as $AGENT_USER; run it as the stack user"' in RAW
    assert "already exists; remove it first with --revoke" in RAW


def test_script_part_has_no_unhedged_read_only_claim() -> None:
    for sentence in _sentences(_script_part()):
        lowered = sentence.lower().replace("ostack-agent read-only", "")
        if "read-only" in lowered:
            assert NEGATION_RE.search(sentence), sentence


# --- layout: script first, manual commands kept as reference ------------------


def test_step2_layout() -> None:
    step2 = _subsection(STEP2)
    assert "The primary way to create the credential is the script" in step2
    script = step2.index(SCRIPT_HEADING)
    manual = step2.index(MANUAL_HEADING)
    assert step2.index("**(b) Without access rules**") < script < manual
    assert step2.count("Manual reference command for path") == 2
    assert "openstack application credential delete ostack-agent-reader" in step2[manual:]


def test_step3_script_first_then_manual_reference() -> None:
    step3 = _normalized(_subsection(STEP3))
    script = step3.index("With the script of step 2 this step is already done")
    manual = step3.index("Manual steps (reference)")
    assert script < manual
    assert "sudo runuser -u ostack-agent -- tee" in step3[manual:]
    assert "chmod 600 ~/.config/openstack/clouds.yaml" in step3[manual:]
    assert "`OS_CACERT` is not written" in step3[:manual]
