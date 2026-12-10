import ast
import copy
import inspect
import re
import time
import unicodedata
from pathlib import Path

import pytest

from ostack_agent import redact
from ostack_agent.redact import REDACTED, redact_obj, redact_text

FIXTURES = Path(__file__).parent / "fixtures"
SID = "00000000-0000-0000-0000-000000000001"
FERNET = "gAAAAAB" + "x1Y2z3" * 20


def test_marker_is_constant():
    assert REDACTED == "***"


# --------------------------------------------------------------------------
# 1. sensitive keys in all text forms
# --------------------------------------------------------------------------

SENSITIVE_KEYS = [
    "password",
    "PASSWORD",
    "Password",
    "passwd",
    "admin_password",
    "os_password",
    "rabbit_password",
    "OS_PASSWORD",
    "secret",
    "application_credential_secret",
    "client_secret",
    "metadata_proxy_shared_secret",
    "token",
    "auth_token",
    "x-auth-token",
    "X-Subject-Token",
    "api_key",
    "private_key",
    "tls.key",
    "ssl_key",
    "spec.tls.key",
    "fernet_keys",
    "fernet_key",
    "memcache_secret_key",
    "secret_key",
    "SECRET_KEY",
    "auth_encryption_key",
    "encryption_key",
    "secret_access_key",
    "aws_secret_access_key",
    "adminPass",
    "admin_pass",
    "passphrase",
    "server_certs_key_passphrase",
    "kek",
    "barbican_kek",
]

FAKE_VALUE = "S3cr3tV4lue"


@pytest.mark.parametrize("key", SENSITIVE_KEYS)
@pytest.mark.parametrize(
    "template,expected",
    [
        ("{k}={v}", "{k}=***"),
        ("{k}: {v}", "{k}: ***"),
        ("{k} = {v}", "{k} = ***"),
        ('"{k}": "{v}"', '"{k}": "***"'),
        ("'{k}': '{v}'", "'{k}': '***'"),
        ("--{k} {v}", "--{k} ***"),
        ("--{k}={v}", "--{k}=***"),
        ("log line user=admin {k}={v} status=ok", "log line user=admin {k}=*** status=ok"),
        ('{{"{k}": "{v}", "id": 1}}', '{{"{k}": "***", "id": 1}}'),
    ],
)
def test_sensitive_key_forms(key, template, expected):
    text = template.format(k=key, v=FAKE_VALUE)
    out = redact_text(text)
    assert out == expected.format(k=key)
    assert FAKE_VALUE not in out


def test_ini_value_with_spaces_redacted_to_end_of_line():
    out = redact_text("[keystone_authtoken]\npassword = my long pass phrase\nusername = nova\n")
    assert out == "[keystone_authtoken]\npassword = ***\nusername = nova\n"


def test_yaml_block_scalar_under_sensitive_key():
    text = "data:\n  password: |\n    line-one\n    line-two\n  user: admin\n"
    out = redact_text(text)
    assert "line-one" not in out and "line-two" not in out
    assert "password: ***" in out
    assert "user: admin" in out


def test_cli_table_row():
    text = (
        "+--------+-------------+\n"
        "| Field  | Value       |\n"
        "| secret | S3cr3tV4lue |\n"
        "| name   | mycred      |\n"
    )
    out = redact_text(text)
    assert FAKE_VALUE not in out
    assert "| secret | *** |" in out
    assert "| name   | mycred      |" in out


def test_empty_value_does_not_swallow_next_line():
    assert redact_text("password=\nname=vm1") == "password=\nname=vm1"


# --------------------------------------------------------------------------
# 2. URL credentials
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("rabbit://user:pass@host:5672/", "rabbit://user:***@host:5672/"),
        (
            "connection=mysql+pymysql://nova:pass@host/nova",
            "connection=mysql+pymysql://nova:***@host/nova",
        ),
        ("rabbit://u:p1@h1,u:p2@h2/", "rabbit://u:***@h1,u:***@h2/"),
        (
            "transport_url = rabbit://guest:a@h1:5672,guest:b@h2:5672,guest:c@h3:5672/?ssl=1",
            "transport_url = rabbit://guest:***@h1:5672,guest:***@h2:5672,guest:***@h3:5672/?ssl=1",
        ),
        ("rabbit://u:p@ss@host/", "rabbit://u:***@host/"),
        ("rabbit://u:p,ss@host/", "rabbit://u:***@host/"),
        ("http://admin@host:5000/v3", "http://admin@host:5000/v3"),
        ("http://192.0.2.1:5000/v3", "http://192.0.2.1:5000/v3"),
        ("+rabbit://u:p@h/", "+rabbit://u:***@h/"),
        ("x=1amqp://u:p@h/", "x=1amqp://u:***@h/"),
        ("a+rabbit://u:p@h/", "a+rabbit://u:***@h/"),
        ("9rabbit://user:pw@host:5672/", "9rabbit://user:***@host:5672/"),
        ("url=.rabbit://user:pw@host/", "url=.rabbit://user:***@host/"),
    ],
)
def test_url_credentials(text, expected):
    assert redact_text(text) == expected


# --------------------------------------------------------------------------
# 3. HTTP headers
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("X-Auth-Token: abc123", "X-Auth-Token: ***"),
        ('-H "X-Auth-Token: {SHA256}deadbeef"', '-H "X-Auth-Token: ***"'),
        ("x-subject-token: abc123", "x-subject-token: ***"),
        ("Authorization: Bearer abc.def.ghi", "Authorization: Bearer ***"),
        ('-H "Authorization: Basic dXNlcjpwYXNz"', '-H "Authorization: Basic ***"'),
    ],
)
def test_http_headers(text, expected):
    assert redact_text(text) == expected


