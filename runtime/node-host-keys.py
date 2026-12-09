"""Turn the ed25519 host keys of the TripleO nodes into ssh_writer input.

Run by runtime/write-agent-ssh-trust.sh as the operator (never as the agent
user) with the trusted system python3, in two modes::

    python3 -I -S runtime/node-host-keys.py targets < minimal-inventory
    python3 -I -S runtime/node-host-keys.py keys TARGETS < ansible-one-line-output

``targets`` reads the minimal inventory JSON of runtime/minimize-inventory.py
and prints one line ``host1=ip1,host2=ip2,...`` (sorted by host name): the
hosts of the group ``Controller`` and of every ``Compute*`` group
(``^Compute[A-Za-z0-9]*$``), nested ``children`` resolved, with the same
rules as runtime/node-timezones.py and the config generator. Every name must
be a config node name (``[A-Za-z0-9][A-Za-z0-9._-]{0,62}``) and must not also
be a group name; every host must have a ``ctlplane_ip`` string that is a
usable IPv4 or IPv6 address (printed normalized). Two hosts with the same
address are an error.

``keys TARGETS`` checks ``TARGETS`` again (the line of ``targets``: unique
names, canonical and unique addresses) and reads the ``--one-line`` output
of the ad-hoc Ansible ``ansible.builtin.slurp`` of
``/etc/ssh/ssh_host_ed25519_key.pub`` on exactly those hosts. Every host must
have exactly one ``<host> | SUCCESS => {json}`` line with ``encoding`` equal
to ``base64`` and a valid base64 ``content``; the decoded file must be one
line ``ssh-ed25519 <base64> [comment]`` (final newline optional, printable
ASCII only, at most 16 KiB) whose key is canonical base64 of exactly the
ed25519 wire format (``string "ssh-ed25519"`` + ``string`` of 32 bytes).
Output: one line ``<ip> ssh-ed25519 <base64>`` per host, comment dropped,
sorted by address (IPv4 before IPv6, numerically), the input format of
``ostack_agent.ssh_trust.parse_host_keys``.

Anything else (a host unreachable, failed or skipped, missing or reported
twice, a host not asked for, ``CHANGED``, any other output line, colour
codes, invalid UTF-8 or JSON, integers of more than 32 digits, another key
type, more than one key line, markers such as ``@cert-authority``) is an
error: exit 1 with one fixed line on stderr that never echoes the input, a
host name, an address or a key, nothing on stdout; exit 2 on a usage error.
Stdlib only (``base64``, ``binascii``, ``ipaddress``, ``json``, ``re``,
``sys``), Python 3.9 compatible, no file, no process, no environment
variable; it does not import ostack_agent.
"""

import base64
import binascii
import ipaddress
import json
import re
import sys

MAX_INVENTORY_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_LINE_CHARS = 64 * 1024
MAX_KEY_FILE_BYTES = 16 * 1024
MAX_HOSTS = 1000
MAX_CHILDREN_DEPTH = 16
MAX_INT_DIGITS = 32
# 63 name chars + "=" + 45 address chars + "," per host.
MAX_TARGETS_CHARS = MAX_HOSTS * 110

CONTROLLER_GROUP = "Controller"
COMPUTE_GROUP_RE = re.compile(r"Compute[A-Za-z0-9]*")
# Same pattern as config node names (kept equal by a test).
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
TARGET_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,62})=([0-9A-Fa-f:.]{2,45})")
SUCCESS_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,62}) \| SUCCESS => (\{.*\})")
FAILED_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,62}) \| (?:UNREACHABLE!|FAILED!|SKIPPED)")
KEY_FILE_RE = re.compile(r"[\x20-\x7e]*\n?")
KEY_LINE_RE = re.compile(r"ssh-ed25519 ([A-Za-z0-9+/]+={0,2})(?: [\x21-\x7e][\x20-\x7e]*)?")

KEY_TYPE = b"ssh-ed25519"
ED25519_KEY_LEN = 32
BLOB_LEN = 4 + len(KEY_TYPE) + 4 + ED25519_KEY_LEN

