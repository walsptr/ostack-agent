import ast
import inspect
import shlex
from typing import List

import pytest

from ostack_agent import readonly
from ostack_agent.readonly import (
    ReadOnlyViolation,
    check_http_method,
    check_oc_argv,
    check_openstack_argv,
)

SID = "00000000-0000-0000-0000-000000000001"


def _argv(cmd: str) -> List[str]:
    return shlex.split(cmd)


# --------------------------------------------------------------------------
# openstack
# --------------------------------------------------------------------------

OPENSTACK_ALLOWED = [
    "server list",
    "server list --all-projects --long",
    f"server show {SID}",
    f"server show -f json -c status {SID}",
    f"server event list {SID}",
    f"server event show {SID} req-0000",
    "hypervisor list",
    "hypervisor show compute-0.example.test",
    "compute service list",
    "network agent list",
    "port list --server " + SID,
    f"port show {SID}",
    "volume list",
    f"volume show {SID}",
    "quota show",
    "availability zone list",
    "keypair show mykey",
]


@pytest.mark.parametrize("cmd", OPENSTACK_ALLOWED)
def test_openstack_read_commands_allowed(cmd: str) -> None:
    check_openstack_argv(_argv(cmd))


OPENSTACK_DENIED = [
    # write verbs
    f"server delete {SID}",
    f"server set --property a=b {SID}",
    f"server unset --property a {SID}",
    f"server migrate {SID}",
    f"server reboot {SID}",
    f"server rebuild {SID}",
    f"server resize --flavor m1.small {SID}",
    f"server stop {SID}",
    f"server start {SID}",
    f"server evacuate {SID}",
    f"server add security group {SID} sg",
    f"server remove volume {SID} vol",
    "server create --flavor f --image i vm",
    "network create n",
    "port delete p",
    f"volume set --state available {SID}",
    "volume delete v",
    "quota set --cores 10 proj",
    "compute service set --disable host nova-compute",
    "hypervisor set h",
    # tokens / credentials / consoles
    "token issue",
    "application credential list",
    "application credential show x",
    "credential list",
    "ec2 credentials list",
    f"console log show {SID}",
    f"console url show {SID}",
    "keypair show --private-key mykey",
    "keypair show --private-key=true mykey",
    "keypair show --priv mykey",
    # secret-bearing options
    "--os-password secret server list",
    "--os-password=secret server list",
    "server list --os-token abc",
    "server list --os-token=abc",
    "--os-pass=secret server list",
    "--os-application-credential-secret=x server list",
    # endpoint / auth-url override (incl. abbreviations)
    "--os-auth-url=https://keystone.example.test:5000 server list",
    "server list --os-auth-url https://keystone.example.test:5000",
    "--os-auth-u=https://keystone.example.test server list",
    "--os-endpoint=https://nova.example.test server list",
    "--os-endpoint-type=public server list",
    "--os-url=https://nova.example.test server list",
    # request logging / dumping
    "--log-file=/tmp/osc.log server list",
    "--log-f=/tmp/osc.log server list",
    "--debug server list",
    "server list --debug",
    "--deb server list",
    # unknown resource / default-deny
    "foo list",
    "server",
    "server event",
    "openstack server list",
    "server ssh vm",
    # bypass attempts
    "server --os-cloud x delete y",
    "Server DELETE x",
    "server DELETE x",
    "Server list",
    "-- server delete x",
    "server -- delete x",
    "server show -- x",
    "--os-cloud lab server list",
    "--os-cloud=lab server list",
]


