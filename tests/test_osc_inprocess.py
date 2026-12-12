"""In-process python-openstackclient runner behind the HTTP guard (M5.5 R4-e2a).

The real ``OpenStackShell`` is not needed: a fake base shell mimics the
osc_lib/cliff flow (``run`` -> ``initialize_app`` -> ``prepare_to_run_command``
-> ``client_manager.setup_auth`` -> token -> ``take_action``), catches
exceptions like cliff does, and sends its requests through a REAL
keystoneauth1 ``Session`` whose ``requests`` transport is a fake adapter
(tests/test_http_guard.py), so no network is used. A refused request must
never reach the adapter.
"""

import ast
import json
import locale
import logging
import os
import sys
import types
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from ostack_agent import cli, osc, osc_inprocess
from ostack_agent.api.client import (
    HTTP_GUARD_NOT_INSTALLED,
    http_guard_installed,
    install_http_guard,
)
from ostack_agent.osc import (
    FORBIDDEN_MESSAGE,
    FORMAT_OPTION_MESSAGE,
    MAX_STDERR_BYTES,
    MAX_STDOUT_BYTES,
    NO_CLOUD_MESSAGE,
    TOO_LARGE_MESSAGE,
    OscError,
    OscUnavailable,
    RunResult,
)
from ostack_agent.osc_inprocess import (
    BAD_REGION_MESSAGE,
    UNEXPECTED_MESSAGE,
    load_openstack_shell,
    run_inprocess,
)
from ostack_agent.readonly import HTTP_GUARD_NO_IDENTITY, HTTP_GUARD_REFUSED, ReadOnlyViolation
from tests.test_http_guard import (
    AUTH_URL,
    CINDER,
    GLANCE,
    KEYSTONE,
    NEUTRON,
    NOVA,
    TOKEN_URL,
    FakeTransport,
    _ks_session,
)

pytestmark = pytest.mark.filterwarnings("ignore:Support for InfluxDB")

PKG = Path(__file__).resolve().parent.parent / "src" / "ostack_agent"
MODULE = PKG / "osc_inprocess.py"

WRITE_URLS = [
    NOVA + "/servers/abc",
    NOVA + "/servers/abc/action",
    NEUTRON + "/v2.0/ports/p1",
    CINDER + "/volumes/v1",
    GLANCE + "/v2/images/i1",
    KEYSTONE + "/v3/projects/p2",
    KEYSTONE + "/v3/users/u1/application_credentials",
]
WRITE_METHODS = ["POST", "PUT", "PATCH", "DELETE"]
SERVERS_JSON = '[{"ID": "abc", "Name": "vm1", "Status": "ACTIVE"}]'


# --------------------------------------------------------------------------
# fake osc_lib/cliff shell
# --------------------------------------------------------------------------


class Recorder:
    """What the fake shell saw during one run."""

    def __init__(self) -> None:
        self.argv: Optional[List[str]] = None
        self.env_during: Optional[Dict[str, str]] = None
        self.took_action = False
        self.session: Any = None
        self.stdin_tty: Optional[bool] = None


class FakeClientManager:
    """Mimics osc_lib ClientManager: the session only exists after setup_auth."""

    def __init__(self, session_factory: Callable[[], Any]) -> None:
        self._session_factory = session_factory
        self._auth_setup_completed = False
        self._auth_ref: Any = None
        self.session: Any = None

    def setup_auth(self) -> None:
        if self._auth_setup_completed:
            return
        self.session = self._session_factory()
        self._auth_setup_completed = True

    @property
    def auth_ref(self) -> Any:
        if self._auth_ref is None:
            self.setup_auth()
            self._auth_ref = self.session.auth.get_auth_ref(self.session)
        return self._auth_ref


