"""R4-e2d: the role check and the `openstack_cli` child read the same clouds.yaml.

`osc.pin_clouds_files` picks one clouds.yaml (and secure.yaml) from the
fixed list `<HOME>/.config/openstack`, `/etc/openstack`; the cwd, the
parent's OS_CLIENT_CONFIG_FILE/XDG_CONFIG_HOME/OS_* play no part. The role
check loads the cloud only from those files and the child gets them as
OS_CLIENT_CONFIG_FILE/OS_CLIENT_SECURE_FILE. Every failure is the fixed
ROLE_UNVERIFIED_MESSAGE and nothing is resolved or run.
"""

import os
import stat
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from ostack_agent import cli, osc
from ostack_agent.api import client as client_module
from ostack_agent.api.client import ReadOnlyCloud, pinned_connection_factory
from ostack_agent.config import Config
from ostack_agent.osc import (
    NO_SECURE_FILE,
    ROLE_UNVERIFIED_MESSAGE,
    CloudsFiles,
    OscError,
    RunResult,
    pin_clouds_files,
    run_openstack,
)
from tests.osc_pin import CLOUDS_YAML, make_clouds_home, use_clouds_home

BIN = "/opt/osc-venv/bin/openstack"
CLI_CFG = Config(cloud="lab-reader", region="regionOne", openstack_cli=BIN)
PLANTED_CLOUDS = (
    "clouds:\n  lab-reader:\n    auth:\n      auth_url: https://planted.example.invalid:5000/v3\n"
)


def _user_file(home: Path, name: str = "clouds.yaml") -> Path:
    return home / ".config" / "openstack" / name


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "site-openstack"
    directory.mkdir()
    monkeypatch.setattr(osc, "SITE_OPENSTACK_DIR", str(directory))
    return directory


