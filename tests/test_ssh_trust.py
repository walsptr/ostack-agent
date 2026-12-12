import ast
import base64
import hashlib
import hmac
from pathlib import Path

import pytest

from ostack_agent import ssh_trust as st
from ostack_agent import tripleo_inventory
from ostack_agent.ssh_trust import (
    BEGIN_MARKER,
    END_MARKER,
    Conflict,
    HostKey,
    SshTrustError,
    merge_known_hosts,
    merge_ssh_config,
    parse_host_keys,
    render_ssh_config_block,
)

MODULE = Path(st.__file__)
PKG = MODULE.parent

A1 = "192.0.2.10"
A2 = "192.0.2.11"
A3 = "198.51.100.7"
V6 = "2001:db8::20"


def _blob(seed, key_type=b"ssh-ed25519", key_len=32, data_len=None):
    data = bytes([seed]) * (key_len if data_len is None else data_len)
    return len(key_type).to_bytes(4, "big") + key_type + key_len.to_bytes(4, "big") + data


def _key(seed):
    """A fictitious ssh-ed25519 public key (not a real key)."""
    return base64.b64encode(_blob(seed)).decode("ascii")


K1, K2, K3, K4 = _key(1), _key(2), _key(3), _key(4)


def _line(address, key):
    return f"{address} ssh-ed25519 {key}\n"


def _hashed(name, salt=b"\x07" * 20):
    digest = hmac.new(salt, name.encode("ascii"), hashlib.sha1).digest()
    return "|1|{}|{}".format(
        base64.b64encode(salt).decode("ascii"), base64.b64encode(digest).decode("ascii")
    )


# --------------------------------------------------------------------------
# 1. parse_host_keys
# --------------------------------------------------------------------------


def test_parse_sorts_dedups_and_normalizes():
    text = (
        "\n"
        + _line("2001:DB8:0:0::20", K4)
        + _line(A3, K3)
        + "   \n"
        + _line(A2, K2)
        + _line(A1, K1)
        + _line(A1, K1)
    )
    keys = parse_host_keys(text)
    assert keys == [HostKey(A1, K1), HostKey(A2, K2), HostKey(A3, K3), HostKey(V6, K4)]
    assert keys[0].line() == f"{A1} ssh-ed25519 {K1}"


def test_parse_numeric_sort_not_text():
    keys = parse_host_keys(_line("192.0.2.100", K1) + _line("192.0.2.9", K2))
    assert [k.address for k in keys] == ["192.0.2.9", "192.0.2.100"]


def test_parse_empty_and_no_trailing_newline():
    assert parse_host_keys("") == []
    assert parse_host_keys(f"{A1} ssh-ed25519 {K1}") == [HostKey(A1, K1)]


PLANTED = "plantedvalue7"


@pytest.mark.parametrize(
    "line",
    [
        f"{PLANTED}.example.com ssh-ed25519 {K1}",  # host name
        f"{PLANTED} ssh-ed25519 {K1}",
        f"[{A1}]:22 ssh-ed25519 {K1}",
        f"{A1},{A2} ssh-ed25519 {K1}",
        f"fe80::1%{PLANTED} ssh-ed25519 {K1}",
        f"0.0.0.0 ssh-ed25519 {K1}",
        f"127.0.0.1 ssh-ed25519 {K1}",
        f"::1 ssh-ed25519 {K1}",
        f"224.0.0.1 ssh-ed25519 {K1}",
        f"169.254.1.1 ssh-ed25519 {K1}",
        f"fe80::1 ssh-ed25519 {K1}",
        f"::ffff:127.0.0.1 ssh-ed25519 {K1}",
        f"{A1} ssh-rsa {K1}",
        f"{A1} ecdsa-sha2-nistp256 {K1}",
        f"{A1} ssh-ed25519 {PLANTED}!!",
        f"{A1} ssh-ed25519 {K1[:-4]}",
        f"{A1} ssh-ed25519 " + base64.b64encode(_blob(1, key_type=b"ssh-rsa")).decode(),
        f"{A1} ssh-ed25519 " + base64.b64encode(_blob(1, data_len=31)).decode(),
        f"{A1} ssh-ed25519 " + base64.b64encode(_blob(1, key_len=33, data_len=32)).decode(),
        f"{A1} ssh-ed25519 " + base64.b64encode(_blob(1) + b"\x00").decode(),
        f"{A1} ssh-ed25519 {K1} {PLANTED}@comment",
        f"@cert-authority {A1} ssh-ed25519 {K1}",
        f"@revoked {A1} ssh-ed25519 {K1}",
        f"# {PLANTED}",
        f"{A1} ssh-ed25519",
        f"{A1}\tssh-ed25519\t{K1}",
        f"{A1} ssh-ed25519 {K1}\r",
        f"{A1} ssh-ed25519 {K1}\x00{PLANTED}",
        f"{A1} ssh-ed25519 {K1}\x1b[31m",
        f"{A1} ssh-ed25519 {K1} é{PLANTED}",
    ],
)
def test_parse_rejects_without_echo(line):
    with pytest.raises(SshTrustError) as info:
        parse_host_keys(_line(A2, K2) + line + "\n")
    message = str(info.value)
    assert PLANTED not in message
    assert K1 not in message
    assert A1 not in message
    assert "\x00" not in message


