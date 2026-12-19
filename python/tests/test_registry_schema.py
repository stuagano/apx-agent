"""Routing-ledger schema for the agent registry (#1436).

Covers: ledger columns in the DDL for new tables, the idempotent migration for
existing tables, allowed-value validation for runtime_target / stage, and
readers that stay tolerant of pre-migration tables.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import MagicMock

import pytest

from apx_agent._publish import (
    _REGISTRY_DDL,
    REGISTRY_LEDGER_COLUMNS,
    RUNTIME_TARGETS,
    STAGES,
    list_registry_agents,
    migrate_registry_schema,
    promote_agent_to_prod,
    publish_to_registry,
    register_sandbox_preview,
    resolve_agent_endpoint,
    retire_expired_registry_rows,
    retire_sandbox_preview,
    runtime_target_for_endpoint_type,
    touch_sandbox_preview,
    validate_runtime_target,
    validate_stage,
)
from apx_agent._registry import RegistryStepError, RegistryTables, provision_registry

_TABLE = "c.apx.agent_registry"
_TABLES = RegistryTables(_TABLE, "c.apx.agent_tools")
LEDGER_COLUMN_NAMES = [c.split()[0] for c in REGISTRY_LEDGER_COLUMNS]


def _capture(calls: list[str], rows_for: dict[str, list[dict]] | None = None):
    """A run_sql stand-in that records flattened SQL and serves canned rows."""

    def _fake(_ws, sql, warehouse_id=None, **_kw):
        flat = " ".join(sql.split())
        calls.append(flat)
        for marker, rows in (rows_for or {}).items():
            if marker in flat:
                return rows
        return []

    return _fake


def _ws_as(principal: str) -> MagicMock:
    ws = MagicMock()
    ws.current_user.me.return_value = SimpleNamespace(
        user_name=principal, display_name=principal
    )
    ws.config.host = "https://ws.example.com"
    return ws


# ---------------------------------------------------------------------------
# New-table DDL and the idempotent migration
# ---------------------------------------------------------------------------


def test_new_table_ddl_includes_every_ledger_column() -> None:
    assert set(LEDGER_COLUMN_NAMES) == {
        "runtime_target", "stage", "owner", "run_as", "version", "git_sha",
        "sandbox_name", "expires_at", "status", "last_seen", "card_json",
    }
    ddl = _REGISTRY_DDL.format(table=_TABLE)
    assert ddl.startswith(f"CREATE TABLE IF NOT EXISTS {_TABLE}")
    for col in LEDGER_COLUMN_NAMES:
        assert col in ddl


def test_migration_adds_every_column_then_backfills(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr("apx_agent._sql.run_sql", _capture(calls))
    migrate_registry_schema(MagicMock(), registry_table=_TABLE)

    assert len(calls) == 2
    alter, backfill = calls
    assert alter.startswith(f"ALTER TABLE {_TABLE} ADD COLUMNS IF NOT EXISTS")
    for col in LEDGER_COLUMN_NAMES:
        assert col in alter
    assert backfill.startswith(f"UPDATE {_TABLE} SET")
    # Backfill defaults: endpoint_type maps onto runtime_target, owner falls
    # back to the publishing principal, existing rows were production deploys.
    assert "WHEN 'apps' THEN 'app'" in backfill
    assert "WHEN 'model-serving' THEN 'model-serving'" in backfill
    assert "COALESCE(owner, published_by)" in backfill
    assert "COALESCE(stage, 'prod')" in backfill
    # Rows already carrying ledger values (e.g. written by newer writers) keep
    # them: the CASE falls through to the existing value, COALESCE skips non-NULLs.
    assert "ELSE runtime_target" in backfill


def test_migration_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr("apx_agent._sql.run_sql", _capture(calls))
    ws = MagicMock()
    migrate_registry_schema(ws, registry_table=_TABLE)
    migrate_registry_schema(ws, registry_table=_TABLE)
    assert len(calls) == 4
    assert calls[:2] == calls[2:]


def test_migration_rejects_malformed_table_before_sql(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr("apx_agent._sql.run_sql", _capture(calls))
    with pytest.raises(ValueError):
        migrate_registry_schema(MagicMock(), registry_table="bad table; DROP")
    assert calls == []


# ---------------------------------------------------------------------------
# Provisioning wires the migration for existing tables only
# ---------------------------------------------------------------------------


class _ProvisionFake(NamedTuple):
    """Fake workspace plus the SQL it ran — one opaque fixture value."""
    ws: MagicMock
    calls: list[str]


def _provision_ws(monkeypatch: pytest.MonkeyPatch, *, exists: bool) -> _ProvisionFake:
    calls: list[str] = []
    monkeypatch.setattr("apx_agent._sql.run_sql", _capture(calls))
    ws = MagicMock()
    ws.tables.exists.return_value = MagicMock(table_exists=exists)
    ws.grants.get_effective.return_value = MagicMock(privilege_assignments=[])
    return _ProvisionFake(ws, calls)


def test_provision_migrates_an_existing_agents_table_only(monkeypatch: pytest.MonkeyPatch) -> None:
    ws, calls = _provision_ws(monkeypatch, exists=True)
    provision_registry(ws, tables=_TABLES, sp_client_id=None)
    alters = [s for s in calls if s.startswith("ALTER TABLE")]
    updates = [s for s in calls if s.startswith("UPDATE")]
    assert len(alters) == 1 and _TABLE in alters[0]
    assert len(updates) == 1 and _TABLE in updates[0]
    assert not any("agent_tools" in s for s in alters + updates)


def test_provision_of_new_tables_needs_no_alter(monkeypatch: pytest.MonkeyPatch) -> None:
    ws, calls = _provision_ws(monkeypatch, exists=False)
    provision_registry(ws, tables=_TABLES, sp_client_id=None)
    assert not any(s.startswith(("ALTER", "UPDATE")) for s in calls)


def test_provision_wraps_a_migration_failure_as_a_step_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(_ws, sql, warehouse_id=None, **_kw):
        if sql.lstrip().startswith(("ALTER", "UPDATE")):
            raise RuntimeError("PERMISSION_DENIED")
        return []

    ws, _ = _provision_ws(monkeypatch, exists=True)
    monkeypatch.setattr("apx_agent._sql.run_sql", _boom)
    with pytest.raises(RegistryStepError) as exc:
        provision_registry(ws, tables=_TABLES, sp_client_id=None)
    assert exc.value.step == "migrate the table"
    assert "MODIFY" in str(exc.value)


# ---------------------------------------------------------------------------
# Allowed-value validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", sorted(RUNTIME_TARGETS))
def test_runtime_target_accepts_allowed_values(value: str) -> None:
    assert validate_runtime_target(value) == value


@pytest.mark.parametrize("bad", ["apps", "APP", "model_serving", "serving", "", "pods"])
def test_runtime_target_rejects_other_values(bad: str) -> None:
    with pytest.raises(ValueError, match="runtime_target"):
        validate_runtime_target(bad)


@pytest.mark.parametrize("value", sorted(STAGES))
def test_stage_accepts_allowed_values(value: str) -> None:
    assert validate_stage(value) == value


@pytest.mark.parametrize("bad", ["production", "PREVIEW", "preview ", "", "canary", "deleted"])
def test_stage_rejects_other_values(bad: str) -> None:
    with pytest.raises(ValueError, match="stage"):
        validate_stage(bad)


def test_endpoint_type_maps_to_a_validated_runtime_target() -> None:
    assert runtime_target_for_endpoint_type("apps") == "app"
    assert runtime_target_for_endpoint_type("model-serving") == "model-serving"
    with pytest.raises(ValueError, match="runtime_target"):
        runtime_target_for_endpoint_type("pods")


# ---------------------------------------------------------------------------
# The publish writer records ledger values and migrates first
# ---------------------------------------------------------------------------


def _patch_sql(monkeypatch: pytest.MonkeyPatch, calls: list[str]) -> None:
    monkeypatch.setattr("apx_agent._sql.run_sql", _capture(calls))
    monkeypatch.setattr("apx_agent._data_governance.run_sql", _capture([]))


def test_publish_migrates_before_the_merge_and_records_ledger_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    _patch_sql(monkeypatch, calls)
    publish_to_registry(
        name="fresh", description="x",
        ws=_ws_as("alice@example.com"), registry_table=_TABLE,
    )
    alter_i = next(i for i, s in enumerate(calls) if s.startswith("ALTER TABLE"))
    merge_i = next(i for i, s in enumerate(calls) if s.startswith("MERGE INTO"))
    assert alter_i < merge_i
    merge = calls[merge_i]
    assert "'app' AS runtime_target" in merge
    assert "'prod' AS stage" in merge
    assert "'alice@example.com' AS owner" in merge
    # A re-publish must not clobber lifecycle values set by other writers.
    assert "stage = COALESCE(target.stage, src.stage)" in merge
    assert "owner = COALESCE(target.owner, src.owner)" in merge


def test_publish_maps_model_serving_to_its_runtime_target(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _patch_sql(monkeypatch, calls)
    publish_to_registry(
        name="ep", description="x", endpoint_type="model-serving",
        ws=_ws_as("alice@example.com"), registry_table=_TABLE,
    )
    merge = next(s for s in calls if s.startswith("MERGE INTO"))
    assert "'model-serving' AS runtime_target" in merge


def test_publish_rejects_an_unknown_endpoint_type_before_any_sql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    _patch_sql(monkeypatch, calls)
    with pytest.raises(ValueError, match="runtime_target"):
        publish_to_registry(
            name="x", description="x", endpoint_type="pods",
            ws=_ws_as("alice@example.com"), registry_table=_TABLE,
        )
    assert calls == []


# ---------------------------------------------------------------------------
# Readers tolerate tables that have not been migrated yet
# ---------------------------------------------------------------------------


def test_list_reads_the_ledger_columns_on_a_migrated_table(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {"agent_id": "a", "name": "n", "runtime_target": "app", "stage": "prod", "card_json": "{}"}
    calls: list[str] = []
    monkeypatch.setattr("apx_agent._sql.run_sql", _capture(calls, {f"FROM {_TABLE}": [row]}))
    rows = list_registry_agents(registry_table=_TABLE, ws=MagicMock())
    assert rows == [row]
    for col in LEDGER_COLUMN_NAMES:
        assert col in calls[0]


def test_list_falls_back_to_base_columns_on_an_unmigrated_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {"agent_id": "a", "name": "n", "endpoint_type": "apps"}
    seen: list[str] = []

    def _fake(_ws, sql, warehouse_id=None, **_kw):
        seen.append(sql)
        if "runtime_target" in sql:
            raise RuntimeError("[UNRESOLVED_COLUMN.WITH_SUGGESTION] `runtime_target` cannot be resolved")
        return [row]

    monkeypatch.setattr("apx_agent._sql.run_sql", _fake)
    rows = list_registry_agents(registry_table=_TABLE, ws=MagicMock())
    assert rows == [row]
    assert len(seen) == 2
    assert "runtime_target" not in seen[1]


def test_list_returns_empty_when_the_table_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "apx_agent._sql.run_sql",
        MagicMock(side_effect=RuntimeError("TABLE_OR_VIEW_NOT_FOUND")),
    )
    assert list_registry_agents(registry_table=_TABLE, ws=MagicMock()) == []


def test_list_returns_empty_when_the_table_vanishes_between_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "apx_agent._sql.run_sql",
        MagicMock(side_effect=RuntimeError("UNRESOLVED_COLUMN; TABLE_OR_VIEW_NOT_FOUND")),
    )
    assert list_registry_agents(registry_table=_TABLE, ws=MagicMock()) == []


def test_list_raises_on_real_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "apx_agent._sql.run_sql",
        MagicMock(side_effect=RuntimeError("PERMISSION_DENIED")),
    )
    with pytest.raises(RuntimeError, match="agent registry c.apx.agent_registry"):
        list_registry_agents(registry_table=_TABLE, ws=MagicMock())


# ---------------------------------------------------------------------------
# Sandbox preview writer (#1437)
# ---------------------------------------------------------------------------

_SANDBOX = "sandboxes/apx-demo-ab12cd34"


def test_sandbox_register_writes_a_preview_row_with_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _patch_sql(monkeypatch, calls)
    agent_id = register_sandbox_preview(
        name="demo", sandbox_name=_SANDBOX, version="0.7.7",
        ws=_ws_as("user@example.com"), registry_table=_TABLE,
        now=1000.0, ttl_seconds=60.0,
    )
    alter_i = next(i for i, s in enumerate(calls) if s.startswith("ALTER TABLE"))
    merge_i = next(i for i, s in enumerate(calls) if s.startswith("MERGE INTO"))
    assert alter_i < merge_i  # ledger columns exist before the MERGE references them
    merge = calls[merge_i]
    assert "'sandbox' AS runtime_target" in merge
    assert "'preview' AS stage" in merge
    assert f"'{_SANDBOX}' AS sandbox_name" in merge
    assert "1060.0 AS expires_at" in merge  # now + ttl
    assert "1000.0 AS last_seen" in merge
    assert "'0.7.7' AS version" in merge
    assert "'user@example.com' AS owner" in merge
    # A re-up overwrites stage and extends the TTL, re-activating a retired row.
    assert "stage = src.stage" in merge
    assert "expires_at = src.expires_at" in merge
    assert agent_id


def test_sandbox_register_keys_the_row_on_sandbox_and_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    _patch_sql(monkeypatch, calls)
    agent_id = register_sandbox_preview(
        name="demo", sandbox_name=_SANDBOX, version=None,
        ws=_ws_as("user@example.com"), registry_table=_TABLE, now=1000.0,
    )
    merge = next(s for s in calls if s.startswith("MERGE INTO"))
    assert f"'{agent_id}' AS agent_id" in merge
    assert "apx_demo_ab12cd34" in agent_id  # sandbox name slug, not the project name


def test_sandbox_register_denies_a_row_owned_by_another_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "apx_agent._sql.run_sql",
        _capture(calls, {"SELECT published_by": [{"published_by": "other@example.com"}]}),
    )
    monkeypatch.setattr("apx_agent._data_governance.run_sql", _capture([]))
    with pytest.raises(PermissionError, match="other@example.com"):
        register_sandbox_preview(
            name="demo", sandbox_name=_SANDBOX, version=None,
            ws=_ws_as("user@example.com"), registry_table=_TABLE,
        )


def test_sandbox_retire_marks_the_row_retired(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _patch_sql(monkeypatch, calls)
    agent_id = retire_sandbox_preview(
        sandbox_name=_SANDBOX, ws=_ws_as("user@example.com"),
        registry_table=_TABLE, now=1000.0,
    )
    update = next(s for s in calls if s.startswith("UPDATE"))
    assert update.startswith(f"UPDATE {_TABLE} SET stage = 'retired'")
    assert f"agent_id = '{agent_id}'" in update


def test_sandbox_retire_denies_a_row_owned_by_another_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "apx_agent._sql.run_sql",
        _capture(calls, {"SELECT published_by": [{"published_by": "other@example.com"}]}),
    )
    with pytest.raises(PermissionError, match="other@example.com"):
        retire_sandbox_preview(
            sandbox_name=_SANDBOX, ws=_ws_as("user@example.com"), registry_table=_TABLE,
        )
    assert not any(s.startswith("UPDATE") for s in calls)


def test_sandbox_touch_refreshes_last_seen_on_live_preview_rows_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    _patch_sql(monkeypatch, calls)
    touch_sandbox_preview(
        sandbox_name=_SANDBOX, ws=_ws_as("user@example.com"),
        registry_table=_TABLE, now=5000.0,
    )
    [update] = [s for s in calls if s.startswith("UPDATE")]
    assert "SET last_seen = 5000.0" in update
    assert "stage = 'preview'" in update  # retired rows stay frozen


def test_list_treats_an_expired_row_as_retired(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    live = {"agent_id": "a", "name": "n", "stage": "preview", "expires_at": time.time() + 3600.0}
    stale = {"agent_id": "b", "name": "m", "stage": "preview", "expires_at": 1.0}
    forever = {"agent_id": "c", "name": "p", "stage": "prod", "expires_at": None}
    calls: list[str] = []
    monkeypatch.setattr(
        "apx_agent._sql.run_sql",
        _capture(calls, {f"FROM {_TABLE}": [live, stale, forever]}),
    )
    rows = list_registry_agents(registry_table=_TABLE, ws=MagicMock(), include_stale=True)
    assert [row["stage"] for row in rows] == ["preview", "retired", "prod"]


def test_list_hides_expired_and_retired_rows_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1439: callers routing to an agent must not see a dead host."""
    import time

    live = {"agent_id": "a", "name": "n", "stage": "preview", "expires_at": time.time() + 3600.0}
    expired = {"agent_id": "b", "name": "m", "stage": "preview", "expires_at": 1.0}
    retired = {"agent_id": "d", "name": "r", "stage": "retired", "expires_at": None}
    forever = {"agent_id": "c", "name": "p", "stage": "prod", "expires_at": None}
    calls: list[str] = []
    monkeypatch.setattr(
        "apx_agent._sql.run_sql",
        _capture(calls, {f"FROM {_TABLE}": [live, expired, retired, forever]}),
    )
    rows = list_registry_agents(registry_table=_TABLE, ws=MagicMock())
    assert [row["name"] for row in rows] == ["n", "p"]


