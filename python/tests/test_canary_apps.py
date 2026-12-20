"""Tests for the Apps-target canary flow.

Covers ``_canary_apps.py`` (YAML mutation + orchestration) and the
``apx canary {deploy,promote,rollback,analyze} --target apps`` CLI
dispatch. All subprocess calls route through
``apx_agent.cli._run_databricks_cmd`` — we monkey-patch that single
seam so no real ``databricks`` CLI process spawns.

The fixture layout mirrors ``test_deploy_apps.py``: scaffold a minimal
bundle under ``tmp_path``, chdir into it, invoke the CLI, assert on
captured args + the on-disk YAML.
"""

from __future__ import annotations

import contextlib

import json
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from click.testing import CliRunner

from apx_agent import (
    AppsCanaryReport,
    AppsVersionMetrics,
    add_canary_target_to_yml,
    analyze_canary_app,
    canary_app_name,
    canary_target_name,
    promote_canary_app,
    remove_canary_target_from_yml,
    rollback_canary_app,
    sanitize_version,
)
from apx_agent._canary_apps import _raise_if_deploy_failed
from apx_agent.cli import main


# ---------------------------------------------------------------------------
# Scaffold fixture (mirrors test_deploy_apps.py)
# ---------------------------------------------------------------------------


_DATABRICKS_YML = """\
bundle:
  name: test-app

variables:
  llm_endpoint_name:
    description: Foundation model endpoint.
    default: databricks-claude-sonnet-4-6

resources:
  apps:
    my-app:
      name: my-app
      description: test
      source_code_path: ./.build

targets:
  prod:
    default: true
    mode: production
"""


def _write_scaffold(tmp_path: Path) -> Path:
    (tmp_path / "databricks.yml").write_text(_DATABRICKS_YML)
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "test-app"\n')
    server = tmp_path / "agent_server"
    server.mkdir()
    (server / "__init__.py").write_text("")
    (server / "agent.py").write_text("agent = object()\n")
    return tmp_path