def test_parse_non_canonical_base64_rejected():
    # Same blob but extra padding / whitespace inside the base64 field.
    with pytest.raises(SshTrustError):
        parse_host_keys(f"{A1} ssh-ed25519 {K1}==\n")


def test_parse_same_address_different_key():
    with pytest.raises(SshTrustError) as info:
        parse_host_keys(_line(A1, K1) + _line(A1, K2))
    assert "two different keys" in str(info.value)
    with pytest.raises(SshTrustError):
        parse_host_keys(_line("2001:db8::20", K1) + _line("2001:DB8::0:20", K2))


def test_parse_limits():
    with pytest.raises(SshTrustError, match="1 MiB"):
        parse_host_keys("\n" * (st.MAX_INPUT_BYTES + 1))
    many = "".join(_line(f"192.0.2.{i % 250 + 1}", K1) for i in range(1001))
    with pytest.raises(SshTrustError, match="1000 lines"):
        parse_host_keys(many)
    exact = "".join(_line(f"198.51.100.{i % 250 + 1}", K1) for i in range(1000))
    assert len(parse_host_keys(exact)) == 250


def test_parse_rejects_non_text():
    with pytest.raises(SshTrustError):
        parse_host_keys(b"bytes")  # type: ignore[arg-type]


def test_address_rule_is_the_inventory_helper():
    assert st.unusable_address is tripleo_inventory.unusable_address


# --------------------------------------------------------------------------
# 2. merge_known_hosts
# --------------------------------------------------------------------------


KEYS = parse_host_keys(_line(A1, K1) + _line(A2, K2) + _line(V6, K4))


def test_merge_into_empty():
    result = merge_known_hosts("", KEYS)
    assert result.text == _line(A1, K1) + _line(A2, K2) + _line(V6, K4)
    assert result.added == (A1, A2, V6)
    assert result.unchanged == () and result.conflicts == ()


def test_merge_keeps_old_lines_and_adds_newline_first():
    existing = "# my hosts\n203.0.113.5 ssh-rsa AAAAB3Nza\n\nother.example.com ssh-ed25519 " + K3
    result = merge_known_hosts(existing, KEYS)
    assert result.text.startswith(existing + "\n")
    assert result.text == existing + "\n" + _line(A1, K1) + _line(A2, K2) + _line(V6, K4)


@pytest.mark.parametrize(
    "existing_line",
    [
        f"{A1} ssh-ed25519 {K1}",
        f"[{A1}]:22 ssh-ed25519 {K1}",
        f"203.0.113.9,{A1} ssh-ed25519 {K1} comment here",
        f"{_hashed(A1)} ssh-ed25519 {K1}",
        f"{_hashed(f'[{A1}]:22', salt=b'x' * 20)} ssh-ed25519 {K1}",
    ],
)
def test_merge_existing_same_key_is_unchanged(existing_line):
    existing = existing_line + "\n"
    result = merge_known_hosts(existing, KEYS)
    assert A1 in result.unchanged
    assert result.added == (A2, V6)
    assert result.conflicts == ()
    assert result.text == existing + _line(A2, K2) + _line(V6, K4)