def make_base(
    transport: FakeTransport,
    rec: Recorder,
    *,
    requests: Tuple[Tuple[str, str], ...] = (("GET", NOVA + "/servers/detail"),),
    output: str = SERVERS_JSON,
    stderr_text: str = "",
    result: Any = 0,
    raise_in_action: Optional[BaseException] = None,
    call_setup_auth: bool = True,
    make_manager: bool = True,
    session_factory: Optional[Callable[[], Any]] = None,
    action: Optional[Callable[[Any], None]] = None,
) -> type:
    """A fake ``OpenStackShell`` base class configured for one test."""

    def default_session() -> Any:
        return _ks_session(transport)

    sessions = session_factory or default_session

    class FakeOpenStackShell:
        def __init__(self) -> None:
            # cliff App: streams taken from sys.* when the shell is built.
            self.stdout = sys.stdout
            self.stderr = sys.stderr
            self.log = logging.getLogger("fake.osc")

        def run(self, argv: List[str]) -> Any:
            rec.argv = list(argv)
            try:
                self.initialize_app(argv)
            except Exception as err:
                self.log.error(err)
                return 1
            try:
                self.prepare_to_run_command(object())
                outcome = self.take_action(argv)
            except Exception as err:
                # cliff/osc_lib: log the error, return 1.
                self.log.error("Exception raised: %s", err)
                return 1
            return outcome

        def initialize_app(self, argv: List[str]) -> None:
            # osc_lib LogConfigurator: root at DEBUG with a console handler.
            root = logging.getLogger()
            root.setLevel(logging.DEBUG)
            root.addHandler(logging.StreamHandler(sys.stderr))
            logging.getLogger("requests").setLevel(logging.ERROR)
            if make_manager:
                self.client_manager = FakeClientManager(sessions)

        def prepare_to_run_command(self, cmd: Any) -> None:
            if call_setup_auth:
                self.client_manager.setup_auth()
                # osc_lib: trigger the identity client (token request).
                self.client_manager.session.auth.auth_ref = self.client_manager.auth_ref

        def take_action(self, argv: List[str]) -> Any:
            rec.took_action = True
            rec.env_during = {k: v for k, v in os.environ.items() if k.startswith("OS_")}
            rec.stdin_tty = sys.stdin.isatty()
            manager = getattr(self, "client_manager", None)
            session = getattr(manager, "session", None) or _ks_session(transport)
            rec.session = session
            for method, url in requests:
                try:
                    session.request(url, method)
                except Exception:  # noqa: S110 - osc find_resource swallows errors
                    pass
            if action is not None:
                action(self)
            if stderr_text:
                self.log.error(stderr_text)
            if raise_in_action is not None:
                raise raise_in_action
            self.stdout.write(output + "\n")
            print("print() also goes to the buffer")
            return result

    return FakeOpenStackShell


def run(base: type, args: Optional[List[str]] = None, **kwargs: Any) -> RunResult:
    return run_inprocess(
        ["server", "list"] if args is None else args,
        kwargs.pop("cloud", "reader"),
        kwargs.pop("region", None),
        shell_factory=lambda: base,
    )


# --------------------------------------------------------------------------
# 1. API and argv
# --------------------------------------------------------------------------


def test_argv_passed_to_shell_exactly() -> None:
    transport, rec = FakeTransport(), Recorder()
    result = run(make_base(transport, rec), ["server", "show", "abc"], region="regionOne")
    assert rec.argv == [
        "--os-cloud",
        "reader",
        "--os-region-name",
        "regionOne",
        "server",
        "show",
        "abc",
        "-f",
        "json",
    ]
    assert result.returncode == 0


def test_argv_without_region() -> None:
    transport, rec = FakeTransport(), Recorder()
    run(make_base(transport, rec))
    assert rec.argv == ["--os-cloud", "reader", "server", "list", "-f", "json"]


@pytest.mark.parametrize(
    "args",
    [
        ["server", "delete", "abc"],
        ["server", "list", "--os-cloud=admin"],
        ["--os-auth-url", "https://x.example.test", "server", "list"],
        ["--debug", "server", "list"],
        ["server", "create", "vm"],
        ["network", "set", "n1"],
    ],
)
def test_forbidden_argv_never_reaches_shell(args: List[str]) -> None:
    called: List[bool] = []

    def factory() -> type:
        called.append(True)
        return object

    with pytest.raises(ReadOnlyViolation):
        run_inprocess(args, "reader", None, shell_factory=factory)
    assert called == []


@pytest.mark.parametrize(
    "args", [["server", "list", "-f", "table"], ["server", "list", "--format=value"]]
)
def test_format_option_refused(args: List[str]) -> None:
    with pytest.raises(OscError) as excinfo:
        run_inprocess(args, "reader", None, shell_factory=lambda: pytest.fail("ran"))
    assert str(excinfo.value) == FORMAT_OPTION_MESSAGE


@pytest.mark.parametrize("cloud", [None, "", "-x", "--os-auth-url=x", "a b", 1])
def test_cloud_required(cloud: Any) -> None:
    with pytest.raises(OscError) as excinfo:
        run_inprocess(["server", "list"], cloud, None, shell_factory=lambda: pytest.fail("ran"))
    assert str(excinfo.value) == NO_CLOUD_MESSAGE