# --------------------------------------------------------------------------
# 4. PEM blocks
# --------------------------------------------------------------------------

PRIVATE_PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIEpAIBAAKCAQEAfakefakefake\n"
    "moreFAKEbase64data==\n"
    "-----END RSA PRIVATE KEY-----"
)
CERT_PEM = "-----BEGIN CERTIFICATE-----\nMIIDfakecert\n-----END CERTIFICATE-----"


def test_private_key_pem_redacted():
    out = redact_text("before\n" + PRIVATE_PEM + "\nafter")
    assert out == "before\n***\nafter"


def test_pkcs8_and_truncated_private_key():
    pem = "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----"
    assert redact_text(pem) == "***"
    truncated = "x\n-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\nBBBB"
    assert redact_text(truncated) == "x\n***"


def test_certificate_left_alone():
    assert redact_text(CERT_PEM) == CERT_PEM


# --------------------------------------------------------------------------
# 5. fernet tokens and route tls.key
# --------------------------------------------------------------------------


def test_fernet_token_in_text():
    out = redact_text(f"validated token {FERNET} for user")
    assert out == "validated token *** for user"


def test_route_like_object_tls_key():
    route = {
        "kind": "Route",
        "metadata": {"name": "keystone-public"},
        "spec": {
            "host": "keystone-public.apps.example.com",
            "tls": {
                "termination": "reencrypt",
                "key": PRIVATE_PEM,
                "certificate": CERT_PEM,
            },
        },
    }
    out = redact_obj(route)
    assert out["spec"]["tls"]["key"] == REDACTED
    assert out["spec"]["tls"]["certificate"] == CERT_PEM
    assert out["spec"]["tls"]["termination"] == "reencrypt"
    assert out["spec"]["host"] == "keystone-public.apps.example.com"


def test_fernet_in_obj_string():
    assert redact_obj({"msg": f"tok {FERNET}"}) == {"msg": "tok ***"}


# --------------------------------------------------------------------------
# 6. redact_obj
# --------------------------------------------------------------------------


def test_redact_obj_nested_and_non_string_values():
    data = {
        "a": [
            {"b": {"password": 12345}},
            {"client_secret": {"nested": "x"}},
            ("tuple", {"token": ["l1", "l2"]}),
        ],
        "Authorization": "Bearer abc",
        "headers": {"X-Auth-Token": None},
        "transport_url": "rabbit://u:p@h/",
        "count": 3,
        "enabled": True,
    }
    out = redact_obj(data)
    assert out["a"][0]["b"]["password"] == REDACTED
    assert out["a"][1]["client_secret"] == REDACTED
    assert isinstance(out["a"][2], tuple)
    assert out["a"][2][0] == "tuple"
    assert out["a"][2][1]["token"] == REDACTED
    assert out["Authorization"] == REDACTED
    assert out["headers"]["X-Auth-Token"] == REDACTED
    assert out["transport_url"] == "rabbit://u:***@h/"
    assert out["count"] == 3
    assert out["enabled"] is True


def test_redact_obj_does_not_mutate_input():
    data = {"x": [{"password": "p", "msg": "token=abc"}], "t": ("password=z",)}
    snapshot = copy.deepcopy(data)
    out = redact_obj(data)
    assert data == snapshot
    assert out == {"x": [{"password": "***", "msg": "token=***"}], "t": ("password=***",)}


def test_redact_obj_plain_string_and_scalars():
    assert redact_obj("password=x") == "password=***"
    assert redact_obj(None) is None
    assert redact_obj(1.5) == 1.5


def test_bare_key_without_tls_parent_is_kept():
    assert redact_obj({"key": "app", "labels": {"key": "v"}}) == {
        "key": "app",
        "labels": {"key": "v"},
    }
    assert redact_obj({"ssl": {"key": "k"}}) == {"ssl": {"key": "***"}}


# --------------------------------------------------------------------------
# 7. no false positives
# --------------------------------------------------------------------------


SERVER = {
    "id": SID,
    "name": "vm-web-1",
    "status": "ACTIVE",
    "host": "compute-0.example.com",
    "OS-EXT-SRV-ATTR:host": "compute-0.example.com",
    "request_id": "req-11111111-2222-3333-4444-555555555555",
    "key_name": "ops-keypair",
    "fingerprint": "aa:bb:cc:dd:ee:ff:00:11:22:33:44:55:66:77:88:99",
    "token_expires_at": "2026-11-28T12:00:00Z",
    "password_expires_at": None,
    "public_key": "ssh-ed25519 AAAAC3NzaFAKE ops@example",
    "addresses": {"private": [{"addr": "192.0.2.5", "port_id": SID}]},
    "secret_ref": "https://barbican.example.com/v1/secrets/" + SID,
}


def test_no_false_positive_on_server_dict():
    assert redact_obj(SERVER) == SERVER


@pytest.mark.parametrize(
    "line",
    [
        f"id={SID} name=vm-web-1 status=ACTIVE host=compute-0",
        "request_id=req-11111111-2222-3333-4444-555555555555",
        "key_name: ops-keypair",
        "fingerprint=aa:bb:cc:dd",
        "token_expires_at=2026-11-28T12:00:00Z",
        "password_expires_at: None",
        "| password_expires_at | None |",
        "| key_name | ops-keypair |",
        "2026-11-28T10:00:00Z | controller-0 | nova-api | INFO | GET /v2.1/servers 200",
        "Token validation failed for user admin",
        "nova-compute: Took 2.31 seconds to spawn the instance",
        "http://192.0.2.30:5000/v3/auth/tokens",
    ],
)
def test_no_false_positive_on_text(line):
    assert redact_text(line) == line