@pytest.fixture
def scaffold(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    _write_scaffold(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    sys.modules.pop("agent_server", None)
    sys.modules.pop("agent_server.agent", None)
    return tmp_path


# ---------------------------------------------------------------------------
# Subprocess mock
# ---------------------------------------------------------------------------


class _FakeProc:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _install_mock(
    monkeypatch: pytest.MonkeyPatch,
    *,
    deploy_rc: int = 0,
    run_rc: int = 0,
    delete_rc: int = 0,
    apps_get_url: str = "https://canary.example.com",
) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake(args: list[str], profile: str | None = None) -> _FakeProc:
        calls.append(list(args))
        if args[:2] == ["bundle", "deploy"]:
            return _FakeProc(deploy_rc, stdout="deploy ok\n", stderr="")
        if args[:2] == ["bundle", "run"]:
            return _FakeProc(run_rc, stdout="run ok\n", stderr="")
        if args[:2] == ["apps", "get"]:
            return _FakeProc(0, stdout=json.dumps({
                "url": apps_get_url,
                "app_status": {"state": "RUNNING"},
                "compute_status": {"state": "ACTIVE"},
            }), stderr="")
        if args[:2] == ["apps", "delete"]:
            return _FakeProc(delete_rc, stdout="", stderr="")
        return _FakeProc(0, stdout="", stderr="")

    monkeypatch.setattr("apx_agent.cli._run_databricks_cmd", fake)
    return calls


# ---------------------------------------------------------------------------
# Pure-helper tests — no CLI / subprocess
# ---------------------------------------------------------------------------


def test_sanitize_version_lowercases_and_strips_unsafe_chars() -> None:
    assert sanitize_version("FeatX") == "featx"
    assert sanitize_version("v0.4.2") == "v0-4-2"
    assert sanitize_version("feature/foo_bar") == "feature-foo-bar"
    assert sanitize_version("  7f3ab9c  ") == "7f3ab9c"


def test_sanitize_version_rejects_empty() -> None:
    with pytest.raises(ValueError, match="empty string"):
        sanitize_version("///___")


def test_target_and_app_naming_is_deterministic() -> None:
    assert canary_target_name("v0.4.2") == "canary-v0-4-2"
    assert canary_app_name("my-app", "v0.4.2") == "my-app-canary-v0-4-2"


def test_add_canary_target_to_yml_inserts_target_block() -> None:
    doc = yaml.safe_load(_DATABRICKS_YML)
    add_canary_target_to_yml(
        doc, bundle_key="my-app", base_app_name="my-app", version="feat-x",
    )
    assert "canary-feat-x" in doc["targets"]
    target_block = doc["targets"]["canary-feat-x"]
    assert target_block["resources"]["apps"]["my-app"]["name"] == "my-app-canary-feat-x"
    # Did not touch the base target's name field.
    base_name = doc["resources"]["apps"]["my-app"]["name"]
    assert base_name == "my-app"


def test_add_canary_target_to_yml_raises_when_app_missing() -> None:
    doc = {"resources": {"apps": {}}}
    with pytest.raises(KeyError, match="resources.apps.my-app"):
        add_canary_target_to_yml(
            doc, bundle_key="my-app", base_app_name="my-app", version="v",
        )


def test_remove_canary_target_from_yml_returns_false_if_absent() -> None:
    doc: dict[str, Any] = {"targets": {"prod": {}}}
    assert remove_canary_target_from_yml(doc, version="missing") is False
    assert "prod" in doc["targets"]


def test_remove_canary_target_from_yml_removes_when_present() -> None:
    doc: dict[str, Any] = {"targets": {"prod": {}, "canary-v1": {}}}
    assert remove_canary_target_from_yml(doc, version="v1") is True
    assert "canary-v1" not in doc["targets"]


# ---------------------------------------------------------------------------
# deploy_canary_app — orchestration
# ---------------------------------------------------------------------------


def test_deploy_canary_app_delegates_to_deploy_fn(tmp_path: Path) -> None:
    from apx_agent import _canary_apps

    yml = tmp_path / "databricks.yml"
    yml.write_text(
        "resources:\n  apps:\n    my-app:\n      name: my-app\n"
        "targets:\n  prod:\n    default: true\n"
    )
    seen: dict[str, Any] = {}

    def fake_deploy_fn(*, bundle_target, app_name_override, extra_version_tags):
        seen.update(
            bundle_target=bundle_target,
            app_name_override=app_name_override,
            extra_version_tags=extra_version_tags,
        )

    cfg = _canary_apps.deploy_canary_app(
        cwd=tmp_path,
        bundle_key="my-app",
        base_app_name="my-app",
        canary_version="v42",
        traffic_hint=10,
        deploy_fn=fake_deploy_fn,
    )
    assert seen["bundle_target"] == "canary-v42"
    assert seen["app_name_override"] == "my-app-canary-v42"
    assert seen["extra_version_tags"] == {"apx.apps.role": "canary"}
    assert "canary-v42" in yml.read_text()
    assert cfg.prod_app_name == "my-app"
    assert cfg.canary_app_name == "my-app-canary-v42"


def test_promote_canary_app_redeploys_prod_and_tears_down(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Seed the YAML with an existing canary target so teardown has something
    # to remove.
    doc = yaml.safe_load((scaffold / "databricks.yml").read_text())
    add_canary_target_to_yml(
        doc, bundle_key="my-app", base_app_name="my-app", version="feat-x",
    )
    (scaffold / "databricks.yml").write_text(yaml.safe_dump(doc))

    calls = _install_mock(monkeypatch)
    from apx_agent.cli import _run_databricks_cmd

    result = promote_canary_app(
        cwd=scaffold,
        bundle_key="my-app",
        base_app_name="my-app",
        canary_version="feat-x",
        run_cmd=_run_databricks_cmd,
    )

    # Prod redeploy.
    assert ["bundle", "deploy", "--target", "prod"] in calls
    assert ["bundle", "run", "my-app", "--target", "prod"] in calls
    # Teardown.
    assert ["apps", "delete", "my-app-canary-feat-x"] in calls
    # YAML target removed.
    new_doc = yaml.safe_load((scaffold / "databricks.yml").read_text())
    assert "canary-feat-x" not in (new_doc.get("targets") or {})
    assert result.canary_target_removed is True
    assert result.prod_app_name == "my-app"


def test_promote_canary_app_keep_canary_flag(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = yaml.safe_load((scaffold / "databricks.yml").read_text())
    add_canary_target_to_yml(
        doc, bundle_key="my-app", base_app_name="my-app", version="feat-x",
    )
    (scaffold / "databricks.yml").write_text(yaml.safe_dump(doc))

    calls = _install_mock(monkeypatch)
    from apx_agent.cli import _run_databricks_cmd

    result = promote_canary_app(
        cwd=scaffold,
        bundle_key="my-app",
        base_app_name="my-app",
        canary_version="feat-x",
        run_cmd=_run_databricks_cmd,
        keep_canary=True,
    )

    # No apps delete dispatched.
    assert not any(c[:2] == ["apps", "delete"] for c in calls)
    # YAML target still present.
    new_doc = yaml.safe_load((scaffold / "databricks.yml").read_text())
    assert "canary-feat-x" in (new_doc.get("targets") or {})
    assert result.canary_target_removed is False


def test_rollback_canary_app_invokes_promote_path(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """rollback is functionally identical to promote — same CLI dispatch."""
    calls = _install_mock(monkeypatch)
    from apx_agent.cli import _run_databricks_cmd

    result = rollback_canary_app(
        cwd=scaffold,
        bundle_key="my-app",
        base_app_name="my-app",
        canary_version="prev-tag",
        run_cmd=_run_databricks_cmd,
    )
    assert ["bundle", "deploy", "--target", "prod"] in calls
    assert result.promoted_from_version == "prev-tag"


# ---------------------------------------------------------------------------
# analyze_canary_app — MLflow trace partitioning
# ---------------------------------------------------------------------------


def _trace_dict(app_name: str | None, latency_ms: int, status: str = "OK") -> dict:
    """Build a dict-shaped trace matching the format mlflow.search_traces
    returns under to_dict(orient='records')."""
    return {
        "tags": {"apx.app.name": app_name} if app_name else {},
        "execution_time_ms": latency_ms,
        "status": status,
    }


def test_analyze_canary_app_partitions_by_app_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mlflow_stub = SimpleNamespace()
    # search_traces_for_experiment resolves the experiment name -> id first.
    mlflow_stub.get_experiment_by_name = lambda name: SimpleNamespace(experiment_id="0")
    fake_rows = [
        _trace_dict("my-app", 100),
        _trace_dict("my-app", 200),
        _trace_dict("my-app", 300, status="ERROR"),
        _trace_dict("my-app-canary-feat-x", 50),
        _trace_dict("my-app-canary-feat-x", 60),
        _trace_dict("some-other-app", 999),  # unmatched → unknown (#822)
    ]
    mlflow_stub.search_traces = lambda **_: fake_rows  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mlflow", mlflow_stub)

    report = analyze_canary_app(
        prod_app_name="my-app",
        canary_app_name="my-app-canary-feat-x",
        experiment="my_experiment",
        lookback_hours=24,
    )

    assert isinstance(report, AppsCanaryReport)
    assert len(report.apps) == 3
    prod = report.by_name("my-app")
    canary = report.by_name("my-app-canary-feat-x")
    unknown = report.by_name("unknown")
    assert prod is not None and canary is not None and unknown is not None
    assert prod.requests == 3
    assert prod.errors == 1
    assert canary.requests == 2
    assert canary.errors == 0
    # A name that matches neither app is counted, not dropped (#822).
    assert unknown.requests == 1
    # P95 of the small canary set lands at 60.
    assert canary.latency_p95_ms == 60
    # Best by latency = canary (lower p95).
    best = report.best_by_latency()
    assert best is not None and best.app_name == "my-app-canary-feat-x"
    # Best by error rate = canary (0% vs 33%).
    best_err = report.best_by_error_rate()
    assert best_err is not None and best_err.app_name == "my-app-canary-feat-x"


def _version_trace_dict(
    tags: dict[str, str], latency_ms: int, status: str = "OK",
) -> dict:
    """Trace row carrying explicit tags (version-correlation shapes, #404)."""
    return {"tags": tags, "execution_time_ms": latency_ms, "status": status}


def test_analyze_canary_app_groups_by_git_sha_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Traces stamped with apx.git_sha (issue #404) partition per version:
    one row per observed sha, appended after the two app rows."""
    prod_sha, canary_sha = "a" * 40, "b" * 40
    mlflow_stub = SimpleNamespace()
    mlflow_stub.get_experiment_by_name = lambda name: SimpleNamespace(experiment_id="0")
    fake_rows = [
        _version_trace_dict({"apx.git_sha": prod_sha}, 100),
        _version_trace_dict({"apx.git_sha": prod_sha}, 300, status="ERROR"),
        _version_trace_dict({"apx.git_sha": canary_sha}, 50),
        _version_trace_dict({"apx.git_sha": canary_sha}, 60),
    ]
    mlflow_stub.search_traces = lambda **_: fake_rows  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mlflow", mlflow_stub)

    report = analyze_canary_app(
        prod_app_name="my-app",
        canary_app_name="my-app-canary-feat-x",
        experiment="exp",
        lookback_hours=24,
    )

    # The two fixed app rows stay (zero — no app-name tags in the window)…
    prod_app_row = report.by_name("my-app")
    assert prod_app_row is not None and prod_app_row.requests == 0
    # …and each sha gets its own per-version row.
    prod_row = report.by_name(prod_sha)
    canary_row = report.by_name(canary_sha)
    assert prod_row is not None and canary_row is not None
    assert prod_row.requests == 2 and prod_row.errors == 1
    assert canary_row.requests == 2 and canary_row.errors == 0
    assert canary_row.latency_p95_ms == 60
    # The comparison helpers see the version rows.
    best_err = report.best_by_error_rate()
    assert best_err is not None and best_err.app_name == canary_sha


def test_analyze_canary_app_prefers_model_version_over_git_sha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """apx.model_version (explicit UC version) wins over apx.git_sha —
    mirrors the model-serving analyzer's explicit-first ordering."""
    mlflow_stub = SimpleNamespace()
    mlflow_stub.get_experiment_by_name = lambda name: SimpleNamespace(experiment_id="0")
    fake_rows = [
        _version_trace_dict({"apx.model_version": "7", "apx.git_sha": "c" * 40}, 100),
    ]
    mlflow_stub.search_traces = lambda **_: fake_rows  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mlflow", mlflow_stub)

    report = analyze_canary_app(
        prod_app_name="my-app", canary_app_name="my-app-canary-x",
        experiment="exp", lookback_hours=24,
    )
    assert report.by_name("7") is not None
    assert report.by_name("c" * 40) is None


def test_analyze_canary_app_untagged_traces_fall_back_to_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Traces without version OR app tags keep today's behavior: bucketed as
    "unknown" and NOT surfaced as a version row — no invented attribution."""
    mlflow_stub = SimpleNamespace()
    mlflow_stub.get_experiment_by_name = lambda name: SimpleNamespace(experiment_id="0")
    fake_rows = [_trace_dict(None, 100), _trace_dict(None, 200)]
    mlflow_stub.search_traces = lambda **_: fake_rows  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mlflow", mlflow_stub)

    report = analyze_canary_app(
        prod_app_name="my-app", canary_app_name="my-app-canary-x",
        experiment="exp", lookback_hours=24,
    )
    # The two zero-filled app rows stay. Untagged traces are visible as one
    # "unknown" row so "no matching app name" is not reported as no traffic.
    assert len(report.apps) == 3
    unknown = report.by_name("unknown")
    assert unknown is not None and unknown.requests == 2
    named = [a for a in report.apps if a.app_name != "unknown"]
    assert len(named) == 2
    assert all(a.requests == 0 for a in named)


def test_analyze_canary_app_mismatched_app_name_is_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A canary trace whose app name isn't the expected one must not vanish.

    Before #822 the fallback dropped any name other than prod, canary, or
    the literal "unknown", so an operator saw zero canary traffic while the
    canary was receiving it.
    """
    mlflow_stub = SimpleNamespace()
    mlflow_stub.get_experiment_by_name = lambda name: SimpleNamespace(experiment_id="0")
    fake_rows = [
        _trace_dict("my-app-canary-wrong-version", 80, status="ERROR"),
        _trace_dict("my-app-canary-wrong-version", 90),
    ]
    mlflow_stub.search_traces = lambda **_: fake_rows  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mlflow", mlflow_stub)

    report = analyze_canary_app(
        prod_app_name="my-app",
        canary_app_name="my-app-canary-feat-x",
        experiment="exp",
        lookback_hours=24,
    )

    canary = report.by_name("my-app-canary-feat-x")
    unknown = report.by_name("unknown")
    assert canary is not None and canary.requests == 0
    assert unknown is not None
    assert unknown.requests == 2
    assert unknown.errors == 1
    assert sum(a.requests for a in report.apps) == 2


def test_analyze_canary_app_returns_zero_buckets_when_no_traces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mlflow_stub = SimpleNamespace()
    # search_traces_for_experiment resolves the experiment name -> id first.
    mlflow_stub.get_experiment_by_name = lambda name: SimpleNamespace(experiment_id="0")
    mlflow_stub.search_traces = lambda **_: []  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mlflow", mlflow_stub)

    report = analyze_canary_app(
        prod_app_name="my-app",
        canary_app_name="my-app-canary-x",
        experiment="exp",
        lookback_hours=1,
    )
    # Still returns rows for both apps (with zeros) so the comparison
    # output reads as "0 vs 0" rather than collapsing.
    assert len(report.apps) == 2
    assert all(a.requests == 0 for a in report.apps)


def test_analyze_canary_app_handles_search_traces_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mlflow_stub = SimpleNamespace()
    # search_traces_for_experiment resolves the experiment name -> id first.
    mlflow_stub.get_experiment_by_name = lambda name: SimpleNamespace(experiment_id="0")

    def _raise(**_: Any) -> Any:
        raise RuntimeError("transient")

    mlflow_stub.search_traces = _raise  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mlflow", mlflow_stub)

    # A read failure must NOT collapse into a clean empty report (which reads
    # as "no errors observed" and could greenlight promoting a bad App). The
    # failure is surfaced as a RuntimeError that names the experiment and
    # chains the original cause.
    with pytest.raises(RuntimeError, match="search_traces failed") as exc_info:
        analyze_canary_app(
            prod_app_name="my-app", canary_app_name="my-app-canary-x",
            experiment="exp", lookback_hours=1,
        )

    assert "exp" in str(exc_info.value)
    assert isinstance(exc_info.value.__cause__, RuntimeError)
    assert "transient" in str(exc_info.value.__cause__)


# ---------------------------------------------------------------------------
# CLI dispatch — `apx canary deploy --target apps`
# ---------------------------------------------------------------------------


def test_cli_canary_deploy_apps_requires_canary_version(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_mock(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(
        main, ["canary", "deploy", "--target", "apps"],
    )
    assert result.exit_code != 0
    assert "--canary-version" in result.output




# NOTE: the old `test_cli_canary_promote_apps_dispatches_correctly` was removed
# in P2. It asserted the thin promote (bare `bundle deploy --target prod` +
# teardown). Promote is now gate-don't-mutate (resolve the canary UC manifest →
# verify HEAD == the soaked git SHA + clean tree → deploy prod via the shared
# faithful path → move @prod alias → teardown). That behavior is covered by the
# `*promote_apps*` tests in test_deploy_apps.py.


# NOTE: the old `test_cli_canary_rollback_apps_dispatches_correctly` was removed
# in P2. The CLI `canary rollback --target apps` is now gate-don't-mutate and
# UC-version-addressed (--to-version) instead of the thin --canary-version
# re-deploy. New behavior is covered by `*rollback_apps*` in test_deploy_apps.py.
# (The standalone library function `rollback_canary_app` is unchanged and still
# covered by its own function-level tests above.)


def test_cli_canary_analyze_apps_uses_experiment_from_pyproject(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stub mlflow before invoking.
    mlflow_stub = SimpleNamespace()
    # search_traces_for_experiment resolves the experiment name -> id first.
    mlflow_stub.get_experiment_by_name = lambda name: SimpleNamespace(experiment_id="0")
    mlflow_stub.search_traces = lambda **_: [  # type: ignore[attr-defined]
        _trace_dict("my-app", 100),
        _trace_dict("my-app-canary-x", 50),
    ]
    monkeypatch.setitem(sys.modules, "mlflow", mlflow_stub)

    # pyproject.toml provides the experiment fallback.
    (scaffold / "pyproject.toml").write_text(textwrap.dedent("""\
        [project]
        name = "test-app"

        [tool.apx]
        experiment = "/Workspace/Users/me/exp"
    """))

    runner = CliRunner()
    result = runner.invoke(
        main,
        ["canary", "analyze", "--target", "apps", "--canary-version", "x"],
    )
    assert result.exit_code == 0, result.output
    assert "my-app" in result.output
    assert "my-app-canary-x" in result.output


def test_cli_canary_analyze_apps_json_output(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mlflow_stub = SimpleNamespace()
    # search_traces_for_experiment resolves the experiment name -> id first.
    mlflow_stub.get_experiment_by_name = lambda name: SimpleNamespace(experiment_id="0")
    mlflow_stub.search_traces = lambda **_: [  # type: ignore[attr-defined]
        _trace_dict("my-app", 100),
    ]
    monkeypatch.setitem(sys.modules, "mlflow", mlflow_stub)
    (scaffold / "pyproject.toml").write_text(textwrap.dedent("""\
        [project]
        name = "test-app"

        [tool.apx]
        experiment = "/exp"
    """))

    runner = CliRunner()
    result = runner.invoke(
        main,
        ["canary", "analyze", "--target", "apps",
         "--canary-version", "x", "--format", "json"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["prod_app_name"] == "my-app"
    assert payload["canary_app_name"] == "my-app-canary-x"
    assert isinstance(payload["apps"], list)


def test_cli_canary_promote_apps_requires_canary_version(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_mock(monkeypatch)
    runner = CliRunner()
    result = runner.invoke(
        main, ["canary", "promote", "--target", "apps"],
    )
    assert result.exit_code != 0
    assert "--canary-version" in result.output


@pytest.fixture
def release_scaffold(scaffold: Path) -> Path:
    (scaffold / "pyproject.toml").write_text(
        '[project]\nname = "test-app"\n\n'
        '[tool.apx.deploy]\nregistered_model = "main.agents.my_app"\n'
    )
    return scaffold


@pytest.mark.parametrize("label_exists", [True, False])
def test_cli_promote_selects_requested_app_before_deploy_or_teardown(
    release_scaffold: Path, monkeypatch: pytest.MonkeyPatch, label_exists: bool,
) -> None:
    from apx_agent._apps_registry import CanaryManifest

    calls: dict[str, Any] = {"deploy": [], "teardown": []}

    def lookup(uc_name, *, app_name=None, profile=None):
        calls["lookup"] = {"uc_name": uc_name, "app_name": app_name, "profile": profile}
        if app_name == "my-app-canary-v1-2":
            return CanaryManifest("4", "requested-sha") if label_exists else None
        return CanaryManifest("9", "wrong-newer-sha")

    monkeypatch.setattr("apx_agent.find_latest_canary_version", lookup)
    monkeypatch.setattr("apx_agent.get_prod_alias_version", lambda uc, *, profile=None: "2")
    monkeypatch.setattr(
        "apx_agent._apps_registry._uc_registry_context", lambda profile=None: contextlib.nullcontext(),
    )

    def deploy(**kwargs):
        calls["deploy"].append(kwargs)
        return "10"

    def teardown(**kwargs):
        calls["teardown"].append(kwargs)
        return True

    monkeypatch.setattr("apx_agent.cli._apps_deploy_prod_at_commit", deploy)
    monkeypatch.setattr("apx_agent._canary_apps._teardown_canary", teardown)
    result = CliRunner().invoke(main, [
        "canary", "promote", "--canary-version", "v1.2", "--profile", "release", "--json",
    ])
    payload = json.loads(result.stdout)
    assert calls["lookup"] == {
        "uc_name": "main.agents.my_app", "app_name": "my-app-canary-v1-2", "profile": "release",
    }
    if label_exists:
        assert result.exit_code == 0, result.output
        assert payload["git_sha"] == "requested-sha"
        assert calls["deploy"][0]["expected_sha"] == "requested-sha"
        assert calls["teardown"][0]["canary_version"] == "v1.2"
    else:
        assert result.exit_code != 0
        assert payload["ok"] is False
        assert "my-app-canary-v1-2" in payload["error"]
        assert calls["deploy"] == []
        assert calls["teardown"] == []


def test_cli_status_forwards_profile_to_canary_lookup(
    release_scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--profile`` must reach the canary lookup, which accepts it — otherwise
    status reports the default workspace's canary under another profile."""
    from apx_agent._apps_registry import CanaryManifest

    seen: dict[str, Any] = {}
    def prod_version(uc, *, profile=None):
        seen["alias_profile"] = profile
        return "5"

    def version_sha(uc, v, *, profile=None):
        seen["sha_profile"] = profile
        return "prodsha123456"

    monkeypatch.setattr("apx_agent.get_prod_alias_version", prod_version)
    monkeypatch.setattr("apx_agent.get_version_git_sha", version_sha)

    def lookup(uc_name, *, app_name=None, profile=None):
        seen["lookup_profile"] = profile
        return CanaryManifest("8", "canarysha6789")

    monkeypatch.setattr("apx_agent.find_latest_canary_version", lookup)
    result = CliRunner().invoke(main, ["canary", "status", "--profile", "release", "--json"])
    assert result.exit_code == 0, result.output
    assert seen == {
        "lookup_profile": "release", "alias_profile": "release", "sha_profile": "release",
    }


def test_cli_history_lists_recorded_releases(
    release_scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_list(uc_name, *, profile=None):
        seen.update(uc_name=uc_name, profile=profile)
        return [
            {"version": "9", "app_name": "my-app-canary-v2", "role": "canary",
             "git_sha": "canary9sha0000", "bundle_target": "canary-v2",
             "git_dirty": "false", "lock_sha256": "lock9", "aliases": []},
            {"version": "8", "app_name": "my-app", "role": "prod",
             "git_sha": "prod8sha00000", "bundle_target": "prod",
             "git_dirty": "true", "lock_sha256": "lock8", "aliases": ["prod"]},
        ]

    monkeypatch.setattr("apx_agent._apps_registry.list_apps_releases", fake_list)
    result = CliRunner().invoke(main, ["canary", "history", "--profile", "release"])
    assert result.exit_code == 0, result.output
    assert seen == {"uc_name": "main.agents.my_app", "profile": "release"}
    # Newest first, with the recorded ledger facts an operator needs.
    assert result.output.index("version 9  my-app-canary-v2") < result.output.index("version 8  my-app")
    assert "canary9sha000" in result.output
    assert "@prod" in result.output
    assert "dirty" in result.output
    # The ledger is what deploy recorded, not a probe of the live App.
    assert "recorded" in result.output.lower()


def test_cli_history_json_payload(
    release_scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "apx_agent._apps_registry.list_apps_releases",
        lambda uc_name, *, profile=None: [
            {"version": "9", "app_name": "my-app", "role": "prod",
             "git_sha": "sha9", "bundle_target": "prod", "git_dirty": "false",
             "lock_sha256": "lock9", "aliases": ["prod"]},
        ],
    )
    result = CliRunner().invoke(main, ["canary", "history", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["uc_name"] == "main.agents.my_app"
    assert payload["releases"][0]["version"] == "9"
    assert payload["releases"][0]["aliases"] == ["prod"]


def test_cli_history_reports_empty_ledger(
    release_scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "apx_agent._apps_registry.list_apps_releases",
        lambda uc_name, *, profile=None: [],
    )
    result = CliRunner().invoke(main, ["canary", "history"])
    assert result.exit_code == 0, result.output
    assert "No Apps releases recorded" in result.output


def test_cli_history_surfaces_registry_failure(
    release_scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read failure must not render as an empty (clean-looking) history."""
    def _raise(uc_name, *, profile=None):
        raise RuntimeError("permission denied on main.agents.my_app")

    monkeypatch.setattr("apx_agent._apps_registry.list_apps_releases", _raise)
    result = CliRunner().invoke(main, ["canary", "history", "--json"])
    assert result.exit_code != 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert "permission denied" in payload["error"]


def test_cli_history_requires_uc_name(
    scaffold: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = CliRunner().invoke(main, ["canary", "history"])
    assert result.exit_code != 0
    assert "registered_model" in result.output


def test_deploy_canary_app_stamps_git_sha_tag(tmp_path: Path) -> None:
    """P1: when git_sha is provided, it lands as apx.apps.git_sha alongside role."""
    from apx_agent import _canary_apps

    yml = tmp_path / "databricks.yml"
    yml.write_text(
        "resources:\n  apps:\n    my-app:\n      name: my-app\n"
        "targets:\n  prod:\n    default: true\n"
    )
    seen: dict[str, Any] = {}

    def fake_deploy_fn(*, bundle_target, app_name_override, extra_version_tags):
        seen["tags"] = extra_version_tags

    _canary_apps.deploy_canary_app(
        cwd=tmp_path, bundle_key="my-app", base_app_name="my-app",
        canary_version="v42", traffic_hint=10, deploy_fn=fake_deploy_fn,
        git_sha="abc123def456",
    )
    assert seen["tags"] == {"apx.apps.role": "canary", "apx.apps.git_sha": "abc123def456"}


def test_deploy_canary_app_omits_git_sha_tag_when_none(tmp_path: Path) -> None:
    """P1: no git_sha → only the role tag (no empty/None git_sha tag)."""
    from apx_agent import _canary_apps

    yml = tmp_path / "databricks.yml"
    yml.write_text(
        "resources:\n  apps:\n    my-app:\n      name: my-app\n"
        "targets:\n  prod:\n    default: true\n"
    )
    seen: dict[str, Any] = {}

    def fake_deploy_fn(*, bundle_target, app_name_override, extra_version_tags):
        seen["tags"] = extra_version_tags

    _canary_apps.deploy_canary_app(
        cwd=tmp_path, bundle_key="my-app", base_app_name="my-app",
        canary_version="v42", traffic_hint=10, deploy_fn=fake_deploy_fn,
        git_sha=None,
    )
    assert seen["tags"] == {"apx.apps.role": "canary"}
    assert "apx.apps.git_sha" not in seen["tags"]


# ---------------------------------------------------------------------------
# _raise_if_deploy_failed — shared bundle deploy failure check
# ---------------------------------------------------------------------------


def test_raise_if_deploy_failed_zero_returncode_continues() -> None:
    assert _raise_if_deploy_failed(
        SimpleNamespace(returncode=0, stderr=""), "bundle deploy --target prod",
    ) is None


def test_raise_if_deploy_failed_missing_returncode_continues() -> None:
    assert _raise_if_deploy_failed(
        SimpleNamespace(stderr=""), "bundle deploy --target prod",
    ) is None


def test_raise_if_deploy_failed_nonzero_raises_with_stderr_repr() -> None:
    with pytest.raises(RuntimeError) as excinfo:
        _raise_if_deploy_failed(
            SimpleNamespace(returncode=1, stderr="boom"),
            "bundle deploy --target prod",
        )
    assert str(excinfo.value) == (
        "bundle deploy --target prod failed (exit 1). stderr: 'boom'"
    )


def test_raise_if_deploy_failed_hot_swap_message_shape() -> None:
    with pytest.raises(RuntimeError) as excinfo:
        _raise_if_deploy_failed(
            SimpleNamespace(returncode=2, stderr="nope"),
            "bundle deploy --target dev --var llm_endpoint_name=<new>",
        )
    assert str(excinfo.value) == (
        "bundle deploy --target dev --var llm_endpoint_name=<new> failed "
        "(exit 2). stderr: 'nope'"
    )
