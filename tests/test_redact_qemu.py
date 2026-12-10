"""Redaction of qemu/libvirt secret forms (libvirt logs, qemu command lines, QMP)."""

import re
import time

import pytest

from ostack_agent import redact
from ostack_agent.normalize import parse_line
from ostack_agent.redact import REDACTED, redact_text

B64 = "RkFLRS1ub3QtYS1zZWNyZXQtdmFsdWU="  # base64 of a fictional value
IV = "RkFLRS1pdi12YWx1ZQ=="
CEPH = "AQ" + "B" * 36 + "=="


def _assert_redacted(text: str, expected: str) -> None:
    assert redact_text(text) == expected
    assert redact_text(expected) == expected  # idempotent


# --------------------------------------------------------------------------
# AC1: CLI ``-object secret,...``
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            f"-object secret,id=libvirt-1-storage-secret0,data={B64},keyid=masterKey0,"
            f"iv={IV},format=base64 -drive if=none",
            "-object secret,id=libvirt-1-storage-secret0,data=***,keyid=masterKey0,"
            "iv=***,format=base64 -drive if=none",
        ),
        (f"-object secret,data={B64},id=sec0", "-object secret,data=***,id=sec0"),
        (f"-object secret,id=sec0,data={B64}", "-object secret,id=sec0,data=***"),
        (f"x -object secret,id=sec0,data={B64} y", "x -object secret,id=sec0,data=*** y"),
        (
            f"-object qom-type=secret,id=sec0,data={B64}",
            "-object qom-type=secret,id=sec0,data=***",
        ),
        (
            f"qemu-img info --object secret,id=sec0,data={B64} disk",
            "qemu-img info --object secret,id=sec0,data=*** disk",
        ),
        (f"object_add secret,id=sec0,data={B64}", "object_add secret,id=sec0,data=***"),
        (
            '{"execute":"human-monitor-command","arguments":'
            f'{{"command-line":"object_add secret,id=sec0,data={B64}"}}}}',
            '{"execute":"human-monitor-command","arguments":'
            '{"command-line":"object_add secret,id=sec0,data=***"}}',
        ),
        (f'"-object secret,data={B64},id=s0"', '"-object secret,data=***,id=s0"'),
        (f"-object 'secret,id=sec0,data={B64}'", "-object 'secret,id=sec0,data=***'"),
        (
            "-object secret,id=s,data=FAKE-a,,b,format=raw",
            "-object secret,id=s,data=***,format=raw",
        ),
        # master key file and the other params stay visible
        (
            "-object secret,id=masterKey0,format=raw,"
            "file=/var/lib/libvirt/qemu/domain-1-instance-00000001/master-key.aes",
            "-object secret,id=masterKey0,format=raw,"
            "file=/var/lib/libvirt/qemu/domain-1-instance-00000001/master-key.aes",
        ),
    ],
)
def test_cli_secret_object(text, expected):
    _assert_redacted(text, expected)


@pytest.mark.parametrize(
    "text",
    [
        "-drive file=/dev/x,if=none,data=FAKE-keep",
        "status data=ok",
        "-object memory-backend-file,id=mem0,data=FAKE-keep",
        "-object secretive,id=x,data=FAKE-keep",
        "-object iothread,id=secret,data=FAKE-keep",
        "x-object secret,id=s,data=FAKE-keep",
        "-object secret,id=s,data=",
    ],
)
def test_data_outside_secret_object_untouched(text):
    assert redact_text(text) == text


# --------------------------------------------------------------------------
# AC2: JSON secret objects (qemu -object '{...}' and QMP object-add)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            '-object \'{"qom-type":"secret","id":"libvirt-2-format-encryption-secret0",'
            f'"data":"{B64}","keyid":"masterKey0","iv":"{IV}","format":"base64"}}\'',
            '-object \'{"qom-type":"secret","id":"libvirt-2-format-encryption-secret0",'
            '"data":"***","keyid":"masterKey0","iv":"***","format":"base64"}\'',
        ),
        (
            '{"execute":"object-add","arguments":{"qom-type":"secret","id":"sec0",'
            f'"data":"{B64}","format":"base64"}},"id":"libvirt-14"}}',
            '{"execute":"object-add","arguments":{"qom-type":"secret","id":"sec0",'
            '"data":"***","format":"base64"},"id":"libvirt-14"}',
        ),
        (
            f'{{"data": "{B64}", "id": "sec0", "qom-type": "secret"}}',
            '{"data": "***", "id": "sec0", "qom-type": "secret"}',
        ),
        (
            '{"id":"masterKey0","format":"raw","qom-type":"secret",'
            '"file":"/var/lib/libvirt/qemu/domain-1/master-key.aes"}',
            '{"id":"masterKey0","format":"raw","qom-type":"secret",'
            '"file":"/var/lib/libvirt/qemu/domain-1/master-key.aes"}',
        ),
    ],
)
def test_json_secret_object(text, expected):
    _assert_redacted(text, expected)


