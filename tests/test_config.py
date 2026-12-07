import time
import traceback
from pathlib import Path

import pytest
import yaml

from ostack_agent import config as config_mod
from ostack_agent.config import (
    ENV_VAR,
    Config,
    ConfigError,
    Node,
    find_config,
    load_config,
    parse_config,
)

REPO = Path(__file__).resolve().parent.parent
EXAMPLE = REPO / "config.example.yaml"

GOOD = """\
platform: kolla
cloud: lab-reader
region: RegionOne
ssh_user: ostack-ro
nodes:
  - name: ctl-0
    address: 192.0.2.10
    roles: [controller, network]
  - name: cmp-0
    address: cmp-0.example.com
"""


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Empty cwd and HOME, no $OSTACK_CONFIG."""
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.chdir(work)
    return tmp_path


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# search order
# --------------------------------------------------------------------------


def test_no_file_gives_defaults(isolated):
    cfg = load_config()
    assert cfg == Config()
    assert cfg.platform == "auto"
    assert cfg.nodes == ()
    assert cfg.cloud is None and cfg.region is None and cfg.ssh_user is None


def test_explicit_path(isolated):
    p = write(isolated / "x" / "c.yaml", GOOD)
    cfg = load_config(str(p))
    assert cfg.platform == "kolla"
    assert cfg.cloud == "lab-reader"
    assert cfg.region == "RegionOne"
    assert cfg.ssh_user == "ostack-ro"
    assert cfg.nodes == (
        Node("ctl-0", "192.0.2.10", ("controller", "network")),
        Node("cmp-0", "cmp-0.example.com", ()),
    )


def test_explicit_missing_path_is_error(isolated):
    write(isolated / "work" / "config.yaml", GOOD)
    with pytest.raises(ConfigError, match="config path"):
        load_config(str(isolated / "nope.yaml"))


def test_explicit_directory_is_error(isolated):
    with pytest.raises(ConfigError):
        load_config(str(isolated))


def test_env_var(isolated, monkeypatch):
    p = write(isolated / "env.yaml", "platform: rhoso\n")
    write(isolated / "work" / "config.yaml", "platform: kolla\n")
    monkeypatch.setenv(ENV_VAR, str(p))
    assert load_config().platform == "rhoso"


def test_env_var_missing_is_error(isolated, monkeypatch):
    write(isolated / "work" / "config.yaml", "platform: kolla\n")
    monkeypatch.setenv(ENV_VAR, str(isolated / "nope.yaml"))
    with pytest.raises(ConfigError, match=ENV_VAR):
        load_config()


def test_empty_env_var_is_ignored(isolated, monkeypatch):
    monkeypatch.setenv(ENV_VAR, "")
    assert load_config() == Config()


def test_path_beats_env(isolated, monkeypatch):
    p = write(isolated / "arg.yaml", "platform: rhosp\n")
    monkeypatch.setenv(ENV_VAR, str(isolated / "nope.yaml"))
    assert load_config(str(p)).platform == "rhosp"


def test_cwd_config(isolated):
    write(isolated / "work" / "config.yaml", "platform: kolla\n")
    write(isolated / "home" / ".config" / "ostack-agent" / "config.yaml", "platform: rhoso\n")
    assert load_config().platform == "kolla"


def test_home_config(isolated):
    p = write(isolated / "home" / ".config" / "ostack-agent" / "config.yaml", "platform: rhoso\n")
    assert find_config() == str(p)
    assert load_config().platform == "rhoso"


# --------------------------------------------------------------------------
# parsing
# --------------------------------------------------------------------------


def test_empty_file_gives_defaults(isolated):
    p = write(isolated / "c.yaml", "")
    assert load_config(str(p)) == Config()


@pytest.mark.parametrize("text", ["- a\n- b\n", "just a string\n", "42\n"])
def test_root_must_be_mapping(isolated, text):
    p = write(isolated / "c.yaml", text)
    with pytest.raises(ConfigError, match="top level must be a mapping"):
        load_config(str(p))


def test_invalid_yaml_does_not_echo_content(isolated):
    p = write(isolated / "c.yaml", "platform: rhosp\nnodes: [ {name: S3cr3tValue\n")
    with pytest.raises(ConfigError, match="invalid YAML") as exc:
        load_config(str(p))
    assert "S3cr3tValue" not in str(exc.value)


@pytest.mark.parametrize(
    "value",
    ["2001-13-45", "!!int abc", "!!float abc", "1" * 5000],
)
def test_constructor_errors_become_config_error(isolated, value):
    p = write(isolated / "c.yaml", f"platform: {value}\n")
    with pytest.raises(ConfigError, match="invalid YAML") as exc:
        load_config(str(p))
    msg = str(exc.value)
    assert value not in msg
    assert value.split()[-1] not in msg
    assert "13-45" not in msg


def _assert_not_leaked(err: ConfigError, needles) -> None:
    assert err.__cause__ is None
    assert err.__suppress_context__ is True
    shown = "".join(traceback.format_exception(type(err), err, err.__traceback__))
    for needle in needles:
        assert needle not in str(err)
        assert needle not in shown


@pytest.mark.parametrize(
    "text",
    [
        "platform: !!bool SECRETVAL\n",
        "!!bool SECRETVAL: rhosp\n",
        "nodes:\n  - name: n1\n    address: 192.0.2.1\n    roles: [!!bool SECRETVAL]\n",
        "platform: !!timestamp abc\n",
        "platform: !!timestamp ''\n",
        "platform: !!int ''\n",
        "platform: !!int _\n",
        "platform: 2001-13-45\n",
        "platform: !!int abc\n",
        "platform: !!float abc\n",
        "platform: " + "1" * 5000 + "\n",
        "platform: !!python/name:os.system SECRETVAL\n",
        "platform: [unclosed SECRETVAL\n",
    ],
)
def test_any_yaml_error_is_config_error_without_leak(isolated, text):
    p = write(isolated / "c.yaml", text)
    with pytest.raises(ConfigError, match="invalid YAML") as exc:
        load_config(str(p))
    _assert_not_leaked(exc.value, ["SECRETVAL", "secretval", "13-45", "1" * 50])


def test_unsafe_yaml_tag_rejected(isolated):
    p = write(isolated / "c.yaml", "platform: !!python/object/apply:os.system ['true']\n")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(str(p))


def test_unknown_top_level_key(isolated):
    with pytest.raises(ConfigError, match="unknown key 'endpoint'"):
        parse_config({"platform": "rhosp", "endpoint": "x"})


def test_unknown_node_key(isolated):
    with pytest.raises(ConfigError, match=r"nodes\[0\].*unknown key 'port'"):
        parse_config({"nodes": [{"name": "n1", "address": "192.0.2.1", "port": 22}]})


@pytest.mark.parametrize(
    "node,msg",
    [
        ({"address": "192.0.2.1"}, "missing required key 'name'"),
        ({"name": "n1"}, "missing required key 'address'"),
        ("n1", "must be a mapping"),
        ({"name": "n1", "address": "192.0.2.1", "roles": "controller"}, "roles"),
        ({"name": "n1", "address": "192.0.2.1", "roles": ["-x"]}, r"roles\[0\]"),
    ],
)
def test_bad_node_shape(node, msg):
    with pytest.raises(ConfigError, match=msg):
        parse_config({"nodes": [node]})


def test_nodes_must_be_list():
    with pytest.raises(ConfigError, match="nodes must be a list"):
        parse_config({"nodes": {"name": "n1"}})


def test_null_values_use_defaults():
    cfg = parse_config({"platform": None, "nodes": None, "cloud": None})
    assert cfg == Config()


def test_roles_null_is_empty():
    cfg = parse_config({"nodes": [{"name": "n1", "address": "192.0.2.1", "roles": None}]})
    assert cfg.nodes[0].roles == ()


# --------------------------------------------------------------------------
# validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize("platform", ["auto", "rhosp", "rhoso", "kolla"])
def test_valid_platforms(platform):
    assert parse_config({"platform": platform}).platform == platform


@pytest.mark.parametrize("platform", ["devstack", "RHOSP", "", 17, True, ["rhosp"]])
def test_invalid_platform(platform):
    with pytest.raises(ConfigError, match="platform must be one of"):
        parse_config({"platform": platform})


BAD_NAMES = [
    "-oProxyCommand=sh",
    "-x",
    ".hidden",
    "_x",
    "a b",
    "a;b",
    "a$b",
    "a/b",
    "a@b",
    "a`b`",
    "a\nb",
    "",
    "x" * 64,
    123,
    True,
    None,
]


@pytest.mark.parametrize("name", BAD_NAMES)
def test_invalid_node_name(name):
    with pytest.raises(ConfigError, match=r"nodes\[0\]\.name"):
        parse_config({"nodes": [{"name": name, "address": "192.0.2.1"}]})


@pytest.mark.parametrize("name", [n for n in BAD_NAMES if n is not None])
def test_invalid_ssh_user(name):
    with pytest.raises(ConfigError, match="ssh_user"):
        parse_config({"ssh_user": name})


@pytest.mark.parametrize("field", ["cloud", "region"])
@pytest.mark.parametrize("value", ["-oProxyCommand=sh", "a b", "a/b", 5])
def test_invalid_cloud_and_region(field, value):
    with pytest.raises(ConfigError, match=field):
        parse_config({field: value})


@pytest.mark.parametrize("name", ["overcloud-controller-0", "a", "Node_1.lab", "x" * 63, "0node"])
def test_valid_names(name):
    cfg = parse_config({"ssh_user": name, "nodes": [{"name": name, "address": "192.0.2.1"}]})
    assert cfg.ssh_user == name
    assert cfg.nodes[0].name == name


@pytest.mark.parametrize(
    "address",
    [
        "192.0.2.10",
        "2001:db8::1",
        "::1",
        "localhost",
        "compute-0.example.com",
        "overcloud-controller-0",
        "a" * 63 + ".example.com",
    ],
)
def test_valid_addresses(address):
    cfg = parse_config({"nodes": [{"name": "n1", "address": address}]})
    assert cfg.nodes[0].address == address


@pytest.mark.parametrize(
    "address",
    [
        "-oProxyCommand=sh",
        "-host",
        "user@192.0.2.1",
        "root@host.example.com",
        "host.example.com:22",
        "192.0.2.1:22",
        "[2001:db8::1]",
        "fe80::1%eth0",
        "host name",
        " host",
        "host;id",
        "host$x",
        "host/x",
        "host_x",
        "host.",
        ".host",
        "a..b",
        "-a.example.com",
        "a-.example.com",
        "999.0.2.1",
        "192.0.2",
        "a" * 64 + ".example.com",
        "x." * 127 + "x",
        "",
        12,
        None,
        ["192.0.2.1"],
    ],
)
def test_invalid_addresses(address):
    with pytest.raises(ConfigError, match=r"nodes\[0\]\.address"):
        parse_config({"nodes": [{"name": "n1", "address": address}]})


def test_address_error_does_not_echo_value():
    with pytest.raises(ConfigError) as exc:
        parse_config({"nodes": [{"name": "n1", "address": "-oProxyCommand=evil"}]})
    assert "ProxyCommand" not in str(exc.value)


def test_duplicate_node_names():
    with pytest.raises(ConfigError, match=r"nodes\[1\]\.name: duplicate"):
        parse_config(
            {
                "nodes": [
                    {"name": "n1", "address": "192.0.2.1"},
                    {"name": "n1", "address": "192.0.2.2"},
                ]
            }
        )


# --------------------------------------------------------------------------
# no secrets in config
# --------------------------------------------------------------------------

SECRET = "Sup3rS3cretValue"  # noqa: S105 - fake value for tests


@pytest.mark.parametrize(
    "data",
    [
        {"password": SECRET},
        {"os_password": SECRET},
        {"OS_PASSWORD": SECRET},
        {"passwd": SECRET},
        {"passphrase": SECRET},
        {"secret": SECRET},
        {"application_credential_secret": SECRET},
        {"token": SECRET},
        {"auth_token": SECRET},
        {"key": SECRET},
        {"ssh_key": SECRET},
        {"private_key": SECRET},
        {"api-key": SECRET},
        {"credential": SECRET},
        {"credentials": {"user": "u", "value": SECRET}},
        {"nodes": [{"name": "n1", "address": "192.0.2.1", "password": SECRET}]},
        {"nodes": [{"name": "n1", "address": "192.0.2.1", "extra": {"token": SECRET}}]},
        {"nodes": [{"name": "n1", "address": "192.0.2.1", "roles": [{"secret": SECRET}]}]},
    ],
)
def test_secrets_rejected_without_echo(data):
    with pytest.raises(ConfigError, match="must not contain secrets") as exc:
        parse_config(data)
    msg = str(exc.value)
    assert SECRET not in msg
    assert "clouds.yaml" in msg


def test_secret_in_file_rejected_without_echo(isolated):
    p = write(isolated / "c.yaml", f"platform: rhosp\npassword: {SECRET}\n")
    with pytest.raises(ConfigError, match="must not contain secrets") as exc:
        load_config(str(p))
    assert SECRET not in str(exc.value)


@pytest.mark.parametrize(
    "key",
    [
        f"OS_PASSWORD={SECRET}",
        f"x=rabbit://u:{SECRET}@h/?password=1",
        f"token {SECRET}",
    ],
)
@pytest.mark.parametrize("where", ["top", "node", "nested"])
def test_secret_looking_key_text_never_echoed(key, where):
    if where == "top":
        data = {key: "v"}
    elif where == "node":
        data = {"nodes": [{"name": "n1", "address": "192.0.2.1", key: "v"}]}
    else:
        data = {"nodes": [{"name": "n1", "address": "192.0.2.1", "roles": [{key: "v"}]}]}
    with pytest.raises(ConfigError, match="must not contain secrets") as exc:
        parse_config(data)
    assert SECRET not in str(exc.value)


@pytest.mark.parametrize(
    "key",
    [
        f"x=rabbit://u:{SECRET}@h",
        f"connection=mysql+pymysql://nova:{SECRET}@db/nova",
        f"pw {SECRET}",
        SECRET * 3,
        "a" * 41,
    ],
)
@pytest.mark.parametrize("where", ["top", "node"])
def test_unknown_key_text_not_echoed_unless_safe(key, where):
    data = (
        {key: "v"}
        if where == "top"
        else {"nodes": [{"name": "n1", "address": "192.0.2.1", key: 1}]}
    )
    with pytest.raises(ConfigError, match="unknown key '<unprintable key>'") as exc:
        parse_config(data)
    assert SECRET not in str(exc.value)


def test_secret_under_unknown_top_level_key_not_echoed():
    # Unknown top-level keys are rejected before the deep secret scan.
    with pytest.raises(ConfigError, match="unknown key 'auth'") as exc:
        parse_config({"auth": {"password": SECRET}})
    assert SECRET not in str(exc.value)


def test_unknown_key_safe_text_is_shown():
    with pytest.raises(ConfigError, match="unknown key 'auth_url'"):
        parse_config({"auth_url": "http://192.0.2.1:5000"})


def test_unknown_non_string_key():
    with pytest.raises(ConfigError, match="unknown key '1'"):
        parse_config({1: "v"})


def test_nested_secret_path_hides_unsafe_keys():
    data = {
        "nodes": [{"name": "n1", "address": "192.0.2.1", "roles": [{f"u:{SECRET}": {"token": 1}}]}]
    }
    with pytest.raises(ConfigError, match="must not contain secrets") as exc:
        parse_config(data)
    assert SECRET not in str(exc.value)
    assert "<unprintable key>" in str(exc.value)


# --------------------------------------------------------------------------
# hostile YAML: recursion, deep nesting, alias expansion
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "nodes: &x [*x]\n",
        "a: &a [*a]\n",
        "nodes: &x {name: n1, address: 192.0.2.1, roles: *x}\n",
        "nodes:\n  - &n {name: n1, address: 192.0.2.1, roles: [*n]}\n",
    ],
)
def test_self_referencing_anchors(isolated, text):
    p = write(isolated / "c.yaml", text)
    with pytest.raises(ConfigError):
        load_config(str(p))


def test_deep_nesting_yaml(isolated):
    p = write(isolated / "c.yaml", "nodes: " + "[" * 3000 + "]" * 3000 + "\n")
    with pytest.raises(ConfigError, match="nesting too deep"):
        load_config(str(p))


def test_deep_nesting_parsed_data():
    nested: list = []
    data = {"nodes": nested}
    for _ in range(50):
        inner: list = []
        nested.append(inner)
        nested = inner
    with pytest.raises(ConfigError, match="nesting too deep"):
        parse_config(data)


BILLION_LAUGHS = (
    'a: &a ["lol","lol","lol","lol","lol","lol","lol","lol","lol"]\n'
    "b: &b [*a,*a,*a,*a,*a,*a,*a,*a,*a]\n"
    "c: &c [*b,*b,*b,*b,*b,*b,*b,*b,*b]\n"
    "d: &d [*c,*c,*c,*c,*c,*c,*c,*c,*c]\n"
    "e: &e [*d,*d,*d,*d,*d,*d,*d,*d,*d]\n"
    "f: &f [*e,*e,*e,*e,*e,*e,*e,*e,*e]\n"
    "g: &g [*f,*f,*f,*f,*f,*f,*f,*f,*f]\n"
    "h: &h [*g,*g,*g,*g,*g,*g,*g,*g,*g]\n"
    "i: &i [*h,*h,*h,*h,*h,*h,*h,*h,*h]\n"
)


@pytest.mark.parametrize(
    "text",
    [
        BILLION_LAUGHS,
        BILLION_LAUGHS.replace("i: &i", "nodes: &i"),
        BILLION_LAUGHS.replace("\n", "\n  ").replace("a: &a", "nodes:\n  - x: &a", 1),
    ],
)
def test_alias_expansion_is_fast(isolated, text):
    p = write(isolated / "c.yaml", text)
    start = time.monotonic()
    with pytest.raises(ConfigError):
        load_config(str(p))
    assert time.monotonic() - start < 1.0


# --------------------------------------------------------------------------
# get_node
# --------------------------------------------------------------------------


def test_get_node():
    cfg = parse_config({"nodes": [{"name": "n1", "address": "192.0.2.1", "roles": ["compute"]}]})
    assert cfg.get_node("n1") == Node("n1", "192.0.2.1", ("compute",))


def test_get_node_unknown():
    cfg = parse_config({"nodes": [{"name": "n1", "address": "192.0.2.1"}]})
    with pytest.raises(ConfigError, match="unknown node"):
        cfg.get_node("n2")
    with pytest.raises(ConfigError):
        Config().get_node("n1")


# --------------------------------------------------------------------------
# example file and module hygiene
# --------------------------------------------------------------------------


def test_example_config_loads(isolated):
    cfg = load_config(str(EXAMPLE))
    assert cfg.platform == "rhosp"
    assert cfg.cloud
    assert cfg.get_node("overcloud-controller-0").address == "192.0.2.10"
    for node in cfg.nodes:
        assert node.address.startswith("192.0.2.") or node.address.endswith("example.com")


def test_example_config_lists_three_controllers(isolated):
    # Every controller must be in the inventory (I-9): the example shows three.
    cfg = load_config(str(EXAMPLE))
    controllers = [n.name for n in cfg.nodes if "controller" in n.roles]
    assert len(controllers) >= 3
    for i in range(3):
        assert f"overcloud-controller-{i}" in controllers


def test_example_config_mentions_clouds_yaml_and_secrets():
    text = EXAMPLE.read_text(encoding="utf-8")
    assert "clouds.yaml" in text
    assert "SECRETS ARE NOT ALLOWED" in text


def test_uses_safe_load_only():
    source = Path(config_mod.__file__).read_text(encoding="utf-8")
    assert "yaml.safe_load(" in source
    assert "yaml.load(" not in source
    assert "yaml.unsafe_load" not in source
    assert "FullLoader" not in source


# --------------------------------------------------------------------------
# log_timezone
# --------------------------------------------------------------------------

TZ_CONFIG = """\
platform: rhosp
log_timezone: Asia/Jakarta
nodes:
  - name: ctl-0
    address: 192.0.2.10
  - name: cmp-0
    address: 192.0.2.20
    log_timezone: "-05:30"
