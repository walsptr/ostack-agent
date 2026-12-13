"""OSC plugins in the ``[osc]`` extra and the wheelhouse (M5.5 R4-3b).

The ``osc`` extra installs python-openstackclient plus exactly the plugin
packages of ``osc.PLUGIN_COMMANDS``; the wheelhouse and the runtime setup
follow the extra (``[osc,tui]``), never a separate package list. A probe
that raises fails closed to the fixed "plugin not installed" line. The
optional tests at the end only run where the plugins are installed and
check that their clients use the session of the OSC client manager (the
keystoneauth1 Session that carries the HTTP guard).
"""

import importlib
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ostack_agent import osc_inprocess
from ostack_agent.osc import PLUGIN_COMMANDS, PLUGIN_ENTRY_POINTS, OscError, plugin_for
from ostack_agent.osc_inprocess import plugin_installed, run_inprocess

ROOT = Path(__file__).resolve().parent.parent
PYPROJECT = ROOT / "pyproject.toml"
WHEELHOUSE_SCRIPT = ROOT / "runtime" / "build-wheelhouse.sh"
SETUP_SCRIPT = ROOT / "runtime" / "setup-runtime-user.sh"

PLUGIN_PACKAGES = {"osc-placement", "python-octaviaclient", "python-heatclient"}
OSC_PACKAGES = {"python-openstackclient"} | PLUGIN_PACKAGES

# --------------------------------------------------------------------------
# pyproject.toml reading: tomllib / tomli when available, else a strict
# parser of the simple string-array tables used in this file.
# --------------------------------------------------------------------------

_HEADER_RE = re.compile(r"^\[([A-Za-z0-9_.\-]+)\]$")
_ARRAY_START_RE = re.compile(r"^([A-Za-z0-9_\-]+) = \[$")
_ITEM_RE = re.compile(r'^"([^"\\]+)",$')


def _strict_arrays(text: str) -> Dict[str, Dict[str, List[str]]]:
    """``{table: {key: [strings]}}`` for every multi-line string array.

    Only ``key = [`` / ``"item",`` / ``]`` lines (comments and blank lines
    allowed inside) are accepted; anything else inside an array fails.
    """
    tables: Dict[str, Dict[str, List[str]]] = {}
    table = ""
    current: Optional[List[str]] = None
    for raw in text.splitlines():
        line = raw.strip()
        if current is not None:
            if line == "]":
                current = None
            elif line and not line.startswith("#"):
                match = _ITEM_RE.fullmatch(line)
                assert match, f"unexpected line in array: {line!r}"
                current.append(match.group(1))
            continue
        header = _HEADER_RE.fullmatch(line)
        if header:
            table = header.group(1)
            continue
        start = _ARRAY_START_RE.fullmatch(line)
        if start:
            current = []
            tables.setdefault(table, {})[start.group(1)] = current
    assert current is None, "unterminated array"
    return tables


def _toml_module() -> Any:
    for name in ("tomllib", "tomli"):
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    return None


def _project_lists() -> Dict[str, Any]:
    """dependencies + optional-dependencies of ``[project]``."""
    text = PYPROJECT.read_text(encoding="utf-8")
    arrays = _strict_arrays(text)
    strict = {
        "dependencies": arrays["project"]["dependencies"],
        "optional": arrays["project.optional-dependencies"],
    }
    toml = _toml_module()
    if toml is not None:
        project = toml.loads(text)["project"]
        parsed = {
            "dependencies": project["dependencies"],
            "optional": project["optional-dependencies"],
        }
        # The strict reader and the real TOML parser must agree.
        assert parsed == strict
    return strict


def _name(requirement: str) -> str:
    match = re.match(r"[A-Za-z0-9][A-Za-z0-9._\-]*", requirement)
    assert match, requirement
    return match.group(0).lower().replace("_", "-")


# --------------------------------------------------------------------------
# 1. The [osc] extra and the drift test against osc.PLUGIN_COMMANDS
# --------------------------------------------------------------------------