def test_merge_ipv6_entry_normalized():
    existing = f"2001:DB8:0::20 ssh-ed25519 {K4}\n"
    assert merge_known_hosts(existing, KEYS).unchanged == (V6,)


def test_merge_other_port_and_negation_do_not_match():
    existing = f"[{A1}]:2222 ssh-ed25519 {K2}\n!{A1},{A2} ssh-ed25519 {K3}\n"
    result = merge_known_hosts(existing, KEYS)
    assert result.added == (A1, V6)
    # A2 is listed with a negated A1: the line does not apply to A1 but is
    # a positive entry for A2 with a different key.
    assert result.conflicts == (Conflict(A2, st.REASON_DIFFERENT_KEY, 2),)


@pytest.mark.parametrize(
    "existing_line",
    [
        f"{A1} ssh-ed25519 {K3}",
        f"{_hashed(A1)} ssh-ed25519 {K3}",
        f"{A1} ssh-ed25519 not-base64",
    ],
)
def test_merge_different_key_is_conflict_and_never_replaced(existing_line):
    existing = "# head\n" + existing_line + "\n"
    result = merge_known_hosts(existing, KEYS)
    assert result.conflicts == (Conflict(A1, st.REASON_DIFFERENT_KEY, 2),)
    assert A1 not in result.added and A1 not in result.unchanged
    assert result.text == existing + _line(A2, K2) + _line(V6, K4)


def test_merge_revoked_matching_key_is_conflict():
    existing = f"{A1} ssh-ed25519 {K1}\n@revoked {A1} ssh-ed25519 {K1}\n"
    result = merge_known_hosts(existing, KEYS)
    assert result.conflicts == (Conflict(A1, st.REASON_REVOKED, 2),)
    assert A1 not in result.unchanged and A1 not in result.added
    assert result.text.startswith(existing)


def test_merge_revoked_other_key_and_cert_authority_ignored():
    existing = (
        f"@revoked {A1} ssh-ed25519 {K3}\n@cert-authority {A1} ssh-ed25519 {K3}\n"
        f"{A1} ssh-ed25519 {K1}\n"
    )
    result = merge_known_hosts(existing, KEYS)
    assert result.conflicts == ()
    assert A1 in result.unchanged


def test_merge_other_key_types_untouched():
    existing = f"{A1} ssh-rsa AAAAB3NzaC1yc2E\n{A1} ecdsa-sha2-nistp256 AAAAE2Vj\n"
    result = merge_known_hosts(existing, KEYS)
    assert result.added == (A1, A2, V6)
    assert result.text.startswith(existing)


def test_merge_is_idempotent_and_byte_identical():
    existing = "# keep\r\n203.0.113.5 ssh-rsa AAAA\n"
    first = merge_known_hosts(existing, KEYS)
    second = merge_known_hosts(first.text, KEYS)
    assert second.added == ()
    assert second.text == first.text
    assert second.unchanged == (A1, A2, V6)


def test_merge_rejects_foreign_keys_and_huge_input():
    with pytest.raises(SshTrustError):
        merge_known_hosts("", [("192.0.2.1", K1)])  # type: ignore[list-item]
    with pytest.raises(SshTrustError):
        merge_known_hosts("", [HostKey(A1, K1), HostKey(A1, K2)])
    with pytest.raises(SshTrustError):
        merge_known_hosts("#" * (st.MAX_EXISTING_BYTES + 1), KEYS)


# --------------------------------------------------------------------------
# 3. render_ssh_config_block
# --------------------------------------------------------------------------


def test_render_block_exact():
    block = render_ssh_config_block([V6, A2, A1, A1])
    host = (
        "Host {}\n"
        "    User ostack-ro\n"
        "    IdentityFile ~/.ssh/id_ed25519_ostack_ro\n"
        "    IdentitiesOnly yes\n"
        "    StrictHostKeyChecking yes\n"
        "    BatchMode yes\n"
        "    UpdateHostKeys no\n"
    )
    assert block == (
        BEGIN_MARKER
        + "\n"
        + host.format(A1)
        + host.format(A2)
        + host.format(V6)
        + END_MARKER
        + "\n"
    )
    assert BEGIN_MARKER == "# BEGIN ostack-agent nodes (managed)"
    assert END_MARKER == "# END ostack-agent nodes"