def test_empty_text():
    assert redact_text("") == ""


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


def test_fixture_nova_conf():
    raw = (FIXTURES / "rhosp" / "nova_conf_secrets.ini").read_text()
    out = redact_text(raw)
    for secret in (
        "FakeRabbitPass1",
        "FakeRabbitPass2",
        "FakeDbPass3",
        "Fake Pass With Spaces 4",
        "Spaces 4",
        "FakeMetadataSecret5",
    ):
        assert secret not in out
    assert "rabbit://guest:***@controller-0.internalapi.example.com:5672," in out
    assert "guest:***@controller-1.internalapi.example.com:5672/?ssl=0" in out
    assert "mysql+pymysql://nova_api:***@192.0.2.20/nova_api" in out
    assert "password = ***\n" in out
    assert "username=nova" in out
    assert "host=compute-0.example.com" in out
    assert "metadata_proxy_shared_secret=***" in out


def test_fixture_keystoneauth_log():
    raw = (FIXTURES / "rhosp" / "keystoneauth_debug.log").read_text()
    out = redact_text(raw)
    assert "FakeTokenValue6" not in out
    assert "gAAAAAB" not in out
    assert '-H "X-Auth-Token: ***"' in out
    assert "X-Subject-Token: ***" in out
    assert "req-11111111-2222-3333-4444-555555555555" in out
    assert raw.splitlines()[2] == out.splitlines()[2]


# --------------------------------------------------------------------------
# 8. idempotence
# --------------------------------------------------------------------------

IDEMPOTENCE_SAMPLES = [
    "password=abc token: def --os-password ghi",
    "rabbit://u:p1@h1,u:p2@h2/",
    "Authorization: Bearer abc",
    '-H "X-Auth-Token: {SHA256}abc"',
    PRIVATE_PEM,
    "a:\n  password: |\n    x\n    y\nb: 1\n",
    "| secret | abc |",
    f"tok {FERNET}",
    '{"password": "a b", "client_secret": "c"}',
    "password = multi word value",
]


@pytest.mark.parametrize("text", IDEMPOTENCE_SAMPLES)
def test_idempotent(text):
    once = redact_text(text)
    assert redact_text(once) == once


def test_idempotent_on_fixtures():
    for path in sorted(FIXTURES.rglob("*")):
        if path.is_file():
            once = redact_text(path.read_text())
            assert redact_text(once) == once, path


# --------------------------------------------------------------------------
# 9. module hygiene
# --------------------------------------------------------------------------


def test_module_has_no_exec_eval_or_subprocess():
    tree = ast.parse(inspect.getsource(redact))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
            if isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module.split(".")[0])
    assert not names & {"eval", "exec", "subprocess", "os", "system", "Popen"}


def test_regexes_compiled_at_module_level():
    compiled = [v for k, v in vars(redact).items() if k.endswith("_RE")]
    assert compiled
    assert all(isinstance(v, re.Pattern) for v in compiled)


# --------------------------------------------------------------------------
# fix round 1: *_key secrets, k8s env pairs, adminPass, sets, bytes
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    ["memcache_secret_key", "secret_key", "auth_encryption_key", "secret_access_key", "adminPass"],
)
def test_key_style_secrets_in_obj(key):
    assert redact_obj({key: "v", "nested": {key: 1}}) == {key: "***", "nested": {key: "***"}}


@pytest.mark.parametrize("key", ["key_name", "public_key", "fingerprint", "access_key", "keys"])
def test_non_secret_key_names_kept(key):
    assert redact_obj({key: "v"}) == {key: "v"}
    assert redact_text(f"{key}=v") == f"{key}=v"


def test_ini_memcache_secret_key():
    text = (
        "[keystone_authtoken]\n"
        "memcache_secret_key = abcDEF123\n"
        "memcache_security_strategy = ENCRYPT\n"
    )
    out = redact_text(text)
    assert "abcDEF123" not in out
    assert "memcache_secret_key = ***" in out
    assert "memcache_security_strategy = ENCRYPT" in out


def test_k8s_env_yaml_text():
    text = (
        "env:\n"
        "- name: OS_PASSWORD\n"
        "  value: hunter2\n"
        "- name: OS_USERNAME\n"
        "  value: admin\n"
        "  - name: 'DB_PASSWORD'\n"
        '    value: "two words"\n'
        "- name: OS_TOKEN\n"
        "  valueFrom:\n"
        "    secretKeyRef: {name: osp-secret}\n"
    )
    out = redact_text(text)
    assert "hunter2" not in out and "two words" not in out
    assert "- name: OS_PASSWORD\n  value: ***\n" in out
    assert "  value: admin\n" in out
    assert "    value: ***\n" in out
    assert "valueFrom:" in out
    assert redact_text(out) == out


def test_k8s_env_json_text():
    text = '[{"name": "DB_PASSWORD", "value": "hunter2"}, {"name": "HOST", "value": "db"}]'
    out = redact_text(text)
    assert out == '[{"name": "DB_PASSWORD", "value": "***"}, {"name": "HOST", "value": "db"}]'