ERR_USAGE = "node host keys: usage: node-host-keys.py targets | keys TARGETS"
ERR_INPUT = "node host keys: cannot read the input"
ERR_INVENTORY = "node host keys: the filtered inventory is not valid"
ERR_NO_CONTROLLER = (
    "node host keys: no host in group Controller; is this a TripleO overcloud inventory?"
)
ERR_TOO_MANY = f"node host keys: more than {MAX_HOSTS} nodes"
ERR_DEPTH = f"node host keys: group children nested deeper than {MAX_CHILDREN_DEPTH} levels"
ERR_HOST_NAME = (
    "node host keys: a host name is not a valid config node name or is also a group name"
)
ERR_NO_IP = "node host keys: a node has no ctlplane_ip; fix the inventory and run again"
ERR_BAD_IP = (
    "node host keys: a node has an invalid ctlplane_ip (must be a usable IPv4 or IPv6 address)"
)
ERR_SAME_IP = "node host keys: two nodes have the same ctlplane_ip"
ERR_TARGETS = "node host keys: the target list is not valid"
ERR_TOO_BIG = "node host keys: the ansible output is larger than 4 MiB"
ERR_OUTPUT = "node host keys: the ansible output is not readable"
ERR_FAILED = "node host keys: a node is unreachable or its slurp of the host key failed"
ERR_MISSING = "node host keys: a node is missing from the ansible output"
ERR_TWICE = "node host keys: a node is reported more than once in the ansible output"
ERR_CONTENT = "node host keys: the slurp result of a node has no valid base64 content"
ERR_KEY_LINES = "node host keys: the host key file of a node does not hold exactly one line"
ERR_KEY = "node host keys: the host key of a node is not a valid ssh-ed25519 public key"
ERR_WRITE = "node host keys: cannot write the result"
ERR_UNEXPECTED = "node host keys: unexpected error"


class HostKeyError(Exception):
    """Fixed message for the operator; never holds input data."""


def _parse_int(text):
    # int() of a huge digit string is quadratic on Python 3.9.
    if len(text) > MAX_INT_DIGITS:
        raise ValueError("integer too long")
    return int(text)