# ---------------------------------------------------------------------------
# App-deploy promotion writer (#1438)
# ---------------------------------------------------------------------------


def test_promote_writes_a_prod_app_row(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _patch_sql(monkeypatch, calls)
    agent_id = promote_agent_to_prod(
        name="mcp-demo", description="x", version="0.7.7", run_as="sp-1",
        endpoint_url="https://app.example.com",
        ws=_ws_as("alice@example.com"), registry_table=_TABLE, now=1000.0,
    )
    alter_i = next(i for i, s in enumerate(calls) if s.startswith("ALTER TABLE"))
    merge_i = next(i for i, s in enumerate(calls) if s.startswith("MERGE INTO"))
    assert alter_i < merge_i  # ledger columns exist before the MERGE references them
    merge = calls[merge_i]
    assert "'app' AS runtime_target" in merge
    assert "'prod' AS stage" in merge
    assert "'alice@example.com' AS owner" in merge
    assert "'0.7.7' AS version" in merge
    assert "'sp-1' AS run_as" in merge
    # The promoted prod row carries the deployed app's URL (#1456).
    assert "'https://app.example.com' AS endpoint_url" in merge
    assert "description, endpoint_url," in merge  # INSERT column list
    # Promotion flips an existing preview row under this key to prod, unlike
    # the publish writer's COALESCE(target.stage, src.stage).
    assert "stage = src.stage" in merge
    # A re-promote never clobbers the first owner, and fills run_as/version gaps
    # only; the same for endpoint_url — a promote that could not read the app
    # URL never erases one an earlier deploy recorded.
    assert "owner = COALESCE(target.owner, src.owner)" in merge
    assert "run_as = COALESCE(src.run_as, target.run_as)" in merge
    assert "version = COALESCE(src.version, target.version)" in merge
    assert "endpoint_url = COALESCE(src.endpoint_url, target.endpoint_url)" in merge
    assert agent_id


def test_promote_retires_the_same_named_previews_it_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    _patch_sql(monkeypatch, calls)
    agent_id = promote_agent_to_prod(
        name="mcp-demo", description="x",
        ws=_ws_as("alice@example.com"), registry_table=_TABLE, now=1000.0,
    )
    update = next(s for s in calls if "SET stage = 'retired'" in s)
    assert update.startswith(f"UPDATE {_TABLE} SET stage = 'retired'")
    assert "name = 'mcp-demo'" in update
    assert "stage = 'preview'" in update  # prod rows are untouched
    assert "owner = 'alice@example.com'" in update  # another principal's previews are untouched
    assert f"agent_id != '{agent_id}'" in update  # never retires the promoted row itself


def test_promote_denies_a_row_owned_by_another_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "apx_agent._sql.run_sql",
        _capture(calls, {"SELECT published_by": [{"published_by": "other@example.com"}]}),
    )
    monkeypatch.setattr("apx_agent._data_governance.run_sql", _capture([]))
    with pytest.raises(PermissionError, match="other@example.com"):
        promote_agent_to_prod(
            name="mcp-demo", description="x",
            ws=_ws_as("alice@example.com"), registry_table=_TABLE,
        )
    # The migration backfill UPDATE runs before the gate; the promote writes do not.
    assert not any(s.startswith("MERGE") or "SET stage = 'retired'" in s for s in calls)


