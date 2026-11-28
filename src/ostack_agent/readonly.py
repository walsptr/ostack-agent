"""Read-only guard: default-deny allowlists for every outbound operation.

Every command the agent builds (``openstack ...``, ``oc ...``) and every HTTP
request made through openstacksdk must pass one of the ``check_*`` functions
below before it is executed. Anything not explicitly allowed is rejected with
:class:`ReadOnlyViolation`.

These are pure functions: no process spawning, no I/O, and deliberately no switch to
turn the guard off.
"""

from typing import FrozenSet, List, Sequence, Tuple


class ReadOnlyViolation(Exception):
    """Raised when an operation is not on the read-only allowlist.

    Messages never echo arbitrary argv tokens, so secrets passed by mistake
    are not leaked into logs or LLM context.
    """


# --------------------------------------------------------------------------
# openstack CLI
# --------------------------------------------------------------------------

_READ_VERBS = ("list", "show")


def _cmds(resource: str, verbs: Sequence[str] = _READ_VERBS) -> List[Tuple[str, ...]]:
    return [tuple(resource.split()) + (verb,) for verb in verbs]


# Exact command word sequences that may be run (without the leading "openstack").
OPENSTACK_ALLOWED: FrozenSet[Tuple[str, ...]] = frozenset(
    _cmds("server")
    + _cmds("server event")
    + _cmds("server migration")
    + _cmds("server group")
    + _cmds("hypervisor")
    + _cmds("compute service", ("list",))
    + _cmds("aggregate")
    + _cmds("flavor")
    + _cmds("image")
    + _cmds("keypair")
    + _cmds("availability zone", ("list",))
    + _cmds("network")
    + _cmds("network agent")
    + _cmds("subnet")
    + _cmds("port")
    + _cmds("router")
    + _cmds("floating ip")
    + _cmds("security group")
    + _cmds("security group rule")
    + _cmds("volume")
    + _cmds("volume snapshot")
    + _cmds("volume type")
    + _cmds("volume service", ("list",))
    + _cmds("quota")
    + _cmds("project")
    + _cmds("endpoint")
    + _cmds("service")
    + _cmds("catalog")
    + _cmds("loadbalancer")
)

# Verbs that change state; rejected wherever they appear as a positional word.
OPENSTACK_FORBIDDEN_VERBS: FrozenSet[str] = frozenset(
    {
        "create",
        "delete",
        "set",
        "unset",
        "add",
        "remove",
        "migrate",
        "reboot",
        "rebuild",
        "resize",
        "stop",
        "start",
        "evacuate",
        "issue",
        "revoke",
        "lock",
        "unlock",
        "pause",
        "unpause",
        "suspend",
        "resume",
        "shelve",
        "unshelve",
        "rescue",
        "unrescue",
        "restore",
        "abort",
        "confirm",
        "revert",
        "attach",
        "detach",
        "ssh",
        "purge",
        "save",
        "failover",
    }
)

# Resource words that are never allowed (secrets / tokens / remote consoles).
OPENSTACK_FORBIDDEN_RESOURCES: FrozenSet[str] = frozenset(
    {"token", "credential", "credentials", "console"}
)

# Options that carry secrets or private material, redirect authentication or
# API calls to another endpoint, or write/dump request data (which can include
# tokens). argparse accepts unambiguous abbreviations, so prefixes of these
# names are rejected as well; longer names starting with them (for example
# --os-endpoint-type) are rejected too.
OPENSTACK_FORBIDDEN_OPTIONS: Tuple[str, ...] = (
    "--os-password",
    "--os-token",
    "--os-auth-token",
    "--os-application-credential-secret",
    "--os-client-secret",
    "--private-key",
    "--os-auth-url",
    "--os-endpoint",
    "--os-url",
    "--log-file",
    "--debug",
)


def _as_tokens(argv: Sequence[str], tool: str) -> List[str]:
    """Return argv as a list of strings or raise ReadOnlyViolation."""
    if argv is None or isinstance(argv, (str, bytes)):
        raise ReadOnlyViolation(f"{tool} argv must be a sequence of strings")
    try:
        tokens = list(argv)
    except TypeError:
        raise ReadOnlyViolation(f"{tool} argv must be a sequence of strings") from None
    if not tokens:
        raise ReadOnlyViolation(f"empty {tool} command")
    for arg in tokens:
        if not isinstance(arg, str):
            raise ReadOnlyViolation(f"{tool} argv must contain only strings")
        if arg == "--":
            raise ReadOnlyViolation("'--' separator is not allowed")
    return tokens


