"""Read-only guard: default-deny allowlists for every outbound operation.

Every command the agent builds (``openstack ...``, ``oc ...``) and every HTTP
request made through openstacksdk must pass one of the ``check_*`` functions
below before it is executed. Anything not explicitly allowed is rejected with
:class:`ReadOnlyViolation`.

These are pure functions: no process spawning, no I/O, and deliberately no switch to
turn the guard off.
"""

from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit


class ReadOnlyViolation(Exception):
    """Raised when an operation is not on the read-only allowlist.

    Messages never echo arbitrary argv tokens, so secrets passed by mistake
    are not leaked into logs or LLM context.
    """


# --------------------------------------------------------------------------
# openstack CLI
# --------------------------------------------------------------------------

_LIST_SHOW: Tuple[str, ...] = ("list", "show")
_LIST: Tuple[str, ...] = ("list",)
_SHOW: Tuple[str, ...] = ("show",)

# The single source of truth for allowed ``openstack`` commands: ordered
# (resource, actions) pairs. A resource may contain spaces ("floating ip");
# actions are only ``list``/``show``. ``OPENSTACK_ALLOWED`` is derived from
# this table; ``ostack os --help`` and the skill sync test read it too.
OPENSTACK_COMMANDS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("server", _LIST_SHOW),
    ("server event", _LIST_SHOW),
    ("server group", _LIST_SHOW),
    ("flavor", _LIST_SHOW),
    ("image", _LIST_SHOW),
    ("keypair", _LIST_SHOW),
    ("network", _LIST_SHOW),
    ("subnet", _LIST_SHOW),
    ("port", _LIST_SHOW),
    ("router", _LIST_SHOW),
    ("floating ip", _LIST_SHOW),
    ("security group", _LIST_SHOW),
    ("security group rule", _LIST_SHOW),
    ("network agent", _LIST_SHOW),
    ("availability zone", _LIST),
    ("volume", _LIST_SHOW),
    ("volume type", _LIST_SHOW),
    ("volume snapshot", _LIST_SHOW),
    ("volume backup", _LIST_SHOW),
    ("volume service", _LIST),
    ("compute service", _LIST),
    ("hypervisor", _LIST_SHOW),
    ("aggregate", _LIST_SHOW),
    ("host", _LIST_SHOW),
    ("project", _LIST_SHOW),
    ("quota", _SHOW),
    ("limits", _SHOW),
    # Service endpoints (R4-13): list only, to map an API VIP to its service.
    # catalog list reads the token's catalog; endpoint list may be denied (403)
    # to a project reader by the Keystone policy.
    ("endpoint", _LIST),
    ("catalog", _LIST),
    ("resource provider", _LIST_SHOW),
    ("resource provider inventory", _LIST_SHOW),
    ("resource provider usage", _SHOW),
    ("resource provider trait", _LIST),
    ("trait", _LIST),
    ("loadbalancer", _LIST_SHOW),
    ("loadbalancer listener", _LIST_SHOW),
    ("loadbalancer pool", _LIST_SHOW),
    ("loadbalancer member", _LIST_SHOW),
    ("loadbalancer healthmonitor", _LIST_SHOW),
    ("stack", _LIST),
    ("stack resource", _LIST),
    ("stack event", _LIST),
)

# Exact command word sequences that may be run (without the leading
# "openstack"), derived from OPENSTACK_COMMANDS.
OPENSTACK_ALLOWED: FrozenSet[Tuple[str, ...]] = frozenset(
    tuple(resource.split()) + (action,)
    for resource, actions in OPENSTACK_COMMANDS
    for action in actions
)