def test_k8s_env_obj():
    env = [
        {"name": "DB_PASSWORD", "value": "x"},
        {"name": "OS_AUTH_URL", "value": "http://192.0.2.1:5000"},
        {"name": "OS_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "osp-secret"}}},
    ]
    out = redact_obj(env)
    assert out[0] == {"name": "DB_PASSWORD", "value": "***"}
    assert out[1] == env[1]
    assert out[2] == env[2]


def test_redact_obj_sets():
    data = {"s": {"password=a", "ok"}, "f": frozenset({"token=b"})}
    out = redact_obj(data)
    assert out["s"] == {"password=***", "ok"}
    assert isinstance(out["f"], frozenset)
    assert out["f"] == frozenset({"token=***"})


def test_redact_obj_bytes():
    out = redact_obj(
        {"raw": b"log password=hunter2 ok", "bin": bytearray(b"token=x"), "p": b"plain"}
    )
    assert out["raw"] == b"log password=*** ok"
    assert isinstance(out["bin"], bytearray) and out["bin"] == bytearray(b"token=***")
    assert out["p"] == b"plain"
    bad = redact_obj(b"\xff\xfepassword=hunter2")
    assert isinstance(bad, bytes)
    assert b"hunter2" not in bad


# --------------------------------------------------------------------------
# fix round 2: passphrase, kek, ReDoS, ceph keys
# --------------------------------------------------------------------------

# cephx key shape: 28 bytes base64 -> "AQ" + 36 chars + "==" (fake value).
FAKE_CEPH_KEY = "AQ" + "FakeCephKeyValue0123456789abcdefghij" + "=="


def test_ini_passphrase():
    text = "[certificates]\nserver_certs_key_passphrase = abc\n"
    assert redact_text(text) == "[certificates]\nserver_certs_key_passphrase = ***\n"


def test_kek_whole_name():
    b64 = "c2l4dGVlbl9ieXRlX2tleV9mYWtlZmFrZWZha2U="
    assert redact_text(f"kek = '{b64}'") == "kek = ***"
    assert redact_text(f"log kek='{b64}' x") == "log kek='***' x"
    assert redact_obj({"kek": b64}) == {"kek": "***"}


@pytest.mark.parametrize("name", ["kek_id", "kek_label", "keks_dir", "kekx"])
def test_kek_like_names_not_redacted(name):
    assert redact_text(f"{name} = v1") == f"{name} = v1"
    assert redact_obj({name: "v1"}) == {name: "v1"}


def test_ceph_keyring_key():
    assert len(FAKE_CEPH_KEY) == 40
    text = f'[client.openstack]\n\tkey = {FAKE_CEPH_KEY}\n\tcaps mon = "profile rbd"\n'
    out = redact_text(text)
    assert FAKE_CEPH_KEY not in out
    assert "\tkey = ***\n" in out
    assert 'caps mon = "profile rbd"' in out
    assert redact_obj({"key": FAKE_CEPH_KEY}) == {"key": "***"}
    assert redact_text("key = AQshort==") == "key = AQshort=="


@pytest.mark.parametrize(
    "text",
    [
        "x " + "-".join(["ab"] * 30000),
        "x " + "-".join(["password"] * 30000),
        "_".join(["ab"] * 30000) + "=1",
        "| ab " * 20000,
        "a://" * 20000,
        "a://" + "b:" * 30000,
        "+" * 30000 + "://",
        "1-" * 30000 + "://",
        "+1" * 30000,
        "a" * 100000 + "password",
        "a" * 100000 + "password=",
        "--" + "a" * 100000 + "token",
        "é" * 100000 + "password=",
        "x " + "-".join(["é"] * 50000),
    ],
)
def test_no_catastrophic_backtracking(text):
    start = time.monotonic()
    redact_text(text)
    assert time.monotonic() - start < 1.0


# --------------------------------------------------------------------------
# mask_text: length-preserving redaction used by normalize
# --------------------------------------------------------------------------

MASK_SAMPLES = [
    "password=hunter2 next",
    "os_password: 'quoted value' x",
    '{"token": "abc", "name": "OS_PASSWORD", "value": "v"}',
    "Authorization: Bearer abc.def",
    "Proxy-Authorization: Basic Zm9vOmJhcg==",
    "X-Auth-Token: gAAAAAtoken",
    "transport_url=rabbit://u1:p1@h1:5672,u2:p2@h2:5672/",
    "--os-password secret1 --other x",
    "keystone gAAAAA" + "A" * 50 + " end",
    "key = AQ" + "B" * 36 + "== end",
    "| password | value |",
    "plain text without secrets a*b",
    "-object secret,id=s0,data=RkFLRQ==,keyid=masterKey0,iv=SVY=,format=base64 x",
    '{"execute":"object-add","arguments":{"qom-type":"secret","id":"s0","data":"RkFLRQ=="}}',
    "file=rbd:vms/d:id=openstack:key=FAKE-k:mon_host=192.0.2.1\\:6789,format=raw",
    "iscsi://chap%FAKE-pw@198.51.100.5/iqn.2010-10.org.openstack:v/0",
]


@pytest.mark.parametrize("text", MASK_SAMPLES)
def test_mask_text_preserves_length_and_matches_redact_text(text):
    masked = redact.mask_text(text)
    assert len(masked) == len(text)
    for before, after in zip(text, masked):
        assert after == before or after == redact.MASK_CHAR
    assert re.sub(r"\*+", REDACTED, masked) == re.sub(r"\*+", REDACTED, redact_text(text))


def test_mask_text_multiline_keeps_newlines():
    text = "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\nok\npassword: |\n  s1\n"
    masked = redact.mask_text(text)
    assert len(masked) == len(text)
    assert masked.count("\n") == text.count("\n")
    assert "abc" not in masked and "s1" not in masked and "ok" in masked


def test_mask_text_empty():
    assert redact.mask_text("") == ""


# --------------------------------------------------------------------------
# keys glued to an alphanumeric prefix (no separator)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("7password=zz9q", "7password=***"),
        ("apassword=zz9q", "apassword=***"),
        ("dbpassword: zz9q", "dbpassword: ***"),
        ("xtoken=zz9q", "xtoken=***"),
        ("myapi_key=zz9q", "myapi_key=***"),
        ("--xpassword zz9q", "--xpassword ***"),
        ("Apassword = zz9q", "Apassword = ***"),
        ("log a=1 dbpassword=zz9q b=2", "log a=1 dbpassword=*** b=2"),
        ('{"dbpassword": "zz9q"}', '{"dbpassword": "***"}'),
        ("| dbpassword | zz9q |", "| dbpassword | *** |"),
        ("x --xpassword=zz9q y", "x --xpassword=*** y"),
        ("épassword=zz9q", "épassword=***"),
        ("ßtoken=zz9q", "ßtoken=***"),
        ("x_épassword=zz9q", "x_épassword=***"),
        ("log a=1 ßtoken: zz9q b", "log a=1 ßtoken: *** b"),
        ("--épassword zz9q", "--épassword ***"),
        ("Épassword = zz9q", "Épassword = ***"),
    ],
)
def test_alphanumeric_prefixed_key_is_redacted(text, expected):
    assert redact_text(text) == expected
    masked = redact.mask_text(text)
    assert len(masked) == len(text)
    assert "zz9q" not in masked
    assert re.sub(r"\*+", REDACTED, masked) == re.sub(r"\*+", REDACTED, expected)