def test_osc_extra_has_exactly_openstackclient_and_plugins() -> None:
    osc = _project_lists()["optional"]["osc"]
    names = [_name(item) for item in osc]
    assert len(names) == len(set(names))
    assert set(names) == OSC_PACKAGES


def test_osc_extra_plugins_match_plugin_commands() -> None:
    osc = _project_lists()["optional"]["osc"]
    extra_plugins = {_name(item) for item in osc} - {"python-openstackclient"}
    table = {package for _prefix, (package, _ep) in PLUGIN_COMMANDS}
    assert extra_plugins == table
    assert set(PLUGIN_ENTRY_POINTS) == table


def test_osc_extra_lower_bounds_only() -> None:
    # pip picks the newest release whose Requires-Python matches (3.9 on
    # RHEL 9): no upper bound, no pin, no URL or marker.
    for item in _project_lists()["optional"]["osc"]:
        assert re.fullmatch(r"[a-z\-]+>=[0-9]+(\.[0-9]+)*", item), item


def test_other_dependencies_unchanged() -> None:
    lists = _project_lists()
    assert lists["dependencies"] == [
        "typer>=0.9",
        "pyyaml>=5.4",
        "openstacksdk>=1.0",
        "keystoneauth1>=3.18",
    ]
    assert lists["optional"]["dev"] == ["pytest>=7", "ruff>=0.4", "bandit>=1.7"]
    assert lists["optional"]["tui"] == ["prompt_toolkit>=3.0,<4"]
    assert set(lists["optional"]) == {"dev", "tui", "osc"}


def test_strict_reader_rejects_unexpected_lines() -> None:
    with pytest.raises(AssertionError):
        _strict_arrays('[t]\nx = [\n    "a", "b",\n]\n')
    with pytest.raises(AssertionError):
        _strict_arrays('[t]\nx = [\n    "a",\n')
    assert _strict_arrays('[t]\nx = [\n    # c\n    "a",\n\n]\n') == {"t": {"x": ["a"]}}


# --------------------------------------------------------------------------
# 2. The wheelhouse and the runtime setup follow the extra
# --------------------------------------------------------------------------


def _code_lines(path: Path) -> List[str]:
    return [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]


@pytest.mark.parametrize(
    "path,needle",
    [
        (WHEELHOUSE_SCRIPT, '"${STAGING}[osc,tui]"'),
        (SETUP_SCRIPT, "readonly PIP_EXTRAS='[osc,tui]'"),
    ],
)
def test_scripts_install_the_extra_not_a_package_list(path: Path, needle: str) -> None:
    lines = _code_lines(path)
    # The rerun presence check of setup-runtime-user.sh (R4-10) names the
    # distributions to look them up, never to install them; it is the only
    # line allowed to (its own drift test keeps it equal to pyproject.toml).
    check = [line for line in lines if line.startswith("readonly EXTRAS_CHECK_PY=")]
    assert len(check) == (1 if path == SETUP_SCRIPT else 0)
    code = "\n".join(line for line in lines if line not in check)
    assert needle in code
    for package in OSC_PACKAGES:
        assert package not in code, package
    for module in ("osc_placement", "octaviaclient", "heatclient"):
        assert module not in code, module


# --------------------------------------------------------------------------
# 3. A probe that raises fails closed to the fixed line
# --------------------------------------------------------------------------


class RaisingProbe:
    def __init__(self, exc: BaseException) -> None:
        self.exc = exc
        self.calls: List[str] = []

    def __call__(self, package: str) -> bool:
        self.calls.append(package)
        raise self.exc


def _no_shell() -> Any:
    pytest.fail("the shell was built")


PLUGIN_ARGV = [
    ["resource", "provider", "list"],
    ["trait", "list"],
    ["loadbalancer", "list"],
    ["stack", "list"],
]