def test_render_custom_values():
    block = render_ssh_config_block([A1], user="reader_1", identity_file="~/.ssh/key.ro")
    assert "    User reader_1\n" in block
    assert "    IdentityFile ~/.ssh/key.ro\n" in block


@pytest.mark.parametrize(
    "kwargs",
    [
        {"user": f"{PLANTED} x"},
        {"user": f"{PLANTED}\nHost *"},
        {"user": ""},
        {"user": "-oProxyCommand"},
        {"identity_file": f"/etc/{PLANTED}"},
        {"identity_file": f"~/.ssh/../{PLANTED}"},
        {"identity_file": "~/.ssh/"},
        {"identity_file": f"~/.ssh/sub/{PLANTED}"},
        {"identity_file": f"~/.ssh/{PLANTED} x"},
    ],
)
def test_render_rejects_bad_values(kwargs):
    with pytest.raises(SshTrustError) as info:
        render_ssh_config_block([A1], **kwargs)
    assert PLANTED not in str(info.value)


@pytest.mark.parametrize(
    "addresses",
    [[], [f"{PLANTED}.example.com"], ["127.0.0.1"], [A1, "fe80::1"], A1, [None]],
)
def test_render_rejects_bad_addresses(addresses):
    with pytest.raises(SshTrustError) as info:
        render_ssh_config_block(addresses)
    assert PLANTED not in str(info.value)


# --------------------------------------------------------------------------
# 4. merge_ssh_config
# --------------------------------------------------------------------------

BLOCK = render_ssh_config_block([A1, A2])


def test_config_append_at_end():
    existing = "ServerAliveInterval 30\nHost bastion\n    User admin"
    result = merge_ssh_config(existing, BLOCK)
    assert result.action == "appended"
    assert result.text == existing + "\n" + BLOCK
    assert result.conflicts == () and result.warnings == ()
    assert merge_ssh_config("", BLOCK).text == BLOCK


def test_config_replace_in_place_and_unchanged():
    old_block = render_ssh_config_block([A3])
    head = "Host bastion\n    User admin\n"
    tail = "Host other\n    Port 2222\n"
    existing = head + old_block + tail
    result = merge_ssh_config(existing, BLOCK)
    assert result.action == "replaced"
    assert result.text == head + BLOCK + tail
    again = merge_ssh_config(result.text, BLOCK)
    assert again.action == "unchanged"
    assert again.text == result.text


FIXTURES = Path(__file__).parent / "fixtures" / "rhosp" / "ssh"


def _old_block(addresses):
    """The managed block as rendered before R4-9 (no UpdateHostKeys line)."""
    return render_ssh_config_block(addresses).replace("    UpdateHostKeys no\n", "")


def test_render_block_every_host_disables_update_host_keys():
    lines = render_ssh_config_block([A1, A2, V6]).split("\n")
    hosts = [i for i, line in enumerate(lines) if line.startswith("Host ")]
    assert len(hosts) == 3
    for index in hosts:
        assert lines[index + 5 : index + 7] == ["    BatchMode yes", "    UpdateHostKeys no"]
    assert lines.count("    UpdateHostKeys no") == 3
    assert lines.count("    StrictHostKeyChecking yes") == 3
    assert not [line for line in lines if "UserKnownHostsFile" in line]


def test_old_block_is_not_a_valid_block_argument():
    old = _old_block([A1, A2])
    assert old != render_ssh_config_block([A1, A2])
    with pytest.raises(SshTrustError):
        merge_ssh_config("", old)


def test_old_block_in_the_fixture_is_replaced_outside_byte_identical():
    existing = (FIXTURES / "config").read_text(encoding="ascii")
    assert "UpdateHostKeys" not in existing
    old = _old_block([A1])
    assert old in existing
    start = existing.index(old)
    result = merge_ssh_config(existing, BLOCK)
    assert result.action == "replaced"
    assert result.text == existing[:start] + BLOCK + existing[start + len(old) :]
    assert result.conflicts == ()
    same_hosts = merge_ssh_config(existing, render_ssh_config_block([A1]))
    assert same_hosts.action == "replaced"
    again = merge_ssh_config(result.text, BLOCK)
    assert again.action == "unchanged" and again.text == result.text