@pytest.mark.parametrize(
    "text",
    [
        "password_expires_at=2026",
        "token_expires_at: 2026",
        "key_name=ops",
        "public_key=ssh-ed25519",
        "dbpassword_expires_at=2026",
        "xtokens_dir=/tmp",
        "kekx = v1",
        "épassword_expires_at=2026",
        "ßkey_name=ops",
    ],
)
def test_alphanumeric_prefix_negatives_kept(text):
    assert redact_text(text) == text
    assert redact.mask_text(text) == text


# --------------------------------------------------------------------------
# redact_obj: dict keys glued to any prefix (no separator)
# --------------------------------------------------------------------------

GLUED_SENSITIVE_KEYS = [
    "NovaPassword",
    "DbRootPassword",
    "MetadataSecret",
    "HeatAuthEncryptionKey",
    "dbpassword",
    "RabbitPasswd",
    "KeystoneFernetKeys",
    "CephClientSecretKey",
    "AdminToken",
    "BarbicanSimpleCryptoKek",
    "xpassphrase",
    "épassword",
    "db_password",
    "os-password",
    "foo.secret",
    "api_key",
    "adminPass",
    # prefixes with ':' and '/' (API extensions, Kubernetes annotations)
    "OS-EXT:password",
    "example.com/password",
    "nova:DbPassword",
    # authorization suffix (object path only)
    "XAuthorization",
    "proxy-authorization",
    "Proxy_Authorization",
    "Authorization",
]


@pytest.mark.parametrize("key", GLUED_SENSITIVE_KEYS)
@pytest.mark.parametrize("value", ["s3cr3t", 12345, ["a", "b"], {"nested": "x"}, None, True])
def test_glued_prefix_dict_key_redacted(key, value):
    data = {key: value, "outer": [{key: value}]}
    assert redact_obj(data) == {key: REDACTED, "outer": [{key: REDACTED}]}


@pytest.mark.parametrize("key", ["novapassword", "NOVAPASSWORD", "NovaPassword "])
def test_glued_prefix_dict_key_case_and_trailing_space(key):
    assert redact_obj({key: "v"}) == {key: REDACTED}


def test_tls_ssl_parent_key_still_redacted():
    assert redact_obj({"tls": {"key": "k"}, "SSL": {"key": "k"}, "x": {"key": "k"}}) == {
        "tls": {"key": REDACTED},
        "SSL": {"key": REDACTED},
        "x": {"key": "k"},
    }


GLUED_NEGATIVE_KEYS = [
    "password_expires_at",
    "token_expires_at",
    "key_name",
    "public_key",
    "publickey",
    "encryption_key_id",
    "secret_ref",
    "kekx",
    "keypair",
    "tokens_issued_count",
    "id",
    "name",
    "host",
    "status",
    "user_id",
    "project_id",
    "authorization_url",
    "secretKeyRef",
]


@pytest.mark.parametrize("key", GLUED_NEGATIVE_KEYS)
def test_glued_prefix_negatives_kept(key):
    data = {key: "plain-value", "n": {key: 7}}
    assert redact_obj(data) == data


def _api_field_names():
    """Every string held by a module-level container in the api/ modules.

    Not tied to constant naming conventions: every tuple/list/set/frozenset
    of strings and every dict (keys, string values and tuples of strings)
    defined at module level counts, plus module-level strings whose name
    marks them as a field. Over-collecting is harmless (more names checked).
    """
    import importlib
    import pkgutil

    from ostack_agent import api

    names = set()
    for info in pkgutil.iter_modules(api.__path__):
        module = importlib.import_module(f"ostack_agent.api.{info.name}")
        for attr, value in vars(module).items():
            if attr.startswith("__"):
                continue
            if isinstance(value, str):
                if attr.endswith(("COLUMNS", "FIELDS", "FIELD", "_KEYS", "_SOURCES")):
                    names.add(value)
            elif isinstance(value, (tuple, list, frozenset, set)):
                names.update(v for v in value if isinstance(v, str))
            elif isinstance(value, dict):
                for k, v in value.items():
                    if isinstance(k, str):
                        names.add(k)
                    if isinstance(v, str):
                        names.add(v)
                    elif isinstance(v, (tuple, list)):
                        names.update(x for x in v if isinstance(x, str))
    return names