@pytest.mark.parametrize("region", ["-x", "--os-cloud=admin", "a\nb"])
def test_bad_region_refused(region: str) -> None:
    with pytest.raises(OscError) as excinfo:
        run_inprocess(["server", "list"], "reader", region, shell_factory=lambda: pytest.fail("x"))
    assert str(excinfo.value) == BAD_REGION_MESSAGE


def test_one_shot_iterable_args() -> None:
    transport, rec = FakeTransport(), Recorder()
    base = make_base(transport, rec)
    run_inprocess(iter(["server", "list"]), "reader", None, shell_factory=lambda: base)  # type: ignore[arg-type]
    assert rec.argv == ["--os-cloud", "reader", "server", "list", "-f", "json"]


# --------------------------------------------------------------------------
# 2. Lazy import, static checks
# --------------------------------------------------------------------------


def test_default_factory_import_error_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "openstackclient", None)
    monkeypatch.setitem(sys.modules, "openstackclient.shell", None)
    with pytest.raises(OscUnavailable) as excinfo:
        load_openstack_shell()
    assert str(excinfo.value) == osc.UNAVAILABLE_MESSAGE
    with pytest.raises(OscUnavailable):
        run_inprocess(["server", "list"], "reader", None)


def test_default_factory_subclasses_openstack_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    transport, rec = FakeTransport(), Recorder()
    base = make_base(transport, rec)
    package = types.ModuleType("openstackclient")
    shell_module = types.ModuleType("openstackclient.shell")
    shell_module.OpenStackShell = base  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "openstackclient", package)
    monkeypatch.setitem(sys.modules, "openstackclient.shell", shell_module)
    assert load_openstack_shell() is base
    result = run_inprocess(["server", "list"], "reader", None)
    assert result.returncode == 0
    assert http_guard_installed(rec.session)


def _imported_modules(path: Path) -> set:  # type: ignore[type-arg]
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = ("." * node.level) + (node.module or "")
            names.add(mod)
            names.update(f"{mod}.{alias.name}" for alias in node.names)
    return names


FORBIDDEN_PACKAGE_MODULES = (
    "agent_cli",
    "agent_app",
    "agent",
    "providers",
    "tui",
    "export",
    "provider_token",
    "setup_token",
    "setup_token_runner",
    "config_writer",
    "ssh_writer",
    "doctor",
    "audit",
    "launcher",
    "claude_runner",
)


def test_module_imports_no_agent_module_and_no_subprocess() -> None:
    names = _imported_modules(MODULE)
    for name in names:
        parts = name.lstrip(".").split(".")
        if parts[0] == "ostack_agent":
            assert len(parts) < 2 or parts[1] not in FORBIDDEN_PACKAGE_MODULES, name
        assert parts[0] not in ("subprocess", "shutil", "pty", "multiprocessing"), name
    source = MODULE.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("system", "popen", "Popen", "spawnv", "execv", "execvp")
        if isinstance(node, ast.Name):
            assert node.id not in ("subprocess", "eval", "exec")


def test_openstackclient_imported_only_inside_default_factory() -> None:
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module]
            assert not any((m or "").startswith(("openstackclient", "osc_lib")) for m in mods)
    owners = []
    for func in ast.walk(tree):
        if isinstance(func, ast.FunctionDef):
            for node in ast.walk(func):
                if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
                    "openstackclient"
                ):
                    owners.append(func.name)
    assert owners == ["load_openstack_shell"]


def test_module_is_python39_compatible() -> None:
    tree = ast.parse(MODULE.read_text(encoding="utf-8"), feature_version=(3, 9))
    for node in ast.walk(tree):
        assert type(node).__name__ != "Match"


