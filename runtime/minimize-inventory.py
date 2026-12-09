"""Strip a TripleO ``ansible-inventory --list`` JSON to what config.yaml needs.

Run by runtime/write-agent-config.sh as the operator (never as the agent
user) with the trusted system python3::

    python3 -I -S runtime/minimize-inventory.py < listing > minimal

The full listing holds passwords in group and host variables
(``overcloud_admin_password``, ``transport_url`` ...). Only the minimal JSON
crosses to the config writer run as ostack-agent, whose interpreter and
packages that user can change. Kept, and nothing else:

* for every group: ``hosts`` and ``children`` (lists of strings) when
  present; ``vars`` and any other group key are dropped;
* ``_meta.hostvars.<host>``: an object with only ``ctlplane_ip`` when its
  value is a string, else an empty object (the host stays, so the config
  generator still reports a missing ctlplane IP).

Output: compact JSON with sorted keys and one trailing newline. Input of more
than 8 MiB, invalid JSON (also UTF-8 errors, integers of more than 32 digits
and deep nesting), or a structure of unexpected types: exit 1 with one fixed
line on stderr that never echoes the input, nothing on stdout. Stdlib only
(``json``, ``sys``), Python 3.9 compatible, no file, no process, no
environment variable; it does not import ostack_agent.
"""

import json
import sys

MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_INT_DIGITS = 32

ERR_INPUT = "inventory filter: cannot read the ansible-inventory output"
ERR_TOO_BIG = "inventory filter: the ansible-inventory output is larger than 8 MiB"
ERR_JSON = "inventory filter: the ansible-inventory output is not valid JSON"
ERR_SHAPE = (
    "inventory filter: the ansible-inventory output is not an inventory "
    "(groups with hosts/children lists of names and _meta.hostvars objects expected)"
)
ERR_OUTPUT = "inventory filter: cannot write the filtered inventory"
ERR_UNEXPECTED = "inventory filter: unexpected error"


class FilterError(Exception):
    """Fixed message for the operator; never holds input data."""


def _parse_int(text):
    # int() of a huge digit string is quadratic on Python 3.9.
    if len(text) > MAX_INT_DIGITS:
        raise ValueError("integer too long")
    return int(text)


def read_input(stream):
    """At most MAX_INPUT_BYTES bytes of ``stream``; more is an error."""
    chunks = []
    size = 0
    try:
        while size <= MAX_INPUT_BYTES:
            chunk = stream.read(MAX_INPUT_BYTES + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    except OSError:
        raise FilterError(ERR_INPUT) from None
    if size > MAX_INPUT_BYTES:
        raise FilterError(ERR_TOO_BIG)
    return b"".join(chunks)


def _names(value):
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise FilterError(ERR_SHAPE)
    return list(value)


def minimize(inventory):
    """The minimal inventory dict; raises FilterError on unexpected types."""
    if not isinstance(inventory, dict):
        raise FilterError(ERR_SHAPE)
    result = {}
    for name, body in inventory.items():
        if name == "_meta":
            continue
        if not isinstance(body, dict):
            raise FilterError(ERR_SHAPE)
        group = {}
        for key in ("hosts", "children"):
            value = body.get(key)
            if value is not None:
                group[key] = _names(value)
        result[name] = group
    meta = inventory.get("_meta")
    if meta is None:
        return result
    if not isinstance(meta, dict) or not isinstance(meta.get("hostvars"), dict):
        raise FilterError(ERR_SHAPE)
    hostvars = {}
    for host, vars_ in meta["hostvars"].items():
        if not isinstance(vars_, dict):
            raise FilterError(ERR_SHAPE)
        address = vars_.get("ctlplane_ip")
        hostvars[host] = {"ctlplane_ip": address} if isinstance(address, str) else {}
    result["_meta"] = {"hostvars": hostvars}
    return result


def minimize_bytes(raw):
    """Minimal JSON bytes for the listing ``raw``; raises FilterError."""
    try:
        inventory = json.loads(raw.decode("utf-8"), parse_int=_parse_int)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise FilterError(ERR_JSON) from None
    text = json.dumps(minimize(inventory), sort_keys=True, separators=(",", ":"))
    return text.encode("ascii") + b"\n"


def main(stdin=None, stdout=None, stderr=None):
    stdin = sys.stdin.buffer if stdin is None else stdin
    stdout = sys.stdout.buffer if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    try:
        data = minimize_bytes(read_input(stdin))
    except FilterError as exc:
        stderr.write(str(exc) + "\n")
        return 1
    except BaseException:  # noqa: BLE001 - never a traceback with input data
        stderr.write(ERR_UNEXPECTED + "\n")
        return 1
    try:
        stdout.write(data)
        stdout.flush()
    except (OSError, ValueError):
        stderr.write(ERR_OUTPUT + "\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
