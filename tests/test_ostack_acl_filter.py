"""Unit tests for node-wrapper/filter_plugins/ostack_acl.py (M5.1 R3-7a).

``ostack_acl_entry_paths`` turns the text of ``getfacl --absolute-names
--physical --recursive --skip-base`` into the paths that uninstall.yml hands
to ``setfacl --physical -x`` in batches. Pure Python, fictitious getfacl
output only, no Ansible needed.
"""

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, List

import pytest

ROOT = Path(__file__).resolve().parent.parent
FILTER_FILE = ROOT / "node-wrapper" / "filter_plugins" / "ostack_acl.py"
USER = "ostack-ro"
LOG_ROOT = "/var/log/containers"


def _load_filter() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ostack_acl_filter", FILTER_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


F = _load_filter()


def _paths(text: str, user: str = USER, root: str = LOG_ROOT) -> Dict[str, List[str]]:
    return F.ostack_acl_entry_paths(text, user, root)


def _record(path: str, *entries: str) -> str:
    head = [f"# file: {path}", "# owner: root", "# group: root", "# flags: -s-"]
    base = ["user::rw-", "group::r--", "mask::r--", "other::r--"]
    return "\n".join(head + base + list(entries)) + "\n\n"


ACCESS = "user:ostack-ro:r--"
DEFAULT = "default:user:ostack-ro:r-x"
D = LOG_ROOT + "/nova"

SAMPLE = (
    _record(D, "user:ostack-ro:r-x", DEFAULT, "default:group:ostack-ro:r-x")
    + _record(D + "/nova-api.log", ACCESS + "\t#effective:r--")
    + _record(D + "/old", "default:user:ostack-ro:r-x")
    + _record(D + "/old/x.log.1.gz", "user:ostack-ro2:r--", "group:ostack-ro:r--")
    + _record(D + "/other.log", "user:xostack-ro:r--", "user:ostack:r--")
    + _record(D + "/with\\040space.log", ACCESS)
    + _record(D + "/new space.log", ACCESS)
    + _record(D + "/back\\134slash.log", ACCESS)
    + _record(D + "/two\\\\slash.log", ACCESS)
    + _record(D + "/nl\\012x.log", ACCESS)
    + _record(D + "/utf\\303\\274.log", ACCESS)
    + _record("/var/log/containers2/a.log", ACCESS)
    + _record("/etc/shadow", ACCESS)
    + _record(D + "/../../../etc/passwd", ACCESS)
    + _record(D + "/./a.log", ACCESS)
    + _record(D + "//a.log", ACCESS)
    + _record(LOG_ROOT, ACCESS)
    + _record("relative/a.log", ACCESS)
)


def test_sample_is_parsed_exactly() -> None:
    assert _paths(SAMPLE) == {
        "access": [
            D,
            D + "/nova-api.log",
            D + "/with space.log",
            D + "/new space.log",
            D + "/back\\slash.log",
            D + "/two\\slash.log",
            D + "/nl\nx.log",
            D + "/utfü.log",
        ],
        "default": [D, D + "/old"],
    }


def test_access_only_default_only_and_both() -> None:
    text = (
        _record(D + "/a", ACCESS) + _record(D + "/b", DEFAULT) + _record(D + "/c", ACCESS, DEFAULT)
    )
    assert _paths(text) == {"access": [D + "/a", D + "/c"], "default": [D + "/b", D + "/c"]}


@pytest.mark.parametrize(
    "entry",
    (
        "user:ostack-ro2:r--",
        "user:xostack-ro:r--",
        "user:ostack:r--",
        "user:OSTACK-RO:r--",
        "group:ostack-ro:r--",
        "default:group:ostack-ro:r--",
        "default:user:ostack-ro2:r--",
        "user::rw-",
        "default:user::rwx",
        "mask::r--",
        "other:ostack-ro:r--",
        "user:ostack-ro",
        "user:ostack-ro:r--:extra",
        "default:default:user:ostack-ro:r--",
        "#user:ostack-ro:r--",
        " user:ostack-ro:r--",
    ),
)
def test_similar_entries_never_match(entry: str) -> None:
    assert _paths(_record(D + "/a", entry)) == {"access": [], "default": []}


