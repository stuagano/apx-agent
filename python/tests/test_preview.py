"""Preview environments, stage 1 (#1317): naming, marker, routing, up/down, CI template."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import click
import pytest
import yaml
from click.testing import CliRunner

from apx_agent import AgentConfig, LlmAgent
from apx_agent import _preview as pv
from apx_agent._apps_authorization import AuthorizationPlan
from apx_agent.cli import main


@pytest.fixture(autouse=True)
def _no_ci_head_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    """GITHUB_HEAD_REF must not leak from the outer CI into branch-resolution tests."""
    monkeypatch.delenv("GITHUB_HEAD_REF", raising=False)

# ---------------------------------------------------------------------------
# project fixtures
# ---------------------------------------------------------------------------

_APPS_API_PYPROJECT = """\
[project]
name = "proof"
version = "0"

[tool.apx.deploy]
name = "proof"
backend = "apps_api"
entrypoint = "app"
"""

_NATIVE_PYPROJECT = """\
[project]
name = "proof"
version = "0"

[tool.apx.deploy]
name = "proof"
"""

_BUNDLE_YML = """\
bundle:
  name: proof

resources:
  apps:
    proof:
      name: proof-app
      source_code_path: ./.build
"""


def _apps_api_project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text(_APPS_API_PYPROJECT)
    return tmp_path


def _native_project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text(_NATIVE_PYPROJECT)
    (tmp_path / "agent.py").write_text("agent = None\n")
    return tmp_path


def _bundle_project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "proof"\nversion = "0"\n')
    (tmp_path / "databricks.yml").write_text(_BUNDLE_YML)
    return tmp_path


# ---------------------------------------------------------------------------
# slug and name derivation
# ---------------------------------------------------------------------------


def test_slugify_rules() -> None:
    assert pv.slugify_branch("Feature/Some_Long.Branch--Name") == "feature-some-long-branch-name"
    assert pv.slugify_branch("--weird__name--") == "weird-name"
    assert pv.slugify_branch("release-1.2.3") == "release-1-2-3"


def test_slugify_rejects_unusable_names() -> None:
    with pytest.raises(click.ClickException, match="no usable characters"):
        pv.slugify_branch("!!!")


def test_pr_number_names_the_app() -> None:
    names = pv.derive_preview_names("my-agent", pr=12)
    assert names.app_name == "pr-12"
    assert names.slug == "pr-12"
    assert not names.truncated


def test_pr_slug_tracks_the_branch_when_known() -> None:
    names = pv.derive_preview_names("my-agent", branch="feature/x", pr=12)
    assert names.app_name == "pr-12"
    assert names.slug == "feature-x"


def test_pr_must_be_positive() -> None:
    with pytest.raises(click.ClickException, match="positive"):
        pv.derive_preview_names("my-agent", pr=0)
    with pytest.raises(click.ClickException, match="--branch or --pr"):
        pv.derive_preview_names("my-agent")


def test_branch_form_length_and_charset() -> None:
    names = pv.derive_preview_names("my-agent", branch="fix/bug")
    assert names.app_name == "my-agent-fix-bug"
    assert not names.truncated
    for branch in ("fix/bug", "feature/Some_Long.Branch-Name", "x" * 80, "UPPER_case/MIX.ed"):
        derived = pv.derive_preview_names("my-agent", branch=branch).app_name
        assert len(derived) <= 30
        assert re.fullmatch(r"[a-z0-9][a-z0-9-]*[a-z0-9]", derived), derived


def test_truncation_appends_a_stable_hash_suffix() -> None:
    long_branch = "feature/" + "x" * 60
    names = pv.derive_preview_names("my-agent", branch=long_branch)
    assert names.truncated
    assert len(names.app_name) <= 30
    assert names.app_name.endswith(f"-{pv._stable_hash(long_branch)}")
    assert pv.derive_preview_names("my-agent", branch=long_branch) == names  # deterministic


def test_shared_prefix_long_branches_get_distinct_names() -> None:
    first = pv.derive_preview_names("my-agent", branch="feature/" + "x" * 60)
    second = pv.derive_preview_names("my-agent", branch="feature/" + "x" * 59 + "y")
    assert first.app_name != second.app_name
    assert first.truncated and second.truncated


def test_snake_case_base_app_is_sanitized() -> None:
    names = pv.derive_preview_names("my_agent", branch="fix/x")
    assert names.app_name == "my-agent-fix-x"


def test_digit_start_base_gets_a_letter_prefix() -> None:
    names = pv.derive_preview_names("123app", branch="fix/x")
    assert names.app_name[0].isalpha()
    assert len(names.app_name) <= 30


# ---------------------------------------------------------------------------
# marker and env injection
# ---------------------------------------------------------------------------


def test_marker_roundtrip() -> None:
    marker = pv.preview_marker("feature-x")
    assert marker == "[apx-preview branch=feature-x]"
    assert pv.is_preview_app(marker)
    assert pv.is_preview_app(f"{marker} some base description")
    assert not pv.is_preview_app("a production app")
    assert not pv.is_preview_app(None)


def test_env_pairs_inject_preview_vars_and_keep_caller_pairs() -> None:
    pairs = pv.preview_env_pairs("feature-x", ("CATALOG=dev", "GENIE_SPACE_ID=abc"))
    assert pairs == (
        "APX_PREVIEW=1",
        "APX_PREVIEW_BRANCH=feature-x",
        "CATALOG=dev",
        "GENIE_SPACE_ID=abc",
    )


def test_env_pairs_reject_reserved_names() -> None:
    with pytest.raises(click.ClickException, match="reserved"):
        pv.preview_env_pairs("feature-x", ("APX_PREVIEW=0",))
    with pytest.raises(click.ClickException, match="reserved"):
        pv.preview_env_pairs("feature-x", ("APX_PREVIEW_BRANCH=other",))


# ---------------------------------------------------------------------------
# branch resolution
# ---------------------------------------------------------------------------


def test_branch_resolution_prefers_explicit_then_ci_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_HEAD_REF", "ci/head-ref")
    assert pv.resolve_preview_branch("explicit/branch", cwd=tmp_path) == "explicit/branch"
    assert pv.resolve_preview_branch(None, cwd=tmp_path) == "ci/head-ref"


def test_branch_resolution_falls_back_to_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    monkeypatch.delenv("GITHUB_HEAD_REF", raising=False)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "checkout", "-q", "-b", "feature/local"], cwd=tmp_path, check=True)
    assert pv.resolve_preview_branch(None, cwd=tmp_path) == "feature/local"


def test_branch_resolution_errors_outside_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_HEAD_REF", raising=False)
    with pytest.raises(click.ClickException, match="--branch"):
        pv.resolve_preview_branch(None, cwd=tmp_path)


# ---------------------------------------------------------------------------
# route detection
# ---------------------------------------------------------------------------


def test_detect_route_apps_api(tmp_path: Path) -> None:
    route = pv.detect_preview_route(_apps_api_project(tmp_path))
    assert route.path == "apps_api"
    assert route.base_app_name == "proof"
    assert route.bundle_key is None


def test_detect_route_apps_api_honors_declared_app_name(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(_APPS_API_PYPROJECT + 'app_name = "mcp-proof"\n')
    route = pv.detect_preview_route(tmp_path)
    assert route.base_app_name == "mcp-proof"


def test_detect_route_bundle(tmp_path: Path) -> None:
    route = pv.detect_preview_route(_bundle_project(tmp_path))
    assert route.path == "bundle"
    assert route.base_app_name == "proof-app"
    assert route.bundle_key == "proof"


def test_detect_route_native_fails_clearly(tmp_path: Path) -> None:
    with pytest.raises(click.ClickException, match="unsupported on the Agent Bricks"):
        pv.detect_preview_route(_native_project(tmp_path))


def test_detect_route_durable_bundle_without_space_is_native(tmp_path: Path) -> None:
    (tmp_path / "databricks.yml").write_text(_BUNDLE_YML)
    with pytest.raises(click.ClickException, match="unsupported on the Agent Bricks"):
        pv.detect_preview_route(_native_project(tmp_path))


def test_detect_route_empty_project_errors(tmp_path: Path) -> None:
    with pytest.raises(click.ClickException, match="No deployable agent project"):
        pv.detect_preview_route(tmp_path)


def test_detect_route_reports_invalid_agent_config_cleanly(tmp_path: Path) -> None:
    """#1334: an inmemory session on a durable agent is a config error, not a traceback."""
    (tmp_path / "pyproject.toml").write_text(_APPS_API_PYPROJECT)
    (tmp_path / "agent.py").write_text(
        'from apx_agent import LlmAgent\n\nagent = LlmAgent(name="proof", model="demo", session={"type": "inmemory"})\n'
    )
    with pytest.raises(click.ClickException, match="Declared durable sessions require type='managed'"):
        pv.detect_preview_route(tmp_path)


