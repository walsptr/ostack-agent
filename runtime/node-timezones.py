"""Find the one time zone of the TripleO nodes from ``stat /etc/localtime``.

Run by runtime/write-agent-config.sh as the operator (never as the agent
user) with the trusted system python3, in two modes::

    python3 -I -S runtime/node-timezones.py hosts < minimal-inventory
    python3 -I -S runtime/node-timezones.py zone HOSTS < ansible-one-line-output

``hosts`` reads the minimal inventory JSON of runtime/minimize-inventory.py
and prints the Ansible host pattern of the nodes that go into config.yaml:
the hosts of the group ``Controller`` and of every ``Compute*`` group
(``^Compute[A-Za-z0-9]*$``), nested ``children`` resolved, sorted and joined
with commas on one line. Every name must be a config node name
(``[A-Za-z0-9][A-Za-z0-9._-]{0,62}``) and must not also be a group name, so
the pattern can only ever match those hosts.

``zone HOSTS`` reads the ``--one-line`` output of the ad-hoc Ansible
``ansible.builtin.stat`` of ``/etc/localtime`` on exactly the hosts of the
pattern ``HOSTS`` and prints one zone name: every host must have exactly one
``<host> | SUCCESS => {json}`` line whose ``stat`` says that
``/etc/localtime`` is a symlink to ``[../]*[/]usr/share/zoneinfo/<zone>``
(``<zone>``: one to three components of ``[A-Za-z0-9_+-]``, not under
``posix/`` or ``right/``); ``UTC``, ``Etc/UTC``, ``Etc/Universal``,
``Etc/Zulu``, ``Universal`` and ``Zulu`` print ``UTC``. All hosts must have
the same zone. Anything else (a host unreachable, failed, missing or
reported twice, not a symlink, an unknown target, mixed zones, any other
output line, more than 4 MiB of input) is an error.

Errors: exit 1 with one fixed line on stderr that never echoes the input or
a host name, nothing on stdout; exit 2 on a usage error. Stdlib only
(``json``, ``re``, ``sys``), Python 3.9 compatible, no file, no process, no
environment variable; it does not import ostack_agent.
"""

import json
import re
import sys

MAX_INVENTORY_BYTES = 8 * 1024 * 1024
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
MAX_LINE_CHARS = 64 * 1024
MAX_HOSTS = 1000
MAX_CHILDREN_DEPTH = 16
MAX_INT_DIGITS = 32

CONTROLLER_GROUP = "Controller"
COMPUTE_GROUP_RE = re.compile(r"Compute[A-Za-z0-9]*")
# Same pattern as config node names (kept equal by a test).
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
PATTERN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}(?:,[A-Za-z0-9][A-Za-z0-9._-]{0,62})*")
SUCCESS_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,62}) \| SUCCESS => (\{.*\})")
FAILED_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,62}) \| (?:UNREACHABLE!|FAILED!|SKIPPED)")
ZONE_PATH_RE = re.compile(
    r"(?:/|(?:\.\./)+)usr/share/zoneinfo/([A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+){0,2})"
)
UTC_ALIASES = frozenset({"UTC", "Etc/UTC", "Etc/Universal", "Etc/Zulu", "Universal", "Zulu"})
REFUSED_AREAS = frozenset({"posix", "right"})

_HINT = "; set the zone with --log-timezone TZ"
ERR_USAGE = "node time zones: usage: node-timezones.py hosts | zone HOSTS"
ERR_INPUT = "node time zones: cannot read the input" + _HINT
ERR_INVENTORY = "node time zones: the filtered inventory is not valid" + _HINT
ERR_NO_CONTROLLER = (
    "node time zones: no host in group Controller; is this a TripleO overcloud inventory?"
)
ERR_TOO_MANY = f"node time zones: more than {MAX_HOSTS} nodes" + _HINT
ERR_DEPTH = (
    f"node time zones: group children nested deeper than {MAX_CHILDREN_DEPTH} levels" + _HINT
)
ERR_HOST_NAME = (
    "node time zones: a host name is not a valid config node name or is also a group name" + _HINT
)
ERR_TOO_BIG = "node time zones: the ansible output is larger than 4 MiB" + _HINT
ERR_OUTPUT = "node time zones: the ansible output is not readable" + _HINT
ERR_FAILED = "node time zones: a node is unreachable or its stat of /etc/localtime failed" + _HINT
ERR_MISSING = "node time zones: a node is missing from the ansible output" + _HINT
ERR_TWICE = "node time zones: a node is reported more than once in the ansible output" + _HINT
ERR_NOT_LINK = "node time zones: /etc/localtime on a node is not a symlink" + _HINT
ERR_UNKNOWN = "node time zones: /etc/localtime on a node points to an unknown zone" + _HINT
ERR_MIXED = (
    "node time zones: the nodes have different time zones (per-node zones are not "
    "supported here)" + _HINT
)
ERR_WRITE = "node time zones: cannot write the result" + _HINT
ERR_UNEXPECTED = "node time zones: unexpected error" + _HINT


class ZoneError(Exception):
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
        raise ZoneError(ERR_INPUT) from None
    if size > limit:
        raise ZoneError(too_big)
    return b"".join(chunks)


# --- hosts ---------------------------------------------------------------------


def _groups(inventory):
    if not isinstance(inventory, dict):
        raise ZoneError(ERR_INVENTORY)
    groups = {}
    for name, body in inventory.items():
        if name == "_meta":
            continue
        if not isinstance(body, dict):
            raise ZoneError(ERR_INVENTORY)
        lists = {}
        for key in ("hosts", "children"):
            value = body.get(key, [])
            if not isinstance(value, list) or not all(isinstance(i, str) for i in value):
                raise ZoneError(ERR_INVENTORY)
            lists[key] = value
        groups[name] = lists
    return groups


