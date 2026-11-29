"""Checks for the TripleO sshd notes in node-wrapper/INSTALL.md (I-10, I-12)."""

import re
from pathlib import Path

import yaml

from tests.test_skills import DOC_NETS, IPV4_RE, SECRET_RE

ROOT = Path(__file__).resolve().parent.parent
INSTALL = ROOT / "node-wrapper" / "INSTALL.md"
WRAPPER = "/usr/local/bin/ostack-node-wrapper"
KEY_FILE = "/etc/ssh/authorized_keys/%u"
# Any dotted name ending in a common public or internal suffix is treated as
# a real hostname unless it is a reserved example domain.
HOST_RE = re.compile(
    r"\b(?:[A-Za-z0-9-]+\.)+(?:com|net|org|io|local|lan|internal|corp|localdomain)\b",
    re.IGNORECASE,
)
EXAMPLE_HOST_RE = re.compile(r"(?:^|\.)example\.(?:com|net|org)$", re.IGNORECASE)


def _doc() -> str:
    return INSTALL.read_text(encoding="utf-8")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _section(start: str, end: str) -> str:
    doc = _doc()
    begin = doc.index(start)
    return doc[begin : doc.index(end, begin + len(start))]


def _step4() -> str:
    return _section("## 4. Enforce it in sshd", "## 5. ")


def _step8() -> str:
    return _section("## 8. Verify", "## Protocol")


def _yaml_blocks(text: str):
    return re.findall(r"^```yaml\n(.*?)^```", text, re.MULTILINE | re.DOTALL)


def test_tripleo_has_no_include_and_drop_in_not_read() -> None:
    step4 = _flat(_step4())
    assert "has no `Include /etc/ssh/sshd_config.d/*` line" in step4
    assert "`/etc/ssh/sshd_config.d/` is not read on TripleO nodes" in step4
    assert "grep -i '^Include' /etc/ssh/sshd_config" in step4


def test_match_block_at_end_of_sshd_config_after_backup() -> None:
    step4 = _flat(_step4())
    assert "at the end of `/etc/ssh/sshd_config`" in step4
    assert "cp -a /etc/ssh/sshd_config /etc/ssh/sshd_config.bak-ostack-" in step4
    assert step4.index("sshd_config.bak-ostack-") < step4.index("Match User ostack-ro")


def test_drop_in_only_with_include() -> None:
    step4 = _flat(_step4())
    assert "only when `sshd_config` really has an `Include` line" in step4
    assert "Where `sshd_config.d` is included, the `AcceptEnv LANG LC_*` line" in step4
    assert "On TripleO nodes that file is not read" in step4
    assert "grep -i acceptenv" in step4
    # The old wording offered the drop-in as an equal alternative.
    assert "(or a drop-in in" not in step4


def test_overcloud_deploy_may_overwrite_and_reverify() -> None:
    step4 = _flat(_step4())
    assert "`openstack overcloud deploy`" in step4
    assert "can overwrite `sshd_config`" in step4
    assert "After every deploy, update or upgrade, verify again" in step4
    assert "sshd -T -C user=ostack-ro," in step4


def test_ssh_server_options_route_with_warnings() -> None:
    step4 = _flat(_step4())
    assert "`SshServerOptions` replaces the whole default dict" in step4
    assert "Start from the template defaults" in step4
    assert "`SshServerOptionsOverrides`" in step4
    assert "not verified in a lab" in step4
    assert "needs an `overcloud deploy`" in step4
    assert "cloud owner" in step4
    assert "`sshd -t`" in step4
    assert "the `Match` key may not end up last" in step4
    assert "silently revert that global setting" in step4
    assert "is the last block in the generated `/etc/ssh/sshd_config`" in step4
    assert "with no global option after it" in step4
    assert "grep -n -A20 '^Match' /etc/ssh/sshd_config" in step4
    assert "sshd -T -C user=root,host=agent,addr=192.0.2.10" in step4
    assert "passwordauthentication|permitrootlogin|banner|x11forwarding" in step4
    assert "compare the global settings of a normal user before and after" in step4
    assert "If the `Match` block is not last" in step4
    assert "do not use this route" in step4
    assert "use the manual append instead" in step4


def test_yaml_example_parses_and_forces_wrapper() -> None:
    blocks = _yaml_blocks(_step4())
    assert len(blocks) == 1
    text = blocks[0]
    data = yaml.safe_load(text)
    params = data["parameter_defaults"]
    assert list(params) == ["SshServerOptionsOverrides"]
    match = params["SshServerOptionsOverrides"]["Match User ostack-ro"]
    assert match["ForceCommand"] == WRAPPER
    assert match["AuthorizedKeysFile"] == KEY_FILE
    assert match["AuthenticationMethods"] == "publickey"
    assert match["PermitTTY"] == "no"
    lowered = text.lower()
    assert "permituserenvironment" not in lowered
    assert "acceptenv" not in lowered
    assert not IPV4_RE.search(text)


def test_banner_on_stderr_note_in_step8() -> None:
    step8 = _flat(_step8())
    assert "`/etc/issue` banner" in step8
    assert "on stderr, not stdout" in step8
    assert "`2>/dev/null`" in step8
    assert "parses stdout only" in step8
    assert "exit 255" in step8
    assert "Do not turn the banner off" in step8


def test_install_doc_is_scrubbed() -> None:
    doc = _doc()
    for match in IPV4_RE.finditer(doc):
        assert match.group(0).startswith(DOC_NETS), match.group(0)
    assert not SECRET_RE.search(doc)
    for match in HOST_RE.finditer(doc):
        assert EXAMPLE_HOST_RE.search(match.group(0)), match.group(0)


def test_scrub_check_catches_real_values() -> None:
    assert IPV4_RE.search("addr=10.0.0.5")
    assert not "10.0.0.5".startswith(DOC_NETS)
    host = HOST_RE.search("ssh ostack-ro@ctl0.prod.acme.com")
    assert host and not EXAMPLE_HOST_RE.search(host.group(0))
    ok = HOST_RE.search("node.example.com")
    assert ok and EXAMPLE_HOST_RE.search(ok.group(0))
