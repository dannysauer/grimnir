"""Tests for the action pin check in scripts/check_action_pins.py."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "check_action_pins.py"
_SHA = "0123456789abcdef0123456789abcdef01234567"  # pragma: allowlist secret
_DIGEST = "a" * 64


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_action_pins", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pins = _load()


def _steps(*lines: str) -> str:
    """Return a workflow with one job whose steps are ``lines``."""
    body = "\n".join(f"      {line}" for line in lines)
    return f"on: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n{body}\n"


@pytest.mark.parametrize(
    "step",
    [
        f"- uses: actions/checkout@{_SHA} # v6.0.2",
        f"- uses: actions/setup-python@{_SHA}  #  v6.2.0  ",
        f"- uses: some/action@{_SHA} # 1.2.3",
        f"- uses: github/codeql-action/init@{_SHA} # v3.28.1",
        f"- uses: 'actions/checkout@{_SHA}' # v6.0.2",
        f'- "uses": "actions/checkout@{_SHA}" # v6.0.2',
        f"- uses: docker://alpine@sha256:{_DIGEST}",
        "- uses: ./.github/actions/setup",
        "- uses: actions/checkout@v6.0.2",
        "- run: |\n          echo uses: actions/checkout@main",
        "# - uses: actions/checkout@v4",
        f"- {{uses: actions/checkout@{_SHA}}} # v6.0.2",
        "- env: {uses: test}",
    ],
)
def test_allowed_steps_pass(step: str) -> None:
    assert pins.find_violations(_steps(step)) == []


@pytest.mark.parametrize(
    ("step", "ref"),
    [
        ("- uses: actions/checkout@v4", "actions/checkout@v4"),
        ("- uses: actions/checkout@v4 # v4.1.0", "actions/checkout@v4"),
        ("- uses: actions/checkout@v6.0.2 # v9.9.9", "actions/checkout@v6.0.2"),
        ("- uses: actions/checkout@v6.0.3", "actions/checkout@v6.0.3"),
        ("- uses: other/action@v1.0.0", "other/action@v1.0.0"),
        ("- uses: actions/checkout@main", "actions/checkout@main"),
        (f"- uses: actions/checkout@{_SHA}", None),
        (f"- uses: actions/checkout@{_SHA} # v6", None),
        (f"- uses: actions/checkout@{_SHA} # v\u0661.0.2", None),
        (f"- uses: actions/checkout@{_SHA[:12]} # v6.0.2", None),
        (f"- uses: actions/checkout@{_SHA.upper()} # v6.0.2", None),
        ("- uses: github/codeql-action/init@v3", "github/codeql-action/init@v3"),
        ("- uses : actions/checkout@v4", "actions/checkout@v4"),
        ('- "uses": actions/checkout@v4', "actions/checkout@v4"),
        ("- { uses: actions/checkout@v4 }", "actions/checkout@v4"),
        ("- uses: >-\n          actions/checkout@v4", "actions/checkout@v4"),
        ("- uses: docker://alpine:3.20", "docker://alpine:3.20"),
        ("- uses: [actions/checkout@v4]", "<sequence>"),
    ],
)
def test_disallowed_steps_fail(step: str, ref: str | None) -> None:
    violations = pins.find_violations(_steps(step))
    assert len(violations) == 1
    assert violations[0][0] == 6
    if ref is not None:
        assert violations[0][1] == ref


def test_uses_keys_outside_action_fields_are_ignored() -> None:
    text = (
        "on:\n  workflow_dispatch:\n    inputs:\n      uses: {description: x}\n"
        "jobs:\n  uses:\n    runs-on: ubuntu-latest\n    env:\n      uses: test\n"
        "    steps:\n      - run: echo\n"
    )
    assert pins.find_violations(text) == []


def test_nested_flow_sequence_is_checked() -> None:
    text = "jobs:\n  a:\n    steps: [{uses: actions/checkout@main}]\n"
    assert pins.find_violations(text) == [(3, "actions/checkout@main")]


def test_alias_is_checked() -> None:
    text = "x: &co actions/checkout@main\njobs:\n  a:\n    steps:\n      - uses: *co\n"
    assert pins.find_violations(text) == [(1, "actions/checkout@main")]


@pytest.mark.parametrize(
    ("ref", "ok"),
    [
        (f"octo/repo/.github/workflows/build.yml@{_SHA} # v1.2.3", True),
        ("octo/repo/.github/workflows/build.yml@main", False),
        ("./.github/workflows/chart-release.yml", True),
    ],
)
def test_reusable_workflow_job(ref: str, ok: bool) -> None:
    text = f"jobs:\n  call:\n    uses: {ref}\n"
    assert (pins.find_violations(text) == []) is ok


def test_composite_action_steps_are_checked() -> None:
    text = (
        "name: setup\nruns:\n  using: composite\n  steps:\n"
        f"    - uses: actions/checkout@{_SHA} # v6.0.2\n"
        "    - uses: actions/cache@v4\n"
    )
    assert pins.find_violations(text) == [(6, "actions/cache@v4")]


def test_crlf_line_endings() -> None:
    text = _steps(f"- uses: actions/checkout@{_SHA} # v6.0.2").replace("\n", "\r\n")
    assert pins.find_violations(text) == []


def test_invalid_yaml_is_a_violation() -> None:
    violations = pins.find_violations("jobs: [\n")
    assert len(violations) == 1
    assert violations[0][1].startswith("YAML parse error")


def test_new_tag_fails_once_removed_from_legacy_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pins, "LEGACY_TAG_REFS", frozenset())
    assert pins.find_violations(_steps("- uses: actions/checkout@v6.0.2")) != []


def test_repository_workflows_pass() -> None:
    root = Path(__file__).resolve().parents[2]
    files = sorted((root / ".github").glob("**/*.y*ml"))
    assert files
    for path in files:
        assert pins.find_violations(path.read_text(encoding="utf-8")) == [], path


def test_main_reports_file_and_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    workflow = tmp_path / "ci.yml"
    workflow.write_text(
        _steps(f"- uses: actions/checkout@{_SHA} # v6.0.2", "- uses: actions/checkout@v4"),
        encoding="utf-8",
    )
    assert pins.main([str(workflow)]) == 1
    assert f"{workflow}:7:" in capsys.readouterr().out


def test_main_passes_clean_file(tmp_path: Path) -> None:
    workflow = tmp_path / "ci.yml"
    workflow.write_text(_steps("- uses: actions/checkout@v6.0.2"), encoding="utf-8")
    assert pins.main([str(workflow)]) == 0