# ---------------------------------------------------------------------------
# Name resolution (#1439)
# ---------------------------------------------------------------------------


def _registry_rows(monkeypatch: pytest.MonkeyPatch, rows: list[dict]) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr("apx_agent._sql.run_sql", _capture(calls, {f"FROM {_TABLE}": rows}))
    return calls


_PROD_ROW = {
    "agent_id": "a", "name": "billing", "stage": "prod",
    "endpoint_url": "https://fake.cloud.databricks.com/apps/billing",
    "workspace_host": "https://ws.example.com", "updated_at": 100.0,
    "expires_at": None,
}


def test_resolve_returns_the_current_prod_row_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry_rows(monkeypatch, [dict(_PROD_ROW)])
    url = resolve_agent_endpoint("billing", registry_table=_TABLE, ws=MagicMock())
    assert url == _PROD_ROW["endpoint_url"]


def test_resolve_can_target_the_preview_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    preview = dict(
        _PROD_ROW, stage="preview",
        endpoint_url="https://fake.cloud.databricks.com/preview/billing",
    )
    _registry_rows(monkeypatch, [dict(_PROD_ROW), preview])
    url = resolve_agent_endpoint(
        "billing", stage="preview", registry_table=_TABLE, ws=MagicMock()
    )
    assert url == preview["endpoint_url"]