@pytest.mark.parametrize(
    "text",
    [
        '{"execute":"guest-file-write","arguments":{"handle":1,"data":"FAKE-keep"}}',
        '{"qom-type":"memory-backend-ram","id":"m","data":"FAKE-keep"}',
        '{"qom-type":"secret","id":"s"} {"data":"FAKE-keep"}',
        '{"qom-type":"secret","id":"s","data":""}',
    ],
)
def test_json_without_secret_type_untouched(text):
    assert redact_text(text) == text


# --------------------------------------------------------------------------
# AC3: RBD drive string
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            "-drive file=rbd:vms/0000_disk:id=openstack:key=FAKE-rbd-key:"
            "auth_supported=cephx\\;none:mon_host=192.0.2.10\\:6789,format=raw",
            "-drive file=rbd:vms/0000_disk:id=openstack:key=***:"
            "auth_supported=cephx\\;none:mon_host=192.0.2.10\\:6789,format=raw",
        ),
        (f"rbd:volumes/v:id=openstack:key={CEPH}", "rbd:volumes/v:id=openstack:key=***"),
        ("rbd:volumes/v:key=FAKE-a\\:b:id=x", "rbd:volumes/v:key=***:id=x"),
        ("rbd:volumes/v:key=FAKE-a,,b:id=x,if=none", "rbd:volumes/v:key=***:id=x,if=none"),
        ('"file":"rbd:volumes/v:key=FAKE-q:id=x"', '"file":"rbd:volumes/v:key=***:id=x"'),
        ("rbd:volumes/v:keyring=/etc/ceph/k:id=x", "rbd:volumes/v:keyring=/etc/ceph/k:id=x"),
        ("rbd:volumes/v:id=x:key=", "rbd:volumes/v:id=x:key="),
        ("xrbd:volumes/v:key=FAKE-keep", "xrbd:volumes/v:key=FAKE-keep"),
        ("plain key=FAKE-keep", "plain key=FAKE-keep"),
    ],
)
def test_rbd_key(text, expected):
    _assert_redacted(text, expected)


# --------------------------------------------------------------------------
# AC4: iSCSI user%password URLs
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            "file=iscsi://chap-user%FAKE-pw@198.51.100.5:3260/iqn.2010-10.org.openstack:volume-1/0",
            "file=iscsi://chap-user%***@198.51.100.5:3260/iqn.2010-10.org.openstack:volume-1/0",
        ),
        ("ISCSI://u%FAKE-a%b@h/iqn/1", "ISCSI://u%***@h/iqn/1"),
        ("iscsi://u%FAKE-a:pw@h/iqn/0", "iscsi://u%***@h/iqn/0"),
        ("iscsi://u:FAKE-a%pw@h/iqn/0", "iscsi://u:***@h/iqn/0"),
        ("https://u%40x:FAKE-pw@h/", "https://u%40x:***@h/"),
        ("iscsi://198.51.100.5/iqn.2010-10.org.openstack:v/0", None),
        ("iscsi://user@198.51.100.5/iqn/0", None),
        ("iscsi://u:FAKE-pw@h/iqn/0", "iscsi://u:***@h/iqn/0"),
        ("https://user%40example@h/x", None),
        ("rabbit://u:FAKE-pw@h:5672/", "rabbit://u:***@h:5672/"),
    ],
)
def test_iscsi_url(text, expected):
    _assert_redacted(text, text if expected is None else expected)


# --------------------------------------------------------------------------
# AC5: already covered forms, locked by tests
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            "<graphics type='vnc' port='5900' autoport='yes' passwd='FAKE-vnc'/>",
            "<graphics type='vnc' port='5900' autoport='yes' passwd='***'/>",
        ),
        (
            "-spice port=5901,addr=127.0.0.1,password=FAKE-spice,seamless-migration=on",
            "-spice port=5901,addr=127.0.0.1,password=***,seamless-migration=on",
        ),
        ("-vnc 127.0.0.1:0,password=FAKE-vnc", "-vnc 127.0.0.1:0,password=***"),
        (
            '{"execute":"set_password","arguments":{"protocol":"vnc","password":"FAKE-vnc"}}',
            '{"execute":"set_password","arguments":{"protocol":"vnc","password":"***"}}',
        ),
        (
            f"2026-01-15 10:00:09.000+0000: 12351: debug : virSecretGetValue:1 : key {CEPH} x",
            "2026-01-15 10:00:09.000+0000: 12351: debug : virSecretGetValue:1 : key *** x",
        ),
    ],
)
def test_existing_forms_locked(text, expected):
    _assert_redacted(text, expected)