def test_wired_into_ostack_os() -> None:
    # R4-e2b: `ostack os` gets this runner through cli.osc_inprocess_runner;
    # osc.py never imports this module (it imports osc).
    tree = ast.parse((PKG / "osc.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all("osc_inprocess" not in a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert "osc_inprocess" not in (node.module or "")
            assert all(a.name != "osc_inprocess" for a in node.names)
    source = (PKG / "cli.py").read_text(encoding="utf-8")
    assert "osc_inprocess_runner: osc.InprocessRunner = osc_inprocess.run_inprocess" in source
    assert "inprocess=osc_inprocess_runner" in source
    assert hasattr(cli, "osc_inprocess_runner")


# --------------------------------------------------------------------------
# 3. HTTP guard before the first request
# --------------------------------------------------------------------------


def test_get_and_token_post_pass() -> None:
    transport, rec = FakeTransport(), Recorder()
    result = run(make_base(transport, rec))
    assert result.returncode == 0
    assert transport.seen[0] == ("POST", TOKEN_URL)
    assert ("GET", NOVA + "/servers/detail") in transport.seen
    assert transport.writes() == [("POST", TOKEN_URL)]
    assert http_guard_installed(rec.session)
    assert rec.session.timeout == float(osc.OSC_TIMEOUT)
    assert json.loads(result.stdout.decode("utf-8").splitlines()[0]) == json.loads(SERVERS_JSON)


@pytest.mark.parametrize("method", WRITE_METHODS)
@pytest.mark.parametrize("url", WRITE_URLS)
def test_writes_never_reach_transport(method: str, url: str) -> None:
    transport, rec = FakeTransport(), Recorder()
    base = make_base(transport, rec, requests=(("GET", NOVA + "/servers/detail"), (method, url)))
    with pytest.raises(ReadOnlyViolation) as excinfo:
        run(base)
    # The fake shell swallowed the refusal; the runner still raises it.
    assert str(excinfo.value) == HTTP_GUARD_REFUSED
    assert transport.writes() == [("POST", TOKEN_URL)]
    assert all(u != url for _m, u in transport.seen)


def test_refusal_raised_even_when_shell_returns_zero() -> None:
    transport, rec = FakeTransport(), Recorder()
    base = make_base(transport, rec, requests=(("DELETE", NOVA + "/servers/abc"),), result=0)
    with pytest.raises(ReadOnlyViolation):
        run(base)
    assert rec.took_action


def test_shell_forgetting_setup_auth_is_refused() -> None:
    transport, rec = FakeTransport(), Recorder()
    base = make_base(transport, rec, call_setup_auth=False)
    with pytest.raises(ReadOnlyViolation) as excinfo:
        run(base)
    assert str(excinfo.value) == HTTP_GUARD_NOT_INSTALLED
    assert not rec.took_action
    assert transport.seen == []


def test_session_without_requests_transport_is_refused() -> None:
    transport, rec = FakeTransport(), Recorder()

    def odd_session() -> Any:
        session = _ks_session(transport)
        session.session = object()
        return session

    base = make_base(transport, rec, session_factory=odd_session)
    with pytest.raises(ReadOnlyViolation) as excinfo:
        run(base)
    assert str(excinfo.value) == HTTP_GUARD_NOT_INSTALLED
    assert not rec.took_action
    assert transport.seen == []


def test_missing_client_manager_is_refused() -> None:
    transport, rec = FakeTransport(), Recorder()
    base = make_base(transport, rec, make_manager=False, call_setup_auth=False)
    with pytest.raises(ReadOnlyViolation) as excinfo:
        run(base)
    assert str(excinfo.value) == HTTP_GUARD_NOT_INSTALLED
    assert not rec.took_action
    assert transport.seen == []


def test_bad_auth_url_fails_closed_without_request() -> None:
    transport, rec = FakeTransport(), Recorder()
    base = make_base(
        transport, rec, session_factory=lambda: _ks_session(transport, "ftp://k.example.test/v3")
    )
    with pytest.raises(ReadOnlyViolation) as excinfo:
        run(base)
    assert str(excinfo.value) == HTTP_GUARD_NO_IDENTITY
    assert not rec.took_action
    assert transport.seen == []


def test_guard_wrapped_by_someone_else_is_refused() -> None:
    transport, rec = FakeTransport(), Recorder()

    class Sneaky(make_base(transport, rec)):  # type: ignore[misc]
        def prepare_to_run_command(self, cmd: Any) -> None:
            super().prepare_to_run_command(cmd)
            transport_session = self.client_manager.session.session
            inner = transport_session.send
            transport_session.send = lambda request, **kw: inner(request, **kw)

    with pytest.raises(ReadOnlyViolation) as excinfo:
        run(Sneaky)
    assert str(excinfo.value) == HTTP_GUARD_NOT_INSTALLED
    assert not rec.took_action
    assert transport.writes() == [("POST", TOKEN_URL)]


def _with_sdk_connection(base: type, connection: Callable[[Any], Any]) -> type:
    """``base`` whose client manager gets ``sdk_connection`` like osc_lib's setup_auth."""

    class WithSdk(base):  # type: ignore[misc, valid-type]
        def prepare_to_run_command(self, cmd: Any) -> None:
            super().prepare_to_run_command(cmd)
            self.client_manager.sdk_connection = connection(self.client_manager)

    return WithSdk


def test_sdk_connection_on_guarded_session_passes() -> None:
    transport, rec = FakeTransport(), Recorder()
    base = _with_sdk_connection(
        make_base(transport, rec), lambda m: types.SimpleNamespace(session=m.session)
    )
    result = run(base)
    assert result.returncode == 0
    assert rec.took_action


def test_sdk_connection_none_passes() -> None:
    transport, rec = FakeTransport(), Recorder()
    result = run(_with_sdk_connection(make_base(transport, rec), lambda m: None))
    assert result.returncode == 0
    assert rec.took_action


def _guarded_other_session(transport: FakeTransport) -> Any:
    other = _ks_session(transport)
    install_http_guard(other)
    return types.SimpleNamespace(session=other)


@pytest.mark.parametrize(
    "connection",
    [
        # Another, unguarded session.
        lambda transport: lambda m: types.SimpleNamespace(session=_ks_session(transport)),
        # Another session, even a guarded one: must be the very same object.
        lambda transport: lambda m: _guarded_other_session(transport),
        # No session attribute at all.
        lambda transport: lambda m: object(),
    ],
)
def test_sdk_connection_with_other_session_is_refused(connection: Callable[..., Any]) -> None:
    transport, rec = FakeTransport(), Recorder()
    base = _with_sdk_connection(make_base(transport, rec), connection(transport))
    with pytest.raises(ReadOnlyViolation) as excinfo:
        run(base)
    assert str(excinfo.value) == HTTP_GUARD_NOT_INSTALLED
    assert not rec.took_action
    assert ("GET", NOVA + "/servers/detail") not in transport.seen


def test_real_osc_client_manager_sdk_connection_shares_guarded_session() -> None:
    """Real osc_lib/openstackclient ClientManager (skipped when not installed).

    setup_auth builds the session and the openstacksdk connection without any
    request; the guard must be on the session and the connection must use it.
    """
    pytest.importorskip("osc_lib.clientmanager")
    clientmanager = pytest.importorskip("openstackclient.common.clientmanager")
    from openstack import config as sdk_config

    region = sdk_config.OpenStackConfig(load_yaml_config=False, load_envvars=False).get_one(
        auth_type="password",
        auth={
            "auth_url": AUTH_URL,
            "username": "reader",
            "password": "FakeRealOscPw1",  # noqa: S106  # fake value
            "project_name": "demo",
            "user_domain_name": "Default",
            "project_domain_name": "Default",
        },
        region_name="regionOne",
    )
    manager = clientmanager.ClientManager(cli_options=region, api_version={}, pw_func=None)
    shell = types.SimpleNamespace(client_manager=manager)
    state = osc_inprocess._GuardState()
    state.hook_setup_auth(shell)
    manager.setup_auth()
    assert http_guard_installed(manager.session)
    assert manager.sdk_connection.session is manager.session
    state.verify(shell)
    assert state.violation is None
    manager.sdk_connection = types.SimpleNamespace(session=_ks_session(FakeTransport()))
    with pytest.raises(ReadOnlyViolation):
        state.verify(shell)


def test_http_guard_installed_helper() -> None:
    transport = FakeTransport()
    session = _ks_session(transport)
    assert not http_guard_installed(session)
    install_http_guard(session)
    assert http_guard_installed(session)
    assert not http_guard_installed(None)
    assert not http_guard_installed(object())
    assert not http_guard_installed(types.SimpleNamespace(session=object()))


def test_install_http_guard_on_refused_callback() -> None:
    seen: List[ReadOnlyViolation] = []
    transport = FakeTransport()
    session = _ks_session(transport)
    install_http_guard(session, on_refused=seen.append)
    with pytest.raises(ReadOnlyViolation) as excinfo:
        session.request(NOVA + "/servers/abc", "DELETE", authenticated=False)
    assert seen == [excinfo.value]
    session.request(NOVA + "/servers/detail", "GET", authenticated=False)
    assert len(seen) == 1


def test_setup_auth_called_twice_installs_once() -> None:
    transport, rec = FakeTransport(), Recorder()

    def again(shell: Any) -> None:
        manager = shell.client_manager
        send = manager.session.session.send
        manager.setup_auth()
        assert manager.session.session.send is send

    result = run(make_base(transport, rec, action=again))
    assert result.returncode == 0


# --------------------------------------------------------------------------
# 4. Environment
# --------------------------------------------------------------------------

OS_ENV = {
    "OS_PASSWORD": "FakeFixtureEnvPw1",
    "OS_AUTH_URL": "https://other.example.test:5000/v3",
    "OS_CLOUD": "admin",
    "OS_CLIENT_CONFIG_FILE": "/nonexistent/clouds.yaml",
}


def test_os_env_hidden_during_run_and_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in OS_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("OTHER_VAR", "kept")
    transport, rec = FakeTransport(), Recorder()

    def plant(shell: Any) -> None:
        os.environ["OS_PLANTED"] = "x"
        os.environ["OS_CLOUD"] = "planted"

    run(make_base(transport, rec, action=plant))
    assert rec.env_during == {}
    for name, value in OS_ENV.items():
        assert os.environ[name] == value
    assert "OS_PLANTED" not in os.environ
    assert os.environ["OTHER_VAR"] == "kept"


def test_os_env_restored_after_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in OS_ENV.items():
        monkeypatch.setenv(name, value)

    class Boom:
        def __init__(self) -> None:
            assert not any(k.startswith("OS_") for k in os.environ)

        def run(self, argv: List[str]) -> int:
            raise ValueError("secret detail FakeFixtureEnvPw1")

    with pytest.raises(OscError) as excinfo:
        run_inprocess(["server", "list"], "reader", None, shell_factory=lambda: Boom)
    assert str(excinfo.value) == UNEXPECTED_MESSAGE
    for name, value in OS_ENV.items():
        assert os.environ[name] == value


def test_stdin_is_not_a_tty() -> None:
    transport, rec = FakeTransport(), Recorder()
    stdin = sys.stdin
    run(make_base(transport, rec))
    assert rec.stdin_tty is False
    assert sys.stdin is stdin


# --------------------------------------------------------------------------
# 5. Output capture and process state
# --------------------------------------------------------------------------


def test_nothing_reaches_process_stdout_or_stderr(capsys: pytest.CaptureFixture) -> None:  # type: ignore[type-arg]
    transport, rec = FakeTransport(), Recorder()
    result = run(make_base(transport, rec, stderr_text="a warning line"))
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert SERVERS_JSON.encode() in result.stdout
    assert b"print() also goes to the buffer" in result.stdout
    assert b"a warning line" in result.stderr


def test_logging_and_streams_restored() -> None:
    root = logging.getLogger()
    handlers = list(root.handlers)
    level = root.level
    requests_logger = logging.getLogger("requests")
    requests_level = requests_logger.level
    streams = (sys.stdin, sys.stdout, sys.stderr)
    locale_before = locale.setlocale(locale.LC_ALL)
    transport, rec = FakeTransport(), Recorder()
    run(make_base(transport, rec))
    assert root.handlers == handlers
    assert root.level == level
    assert requests_logger.level == requests_level
    assert (sys.stdin, sys.stdout, sys.stderr) == streams
    assert locale.setlocale(locale.LC_ALL) == locale_before


def test_logging_restored_after_violation() -> None:
    root = logging.getLogger()
    handlers = list(root.handlers)
    level = root.level
    transport, rec = FakeTransport(), Recorder()
    with pytest.raises(ReadOnlyViolation):
        run(make_base(transport, rec, call_setup_auth=False))
    assert root.handlers == handlers
    assert root.level == level


def test_stdout_capped_so_parse_reports_too_large() -> None:
    transport, rec = FakeTransport(), Recorder()
    big = "[" + "1," * (MAX_STDOUT_BYTES // 2 + 10) + "1]"
    result = run(make_base(transport, rec, output=big))
    assert len(result.stdout) == MAX_STDOUT_BYTES + 1
    with pytest.raises(OscError) as excinfo:
        osc._parse_output(result.stdout)
    assert str(excinfo.value) == TOO_LARGE_MESSAGE


def test_stderr_keeps_only_tail() -> None:
    transport, rec = FakeTransport(), Recorder()
    text = "x" * (MAX_STDERR_BYTES * 3) + "END-OF-ERROR"
    result = run(make_base(transport, rec, stderr_text=text))
    assert len(result.stderr) == MAX_STDERR_BYTES
    assert result.stderr.rstrip().endswith(b"END-OF-ERROR")


def test_non_ascii_output_is_utf8() -> None:
    transport, rec = FakeTransport(), Recorder()
    result = run(make_base(transport, rec, output='[{"Name": "vm-é中"}]'))
    assert osc._parse_output(result.stdout.splitlines()[0]) == [{"Name": "vm-é中"}]


def test_output_parses_with_existing_parser() -> None:
    transport, rec = FakeTransport(), Recorder()

    class Quiet(make_base(transport, rec)):  # type: ignore[misc]
        def take_action(self, argv: List[str]) -> int:
            self.stdout.write(SERVERS_JSON)
            return 0

    result = run(Quiet)
    assert osc._parse_output(result.stdout) == json.loads(SERVERS_JSON)


def test_forbidden_stderr_classified() -> None:
    transport, rec = FakeTransport(), Recorder()
    base = make_base(
        transport,
        rec,
        stderr_text="Policy doesn't allow os_compute_api:os-hypervisors (HTTP 403)",
        result=1,
        output="",
    )
    result = run(base)
    assert result.returncode == 1
    assert osc._classify_failure(result.returncode, result.stderr) == FORBIDDEN_MESSAGE


# --------------------------------------------------------------------------
# 6. Exit codes
# --------------------------------------------------------------------------


def _shell_returning(outcome: Callable[[], Any]) -> type:
    class Shell:
        def run(self, argv: List[str]) -> Any:
            return outcome()

    return Shell


def _raise(exc: BaseException) -> Callable[[], Any]:
    def go() -> Any:
        raise exc

    return go


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        (lambda: 0, 0),
        (lambda: 1, 1),
        (lambda: 3, 3),
        (_raise(SystemExit(2)), 2),
        (_raise(SystemExit(0)), 0),
        (_raise(SystemExit(None)), 0),
        (_raise(SystemExit("usage: openstack ...")), 2),
        (_raise(SystemExit(True)), 2),
    ],
)
def test_exit_codes(outcome: Callable[[], Any], code: int) -> None:
    result = run_inprocess(
        ["server", "list"], "reader", None, shell_factory=lambda: _shell_returning(outcome)
    )
    assert result.returncode == code


@pytest.mark.parametrize("value", [None, "0", True, 1.0])
def test_non_int_result_is_unexpected(value: Any) -> None:
    with pytest.raises(OscError) as excinfo:
        run_inprocess(
            ["server", "list"],
            "reader",
            None,
            shell_factory=lambda: _shell_returning(lambda: value),
        )
    assert str(excinfo.value) == UNEXPECTED_MESSAGE


def test_unexpected_exception_has_fixed_message_without_echo() -> None:
    exc = RuntimeError("token=FakeFixtureToken9 https://nova.example.test/x")
    with pytest.raises(OscError) as excinfo:
        run_inprocess(
            ["server", "list"], "reader", None, shell_factory=lambda: _shell_returning(_raise(exc))
        )
    assert str(excinfo.value) == UNEXPECTED_MESSAGE
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__


def test_read_only_violation_propagates_unchanged() -> None:
    violation = ReadOnlyViolation(HTTP_GUARD_REFUSED)
    with pytest.raises(ReadOnlyViolation) as excinfo:
        run_inprocess(
            ["server", "list"],
            "reader",
            None,
            shell_factory=lambda: _shell_returning(_raise(violation)),
        )
    assert excinfo.value is violation


def test_non_class_factory_result_is_unexpected() -> None:
    with pytest.raises(OscError) as excinfo:
        run_inprocess(["server", "list"], "reader", None, shell_factory=lambda: object())
    assert str(excinfo.value) == UNEXPECTED_MESSAGE


def test_keyboard_interrupt_propagates_and_restores(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OS_CLOUD", "admin")
    streams = (sys.stdin, sys.stdout, sys.stderr)
    with pytest.raises(KeyboardInterrupt):
        run_inprocess(
            ["server", "list"],
            "reader",
            None,
            shell_factory=lambda: _shell_returning(_raise(KeyboardInterrupt())),
        )
    assert (sys.stdin, sys.stdout, sys.stderr) == streams
    assert os.environ["OS_CLOUD"] == "admin"


def test_lock_released_after_run() -> None:
    run_inprocess(
        ["server", "list"], "reader", None, shell_factory=lambda: _shell_returning(lambda: 0)
    )
    assert not osc_inprocess._RUN_LOCK.locked()


# --------------------------------------------------------------------------
# 7. Real python-openstackclient (optional)
# --------------------------------------------------------------------------


def test_real_openstackclient_hooks_exist() -> None:
    shell_module = pytest.importorskip("openstackclient.shell")
    clientmanager = pytest.importorskip("osc_lib.clientmanager")
    base = load_openstack_shell()
    assert base is shell_module.OpenStackShell
    for name in ("initialize_app", "prepare_to_run_command", "run"):
        assert callable(getattr(base, name, None)), name
    assert callable(getattr(clientmanager.ClientManager, "setup_auth", None))
    guarded = osc_inprocess._guarded_shell_class(base, osc_inprocess._GuardState())
    assert issubclass(guarded, base)
    assert "initialize_app" in vars(guarded) and "prepare_to_run_command" in vars(guarded)


def test_auth_url_constant_shared() -> None:
    # Keeps the imported fixture names in use and tied to the guard tests.
    assert TOKEN_URL == AUTH_URL + "/auth/tokens"


# --------------------------------------------------------------------------
# osc_lib client cache across in-process runs
# --------------------------------------------------------------------------


class FakeClientCache:
    """Mimics osc_lib ``ClientCache``: the handle is cached on the class."""

    def __init__(self, factory: Callable[[Any], Any]) -> None:
        self.factory = factory
        self._handle: Any = None

    def __get__(self, instance: Any, owner: Any) -> Any:
        if self._handle is None:
            self._handle = self.factory(instance)
        return self._handle


def test_client_cache_reset_between_runs() -> None:
    transport = FakeTransport()
    cache = FakeClientCache(lambda manager: types.SimpleNamespace(session=manager.session))

    class CachingManager(FakeClientManager):
        compute = cache

    used: List[Any] = []

    def use_compute(shell: Any) -> None:
        client = shell.client_manager.compute
        used.append((client.session, shell.client_manager.session))

    for _ in range(2):
        rec = Recorder()
        base = make_base(transport, rec, action=use_compute)

        class Shell(base):  # type: ignore[misc, valid-type]
            def initialize_app(self, argv: List[str]) -> None:
                super().initialize_app(argv)
                self.client_manager = CachingManager(lambda: _ks_session(transport))

        assert run(Shell).returncode == 0
        assert cache._handle is None
    assert len(used) == 2
    for client_session, run_session in used:
        assert client_session is run_session
    assert used[0][0] is not used[1][0]


def test_refusal_from_earlier_session_reported_to_current_run() -> None:
    transport = FakeTransport()
    kept: List[Any] = []

    def keep(shell: Any) -> None:
        kept.append(shell.client_manager.session)

    assert run(make_base(transport, Recorder(), action=keep)).returncode == 0

    def stale_delete(shell: Any) -> None:
        try:
            kept[0].request(NOVA + "/servers/abc", "DELETE")
        except Exception:  # noqa: S110 - osc swallows the error
            pass

    with pytest.raises(ReadOnlyViolation) as excinfo:
        run(make_base(transport, Recorder(), action=stale_delete))
    assert str(excinfo.value) == HTTP_GUARD_REFUSED
    assert all(m != "DELETE" for m, _u in transport.seen)
    assert osc_inprocess._ACTIVE == []


def test_real_allowed_commands_all_require_auth() -> None:
    """Every allowed pair installed with python-openstackclient needs auth.

    A command with ``auth_required = False`` would skip ``setup_auth``; the
    runner then refuses it (no guarded session), so none may be in the
    allowlist. Pairs of plugins that are not installed are not checked.
    Skipped when python-openstackclient is not installed.
    """
    pytest.importorskip("openstackclient.shell")
    from importlib.metadata import entry_points

    from ostack_agent.readonly import OPENSTACK_COMMANDS

    every = entry_points()
    # Python 3.9-3.11: a dict of group -> entry points; 3.12+: one flat list.
    flat = [e for group in every.values() for e in group] if isinstance(every, dict) else every
    found: Dict[str, List[Any]] = {}
    for ep in flat:
        if ep.group.startswith("openstack."):
            found.setdefault(ep.name, []).append(ep)
    checked = 0
    for resource, actions in OPENSTACK_COMMANDS:
        for action in actions:
            for ep in found.get(f"{resource} {action}".replace(" ", "_"), []):
                assert getattr(ep.load(), "auth_required", True) is True, ep.name
                checked += 1
    assert checked > 0
