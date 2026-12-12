"""Build ``known_hosts`` lines and a managed ``~/.ssh/config`` block for nodes.

Pure functions, no I/O: nothing here reads or writes a file, reads the
environment or runs a process. The caller (the writer of R3-22b) reads the
existing files, shows the result and asks for confirmation.

* :func:`parse_host_keys` accepts only ``<ip-address> ssh-ed25519 <base64>``
  lines (the host key of each node, read from the node itself by the caller;
  never ssh-keyscan / trust on first use).
* :func:`merge_known_hosts` appends missing keys at the end and keeps every
  existing line byte-identical. A different or revoked key for a node address
  is reported as a conflict and never replaced here.
* :func:`render_ssh_config_block` / :func:`merge_ssh_config` build and place
  one marked block (``Host <addr>`` per node, ``UpdateHostKeys no`` so ssh
  never adds other host key types) in ``~/.ssh/config``. The block
  is appended at the END of a file without one, so global options at the top
  of the file never move into one of our ``Host`` sections; other ``Host`` /
  ``Match`` lines for the node addresses are reported as conflicts, and
  ``Host *`` / ``Match all`` before the block or ``Include`` as warnings.

Errors are fixed texts (at most a line number), input values are never echoed.
"""

import base64
import fnmatch
import hashlib
import hmac
import ipaddress
import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

from ostack_agent.tripleo_inventory import unusable_address

MAX_INPUT_BYTES = 1024 * 1024
MAX_LINES = 1000
MAX_EXISTING_BYTES = 4 * 1024 * 1024

KEY_TYPE = "ssh-ed25519"
_KEY_TYPE_BYTES = KEY_TYPE.encode("ascii")
_ED25519_KEY_LEN = 32
_BLOB_LEN = 4 + len(_KEY_TYPE_BYTES) + 4 + _ED25519_KEY_LEN

BEGIN_MARKER = "# BEGIN ostack-agent nodes (managed)"
END_MARKER = "# END ostack-agent nodes"
_BEGIN_PREFIX = "# BEGIN ostack-agent"
_END_PREFIX = "# END ostack-agent"

DEFAULT_USER = "ostack-ro"
DEFAULT_IDENTITY_FILE = "~/.ssh/id_ed25519_ostack_ro"
_USER_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,31}")
_IDENTITY_RE = re.compile(r"~/\.ssh/[A-Za-z0-9_][A-Za-z0-9._-]{0,127}")
# Printable ASCII and newline only: no NUL, tab, CR or other control character.
_SAFE_TEXT_RE = re.compile(r"[\x20-\x7e\n]*")
_CONFIG_LINE_RE = re.compile(r"\s*([A-Za-z]+)(?:\s*=\s*|\s+)(.*)$")

# Conflict reasons (fixed strings).
REASON_DIFFERENT_KEY = "different-key"
REASON_REVOKED = "revoked"
REASON_HOST = "host"
REASON_MATCH = "match"

# Warnings (fixed strings, prefixed with a line number).
WARN_HOST_ALL = "'Host *' before the managed block can override User/IdentityFile"
WARN_MATCH_ALL = "'Match all' before the managed block can override User/IdentityFile"
WARN_MATCH_OTHER = "a Match block with other criteria may also apply to the node addresses"
WARN_INCLUDE = "an Include line loads other files that may also apply to the node addresses"


class SshTrustError(Exception):
    """Input that cannot be used (fixed message, never echoes the input)."""


@dataclass(frozen=True)
class HostKey:
    address: str  # normalized IP address text
    key: str  # canonical base64 of the ssh-ed25519 public key blob

    def line(self) -> str:
        return f"{self.address} {KEY_TYPE} {self.key}"


@dataclass(frozen=True)
class Conflict:
    address: str
    reason: str
    line: int  # 1-based line number in the existing text


@dataclass(frozen=True)
class KnownHostsMerge:
    text: str
    added: Tuple[str, ...]
    unchanged: Tuple[str, ...]
    conflicts: Tuple[Conflict, ...]