# ---------------------------------------------------------------------------
# store capacity warning
# ---------------------------------------------------------------------------


def _bricks_with_stores(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    client = SimpleNamespace(
        memory_stores=SimpleNamespace(list=lambda: [SimpleNamespace(id=f"s-{i}") for i in range(count)])
    )
    monkeypatch.setattr(
        "databricks_agentkit._api_client._AgentBricksApiClient", lambda *a, **k: client
    )


def test_store_capacity_warning_thresholds(monkeypatch: pytest.MonkeyPatch) -> None:
    _bricks_with_stores(monkeypatch, 10)
    assert pv.store_capacity_warning(MagicMock()) is None
    _bricks_with_stores(monkeypatch, 46)
    warning = pv.store_capacity_warning(MagicMock())
    assert warning is not None and "46 of 50" in warning


def test_store_capacity_warning_is_best_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*a: Any, **k: Any) -> Any:
        raise RuntimeError("no api")

    monkeypatch.setattr("databricks_agentkit._api_client._AgentBricksApiClient", broken)
    assert pv.store_capacity_warning(MagicMock()) is None


# ---------------------------------------------------------------------------
# CLI: preview up
# ---------------------------------------------------------------------------


def _fake_ws(apps_get: Any) -> Any:
    ws = MagicMock()
    ws.apps.get.side_effect = apps_get
    return ws