def test_resolve_rejects_an_invalid_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="stage"):
        resolve_agent_endpoint("billing", stage="canary", registry_table=_TABLE, ws=MagicMock())


def test_resolve_unknown_name_raises_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _registry_rows(monkeypatch, [dict(_PROD_ROW)])
    with pytest.raises(KeyError, match="no agent named 'ghost'"):
        resolve_agent_endpoint("ghost", registry_table=_TABLE, ws=MagicMock())


def test_resolve_wrong_stage_names_the_agent_and_its_stages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry_rows(monkeypatch, [dict(_PROD_ROW)])
    with pytest.raises(KeyError, match=r"'billing' has no live 'preview' row.*prod"):
        resolve_agent_endpoint("billing", stage="preview", registry_table=_TABLE, ws=MagicMock())


def test_resolve_never_returns_an_expired_or_retired_row(monkeypatch: pytest.MonkeyPatch) -> None:
    stale_prod = dict(_PROD_ROW, stage="retired")
    expired_preview = dict(
        _PROD_ROW, agent_id="b", stage="preview",
        endpoint_url="https://fake.cloud.databricks.com/preview/billing",
        expires_at=1.0,
    )
    _registry_rows(monkeypatch, [stale_prod, expired_preview])
    with pytest.raises(KeyError, match="no live 'prod' row"):
        resolve_agent_endpoint("billing", registry_table=_TABLE, ws=MagicMock())
    with pytest.raises(KeyError, match="no live 'preview' row"):
        resolve_agent_endpoint("billing", stage="preview", registry_table=_TABLE, ws=MagicMock())