@pytest.mark.parametrize("cmd", OPENSTACK_DENIED)
def test_openstack_write_or_unknown_rejected(cmd: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv(_argv(cmd))


# --- command first, global options default-deny (R3-17 part 1b) ---


@pytest.mark.parametrize(
    "cmd",
    [
        # value of a space-separated global option smuggles a command word
        "--os-cloud server event list",
        "--os-cloud=lab server list",
        "--os-region-name x server list",
        "-f json server list",
        "server -f json event list",
        "server --long list",
        "--insecure server list",
        "-q server list",
        "--long server list",
        f"{SID} server list",
        "resource -f json provider list",
        "resource provider --long usage show x",
    ],
)
def test_openstack_command_must_be_first_without_insertions(cmd: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv(_argv(cmd))


GLOBAL_OPTIONS_DENIED = [
    # every --os* long option, any case, with or without =value
    ["--os-cloud", "x"],
    ["--os-cloud=x"],
    ["--OS-CLOUD=x"],
    ["--Os-Cloud", "x"],
    ["--os-region-name", "x"],
    ["--os-region-name=x"],
    ["--os-cacert", "ca.pem"],
    ["--os-cert=c.pem"],
    ["--os-key", "k.pem"],
    ["--os-interface", "internal"],
    ["--os-project-id=p1"],
    ["--os-beta-command"],
    ["--os-compute-api-version", "2.79"],
    ["--os-auth-type=none"],
    ["--os-access-token-endpoint=https://keystone.example.test"],
    ["--os"],
    ["--os="],
    ["--osfoo"],
    # TLS verification off
    ["--insecure"],
    ["--INSECURE"],
    ["--insec"],
    ["--insecure=true"],
    # verbosity
    ["--verbose"],
    ["--verb"],
    ["--VERBOSE"],
    ["-v"],
    ["-vv"],
    ["-vvv"],
    ["-qv"],
    ["-vq"],
    # existing denials stay
    ["--debug"],
    ["--deb"],
    ["--log-file", "osc.log"],
    ["--log-file=osc.log"],
    ["--private-key"],
    ["--os-password", "x"],
    # help / version / timing (default-deny, see DECISIONS)
    ["--help"],
    ["-h"],
    ["-qh"],
    ["--version"],
    ["--vers"],
    ["--timing"],
    # one-letter abbreviations accepted by the real cliff parser
    ["--i"],
    ["--I"],
    ["--i=true"],
    ["--in"],
    ["--d"],
    ["--D"],
    ["--l", "osc.log"],
    ["--L=osc.log"],
    ["--t"],
    ["--T"],
    ["--h"],
    ["--H"],
    ["--v"],
    ["--p"],
]


@pytest.mark.parametrize("opt", GLOBAL_OPTIONS_DENIED, ids=lambda o: " ".join(o))
def test_openstack_global_options_denied_before_command(opt: List[str]) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv([*opt, "server", "list"])


@pytest.mark.parametrize("opt", GLOBAL_OPTIONS_DENIED, ids=lambda o: " ".join(o))
def test_openstack_global_options_denied_after_command(opt: List[str]) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv(["server", "list", *opt])
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv(["server", "show", SID, "-f", "json", *opt])


@pytest.mark.parametrize(
    "cmd",
    [
        "server list --os-cloud x",
        "server list -vv",
        "server list --insec",
        "server list --os-region-name=x",
        "server list --Insecure",
        f"server show {SID} --verbose",
        "hypervisor list --long -v",
        "server list --i",
        "server list --l x",
        "server list --d",
        "server list --t",
        "server list --h",
        "--i server list",
        "--l x server list",
    ],
)
def test_openstack_global_options_denied_after_command_examples(cmd: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv(_argv(cmd))


@pytest.mark.parametrize(
    "cmd",
    [
        "server list -q",
        "server list -f value -c ID",
        "server list -fjson",
        "server list -cID",
        "server list --limit -1",
        "server list --host compute-0.example.test",
        "server list --deleted",
        f"port list --device-owner network:dhcp --network {SID}",
        "image list --property os_type=linux",
    ],
)
def test_openstack_per_command_options_after_command_allowed(cmd: str) -> None:
    check_openstack_argv(_argv(cmd))


@pytest.mark.parametrize(
    "argv",
    [
        ["--os-cloud=s3cr3t-Pa55w0rd", "server", "list"],
        ["server", "list", "--os-cloud=s3cr3t-Pa55w0rd"],
        ["-vv", "s3cr3t-Pa55w0rd"],
        ["server", "list", "-vv", "s3cr3t-Pa55w0rd"],
        ["--os-s3cr3t-Pa55w0rd", "server", "list"],
        ["s3cr3t-Pa55w0rd", "server", "list"],
    ],
)
def test_openstack_global_option_message_is_static(argv: List[str]) -> None:
    with pytest.raises(ReadOnlyViolation) as exc:
        check_openstack_argv(argv)
    message = str(exc.value)
    assert "s3cr3t" not in message
    assert "Pa55w0rd" not in message
    assert "os-cloud" not in message


# R3-17 part 2a: "=" inside a -v/-q/-h cluster could smuggle -v/-h.
SHORT_EQUALS_SMUGGLE = ["-q=v", "-q=vv", "-q=h", "-qq=v", "-q=qv", "-qv=x", "-q=", "-=v"]


@pytest.mark.parametrize("flag", SHORT_EQUALS_SMUGGLE)
def test_openstack_short_flag_cluster_with_equals_rejected_after_command(flag: str) -> None:
    with pytest.raises(ReadOnlyViolation) as exc:
        check_openstack_argv(["server", "list", flag])
    assert str(exc.value) == "openstack option is not allowed in read-only mode"


@pytest.mark.parametrize("flag", SHORT_EQUALS_SMUGGLE)
def test_openstack_short_flag_cluster_with_equals_rejected_before_command(flag: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv([flag, "server", "list"])


@pytest.mark.parametrize("flag", ["-q=s3cr3t-Pa55w0rd", "-qv=s3cr3t-Pa55w0rd"])
def test_openstack_short_flag_equals_message_is_static(flag: str) -> None:
    with pytest.raises(ReadOnlyViolation) as exc:
        check_openstack_argv(["server", "list", flag])
    assert "s3cr3t" not in str(exc.value)
    assert flag not in str(exc.value)


@pytest.mark.parametrize(
    "cmd",
    [
        "server list -q",
        "server list -qq",
        f"server show -f json {SID}",
        f"server show -fjson {SID}",
        "server list -c ID",
        "server list -f=json",
        "server list -c=ID",
    ],
)
def test_openstack_short_options_without_smuggle_still_allowed(cmd: str) -> None:
    check_openstack_argv(_argv(cmd))


# R3-17 part 2b: any short cluster may hide -h/-v behind a value-less flag.
SHORT_CLUSTER_SMUGGLE = ["-nh", "-nv", "-qnh", "-xh", "-nqv", "-q=v", "-hn", "-n=x", "-1h"]


@pytest.mark.parametrize("flag", SHORT_CLUSTER_SMUGGLE)
def test_openstack_short_cluster_with_h_v_or_equals_rejected(flag: str) -> None:
    for argv in (["server", "list", flag], [flag, "server", "list"]):
        with pytest.raises(ReadOnlyViolation) as exc:
            check_openstack_argv(argv)
        assert str(exc.value) == "openstack option is not allowed in read-only mode"


@pytest.mark.parametrize(
    "cmd",
    [
        "server list -q",
        "server list -qq",
        "server list -n",
        "server list -fjson",
        "server list -f=json",
        "server list -cHost",
        "server list -chost",
        "server list -c=ID",
        "server list -fvalue",
        "server list --limit -1",
        "server list --limit -10",
    ],
)
def test_openstack_short_value_options_and_negative_numbers_allowed(cmd: str) -> None:
    check_openstack_argv(_argv(cmd))


@pytest.mark.parametrize("cmd", ["image list --private", "image list --pri"])
def test_openstack_private_prefix_of_private_key_rejected_on_purpose(cmd: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv(_argv(cmd))


def test_openstack_forbidden_options_comment_within_line_limit() -> None:
    source = inspect.getsource(readonly)
    assert all(len(line) <= 100 for line in source.splitlines())


def test_openstack_empty_rejected() -> None:
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv([])


def test_openstack_non_string_rejected() -> None:
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv(["server", 1])  # type: ignore[list-item]


def test_openstack_every_allowed_command_is_list_or_show() -> None:
    for command in readonly.OPENSTACK_ALLOWED:
        assert command[-1] in ("list", "show")
        assert not set(command) & readonly.OPENSTACK_FORBIDDEN_VERBS


# --- (resource, action) table (R3-17 part 1) ---

ROADMAP_COMMANDS = (
    ("server", ("list", "show")),
    ("server event", ("list", "show")),
    ("server group", ("list", "show")),
    ("flavor", ("list", "show")),
    ("image", ("list", "show")),
    ("keypair", ("list", "show")),
    ("network", ("list", "show")),
    ("subnet", ("list", "show")),
    ("port", ("list", "show")),
    ("router", ("list", "show")),
    ("floating ip", ("list", "show")),
    ("security group", ("list", "show")),
    ("security group rule", ("list", "show")),
    ("network agent", ("list", "show")),
    ("availability zone", ("list",)),
    ("volume", ("list", "show")),
    ("volume type", ("list", "show")),
    ("volume snapshot", ("list", "show")),
    ("volume backup", ("list", "show")),
    ("volume service", ("list",)),
    ("compute service", ("list",)),
    ("hypervisor", ("list", "show")),
    ("aggregate", ("list", "show")),
    ("host", ("list", "show")),
    ("project", ("list", "show")),
    ("quota", ("show",)),
    ("limits", ("show",)),
    ("endpoint", ("list",)),
    ("catalog", ("list",)),
    ("resource provider", ("list", "show")),
    ("resource provider inventory", ("list", "show")),
    ("resource provider usage", ("show",)),
    ("resource provider trait", ("list",)),
    ("trait", ("list",)),
    ("loadbalancer", ("list", "show")),
    ("loadbalancer listener", ("list", "show")),
    ("loadbalancer pool", ("list", "show")),
    ("loadbalancer member", ("list", "show")),
    ("loadbalancer healthmonitor", ("list", "show")),
    ("stack", ("list",)),
    ("stack resource", ("list",)),
    ("stack event", ("list",)),
)

TABLE_PAIRS = [
    (resource, action) for resource, actions in readonly.OPENSTACK_COMMANDS for action in actions
]
TABLE_RESOURCES = [resource for resource, _ in readonly.OPENSTACK_COMMANDS]


def test_openstack_table_is_exactly_the_roadmap_list() -> None:
    assert readonly.OPENSTACK_COMMANDS == ROADMAP_COMMANDS


def test_openstack_table_is_ordered_tuple_without_duplicates() -> None:
    assert isinstance(readonly.OPENSTACK_COMMANDS, tuple)
    assert len(set(TABLE_RESOURCES)) == len(TABLE_RESOURCES)
    for resource, actions in readonly.OPENSTACK_COMMANDS:
        assert isinstance(actions, tuple) and actions
        assert set(actions) <= {"list", "show"}
        assert len(set(actions)) == len(actions)
        assert resource == " ".join(resource.split())


def test_openstack_allowed_is_derived_from_table() -> None:
    derived = {tuple(r.split()) + (a,) for r, a in TABLE_PAIRS}
    assert readonly.OPENSTACK_ALLOWED == frozenset(derived)


@pytest.mark.parametrize(
    "extra",
    [[], [SID], ["--long"], ["-f", "json"], [SID, "-f", "json", "-c", "id"]],
    ids=["bare", "id", "long", "format-json", "id-format-column"],
)
@pytest.mark.parametrize("pair", TABLE_PAIRS, ids=lambda p: f"{p[0]} {p[1]}")
def test_openstack_every_table_pair_allowed(pair, extra) -> None:  # type: ignore[no-untyped-def]
    resource, action = pair
    check_openstack_argv([*resource.split(), action, *extra])


@pytest.mark.parametrize(
    "cmd",
    [
        f"console url show {SID}",
        f"console log show {SID}",
        f"server password show {SID}",
        f"server ssh {SID}",
        "stack show s1",
        "stack environment show s1",
        "stack template show s1",
        "stack output list s1",
        "stack output show s1 out",
        "configuration show",
        "credential list",
        "credential show c1",
        "ec2 credentials list",
        "application credential list",
        "application credential show ac1",
        "secret list",
        "secret show s1",
        "secret container list",
        "token issue",
        "object save c1 o1",
        "object show c1 o1",
        "container save c1",
        "quota list",
        "stack resource show s1 r1",
        "stack event show s1 r1 e1",
        # pairs removed from the old allowlist
        f"server migration list {SID}",
        "server migration show x y",
        "endpoint show e1",
        "service list",
        "service show s1",
        "catalog show compute",
        # action outside the table for list-only / show-only resources
        "compute service show c1",
        "volume service show v1",
        "availability zone show az1",
        "trait show t1",
        "resource provider trait show r1",
        "resource provider usage list",
        "limits list",
        "stack resource show s1",
    ],
)
def test_openstack_explicitly_denied_commands(cmd: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv(_argv(cmd))


# R4-13: endpoint list / catalog list map an API VIP to its service; only
# list is allowed (no show), and nothing else of the identity catalog.
@pytest.mark.parametrize(
    "cmd",
    [
        "endpoint list",
        "endpoint list --long",
        "endpoint list -f json",
        "endpoint list --interface internal",
        "endpoint list --service compute",
        "catalog list",
        "catalog list --long",
        "catalog list -f json",
    ],
)
def test_openstack_endpoint_and_catalog_list_allowed(cmd: str) -> None:
    check_openstack_argv(_argv(cmd))


@pytest.mark.parametrize(
    "cmd",
    [
        "endpoint show EchoMarkerZq7",
        "catalog show EchoMarkerZq7",
        "endpoint create --region EchoMarkerZq7 compute public https://x.example.test",
        "endpoint set --url https://x.example.test EchoMarkerZq7",
        "endpoint delete EchoMarkerZq7",
        "endpoint add project EchoMarkerZq7 p1",
        "endpoint remove project EchoMarkerZq7 p1",
        "endpoint group list",
        "service list",
        "service show EchoMarkerZq7",
        "region list",
        "region show EchoMarkerZq7",
        "catalog list --os-token EchoMarkerZq7",
        "catalog list --os-token=EchoMarkerZq7",
        "endpoint list --os-auth-url https://EchoMarkerZq7.example.test",
        "endpoint list --debug",
        "--os-cloud EchoMarkerZq7 catalog list",
        "catalog EchoMarkerZq7 list",
    ],
)
def test_openstack_endpoint_and_catalog_others_denied_without_echo(cmd: str) -> None:
    with pytest.raises(ReadOnlyViolation) as exc:
        check_openstack_argv(_argv(cmd))
    assert "EchoMarkerZq7" not in str(exc.value)


def test_openstack_endpoint_and_catalog_are_list_only() -> None:
    table = dict(readonly.OPENSTACK_COMMANDS)
    assert table["endpoint"] == ("list",)
    assert table["catalog"] == ("list",)
    for absent in ("service", "region", "endpoint group"):
        assert absent not in table


@pytest.mark.parametrize("verb", sorted(readonly.OPENSTACK_FORBIDDEN_VERBS))
@pytest.mark.parametrize("resource", TABLE_RESOURCES)
def test_openstack_forbidden_verb_on_every_table_resource(resource: str, verb: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv([*resource.split(), verb, SID])
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv([*resource.split(), verb.upper()])


def test_openstack_longer_resource_not_shadowed_by_prefix() -> None:
    check_openstack_argv(["resource", "provider", "usage", "show", SID])
    check_openstack_argv(["resource", "provider", "inventory", "show", SID, "VCPU"])
    check_openstack_argv(["resource", "provider", "trait", "list", SID])
    check_openstack_argv(["stack", "resource", "list", "s1"])
    for argv in (
        ["resource", "provider", "usage", "list"],
        ["resource", "provider", "trait", "show", SID],
        ["stack", "event", "show", "s1", "r1", "e1"],
    ):
        with pytest.raises(ReadOnlyViolation):
            check_openstack_argv(argv)


def test_openstack_match_order_is_longest_first_and_deterministic() -> None:
    order = readonly._OPENSTACK_MATCH_ORDER
    assert set(order) == set(readonly.OPENSTACK_ALLOWED)
    assert len(order) == len(readonly.OPENSTACK_ALLOWED)
    lengths = [len(c) for c in order]
    assert lengths == sorted(lengths, reverse=True)
    assert list(order) == sorted(order, key=lambda c: (-len(c), c))


@pytest.mark.parametrize(
    "argv",
    [
        ["resource", "provider", "usage", "list", "s3cr3t-Pa55w0rd"],
        ["s3cr3t-Pa55w0rd", "show"],
        ["server", "s3cr3t-Pa55w0rd", "list"],
        ["stack", "show", "s3cr3t-Pa55w0rd"],
        ["quota", "list", "--project=s3cr3t-Pa55w0rd"],
        ["--os-password=s3cr3t-Pa55w0rd", "server", "list"],
    ],
)
def test_openstack_unknown_tokens_not_echoed(argv: List[str]) -> None:
    with pytest.raises(ReadOnlyViolation) as exc:
        check_openstack_argv(argv)
    assert "s3cr3t" not in str(exc.value)
    assert "Pa55w0rd" not in str(exc.value)


def test_violation_message_does_not_leak_secret() -> None:
    with pytest.raises(ReadOnlyViolation) as exc:
        check_openstack_argv(["--os-password=hunter2", "server", "list"])
    assert "hunter2" not in str(exc.value)
    with pytest.raises(ReadOnlyViolation) as exc:
        check_openstack_argv(["hunter2", "list"])
    assert "hunter2" not in str(exc.value)


# --------------------------------------------------------------------------
# oc
# --------------------------------------------------------------------------

OC_ALLOWED = [
    "get pods -n openstack",
    "get pods -n openstack -o wide",
    "describe openstackcontrolplane",
    "describe openstackcontrolplane -n openstack",
    "logs pod/x -c y --since=1h",
    "logs pod/x -c y --tail=200",
    "get openstackdataplanenodeset -n openstack -oyaml",
    "get pods -o json",
    "get pods -o=yaml",
    "get pods -oname",
    "get pods --output=wide",
    "get pods --output json",
    "get pods -o custom-columns=NAME:.metadata.name",
    "get openstackcontrolplane -o jsonpath={.status.conditions}",
    "api-resources",
    "version",
    # resource kinds from the RHOSO RBAC manifest, all accepted forms
    "get pod",
    "get po -n openstack",
    "get events -n openstack -o json",
    "get event",
    "get ev",
    "get openstackcontrolplanes",
    "get openstackversion -n openstack -o json",
    "get openstackversions",
    "get openstackdataplanenodesets",
    "get openstackdataplanedeployment -n openstack -o wide",
    "get openstackdataplanedeployments",
    "get openstackcontrolplane.core.openstack.org",
    "get openstackcontrolplanes.core.openstack.org -n openstack",
    "get openstackversion.core.openstack.org",
    "get openstackdataplanenodeset.dataplane.openstack.org",
    "get openstackdataplanedeployments.dataplane.openstack.org",
    "get Pods",
    "get pods,events -n openstack",
    "get pods,openstackcontrolplane -n openstack",
    "get pods nova-api-0 nova-api-1 -n openstack",
    "get pod/nova-api-0 -n openstack",
    "get pod/nova-api-0 pods/nova-api-1",
    "get openstackcontrolplane/openstack -o yaml",
    "get openstackcontrolplane.core.openstack.org/openstack",
    "describe pod nova-api-0 -n openstack",
    "describe pods/nova-api-0",
    "describe openstackdataplanenodeset/edpm-compute -n openstack",
    # option values are consumed, not taken as resource kinds
    "get -n openstack pods",
    "get pods -l app=nova -n openstack",
    "get pods --namespace openstack",
    "get pods --namespace=openstack",
    "get --namespace openstack pods",
    "get pods --selector app=nova",
    "get pods -L app -n openstack",
    "get pods --label-columns app",
    "get pods --field-selector status.phase=Running",
    "get pods --field-selector=status.phase!=Running",
    "get pods --sort-by .metadata.creationTimestamp",
    "get events --sort-by=.lastTimestamp -n openstack",
    "get pods -nopenstack",
    "get pods -n=openstack",
    "get pods -lapp=nova",
    # logs: one pod by name or pod/<name>
    "logs nova-api-0 -n openstack -c nova-api --since=1h --tail=200",
    "logs nova-api-0 --previous",
    "logs nova-api-0 -p",
    "logs pods/nova-api-0",
    "logs pod/nova-api-0 -c nova-api --since 1h --tail 200",
    "logs -n openstack -c nova-api nova-api-0",
    "logs --container nova-api nova-api-0",
    "logs nova-api-0 --timestamps",
    "logs ovn-controller-abc12.x",
]


@pytest.mark.parametrize("cmd", OC_ALLOWED)
def test_oc_read_commands_allowed(cmd: str) -> None:
    check_oc_argv(_argv(cmd))


OC_DENIED = [
    "exec pod/x -- ls",
    "exec -it pod/x sh",
    "rsh pod/x",
    "rsync pod/x:/etc /tmp",
    "debug node/x",
    "port-forward pod/x 8080:80",
    "cp pod/x:/etc/passwd /tmp/p",
    "proxy",
    "attach pod/x",
    "run x --image=busybox",
    "apply -f x.yaml",
    "create secret generic x",
    "delete pod x",
    "patch pod x -p {}",
    "edit pod x",
    "replace -f x.yaml",
    "scale deploy x --replicas=0",
    "label pod x a=b",
    "annotate pod x a=b",
    "adm drain node",
    "login -u admin",
    "whoami -t",
    "EXEC pod/x",
    # secrets in any form
    "get secret",
    "get secrets -A",
    "get secret/foo",
    "get secrets.v1 -n openstack",
    "get Secret foo -o jsonpath={.data}",
    "get pods,secrets -n openstack",
    "describe secret foo",
    "describe secrets/foo",
    "get oauthaccesstokens",
    # options that bypass the resource check, leak creds or impersonate
    "get --raw /api/v1/namespaces/openstack/secrets",
    "get -f secret.yaml",
    "get --filename=secret.yaml",
    "get -k dir",
    "get pods --as=system:admin",
    "get pods --token=abc",
    "get pods --server=https://api.example.test:6443",
    "get pods -s https://api.example.test:6443",
    "logs -f pod/x",
    "logs pod/x --follow",
    "get -- secret",
    # output formats outside the allowlist
    "get pods -o go-template={{.metadata.name}}",
    "get pods -ogo-template-file=/tmp/t",
    "get pods -o jsonpath-file=/tmp/t",
    "get pods -o=custom-columns-file=/tmp/t",
    "get pods --output=go-template-file=/tmp/t",
    "get pods --output template",
    "get pods -o yaml2",
    "get pods -o jsonpath",
    "get pods -o",
    "get pods --output",
    "get pods -Ao go-template={{.}}",
    "get pods --template={{.metadata.name}}",
    "get pods --template {{.}}",
    # kubeconfig / context / cluster switching
    "get pods --kubeconfig=/tmp/kc",
    "get pods --kubeconfig /tmp/kc",
    "get pods --context=other",
    "get pods --cluster=other",
    "get pods --user=other",
    "get pods --certificate-authority=/tmp/ca.crt",
    "get pods --tls-server-name=api.example.test",
    # oauth resources (singular, plural, group, name forms)
    "get oauthclient",
    "get oauthclients",
    "get oauthclients.oauth.openshift.io",
    "describe oauthclient/console",
    "get oauthauthorizetoken",
    "get oauthauthorizetokens.oauth.openshift.io",
    "get oauthaccesstoken/x",
    "get useroauthaccesstokens",
    # kinds outside the RHOSO RBAC manifest
    "get configmaps",
    "get configmap/x",
    "get cm",
    "get deployments",
    "get deploy",
    "get nodes",
    "get pods,configmaps",
    "get pods,cm -n openstack",
    "get pods.v1",
    "get pods.core",
    "get events.events.k8s.io",
    "get events.v1.events.k8s.io",
    "get openstackcontrolplane.example.com",
    "get openstackcontrolplanes.v1beta1.core.openstack.org",
    "get openstackcontrolplane.dataplane.openstack.org",
    "get openstackdataplanenodeset.core.openstack.org",
    "get openstackcontrolplane.",
    "get serviceaccounts",
    "get serviceaccount,role,rolebinding -n openstack ostack-agent-reader",
    "get roles",
    "get rolebindings",
    "get all",
    "get novas",
    "get osctlplane",
    "describe node/x",
    "describe nodes",
    "describe configmap x",
    "get pod/x configmap/y",
    "get pod/x cm",
    "get pod/x,configmap/y",
    "get pod/x y",
    "get pods x/y",
    "get pods,",
    "get ,pods",
    "get /x",
    # get / describe without a kind
    "get",
    "describe",
    "get -n openstack",
    # invalid object names
    "get pods Nova",
    "get pods x_y",
    "get pod/",
    "get pods " + "a" * 254,
    # option values: missing, or unknown options whose value is not consumed
    "get pods -n",
    "get pods --namespace",
    "get pods -l",
    "get pods -n --raw",
    "get pods --namespace --raw",
    "get --unknown configmaps pods",
    "get --unknown cm",
    "logs nova-api-0 --since-time 2026-11-29T00:00:00Z",
    # cross-namespace reads
    "get pods -A",
    "get pods -A -o jsonpath={.items[*].metadata.name}",
    "get pods -Ao yaml",
    "get pods -oA",
    "get events --all-namespaces",
    "get events --all-namespaces=true",
    "describe pods -A",
    "logs nova-api-0 -A",
    # logs: only one pod target
    "logs",
    "logs -n openstack",
    "logs -l app=nova",
    "logs deployment/x",
    "logs deploy/x",
    "logs job/x",
    "logs svc/x",
    "logs node/x",
    "logs po/x",
    "logs secret/x",
    "logs pods.v1/x",
    "logs nova-api-0 nova-api",
    "logs pod/a pod/b",
    "logs pod/",
    "logs Nova",
    "logs pod/a/b",
    # watch
    "get pods -w",
    "get pods -Aw",
    "get pods --watch",
    "get pods --watch-only",
    # unknown / not first token
    "-n openstack get pods",
    "foo",
]


@pytest.mark.parametrize("cmd", OC_DENIED)
def test_oc_write_or_secret_rejected(cmd: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_oc_argv(_argv(cmd))


@pytest.mark.parametrize(
    "argv",
    [
        ["get", "hunter2"],
        ["get", "pods,hunter2"],
        ["get", "hunter2/x"],
        ["get", "pods", "Hunter2"],
        ["get", "pods.hunter2"],
        ["describe", "hunter2.core.openstack.org/x"],
        ["get", "pods", "-n", "-hunter2"],
        ["logs", "hunter2/x"],
        ["logs", "pod/Hunter2"],
        ["logs", "x", "hunter2"],
    ],
)
def test_oc_violation_does_not_echo_argv(argv: List[str]) -> None:
    with pytest.raises(ReadOnlyViolation) as exc:
        check_oc_argv(argv)
    assert "hunter2" not in str(exc.value).lower()


def test_oc_allowed_kinds_map_to_known_groups() -> None:
    groups = {group for group, _ in readonly.OC_ALLOWED_KINDS.values()}
    assert groups == {"", "core.openstack.org", "dataplane.openstack.org"}
    for kind in readonly.OC_ALLOWED_KINDS:
        assert kind not in readonly.OC_FORBIDDEN_RESOURCES
        assert kind == kind.lower()


def test_oc_empty_rejected() -> None:
    with pytest.raises(ReadOnlyViolation):
        check_oc_argv([])


@pytest.mark.parametrize("checker", [check_openstack_argv, check_oc_argv])
@pytest.mark.parametrize("argv", [None, "get pods", "server list", b"server list", 42])
def test_argv_must_be_sequence_of_strings(checker, argv) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ReadOnlyViolation):
        checker(argv)


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "get", "Get", "HEAD", "head"])
def test_http_read_methods_allowed(method: str) -> None:
    check_http_method(method)


@pytest.mark.parametrize(
    "method", ["POST", "PUT", "PATCH", "DELETE", "post", "OPTIONS", "", " GET", None]
)
def test_http_write_methods_rejected(method: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_http_method(method)


# --------------------------------------------------------------------------
# module hygiene
# --------------------------------------------------------------------------


def test_module_has_no_process_or_io_imports() -> None:
    tree = ast.parse(inspect.getsource(readonly))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    # urllib.parse is pure string parsing (the HTTP guard), no I/O.
    assert imported <= {"typing", "urllib.parse"}
    source = inspect.getsource(readonly)
    assert "subprocess" not in source
    assert "os.system" not in source


def test_no_bypass_switch() -> None:
    public = {name.lower() for name in dir(readonly)}
    for word in ("bypass", "disable", "unsafe", "allow_write", "force"):
        assert not any(word in name for name in public)


# --------------------------------------------------------------------------
# oc: namespace lock (check_oc_argv(..., namespace=...))
# --------------------------------------------------------------------------

OC_NS_ALLOWED = [
    "get pods -n openstack",
    "get pods -nopenstack",
    "get pods -n=openstack",
    "get pods --namespace openstack",
    "get pods --namespace=openstack",
    "get -n openstack pods -o json",
    "get openstackcontrolplane --namespace=openstack -o json",
    "describe pod nova-api-0 -n openstack",
    "logs nova-api-0 -n openstack -c nova-api --since=1h",
    "logs -pn openstack nova-api-0",
    # not namespaced: the lock does not apply
    "version",
    "version --client -o json",
    "api-resources",
    "api-resources --namespaced -o wide",
]


@pytest.mark.parametrize("cmd", OC_NS_ALLOWED)
def test_oc_namespace_lock_allows_exact_namespace(cmd: str) -> None:
    check_oc_argv(_argv(cmd), namespace="openstack")


OC_NS_DENIED = [
    # no namespace option
    "get pods",
    "describe pod nova-api-0",
    "logs nova-api-0",
    # two namespace options, even if equal
    "get pods -n openstack -n openstack",
    "get pods -n openstack --namespace=openstack",
    "logs nova-api-0 -n openstack --namespace openstack",
    "get pods -n kube-system -n openstack",
    # different value (exact match, case-sensitive)
    "get pods -n kube-system",
    "get pods --namespace=openstack-x",
    "get pods -nOpenstack",
    "describe pod nova-api-0 --namespace default",
    "logs nova-api-0 -n=default",
]


@pytest.mark.parametrize("cmd", OC_NS_DENIED)
def test_oc_namespace_lock_rejects(cmd: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_oc_argv(_argv(cmd), namespace="openstack")


@pytest.mark.parametrize("cmd", OC_NS_DENIED)
def test_oc_without_namespace_lock_keeps_old_behaviour(cmd: str) -> None:
    check_oc_argv(_argv(cmd))


@pytest.mark.parametrize(
    "argv",
    [
        ["get", "pods", "-n", "hunter2"],
        ["get", "pods", "--namespace=hunter2"],
        ["get", "pods", "-nhunter2", "-n", "hunter2"],
    ],
)
def test_oc_namespace_violation_does_not_echo(argv: List[str]) -> None:
    with pytest.raises(ReadOnlyViolation) as exc:
        check_oc_argv(argv, namespace="openstack")
    assert "hunter2" not in str(exc.value).lower()
    assert "openstack" not in str(exc.value).lower()


@pytest.mark.parametrize("namespace", ["", 1, b"openstack"])
def test_oc_namespace_lock_must_be_non_empty_string(namespace) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ReadOnlyViolation):
        check_oc_argv(["get", "pods", "-n", "openstack"], namespace=namespace)


# --------------------------------------------------------------------------
# oc: version / api-resources take no positional arguments
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "cmd",
    [
        "version foo",
        "version --client foo",
        "version -o json foo",
        "api-resources pods",
        "api-resources --namespaced pods",
        "api-resources -o wide secrets",
    ],
)
def test_oc_version_and_api_resources_reject_positional(cmd: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_oc_argv(_argv(cmd))


def test_oc_version_positional_violation_does_not_echo() -> None:
    with pytest.raises(ReadOnlyViolation) as exc:
        check_oc_argv(["version", "hunter2"])
    assert "hunter2" not in str(exc.value)