def test_config_idempotent_after_append():
    first = merge_ssh_config("Host x\n", BLOCK)
    second = merge_ssh_config(first.text, BLOCK)
    assert second.action == "unchanged" and second.text == first.text


@pytest.mark.parametrize(
    "existing",
    [
        BEGIN_MARKER + "\n",
        END_MARKER + "\n",
        END_MARKER + "\n" + BEGIN_MARKER + "\n",
        BEGIN_MARKER + "\n" + BEGIN_MARKER + "\n" + END_MARKER + "\n" + END_MARKER + "\n",
        BLOCK + BLOCK,
        "# BEGIN ostack-agent nodes\n" + END_MARKER + "\n",
        BEGIN_MARKER + f" {PLANTED}\n" + END_MARKER + "\n",
    ],
)
def test_config_bad_markers_raise(existing):
    with pytest.raises(SshTrustError) as info:
        merge_ssh_config(existing, BLOCK)
    assert "nothing changed" in str(info.value)
    assert PLANTED not in str(info.value)


@pytest.mark.parametrize(
    "line, reason",
    [
        (f"Host {A1}", st.REASON_HOST),
        ("Host 192.0.2.*", st.REASON_HOST),
        ("host=192.0.2.1?", st.REASON_HOST),
        (f'Host other "{A2}"', st.REASON_HOST),
        (f"Match host {A1}", st.REASON_MATCH),
        ("Match originalhost 192.0.2.*,203.0.113.1 user x", st.REASON_MATCH),
    ],
)
def test_config_conflicts_outside_block(line, reason):
    existing = line + "\n    User someone\n"
    result = merge_ssh_config(existing, BLOCK)
    assert result.text == existing + BLOCK
    assert result.conflicts
    assert all(c.reason == reason and c.line == 1 for c in result.conflicts)
    assert {c.address for c in result.conflicts} <= {A1, A2}


def test_config_conflict_after_block_and_negation():
    existing = BLOCK + f"Host 192.0.2.* !{A1}\n    Port 2222\n"
    result = merge_ssh_config(existing, BLOCK)
    assert result.action == "unchanged"
    assert result.conflicts == (Conflict(A2, st.REASON_HOST, 17),)
    assert result.warnings == ()


def test_config_hosts_inside_old_block_are_not_conflicts():
    result = merge_ssh_config(render_ssh_config_block([A1]), BLOCK)
    assert result.conflicts == ()
    assert result.action == "replaced"


def test_config_unrelated_hosts_are_fine():
    existing = "Host 203.0.113.*\nHost bastion\nMatch host 198.51.100.*\n"
    assert merge_ssh_config(existing, BLOCK).conflicts == ()


def test_config_warnings():
    existing = "Include config.d/*\nHost *\n    User root\nMatch all\nMatch user x\n"
    result = merge_ssh_config(existing, BLOCK)
    assert result.conflicts == ()
    assert result.warnings == (
        f"line 1: {st.WARN_INCLUDE}",
        f"line 2: {st.WARN_HOST_ALL}",
        f"line 4: {st.WARN_MATCH_ALL}",
        f"line 5: {st.WARN_MATCH_OTHER}",
    )


def test_config_host_star_after_block_no_warning():
    existing = BLOCK + "Host *\n    ServerAliveInterval 30\nMatch all\n"
    result = merge_ssh_config(existing, BLOCK)
    assert result.warnings == ()
    assert result.conflicts == ()


def test_config_comments_ignored():
    existing = f"# Host {A1}\n  # Match all\n"
    result = merge_ssh_config(existing, BLOCK)
    assert result.conflicts == () and result.warnings == ()


def test_config_outside_text_byte_identical():
    head = "Host a\r\n\tUser b\r\n\n"
    tail = "\n# trailing\n  Host c"
    result = merge_ssh_config(head + render_ssh_config_block([A3]) + tail, BLOCK)
    assert result.text == head + BLOCK + tail