# Field names in api/ that are deliberately treated as sensitive (none today).
INTENTIONALLY_SENSITIVE_API_FIELDS = frozenset()


def test_no_api_field_name_is_sensitive():
    names = _api_field_names()
    assert len(names) > 40  # sanity: the scan really found the field lists
    sensitive = {n for n in names if redact._is_sensitive_key(n, None)}
    assert sensitive == INTENTIONALLY_SENSITIVE_API_FIELDS


def test_k8s_env_obj_glued_names():
    env = [
        {"name": "NovaPassword", "value": "x"},
        {"name": "DB_ROOT_PASSWORD", "value": "x"},
        {"name": "DB_HOST", "value": "db"},
    ]
    assert redact_obj(env) == [
        {"name": "NovaPassword", "value": REDACTED},
        {"name": "DB_ROOT_PASSWORD", "value": REDACTED},
        {"name": "DB_HOST", "value": "db"},
    ]


def test_non_string_keys_untouched_and_input_not_mutated():
    data = {1: "password=x", (1, 2): {"NovaPassword": "p"}, None: [{"AdminToken": 1}], 2.5: "ok"}
    snapshot = copy.deepcopy(data)
    out = redact_obj(data)
    assert data == snapshot
    assert out == {
        1: "password=***",
        (1, 2): {"NovaPassword": REDACTED},
        None: [{"AdminToken": REDACTED}],
        2.5: "ok",
    }


# --------------------------------------------------------------------------
# intentional exceptions: allowlisted boolean flags
# --------------------------------------------------------------------------


def test_non_sensitive_flag_allowlist_is_pinned():
    assert redact.NON_SENSITIVE_FLAG_KEYS == frozenset(
        {"automountserviceaccounttoken", "lock_password"}
    )
    # Every allowlisted name really would be sensitive without the allowlist.
    for name in redact.NON_SENSITIVE_FLAG_KEYS:
        assert redact._is_sensitive_key(name, None)


@pytest.mark.parametrize(
    "key", ["automountServiceAccountToken", "lock_password", "lock-password", "LOCK_PASSWORD"]
)
@pytest.mark.parametrize("value", [True, False, None])
def test_allowlisted_flag_with_bool_value_kept(key, value):
    assert redact_obj({key: value}) == {key: value}


@pytest.mark.parametrize("key", ["automountServiceAccountToken", "lock_password"])
@pytest.mark.parametrize("value", ["hunter2", 1, ["x"], {"a": "b"}])
def test_allowlisted_flag_with_other_value_redacted(key, value):
    assert redact_obj({key: value}) == {key: REDACTED}


@pytest.mark.parametrize("key", ["xlock_password", "nova_lock_password", "OS-EXT:lock_password"])
def test_allowlist_is_exact_match(key):
    assert redact_obj({key: True}) == {key: REDACTED}


def test_allowlist_does_not_apply_to_env_pairs():
    env = {"name": "lock_password", "value": "x"}
    assert redact_obj(env) == {"name": "lock_password", "value": REDACTED}


# --------------------------------------------------------------------------
# linear time on huge keys
# --------------------------------------------------------------------------


def test_is_sensitive_key_linear_on_huge_keys():
    keys = [
        "a" * 100000,
        "_" * 100000 + "x",
        "pass" * 25000,
        "passwor" * 14285,
        "secret_" * 14285,
        "authorizatio" * 8333,
        "é" * 100000,
        ":/" * 50000,
        "a" * 100000 + "password",
    ]
    start = time.perf_counter()
    results = [redact._is_sensitive_key(k, None) for k in keys]
    redact_obj({k: "v" for k in keys})
    elapsed = time.perf_counter() - start
    assert results == [False] * 8 + [True]
    assert elapsed < 1.0


# --------------------------------------------------------------------------
# key-name normalization (invisible/control chars) + credential(s)/cookie
# --------------------------------------------------------------------------

INVISIBLE_KEYS = [
    "os-password\u200b",
    "password\x00",
    "pass\u200bword",
    "pass\u00adword",
    "\ufeffpassword",
    "pass\u034fword",
    "pass word",
    "pass\u3164word",
    "pas\u0301sword",
    "PASSWORD\u200d",
    "token\t",
    "Nova\u2060Password",
    "pass\u115fword",
    "pass\u1160word",
    "pass\uffa0word",
    "pass\u17b4word",
    "pass\u17b5word",
    "pass\u3000word",
    "pass\u2028word",
    "pass\u2029word",
    "pass\u20ddword",  # Me (enclosing mark)
    "pass\ud800word",  # Cs (lone surrogate)
    "pass\u2800word",  # Braille blank (So)
]


@pytest.mark.parametrize("key", INVISIBLE_KEYS)
def test_invisible_chars_in_key_redacted(key):
    out = redact_obj({key: "s3cret", "other": "visible"})
    assert out == {key: REDACTED, "other": "visible"}
    assert key in out  # original key name kept as is


def test_invisible_chars_in_env_pair_name_redacted():
    env = {"name": "pass\u200bword", "value": "x"}
    assert redact_obj(env) == {"name": "pass\u200bword", "value": REDACTED}


def test_norm_key_helper():
    assert redact._norm_key("\ufeffPass\u200b W\u0301ord\x00\u3164") == "password"
    assert redact._norm_key("OS-Password") == "os-password"  # '-' kept here


def test_norm_key_used_by_tls_parent():
    assert redact_obj({"tls\u200b": {"key": "k"}}) == {"tls\u200b": {"key": REDACTED}}
    assert redact_obj({"SSL ": {"KEY\u200b": "k"}}) == {"SSL ": {"KEY\u200b": REDACTED}}
    assert redact_obj({"other": {"key": "k"}}) == {"other": {"key": "k"}}