def test_header_lines_are_not_paths_or_entries() -> None:
    text = (
        "# file: " + D + "/a\n"
        "# owner: ostack-ro\n"
        "# group: ostack-ro\n"
        "# flags: s--\n"
        "# user:ostack-ro:r--\n"
        "user::rw-\n"
    )
    assert _paths(text) == {"access": [], "default": []}


def test_entries_before_any_file_line_are_ignored() -> None:
    text = ACCESS + "\n" + DEFAULT + "\n" + _record(D + "/a", "user::rw-")
    assert _paths(text) == {"access": [], "default": []}


def test_rejected_path_does_not_leak_entries_to_the_next_record() -> None:
    text = "# file: /etc\n" + ACCESS + "\n# file: " + D + "/a\nuser::rw-\n" + ACCESS + "\n"
    assert _paths(text) == {"access": [D + "/a"], "default": []}


def test_stable_order_without_duplicates() -> None:
    text = (
        _record(D + "/b", ACCESS)
        + _record(D + "/a", ACCESS, ACCESS)
        + _record(D + "/b", ACCESS, DEFAULT)
    )
    assert _paths(text) == {"access": [D + "/b", D + "/a"], "default": [D + "/b"]}


@pytest.mark.parametrize("text", ("", "\n", "\n\n\n"))
def test_empty_input(text: str) -> None:
    assert _paths(text) == {"access": [], "default": []}


def test_joined_outputs_without_trailing_newline() -> None:
    # uninstall.yml joins the stdout of each getfacl run with "\n"; Ansible
    # strips the trailing newline of each.
    one = _record(D + "/a", ACCESS).rstrip("\n")
    two = _record(LOG_ROOT + "/neutron", DEFAULT).rstrip("\n")
    assert _paths(one + "\n" + two) == {
        "access": [D + "/a"],
        "default": [LOG_ROOT + "/neutron"],
    }


@pytest.mark.parametrize(
    "path",
    (
        D + "/bad\\x.log",
        D + "/bad\\0.log",
        D + "/bad\\777.log",
        D + "/trailing\\",
        D + "/nul\\000.log",
        D + "/invalid\\377.log",
        D + "/replaced�.log",
        D + "/a\\057..\\057..\\057etc",
        D + "/..",
        D + "/a/../../etc",
    ),
)
def test_undecodable_or_unsafe_paths_are_dropped(path: str) -> None:
    assert _paths(_record(path, ACCESS, DEFAULT)) == {"access": [], "default": []}


def test_only_line_feed_splits_lines() -> None:
    # A carriage return or another Unicode line break is part of the name.
    text = _record(D + "/a\rb c", ACCESS)
    assert _paths(text) == {"access": [D + "/a\rb c"], "default": []}


def test_effective_comment_after_entry() -> None:
    text = _record(D + "/a", "user:ostack-ro:r-x\t#effective:r--")
    assert _paths(text)["access"] == [D + "/a"]


def test_other_user_and_root() -> None:
    text = _record("/srv/logs/x/a", "user:reader:r--") + _record(D + "/b", "user:reader:r--")
    assert _paths(text, user="reader", root="/srv/logs") == {
        "access": ["/srv/logs/x/a"],
        "default": [],
    }


@pytest.mark.parametrize(
    ("args", "error"),
    (
        ((None, USER, LOG_ROOT), TypeError),
        ((b"bytes", USER, LOG_ROOT), TypeError),
        ((["# file: /x"], USER, LOG_ROOT), TypeError),
        (("", None, LOG_ROOT), TypeError),
        (("", USER, None), TypeError),
        (("", "", LOG_ROOT), ValueError),
        (("", "a:b", LOG_ROOT), ValueError),
        (("", "a\nb", LOG_ROOT), ValueError),
        (("", USER, ""), ValueError),
        (("", USER, "/"), ValueError),
        (("", USER, "var/log"), ValueError),
        (("", USER, "/var/log/"), ValueError),
        (("", USER, "/var//log"), ValueError),
        (("", USER, "/var/../log"), ValueError),
        (("", USER, "/var/./log"), ValueError),
        (("", USER, "/var/log\x00"), ValueError),
    ),
)
def test_bad_arguments_raise(args: Any, error: type) -> None:
    with pytest.raises(error, match="ostack_acl_entry_paths"):
        F.ostack_acl_entry_paths(*args)


def test_filter_module_exposes_the_filter() -> None:
    assert F.FilterModule().filters() == {"ostack_acl_entry_paths": F.ostack_acl_entry_paths}