@pytest.mark.parametrize(
    "block",
    [
        "",
        BLOCK.replace("Host 192.0.2.10", "Host *"),
        BLOCK.replace("BatchMode yes", "BatchMode no"),
        BLOCK + "Host x\n",
        BLOCK[:-1],
        BLOCK.replace("    User ostack-ro\n", "    User ostack-ro\n    ProxyCommand x\n", 1),
        render_ssh_config_block([A2]).replace(A2, "127.0.0.1"),
        b"bytes",
    ],
)
def test_config_rejects_foreign_block(block):
    with pytest.raises(SshTrustError):
        merge_ssh_config("", block)  # type: ignore[arg-type]


def test_config_rejects_huge_existing():
    with pytest.raises(SshTrustError):
        merge_ssh_config("#" * (st.MAX_EXISTING_BYTES + 1), BLOCK)


# --------------------------------------------------------------------------
# 5. static checks and import boundaries
# --------------------------------------------------------------------------


def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(("." * node.level) + (node.module or ""))
    return names


def test_module_imports_only_allowed_modules():
    assert _imports(MODULE) <= {
        "base64",
        "dataclasses",
        "fnmatch",
        "hashlib",
        "hmac",
        "ipaddress",
        "re",
        "typing",
        "ostack_agent.tripleo_inventory",
    }


def test_module_does_no_io():
    text = MODULE.read_text(encoding="utf-8")
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            assert node.id not in ("open", "print", "eval", "exec", "__import__"), node.id
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("environ", "getenv", "system", "popen"), node.attr
    for name in ("subprocess", "os", "socket", "pathlib", "shutil", "sys", "io"):
        assert name not in _imports(MODULE)


def test_module_is_python39_syntax():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"), feature_version=(3, 9))
    for node in ast.walk(tree):
        assert not isinstance(node, getattr(ast, "Match", ())), "match statement"
        if isinstance(node, (ast.arg, ast.FunctionDef, ast.AnnAssign)):
            annotation = getattr(node, "annotation", None) or getattr(node, "returns", None)
            if annotation is not None:
                for sub in ast.walk(annotation):
                    assert not (isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr))


READ_TOOL_PATHS = ["cli.py", "readonly.py", "normalize.py", "detect.py", "api", "platform"]


def test_read_tool_modules_do_not_import_ssh_trust():
    files = []
    for rel in READ_TOOL_PATHS:
        path = PKG / rel
        files.extend(sorted(path.rglob("*.py")) if path.is_dir() else [path])
    assert len(files) > len(READ_TOOL_PATHS)
    for path in files:
        assert "ssh_trust" not in path.read_text(encoding="utf-8"), path


def test_ssh_trust_does_not_import_agent_modules():
    for name in _imports(MODULE):
        for banned in ("agent", "tui", "providers", "agent_cli", "agent_app", "export"):
            assert not name.startswith(f"ostack_agent.{banned}"), name


@pytest.mark.parametrize(
    "item",
    [
        HostKey(A1, K1 + "\n" + f"{A2} ssh-ed25519 {K2}"),
        HostKey(A1, K1 + "=="),
        HostKey(A1, " " + K1),
        HostKey(A1, PLANTED),
        HostKey(A1, None),
        HostKey(f"{PLANTED}.example.com", K1),
        HostKey("127.0.0.1", K1),
        HostKey("2001:DB8:0::20", K1),
        HostKey(f"{A1}\n{PLANTED}", K1),
        HostKey(None, K1),
    ],
)
def test_merge_revalidates_host_keys_without_echo(item):
    with pytest.raises(SshTrustError) as info:
        merge_known_hosts("", [item])
    message = str(info.value)
    assert message == "known_hosts: keys must come from parse_host_keys"


@pytest.mark.parametrize("keys", [None, 5, "text", b"bytes"])
def test_merge_rejects_non_iterable_keys(keys):
    with pytest.raises(SshTrustError, match="keys must come from parse_host_keys"):
        merge_known_hosts("", keys)


@pytest.mark.parametrize("addresses", [None, 5, object(), b"192.0.2.10"])
def test_render_rejects_non_iterable_addresses(addresses):
    with pytest.raises(SshTrustError) as info:
        render_ssh_config_block(addresses)
    assert str(info.value) == "ssh config: addresses must be a list"