def test_exempt_flag_normalized_but_not_a_bypass():
    assert redact_obj({"lock_password\u200b": True}) == {"lock_password\u200b": True}
    assert redact_obj({"lock_password\u200b": "x"}) == {"lock_password\u200b": REDACTED}
    assert redact_obj({"lock\u200b_password": "x"}) == {"lock\u200b_password": REDACTED}
    assert redact_obj({"lock\u200b_password": None}) == {"lock\u200b_password": None}


@pytest.mark.parametrize("key", [" lock_password", "lock_password ", " lock-password\t"])
def test_exempt_flag_and_sensitive_key_agree_on_surrounding_space(key):
    assert redact._is_sensitive_key(key, None)
    assert redact._is_exempt_flag(key, False)
    assert redact_obj({key: False}) == {key: False}
    assert redact_obj({key: "x"}) == {key: REDACTED}


@pytest.mark.parametrize(
    "key",
    [
        "credential",
        "Credentials",
        "os_credential",
        "Set-Cookie",
        "cookie",
        "sessionCookie",
        "cookies",
        "Cookies",
    ],
)
def test_credential_and_cookie_keys_redacted(key):
    assert redact_obj({key: "v"}) == {key: REDACTED}


@pytest.mark.parametrize(
    "key",
    [
        "credential_id",
        "credentials_type",
        "cookie_name",
        "password_expires_at",
        "key_name",
        "public_key",
        "credential_count",
    ],
)
def test_credential_and_cookie_negatives_visible(key):
    assert redact_obj({key: "v"}) == {key: "v"}


def test_credential_and_cookie_object_path_only():
    # the text path is unchanged: these words alone are not a key core there
    assert redact_text("cookie=abc credential=def") == "cookie=abc credential=def"


def test_norm_key_linear_on_huge_invisible_key():
    key = "\u200b\x00\u3164 \u034f" * 20000 + "password"
    assert len(key) == 100008
    start = time.perf_counter()
    assert redact._is_sensitive_key(key, None)
    assert redact_obj({key: "x"}) == {key: REDACTED}
    assert time.perf_counter() - start < 1.0


FUZZ_BASE_KEYS = ["password", "token", "secret", "api_key", "NovaPassword", "authorization"]
FUZZ_CHARS = [
    "\x00",
    "\x0b",
    "\u200b",
    "\u00ad",
    "\ufeff",
    "\u034f",
    "\u3164",
    "\u2060",
    " ",
    "\xa0",
    "\ud800",
    "\u2800",
]


@pytest.mark.parametrize("base", FUZZ_BASE_KEYS)
def test_fuzz_invisible_char_insertion_always_redacted(base):
    for ch in FUZZ_CHARS:
        for pos in range(len(base) + 1):
            key = base[:pos] + ch + base[pos:]
            assert redact_obj({key: "x"}) == {key: REDACTED}, repr(key)


# --------------------------------------------------------------------------
# key-name NFKD normalization (fullwidth / compatibility / accented letters)
# --------------------------------------------------------------------------


def _fullwidth(text):
    """ASCII letters/digits/punctuation to their fullwidth forms (U+FF01..)."""
    return "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in text)


def _math_bold(text):
    """ASCII letters to MATHEMATICAL BOLD letters (U+1D400..); others kept."""
    out = []
    for c in text:
        if "a" <= c <= "z":
            out.append(chr(0x1D41A + ord(c) - ord("a")))
        elif "A" <= c <= "Z":
            out.append(chr(0x1D400 + ord(c) - ord("A")))
        else:
            out.append(c)
    return "".join(out)


NFKC_KEYS = [
    "ｐａｓｓｗｏｒｄ",  # ｐａｓｓｗｏｒｄ
    "ＴＯＫＥＮ",  # ＴＯＫＥＮ
    "Ｎｏｖａ　Ｐａｓｓｗｏｒｄ",
    "os_ｓｅｃｒｅｔ",  # os_ｓｅｃｒｅｔ
    "\U0001d429\U0001d41a\U0001d42c\U0001d42c\U0001d430\U0001d428\U0001d42b\U0001d41d",
    "ⓟⓐⓢⓢⓦⓞⓡⓓ",  # circled ⓟⓐⓢⓢⓦⓞⓡⓓ
    "ᵗᵒᵏᵉⁿ",  # superscript ᵗᵒᵏᵉⁿ
    "ſecret",  # long s
    "db‐paſſword",
    _fullwidth("AUTHORIZATION"),
    _fullwidth("cookie"),
    _fullwidth("credentials"),
    "ｐａｓｓ​ｗｏｒｄ",  # fullwidth + ZWSP
    _fullwidth("api_key"),  # fullwidth low line U+FF3F
    "ﷺ" * 3 + _fullwidth("password"),  # expands to spaces under NFKD
    "toke\u0144",  # precomposed n-acute
    "secr\u00e9t",  # precomposed e-acute
    "PA\u015aSWORD",  # precomposed S-acute
    "Nova_p\u00e2ssw\u00f6rd",
    "\u0101pi_k\u0113y",  # macrons
    "\u1e6d\u00f6\u1e31\u00ea\u00f1",  # t-dot-below, o-diaeresis, k-acute, e-circumflex, n-tilde
    "\uff54\uff4f\uff4b\uff45\u0144",  # fullwidth + precomposed
]


