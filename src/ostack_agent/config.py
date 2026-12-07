"""Load and validate ``config.yaml``.

The config holds only non-secret settings: platform, the clouds.yaml cloud
name, region, SSH user, the launcher deploy root, the node inventory and the
optional ``agent:`` provider settings. Credentials live in ``clouds.yaml``
(application credential, reader role) or environment variables, never here:
any key that looks like a secret is rejected. The single exception is the
exact path ``agent.api_key_env``, whose value is the NAME of an environment
variable (validated as such), never the key itself.

Error messages name the offending field but never echo its value, so a
secret pasted into the wrong place does not leak into output.

Search order: explicit ``path`` -> ``$OSTACK_CONFIG`` -> ``./config.yaml``
-> ``~/.config/ostack-agent/config.yaml``. An explicit path or env value
that does not exist is an error; if no file is found at all the defaults
(``platform="auto"``, no nodes) are used.
"""

import ipaddress
import math
import os
import re
import urllib.parse
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

import yaml

from ostack_agent.normalize import resolve_timezone

ENV_VAR = "OSTACK_CONFIG"
PLATFORMS = ("auto", "rhosp", "rhoso", "kolla")

_TOP_KEYS = frozenset(
    {
        "platform",
        "cloud",
        "region",
        "ssh_user",
        "log_timezone",
        "nodes",
        "deploy_root",
        "agent",
        "openstack_cli",
    }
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
# openstack_cli: absolute path of the openstack binary (osc.py checks the file).
OPENSTACK_CLI_MAX = 4096

# --- agent: section --------------------------------------------------------
# Kept in sync with the caps of the agent loop (agent/loop.py) by a test;
# config.py must not import the agent package (read tool modules never do).
AGENT_PROVIDERS = ("openai-compat", "claude-code")
AGENT_MAX_STEPS_CAP = 50
AGENT_TIMEOUT_CAP_S = 1800
AGENT_DEFAULT_MAX_STEPS = 20
AGENT_DEFAULT_TIMEOUT_S = 600
_AGENT_KEYS = frozenset(
    {"provider", "base_url", "model", "models", "api_key_env", "max_steps", "timeout_s"}
)
# agent.models: extra model names selectable with /model in the chat.
AGENT_MODELS_MAX = 16
# The only path where a key containing "key" is allowed (see _reject_secrets).
_SECRET_EXEMPT_PATHS = frozenset({("agent", "api_key_env")})
_BASE_URL_MAX = 2048
# Printable ASCII without space and backslash.
_URL_CHARS_RE = re.compile(r"[\x21-\x5b\x5d-\x7e]+")
_MODEL_RE = re.compile(r"[A-Za-z0-9._:/@][A-Za-z0-9._:/@-]{0,127}")
_ENV_NAME_RE = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_ENV_NAME_MAX = 64
# Env vars whose value must never be sent to an LLM provider as a bearer
# token: OpenStack credentials and common non-key variables.
_ENV_DENY_NAMES = frozenset({"PATH", "HOME", "USER", "SHELL", "OSTACK_CONFIG"})
_ENV_DENY_PREFIXES = ("OS_", "LD_", "PYTHON", "SSH_")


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
class AgentConfig:
    """Validated ``agent:`` section. Holds no secret: ``api_key_env`` is the
    NAME of the environment variable carrying the provider key."""

    provider: str
    model: Optional[str] = None
    base_url: Optional[str] = None
    api_key_env: Optional[str] = None
    max_steps: int = AGENT_DEFAULT_MAX_STEPS
    timeout_s: float = AGENT_DEFAULT_TIMEOUT_S
    # Extra model names (agent.models) the chat may switch to with /model.
    models: Tuple[str, ...] = ()

    def available_models(self) -> Tuple[str, ...]:
        """``model`` first, then ``models``, without duplicates (the /model allowlist)."""
        names = ([self.model] if self.model else []) + list(self.models)
        # The loader only yields strings; the filter guards an AgentConfig
        # built directly (tests, callers) with a non-string name.
        return tuple(dict.fromkeys(name for name in names if isinstance(name, str)))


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
    # Optional `agent:` section (LLM provider for ostack-agent); None if absent.
    agent: Optional["AgentConfig"] = None
    # Absolute path of the `openstack` binary; None means <venv bin>/openstack
    # (see osc.resolve_openstack).
    openstack_cli: Optional[str] = None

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


def _reject_secrets(
    obj: Any,
    where: str,
    seen: Set[int],
    depth: int = 0,
    path: Optional[Tuple[Any, ...]] = (),
) -> None:
    """Raise if any mapping key at any depth looks like a secret.

    Shared/self-referencing YAML anchors are visited once and nesting is
    capped, so hostile input cannot recurse forever or blow up in time.
    ``path`` is the structural path of ``obj`` from the top-level mapping
    (``None`` once inside a list); a key is exempt only when its full path is
    in :data:`_SECRET_EXEMPT_PATHS`.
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
            key_path = None if path is None else path + (key,)
            if _SECRET_KEY_RE.search(str(key)) and key_path not in _SECRET_EXEMPT_PATHS:
                raise _secret_error(where)
            _reject_secrets(value, f"{where}.{_safe_key(key)}", seen, depth + 1, key_path)
    else:
        for index, item in enumerate(obj):
            _reject_secrets(item, f"{where}[{index}]", seen, depth + 1, None)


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


def _openstack_cli(value: Any, where: str) -> str:
    """Absolute path (no ``~``) without control characters; never echoed."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > OPENSTACK_CLI_MAX
        or _CONTROL_RE.search(value)
        or not value.startswith("/")
    ):
        raise ConfigError(
            f"{where}: must be an absolute path (starting with /) of at most "
            f"{OPENSTACK_CLI_MAX} chars without control characters"
        )
    return value


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return False
    return True


