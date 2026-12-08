"""Unit tests for node-wrapper/filter_plugins/ostack_acl.py (M5.1 R3-7a/b).

``ostack_acl_entry_paths`` turns the text of ``getfacl --absolute-names
--physical --recursive --skip-base`` into the paths that uninstall.yml hands
to ``setfacl --physical -x`` in batches; ``ostack_acl_grant_paths`` adds the
find entry types and returns what install.yml hands to ``setfacl --physical
-m``. Pure Python, fictitious getfacl output only, no Ansible needed.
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


def test_filter_module_exposes_the_filters() -> None:
    assert F.FilterModule().filters() == {
        "ostack_acl_entry_paths": F.ostack_acl_entry_paths,
        "ostack_acl_grant_paths": F.ostack_acl_grant_paths,
    }


# --- ostack_acl_grant_paths (install.yml, M5.1 R3-7b) -------------------------


def _dir(path: str) -> Dict[str, Any]:
    return {"path": path, "isdir": True, "isreg": False, "islnk": False}


def _file(path: str) -> Dict[str, Any]:
    return {"path": path, "isdir": False, "isreg": True, "islnk": False}


def _link(path: str) -> Dict[str, Any]:
    return {"path": path, "isdir": False, "isreg": False, "islnk": True}


def _grant(
    text: str, entries: List[Dict[str, Any]], user: str = USER, root: str = LOG_ROOT
) -> Dict[str, List[str]]:
    return F.ostack_acl_grant_paths(text, entries, user, root)


DIR_OK = ("user:ostack-ro:r-x", "default:user:ostack-ro:r-x")
NONE: Dict[str, List[str]] = {"access": [], "default": []}


def test_grant_selects_only_what_is_missing() -> None:
    text = (
        _record(D + "/new.log")
        + _record(D + "/done.log", ACCESS)
        + _record(D + "/sub")
        + _record(D + "/sub2", *DIR_OK)
        + _record(D + "/sub3", "user:ostack-ro:r-x")
        + _record(D + "/sub4", "default:user:ostack-ro:r-x")
        + _record(D + "/sub5", "user:ostack-ro:r--", "default:user:ostack-ro:r--")
        + _record(D + "/exec.log", "user:ostack-ro:r-x")
        + _record(D + "/wide.log", "user:ostack-ro:rw-")
        + _record(D + "/none.log", "user:ostack-ro:---")
        + _record(D + "/x.log", "user:ostack-ro:--x")
    )
    entries = [
        _file(D + "/new.log"),
        _file(D + "/done.log"),
        _dir(D + "/sub"),
        _dir(D + "/sub2"),
        _dir(D + "/sub3"),
        _dir(D + "/sub4"),
        _dir(D + "/sub5"),
        _file(D + "/exec.log"),
        _file(D + "/wide.log"),
        _file(D + "/none.log"),
        _file(D + "/x.log"),
    ]
    assert _grant(text, entries) == {
        "access": [
            D + "/new.log",
            D + "/sub",
            D + "/sub4",
            D + "/sub5",
            D + "/none.log",
            D + "/x.log",
        ],
        "default": [D + "/sub", D + "/sub3", D + "/sub5"],
    }


@pytest.mark.parametrize(
    ("entry", "selected"),
    (
        ("user:ostack-ro:r--\t#effective:r--", False),
        ("user:ostack-ro:r--\t\t\t#effective:---", True),
        ("user:ostack-ro:r-x\t#effective:--x", True),
        ("user:ostack-ro:r--\t#other", True),
        ("user:ostack-ro:r--\t#effective:rq-", True),
        ("user:ostack-ro:r-", True),
        ("user:ostack-ro:rwxx", True),
    ),
)
def test_grant_checks_effective_permissions(entry: str, selected: bool) -> None:
    got = _grant(_record(D + "/a.log", entry), [_file(D + "/a.log")])
    assert got == {"access": [D + "/a.log"] if selected else [], "default": []}


def test_grant_default_effective_permissions() -> None:
    entry = "default:user:ostack-ro:r-x\t#effective:r--"
    got = _grant(_record(D + "/d", "user:ostack-ro:r-x", entry), [_dir(D + "/d")])
    assert got == {"access": [], "default": [D + "/d"]}


@pytest.mark.parametrize(
    "entry",
    (
        "user:ostack-ro2:r--",
        "user:xostack-ro:r--",
        "user:OSTACK-RO:r--",
        "group:ostack-ro:r--",
        "default:user:ostack-ro:r--",
        "user::rw-",
        " user:ostack-ro:r--",
        "#user:ostack-ro:r--",
    ),
)
def test_grant_similar_entries_do_not_count(entry: str) -> None:
    got = _grant(_record(D + "/a.log", entry), [_file(D + "/a.log")])
    assert got == {"access": [D + "/a.log"], "default": []}


def test_grant_drops_symlinks_and_other_types() -> None:
    names = ("link", "fifo", "sock", "odd", "both", "lnkdir", "nolnk", "strtrue")
    text = "".join(_record(D + "/" + n) for n in names)
    entries = [
        _link(D + "/link"),
        {"path": D + "/fifo", "isdir": False, "isreg": False, "islnk": False, "isfifo": True},
        {"path": D + "/sock", "isdir": False, "isreg": False, "islnk": False},
        {"path": D + "/odd"},
        {"path": D + "/both", "isdir": False, "isreg": True, "islnk": True},
        {"path": D + "/lnkdir", "isdir": True, "isreg": False, "islnk": True},
        {"path": D + "/nolnk", "isdir": True, "isreg": False},
        {"path": D + "/strtrue", "isdir": "true", "isreg": "true", "islnk": False},
    ]
    assert _grant(text, entries) == NONE


def test_grant_needs_both_sources() -> None:
    text = _record(D + "/only-getfacl.log") + _record(D + "/both.log")
    entries = [_file(D + "/only-find.log"), _file(D + "/both.log")]
    assert _grant(text, entries) == {"access": [D + "/both.log"], "default": []}


def test_grant_decodes_getfacl_names() -> None:
    names = {
        "with\\040space.log": "with space.log",
        "tab\\011x.log": "tab\tx.log",
        "nl\\012x.log": "nl\nx.log",
        "two\\\\slash.log": "two\\slash.log",
        "utf\\303\\274.log": "utf\u00fc.log",
        "-start.log": "-start.log",
        "{{ 7*7 }}.log": "{{ 7*7 }}.log",
    }
    text = "".join(_record(D + "/" + raw) for raw in names)
    entries = [_file(D + "/" + name) for name in names.values()]
    assert _grant(text, entries) == {
        "access": [D + "/" + name for name in names.values()],
        "default": [],
    }


@pytest.mark.parametrize(
    ("raw", "found"),
    (
        ("bad\\x.log", "bad\\x.log"),
        ("trailing\\", "trailing\\"),
        ("nul\\000.log", "nul\x00.log"),
        ("invalid\\377.log", "invalid\udcff.log"),
        ("replaced\ufffd.log", "replaced\ufffd.log"),
        ("a\\057..\\057..\\057etc", "a/../../etc"),
        ("..", ".."),
        ("a/../../etc", "a/../../etc"),
    ),
)
def test_grant_drops_undecodable_or_unsafe_paths(raw: str, found: str) -> None:
    entries = [_file(D + "/" + found), _dir(D + "/" + found)]
    assert _grant(_record(D + "/" + raw), entries) == NONE


@pytest.mark.parametrize(
    "path",
    (
        D + "/nul\x00.log",
        D + "/replaced\ufffd.log",
        D + "/surrogate\udcff.log",
        D + "//a.log",
        D + "/./a.log",
        D + "/../a.log",
    ),
)
def test_grant_drops_unsafe_find_paths(path: str) -> None:
    assert _grant(_record(path), [_file(path)]) == NONE


def test_grant_keeps_only_paths_strictly_below_the_root() -> None:
    paths = (LOG_ROOT, "/var/log/containers2/a.log", "/etc/shadow", "relative/a.log")
    text = "".join(_record(p) for p in paths) + _record(D)
    entries = [_dir(LOG_ROOT), _file(paths[1]), _file(paths[2]), _file(paths[3]), _dir(D)]
    assert _grant(text, entries) == {"access": [D], "default": [D]}


def test_grant_order_and_duplicates() -> None:
    text = (
        _record(D + "/b.log")
        + _record(D + "/a")
        + _record(D + "/b.log")
        + _record(D + "/a", "user:ostack-ro:r-x")
    )
    entries = [_dir(D + "/a"), _file(D + "/b.log"), _file(D + "/b.log"), _link(D + "/a")]
    assert _grant(text, entries) == {"access": [D + "/b.log", D + "/a"], "default": [D + "/a"]}


def test_grant_first_find_entry_wins() -> None:
    text = _record(D + "/a")
    assert _grant(text, [_link(D + "/a"), _dir(D + "/a")]) == NONE


def test_grant_joined_outputs_and_header_lines() -> None:
    one = _record(D + "/a.log").rstrip("\n")
    two = "# file: " + LOG_ROOT + "/neutron/x\n# owner: ostack-ro\n# user:ostack-ro:r--\n"
    entries = [_file(D + "/a.log"), _dir(LOG_ROOT + "/neutron/x")]
    assert _grant(one + "\n" + two, entries) == {
        "access": [D + "/a.log", LOG_ROOT + "/neutron/x"],
        "default": [LOG_ROOT + "/neutron/x"],
    }


def test_grant_rejected_record_does_not_leak_entries() -> None:
    text = "# file: /etc\nuser:ostack-ro:r-x\n# file: " + D + "/a.log\nuser::rw-\n"
    assert _grant(text, [_file(D + "/a.log")]) == {"access": [D + "/a.log"], "default": []}


@pytest.mark.parametrize("text", ("", "\n", "\n\n\n"))
def test_grant_empty_input(text: str) -> None:
    assert _grant(text, []) == NONE
    assert _grant(text, [_file(D + "/a.log")]) == NONE


def test_grant_other_user_and_root() -> None:
    text = _record("/srv/logs/x/a", "user:reader:r--") + _record("/srv/logs/x/b", ACCESS)
    entries = [_file("/srv/logs/x/a"), _file("/srv/logs/x/b")]
    assert _grant(text, entries, user="reader", root="/srv/logs") == {
        "access": ["/srv/logs/x/b"],
        "default": [],
    }


@pytest.mark.parametrize(
    ("args", "error"),
    (
        ((None, [], USER, LOG_ROOT), TypeError),
        ((b"bytes", [], USER, LOG_ROOT), TypeError),
        ((["# file: /x"], [], USER, LOG_ROOT), TypeError),
        (("", [], None, LOG_ROOT), TypeError),
        (("", [], USER, None), TypeError),
        (("", None, USER, LOG_ROOT), TypeError),
        (("", "path", USER, LOG_ROOT), TypeError),
        (("", {"path": D}, USER, LOG_ROOT), TypeError),
        (("", [D + "/a"], USER, LOG_ROOT), TypeError),
        (("", [{"path": None}], USER, LOG_ROOT), TypeError),
        (("", [{"isreg": True}], USER, LOG_ROOT), TypeError),
        (("", [], "", LOG_ROOT), ValueError),
        (("", [], "a:b", LOG_ROOT), ValueError),
        (("", [], "a\nb", LOG_ROOT), ValueError),
        (("", [], USER, ""), ValueError),
        (("", [], USER, "/"), ValueError),
        (("", [], USER, "var/log"), ValueError),
        (("", [], USER, "/var/log/"), ValueError),
        (("", [], USER, "/var/../log"), ValueError),
        (("", [], USER, "/var/log\x00"), ValueError),
    ),
)
def test_grant_bad_arguments_raise(args: Any, error: type) -> None:
    with pytest.raises(error, match="ostack_acl_grant_paths"):
        F.ostack_acl_grant_paths(*args)