def _resolve(groups, roots):
    """Hosts of ``roots`` and their nested children (breadth first)."""
    level = [root for root in roots if root in groups]
    seen = set(level)
    hosts = set()
    depth = 0
    while level:
        if depth > MAX_CHILDREN_DEPTH:
            raise ZoneError(ERR_DEPTH)
        following = []
        for group in level:
            hosts.update(groups[group]["hosts"])
            if len(hosts) > MAX_HOSTS:
                raise ZoneError(ERR_TOO_MANY)
            for child in groups[group]["children"]:
                if child in groups and child not in seen:
                    seen.add(child)
                    following.append(child)
        level = following
        depth += 1
    return hosts


def node_hosts(inventory):
    """Sorted names of the Controller and Compute* hosts; raises ZoneError."""
    groups = _groups(inventory)
    controllers = _resolve(groups, [CONTROLLER_GROUP])
    if not controllers:
        raise ZoneError(ERR_NO_CONTROLLER)
    computes = _resolve(groups, sorted(g for g in groups if COMPUTE_GROUP_RE.fullmatch(g)))
    hosts = controllers | computes
    if len(hosts) > MAX_HOSTS:
        raise ZoneError(ERR_TOO_MANY)
    for name in hosts:
        if not NAME_RE.fullmatch(name) or name in groups:
            raise ZoneError(ERR_HOST_NAME)
    return sorted(hosts)


def hosts_bytes(raw):
    """The host pattern line for the minimal inventory ``raw``."""
    try:
        inventory = json.loads(raw.decode("utf-8"), parse_int=_parse_int)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ZoneError(ERR_INVENTORY) from None
    return (",".join(node_hosts(inventory)) + "\n").encode("ascii")


# --- zone ----------------------------------------------------------------------


def zone_name(path):
    """The zone name of a symlink target, or None when it is not a known zone."""
    if not isinstance(path, str):
        return None
    match = ZONE_PATH_RE.fullmatch(path)
    if match is None:
        return None
    name = match.group(1)
    if name.split("/", 1)[0] in REFUSED_AREAS:
        return None
    return "UTC" if name in UTC_ALIASES else name


def _host_zone(result):
    """Zone of one SUCCESS result object; raises ZoneError."""
    if not isinstance(result, dict) or not isinstance(result.get("stat"), dict):
        raise ZoneError(ERR_OUTPUT)
    info = result["stat"]
    if info.get("exists") is not True or info.get("islnk") is not True:
        raise ZoneError(ERR_NOT_LINK)
    zone = zone_name(info.get("lnk_target"))
    if zone is None:
        zone = zone_name(info.get("lnk_source"))
    if zone is None:
        raise ZoneError(ERR_UNKNOWN)
    return zone


def common_zone(text, hosts):
    """The one zone of ``hosts`` in the one-line output ``text``; raises ZoneError."""
    expected = set(hosts)
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    # A failure of any expected host wins over everything else.
    for line in lines:
        match = FAILED_RE.match(line)
        if match is not None and match.group(1) in expected:
            raise ZoneError(ERR_FAILED)
    zones = {}
    for line in lines:
        if len(line) > MAX_LINE_CHARS:
            raise ZoneError(ERR_OUTPUT)
        match = SUCCESS_RE.fullmatch(line)
        if match is None or match.group(1) not in expected:
            raise ZoneError(ERR_OUTPUT)
        host = match.group(1)
        if host in zones:
            raise ZoneError(ERR_TWICE)
        try:
            result = json.loads(match.group(2), parse_int=_parse_int)
        except (ValueError, RecursionError):
            raise ZoneError(ERR_OUTPUT) from None
        zones[host] = _host_zone(result)
    if set(zones) != expected:
        raise ZoneError(ERR_MISSING)
    found = set(zones.values())
    if len(found) != 1:
        raise ZoneError(ERR_MIXED)
    return found.pop()


def zone_bytes(raw, pattern):
    """The zone line for the ansible output ``raw`` and host ``pattern``."""
    hosts = pattern.split(",")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ZoneError(ERR_OUTPUT) from None
    return (common_zone(text, hosts) + "\n").encode("ascii")


# --- main ----------------------------------------------------------------------


def main(argv=None, stdin=None, stdout=None, stderr=None):
    argv = sys.argv[1:] if argv is None else argv
    stdin = sys.stdin.buffer if stdin is None else stdin
    stdout = sys.stdout.buffer if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    if argv == ["hosts"]:
        mode = "hosts"
    elif (
        len(argv) == 2
        and argv[0] == "zone"
        and PATTERN_RE.fullmatch(argv[1])
        and argv[1].count(",") < MAX_HOSTS
    ):
        mode = "zone"
    else:
        stderr.write(ERR_USAGE + "\n")
        return 2
    try:
        if mode == "hosts":
            data = hosts_bytes(read_input(stdin, MAX_INVENTORY_BYTES, ERR_INVENTORY))
        else:
            data = zone_bytes(read_input(stdin, MAX_OUTPUT_BYTES, ERR_TOO_BIG), argv[1])
    except ZoneError as exc:
        stderr.write(str(exc) + "\n")
        return 1
    except BaseException:  # noqa: BLE001 - never a traceback with input data
        stderr.write(ERR_UNEXPECTED + "\n")
        return 1
    try:
        stdout.write(data)
        stdout.flush()
    except (OSError, ValueError):
        stderr.write(ERR_WRITE + "\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
