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
    "--os-cloud=lab server list",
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
]


@pytest.mark.parametrize("cmd", OPENSTACK_DENIED)
def test_openstack_write_or_unknown_rejected(cmd: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_openstack_argv(_argv(cmd))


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
    "get pods -A -o jsonpath={.items[*].metadata.name}",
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
    "get pods -Ao yaml",
    "get pods -o custom-columns=NAME:.metadata.name",
    "get openstackcontrolplane -o jsonpath={.status.conditions}",
    "api-resources",
    "version",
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
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= {"typing"}
    source = inspect.getsource(readonly)
    assert "subprocess" not in source
    assert "os.system" not in source


def test_no_bypass_switch() -> None:
    public = {name.lower() for name in dir(readonly)}
    for word in ("bypass", "disable", "unsafe", "allow_write", "force"):
        assert not any(word in name for name in public)