@pytest.fixture
def planted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A cwd with its own clouds.yaml/secure.yaml, plus planted env values."""
    cwd = tmp_path / "planted-cwd"
    xdg = cwd / "xdg" / "openstack"
    xdg.mkdir(parents=True)
    for directory in (cwd, xdg):
        (directory / "clouds.yaml").write_text(PLANTED_CLOUDS, encoding="utf-8")
        (directory / "secure.yaml").write_text("clouds: {}\n", encoding="utf-8")
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("OS_CLIENT_CONFIG_FILE", str(cwd / "clouds.yaml"))
    monkeypatch.setenv("OS_CLIENT_SECURE_FILE", str(cwd / "secure.yaml"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(cwd / "xdg"))
    monkeypatch.setenv("OS_CLOUD", "admin-cloud")
    monkeypatch.setenv("OS_AUTH_URL", "https://planted.example.invalid:5000/v3")
    return cwd


# --------------------------------------------------------------------------
# pin_clouds_files
# --------------------------------------------------------------------------


def test_user_file_wins_and_planted_locations_are_ignored(
    tmp_path: Path, site: Path, planted: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = make_clouds_home(tmp_path)
    (site / "clouds.yaml").write_text(CLOUDS_YAML, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    expected = CloudsFiles(str(_user_file(home)), NO_SECURE_FILE)
    assert pin_clouds_files("lab-reader") == expected
    # Same answer with an explicit mapping holding only HOME.
    assert pin_clouds_files("lab-reader", {"HOME": str(home)}) == expected


def test_site_file_used_when_home_has_none(
    tmp_path: Path, site: Path, planted: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (site / "clouds.yaml").write_text(CLOUDS_YAML, encoding="utf-8")
    (site / "secure.yaml").write_text("clouds: {}\n", encoding="utf-8")
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    assert pin_clouds_files("lab-reader") == CloudsFiles(
        str(site / "clouds.yaml"), str(site / "secure.yaml")
    )


def test_secure_file_searched_like_clouds_file(tmp_path: Path, site: Path) -> None:
    home = make_clouds_home(tmp_path)
    (site / "secure.yaml").write_text("clouds: {}\n", encoding="utf-8")
    assert pin_clouds_files("lab-reader", {"HOME": str(home)}).secure == str(site / "secure.yaml")
    _user_file(home, "secure.yaml").write_text("clouds: {}\n", encoding="utf-8")
    assert pin_clouds_files("lab-reader", {"HOME": str(home)}).secure == str(
        _user_file(home, "secure.yaml")
    )


@pytest.mark.parametrize(
    "environ",
    [{}, {"HOME": ""}, {"HOME": "relative/LEAKMARK"}, {"HOME": "/home/LEAK\x00MARK"}],
)
def test_bad_home_fails_closed(environ: Dict[str, str], site: Path) -> None:
    (site / "clouds.yaml").write_text(CLOUDS_YAML, encoding="utf-8")
    with pytest.raises(OscError) as info:
        pin_clouds_files("lab-reader", environ)
    assert str(info.value) == ROLE_UNVERIFIED_MESSAGE


def test_no_clouds_file_fails_closed(tmp_path: Path, site: Path) -> None:
    home = tmp_path / "home-LEAKMARK"
    home.mkdir()
    with pytest.raises(OscError) as info:
        pin_clouds_files("lab-reader", {"HOME": str(home)})
    assert str(info.value) == ROLE_UNVERIFIED_MESSAGE


def _symlinked(home: Path, name: str) -> None:
    target = home / f"real-{name}"
    target.write_text(CLOUDS_YAML, encoding="utf-8")
    link = _user_file(home, name)
    if link.exists():
        link.unlink()
    os.symlink(str(target), str(link))


@pytest.mark.parametrize("name", ["clouds.yaml", "secure.yaml"])
def test_symlink_fails_closed_even_with_site_file(tmp_path: Path, site: Path, name: str) -> None:
    home = make_clouds_home(tmp_path, "home-LEAKMARK")
    _symlinked(home, name)
    (site / "clouds.yaml").write_text(CLOUDS_YAML, encoding="utf-8")
    with pytest.raises(OscError) as info:
        pin_clouds_files("lab-reader", {"HOME": str(home)})
    assert str(info.value) == ROLE_UNVERIFIED_MESSAGE
    assert "LEAKMARK" not in str(info.value)


def test_directory_or_fifo_fails_closed(tmp_path: Path, site: Path) -> None:
    home = tmp_path / "home"
    _user_file(home).mkdir(parents=True)
    with pytest.raises(OscError):
        pin_clouds_files("lab-reader", {"HOME": str(home)})
    _user_file(home).rmdir()
    os.mkfifo(str(_user_file(home)))
    with pytest.raises(OscError) as info:
        pin_clouds_files("lab-reader", {"HOME": str(home)})
    assert str(info.value) == ROLE_UNVERIFIED_MESSAGE


@pytest.mark.parametrize(
    "error", [PermissionError("/home/LEAKMARK"), OSError("LEAKMARK"), ValueError("LEAKMARK")]
)
def test_lookup_error_fails_closed(error: Exception) -> None:
    def lstat_fn(path: str) -> os.stat_result:
        raise error

    with pytest.raises(OscError) as info:
        pin_clouds_files("lab-reader", {"HOME": "/home/stack"}, lstat_fn=lstat_fn)
    assert str(info.value) == ROLE_UNVERIFIED_MESSAGE


def test_fixed_search_list(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded: List[str] = []

    def load(path: str) -> Dict[str, Any]:
        loaded.append(path)
        return {"clouds": {"lab-reader": {}}}

    monkeypatch.setattr(osc, "_require_loadable", load)
    seen: List[str] = []

    def lstat_fn(path: str) -> os.stat_result:
        seen.append(path)
        if path.endswith("clouds.yaml") and path.startswith("/etc/"):
            return os.stat_result((stat.S_IFREG | 0o600,) + (0,) * 9)
        raise FileNotFoundError(path)

    files = pin_clouds_files("lab-reader", {"HOME": "/home/stack"}, lstat_fn=lstat_fn)
    assert files == CloudsFiles("/etc/openstack/clouds.yaml", NO_SECURE_FILE)
    assert loaded == ["/etc/openstack/clouds.yaml"]
    assert seen == [
        "/home/stack/.config/openstack/clouds.yaml",
        "/etc/openstack/clouds.yaml",
        "/home/stack/.config/openstack/secure.yaml",
        "/etc/openstack/secure.yaml",
    ]


ADMIN_SECURE = "clouds:\n  lab-reader:\n    auth:\n      username: ADMIN-LEAKMARK\n"


@pytest.mark.parametrize(
    "name, content",
    [
        ("secure.yaml", "clouds: [unclosed\n"),
        ("secure.yaml", "\tclouds: {}\n"),
        ("secure.yaml", "- just\n- a list\n"),
        ("secure.yaml", ""),
        ("secure.yaml", "plain scalar\n"),
        ("clouds.yaml", "clouds: {lab-reader: [\n"),
        ("clouds.yaml", "- clouds\n"),
        ("clouds.yaml", "42\n"),
        ("clouds.yaml", b"clouds: {}\n\xff\xfe"),
    ],
)
def test_unloadable_user_file_fails_closed_even_with_site_file(
    tmp_path: Path, site: Path, name: str, content: Any
) -> None:
    """openstacksdk would skip the broken file and the child would fall
    through to the site file (here with another user); refused instead."""
    home = make_clouds_home(tmp_path, "home-LEAKMARK")
    (site / "clouds.yaml").write_text(CLOUDS_YAML, encoding="utf-8")
    (site / "secure.yaml").write_text(ADMIN_SECURE, encoding="utf-8")
    target = _user_file(home, name)
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content, encoding="utf-8")
    with pytest.raises(OscError) as info:
        pin_clouds_files("lab-reader", {"HOME": str(home)})
    assert str(info.value) == ROLE_UNVERIFIED_MESSAGE
    assert "LEAKMARK" not in str(info.value)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode 000 file")
@pytest.mark.parametrize("name", ["clouds.yaml", "secure.yaml"])
def test_unreadable_user_file_fails_closed(tmp_path: Path, site: Path, name: str) -> None:
    home = make_clouds_home(tmp_path, "home-LEAKMARK")
    (site / "clouds.yaml").write_text(CLOUDS_YAML, encoding="utf-8")
    (site / "secure.yaml").write_text(ADMIN_SECURE, encoding="utf-8")
    target = _user_file(home, name)
    target.write_text(CLOUDS_YAML, encoding="utf-8")
    target.chmod(0)
    try:
        with pytest.raises(OscError) as info:
            pin_clouds_files("lab-reader", {"HOME": str(home)})
    finally:
        target.chmod(0o600)
    assert str(info.value) == ROLE_UNVERIFIED_MESSAGE


def test_oversized_file_fails_closed(
    tmp_path: Path, site: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = make_clouds_home(tmp_path)
    monkeypatch.setattr(osc, "MAX_CLOUDS_FILE_BYTES", 16)
    with pytest.raises(OscError) as info:
        pin_clouds_files("lab-reader", {"HOME": str(home)})
    assert str(info.value) == ROLE_UNVERIFIED_MESSAGE


@pytest.mark.parametrize(
    "clouds_yaml, secure_yaml",
    [
        (CLOUDS_YAML.replace("    region_name:", "    profile: vendor-x\n    region_name:"), None),
        (CLOUDS_YAML.replace("    region_name:", "    cloud: vendor-x\n    region_name:"), None),
        (CLOUDS_YAML, "clouds:\n  lab-reader-LEAKMARK:\n    profile: vendor-x\n"),
        (CLOUDS_YAML, "clouds:\n  lab-reader-LEAKMARK:\n    cloud: vendor-x\n"),
        (CLOUDS_YAML.replace("lab-reader", "other-cloud"), None),
        ("clouds:\n  lab-reader-LEAKMARK: just-a-string\n", None),
        ("clouds: [a]\n", None),
        ("other: {}\n", None),
        (CLOUDS_YAML, "clouds:\n  lab-reader-LEAKMARK: [x]\n"),
        (CLOUDS_YAML, "clouds: [x]\n"),
    ],
)
def test_profile_or_missing_entry_runs_nothing(
    tmp_path: Path,
    site: Path,
    monkeypatch: pytest.MonkeyPatch,
    clouds_yaml: str,
    secure_yaml: Optional[str],
) -> None:
    """A vendor profile (clouds-public.yaml, which the child reads and the role
    check does not) could change the scope; a missing entry cannot be checked."""
    home = make_clouds_home(tmp_path, "home-LEAKMARK")
    _user_file(home).write_text(
        clouds_yaml.replace("lab-reader", "lab-reader-LEAKMARK"), encoding="utf-8"
    )
    if secure_yaml is not None:
        _user_file(home, "secure.yaml").write_text(secure_yaml, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    rec = Recording()
    with pytest.raises(OscError) as info:
        rec.run(Config(cloud="lab-reader-LEAKMARK", openstack_cli=BIN))
    assert str(info.value) == ROLE_UNVERIFIED_MESSAGE
    assert "LEAKMARK" not in str(info.value) and "vendor" not in str(info.value)
    assert rec.clouds == [] and rec.resolves == 0 and rec.envs == []


@pytest.mark.parametrize(
    "secure_yaml",
    ["clouds: {}\n", "other: 1\n", "clouds:\n  lab-reader:\n    auth:\n      password: x\n"],
)
def test_secure_file_without_profile_is_fine(tmp_path: Path, site: Path, secure_yaml: str) -> None:
    home = make_clouds_home(tmp_path)
    _user_file(home, "secure.yaml").write_text(secure_yaml, encoding="utf-8")
    assert pin_clouds_files("lab-reader", {"HOME": str(home)}).secure == str(
        _user_file(home, "secure.yaml")
    )


def test_valid_secure_file_is_pinned(tmp_path: Path, site: Path) -> None:
    home = make_clouds_home(tmp_path)
    _user_file(home, "secure.yaml").write_text("clouds: {}\n", encoding="utf-8")
    assert pin_clouds_files("lab-reader", {"HOME": str(home)}).secure == str(
        _user_file(home, "secure.yaml")
    )


def test_broken_secure_file_runs_nothing(
    tmp_path: Path, site: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = make_clouds_home(tmp_path)
    _user_file(home, "secure.yaml").write_text("clouds: [\n", encoding="utf-8")
    (site / "secure.yaml").write_text(ADMIN_SECURE, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    rec = Recording()
    with pytest.raises(OscError) as info:
        rec.run()
    assert str(info.value) == ROLE_UNVERIFIED_MESSAGE
    assert rec.clouds == [] and rec.resolves == 0 and rec.envs == []


# --------------------------------------------------------------------------
# run_openstack: one source of truth
# --------------------------------------------------------------------------


class Recording:
    def __init__(self) -> None:
        self.clouds: List[CloudsFiles] = []
        self.envs: List[Dict[str, str]] = []
        self.resolves = 0

    def role_check(self, cfg: Config, clouds: CloudsFiles) -> Sequence[str]:
        self.clouds.append(clouds)
        return ("reader",)

    def resolve(self, cfg: Config) -> str:
        self.resolves += 1
        return BIN

    def runner(self, argv: List[str], env: Dict[str, str]) -> RunResult:
        self.envs.append(dict(env))
        return RunResult(0, b"[]", b"")

    def run(self, cfg: Config = CLI_CFG, **kwargs: Any) -> Any:
        return run_openstack(
            cfg,
            ["server", "list"],
            runner=self.runner,
            resolve=self.resolve,
            role_check=self.role_check,
            **kwargs,
        )


def test_role_check_and_child_get_the_same_files(
    tmp_path: Path, site: Path, planted: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = make_clouds_home(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    rec = Recording()
    assert rec.run() == []
    pinned = CloudsFiles(str(_user_file(home)), NO_SECURE_FILE)
    assert rec.clouds == [pinned]
    env = rec.envs[0]
    assert env["OS_CLIENT_CONFIG_FILE"] == pinned.config
    assert env["OS_CLIENT_SECURE_FILE"] == pinned.secure
    assert env["HOME"] == str(home)
    assert env["OS_CLOUD"] == "lab-reader"
    assert sorted(k for k in env if k.startswith("OS_")) == [
        "OS_CLIENT_CONFIG_FILE",
        "OS_CLIENT_SECURE_FILE",
        "OS_CLOUD",
        "OS_REGION_NAME",
    ]
    assert "planted" not in repr(env) and "XDG_CONFIG_HOME" not in env


def test_explicit_environ_drives_pin_and_child(tmp_path: Path, site: Path) -> None:
    home = make_clouds_home(tmp_path)
    rec = Recording()
    rec.run(environ={"HOME": str(home), "OS_PASSWORD": "FakePinPw1"})
    assert rec.clouds[0].config == str(_user_file(home))
    assert rec.envs[0]["HOME"] == str(home)
    assert "FakePinPw1" not in repr(rec.envs[0])


@pytest.mark.parametrize("variant", ["no-home", "no-file", "symlink"])
def test_pin_failure_runs_nothing(
    tmp_path: Path, site: Path, monkeypatch: pytest.MonkeyPatch, variant: str
) -> None:
    home = tmp_path / "home-LEAKMARK"
    home.mkdir()
    if variant == "no-home":
        monkeypatch.delenv("HOME", raising=False)
    else:
        monkeypatch.setenv("HOME", str(home))
    if variant == "symlink":
        _user_file(home).parent.mkdir(parents=True)
        _symlinked(home, "clouds.yaml")
    rec = Recording()
    with pytest.raises(OscError) as info:
        rec.run(Config(cloud="lab-reader-LEAKMARK", openstack_cli=BIN))
    assert str(info.value) == ROLE_UNVERIFIED_MESSAGE
    assert rec.clouds == [] and rec.resolves == 0 and rec.envs == []


def test_inprocess_path_pins_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOME", raising=False)

    def pin(*args: Any, **kwargs: Any) -> CloudsFiles:
        pytest.fail("no pin on the in-process path", pytrace=False)

    monkeypatch.setattr(osc, "pin_clouds_files", pin)
    calls: List[Any] = []

    def inprocess(args: List[str], cloud: Optional[str], region: Optional[str]) -> RunResult:
        calls.append(args)
        return RunResult(0, b"[]", b"")

    rec = Recording()
    assert rec.run(Config(cloud="lab-reader"), inprocess=inprocess) == []
    assert calls == [["server", "list", "--limit", "501"]] and rec.clouds == [] and rec.envs == []


def test_child_env_without_pin_has_no_client_file() -> None:
    env = osc.child_env(CLI_CFG, environ={"OS_CLIENT_CONFIG_FILE": "/planted"})
    assert "OS_CLIENT_CONFIG_FILE" not in env and "OS_CLIENT_SECURE_FILE" not in env


# --------------------------------------------------------------------------
# openstacksdk loader precedence (installed version)
# --------------------------------------------------------------------------


def test_installed_loader_prefers_os_client_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The child's loader puts OS_CLIENT_CONFIG_FILE/OS_CLIENT_SECURE_FILE
    first, ahead of the default list (whose first entry is the cwd), and
    the devnull secure file merges nothing."""
    from openstack.config import loader

    home = make_clouds_home(tmp_path)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    (cwd / "clouds.yaml").write_text(PLANTED_CLOUDS, encoding="utf-8")
    (cwd / "secure.yaml").write_text(
        "clouds:\n  lab-reader:\n    auth:\n      password: FakePinPw2\n", encoding="utf-8"
    )
    for name in list(os.environ):
        if name.startswith("OS_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("OS_CLIENT_CONFIG_FILE", str(_user_file(home)))
    monkeypatch.setenv("OS_CLIENT_SECURE_FILE", NO_SECURE_FILE)
    monkeypatch.setenv("OS_CLOUD", "lab-reader")
    config = loader.OpenStackConfig(
        config_files=[str(cwd / "clouds.yaml")],
        secure_files=[str(cwd / "secure.yaml")],
        vendor_files=[],
    )
    assert config.config_filename == str(_user_file(home))
    lab = config.cloud_config["clouds"]["lab-reader"]
    assert lab["auth"] == {"auth_url": "https://keystone.example.invalid:5000/v3"}
    assert "envvars" not in config.cloud_config["clouds"]


# --------------------------------------------------------------------------
# pinned_connection_factory and the default role check
# --------------------------------------------------------------------------


def test_pinned_factory_reads_only_the_given_files(
    tmp_path: Path, planted: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = make_clouds_home(tmp_path)
    regions: List[Any] = []
    monkeypatch.setattr(client_module, "_guarded_connection", lambda region: regions.append(region))
    factory = pinned_connection_factory(
        Config(cloud="lab-reader", region="regionOne"), str(_user_file(home)), NO_SECURE_FILE
    )
    assert regions == []
    factory()
    region = regions[0]
    assert region.name == "lab-reader"
    assert region.config["auth"]["auth_url"] == "https://keystone.example.invalid:5000/v3"
    assert region.region_name == "regionOne"


def test_pinned_factory_unknown_cloud_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from openstack import exceptions as sdk_exc

    home = make_clouds_home(tmp_path)
    monkeypatch.setattr(client_module, "_guarded_connection", lambda region: region)
    factory = pinned_connection_factory(
        Config(cloud="admin-cloud"), str(_user_file(home)), NO_SECURE_FILE
    )
    with pytest.raises(sdk_exc.SDKException):
        factory()


def test_pinned_factory_guards_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    import openstack.connection
    from openstack.config import loader

    events: List[Tuple[str, Any]] = []

    class _Region:
        def __init__(self) -> None:
            self.session = object()

        def get_session(self) -> Any:
            return self.session

    region = _Region()

    class _Config:
        def __init__(self, **kwargs: Any) -> None:
            events.append(("config", kwargs))

        def get_one(self, **kwargs: Any) -> Any:
            events.append(("get_one", kwargs))
            return region

    class _Conn:
        def __init__(self, config: Any) -> None:
            events.append(("connection", config))
            self.session = config.get_session()

    monkeypatch.setattr(loader, "OpenStackConfig", _Config)
    monkeypatch.setattr(openstack.connection, "Connection", _Conn)
    monkeypatch.setattr(
        client_module, "install_http_guard", lambda session: events.append(("guard", session))
    )
    factory = pinned_connection_factory(
        Config(cloud="lab-reader", region="regionOne"), "/pinned/clouds.yaml", NO_SECURE_FILE
    )
    assert isinstance(factory(), _Conn)
    assert events == [
        (
            "config",
            {
                "config_files": ["/pinned/clouds.yaml"],
                "secure_files": [NO_SECURE_FILE],
                "vendor_files": [],
                "load_envvars": False,
            },
        ),
        ("get_one", {"cloud": "lab-reader", "region_name": "regionOne"}),
        ("guard", region.session),
        ("connection", region),
    ]


def test_pinned_factory_refuses_unguarded_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    import openstack.connection
    from openstack.config import loader

    class _Region:
        def get_session(self) -> Any:
            return object()

    class _Config:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def get_one(self, **kwargs: Any) -> Any:
            return _Region()

    class _Conn:
        def __init__(self, config: Any) -> None:
            self.session = object()

    monkeypatch.setattr(loader, "OpenStackConfig", _Config)
    monkeypatch.setattr(openstack.connection, "Connection", _Conn)
    monkeypatch.setattr(client_module, "install_http_guard", lambda session: None)
    factory = pinned_connection_factory(Config(cloud="lab-reader"), "/p", NO_SECURE_FILE)
    with pytest.raises(client_module.ReadOnlyViolation) as info:
        factory()
    assert str(info.value) == client_module.HTTP_GUARD_NOT_INSTALLED


class _Session:
    def __init__(self, roles: Any) -> None:
        self.auth = self
        self.roles = roles

    def get_access(self, session: Any) -> Any:
        if isinstance(self.roles, BaseException):
            raise self.roles
        return type("Access", (), {"role_names": self.roles})()


class _Connection:
    def __init__(self, roles: Any) -> None:
        self.session = _Session(roles)
        self.closed = 0

    def close(self) -> None:
        self.closed += 1


@pytest.mark.parametrize("roles", [["reader"], RuntimeError("LEAKMARK")])
def test_default_role_check_uses_pinned_files_and_closes(
    monkeypatch: pytest.MonkeyPatch, roles: Any
) -> None:
    seen: List[Any] = []
    conn = _Connection(roles)

    def factory(cfg: Config, config_file: str, secure_file: str) -> Any:
        seen.append((cfg, config_file, secure_file))
        return lambda: conn

    monkeypatch.setattr(cli, "pinned_connection_factory", factory)
    cfg = Config(cloud="lab-reader")
    clouds = CloudsFiles("/home/stack/.config/openstack/clouds.yaml", NO_SECURE_FILE)
    if isinstance(roles, BaseException):
        with pytest.raises(RuntimeError):
            cli.default_osc_role_check(cfg, clouds)
    else:
        assert cli.default_osc_role_check(cfg, clouds) == ("reader",)
    assert seen == [(cfg, clouds.config, clouds.secure)]
    assert conn.closed == 1


def test_readonly_cloud_close() -> None:
    opened: List[int] = []
    conn = _Connection(["reader"])

    def factory() -> Any:
        opened.append(1)
        return conn

    cloud = ReadOnlyCloud(factory)
    cloud.close()
    assert opened == [] and conn.closed == 0
    assert cloud.current_role_names() == ("reader",)
    cloud.close()
    cloud.close()
    assert opened == [1] and conn.closed == 1


def test_run_openstack_end_to_end_with_default_role_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, planted: Path
) -> None:
    """The real default role check gets the same file the child gets."""
    home = use_clouds_home(tmp_path, monkeypatch)
    seen: List[str] = []
    conn = _Connection(["reader"])

    def factory(cfg: Config, config_file: str, secure_file: str) -> Any:
        seen.append(config_file)
        return lambda: conn

    monkeypatch.setattr(cli, "pinned_connection_factory", factory)
    rec = Recording()
    run_openstack(
        CLI_CFG,
        ["server", "list"],
        runner=rec.runner,
        resolve=rec.resolve,
        role_check=cli.default_osc_role_check,
    )
    assert seen == [str(_user_file(home))] == [rec.envs[0]["OS_CLIENT_CONFIG_FILE"]]
    assert conn.closed == 1