@pytest.mark.parametrize("key", NFKC_KEYS)
def test_nfkc_key_redacted(key):
    out = redact_obj({key: "s3cret", "other": "visible"})
    assert out == {key: REDACTED, "other": "visible"}
    assert list(out) == [key, "other"]  # original key names kept, not normalized


def test_nfkc_env_pair_name_redacted():
    env = {"name": _fullwidth("DB_PASSWORD"), "value": "x"}
    assert redact_obj(env) == {"name": _fullwidth("DB_PASSWORD"), "value": REDACTED}


def test_nfkc_tls_parent():
    tls = _fullwidth("tls")
    assert redact_obj({tls: {_fullwidth("key"): "x"}}) == {tls: {_fullwidth("key"): REDACTED}}
    assert redact_obj({_fullwidth("SSL"): {"key": "x"}}) == {_fullwidth("SSL"): {"key": REDACTED}}
    assert redact_obj({_fullwidth("other"): {"key": "x"}}) == {_fullwidth("other"): {"key": "x"}}


def test_nfkc_exempt_flag_consistent_with_ascii():
    key = _fullwidth("automountServiceAccountToken")
    assert redact_obj({key: True}) == {key: True}
    assert redact_obj({key: None}) == {key: None}
    assert redact_obj({key: "x"}) == {key: REDACTED}
    lock = _fullwidth("lock-password")
    assert redact_obj({lock: False}) == {lock: False}
    assert redact_obj({lock: "x"}) == {lock: REDACTED}


@pytest.mark.parametrize(
    "key",
    [
        "password_expires_at",
        "key_name",
        "public_key",
        "credential_id",
        "cookie_name",
        _fullwidth("password_expires_at"),
        _fullwidth("key_name"),
        _fullwidth("public_key"),
        _fullwidth("credential_id"),
        _math_bold("cookie") + "_name",
        "p\u00e2ssword_expires_at",
        "k\u00e9y_name",
        "t\u00f6ken_type",
    ],
)
def test_nfkc_negatives_visible(key):
    assert redact_obj({key: "v"}) == {key: "v"}


def test_norm_key_nfkc_helper_is_stable():
    samples = [
        _fullwidth("Nova Password"),
        "ſecret",
        "ﷺ​x",
        "ẞ",  # capital sharp s: casefold -> 'ss'
        "İstanbul",  # dotted capital I: casefold adds U+0307 (Mn)
        "Ω",  # ohm sign
        "½㎡",  # ½ ㎡
    ]
    for key in samples:
        normed = redact._norm_key(key)
        assert redact._norm_key(normed) == normed, repr(key)
    assert redact._norm_key(_fullwidth("Nova Password")) == "novapassword"
    assert redact._norm_key("İ") == "i"
    assert redact._norm_key("secr\u00e9t") == redact._norm_key("secre\u0301t") == "secret"
    assert redact._norm_key("\uac00") == "\u1100\u1161"  # Hangul: jamo kept, stable


@pytest.mark.parametrize("base", ["password", "token", "secret", "api_key", "credential"])
def test_fuzz_precomposed_accents_always_redacted(base):
    accents = ["\u0301", "\u0300", "\u0302", "\u0308", "\u0303", "\u0304", "\u0327"]
    composed_seen = 0
    for pos, ch in enumerate(base):
        for mark in accents:
            composed = unicodedata.normalize("NFC", ch + mark)
            composed_seen += len(composed) == 1
            key = base[:pos] + composed + base[pos + 1 :]
            assert redact_obj({key: "x"}) == {key: REDACTED}, repr(key)
    assert composed_seen >= len(base)  # really exercises precomposed letters


FUZZ_NFKC_BASES = ["password", "token", "secret", "api_key", "authorization", "credential"]


@pytest.mark.parametrize("base", FUZZ_NFKC_BASES)
def test_fuzz_fullwidth_and_math_letters_always_redacted(base):
    variants = [_fullwidth(base), _fullwidth(base.upper()), _math_bold(base)]
    for pos in range(len(base)):
        variants.append(base[:pos] + _fullwidth(base[pos]) + base[pos + 1 :])
        variants.append(_fullwidth(base[:pos]) + base[pos] + _fullwidth(base[pos + 1 :]))
        variants.append(base[:pos] + _math_bold(base[pos]) + base[pos + 1 :])
    for key in variants:
        assert redact_obj({key: "x"}) == {key: REDACTED}, repr(key)


def test_nfkc_linear_on_huge_keys():
    keys = [
        "ａ" * 100000,
        "ﷺ" * 100000,
        "ﷺ" * 100000 + _fullwidth("password"),
        _fullwidth("pass") * 25000,
    ]
    results = []
    for key in keys:  # one sensitivity check per key in < 1 s (best of 3: load-tolerant)
        best = float("inf")
        for _ in range(3):
            start = time.perf_counter()
            result = redact._is_sensitive_key(key, None)
            best = min(best, time.perf_counter() - start)
        results.append(result)
        assert best < 1.0, len(key)
    assert results == [False, False, True, False]
    assert redact_obj({keys[2]: "v"}) == {keys[2]: REDACTED}


def test_nfkc_does_not_touch_text_path():
    text = _fullwidth("password") + "=abc"
    assert redact_text(text) == text


def test_key_end_regex_is_bounded_for_suffix_window():
    # _is_sensitive_key only searches the last _KEY_END_WINDOW chars; this is
    # only equivalent while every alternative has a short, bounded length.
    pattern = redact._KEY_END_RE.pattern
    assert not re.search(r"[*+{]", pattern)
    longest = len("secret_access_key")
    assert redact._KEY_END_WINDOW >= 2 * longest
    assert redact._is_sensitive_key("x" * 1000 + "secret_access_key", None)