"""


def test_log_timezone_default_utc():
    cfg = parse_config(yaml.safe_load(GOOD))
    assert cfg.log_timezone == "UTC"
    assert all(n.log_timezone is None for n in cfg.nodes)
    assert cfg.node_timezone(cfg.nodes[0]) == "UTC"
    assert Config().log_timezone == "UTC"


def test_log_timezone_top_level_and_node_override():
    cfg = parse_config(yaml.safe_load(TZ_CONFIG))
    assert cfg.log_timezone == "Asia/Jakarta"
    ctl, cmp_ = cfg.nodes
    assert ctl.log_timezone is None and cfg.node_timezone(ctl) == "Asia/Jakarta"
    assert cmp_.log_timezone == "-05:30" and cfg.node_timezone(cmp_) == "-05:30"


@pytest.mark.parametrize("value", ["UTC", "+07:00", "-00:30", "Europe/Amsterdam"])
def test_log_timezone_valid_values(value):
    cfg = parse_config({"log_timezone": value, "nodes": [_tz_node(value)]})
    assert cfg.log_timezone == value
    assert cfg.nodes[0].log_timezone == value


def _tz_node(value):
    return {"name": "n0", "address": "192.0.2.10", "log_timezone": value}


TZ_EVIL = "Evil/INPUT_zz9"


@pytest.mark.parametrize(
    "value",
    ["", "../etc", "+24:00", "+07:60", "+0700", TZ_EVIL, "A" * 65, "Asia/Jakarta;x", 7, ["UTC"]],
)
def test_log_timezone_invalid_rejected_without_echo(value):
    for data, where in (
        ({"log_timezone": value}, "log_timezone"),
        ({"nodes": [_tz_node(value)]}, "nodes[0].log_timezone"),
    ):
        with pytest.raises(ConfigError) as info:
            parse_config(data)
        message = str(info.value)
        assert where in message
        assert "INPUT" not in message and "etc" not in message and "+24" not in message


def test_log_timezone_missing_database_is_config_error(monkeypatch):
    from ostack_agent import normalize

    def missing(key):
        raise normalize.zoneinfo.ZoneInfoNotFoundError(key)

    monkeypatch.setattr(normalize.zoneinfo, "ZoneInfo", missing)
    with pytest.raises(ConfigError, match="time zone database not available"):
        parse_config({"log_timezone": "Asia/Jakarta"})


# --------------------------------------------------------------------------
# deploy_root (launcher)
# --------------------------------------------------------------------------


def test_deploy_root_default_none():
    assert parse_config(yaml.safe_load(GOOD)).deploy_root is None
    assert parse_config({"deploy_root": None}).deploy_root is None
    assert Config().deploy_root is None


def test_deploy_root_absolute_kept():
    cfg = parse_config({"deploy_root": "/opt/ostack-agent"})
    assert cfg.deploy_root == "/opt/ostack-agent"


def test_deploy_root_tilde_expanded(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    cfg = parse_config({"deploy_root": "~/ostack-agent"})
    assert cfg.deploy_root == str(tmp_path / "ostack-agent")


@pytest.mark.parametrize(
    "value",
    [
        "relative/dir-sekret",
        "",
        "/opt/a\x00sekret",
        "/opt/a\nsekret",
        "/opt/a\x1bsekret",
        "/opt/a\x7fsekret",
        "/opt/a\x85sekret",
        123,
        ["/opt/sekret"],
        {"a": "sekret"},
        True,
    ],
)
def test_deploy_root_invalid_rejected_without_echo(value):
    with pytest.raises(ConfigError) as info:
        parse_config({"deploy_root": value})
    message = str(info.value)
    assert "deploy_root" in message
    assert "sekret" not in message
    assert "123" not in message


def test_deploy_root_tilde_to_relative_rejected(monkeypatch):
    monkeypatch.setenv("HOME", "relhome-sekret")
    with pytest.raises(ConfigError) as info:
        parse_config({"deploy_root": "~/x"})
    assert "sekret" not in str(info.value)


def test_deploy_root_from_file(isolated):
    p = write(isolated / "c.yaml", "deploy_root: /srv/ostack-agent\n")
    assert load_config(str(p)).deploy_root == "/srv/ostack-agent"


def test_unknown_top_key_still_rejected_with_deploy_root():
    with pytest.raises(ConfigError, match="unknown key"):
        parse_config({"deploy_root": "/srv/x", "deploy_dir": "/srv/y"})


def test_example_mentions_deploy_root():
    text = EXAMPLE.read_text(encoding="utf-8")
    assert "# deploy_root: ~/ostack-agent" in text


# --------------------------------------------------------------------------
# openstack_cli (R3-17 part 2a)
# --------------------------------------------------------------------------


def test_openstack_cli_default_none():
    assert parse_config(yaml.safe_load(GOOD)).openstack_cli is None
    assert parse_config({"openstack_cli": None}).openstack_cli is None
    assert Config().openstack_cli is None


def test_openstack_cli_absolute_kept():
    cfg = parse_config({"openstack_cli": "/opt/osc-venv/bin/openstack"})
    assert cfg.openstack_cli == "/opt/osc-venv/bin/openstack"


def test_openstack_cli_not_treated_as_secret_key():
    assert not config_mod._SECRET_KEY_RE.search("openstack_cli")


@pytest.mark.parametrize(
    "value",
    [
        "relative/s3cr3t/openstack",
        "s3cr3t",
        "~/s3cr3t/openstack",
        "./s3cr3t",
        "",
        "/opt/s3cr3t\x00x",
        "/opt/s3cr3t\nx",
        "/opt/s3cr3t\x1bx",
        "/opt/s3cr3t\x7fx",
        "/opt/s3cr3t\x85x",
        "/" + "s3cr3t" * 1000,
        123,
        True,
        ["/opt/s3cr3t"],
        {"a": "/opt/s3cr3t"},
    ],
)
def test_openstack_cli_invalid_rejected_without_echo(value):
    with pytest.raises(ConfigError) as info:
        parse_config({"openstack_cli": value})
    message = str(info.value)
    assert "openstack_cli" in message
    assert "s3cr3t" not in message
    assert "123" not in message


def test_openstack_cli_length_cap():
    ok = "/" + "a" * (config_mod.OPENSTACK_CLI_MAX - 1)
    assert parse_config({"openstack_cli": ok}).openstack_cli == ok
    with pytest.raises(ConfigError):
        parse_config({"openstack_cli": ok + "a"})


def test_openstack_cli_from_file(isolated):
    p = write(isolated / "c.yaml", "openstack_cli: /srv/osc/bin/openstack\n")
    assert load_config(str(p)).openstack_cli == "/srv/osc/bin/openstack"