@dataclass(frozen=True)
class SshConfigMerge:
    text: str
    action: str  # "appended", "replaced" or "unchanged"
    conflicts: Tuple[Conflict, ...]
    warnings: Tuple[str, ...]


# --------------------------------------------------------------------------
# addresses and keys
# --------------------------------------------------------------------------


def _ip(value: object, where: str) -> Union[ipaddress.IPv4Address, ipaddress.IPv6Address]:
    """Validated IP address (the same rule as ``ctlplane_ip`` in the config)."""
    error = SshTrustError(f"{where}: the address must be an IPv4 or IPv6 address")
    # Scope ids ("%eth0") are accepted by ipaddress on Python >= 3.9: refused.
    if not isinstance(value, str) or "%" in value:
        raise error
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise error from None
    if unusable_address(address):
        raise SshTrustError(
            f"{where}: unusable address (unspecified, loopback, multicast or link-local)"
        )
    return address


def _sort_key(address: str) -> Tuple[int, int]:
    ip = ipaddress.ip_address(address)
    return (ip.version, int(ip))


def _decode_key(value: str) -> Optional[bytes]:
    """The ssh-ed25519 blob of ``value``, or None when it is not one."""
    try:
        blob = base64.b64decode(value.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError):
        return None
    if len(blob) != _BLOB_LEN:
        return None
    name_len = int.from_bytes(blob[0:4], "big")
    if name_len != len(_KEY_TYPE_BYTES) or blob[4 : 4 + name_len] != _KEY_TYPE_BYTES:
        return None
    offset = 4 + name_len
    if int.from_bytes(blob[offset : offset + 4], "big") != _ED25519_KEY_LEN:
        return None
    return blob


def _check_text(text: object, what: str) -> str:
    if not isinstance(text, str):
        raise SshTrustError(f"{what}: input must be text")
    if len(text.encode("utf-8")) > MAX_INPUT_BYTES:
        raise SshTrustError(f"{what}: input is larger than 1 MiB")
    if not _SAFE_TEXT_RE.fullmatch(text):
        raise SshTrustError(f"{what}: control or non-ASCII character in the input")
    return text


def parse_host_keys(text: str) -> List[HostKey]:
    """Parse ``<address> ssh-ed25519 <base64>`` lines (one per line).

    Empty lines are ignored, identical duplicates removed. The result is sorted
    (IPv4 before IPv6, numerically). Raises :class:`SshTrustError`.
    """
    _check_text(text, "host keys")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) > MAX_LINES:
        raise SshTrustError("host keys: more than 1000 lines")
    keys: Dict[str, str] = {}
    for number, raw in enumerate(lines, start=1):
        fields = raw.split()
        if not fields:
            continue
        where = f"host keys: line {number}"
        first = fields[0]
        if first.startswith("@"):
            raise SshTrustError(f"{where}: markers (@cert-authority, @revoked) are not accepted")
        if first.startswith("#"):
            raise SshTrustError(f"{where}: comments are not accepted")
        if len(fields) != 3:
            raise SshTrustError(f"{where}: expected '<address> ssh-ed25519 <base64>'")
        address = str(_ip(first, where))
        if fields[1] != KEY_TYPE:
            raise SshTrustError(f"{where}: only ssh-ed25519 host keys are accepted")
        blob = _decode_key(fields[2])
        if blob is None:
            raise SshTrustError(f"{where}: the key is not a valid ssh-ed25519 public key")
        key = base64.b64encode(blob).decode("ascii")
        previous = keys.get(address)
        if previous is not None and previous != key:
            raise SshTrustError(f"{where}: the same address has two different keys")
        keys[address] = key
    return [HostKey(address, keys[address]) for address in sorted(keys, key=_sort_key)]


def _valid_host_key(item: object) -> bool:
    """True when ``item`` is a HostKey exactly as parse_host_keys builds it."""
    if not isinstance(item, HostKey) or not isinstance(item.key, str):
        return False
    try:
        if str(_ip(item.address, "known_hosts")) != item.address:
            return False
    except SshTrustError:
        return False
    if not _SAFE_TEXT_RE.fullmatch(item.key) or "\n" in item.key:
        return False
    blob = _decode_key(item.key)
    return blob is not None and base64.b64encode(blob).decode("ascii") == item.key