def _patch_workspace(monkeypatch: pytest.MonkeyPatch, ws: Any) -> None:
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: ws)
    monkeypatch.setattr("apx_agent._preview.store_capacity_warning", lambda _ws: None)


def _no_deploy(kwargs: dict[str, Any]) -> Any:
    def fake(**captured: Any) -> str:
        kwargs.update(captured)
        return "https://preview.example.com"

    return fake


def test_up_dry_run_makes_no_workspace_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: (_ for _ in ()).throw(AssertionError("workspace client built during --dry-run")))
    monkeypatch.setattr("apx_agent.cli._deploy_apps", lambda **k: (_ for _ in ()).throw(AssertionError("deploy ran during --dry-run")))
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/Some_Long.Branch-Name", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "DRY RUN" in result.output
    derived = pv.derive_preview_names("proof", branch="feature/Some_Long.Branch-Name").app_name
    assert f"preview app: {derived}" in result.output
    assert len(derived) <= 30
    assert f"/Shared/apx-agent/{derived}/_state/dev.json" in result.output
    assert f"/Workspace/Users/<current-user>/apx_deployments/{derived}" in result.output
    assert "APX_PREVIEW_BRANCH" in result.output


def test_up_dry_run_json_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bundle_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(main, ["preview", "up", "--pr", "7", "--dry-run", "--json-output"])
    assert result.exit_code == 0, result.output
    plan = json.loads(result.output.strip().splitlines()[-1])
    assert plan["plan"] is True and plan["preview"] is True
    assert plan["app_name"] == "pr-7"
    assert plan["deployment_path"] == "bundle"
    assert plan["bundle_target"] == "preview-pr-7"
    assert plan["state_path"] == "/Shared/apx-agent/pr-7/_state/preview-pr-7.json"
    assert plan["env_keys"][:2] == ["APX_PREVIEW", "APX_PREVIEW_BRANCH"]


def test_up_apps_api_threads_override_marker_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from databricks.sdk.errors import NotFound

    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _patch_workspace(monkeypatch, _fake_ws(NotFound("proof-feature-x")))
    captured: dict[str, Any] = {}
    monkeypatch.setattr("apx_agent.cli._deploy_apps", _no_deploy(captured))
    result = CliRunner().invoke(
        main, ["preview", "up", "--branch", "feature/x", "--profile", "ci", "--env", "CATALOG=dev"]
    )
    assert result.exit_code == 0, result.output
    assert captured["app_name_override"] == "proof-feature-x"
    assert captured["bundle_target"] == "dev"
    description = captured["description_override"]
    assert description.startswith("[apx-preview branch=feature-x]")
    env = captured["env_pairs"]
    assert env[:2] == ("APX_PREVIEW=1", "APX_PREVIEW_BRANCH=feature-x")
    assert "CATALOG=dev" in env
    # No per-preview store: the preview binds the base stores; nothing re-points them.
    assert not any(pair.startswith(("AGENT_MEMORY_STORE=", "AGENT_SESSION_STORE=")) for pair in env)


def test_up_refuses_to_overwrite_a_non_preview_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    existing = SimpleNamespace(name="proof-feature-x", description="the production app")
    _patch_workspace(monkeypatch, _fake_ws(lambda name: existing))
    monkeypatch.setattr(
        "apx_agent.cli._deploy_apps",
        lambda **k: (_ for _ in ()).throw(AssertionError("deploy ran despite the collision")),
    )
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--profile", "ci"])
    assert result.exit_code != 0
    assert "refusing to overwrite" in result.output


def test_up_redeploys_over_an_existing_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    existing = SimpleNamespace(name="proof-feature-x", description=pv.preview_marker("feature-x"))
    _patch_workspace(monkeypatch, _fake_ws(lambda name: existing))
    captured: dict[str, Any] = {}
    monkeypatch.setattr("apx_agent.cli._deploy_apps", _no_deploy(captured))
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--profile", "ci"])
    assert result.exit_code == 0, result.output
    assert captured["app_name_override"] == "proof-feature-x"


