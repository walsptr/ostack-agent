"""Load and validate ``config.yaml``.

The config holds only non-secret settings: platform, the clouds.yaml cloud
name, region, SSH user, the launcher deploy root and the node inventory. Credentials live in
``clouds.yaml`` (application credential, reader role) or environment
variables, never here: any key that looks like a secret is rejected.

Error messages name the offending field but never echo its value, so a
secret pasted into the wrong place does not leak into output.

Search order: explicit ``path`` -> ``$OSTACK_CONFIG`` -> ``./config.yaml``
-> ``~/.config/ostack-agent/config.yaml``. An explicit path or env value
that does not exist is an error; if no file is found at all the defaults
(``platform="auto"``, no nodes) are used.
"""

import ipaddress
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

import yaml

from ostack_agent.normalize import resolve_timezone

ENV_VAR = "OSTACK_CONFIG"
PLATFORMS = ("auto", "rhosp", "rhoso", "kolla")

_TOP_KEYS = frozenset(
    {"platform", "cloud", "region", "ssh_user", "log_timezone", "nodes", "deploy_root"}
)
_NODE_KEYS = frozenset({"name", "address", "roles", "log_timezone"})
DEFAULT_LOG_TIMEZONE = "UTC"

# Names end up in argv for ssh/oc/openstack: no leading "-", no shell or path chars.
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
_HOST_LABEL_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_SECRET_KEY_RE = re.compile(r"passw|passphrase|secret|token|key|credential", re.IGNORECASE)
_SAFE_KEY_RE = re.compile(r"[A-Za-z0-9_.-]{1,40}")
_MAX_DEPTH = 20
# NUL, C0/C1 control characters and DEL.
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class ConfigError(Exception):
    """Invalid, unreadable or missing configuration."""


@dataclass(frozen=True)
class Node:
    name: str
    address: str
    roles: Tuple[str, ...] = ()
    # Zone of timestamps without an offset in this node's logs; None means
    # the top-level Config.log_timezone.
    log_timezone: Optional[str] = None


@dataclass(frozen=True)
class Config:
    platform: str = "auto"
    cloud: Optional[str] = None
    region: Optional[str] = None
    ssh_user: Optional[str] = None
    nodes: Tuple[Node, ...] = ()
    log_timezone: str = DEFAULT_LOG_TIMEZONE
    # Directory holding .claude/skills and runtime/claude-settings.json for
    # `ostack chat` / `ostack ask`; None means the launcher default.
    deploy_root: Optional[str] = None

    def node_timezone(self, node: Node) -> str:
        """Effective ``log_timezone`` of ``node`` (node value wins)."""
        return node.log_timezone if node.log_timezone is not None else self.log_timezone

    def get_node(self, name: str) -> Node:
        for node in self.nodes:
            if node.name == name:
                return node
        raise ConfigError("unknown node (not listed in config nodes)")


def _safe_key(key: Any) -> str:
    """Key text that is safe to show in an error, else a placeholder."""
    text = key if isinstance(key, str) else str(key)
    if _SAFE_KEY_RE.fullmatch(text) and not _SECRET_KEY_RE.search(text):
        return text
    return "<unprintable key>"


def _secret_error(where: str) -> ConfigError:
    # Only the path is shown: the key text itself may carry the secret.
    return ConfigError(
        f"{where}: a key looks like a secret; config.yaml must not contain secrets, "
        "use clouds.yaml (application credential) or environment variables"
    )


def _reject_secrets(obj: Any, where: str, seen: Set[int], depth: int = 0) -> None:
    """Raise if any mapping key at any depth looks like a secret.

    Shared/self-referencing YAML anchors are visited once and nesting is
    capped, so hostile input cannot recurse forever or blow up in time.
    """
    if not isinstance(obj, (dict, list)):
        return
    if id(obj) in seen:
        return
    if depth > _MAX_DEPTH:
        raise ConfigError(f"{where}: nesting too deep (max {_MAX_DEPTH})")
    seen.add(id(obj))
    if isinstance(obj, dict):
        for key, value in obj.items():
            if _SECRET_KEY_RE.search(str(key)):
                raise _secret_error(where)
            _reject_secrets(value, f"{where}.{_safe_key(key)}", seen, depth + 1)
    else:
        for index, item in enumerate(obj):
            _reject_secrets(item, f"{where}[{index}]", seen, depth + 1)


def _check_keys(data: Dict[Any, Any], allowed: FrozenSet[str], where: str) -> None:
    for key in data:
        if key in allowed:
            continue
        if _SECRET_KEY_RE.search(str(key)):
            raise _secret_error(where)
        raise ConfigError(
            "{}: unknown key {!r} (allowed: {})".format(
                where, _safe_key(key), ", ".join(sorted(allowed))
            )
        )