def _valid_host(value: Any) -> bool:
    """True for a hostname, IPv4 or IPv6 address (no brackets, zone, port)."""
    if not isinstance(value, str) or not value or len(value) > 253:
        return False
    if "%" in value:  # IPv6 zone ids are not needed and widen the charset
        return False
    if ":" in value:
        return _is_ip(value)
    labels = value.split(".")
    if not all(_HOST_LABEL_RE.fullmatch(label) for label in labels):
        return False
    # An all-digit last label means the user meant an IPv4 address.
    return not (labels[-1].isdigit() and not _is_ip(value))


def _address(value: Any, where: str) -> str:
    if not _valid_host(value):
        raise ConfigError(
            f"{where}: must be a hostname, IPv4 or IPv6 address (no user@, port or spaces)"
        )
    return value


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    # IPv4-mapped (::ffff:127.0.0.1) counts as loopback only on Python >= 3.13;
    # reject it explicitly so the result does not depend on the interpreter.
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return False
    return ip.is_loopback


def _base_url(value: Any, where: str) -> str:
    """``https://host[:port][/path]`` (``http`` only for a loopback host).

    No userinfo, query or fragment: they could carry a key. Never echoed.
    """
    error = ConfigError(
        f"{where}: must be an https:// URL (http:// only for localhost, 127.0.0.0/8 or ::1) "
        f"of at most {_BASE_URL_MAX} chars, with a host, without user@, query, fragment, "
        "spaces or control characters"
    )
    if not isinstance(value, str) or len(value) > _BASE_URL_MAX:
        raise error
    if not _URL_CHARS_RE.fullmatch(value) or "?" in value or "#" in value:
        raise error
    try:
        parts = urllib.parse.urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise error from None
    netloc = parts.netloc
    if parts.scheme not in ("http", "https") or not netloc or "@" in netloc:
        raise error
    if not host or netloc.endswith(":") or port == 0:
        raise error
    # A bracketed netloc must hold an IPv6 address, a bare one must not.
    if (":" in host) != netloc.startswith("["):
        raise error
    if not _valid_host(host):
        raise error
    if parts.scheme == "http" and not _is_loopback(host):
        raise error
    return value