def test_up_apps_api_requires_profile_before_any_workspace_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: (_ for _ in ()).throw(AssertionError("workspace client built without --profile")))
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x"])
    assert result.exit_code != 0
    assert "explicit --profile" in result.output


def test_up_native_path_fails_before_any_workspace_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _native_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: (_ for _ in ()).throw(AssertionError("workspace client built for a native project")))
    monkeypatch.setattr("apx_agent.cli._deploy_apps", lambda **k: (_ for _ in ()).throw(AssertionError("deploy ran for a native project")))
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--profile", "ci"])
    assert result.exit_code != 0
    assert "unsupported on the Agent Bricks" in result.output


def test_up_bundle_uses_a_throwaway_target_and_restores_yml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from databricks.sdk.errors import NotFound

    _bundle_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _patch_workspace(monkeypatch, _fake_ws(NotFound("proof-app-fix-x")))
    original = (tmp_path / "databricks.yml").read_bytes()
    captured: dict[str, Any] = {}

    def fake_deploy(**kwargs: Any) -> str:
        captured.update(kwargs)
        doc = yaml.safe_load((tmp_path / "databricks.yml").read_text())
        target = kwargs["bundle_target"]
        override = doc["targets"][target]["resources"]["apps"]["proof"]
        captured["_target_name"] = override["name"]
        captured["_target_description"] = override["description"]
        return "https://preview.example.com"

    monkeypatch.setattr("apx_agent.cli._deploy_apps", fake_deploy)
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "fix/x"])
    assert result.exit_code == 0, result.output
    assert captured["bundle_target"] == "preview-fix-x"
    assert captured["app_name_override"] == "proof-app-fix-x"
    assert captured["_target_name"] == "proof-app-fix-x"
    assert captured["_target_description"].startswith("[apx-preview branch=fix-x]")
    assert (tmp_path / "databricks.yml").read_bytes() == original


# ---------------------------------------------------------------------------
# CLI: preview down
# ---------------------------------------------------------------------------