def _option_name(arg: str) -> str:
    return arg.split("=", 1)[0].lower()


def _is_forbidden_openstack_option(arg: str) -> bool:
    if not arg.startswith("--"):
        return False
    name = _option_name(arg)
    for opt in OPENSTACK_FORBIDDEN_OPTIONS:
        if name.startswith(opt):
            return True
        # Abbreviation, e.g. "--os-pass" for "--os-password". "--os-"/"--os" alone
        # are ambiguous and useless, so rejecting them too is harmless.
        if len(name) >= 4 and opt.startswith(name):
            return True
    return False


def check_openstack_argv(argv: Sequence[str]) -> None:
    """Allow only read-only ``openstack`` invocations (argv without "openstack").

    The leading positional words must exactly match an allowlisted command
    ending in ``list`` or ``show``. Global options must use the ``--opt=value``
    form before the command; otherwise the option value is taken as a command
    word and the call is denied (safe default).
    """
    tokens = _as_tokens(argv, "openstack")
    for arg in tokens:
        if _is_forbidden_openstack_option(arg):
            raise ReadOnlyViolation("openstack option is not allowed in read-only mode")

    positional = [t for t in tokens if not t.startswith("-")]
    lowered = [t.lower() for t in positional]

    for word in lowered:
        if word in OPENSTACK_FORBIDDEN_RESOURCES:
            raise ReadOnlyViolation(f"openstack '{word}' commands are not allowed")
        if word in OPENSTACK_FORBIDDEN_VERBS:
            raise ReadOnlyViolation(f"openstack verb '{word}' is not read-only")

    for command in OPENSTACK_ALLOWED:
        if tuple(positional[: len(command)]) == command:
            return
    raise ReadOnlyViolation("openstack command is not in the read-only allowlist")


# --------------------------------------------------------------------------
# oc (OpenShift CLI)
# --------------------------------------------------------------------------

OC_ALLOWED_SUBCOMMANDS: FrozenSet[str] = frozenset(
    {"get", "describe", "logs", "api-resources", "version"}
)

OC_FORBIDDEN_SUBCOMMANDS: FrozenSet[str] = frozenset(
    {
        "exec",
        "rsh",
        "rsync",
        "cp",
        "debug",
        "port-forward",
        "proxy",
        "attach",
        "run",
        "apply",
        "create",
        "delete",
        "edit",
        "patch",
        "replace",
        "scale",
        "label",
        "annotate",
        "adm",
        "login",
        "whoami",
        "set",
        "expose",
        "rollout",
        "start-build",
        "new-app",
        "tag",
        "image",
        "cordon",
        "drain",
        "taint",
    }
)

# Resource kinds whose content must never be read.
# Compared after lowercasing and stripping "/name" and ".group" suffixes.
OC_FORBIDDEN_RESOURCES: FrozenSet[str] = frozenset(
    {
        "secret",
        "secrets",
        "oauthaccesstoken",
        "oauthaccesstokens",
        "useroauthaccesstoken",
        "useroauthaccesstokens",
        "oauthauthorizetoken",
        "oauthauthorizetokens",
        "oauthclient",
        "oauthclients",
    }
)

# Long options that read arbitrary data, leak credentials, switch or redirect
# the cluster/credentials, impersonate other users, render templates from
# files, or stream forever.
OC_FORBIDDEN_LONG_OPTIONS: FrozenSet[str] = frozenset(
    {
        "--raw",
        "--filename",
        "--kustomize",
        "--recursive",
        "--as",
        "--as-group",
        "--as-uid",
        "--token",
        "--server",
        "--username",
        "--password",
        "--client-key",
        "--client-certificate",
        "--follow",
        "--insecure-skip-tls-verify",
        "--kubeconfig",
        "--context",
        "--cluster",
        "--user",
        "--certificate-authority",
        "--tls-server-name",
        "--template",
        "--watch",
        "--watch-only",
    }
)

