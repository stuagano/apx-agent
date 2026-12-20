"""Preview environments, stage 2 (#1318): Lakebase copy-on-write data branches."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import click
import pytest
from click.testing import CliRunner

from apx_agent import _preview as pv
from apx_agent import _preview_lakebase as lb
from apx_agent.cli import main


@pytest.fixture(autouse=True)
def _clean_ci_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """CI/TTY guards must see a local shell: no CI markers, no head-ref leak."""
    for var in ("CI", "GITHUB_ACTIONS", "GITHUB_HEAD_REF"):
        monkeypatch.delenv(var, raising=False)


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

_LAKEBASE_PYPROJECT = """\
[project]
name = "proof"
version = "0"

[tool.apx.deploy]
name = "proof"
backend = "apps_api"
entrypoint = "app"

[tool.apx.preview]
lakebase_projects = ["proof-db"]
"""

_LAKEBASE_AGENT_PY = """\
from apx_agent import LlmAgent

agent = LlmAgent(
    name="proof",
    memory={"type": "lakebase", "host": "${LAKEBASE_HOST}", "database": "proof",
            "embedding_model": "m", "embedding_dim": 4},
)
"""


def _apps_api_project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text(_APPS_API_PYPROJECT)
    return tmp_path


def _lakebase_project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text(_LAKEBASE_PYPROJECT)
    (tmp_path / "agent.py").write_text(_LAKEBASE_AGENT_PY)
    return tmp_path


def _ctx(cwd: Path, *, slug: str = "feature-x", ttl: int = 86400) -> pv.PreviewContext:
    return pv.PreviewContext(
        base_app_name="proof", app_name="proof-feature-x", slug=slug,
        branch="feature/x", pr=None, bundle_target="dev", profile="ci",
        cwd=cwd, branch_ttl_seconds=ttl,
    )


_PROVIDER = lb.LakebaseBranchProvider()


# ---------------------------------------------------------------------------
# fake postgres client (injected — no live workspace)
# ---------------------------------------------------------------------------


def _branch(name: str, *, default: bool = False, protected: bool = False) -> Any:
    return SimpleNamespace(
        name=name, status=SimpleNamespace(default=default, is_protected=protected),
    )


def _endpoint(host: str | None, *, read_write: bool = True) -> Any:
    from databricks.sdk.service.postgres import EndpointType

    etype = EndpointType.ENDPOINT_TYPE_READ_WRITE if read_write else EndpointType.ENDPOINT_TYPE_READ_ONLY
    return SimpleNamespace(
        spec=SimpleNamespace(endpoint_type=etype),
        status=SimpleNamespace(
            endpoint_type=etype,
            hosts=SimpleNamespace(host=host) if host is not None else None,
        ),
    )


def _op(result: Any = None) -> Any:
    return SimpleNamespace(wait=lambda: result)


def _fake_postgres(
    *,
    existing: Any = None,
    source: str = "projects/proof-db/branches/main",
    host: str = "ep-branch.example.com",
) -> Any:
    from databricks.sdk.errors import NotFound

    pg = MagicMock(name="postgres")
    if existing is None:
        pg.get_branch.side_effect = NotFound("no such branch")
    else:
        pg.get_branch.return_value = existing
    pg.list_branches.side_effect = lambda parent: iter([_branch(source, default=True)])
    pg.create_branch.return_value = _op(_branch("created"))
    pg.delete_branch.return_value = _op()
    pg.list_endpoints.side_effect = lambda parent: iter([_endpoint(host)])
    return pg


# ---------------------------------------------------------------------------
# TTL parsing and resolution
# ---------------------------------------------------------------------------


def test_parse_ttl_accepts_units() -> None:
    assert lb.parse_branch_ttl("36h") == 36 * 3600
    assert lb.parse_branch_ttl("2d") == 2 * 86400
    assert lb.parse_branch_ttl("30d") == 30 * 86400
    assert lb.parse_branch_ttl(" 45m ") == 45 * 60


def test_parse_ttl_rejects_over_the_30_day_maximum() -> None:
    with pytest.raises(click.ClickException, match="30-day"):
        lb.parse_branch_ttl("31d")
    with pytest.raises(click.ClickException, match="30-day"):
        lb.parse_branch_ttl("721h")


def test_parse_ttl_rejects_garbage_and_zero() -> None:
    with pytest.raises(click.ClickException, match="Invalid branch TTL"):
        lb.parse_branch_ttl("soon")
    with pytest.raises(click.ClickException, match="positive"):
        lb.parse_branch_ttl("0h")


def test_resolve_branch_ttl_precedence(tmp_path: Path) -> None:
    _apps_api_project(tmp_path)
    assert lb.resolve_branch_ttl("36h", tmp_path) == 36 * 3600  # flag wins
    assert lb.resolve_branch_ttl(None, tmp_path) == lb.DEFAULT_BRANCH_TTL_SECONDS
    assert lb.DEFAULT_BRANCH_TTL_SECONDS == 24 * 3600  # documented default


def test_resolve_branch_ttl_reads_tool_apx_preview(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        _APPS_API_PYPROJECT + '\n[tool.apx.preview]\nbranch_ttl = "2d"\n'
    )
    assert lb.resolve_branch_ttl(None, tmp_path) == 2 * 86400
    assert lb.resolve_branch_ttl("12h", tmp_path) == 12 * 3600  # flag still wins


def test_resolve_branch_ttl_rejects_a_non_string_table_value(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        _APPS_API_PYPROJECT + "\n[tool.apx.preview]\nbranch_ttl = 36\n"
    )
    with pytest.raises(click.ClickException, match="must be a string"):
        lb.resolve_branch_ttl(None, tmp_path)


# ---------------------------------------------------------------------------
# branch id derivation
# ---------------------------------------------------------------------------


def test_branch_id_charset_and_length() -> None:
    assert lb.branch_id_for_slug("feature-x") == "preview-feature-x"
    assert lb.branch_id_for_slug("pr-42") == "preview-pr-42"
    for slug in ("feature-x", "pr-42", "release-1-2-3", "x" * 80):
        branch_id = lb.branch_id_for_slug(slug)
        assert 1 <= len(branch_id) <= 63
        assert branch_id[0].isalpha() and branch_id[0].islower()
        assert branch_id == branch_id.lower()
        assert all(ch.isalnum() or ch == "-" for ch in branch_id)


def test_branch_id_truncation_is_stable_and_distinct() -> None:
    long_slug = "feature-" + "x" * 80
    branch_id = lb.branch_id_for_slug(long_slug)
    assert len(branch_id) == 63
    assert branch_id == lb.branch_id_for_slug(long_slug)  # deterministic
    other = lb.branch_id_for_slug("feature-" + "x" * 79 + "y")
    assert other != branch_id  # shared prefix still gets a distinct hash suffix


# ---------------------------------------------------------------------------
# declared-Lakebase detection
# ---------------------------------------------------------------------------


def test_provider_is_registered() -> None:
    assert any(p.name == "lakebase-branch" for p in pv.PREVIEW_RESOURCE_PROVIDERS)


def test_targets_from_store_config_and_preview_table(tmp_path: Path) -> None:
    _lakebase_project(tmp_path)
    targets = lb.resolve_lakebase_targets(tmp_path)
    assert targets.projects == ("proof-db",)
    assert targets.host_env_vars == ("LAKEBASE_HOST",)
    assert targets.stores_declared
    assert targets.literal_hosts == ()


def test_targets_from_static_lakebase_instance_specs(tmp_path: Path) -> None:
    _apps_api_project(tmp_path)
    (tmp_path / "agent.py").write_text(
        "from apx_agent import ResourceSpec, build_tool\n"
        "tool = build_tool(lambda q: q, name='lb', description='d',\n"
        "                  resources=[ResourceSpec('lakebase_instance', 'lb-x')])\n"
        "other = ResourceSpec(kind='lakebase_instance', identifier='lb-y')\n"
        "skip = ResourceSpec('sql_warehouse', 'abc123')\n"
    )
    targets = lb.resolve_lakebase_targets(tmp_path)
    assert set(targets.projects) == {"lb-x", "lb-y"}
    assert not targets.stores_declared


def test_targets_empty_project_declares_nothing(tmp_path: Path) -> None:
    _apps_api_project(tmp_path)
    targets = lb.resolve_lakebase_targets(tmp_path)
    assert targets.projects == () and not targets.stores_declared
    assert "no declared Lakebase data" in _PROVIDER.plan(_ctx(tmp_path))
    assert "no declared Lakebase data" in _PROVIDER.down_plan(_ctx(tmp_path))


def test_targets_literal_host_is_called_out(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(_LAKEBASE_PYPROJECT)
    (tmp_path / "agent.py").write_text(
        _LAKEBASE_AGENT_PY.replace("${LAKEBASE_HOST}", "literal.example.com")
    )
    targets = lb.resolve_lakebase_targets(tmp_path)
    assert targets.host_env_vars == ()
    assert targets.literal_hosts == ("literal.example.com",)
    assert "cannot be rebound" in _PROVIDER.plan(_ctx(tmp_path))


def test_stores_without_a_project_skip_with_guidance(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        _LAKEBASE_PYPROJECT.replace('lakebase_projects = ["proof-db"]\n', "")
    )
    (tmp_path / "agent.py").write_text(_LAKEBASE_AGENT_PY)
    targets = lb.resolve_lakebase_targets(tmp_path)
    assert targets.stores_declared and targets.projects == ()
    assert "no Lakebase project named" in _PROVIDER.plan(_ctx(tmp_path))
    ws = MagicMock()
    assert _PROVIDER.prepare(_ctx(tmp_path), ws) == {}
    ws.postgres.get_branch.assert_not_called()
    ws.postgres.create_branch.assert_not_called()


# ---------------------------------------------------------------------------
# plan lines (side-effect free)
# ---------------------------------------------------------------------------


def test_plan_names_branch_source_ttl_and_bind_env(tmp_path: Path) -> None:
    _lakebase_project(tmp_path)
    plan = _PROVIDER.plan(_ctx(tmp_path, ttl=36 * 3600))
    assert "preview-feature-x" in plan
    assert "default branch" in plan
    assert "TTL 36h" in plan
    assert "LAKEBASE_HOST" in plan


def test_down_plan_names_branch_and_protections(tmp_path: Path) -> None:
    _lakebase_project(tmp_path)
    down_plan = _PROVIDER.down_plan(_ctx(tmp_path))
    assert "delete branch preview-feature-x" in down_plan
    assert "proof-db" in down_plan
    assert "refuse a default or protected branch" in down_plan


# ---------------------------------------------------------------------------
# prepare: create, reuse, conflict, TTL refresh, bind
# ---------------------------------------------------------------------------


def test_prepare_creates_branch_with_ttl_and_binds_host(tmp_path: Path) -> None:
    _lakebase_project(tmp_path)
    pg = _fake_postgres()
    bound = _PROVIDER.prepare(_ctx(tmp_path), SimpleNamespace(postgres=pg))
    create = pg.create_branch.call_args.kwargs
    assert create["parent"] == "projects/proof-db"
    assert create["branch_id"] == "preview-feature-x"
    spec = create["branch"].spec
    assert spec.source_branch == "projects/proof-db/branches/main"
    assert spec.ttl.seconds == 86400
    assert bound == {"LAKEBASE_HOST": "ep-branch.example.com"}


def test_prepare_reuses_existing_branch_and_refreshes_ttl(tmp_path: Path) -> None:
    _lakebase_project(tmp_path)
    name = "projects/proof-db/branches/preview-feature-x"
    pg = _fake_postgres(existing=_branch(name))
    bound = _PROVIDER.prepare(_ctx(tmp_path, ttl=36 * 3600), SimpleNamespace(postgres=pg))
    pg.create_branch.assert_not_called()
    update = pg.update_branch.call_args.kwargs
    assert update["name"] == name
    assert list(update["update_mask"].paths) == ["spec.expiration"]
    assert update["branch"].spec.ttl.seconds == 36 * 3600
    assert bound == {"LAKEBASE_HOST": "ep-branch.example.com"}


def test_prepare_reuses_the_branch_on_a_create_conflict(tmp_path: Path) -> None:
    from databricks.sdk.errors import AlreadyExists, NotFound

    _lakebase_project(tmp_path)
    name = "projects/proof-db/branches/preview-feature-x"
    pg = _fake_postgres()
    pg.get_branch.side_effect = [NotFound("miss"), _branch(name)]
    pg.create_branch.side_effect = AlreadyExists("branch already exists")
    bound = _PROVIDER.prepare(_ctx(tmp_path), SimpleNamespace(postgres=pg))
    assert pg.create_branch.call_count == 1
    pg.update_branch.assert_called_once()  # TTL refreshed on the winner
    assert bound == {"LAKEBASE_HOST": "ep-branch.example.com"}


def test_prepare_refuses_a_default_or_protected_branch(tmp_path: Path) -> None:
    _lakebase_project(tmp_path)
    name = "projects/proof-db/branches/preview-feature-x"
    for existing in (_branch(name, default=True), _branch(name, protected=True)):
        pg = _fake_postgres(existing=existing)
        with pytest.raises(click.ClickException, match="refusing"):
            _PROVIDER.prepare(_ctx(tmp_path), SimpleNamespace(postgres=pg))
        pg.create_branch.assert_not_called()


def test_prepare_requires_the_postgres_api(tmp_path: Path) -> None:
    _lakebase_project(tmp_path)
    with pytest.raises(click.ClickException, match="no postgres API"):
        _PROVIDER.prepare(_ctx(tmp_path), SimpleNamespace())


def test_prepare_without_lakebase_data_makes_no_postgres_calls(tmp_path: Path) -> None:
    _apps_api_project(tmp_path)
    ws = MagicMock()
    assert _PROVIDER.prepare(_ctx(tmp_path), ws) == {}
    ws.postgres.get_branch.assert_not_called()
    ws.postgres.create_branch.assert_not_called()
    ws.postgres.delete_branch.assert_not_called()


def test_prepare_rejects_ambiguous_multi_project_binding(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        _LAKEBASE_PYPROJECT.replace(
            'lakebase_projects = ["proof-db"]', 'lakebase_projects = ["proof-db", "other-db"]'
        )
    )
    (tmp_path / "agent.py").write_text(_LAKEBASE_AGENT_PY)
    pg = _fake_postgres()
    with pytest.raises(click.ClickException, match="Cannot bind"):
        _PROVIDER.prepare(_ctx(tmp_path), SimpleNamespace(postgres=pg))
    pg.create_branch.assert_not_called()  # rejected before any branch exists


def test_read_write_host_falls_back_and_fails_loudly(tmp_path: Path) -> None:
    pg = _fake_postgres()
    pg.list_endpoints.side_effect = lambda parent: iter([_endpoint("ep-ro.example.com", read_write=False)])
    assert lb._read_write_host(pg, "projects/p/branches/b") == "ep-ro.example.com"
    pg.list_endpoints.side_effect = lambda parent: iter([_endpoint(None)])
    with pytest.raises(click.ClickException, match="no endpoint host"):
        lb._read_write_host(pg, "projects/p/branches/b")


# ---------------------------------------------------------------------------
# down: delete, idempotence, protections
# ---------------------------------------------------------------------------


def test_down_deletes_the_branch(tmp_path: Path) -> None:
    _lakebase_project(tmp_path)
    name = "projects/proof-db/branches/preview-feature-x"
    pg = _fake_postgres(existing=_branch(name))
    _PROVIDER.down(_ctx(tmp_path), SimpleNamespace(postgres=pg))
    pg.delete_branch.assert_called_once_with(name=name)


def test_down_tolerates_an_already_deleted_branch(tmp_path: Path) -> None:
    _lakebase_project(tmp_path)
    pg = _fake_postgres()  # get_branch raises NotFound
    _PROVIDER.down(_ctx(tmp_path), SimpleNamespace(postgres=pg))
    pg.delete_branch.assert_not_called()


def test_down_refuses_default_and_protected_branches(tmp_path: Path) -> None:
    _lakebase_project(tmp_path)
    name = "projects/proof-db/branches/preview-feature-x"
    for existing in (_branch(name, default=True), _branch(name, protected=True)):
        pg = _fake_postgres(existing=existing)
        with pytest.raises(click.ClickException, match="refusing to delete"):
            _PROVIDER.down(_ctx(tmp_path), SimpleNamespace(postgres=pg))
        pg.delete_branch.assert_not_called()


def test_down_without_lakebase_data_is_a_quiet_noop(tmp_path: Path) -> None:
    _apps_api_project(tmp_path)
    ws = MagicMock()
    _PROVIDER.down(_ctx(tmp_path), ws)
    ws.postgres.get_branch.assert_not_called()
    ws.postgres.delete_branch.assert_not_called()


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


def _patch_workspace(monkeypatch: pytest.MonkeyPatch, ws: Any) -> None:
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: ws)
    monkeypatch.setattr("apx_agent._preview.store_capacity_warning", lambda _ws: None)


def _no_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "databricks.sdk.WorkspaceClient",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("workspace client built during --dry-run")),
    )


def test_up_dry_run_prints_branch_plan_and_makes_no_workspace_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _lakebase_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _no_workspace(monkeypatch)
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "preview-feature-x" in result.output
    assert "default branch" in result.output
    assert "TTL 24h" in result.output
    assert "LAKEBASE_HOST" in result.output


def test_up_dry_run_shows_the_ttl_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _lakebase_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _no_workspace(monkeypatch)
    result = CliRunner().invoke(
        main, ["preview", "up", "--branch", "feature/x", "--branch-ttl", "36h", "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "TTL 36h" in result.output


def test_up_rejects_a_ttl_over_30_days_before_any_workspace_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _lakebase_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _no_workspace(monkeypatch)
    result = CliRunner().invoke(
        main, ["preview", "up", "--branch", "feature/x", "--branch-ttl", "31d"]
    )
    assert result.exit_code != 0
    assert "30-day" in result.output


def test_up_creates_the_branch_before_deploy_and_binds_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from databricks.sdk.errors import NotFound

    _lakebase_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    ws = MagicMock()
    ws.apps.get.side_effect = NotFound("proof-feature-x")
    pg = _fake_postgres()
    ws.postgres = pg
    _patch_workspace(monkeypatch, ws)
    order: list[str] = []
    pg.create_branch.side_effect = lambda **k: order.append("create") or _op(_branch("created"))
    captured: dict[str, Any] = {}

    def fake_deploy(**kwargs: Any) -> str:
        order.append("deploy")
        captured.update(kwargs)
        return "https://preview.example.com"

    monkeypatch.setattr("apx_agent.cli._deploy_apps", fake_deploy)
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--profile", "ci"])
    assert result.exit_code == 0, result.output
    assert order == ["create", "deploy"]  # the app starts already bound to the branch
    env = captured["env_pairs"]
    assert env[:2] == ("APX_PREVIEW=1", "APX_PREVIEW_BRANCH=feature-x")
    assert "LAKEBASE_HOST=ep-branch.example.com" in env


def test_up_reuses_the_branch_on_a_second_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from databricks.sdk.errors import NotFound

    _lakebase_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    ws = MagicMock()
    existing = SimpleNamespace(name="proof-feature-x", description=pv.preview_marker("feature-x"))
    ws.apps.get.return_value = existing
    name = "projects/proof-db/branches/preview-feature-x"
    pg = _fake_postgres(existing=_branch(name))
    ws.postgres = pg
    _patch_workspace(monkeypatch, ws)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        "apx_agent.cli._deploy_apps",
        lambda **k: captured.update(k) or "https://preview.example.com",
    )
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--profile", "ci"])
    assert result.exit_code == 0, result.output
    pg.create_branch.assert_not_called()  # no second branch
    pg.update_branch.assert_called_once()  # TTL refreshed
    assert "LAKEBASE_HOST=ep-branch.example.com" in captured["env_pairs"]


def test_up_without_lakebase_data_makes_no_postgres_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from databricks.sdk.errors import NotFound

    _apps_api_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    ws = MagicMock()
    ws.apps.get.side_effect = NotFound("proof-feature-x")
    _patch_workspace(monkeypatch, ws)
    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        "apx_agent.cli._deploy_apps",
        lambda **k: captured.update(k) or "https://preview.example.com",
    )
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--profile", "ci"])
    assert result.exit_code == 0, result.output
    ws.postgres.get_branch.assert_not_called()
    ws.postgres.create_branch.assert_not_called()
    assert not any(pair.startswith("LAKEBASE_HOST=") for pair in captured["env_pairs"])


def test_down_deletes_the_branch_when_the_app_is_already_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from databricks.sdk.errors import NotFound

    _lakebase_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    ws = MagicMock()
    ws.apps.get.side_effect = NotFound("proof-feature-x")
    name = "projects/proof-db/branches/preview-feature-x"
    pg = _fake_postgres(existing=_branch(name))
    ws.postgres = pg
    _patch_workspace(monkeypatch, ws)
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda *a: None)
    result = CliRunner().invoke(
        main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"]
    )
    assert result.exit_code == 0, result.output
    assert "nothing to do" in result.output
    pg.delete_branch.assert_called_once_with(name=name)
    # And a second down is still clean (branch now gone).
    pg.get_branch.side_effect = NotFound("gone")
    second = CliRunner().invoke(
        main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"]
    )
    assert second.exit_code == 0, second.output
    pg.delete_branch.assert_called_once()


def test_down_dry_run_includes_the_branch_delete_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _lakebase_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _no_workspace(monkeypatch)
    result = CliRunner().invoke(main, ["preview", "down", "--branch", "feature/x", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "delete branch preview-feature-x in project(s) proof-db" in result.output


def test_down_full_teardown_deletes_the_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _lakebase_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    ws = MagicMock()
    existing = SimpleNamespace(name="proof-feature-x", description=pv.preview_marker("feature-x"))
    ws.apps.get.return_value = existing
    name = "projects/proof-db/branches/preview-feature-x"
    pg = _fake_postgres(existing=_branch(name))
    ws.postgres = pg
    _patch_workspace(monkeypatch, ws)
    monkeypatch.setattr("apx_agent._agentbricks_deploy.cleanup_app_runtime", lambda *a, **k: True)
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda *a: None)
    result = CliRunner().invoke(
        main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"]
    )
    assert result.exit_code == 0, result.output
    assert "destroyed preview proof-feature-x" in result.output
    pg.delete_branch.assert_called_once_with(name=name)


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def test_doctor_check_ignores_projects_without_lakebase(tmp_path: Path) -> None:
    from apx_agent._doctor import check_preview_lakebase

    _apps_api_project(tmp_path)
    assert check_preview_lakebase(tmp_path, auth_ok=True, online=True) is None


def test_doctor_warns_when_the_sdk_lacks_postgres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from apx_agent._doctor import Status, check_preview_lakebase

    _lakebase_project(tmp_path)
    monkeypatch.delattr("databricks.sdk.WorkspaceClient.postgres")
    check = check_preview_lakebase(tmp_path, auth_ok=True, online=True)
    assert check is not None and check.status is Status.WARN
    assert "no postgres API" in check.detail


def test_doctor_skips_the_probe_offline(tmp_path: Path) -> None:
    from apx_agent._doctor import Status, check_preview_lakebase

    _lakebase_project(tmp_path)
    check = check_preview_lakebase(tmp_path, auth_ok=False, online=False)
    assert check is not None and check.status is Status.SKIP


def test_doctor_probes_project_access_online(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from apx_agent._doctor import Status, check_preview_lakebase

    _lakebase_project(tmp_path)
    ws = MagicMock()
    ws.postgres.get_project.return_value = SimpleNamespace(name="projects/proof-db")
    monkeypatch.setattr("apx_agent._defaults._make_workspace_client", lambda **k: ws)
    check = check_preview_lakebase(tmp_path, auth_ok=True, online=True)
    assert check is not None and check.status is Status.OK
    ws.postgres.get_project.assert_called_once_with(name="projects/proof-db")

    ws.postgres.get_project.side_effect = RuntimeError("PERMISSION_DENIED")
    denied = check_preview_lakebase(tmp_path, auth_ok=True, online=True)
    assert denied is not None and denied.status is Status.WARN
    assert "cannot read" in denied.detail


# ---------------------------------------------------------------------------
# _preview_string_list — the shared [tool.apx.preview] list-of-strings check
# ---------------------------------------------------------------------------

_STRING_LIST_PYPROJECT = """\
[project]
name = "proof"
version = "0"

