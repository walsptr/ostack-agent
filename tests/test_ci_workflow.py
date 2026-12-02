"""Structure checks for the GitHub Actions CI workflow."""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"


def _text():
    return WORKFLOW.read_text(encoding="utf-8")


def _load():
    return yaml.safe_load(_text())


def _job():
    jobs = _load()["jobs"]
    assert len(jobs) == 1
    return next(iter(jobs.values()))


def _steps():
    return _job()["steps"]


def _triggers(doc):
    # PyYAML (YAML 1.1) parses the bare key `on` as boolean True.
    if "on" in doc:
        return doc["on"]
    return doc[True]


def test_triggers_push_and_pull_request():
    triggers = _triggers(_load())
    assert "push" in triggers
    assert "pull_request" in triggers
    assert "pull_request_target" not in triggers


def test_python_matrix_includes_39_as_string_and_latest():
    job = _job()
    strategy = job["strategy"]
    assert strategy["fail-fast"] is False
    matrix = strategy["matrix"]
    versions = list(matrix.get("python-version", []))
    versions += [entry["python-version"] for entry in matrix.get("include", [])]
    assert all(isinstance(v, str) for v in versions)
    assert "3.9" in versions
    assert any(v in ("3.12", "3.13") for v in versions)


def test_job_has_timeout():
    assert isinstance(_job()["timeout-minutes"], int)


def test_runs_make_check_once_without_duplicating_tools():
    runs = [step.get("run", "") for step in _steps()]
    assert any(run.strip() == "make check" for run in runs)
    joined = "\n".join(runs)
    for tool in ("pytest", "ruff", "bandit"):
        assert tool not in joined


def test_install_steps():
    joined = "\n".join(step.get("run", "") for step in _steps())
    assert "python -m pip install --upgrade pip" in joined
    assert "pip install -e '.[dev,tui]'" in joined


def test_install_includes_tui_extra_so_app_tests_run():
    # The prompt_toolkit end-to-end tests skip without the extra; CI must run them.
    installs = [
        line.strip()
        for step in _steps()
        for line in step.get("run", "").splitlines()
        if line.strip().startswith("pip install -e")
    ]
    assert installs == ["pip install -e '.[dev,tui]'"]


def test_permissions_read_only():
    assert _load()["permissions"] == {"contents": "read"}


def test_no_secrets_or_pull_request_target():
    text = _text()
    assert "secrets." not in text
    assert "pull_request_target" not in text


def test_no_event_interpolation_in_run():
    for step in _steps():
        assert "github.event" not in step.get("run", "")


def test_checkout_does_not_persist_credentials():
    checkouts = [s for s in _steps() if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 1
    assert checkouts[0]["with"]["persist-credentials"] is False


def test_actions_pinned_to_major_tag():
    for step in _steps():
        uses = step.get("uses")
        if uses:
            name, _, ref = uses.partition("@")
            assert ref, name


def test_concurrency_cancels_in_progress():
    concurrency = _load()["concurrency"]
    assert "github.ref" in concurrency["group"]
    assert concurrency["cancel-in-progress"] is True