# Shorthands: -f (filename / follow), -k (kustomize), -s (server), -w (watch).
OC_FORBIDDEN_SHORT: FrozenSet[str] = frozenset({"f", "k", "s", "w"})
# Shorthands that consume the rest of the token as their value.
OC_VALUE_SHORT: FrozenSet[str] = frozenset({"n", "l", "c", "L"})

# Allowed -o/--output formats. Plain formats take no argument; templated ones
# require "=<template>". Everything else (go-template*, *-file, ...) is denied.
OC_OUTPUT_PLAIN: FrozenSet[str] = frozenset({"wide", "name", "json", "yaml"})
OC_OUTPUT_TEMPLATED: FrozenSet[str] = frozenset({"jsonpath", "custom-columns"})


def _check_oc_output(value: str) -> None:
    fmt, sep, _ = value.partition("=")
    fmt = fmt.lower()
    if (not sep and fmt in OC_OUTPUT_PLAIN) or (sep and fmt in OC_OUTPUT_TEMPLATED):
        return
    raise ReadOnlyViolation("oc output format is not allowed in read-only mode")


def _scan_oc_options(tokens: List[str]) -> List[str]:
    """Validate options in ``tokens`` and return the positional arguments.

    The value of -o/--output given as a separate token is consumed and
    validated; values of other options stay in the positional list, which
    only makes the secret check stricter.
    """
    positional = []
    denied = "oc option is not allowed in read-only mode"
    i = 0
    while i < len(tokens):
        arg = tokens[i]
        i += 1
        if not arg.startswith("-") or arg == "-":
            positional.append(arg)
            continue
        if arg.startswith("--"):
            name = _option_name(arg)
            if name in OC_FORBIDDEN_LONG_OPTIONS:
                raise ReadOnlyViolation(denied)
            if name == "--output":
                if "=" in arg:
                    value = arg.split("=", 1)[1]
                elif i < len(tokens):
                    value = tokens[i]
                    i += 1
                else:
                    raise ReadOnlyViolation("oc output format is missing")
                _check_oc_output(value)
            continue
        # Short flag cluster, e.g. "-A", "-oyaml", "-o=json", "-Ao", "-Af".
        for pos in range(1, len(arg)):
            ch = arg[pos]
            if ch in OC_FORBIDDEN_SHORT:
                raise ReadOnlyViolation(denied)
            if ch == "o":
                rest = arg[pos + 1 :]
                if rest:
                    value = rest[1:] if rest.startswith("=") else rest
                elif i < len(tokens):
                    value = tokens[i]
                    i += 1
                else:
                    raise ReadOnlyViolation("oc output format is missing")
                _check_oc_output(value)
                break
            if ch == "=" or ch in OC_VALUE_SHORT:
                break
    return positional


def _oc_kind(arg: str) -> List[str]:
    """Return lowercase resource kinds named by a token like 'pods,secret/x'."""
    kinds = []
    for part in arg.lower().split(","):
        kinds.append(part.split("/", 1)[0].split(".", 1)[0])
    return kinds


def check_oc_argv(argv: Sequence[str]) -> None:
    """Allow only read-only ``oc`` invocations (argv without "oc").

    The first token must be an allowlisted subcommand; global options must
    come after it. ``get``/``describe`` of secrets is rejected in any form.
    """
    tokens = _as_tokens(argv, "oc")
    sub = tokens[0]
    if sub.lower() in OC_FORBIDDEN_SUBCOMMANDS:
        raise ReadOnlyViolation(f"oc '{sub.lower()}' is not allowed")
    if sub not in OC_ALLOWED_SUBCOMMANDS:
        raise ReadOnlyViolation("oc subcommand is not in the read-only allowlist")

    positional = _scan_oc_options(tokens[1:])
    if sub in ("get", "describe"):
        for arg in positional:
            if any(kind in OC_FORBIDDEN_RESOURCES for kind in _oc_kind(arg)):
                raise ReadOnlyViolation("reading secrets or tokens is not allowed")


# --------------------------------------------------------------------------
# HTTP (openstacksdk layer)
# --------------------------------------------------------------------------

HTTP_ALLOWED_METHODS: FrozenSet[str] = frozenset({"GET", "HEAD"})


def check_http_method(method: str) -> None:
    """Allow only GET and HEAD (case-insensitive)."""
    if not isinstance(method, str) or method.upper() not in HTTP_ALLOWED_METHODS:
        raise ReadOnlyViolation("HTTP method is not read-only")