def test_resolve_without_a_routable_url_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    no_url = dict(_PROD_ROW, endpoint_url=None)
    _registry_rows(monkeypatch, [no_url])
    with pytest.raises(ValueError, match="'billing'.*no routable endpoint_url"):
        resolve_agent_endpoint("billing", registry_table=_TABLE, ws=MagicMock())


def test_resolve_prefers_the_calling_workspaces_row(monkeypatch: pytest.MonkeyPatch) -> None:
    local = dict(_PROD_ROW, updated_at=100.0)
    remote = dict(
        _PROD_ROW, agent_id="b",
        endpoint_url="https://fake.cloud.databricks.com/apps/billing-elsewhere",
        workspace_host="https://elsewhere.example.com", updated_at=200.0,
    )
    _registry_rows(monkeypatch, [remote, local])
    ws = MagicMock()
    ws.config.host = "https://ws.example.com"
    url = resolve_agent_endpoint("billing", registry_table=_TABLE, ws=ws)
    assert url == local["endpoint_url"]


def test_resolve_reads_the_table_from_the_env(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _registry_rows(monkeypatch, [dict(_PROD_ROW)])
    monkeypatch.setenv("APX_REGISTRY_TABLE", _TABLE)
    url = resolve_agent_endpoint("billing", ws=MagicMock())
    assert url == _PROD_ROW["endpoint_url"]
    assert any(f"FROM {_TABLE}" in c for c in calls)


def test_resolve_without_a_table_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APX_REGISTRY_TABLE", raising=False)
    with pytest.raises(RuntimeError, match="cannot resolve agent 'billing'.*APX_REGISTRY_TABLE"):
        resolve_agent_endpoint("billing", ws=MagicMock())


# ---------------------------------------------------------------------------
# Expired-row cleanup (#1439)
# ---------------------------------------------------------------------------

_EXPIRED_ROW = {
    "agent_id": "b", "name": "demo", "stage": "preview", "expires_at": 500.0,
}


def test_cleanup_is_a_dry_run_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "apx_agent._sql.run_sql",
        _capture(calls, {"SELECT agent_id": [dict(_EXPIRED_ROW)]}),
    )
    rows = retire_expired_registry_rows(registry_table=_TABLE, ws=MagicMock(), now=1000.0)
    assert rows == [_EXPIRED_ROW]
    [select] = calls
    assert select.startswith(f"SELECT agent_id, name, stage, expires_at FROM {_TABLE}")
    assert "expires_at <= 1000.0" in select
    assert "stage != 'retired'" in select  # live rows are never candidates