@pytest.mark.parametrize("argv", PLUGIN_ARGV)
@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("LEAKMARK7 broken"),
        OSError("LEAKMARK7 /secret/path"),
        ValueError("LEAKMARK7"),
        ImportError("LEAKMARK7"),
        LookupError("LEAKMARK7"),
    ],
)
def test_raising_probe_fails_closed(argv: List[str], exc: BaseException) -> None:
    probe = RaisingProbe(exc)
    with pytest.raises(OscError) as excinfo:
        run_inprocess(argv, "reader", None, shell_factory=_no_shell, plugin_available=probe)
    package = plugin_for(argv)
    assert probe.calls == [package]
    message = str(excinfo.value)
    assert message == f"openstack plugin not installed: {package}"
    assert "LEAKMARK7" not in message
    # Not chained to the probe exception (no hidden text in a traceback).
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None


def test_raising_probe_does_not_take_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    class Lock:
        def __enter__(self) -> None:
            pytest.fail("lock taken")

        def __exit__(self, *exc: Any) -> None:  # pragma: no cover
            return None

    monkeypatch.setattr(osc_inprocess, "_RUN_LOCK", Lock())
    with pytest.raises(OscError):
        run_inprocess(
            ["stack", "list"],
            "reader",
            None,
            shell_factory=_no_shell,
            plugin_available=RaisingProbe(RuntimeError("LEAKMARK7")),
        )


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), SystemExit(3)])
def test_interrupts_from_probe_propagate(exc: BaseException) -> None:
    with pytest.raises(type(exc)):
        run_inprocess(
            ["trait", "list"],
            "reader",
            None,
            shell_factory=_no_shell,
            plugin_available=RaisingProbe(exc),
        )


# --------------------------------------------------------------------------
# 4. Optional: installed plugins use the client manager session
# --------------------------------------------------------------------------


class RecordingSession:
    """Stands in for the guarded keystoneauth1 Session of the client manager."""

    def __init__(self) -> None:
        self.requests: List[Any] = []

    def request(self, url: str, method: str, **kwargs: Any) -> Any:
        self.requests.append((method, url))

        class Response:
            status_code = 200

        return Response()


class FakeInstance:
    """The few client manager attributes the plugins' make_client read."""

    def __init__(self, api_versions: Dict[str, str]) -> None:
        self.session = RecordingSession()
        self._api_version = api_versions
        self._region_name = "regionOne"
        self.region_name = "regionOne"
        self.interface = "public"
        self.auth_plugin_name = "password"

    def get_endpoint_for_service_type(self, service_type: str, **kwargs: Any) -> str:
        return f"https://{service_type}.example.invalid/"


def _require_plugins() -> None:
    pytest.importorskip("osc_lib.utils")
    pytest.importorskip("osc_placement.plugin")
    pytest.importorskip("octaviaclient.osc.plugin")
    pytest.importorskip("heatclient.osc.plugin")


def test_installed_plugins_found_by_probe() -> None:
    _require_plugins()
    for package in PLUGIN_PACKAGES:
        assert plugin_installed(package) is True


def test_placement_client_uses_manager_session() -> None:
    _require_plugins()
    plugin = importlib.import_module("osc_placement.plugin")
    version = importlib.import_module("osc_placement.version")
    instance = FakeInstance({"placement": version.NEGOTIATE_VERSIONS[0]})
    client = plugin.make_client(instance)
    assert client.session is instance.session
    # Version negotiation already went through the manager session.
    assert instance.session.requests and all(
        method == "GET" for method, _url in instance.session.requests
    )


def test_octavia_client_uses_manager_session() -> None:
    _require_plugins()
    plugin = importlib.import_module("octaviaclient.osc.plugin")
    instance = FakeInstance({})
    client = plugin.make_client(instance)
    assert client.session is instance.session


def test_heat_client_uses_manager_session() -> None:
    _require_plugins()
    plugin = importlib.import_module("heatclient.osc.plugin")
    instance = FakeInstance({"orchestration": "1"})
    client = plugin.make_client(instance)
    assert client.http_client.session is instance.session