[tool.apx.preview]
{setting}
"""


def test_preview_string_list_missing_setting_is_empty(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(_STRING_LIST_PYPROJECT.format(setting='branch_ttl = "36h"'))
    assert lb._preview_string_list(tmp_path, "genie_spaces", "msg") == []


def test_preview_string_list_no_pyproject_is_empty(tmp_path: Path) -> None:
    assert lb._preview_string_list(tmp_path, "genie_spaces", "msg") == []


def test_preview_string_list_rejects_a_non_list(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(_STRING_LIST_PYPROJECT.format(setting='genie_spaces = "a.yml"'))
    with pytest.raises(click.ClickException, match="msg"):
        lb._preview_string_list(tmp_path, "genie_spaces", "msg")


def test_preview_string_list_rejects_a_non_string_entry(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(_STRING_LIST_PYPROJECT.format(setting="uc_tables = [7]"))
    with pytest.raises(click.ClickException, match="msg"):
        lb._preview_string_list(tmp_path, "uc_tables", "msg")


def test_preview_string_list_rejects_a_blank_entry(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(_STRING_LIST_PYPROJECT.format(setting='uc_tables = ["a.b.c", " "]'))
    with pytest.raises(click.ClickException, match="msg"):
        lb._preview_string_list(tmp_path, "uc_tables", "msg")


def test_preview_string_list_keeps_order_and_whitespace(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(_STRING_LIST_PYPROJECT.format(setting='uc_tables = [" b.c.d ", "a.b.c"]'))
    assert lb._preview_string_list(tmp_path, "uc_tables", "msg") == [" b.c.d ", "a.b.c"]