def test_down_is_idempotent_when_the_app_is_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from databricks.sdk.errors import NotFound

    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _patch_workspace(monkeypatch, _fake_ws(NotFound("proof-feature-x")))
    monkeypatch.setattr(
        "apx_agent._agentbricks_deploy.cleanup_app_runtime",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("cleanup ran for a missing app")),
    )
    deleted: list[tuple[str, str]] = []
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda ws, app, target: deleted.append((app, target)))
    first = CliRunner().invoke(main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"])
    assert first.exit_code == 0, first.output
    assert "nothing to do" in first.output
    second = CliRunner().invoke(main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"])
    assert second.exit_code == 0, second.output
    assert "nothing to do" in second.output
    assert deleted == [("proof-feature-x", "dev"), ("proof-feature-x", "dev")]


def test_down_refuses_an_app_without_the_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    existing = SimpleNamespace(name="proof-feature-x", description="the production app")
    _patch_workspace(monkeypatch, _fake_ws(lambda name: existing))
    monkeypatch.setattr(
        "apx_agent._agentbricks_deploy.cleanup_app_runtime",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("cleanup ran for a non-preview app")),
    )
    result = CliRunner().invoke(main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"])
    assert result.exit_code != 0
    assert "refusing to delete" in result.output


def test_down_tears_down_a_preview_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    existing = SimpleNamespace(name="proof-feature-x", description=pv.preview_marker("feature-x"))
    ws = _fake_ws(lambda name: existing)
    _patch_workspace(monkeypatch, ws)
    cleaned: list[str] = []
    monkeypatch.setattr(
        "apx_agent._agentbricks_deploy.cleanup_app_runtime",
        lambda ws, name, *, native=False: cleaned.append(name) or True,
    )
    deleted_state: list[tuple[str, str]] = []
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda ws, app, target: deleted_state.append((app, target)))
    result = CliRunner().invoke(main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"])
    assert result.exit_code == 0, result.output
    assert cleaned == ["proof-feature-x"]
    ws.apps.delete.assert_called_once_with("proof-feature-x")
    assert deleted_state == [("proof-feature-x", "dev")]
    assert "destroyed preview proof-feature-x" in result.output


def test_down_json_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    existing = SimpleNamespace(name="pr-9", description=pv.preview_marker("pr-9"))
    ws = _fake_ws(lambda name: existing)
    _patch_workspace(monkeypatch, ws)
    monkeypatch.setattr("apx_agent._agentbricks_deploy.cleanup_app_runtime", lambda *a, **k: True)
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda *a: None)
    result = CliRunner().invoke(main, ["preview", "down", "--pr", "9", "--profile", "ci", "--yes", "--json-output"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload == {
        "ok": True, "app_name": "pr-9", "bundle_target": "dev",
        "destroyed": True, "nothing_to_do": False,
    }


# ---------------------------------------------------------------------------
# #1341: an already-gone app reports "nothing to do", not "destroyed"
# ---------------------------------------------------------------------------


def test_down_reports_nothing_to_do_when_cleanup_finds_the_app_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """apps.get still returns the just-deleted app; cleanup finds nothing left."""
    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    existing = SimpleNamespace(name="proof-feature-x", description=pv.preview_marker("feature-x"))
    ws = _fake_ws(lambda name: existing)
    _patch_workspace(monkeypatch, ws)
    monkeypatch.setattr("apx_agent._agentbricks_deploy.cleanup_app_runtime", lambda *a, **k: False)
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda *a: None)
    result = CliRunner().invoke(main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"])
    assert result.exit_code == 0, result.output
    assert "nothing to do: no preview app proof-feature-x (dev)" in result.output
    assert "destroyed preview" not in result.output
    ws.apps.delete.assert_not_called()


def test_down_nothing_to_do_json_output_when_the_app_is_already_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    existing = SimpleNamespace(name="proof-feature-x", description=pv.preview_marker("feature-x"))
    ws = _fake_ws(lambda name: existing)
    _patch_workspace(monkeypatch, ws)
    monkeypatch.setattr("apx_agent._agentbricks_deploy.cleanup_app_runtime", lambda *a, **k: False)
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda *a: None)
    result = CliRunner().invoke(
        main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes", "--json-output"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload == {
        "ok": True, "app_name": "proof-feature-x", "bundle_target": "dev",
        "destroyed": False, "nothing_to_do": True,
    }
    ws.apps.delete.assert_not_called()


def test_down_treats_a_deleting_app_as_already_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A just-deleted app is often still returned mid-teardown (compute DELETING)."""
    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    existing = SimpleNamespace(
        name="proof-feature-x", description=pv.preview_marker("feature-x"),
        compute_status=SimpleNamespace(state="DELETING"),
    )
    ws = _fake_ws(lambda name: existing)
    _patch_workspace(monkeypatch, ws)
    monkeypatch.setattr(
        "apx_agent._agentbricks_deploy.cleanup_app_runtime",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("cleanup ran for a deleting app")),
    )
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda *a: None)
    result = CliRunner().invoke(main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"])
    assert result.exit_code == 0, result.output
    assert "nothing to do: no preview app proof-feature-x (dev)" in result.output
    ws.apps.delete.assert_not_called()


# ---------------------------------------------------------------------------
# #1340: preview down removes the preview app's agent-registry rows
# ---------------------------------------------------------------------------


def _registry_harness(monkeypatch: pytest.MonkeyPatch, ws: Any, *, tables_exist: bool = True) -> list[str]:
    """Record the SQL the registry cleanup runs; tables live in example_catalog.apx."""
    statements: list[str] = []

    def fake_sql(ws_arg: Any, statement: str, **kwargs: Any) -> list[dict[str, Any]]:
        statements.append(statement)
        if "current_catalog()" in statement:
            return [{"catalog": "example_catalog"}]
        return []

    monkeypatch.setattr("apx_agent._sql.run_sql", fake_sql)
    ws.config.host = "https://example-workspace.cloud.databricks.com"
    ws.tables.exists.return_value = SimpleNamespace(table_exists=tables_exist)
    return statements


def test_down_unregisters_the_preview_app_and_never_drops_the_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    existing = SimpleNamespace(name="proof-feature-x", description=pv.preview_marker("feature-x"))
    ws = _fake_ws(lambda name: existing)
    _patch_workspace(monkeypatch, ws)
    monkeypatch.setattr("apx_agent._agentbricks_deploy.cleanup_app_runtime", lambda *a, **k: True)
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda *a: None)
    statements = _registry_harness(monkeypatch, ws)
    result = CliRunner().invoke(main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"])
    assert result.exit_code == 0, result.output
    agent_id = "proof_feature_x_example_workspace"
    assert f"DELETE FROM example_catalog.apx.agent_registry WHERE agent_id = '{agent_id}'" in statements
    assert f"DELETE FROM example_catalog.apx.agent_tools WHERE agent_id = '{agent_id}'" in statements
    # The shared <catalog>.apx schema and its tables are never dropped.
    assert not any(statement.lstrip().upper().startswith("DROP") for statement in statements)
    assert "# registry: removed proof-feature-x" in result.output


def test_down_skips_registry_cleanup_when_the_tables_do_not_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Down when nothing was ever recorded (or a second down) exits 0."""
    from databricks.sdk.errors import NotFound

    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    ws = _fake_ws(NotFound("proof-feature-x"))  # the app is already gone
    _patch_workspace(monkeypatch, ws)
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda *a: None)
    statements = _registry_harness(monkeypatch, ws, tables_exist=False)
    result = CliRunner().invoke(main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"])
    assert result.exit_code == 0, result.output
    assert "nothing to do" in result.output
    assert not any(statement.startswith("DELETE") for statement in statements)


def test_down_registry_cleanup_failure_warns_without_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    existing = SimpleNamespace(name="proof-feature-x", description=pv.preview_marker("feature-x"))
    ws = _fake_ws(lambda name: existing)
    _patch_workspace(monkeypatch, ws)
    monkeypatch.setattr("apx_agent._agentbricks_deploy.cleanup_app_runtime", lambda *a, **k: True)
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda *a: None)
    _registry_harness(monkeypatch, ws)

    def failing_sql(ws_arg: Any, statement: str, **kwargs: Any) -> list[dict[str, Any]]:
        if statement.startswith("DELETE"):
            raise RuntimeError("boom")
        if "current_catalog()" in statement:
            return [{"catalog": "example_catalog"}]
        return []

    monkeypatch.setattr("apx_agent._sql.run_sql", failing_sql)
    result = CliRunner().invoke(main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"])
    assert result.exit_code == 0, result.output
    assert "destroyed preview proof-feature-x" in result.output
    assert "# warning: could not remove proof-feature-x from the agent registry" in result.output


# ---------------------------------------------------------------------------
# #1343: preview up runs the deploy's agent.toml preflight before providers
# ---------------------------------------------------------------------------


def test_up_fails_agent_toml_preflight_before_providers_prepare(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bad [auth.user] fails before any provider creates workspace objects."""
    _apps_api_project(tmp_path)
    (tmp_path / "agent.py").write_text(
        "from apx_agent import Agent, Dependencies\n"
        "def whoami(ws: Dependencies.UserClient) -> str:\n"
        '    """Needs the calling user."""\n'
        "    return ws.current_user.me().user_name\n"
        'agent = Agent(name="proof", tools=[whoami])\n'
    )
    (tmp_path / "agent.toml").write_text(
        'schema_version = 1\n\n[agent]\nframework = "langgraph"\nserver = "agentbricks"\n\n'
        "[auth.user]\nrequired = false\nadditional_api_scopes = []\n"
    )
    monkeypatch.chdir(tmp_path)
    import sys

    monkeypatch.delitem(sys.modules, "agent", raising=False)  # don't reuse another test's agent.py
    prepare_calls: list[str] = []
    spy = SimpleNamespace(
        name="spy",
        env=lambda ctx: {},
        plan=lambda ctx: "spy plan",
        down_plan=lambda ctx: "spy down plan",
        prepare=lambda ctx, ws: prepare_calls.append("prepare") or {},
        up=lambda ctx, ws: None,
        down=lambda ctx, ws: None,
    )
    monkeypatch.setattr("apx_agent._preview.PREVIEW_RESOURCE_PROVIDERS", [spy])
    monkeypatch.setattr(
        "databricks.sdk.WorkspaceClient",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("workspace client built before the preflight")),
    )
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--profile", "ci"])
    assert result.exit_code != 0
    assert "tools need a request user" in result.output
    assert "required = true" in result.output
    assert prepare_calls == []


def test_up_preflight_skips_projects_without_agent_toml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No agent.toml: the deploy check only warns, so preview up proceeds."""
    from databricks.sdk.errors import NotFound

    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _patch_workspace(monkeypatch, _fake_ws(NotFound("proof-feature-x")))
    captured: dict[str, Any] = {}
    monkeypatch.setattr("apx_agent.cli._deploy_apps", _no_deploy(captured))
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--profile", "ci"])
    assert result.exit_code == 0, result.output
    assert captured["app_name_override"] == "proof-feature-x"


# ---------------------------------------------------------------------------
# deploy layer: the preview name flows everywhere, stores stay shared
# ---------------------------------------------------------------------------


class _Wait:
    def __init__(self, value: Any) -> None:
        self.value = value

    def result(self) -> Any:
        return self.value


def _deploy_harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Mocked-workspace deploy harness, same seams as test_apps_api_deploy."""
    from databricks.sdk.errors import NotFound
    from databricks.sdk.service.workspace import ObjectType

    (tmp_path / "pyproject.toml").write_text('[project]\nname = "proof"\n')
    (tmp_path / "agent.py").write_text("agent = None\n")
    (tmp_path / "prompts.py").write_text("PROMPT = 'hi'\n")
    state: dict[str, Any] = {"app": None, "calls": []}
    ws = MagicMock()
    ws.workspace.get_status.return_value = SimpleNamespace(object_type=ObjectType.FILE)

    def get_app(name: str) -> Any:
        state["calls"].append("apps.get")
        if state["app"] is None:
            raise NotFound(name)
        return state["app"]

    def create_app(app: Any, **kwargs: Any) -> _Wait:
        state["calls"].append("apps.create")
        state["created"] = app
        state["app"] = SimpleNamespace(
            name=app.name, space=None, description=app.description,
            service_principal_client_id="sp-1",
            compute_status=SimpleNamespace(state="ACTIVE"),
        )
        return _Wait(state["app"])

    ws.apps.get.side_effect = get_app
    ws.apps.create.side_effect = create_app
    ws.apps.create_update.side_effect = lambda *a, **k: _Wait(SimpleNamespace())
    ws.current_user.me.return_value = SimpleNamespace(user_name="me@example.com")
    bricks = MagicMock()
    bricks.workspace_client = ws

    def get_session(name: str) -> None:
        raise NotFound(name)

    bricks.get_session_store.side_effect = get_session
    bricks.create_session_store.side_effect = lambda name, **k: state["calls"].append(("session.create", name))
    monkeypatch.setattr("databricks_agentkit._api_client._AgentBricksApiClient", lambda *a, **k: bricks)
    monkeypatch.setattr(
        "databricks_agentbricks.clients.managed_runtime_store.get_or_create_backend",
        lambda client, app_name, principal: state["calls"].append(("runtime", app_name))
        or SimpleNamespace(branch="b", database_id="db", username="sp-1"),
    )
    monkeypatch.setattr(
        "apx_agent.cli._ensure_experiment_id",
        lambda profile, app_name, target, env_value: state["calls"].append(("experiment", app_name, target)) or "exp-1",
    )
    monkeypatch.setattr("apx_agent.cli._grant_experiment_to_sp", lambda *a, **k: True)
    monkeypatch.setattr("apx_agent.cli._grant_trace_uc_tables_to_sp", lambda *a, **k: True)
    monkeypatch.setattr("apx_agent.cli._ensure_apx_wheel", lambda cwd: None)
    monkeypatch.setattr(
        "apx_agent.cli._stage_build_manifest",
        lambda build, wheel: (build / "pyproject.toml").write_text("[project]\nname = \"proof\"\n"),
    )
    monkeypatch.setattr("apx_agent.cli._poll_app_ready", lambda *a, **k: {"url": "https://proof"})
    monkeypatch.setattr("apx_agent.cli._check_readyz", lambda *a, **k: (True, {"durable": True}))
    monkeypatch.setattr(
        "apx_agent.cli._check_native_execution", lambda *a, **k: SimpleNamespace(completed=True, detail="ok")
    )
    monkeypatch.setattr("apx_agent.cli._register_apps_manifest_step", lambda **k: "1")
    monkeypatch.setattr("apx_agent.cli._maybe_write_deploy_state", lambda **k: True)
    monkeypatch.setattr(
        "apx_agent.cli._run_databricks_cmd",
        lambda args, profile=None: state["calls"].append(tuple(args)) or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    def provision_memory(ws: Any, name: str, **kwargs: Any) -> str:
        state["calls"].append(("memory.provision", name))
        return f"memory {name}"

    monkeypatch.setattr("apx_agent._memory_managed.provision_managed_memory", provision_memory)
    return {"project": tmp_path, "ws": ws, "state": state}


def _preview_config() -> AgentConfig:
    return AgentConfig(
        name="proof", target="durable_agent_server",
        deploy={"backend": "apps_api", "entrypoint": "app"},
        session={"type": "managed", "store_name": "proof-sessions"},
        memory={"type": "managed", "store_name": "proof-memory"},
    )


def _run_preview_deploy(box: dict[str, Any], *, app_name: str, override: str | None, description: str | None) -> None:
    from apx_agent._agent_toml import write_agent_toml
    from apx_agent._apps_api_deploy import deploy_apps_api

    config = _preview_config()
    agent = LlmAgent(name="proof")
    plan = AuthorizationPlan((), (), (), ("sql",), ())
    write_agent_toml(box["project"], config, plan, agent)
    deploy_apps_api(
        cwd=box["project"], agent=agent, config=config, plan=plan,
        family_permissions=SimpleNamespace(can_use_groups=(), can_manage_groups=()), workspace=box["ws"],
        profile="chosen", bundle_target="dev", app_name=app_name, auto_experiment=True,
        auto_build_wheel=False, readyz_gate=True, register_uc=False, uc_name=None,
        module="agent:agent", no_run=False, vars=(),
        env_pairs=("APX_PREVIEW=1", "APX_PREVIEW_BRANCH=feature-x"),
        secret_env_pairs=(), app_name_override=override, description_override=description,
        json_output=False, extra_version_tags={}, poll_timeout_seconds=1, readyz_attempts=1,
        pin=SimpleNamespace(), log=lambda message: None,
    )


def test_deploy_apps_api_deploys_under_the_preview_name(_deploy_box: dict[str, Any]) -> None:
    marker = pv.preview_marker("feature-x")
    _run_preview_deploy(_deploy_box, app_name="proof-pr-7", override="proof-pr-7", description=marker)
    state = _deploy_box["state"]
    created = state["created"]
    assert created.name == "proof-pr-7"
    assert created.description.startswith("[apx-preview branch=feature-x]")
    # Everything keyed off the app name follows the preview name.
    assert ("runtime", "proof-pr-7") in state["calls"]
    assert ("experiment", "proof-pr-7", "dev") in state["calls"]
    assert ("apps", "deploy", "proof-pr-7", "--source-code-path", "/Workspace/Users/me@example.com/apx_deployments/proof-pr-7") in state["calls"]
    # The shared base store is provisioned (get-or-create); no per-preview store.
    assert ("memory.provision", "proof-memory") in state["calls"]
    assert not any(call == ("memory.provision", "proof-pr-7") for call in state["calls"])
    app_yaml = yaml.safe_load((_deploy_box["project"] / ".build" / "app.yaml").read_text())
    env = {entry["name"]: entry["value"] for entry in app_yaml["env"]}
    assert env["APX_PREVIEW"] == "1"
    assert env["APX_PREVIEW_BRANCH"] == "feature-x"
    assert env["AGENT_MEMORY_STORE"] == "proof-memory"


def test_deploy_apps_api_still_refuses_a_mismatched_override(_deploy_box: dict[str, Any]) -> None:
    with pytest.raises(click.ClickException, match="cannot rename it"):
        _run_preview_deploy(_deploy_box, app_name="proof", override="other", description=None)
    assert _deploy_box["state"]["calls"] == []


@pytest.fixture(name="_deploy_box")
def _deploy_box_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return _deploy_harness(tmp_path, monkeypatch)


# ---------------------------------------------------------------------------
# CI template
# ---------------------------------------------------------------------------


def test_preview_env_template_renders_valid_yaml_with_the_right_triggers() -> None:
    from apx_agent._ci_templates import render_github_workflows

    workflows = render_github_workflows("demo_agent")
    assert "preview-env.yml" in workflows
    doc = yaml.safe_load(workflows["preview-env.yml"])
    triggers = doc[True]["pull_request"]["types"]  # YAML 1.1 parses `on:` as True
    assert triggers == ["opened", "synchronize", "reopened", "closed"]
    assert doc["jobs"]["up"]["if"] == "github.event.action != 'closed'"
    assert doc["jobs"]["down"]["if"] == "github.event.action == 'closed'"
    assert "preview-${{ github.event.pull_request.number }}" == doc["concurrency"]["group"]
    # contents: write so `preview promote` can push the pin-bump PR branch (merged PRs only)
    assert doc["permissions"] == {"contents": "write", "pull-requests": "write"}


def test_preview_env_template_runs_up_and_down_and_comments_the_url() -> None:
    from apx_agent._ci_templates import render_github_workflows

    body = render_github_workflows("demo_agent")["preview-env.yml"]
    assert "apx-agent preview up --pr" in body
    assert "apx-agent preview down --pr" in body
    assert "gh pr comment" in body


def test_preview_env_template_promotes_only_when_merged() -> None:
    """#1319: merged PRs run promote-then-down; closed-unmerged run down only."""
    from apx_agent._ci_templates import render_github_workflows

    def runs(step: dict[str, Any], needle: str) -> bool:
        run = step.get("run")
        return isinstance(run, str) and needle in run

    doc = yaml.safe_load(render_github_workflows("demo_agent")["preview-env.yml"])
    down_steps = doc["jobs"]["down"]["steps"]
    promote = [step for step in down_steps if runs(step, "preview promote")]
    tear_down = [step for step in down_steps if runs(step, "preview down")]
    assert len(promote) == 1 and len(tear_down) == 1
    assert promote[0]["if"] == "github.event.pull_request.merged == true"
    assert down_steps.index(promote[0]) < down_steps.index(tear_down[0])
    assert tear_down[0]["if"] == "always()"  # teardown runs even when promote fails
    # the up job is untouched: open/synchronize/reopened still only `preview up`
    up_steps = doc["jobs"]["up"]["steps"]
    assert not any(runs(step, "promote") for step in up_steps)


def test_preview_env_template_uses_only_documented_secrets() -> None:
    from apx_agent._ci_templates import render_github_workflows

    body = render_github_workflows("demo_agent")["preview-env.yml"]
    secrets = set(re.findall(r"secrets\.([A-Z_]+)", body))
    assert secrets <= {
        "DATABRICKS_HOST_STAGING",
        "DATABRICKS_CLIENT_ID_STAGING",
        "DATABRICKS_CLIENT_SECRET_STAGING",
        "FRAMEWORK_REPO_TOKEN",
        "GITHUB_TOKEN",
    }