def read_input(stream, limit, too_big):
    """At most ``limit`` bytes of ``stream``; more raises ``too_big``."""
    chunks = []
    size = 0
    try:
        while size <= limit:
            chunk = stream.read(limit + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    except OSError:
        raise HostKeyError(ERR_INPUT) from None
    if size > limit:
        raise HostKeyError(too_big)
    return b"".join(chunks)


def unusable(address):
    """True for an address no node can be reached at over ssh (as the generator)."""
    mapped = getattr(address, "ipv4_mapped", None)
    candidates = (address, mapped) if mapped is not None else (address,)
    return any(
        ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_link_local
        for ip in candidates
    )


def node_address(value):
    """The normalized address text of ``value``, or None when it is not usable."""
    # Scope ids ("%eth0") are accepted by ipaddress on Python >= 3.9: refused.
    if not isinstance(value, str) or "%" in value:
        return None
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    if unusable(address):
        return None
    return str(address)


def _sort_key(address):
    ip = ipaddress.ip_address(address)
    return (ip.version, int(ip))


# --- targets -------------------------------------------------------------------


def _groups(inventory):
    if not isinstance(inventory, dict):
        raise HostKeyError(ERR_INVENTORY)
    groups = {}
    for name, body in inventory.items():
        if name == "_meta":
            continue
        if not isinstance(body, dict):
            raise HostKeyError(ERR_INVENTORY)
        lists = {}
        for key in ("hosts", "children"):
            value = body.get(key, [])
            if not isinstance(value, list) or not all(isinstance(i, str) for i in value):
                raise HostKeyError(ERR_INVENTORY)
            lists[key] = value
        groups[name] = lists
    return groups


def _hostvars(inventory):
    meta = inventory.get("_meta", {})
    if not isinstance(meta, dict):
        raise HostKeyError(ERR_INVENTORY)
    hostvars = meta.get("hostvars", {})
    if not isinstance(hostvars, dict):
        raise HostKeyError(ERR_INVENTORY)
    return hostvars


def _resolve(groups, roots):
    """Hosts of ``roots`` and their nested children (breadth first)."""
    level = [root for root in roots if root in groups]
    seen = set(level)
    hosts = set()
    depth = 0
    while level:
        if depth > MAX_CHILDREN_DEPTH:
            raise HostKeyError(ERR_DEPTH)
        following = []
        for group in level:
            hosts.update(groups[group]["hosts"])
            if len(hosts) > MAX_HOSTS:
                raise HostKeyError(ERR_TOO_MANY)
            for child in groups[group]["children"]:
                if child in groups and child not in seen:
                    seen.add(child)
                    following.append(child)
        level = following
        depth += 1
    return hosts


def node_targets(inventory):
    """Sorted ``(host, address)`` of the Controller and Compute* hosts."""
    groups = _groups(inventory)
    hostvars = _hostvars(inventory)
    controllers = _resolve(groups, [CONTROLLER_GROUP])
    if not controllers:
        raise HostKeyError(ERR_NO_CONTROLLER)
    computes = _resolve(groups, sorted(g for g in groups if COMPUTE_GROUP_RE.fullmatch(g)))
    hosts = controllers | computes
    if len(hosts) > MAX_HOSTS:
        raise HostKeyError(ERR_TOO_MANY)
    for name in hosts:
        if not NAME_RE.fullmatch(name) or name in groups:
            raise HostKeyError(ERR_HOST_NAME)
    targets = []
    for name in sorted(hosts):
        vars_ = hostvars.get(name)
        value = vars_.get("ctlplane_ip") if isinstance(vars_, dict) else None
        if value is None:
            raise HostKeyError(ERR_NO_IP)
        address = node_address(value)
        if address is None:
            raise HostKeyError(ERR_BAD_IP)
        targets.append((name, address))
    if len({address for _name, address in targets}) != len(targets):
        raise HostKeyError(ERR_SAME_IP)
    return targets


def targets_bytes(raw):
    """The ``host=ip,...`` line for the minimal inventory ``raw``."""
    try:
        inventory = json.loads(raw.decode("utf-8"), parse_int=_parse_int)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise HostKeyError(ERR_INVENTORY) from None
    line = ",".join(f"{name}={address}" for name, address in node_targets(inventory))
    return (line + "\n").encode("ascii")


# --- keys ----------------------------------------------------------------------


def parse_targets(text):
    """``{host: address}`` of a ``targets`` line; raises HostKeyError."""
    if not isinstance(text, str) or len(text) > MAX_TARGETS_CHARS:
        raise HostKeyError(ERR_TARGETS)
    items = text.split(",")
    if len(items) > MAX_HOSTS:
        raise HostKeyError(ERR_TARGETS)
    targets = {}
    for item in items:
        match = TARGET_RE.fullmatch(item)
        if match is None or match.group(1) in targets:
            raise HostKeyError(ERR_TARGETS)
        if node_address(match.group(2)) != match.group(2):
            raise HostKeyError(ERR_TARGETS)
        targets[match.group(1)] = match.group(2)
    if len(set(targets.values())) != len(targets):
        raise HostKeyError(ERR_SAME_IP)
    return targets


def host_key(result):
    """Canonical base64 key blob of one SUCCESS slurp result; raises HostKeyError."""
    if not isinstance(result, dict):
        raise HostKeyError(ERR_OUTPUT)
    content = result.get("content")
    if (
        result.get("encoding") != "base64"
        or not isinstance(content, str)
        or len(content) > MAX_KEY_FILE_BYTES * 2
    ):
        raise HostKeyError(ERR_CONTENT)
    try:
        data = base64.b64decode(content.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        raise HostKeyError(ERR_CONTENT) from None
    if len(data) > MAX_KEY_FILE_BYTES:
        raise HostKeyError(ERR_KEY)
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise HostKeyError(ERR_KEY) from None
    body = text[:-1] if text.endswith("\n") else text
    if "\n" in body:
        raise HostKeyError(ERR_KEY_LINES)
    if not KEY_FILE_RE.fullmatch(text):
        raise HostKeyError(ERR_KEY)
    match = KEY_LINE_RE.fullmatch(body)
    if match is None:
        raise HostKeyError(ERR_KEY)
    key = match.group(1)
    try:
        blob = base64.b64decode(key.encode("ascii"), validate=True)
    except (binascii.Error, ValueError):
        raise HostKeyError(ERR_KEY) from None
    if (
        len(blob) != BLOB_LEN
        or base64.b64encode(blob).decode("ascii") != key
        or int.from_bytes(blob[0:4], "big") != len(KEY_TYPE)
        or blob[4 : 4 + len(KEY_TYPE)] != KEY_TYPE
        or int.from_bytes(blob[4 + len(KEY_TYPE) : 8 + len(KEY_TYPE)], "big") != ED25519_KEY_LEN
    ):
        raise HostKeyError(ERR_KEY)
    return key


def host_keys(text, targets):
    """``<ip> ssh-ed25519 <base64>`` lines for ``targets``; raises HostKeyError."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    # A failure of any expected host wins over everything else.
    for line in lines:
        match = FAILED_RE.match(line)
        if match is not None and match.group(1) in targets:
            raise HostKeyError(ERR_FAILED)
    keys = {}
    for line in lines:
        if len(line) > MAX_LINE_CHARS:
            raise HostKeyError(ERR_OUTPUT)
        match = SUCCESS_RE.fullmatch(line)
        if match is None or match.group(1) not in targets:
            raise HostKeyError(ERR_OUTPUT)
        host = match.group(1)
        if host in keys:
            raise HostKeyError(ERR_TWICE)
        try:
            result = json.loads(match.group(2), parse_int=_parse_int)
        except (ValueError, RecursionError):
            raise HostKeyError(ERR_OUTPUT) from None
        keys[host] = host_key(result)
    if set(keys) != set(targets):
        raise HostKeyError(ERR_MISSING)
    by_address = {targets[host]: key for host, key in keys.items()}
    return [
        f"{address} ssh-ed25519 {by_address[address]}"
        for address in sorted(by_address, key=_sort_key)
    ]


def keys_bytes(raw, targets):
    """The ssh_writer input for the ansible output ``raw`` and ``{host: address}``."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise HostKeyError(ERR_OUTPUT) from None
    return "".join(line + "\n" for line in host_keys(text, targets)).encode("ascii")


# --- main ----------------------------------------------------------------------


def _write_all(stream, data):
    view = memoryview(data)
    while view:
        written = stream.write(view)
        if written is None:
            raise OSError("non-blocking write")
        view = view[written:]
    flush = getattr(stream, "flush", None)
    if flush is not None:
        flush()


def _std_streams():
    # The raw stdout has no buffer: a failed write leaves nothing behind for the
    # interpreter to flush (and fail on) again at exit.
    stdin = getattr(sys.stdin, "buffer", None)
    out_buffer = getattr(sys.stdout, "buffer", None)
    stdout = getattr(out_buffer, "raw", out_buffer)
    return stdin, stdout


def main(argv=None, stdin=None, stdout=None, stderr=None):
    argv = sys.argv[1:] if argv is None else argv
    default_stdin, default_stdout = _std_streams()
    stdin = default_stdin if stdin is None else stdin
    stdout = default_stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    if argv == ["targets"]:
        mode = "targets"
    elif len(argv) == 2 and argv[0] == "keys":
        mode = "keys"
    else:
        stderr.write(ERR_USAGE + "\n")
        return 2
    try:
        if stdin is None:
            raise HostKeyError(ERR_INPUT)
        if mode == "targets":
            data = targets_bytes(read_input(stdin, MAX_INVENTORY_BYTES, ERR_INVENTORY))
        else:
            targets = parse_targets(argv[1])
            data = keys_bytes(read_input(stdin, MAX_OUTPUT_BYTES, ERR_TOO_BIG), targets)
    except HostKeyError as exc:
        stderr.write(str(exc) + "\n")
        return 1
    except BaseException:  # noqa: BLE001 - never a traceback with input data
        stderr.write(ERR_UNEXPECTED + "\n")
        return 1
    try:
        if stdout is None:
            raise OSError("no stdout")
        _write_all(stdout, data)
    except (OSError, ValueError):
        stderr.write(ERR_WRITE + "\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