# --------------------------------------------------------------------------
# AC6: mask_text applies the same patterns
# --------------------------------------------------------------------------

QEMU_MASK_SAMPLES = [
    f"-object secret,id=s0,data={B64},keyid=masterKey0,iv={IV},format=base64 x",
    f'-object \'{{"qom-type":"secret","id":"s0","data":"{B64}"}}\' x',
    f'{{"execute":"object-add","arguments":{{"data":"{B64}","qom-type":"secret"}}}}',
    "file=rbd:vms/d:id=openstack:key=FAKE-k\\:x:mon_host=192.0.2.1\\:6789,format=raw",
    "iscsi://u%FAKE-pw@198.51.100.5/iqn/0",
    "iscsi://u%FAKE-a:pw@198.51.100.5/iqn/0",
    '{"arguments":{"command-line":"object_add secret,id=s,data=FAKE-hmp"}}',
    "-drive file=x,data=ok status data=ok",
]


@pytest.mark.parametrize("text", QEMU_MASK_SAMPLES)
def test_mask_text_matches_redact_text(text):
    masked = redact.mask_text(text)
    assert len(masked) == len(text)
    for before, after in zip(text, masked):
        assert after == before or after == redact.MASK_CHAR
    assert re.sub(r"\*+", REDACTED, masked) == re.sub(r"\*+", REDACTED, redact_text(text))
    assert redact_text(redact_text(text)) == redact_text(text)


# --------------------------------------------------------------------------
# AC7: linear time on pathological input (>= 100 KiB)
# --------------------------------------------------------------------------

N = 100 * 1024


@pytest.mark.parametrize(
    "text",
    [
        "-object secret," + "a," * N,
        "-object secret" + ",," * N,
        "-object " * (N // 4),
        '"object_add ' * (N // 10),
        '"-object secret,data=' + "'" * N,
        "iscsi://" + "%:" * N + "@h",
        "rbd:" + ":" * N,
        "rbd:" * (N // 2),
        "rbd:" + "\\" * N,
        "rbd:x:" + "key=a:" * (N // 4),
        "{" + '"qom-type":"secret",' * (N // 10) + "}",
        '{"qom-type":"secret",' + '"data":' * (N // 4),
        "{" * N,
        '{"qom-type":"secret","data":"' + "\\" * N + "}",
        "iscsi://" + "%" * N,
        "iscsi://" + "%" * N + "@h",
    ],
)
def test_no_catastrophic_backtracking(text):
    assert len(text) >= N
    start = time.monotonic()
    redact_text(text)
    redact.mask_text(text)
    assert time.monotonic() - start < 1.0


# --------------------------------------------------------------------------
# AC8: end to end through normalize.parse_line on a libvirt line
# --------------------------------------------------------------------------


def test_parse_line_libvirt_qemu_command_line_has_no_secret():
    line = (
        "2026-01-15 10:00:07.000+0000: 12350: debug : virCommandRunAsync:2900 : "
        "About to run /usr/libexec/qemu-kvm -name guest=instance-00000001 "
        "-object secret,id=libvirt-1-storage-secret0,data=FAKE-cli-secret,"
        "keyid=masterKey0,iv=FAKE-cli-iv,format=base64 "
        '-object \'{"qom-type":"secret","id":"sec1","data":"FAKE-json-secret"}\' '
        "-drive file=rbd:vms/0000_disk:id=openstack:key=FAKE-rbd-secret:"
        "auth_supported=cephx\\;none:mon_host=192.0.2.10\\:6789,format=raw,if=none "
        "-drive file=iscsi://chap%FAKE-iscsi-secret@198.51.100.5/iqn.2010-10.org.openstack:v/0"
    )
    rec = parse_line(line, "overcloud-novacompute-0", "libvirt", None)
    assert rec.timestamp is not None and rec.level == "DEBUG"
    assert "FAKE" not in rec.message
    for visible in ("keyid=masterKey0", "id=openstack", "mon_host=", '"id":"sec1"', "chap%***@"):
        assert visible in rec.message