def _model(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _MODEL_RE.fullmatch(value):
        raise ConfigError(f"{where}: must be 1-128 chars [A-Za-z0-9._:/@-], not starting with '-'")
    return value


def _models(value: Any, where: str) -> Tuple[str, ...]:
    """``agent.models``: 1-16 distinct model names. Never echoed."""
    if not isinstance(value, list) or not 1 <= len(value) <= AGENT_MODELS_MAX:
        raise ConfigError(f"{where}: must be a list of 1 to {AGENT_MODELS_MAX} model names")
    names = tuple(_model(item, f"{where}[{index}]") for index, item in enumerate(value))
    if len(set(names)) != len(names):
        raise ConfigError(f"{where}: must not list the same model twice")
    return names


def _api_key_env(value: Any, where: str) -> str:
    """Name (not value) of the env var holding the provider key. Never echoed."""
    error = ConfigError(
        f"{where}: must be the NAME of an environment variable (not the key itself): "
        f"upper-case A-Z, 0-9 and '_' like OSTACK_LLM_API_KEY, at most {_ENV_NAME_MAX} chars"
    )
    if not isinstance(value, str) or len(value) > _ENV_NAME_MAX:
        raise error
    if not _ENV_NAME_RE.fullmatch(value):
        raise error
    if value in _ENV_DENY_NAMES or value.startswith(_ENV_DENY_PREFIXES):
        raise ConfigError(
            f"{where}: this environment variable must not be sent to an LLM provider "
            "(OS_* OpenStack credentials, PATH, HOME, LD_*, PYTHON*, SSH_* ... are refused)"
        )
    return value


def check_agent_base_url(value: Any) -> str:
    """Re-check ``agent.base_url`` (for providers); raises ConfigError, never echoes."""
    return _base_url(value, "agent.base_url")


def check_agent_api_key_env(value: Any) -> str:
    """Re-check ``agent.api_key_env`` (for providers); raises ConfigError, never echoes."""
    return _api_key_env(value, "agent.api_key_env")


def _max_steps(value: Any, where: str) -> int:
    if type(value) is not int or not 1 <= value <= AGENT_MAX_STEPS_CAP:
        raise ConfigError(f"{where}: must be an integer from 1 to {AGENT_MAX_STEPS_CAP}")
    return value


def _timeout_s(value: Any, where: str) -> float:
    if (
        type(value) not in (int, float)
        or (type(value) is float and not math.isfinite(value))
        or not 0 < value <= AGENT_TIMEOUT_CAP_S
    ):
        raise ConfigError(
            f"{where}: must be a number above 0 and at most {AGENT_TIMEOUT_CAP_S} (seconds)"
        )
    return value


def _agent(raw: Any, where: str) -> Optional[AgentConfig]:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: must be a mapping with at least provider")
    _check_keys(raw, _AGENT_KEYS, where)
    provider = raw.get("provider")
    if provider is None:
        raise ConfigError(f"{where}: missing required key 'provider'")
    if not isinstance(provider, str) or provider not in AGENT_PROVIDERS:
        raise ConfigError(
            "{}.provider: must be one of: {}".format(where, ", ".join(AGENT_PROVIDERS))
        )
    if provider == "openai-compat":
        for required in ("base_url", "model"):
            if raw.get(required) is None:
                raise ConfigError(f"{where}: provider openai-compat requires {required!r}")
    else:
        for refused in ("base_url", "api_key_env", "models"):
            if raw.get(refused) is not None:
                raise ConfigError(f"{where}: provider {provider} does not accept {refused!r}")

    def opt(key: str, check: Any) -> Any:
        value = raw.get(key)
        return None if value is None else check(value, f"{where}.{key}")

    max_steps = opt("max_steps", _max_steps)
    timeout_s = opt("timeout_s", _timeout_s)
    models = opt("models", _models)
    return AgentConfig(
        provider=provider,
        model=opt("model", _model),
        base_url=opt("base_url", _base_url),
        api_key_env=opt("api_key_env", _api_key_env),
        max_steps=AGENT_DEFAULT_MAX_STEPS if max_steps is None else max_steps,
        timeout_s=AGENT_DEFAULT_TIMEOUT_S if timeout_s is None else timeout_s,
        models=() if models is None else models,
    )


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
        agent=_agent(data.get("agent"), source + ": agent"),
        openstack_cli=(
            None
            if data.get("openstack_cli") is None
            else _openstack_cli(data["openstack_cli"], source + ": openstack_cli")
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