def _checked_keys(keys: Iterable[HostKey]) -> List[HostKey]:
    error = SshTrustError("known_hosts: keys must come from parse_host_keys")
    if isinstance(keys, (str, bytes)):
        raise error
    try:
        items = list(keys)
    except TypeError:
        raise error from None
    result: Dict[str, HostKey] = {}
    for item in items:
        if not _valid_host_key(item):
            raise error
        previous = result.get(item.address)
        if previous is not None and previous.key != item.key:
            raise SshTrustError("known_hosts: the same address has two different keys")
        result[item.address] = item
    return [result[address] for address in sorted(result, key=_sort_key)]


# --------------------------------------------------------------------------
# known_hosts
# --------------------------------------------------------------------------


def _lines_keepends(text: str) -> List[str]:
    return re.findall(r"[^\n]*\n|[^\n]+$", text)


def _check_existing(text: object, what: str) -> str:
    if not isinstance(text, str):
        raise SshTrustError(f"{what}: existing content must be text")
    if len(text.encode("utf-8", "surrogatepass")) > MAX_EXISTING_BYTES:
        raise SshTrustError(f"{what}: existing file is larger than 4 MiB")
    return text


def _plain_entry(entry: str) -> Optional[str]:
    """Normalized address of a plain known_hosts host entry (port 22 only)."""
    if entry.startswith("["):
        end = entry.find("]:")
        if end < 0 or entry[end + 2 :] != "22":
            return None
        entry = entry[1:end]
    try:
        return str(ipaddress.ip_address(entry))
    except ValueError:
        return None


def _hashed_match(entry: str, candidates: Sequence[str]) -> bool:
    parts = entry.split("|")
    if len(parts) != 4 or parts[0] != "" or parts[1] != "1":
        return False
    try:
        salt = base64.b64decode(parts[2].encode("ascii"), validate=True)
        digest = base64.b64decode(parts[3].encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError):
        return False
    for name in candidates:
        mac = hmac.new(salt, name.encode("ascii"), hashlib.sha1).digest()
        if hmac.compare_digest(mac, digest):
            return True
    return False


def _hosts_field_matches(field: str, address: str) -> bool:
    if field.startswith("|"):
        return _hashed_match(field, (address, f"[{address}]:22"))
    matched = False
    for entry in field.split(","):
        negated = entry.startswith("!")
        if _plain_entry(entry[1:] if negated else entry) == address:
            if negated:
                return False
            matched = True
    return matched


def merge_known_hosts(existing: str, keys: Iterable[HostKey]) -> KnownHostsMerge:
    """Append missing host keys to ``existing`` known_hosts text.

    Existing lines are kept byte-identical and in order. A node address with a
    different ssh-ed25519 key, or with a matching ``@revoked`` line, is a
    conflict and its line is never touched. Raises :class:`SshTrustError`.
    """
    _check_existing(existing, "known_hosts")
    wanted = _checked_keys(keys)
    blobs = {item.address: base64.b64decode(item.key) for item in wanted}
    same: Set[str] = set()
    conflicts: List[Conflict] = []
    for number, raw in enumerate(_lines_keepends(existing), start=1):
        fields = raw.split()
        if not fields or fields[0].startswith("#"):
            continue
        marker = ""
        if fields[0].startswith("@"):
            marker, fields = fields[0], fields[1:]
        if len(fields) < 3 or fields[1] != KEY_TYPE or marker == "@cert-authority":
            continue
        blob = _decode_key(fields[2])
        for address, wanted_blob in blobs.items():
            if not _hosts_field_matches(fields[0], address):
                continue
            if marker == "@revoked":
                if blob == wanted_blob:
                    conflicts.append(Conflict(address, REASON_REVOKED, number))
            elif marker:
                continue
            elif blob == wanted_blob:
                same.add(address)
            else:
                conflicts.append(Conflict(address, REASON_DIFFERENT_KEY, number))
    in_conflict = {item.address for item in conflicts}
    added = [k for k in wanted if k.address not in in_conflict and k.address not in same]
    unchanged = tuple(
        k.address for k in wanted if k.address not in in_conflict and k.address in same
    )
    text = existing
    if added:
        if text and not text.endswith("\n"):
            text += "\n"
        text += "".join(k.line() + "\n" for k in added)
    return KnownHostsMerge(
        text=text,
        added=tuple(k.address for k in added),
        unchanged=unchanged,
        conflicts=tuple(conflicts),
    )