def _name(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _NAME_RE.fullmatch(value):
        raise ConfigError(
            f"{where}: must be a name of 1-63 chars [A-Za-z0-9._-], starting with a letter or digit"
        )
    return value


def _optional_name(value: Any, where: str) -> Optional[str]:
    return None if value is None else _name(value, where)


def _log_timezone(value: Any, where: str) -> str:
    """Validated ``log_timezone`` (see normalize.resolve_timezone); never echoed."""
    try:
        resolve_timezone(value)
    except ValueError as exc:
        raise ConfigError(f"{where}: {exc}") from None
    return value


def _deploy_root(value: Any, where: str) -> str:
    """``~``-expanded absolute path without control characters; never echoed."""
    error = ConfigError(f"{where}: must be an absolute path (or ~/...) without control characters")
    if not isinstance(value, str) or not value:
        raise error
    if _CONTROL_RE.search(value):
        raise error
    expanded = os.path.expanduser(value)
    if not os.path.isabs(expanded) or _CONTROL_RE.search(expanded):
        raise error
    return expanded


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _address(value: Any, where: str) -> str:
    error = ConfigError(
        f"{where}: must be a hostname, IPv4 or IPv6 address (no user@, port or spaces)"
    )
    if not isinstance(value, str) or not value or len(value) > 253:
        raise error
    if "%" in value:  # IPv6 zone ids are not needed and widen the charset
        raise error
    if ":" in value:
        if _is_ip(value):
            return value
        raise error
    labels = value.split(".")
    if not all(_HOST_LABEL_RE.fullmatch(label) for label in labels):
        raise error
    # An all-digit last label means the user meant an IPv4 address.
    if labels[-1].isdigit() and not _is_ip(value):
        raise error
    return value


def _node(raw: Any, where: str) -> Node:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be a mapping with name and address")
    _check_keys(raw, _NODE_KEYS, where)
    for required in ("name", "address"):
        if required not in raw:
            raise ConfigError(f"{where}: missing required key {required!r}")
    roles_raw = raw.get("roles")
    if roles_raw is None:
        roles_raw = []
    if not isinstance(roles_raw, list):
        raise ConfigError(f"{where}.roles: must be a list of names")
    roles = tuple(_name(r, f"{where}.roles[{i}]") for i, r in enumerate(roles_raw))
    return Node(
        name=_name(raw["name"], where + ".name"),
        address=_address(raw["address"], where + ".address"),
        roles=roles,
        log_timezone=(
            None
            if raw.get("log_timezone") is None
            else _log_timezone(raw["log_timezone"], where + ".log_timezone")
        ),
    )


def parse_config(data: Any, source: str = "config") -> Config:
    """Validate already-parsed YAML data and build a :class:`Config`."""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"{source}: top level must be a mapping")
    # Top-level keys first: cheap, and rejects junk before any deep traversal.
    _check_keys(data, _TOP_KEYS, source)
    _reject_secrets(data, source, set())

    platform = data.get("platform", "auto")
    if platform is None:
        platform = "auto"
    if not isinstance(platform, str) or platform not in PLATFORMS:
        raise ConfigError("{}: platform must be one of: {}".format(source, ", ".join(PLATFORMS)))

    nodes_raw = data.get("nodes")
    if nodes_raw is None:
        nodes_raw = []
    if not isinstance(nodes_raw, list):
        raise ConfigError(f"{source}: nodes must be a list")
    nodes = tuple(_node(raw, f"{source}: nodes[{i}]") for i, raw in enumerate(nodes_raw))
    seen = set()
    for i, node in enumerate(nodes):
        if node.name in seen:
            raise ConfigError(f"{source}: nodes[{i}].name: duplicate node name")
        seen.add(node.name)

    return Config(
        platform=platform,
        cloud=_optional_name(data.get("cloud"), source + ": cloud"),
        region=_optional_name(data.get("region"), source + ": region"),
        ssh_user=_optional_name(data.get("ssh_user"), source + ": ssh_user"),
        nodes=nodes,
        log_timezone=(
            DEFAULT_LOG_TIMEZONE
            if data.get("log_timezone") is None
            else _log_timezone(data["log_timezone"], source + ": log_timezone")
        ),
        deploy_root=(
            None
            if data.get("deploy_root") is None
            else _deploy_root(data["deploy_root"], source + ": deploy_root")
        ),
    )


def _default_paths() -> List[str]:
    return [
        os.path.join(os.getcwd(), "config.yaml"),
        os.path.join(os.path.expanduser("~"), ".config", "ostack-agent", "config.yaml"),
    ]


def find_config(path: Optional[str] = None) -> Optional[str]:
    """Return the config file to use, or ``None`` if there is none."""
    explicit = path if path else os.environ.get(ENV_VAR)
    if explicit:
        label = "config path" if path else f"${ENV_VAR}"
        if not os.path.isfile(explicit):
            raise ConfigError(f"{label} does not point to a file: {explicit}")
        return explicit
    for candidate in _default_paths():
        if os.path.isfile(candidate):
            return candidate
    return None


def load_config(path: Optional[str] = None) -> Config:
    """Find, read and validate the config file (see module docstring)."""
    found = find_config(path)
    if found is None:
        return Config()
    try:
        with open(found, encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read {found}: {type(exc).__name__}") from None
    try:
        data = yaml.safe_load(text)
    except RecursionError:
        raise ConfigError(f"invalid YAML in {found}: nesting too deep") from None
    except yaml.YAMLError as exc:
        # The YAML error text quotes the offending line; report only its position.
        mark = getattr(exc, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark is not None else ""
        raise ConfigError(f"invalid YAML in {found}{where}") from None
    except Exception:
        # PyYAML constructors raise assorted errors (ValueError, KeyError,
        # IndexError, AttributeError, ...) whose text quotes the bad value.
        # Report only the file and do not chain the original exception.
        raise ConfigError(f"invalid YAML in {found}") from None
    return parse_config(data, found)