def test_cleanup_apply_marks_expired_rows_retired_and_never_deletes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        "apx_agent._sql.run_sql",
        _capture(calls, {"SELECT agent_id": [dict(_EXPIRED_ROW)]}),
    )
    rows = retire_expired_registry_rows(
        registry_table=_TABLE, ws=MagicMock(), apply=True, now=1000.0,
    )
    assert rows == [_EXPIRED_ROW]
    update = next(s for s in calls if s.startswith("UPDATE"))
    assert update.startswith(f"UPDATE {_TABLE} SET stage = 'retired'")
    assert "expires_at <= 1000.0" in update
    assert "stage != 'retired'" in update  # already-retired rows stay frozen
    # Ledger rows are never deleted, in either mode.
    assert not any("DELETE" in s for s in calls)


def test_cleanup_with_nothing_expired_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr("apx_agent._sql.run_sql", _capture(calls))
    rows = retire_expired_registry_rows(
        registry_table=_TABLE, ws=MagicMock(), apply=True, now=1000.0,
    )
    assert rows == []
    assert not any(s.startswith("UPDATE") for s in calls)


def test_cleanup_on_an_unmigrated_table_finds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "apx_agent._sql.run_sql",
        MagicMock(side_effect=RuntimeError("[UNRESOLVED_COLUMN] `expires_at`")),
    )
    assert retire_expired_registry_rows(registry_table=_TABLE, ws=MagicMock()) == []