# --------------------------------------------------------------------------
# ~/.ssh/config
# --------------------------------------------------------------------------


def _checked_addresses(addresses: Iterable[str]) -> List[str]:
    error = SshTrustError("ssh config: addresses must be a list")
    if isinstance(addresses, (str, bytes)):
        raise error
    try:
        iterator = iter(addresses)
    except TypeError:
        raise error from None
    result = set()
    for number, value in enumerate(iterator, start=1):
        if number > MAX_LINES:
            raise SshTrustError("ssh config: more than 1000 addresses")
        result.add(str(_ip(value, f"ssh config: address {number}")))
    if not result:
        raise SshTrustError("ssh config: no node address")
    return sorted(result, key=_sort_key)


def render_ssh_config_block(
    addresses: Iterable[str],
    *,
    user: str = DEFAULT_USER,
    identity_file: str = DEFAULT_IDENTITY_FILE,
) -> str:
    """The managed ``~/.ssh/config`` block, one ``Host`` per node address."""
    if not isinstance(user, str) or not _USER_RE.fullmatch(user):
        raise SshTrustError("ssh config: invalid user name (allowed: A-Z a-z 0-9 . _ -)")
    if not isinstance(identity_file, str) or not _IDENTITY_RE.fullmatch(identity_file):
        raise SshTrustError("ssh config: the identity file must be ~/.ssh/<name>")
    lines = [BEGIN_MARKER]
    for address in _checked_addresses(addresses):
        lines += [
            f"Host {address}",
            f"    User {user}",
            f"    IdentityFile {identity_file}",
            "    IdentitiesOnly yes",
            "    StrictHostKeyChecking yes",
            "    BatchMode yes",
            # OpenSSH must not add other host key types (rsa/ecdsa) learned
            # after authentication, nor write known_hosts.old: known_hosts
            # stays exactly the verified ssh-ed25519 set.
            "    UpdateHostKeys no",
        ]
    lines.append(END_MARKER)
    return "\n".join(lines) + "\n"


def _block_addresses(block: object) -> List[str]:
    """Node addresses of ``block``; it must be exactly a rendered block."""
    error = SshTrustError("ssh config: the block must come from render_ssh_config_block")
    if not isinstance(block, str) or not _SAFE_TEXT_RE.fullmatch(block):
        raise error
    addresses = []
    user = identity = None
    for line in block.split("\n"):
        if line.startswith("Host "):
            addresses.append(line[len("Host ") :])
        elif line.startswith("    User ") and user is None:
            user = line[len("    User ") :]
        elif line.startswith("    IdentityFile ") and identity is None:
            identity = line[len("    IdentityFile ") :]
    if user is None or identity is None or len(addresses) > MAX_LINES:
        raise error
    try:
        expected = render_ssh_config_block(addresses, user=user, identity_file=identity)
    except SshTrustError:
        raise error from None
    # A rendered block lists each address once, already sorted.
    if block != expected:
        raise error
    return addresses


def _marker(line: str) -> str:
    stripped = line.strip()
    if stripped.startswith(_BEGIN_PREFIX):
        if stripped != BEGIN_MARKER:
            raise SshTrustError("ssh config: malformed ostack-agent marker; nothing changed")
        return "begin"
    if stripped.startswith(_END_PREFIX):
        if stripped != END_MARKER:
            raise SshTrustError("ssh config: malformed ostack-agent marker; nothing changed")
        return "end"
    return ""