# Longest command first, so a longer resource ("resource provider usage")
# is never shadowed by a shorter prefix; ties broken lexically so the order
# never depends on set iteration.
_OPENSTACK_MATCH_ORDER: Tuple[Tuple[str, ...], ...] = tuple(
    sorted(OPENSTACK_ALLOWED, key=lambda command: (-len(command), command))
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

# Words that are never allowed as any positional word (secrets, tokens,
# remote consoles, server passwords, barbican secrets, configuration dumps).
OPENSTACK_FORBIDDEN_RESOURCES: FrozenSet[str] = frozenset(
    {
        "token",
        "credential",
        "credentials",
        "console",
        "secret",
        "password",
        "configuration",
    }
)

# Global options are default-deny: the cloud, region, TLS and API settings
# come from the config (part 2 pins the cloud), never from user/LLM argv.
# cliff parses global options anywhere in argv, so they are rejected in every
# position. Every long option whose name starts with ``--os`` is rejected
# (see ``_OPENSTACK_FORBIDDEN_OPTION_PREFIX``); the names below are rejected
# too. argparse accepts unambiguous abbreviations, so every prefix of these
# names (``--`` plus at least one character, e.g. ``--i``, ``--l``,
# ``--verb``) is rejected as well; longer names starting with them (for
# example ``--os-endpoint-type``) are rejected too. They carry secrets or
# private material, redirect authentication or API calls, disable TLS
# verification, write/dump request data (which can include tokens) or print
# help/version/timing output instead of the read.
#
# Deliberate over-rejection: ``--private`` and ``--pri`` are prefixes of
# ``--private-key``, so ``image list --private`` is rejected too. There is
# no exception for it (``image list`` without the filter still works).
OPENSTACK_FORBIDDEN_OPTIONS: Tuple[str, ...] = (
    "--os-password",
    "--os-token",
    "--os-auth-token",
    "--os-application-credential-secret",
    "--os-client-secret",
    "--os-cloud",
    "--os-auth-url",
    "--os-endpoint",
    "--os-url",
    "--private-key",
    "--insecure",
    "--verbose",
    "--log-file",
    "--debug",
    "--help",
    "--version",
    "--timing",
)

_OPENSTACK_FORBIDDEN_OPTION_PREFIX = "--os"

# Short options ("-X...", not "--"). argparse reads a short token as a
# cluster of value-less flags until it meets an option that takes a value;
# the rest of the token is then that option's value. Unknown cluster
# letters cannot be told apart from flags by the guard, so the rule is
# default-deny on the dangerous letters:
# - a negative number ("-1", "-10") passes (e.g. ``--limit -1``);
# - when the FIRST letter is a per-command option that takes a value
#   (``_OPENSTACK_VALUE_SHORT_OPTIONS``: ``-f`` format, ``-c`` column), the
#   rest is its value and the token passes ("-fjson", "-f=json", "-cHost");
# - otherwise the token is rejected when it contains ``h`` (help), ``v``
#   (verbose) or ``=`` in ANY position ("-nh", "-qnh", "-xh", "-nqv",
#   "-q=v"): a cluster such as ``-nh`` may be ``-n -h`` for a command with a
#   value-less ``-n``, and argparse may read the text after ``=`` as more
#   clustered flags. ``-q`` (quiet) and ``-qq`` stay harmless.
_OPENSTACK_VALUE_SHORT_OPTIONS = frozenset("fc")
_OPENSTACK_FORBIDDEN_SHORT_CHARS = frozenset("hv=")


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


def _is_forbidden_openstack_short_option(arg: str) -> bool:
    body = arg[1:]
    if body.isascii() and body.isdigit():
        return False
    if body[:1] in _OPENSTACK_VALUE_SHORT_OPTIONS:
        return False
    return any(char in _OPENSTACK_FORBIDDEN_SHORT_CHARS for char in body)


def _is_forbidden_openstack_option(arg: str) -> bool:
    if not arg.startswith("-") or arg == "-":
        return False
    if not arg.startswith("--"):
        return _is_forbidden_openstack_short_option(arg)
    name = _option_name(arg)
    if name.startswith(_OPENSTACK_FORBIDDEN_OPTION_PREFIX):
        return True
    for opt in OPENSTACK_FORBIDDEN_OPTIONS:
        if name.startswith(opt):
            return True
        # Abbreviation: argparse accepts any unambiguous prefix, even one
        # letter ("--i" is --insecure, "--l" is --log-file).
        if len(name) >= 3 and opt.startswith(name):
            return True
    return False


def check_openstack_argv(argv: Sequence[str]) -> None:
    """Allow only read-only ``openstack`` invocations (argv without "openstack").

    The command words must be the FIRST tokens of argv, in order and without
    anything in between: ``argv[:len(command)] == command`` for a command
    derived from :data:`OPENSTACK_COMMANDS` (resource words +
    ``list``/``show``), longest command first. No option may come before or
    between the command words. Per-command options and arguments after the
    command are allowed (``server show -f json -c status ID``).

    Global options are default-deny in every position (cliff parses them
    anywhere in argv), case-insensitive, also in the ``--opt=value`` form:
    every ``--os*`` option (the cloud is pinned from the config), ``--insecure``,
    ``--verbose``/``-v``/``-vv``, ``--debug``, ``--log-file``, ``--help``/``-h``,
    ``--version``, ``--timing``, ``--private-key`` and every abbreviation of
    them, down to one letter (``--i``, ``--l``, ``--d``, ``--t``, ``--h``).
    A short option that is not a negative number and does not start with
    ``-f``/``-c`` (options taking a value) is rejected when it contains
    ``h``, ``v`` or ``=`` anywhere (``-nh``, ``-qnh``, ``-q=v``).
    ``image list --private`` is rejected on purpose: ``--private`` is an
    abbreviation of ``--private-key``.
    Write verbs and secret-bearing words are rejected as any positional word.
    Error messages are static and never echo option names or values.
    """
    tokens = _as_tokens(argv, "openstack")
    for arg in tokens:
        if _is_forbidden_openstack_option(arg):
            raise ReadOnlyViolation("openstack option is not allowed in read-only mode")

    for word in (t.lower() for t in tokens if not t.startswith("-")):
        if word in OPENSTACK_FORBIDDEN_RESOURCES:
            raise ReadOnlyViolation(f"openstack '{word}' commands are not allowed")
        if word in OPENSTACK_FORBIDDEN_VERBS:
            raise ReadOnlyViolation(f"openstack verb '{word}' is not read-only")

    for command in _OPENSTACK_MATCH_ORDER:
        if tuple(tokens[: len(command)]) == command:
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

# Resource kinds that ``get``/``describe`` may read, mapped to the
# (apiGroup, resource) rule of rhoso-rbac.example.yaml that grants the read.
# A kind may carry exactly its API group as suffix ("kind.group"); core kinds
# take no suffix. Short names of the openstack-operator CRDs are left out on
# purpose (not verified against the operator CRDs). ``pods/log`` is read only
# through ``oc logs``. Keep in sync with the manifest (tests enforce it).
_CORE = ""
_CORE_OS = "core.openstack.org"
_DATAPLANE = "dataplane.openstack.org"
OC_ALLOWED_KINDS: Dict[str, Tuple[str, str]] = {
    "pods": (_CORE, "pods"),
    "pod": (_CORE, "pods"),
    "po": (_CORE, "pods"),
    "events": (_CORE, "events"),
    "event": (_CORE, "events"),
    "ev": (_CORE, "events"),
    "openstackcontrolplanes": (_CORE_OS, "openstackcontrolplanes"),
    "openstackcontrolplane": (_CORE_OS, "openstackcontrolplanes"),
    "openstackversions": (_CORE_OS, "openstackversions"),
    "openstackversion": (_CORE_OS, "openstackversions"),
    "openstackdataplanenodesets": (_DATAPLANE, "openstackdataplanenodesets"),
    "openstackdataplanenodeset": (_DATAPLANE, "openstackdataplanenodesets"),
    "openstackdataplanedeployments": (_DATAPLANE, "openstackdataplanedeployments"),
    "openstackdataplanedeployment": (_DATAPLANE, "openstackdataplanedeployments"),
}

# Target kinds accepted by ``oc logs <kind>/<pod>``; a bare name is a pod too.
OC_LOGS_KINDS: FrozenSet[str] = frozenset({"pod", "pods"})

# Long options that read arbitrary data, leak credentials, switch or redirect
# the cluster/credentials, impersonate other users, render templates from
# files, stream forever, or read outside the namespace the Role is bound to.
OC_FORBIDDEN_LONG_OPTIONS: FrozenSet[str] = frozenset(
    {
        "--all-namespaces",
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

# Shorthands: -f (filename / follow), -k (kustomize), -s (server), -w (watch),
# -A (all namespaces).
OC_FORBIDDEN_SHORT: FrozenSet[str] = frozenset({"A", "f", "k", "s", "w"})

# Option allowlist per subcommand. Any option not listed here is rejected:
# an unknown option may take the next token as its value, which would make
# the resource kind check read the wrong token (fail-closed).
# Long options: name -> True when it takes a value ("--opt=v" or "--opt v"),
# False for a boolean flag ("--flag" or "--flag=true|false").
_NAMESPACE = {"--namespace": True}
_OUTPUT = {"--output": True}
OC_LONG_OPTIONS: Dict[str, Dict[str, bool]] = {
    "get": {
        **_NAMESPACE,
        **_OUTPUT,
        "--selector": True,
        "--label-columns": True,
        "--field-selector": True,
        "--sort-by": True,
        "--show-labels": False,
        "--show-kind": False,
        "--no-headers": False,
        "--ignore-not-found": False,
    },
    "describe": {
        **_NAMESPACE,
        "--selector": True,
        "--show-events": False,
    },
    "logs": {
        **_NAMESPACE,
        "--container": True,
        "--since": True,
        "--tail": True,
        "--previous": False,
        "--timestamps": False,
    },
    "api-resources": {
        **_OUTPUT,
        "--api-group": True,
        "--verbs": True,
        "--sort-by": True,
        "--namespaced": False,
        "--no-headers": False,
    },
    "version": {
        **_OUTPUT,
        "--client": False,
    },
}
# Shorthands: letter -> long option in OC_LONG_OPTIONS of the same subcommand.
OC_SHORT_OPTIONS: Dict[str, Dict[str, str]] = {
    "get": {"n": "--namespace", "o": "--output", "l": "--selector", "L": "--label-columns"},
    "describe": {"n": "--namespace", "l": "--selector"},
    "logs": {"n": "--namespace", "c": "--container", "p": "--previous"},
    "api-resources": {"o": "--output"},
    "version": {"o": "--output"},
}
_BOOL_VALUES: FrozenSet[str] = frozenset({"true", "false"})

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


def _next_value(tokens: List[str], i: int) -> str:
    """Return the separate value token at ``tokens[i]`` of a value option."""
    if i >= len(tokens):
        raise ReadOnlyViolation("oc option value is missing")
    value = tokens[i]
    # pflag would take it as the value; reject the ambiguity instead.
    if value.startswith("-"):
        raise ReadOnlyViolation("oc option value must not start with '-'")
    return value


def _check_oc_value(option: str, value: str) -> None:
    if not value:
        raise ReadOnlyViolation("oc option value is missing")
    if option == "--output":
        _check_oc_output(value)


def _scan_oc_options(sub: str, tokens: List[str]) -> Tuple[List[str], List[str]]:
    """Validate options in ``tokens``; return (positional args, namespace values).

    Only options in OC_LONG_OPTIONS/OC_SHORT_OPTIONS for ``sub`` are
    accepted; their values are consumed (and -o/--output is validated), so
    no option value is ever taken as a resource kind. Every ``-n``/
    ``--namespace`` value is collected, in any accepted form.
    """
    longs = OC_LONG_OPTIONS[sub]
    shorts = OC_SHORT_OPTIONS[sub]
    denied = "oc option is not allowed in read-only mode"
    positional = []
    namespaces = []
    i = 0
    while i < len(tokens):
        arg = tokens[i]
        i += 1
        if not arg.startswith("-") or arg == "-":
            positional.append(arg)
            continue
        if arg.startswith("--"):
            if _option_name(arg) in OC_FORBIDDEN_LONG_OPTIONS:
                raise ReadOnlyViolation(denied)
            name, eq, inline = arg.partition("=")
            if name not in longs:
                raise ReadOnlyViolation("oc option is not in the read-only allowlist")
            if longs[name]:
                if not eq:
                    inline = _next_value(tokens, i)
                    i += 1
                _check_oc_value(name, inline)
                if name == "--namespace":
                    namespaces.append(inline)
            elif eq and inline.lower() not in _BOOL_VALUES:
                raise ReadOnlyViolation("oc flag value must be true or false")
            continue
        # Short flag cluster, e.g. "-p", "-oyaml", "-o=json", "-nopenstack".
        for pos in range(1, len(arg)):
            ch = arg[pos]
            if ch in OC_FORBIDDEN_SHORT:
                raise ReadOnlyViolation(denied)
            name = shorts.get(ch, "")
            if not name:
                raise ReadOnlyViolation("oc option is not in the read-only allowlist")
            if longs[name]:
                rest = arg[pos + 1 :]
                if rest:
                    value = rest[1:] if rest.startswith("=") else rest
                else:
                    value = _next_value(tokens, i)
                    i += 1
                _check_oc_value(name, value)
                if name == "--namespace":
                    namespaces.append(value)
                break
    return positional, namespaces


_DNS1123_CHARS: FrozenSet[str] = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")


def _is_dns1123_subdomain(name: str) -> bool:
    """Return True for a Kubernetes object name (DNS-1123 subdomain)."""
    if not name or len(name) > 253:
        return False
    for label in name.split("."):
        if not label or label[0] == "-" or label[-1] == "-":
            return False
        if not set(label) <= _DNS1123_CHARS:
            return False
    return True


def _oc_kind(arg: str) -> List[str]:
    """Return lowercase resource kinds named by a token like 'pods,secret/x'."""
    kinds = []
    for part in arg.lower().split(","):
        kinds.append(part.split("/", 1)[0].split(".", 1)[0])
    return kinds


def _check_oc_kind(spec: str) -> None:
    """Allow 'kind' or 'kind.<group>' only for kinds in OC_ALLOWED_KINDS."""
    kind, sep, group = spec.lower().partition(".")
    allowed = OC_ALLOWED_KINDS.get(kind)
    if allowed is None:
        raise ReadOnlyViolation("oc resource kind is not in the read-only allowlist")
    if sep and (not allowed[0] or group != allowed[0]):
        raise ReadOnlyViolation("oc resource group is not in the read-only allowlist")


def _check_oc_name(name: str) -> None:
    if not _is_dns1123_subdomain(name):
        raise ReadOnlyViolation("oc resource name is not a valid object name")


def _check_oc_get(positional: List[str]) -> None:
    """Check the positional arguments of ``get``/``describe``.

    Accepted forms: "kind[,kind...] [name...]" or "kind/name [kind/name...]".
    """
    if not positional:
        raise ReadOnlyViolation("oc get/describe needs a resource kind")
    for arg in positional:
        if any(kind in OC_FORBIDDEN_RESOURCES for kind in _oc_kind(arg)):
            raise ReadOnlyViolation("reading secrets or tokens is not allowed")
    if "/" in positional[0]:
        for arg in positional:
            spec, sep, name = arg.partition("/")
            if not sep or "," in arg:
                raise ReadOnlyViolation("oc resource argument is not allowed")
            _check_oc_kind(spec)
            _check_oc_name(name)
        return
    for spec in positional[0].split(","):
        _check_oc_kind(spec)
    for name in positional[1:]:
        _check_oc_name(name)


def _check_oc_logs(positional: List[str]) -> None:
    """Allow exactly one target: '<pod>' or 'pod/<pod>' / 'pods/<pod>'."""
    if len(positional) != 1:
        raise ReadOnlyViolation("oc logs needs exactly one pod")
    kind, sep, name = positional[0].rpartition("/")
    if sep and kind.lower() not in OC_LOGS_KINDS:
        raise ReadOnlyViolation("oc logs is allowed for pods only")
    _check_oc_name(name)


# Subcommands that read namespaced objects and must name the namespace
# when check_oc_argv() is given one.
OC_NAMESPACED_SUBCOMMANDS: FrozenSet[str] = frozenset({"get", "describe", "logs"})


def _check_oc_namespace(namespaces: List[str], namespace: str) -> None:
    """Require exactly one namespace option whose value is ``namespace``."""
    if len(namespaces) != 1:
        raise ReadOnlyViolation("oc command must name the allowed namespace exactly once")
    if namespaces[0] != namespace:
        raise ReadOnlyViolation("oc namespace is not the allowed namespace")


def check_oc_argv(argv: Sequence[str], namespace: Optional[str] = None) -> None:
    """Allow only read-only ``oc`` invocations (argv without "oc").

    The first token must be an allowlisted subcommand; global options must
    come after it. ``get``/``describe`` read only the kinds in
    OC_ALLOWED_KINDS (the RHOSO RBAC manifest), ``logs`` reads one pod, and
    reads across namespaces are rejected. ``version`` and ``api-resources``
    take no positional arguments.

    With ``namespace`` set, ``get``/``describe``/``logs`` must carry exactly
    one ``-n``/``--namespace`` option equal to it (``version`` and
    ``api-resources`` are not namespaced and accept no namespace option).
    """
    tokens = _as_tokens(argv, "oc")
    sub = tokens[0]
    if sub.lower() in OC_FORBIDDEN_SUBCOMMANDS:
        raise ReadOnlyViolation(f"oc '{sub.lower()}' is not allowed")
    if sub not in OC_ALLOWED_SUBCOMMANDS:
        raise ReadOnlyViolation("oc subcommand is not in the read-only allowlist")

    if namespace is not None and (not isinstance(namespace, str) or not namespace):
        raise ReadOnlyViolation("oc namespace lock must be a non-empty string")
    positional, namespaces = _scan_oc_options(sub, tokens[1:])
    if sub in ("get", "describe"):
        _check_oc_get(positional)
    elif sub == "logs":
        _check_oc_logs(positional)
    elif positional:
        raise ReadOnlyViolation(f"oc '{sub}' takes no arguments")
    if namespace is not None and sub in OC_NAMESPACED_SUBCOMMANDS:
        _check_oc_namespace(namespaces, namespace)


# --------------------------------------------------------------------------
# HTTP (openstacksdk layer)
# --------------------------------------------------------------------------

HTTP_ALLOWED_METHODS: FrozenSet[str] = frozenset({"GET", "HEAD"})


def check_http_method(method: str) -> None:
    """Allow only GET and HEAD (case-insensitive)."""
    if not isinstance(method, str) or method.upper() not in HTTP_ALLOWED_METHODS:
        raise ReadOnlyViolation("HTTP method is not read-only")


# Fixed refusal texts of the HTTP guard: they never echo the method, URL,
# headers or body of the refused request (a URL may carry IDs or tokens).
HTTP_GUARD_REFUSED = (
    "HTTP request refused by the read-only guard "
    "(only GET/HEAD and the Keystone token request are allowed)"
)
HTTP_GUARD_NO_IDENTITY = (
    "read-only HTTP guard: the identity endpoint (auth_url) of the cloud is "
    "missing or not a plain http(s) URL; no request was sent"
)

# The only non-read request that may leave the process: the Keystone v3
# token request (password, application credential or token method).
KEYSTONE_AUTH_PATH = "/v3/auth/tokens"

# A trailing version segment of ``auth_url`` that keystoneauth replaces with
# the discovered v3 endpoint (``https://keystone:5000/v3`` and
# ``https://keystone:5000`` both post to ``.../v3/auth/tokens``).
_AUTH_URL_VERSION_SEGMENTS: FrozenSet[str] = frozenset({"v3", "v2.0"})

_DEFAULT_PORTS: Dict[str, int] = {"http": 80, "https": 443}

# (scheme, host, port, path), all normalized: scheme and host in lower case,
# the default port filled in. Built by :func:`identity_token_target`.
TokenTarget = Tuple[str, str, int, str]


def _url_parts(url: Any) -> Optional[TokenTarget]:
    """Normalized ``(scheme, host, port, path)`` of a plain http(s) URL.

    ``None`` for anything else: not a string, control characters or
    whitespace, a query or fragment (even an empty ``?``/``#``), any percent
    escape or backslash, user info, an unknown scheme, no host or an invalid
    port.
    """
    if not isinstance(url, str) or not url or not url.isascii():
        return None
    if any(ch <= " " or ch == "\x7f" for ch in url):
        return None
    if any(ch in url for ch in "?#%\\@"):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS:
        return None
    host = parts.hostname
    if not host:
        return None
    return scheme, host.lower(), _DEFAULT_PORTS[scheme] if port is None else port, parts.path


def identity_token_target(auth_url: Any) -> TokenTarget:
    """The one URL a POST may go to: ``<auth_url origin><prefix>/v3/auth/tokens``.

    ``prefix`` is the path of ``auth_url`` without trailing slashes and
    without one trailing ``/v3`` or ``/v2.0`` segment (``/identity/v3`` ->
    ``/identity``). Raises :class:`ReadOnlyViolation` with
    :data:`HTTP_GUARD_NO_IDENTITY` when ``auth_url`` is missing or not a
    plain http(s) URL, or its path has empty, ``.`` or ``..`` segments.
    """
    parts = _url_parts(auth_url)
    if parts is None:
        raise ReadOnlyViolation(HTTP_GUARD_NO_IDENTITY)
    scheme, host, port, path = parts
    segments = path.rstrip("/").split("/")[1:] if path.rstrip("/") else []
    if any(segment in ("", ".", "..") for segment in segments):
        raise ReadOnlyViolation(HTTP_GUARD_NO_IDENTITY)
    if segments and segments[-1] in _AUTH_URL_VERSION_SEGMENTS:
        segments = segments[:-1]
    prefix = "".join("/" + segment for segment in segments)
    return scheme, host, port, prefix + KEYSTONE_AUTH_PATH


def check_http_request(method: Any, url: Any, token_target: Any) -> None:
    """Allow one outgoing HTTP request or raise :class:`ReadOnlyViolation`.

    GET and HEAD (ASCII, case-insensitive) pass for any URL. POST passes
    only when ``url`` normalizes to exactly ``token_target`` (same scheme,
    host and port, path exactly ``<prefix>/v3/auth/tokens``, no trailing
    slash, no query or fragment, no percent escape). Every other method
    (PUT, PATCH, DELETE, OPTIONS, CONNECT, TRACE, unknown, empty, not a
    string) is refused. The message is always :data:`HTTP_GUARD_REFUSED`.
    """
    if isinstance(method, str) and method.isascii():
        verb = method.upper()
        if verb in HTTP_ALLOWED_METHODS:
            return
        if verb == "POST" and _is_token_target(token_target):
            if _url_parts(url) == token_target:
                return
    raise ReadOnlyViolation(HTTP_GUARD_REFUSED)


def _is_token_target(value: Any) -> bool:
    if not isinstance(value, tuple) or len(value) != 4:
        return False
    scheme, host, port, path = value
    return (
        isinstance(scheme, str)
        and scheme in _DEFAULT_PORTS
        and isinstance(host, str)
        and bool(host)
        and isinstance(port, int)
        and not isinstance(port, bool)
        and isinstance(path, str)
        and path.endswith(KEYSTONE_AUTH_PATH)
    )