def _find_block(lines: Sequence[str]) -> Optional[Tuple[int, int]]:
    markers = [
        (index, kind) for index, line in enumerate(lines) for kind in [_marker(line)] if kind
    ]
    if not markers:
        return None
    if len(markers) != 2 or markers[0][1] != "begin" or markers[1][1] != "end":
        raise SshTrustError(
            "ssh config: ostack-agent markers are unpaired, nested or repeated; nothing changed"
        )
    return markers[0][0], markers[1][0]


def _tokens(value: str) -> List[str]:
    return [token.strip('"').lower() for token in value.split()]


def _pattern_list_matches(patterns: Sequence[str], address: str) -> Tuple[bool, bool]:
    """(matches, only via '*'): ssh pattern list semantics with negation."""
    positive = []
    for pattern in patterns:
        if not pattern:
            continue
        if pattern.startswith("!"):
            if fnmatch.fnmatchcase(address, pattern[1:]):
                return False, False
        elif fnmatch.fnmatchcase(address, pattern):
            positive.append(pattern)
    return bool(positive), bool(positive) and all(p == "*" for p in positive)


def _scan_line(
    raw: str, number: int, before: bool, addresses: Sequence[str]
) -> Tuple[List[Conflict], List[str]]:
    conflicts: List[Conflict] = []
    warnings: List[str] = []
    match = _CONFIG_LINE_RE.match(raw.rstrip("\r\n"))
    if not match or raw.lstrip().startswith("#"):
        return conflicts, warnings
    keyword, value = match.group(1).lower(), match.group(2)
    tokens = _tokens(value)
    if keyword == "include":
        warnings.append(f"line {number}: {WARN_INCLUDE}")
    elif keyword == "host":
        star = False
        for address in addresses:
            matched, only_star = _pattern_list_matches(tokens, address)
            if matched and only_star:
                star = True
            elif matched:
                conflicts.append(Conflict(address, REASON_HOST, number))
        if star and before:
            warnings.append(f"line {number}: {WARN_HOST_ALL}")
    elif keyword == "match":
        host_criteria = []
        other = False
        index = 0
        while index < len(tokens):
            criterion = tokens[index].lstrip("!")
            if criterion in ("all", "canonical", "final"):
                if criterion == "all" and before:
                    warnings.append(f"line {number}: {WARN_MATCH_ALL}")
                index += 1
                continue
            argument = tokens[index + 1] if index + 1 < len(tokens) else ""
            if criterion in ("host", "originalhost") and not tokens[index].startswith("!"):
                host_criteria.append(argument.split(","))
            else:
                other = True
            index += 2
        for patterns in host_criteria:
            for address in addresses:
                if _pattern_list_matches(patterns, address)[0]:
                    conflicts.append(Conflict(address, REASON_MATCH, number))
        if other and not host_criteria:
            warnings.append(f"line {number}: {WARN_MATCH_OTHER}")
    return conflicts, warnings


def merge_ssh_config(existing: str, block: str) -> SshConfigMerge:
    """Place the managed block in ``existing`` ``~/.ssh/config`` text.

    Without markers the block is appended at the end; one marked block is
    replaced in place; unpaired, nested or repeated markers raise
    :class:`SshTrustError`. Text outside the block stays byte-identical.
    """
    _check_existing(existing, "ssh config")
    addresses = _block_addresses(block)
    lines = _lines_keepends(existing)
    span = _find_block(lines)
    if span is None:
        prefix = existing if not existing or existing.endswith("\n") else existing + "\n"
        text = prefix + block
        action = "appended"
        outside = list(enumerate(lines, start=1))
        before_end = len(lines)
    else:
        start, end = span
        current = "".join(lines[start : end + 1])
        text = "".join(lines[:start]) + block + "".join(lines[end + 1 :])
        action = "unchanged" if current == block else "replaced"
        outside = [
            (number, line)
            for number, line in enumerate(lines, start=1)
            if not start < number <= end + 1
        ]
        before_end = start
    conflicts: List[Conflict] = []
    warnings: List[str] = []
    for number, raw in outside:
        found, warned = _scan_line(raw, number, number <= before_end, addresses)
        conflicts += found
        warnings += warned
    return SshConfigMerge(
        text=text, action=action, conflicts=tuple(conflicts), warnings=tuple(warnings)
    )
