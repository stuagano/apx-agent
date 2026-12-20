"""Tests for ``apx_agent.bootstrap.init_apps_experiment``.

Covers the three things the scaffolded quickstart actually does:

  1. Creation path — when no experiment exists, ``create_experiment`` is
     called with the canonical ``/Users/<user>/<agent>-<target>`` path and
     the returned id is written to ``.env``.
  2. ``.env`` preservation — pre-existing lines unrelated to
     ``MLFLOW_EXPERIMENT_ID`` survive the rewrite.
  3. Idempotent re-run — when the experiment already exists, the existing
     id is reused (no duplicate creation) and the ``.env`` file ends up with
     a single ``MLFLOW_EXPERIMENT_ID=`` line.
"""

from __future__ import annotations

import sys
import types
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from apx_agent.bootstrap import (
    _DEFAULT_BUNDLE_TARGET,
    _DEFAULT_MLFLOW_TRACKING_URI,
    _resolve_target,
    _resolve_tracking_uri,
    init_apps_experiment,
    provision_lakehouse_observability,
    provision_memory_backends,
)


@pytest.fixture
def fake_mlflow(monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    """Install a stub ``mlflow`` module in ``sys.modules``.

    ``init_apps_experiment`` imports mlflow lazily, so we can fake the whole
    surface (``set_tracking_uri`` + ``tracking.MlflowClient``) without
    requiring mlflow to be installed in the test env. Returns the namespace
    so individual tests can inspect calls / set return values.
    """
    client = MagicMock()
    # Default to "no existing experiment" — tests override per-case.
    client.get_experiment_by_name.return_value = None
    client.create_experiment.return_value = "exp-123"

    tracking_mod = types.ModuleType("mlflow.tracking")
    tracking_mod.MlflowClient = lambda: client  # type: ignore[attr-defined]
    fake = types.SimpleNamespace(
        set_tracking_uri=MagicMock(),
        set_experiment=MagicMock(),
        tracking=tracking_mod,
    )
    monkeypatch.setitem(sys.modules, "mlflow", fake)
    monkeypatch.setitem(sys.modules, "mlflow.tracking", tracking_mod)
    entities_mod = types.ModuleType("mlflow.entities")
    trace_location_mod = types.ModuleType("mlflow.entities.trace_location")

    class UnityCatalog:
        def __init__(
            self,
            *,
            catalog_name: str,
            schema_name: str,
            table_prefix: str | None = None,
        ) -> None:
            self.catalog_name = catalog_name
            self.schema_name = schema_name
            self.table_prefix = table_prefix

    trace_location_mod.UnityCatalog = UnityCatalog  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mlflow.entities", entities_mod)
    monkeypatch.setitem(sys.modules, "mlflow.entities.trace_location", trace_location_mod)
    # init_apps_experiment also references mlflow.tracking — make sure the
    # attribute lookup ``mlflow.tracking.MlflowClient`` resolves through the
    # stub namespace.
    return types.SimpleNamespace(mlflow=fake, client=client)


# ---------------------------------------------------------------------------
# Test 1: creation path — experiment is created and .env gets the id
# ---------------------------------------------------------------------------


def test_init_creates_experiment_and_writes_env(
    fake_mlflow: types.SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Force a deterministic user/target so the experiment path is predictable.
    monkeypatch.setenv("DATABRICKS_USER", "alice@example.com")
    monkeypatch.setenv("BUNDLE_TARGET", "dev")
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)

    env_file = tmp_path / ".env"
    path, exp_id = init_apps_experiment(
        agent_name="my-agent",
        env_path=str(env_file),
    )

    assert path == "/Users/alice@example.com/my-agent-dev"
    assert exp_id == "exp-123"

    # MLflow client was asked to create the experiment with the right name.
    fake_mlflow.client.get_experiment_by_name.assert_called_once_with(
        "/Users/alice@example.com/my-agent-dev"
    )
    fake_mlflow.client.create_experiment.assert_called_once_with(
        "/Users/alice@example.com/my-agent-dev"
    )
    # Default tracking URI is "databricks".
    fake_mlflow.mlflow.set_tracking_uri.assert_called_once_with("databricks")

    # .env now contains the id.
    contents = env_file.read_text()
    assert "MLFLOW_EXPERIMENT_ID=exp-123" in contents


# ---------------------------------------------------------------------------
# Test 2: .env write preserves existing lines
# ---------------------------------------------------------------------------


def test_init_preserves_existing_env_lines(
    fake_mlflow: types.SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABRICKS_USER", "alice")
    monkeypatch.setenv("BUNDLE_TARGET", "dev")

    env_file = tmp_path / ".env"
    env_file.write_text(
        "DATABRICKS_CONFIG_PROFILE=DEFAULT\n"
        "SOME_OTHER_VAR=keep-me\n"
        "MLFLOW_EXPERIMENT_ID=stale-id\n"
    )

    init_apps_experiment(agent_name="my-agent", env_path=str(env_file))

    lines = env_file.read_text().splitlines()
    # Unrelated lines survive.
    assert "DATABRICKS_CONFIG_PROFILE=DEFAULT" in lines
    assert "SOME_OTHER_VAR=keep-me" in lines
    # Old experiment id is replaced, not duplicated.
    exp_lines = [l for l in lines if l.startswith("MLFLOW_EXPERIMENT_ID=")]
    assert exp_lines == ["MLFLOW_EXPERIMENT_ID=exp-123"]


# ---------------------------------------------------------------------------
# Test 3: idempotent re-run — existing experiment reused, single id line
# ---------------------------------------------------------------------------


def test_init_is_idempotent_when_experiment_exists(
    fake_mlflow: types.SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABRICKS_USER", "alice")
    monkeypatch.setenv("BUNDLE_TARGET", "dev")

    # Pretend the experiment already exists with id "exp-existing".
    existing = MagicMock()
    existing.experiment_id = "exp-existing"
    fake_mlflow.client.get_experiment_by_name.return_value = existing

    env_file = tmp_path / ".env"

    # First run — no .env yet.
    path1, id1 = init_apps_experiment(
        agent_name="my-agent", env_path=str(env_file)
    )
    # Second run — same fixture, .env now exists.
    path2, id2 = init_apps_experiment(
        agent_name="my-agent", env_path=str(env_file)
    )

    assert path1 == path2 == "/Users/alice/my-agent-dev"
    assert id1 == id2 == "exp-existing"

    # create_experiment was never called — we reused the existing one both times.
    fake_mlflow.client.create_experiment.assert_not_called()

    # And the .env file has exactly one MLFLOW_EXPERIMENT_ID line.
    lines = env_file.read_text().splitlines()
    exp_lines = [l for l in lines if l.startswith("MLFLOW_EXPERIMENT_ID=")]
    assert exp_lines == ["MLFLOW_EXPERIMENT_ID=exp-existing"]


def test_init_binds_uc_trace_location(
    fake_mlflow: types.SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABRICKS_USER", "alice")
    monkeypatch.setenv("BUNDLE_TARGET", "dev")
    experiment = MagicMock()
    experiment.experiment_id = "exp-uc"
    fake_mlflow.mlflow.set_experiment.return_value = experiment

    env_file = tmp_path / ".env"
    path, exp_id = init_apps_experiment(
        agent_name="my-agent",
        env_path=str(env_file),
        catalog_name="samples",
        schema_name="tpch",
        table_prefix="apx_my_agent",
    )

    assert path == "/Users/alice/my-agent-dev"
    assert exp_id == "exp-uc"
    fake_mlflow.client.get_experiment_by_name.assert_not_called()
    fake_mlflow.client.create_experiment.assert_not_called()
    fake_mlflow.mlflow.set_experiment.assert_called_once()
    kwargs = fake_mlflow.mlflow.set_experiment.call_args.kwargs
    assert kwargs["experiment_name"] == "/Users/alice/my-agent-dev"
    loc = kwargs["trace_location"]
    assert loc.catalog_name == "samples"
    assert loc.schema_name == "tpch"
    assert loc.table_prefix == "apx_my_agent"
    assert "MLFLOW_EXPERIMENT_ID=exp-uc" in env_file.read_text()


def test_provision_lakehouse_observability_skips_without_warehouse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MLFLOW_TRACING_SQL_WAREHOUSE_ID", raising=False)
    sql_path = tmp_path / ".apx" / "sql" / "apx_agent_timeline.sql"
    sql_path.parent.mkdir(parents=True)
    sql_path.write_text("CREATE VIEW v AS SELECT 1;")

    lines = provision_lakehouse_observability(
        catalog_name="samples",
        schema_name="tpch",
        table_prefix="apx_my_agent",
        sql_path=str(sql_path),
    )

    assert lines == [
        "  skip   observability SQL — set MLFLOW_TRACING_SQL_WAREHOUSE_ID "
        "to create apx_agent_timeline"
    ]


def test_provision_lakehouse_observability_applies_sql(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = MagicMock()
    sdk_mod = types.ModuleType("databricks.sdk")
    sdk_mod.WorkspaceClient = lambda: ws  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "databricks.sdk", sdk_mod)
    monkeypatch.setenv("MLFLOW_TRACING_SQL_WAREHOUSE_ID", "wh-123")

    calls: list[tuple[Any, str, str | None]] = []

    def fake_run_sql(
        workspace: Any,
        statement: str,
        *,
        warehouse_id: str | None = None,
    ) -> list[dict[str, Any]]:
        calls.append((workspace, statement, warehouse_id))
        return []

    monkeypatch.setattr("apx_agent._sql.run_sql", fake_run_sql)
    sql_path = tmp_path / ".apx" / "sql" / "apx_agent_timeline.sql"
    sql_path.parent.mkdir(parents=True)
    sql_path.write_text("CREATE TABLE t (id INT); CREATE VIEW v AS SELECT * FROM t;")

    lines = provision_lakehouse_observability(
        catalog_name="samples",
        schema_name="tpch",
        table_prefix="apx_my_agent",
        sql_path=str(sql_path),
    )

    assert [c[1] for c in calls] == [
        "CREATE TABLE t (id INT)",
        "CREATE VIEW v AS SELECT * FROM t",
    ]
    assert [c[2] for c in calls] == ["wh-123", "wh-123"]
    assert lines == [
        "  apply  observability SQL "
        "samples.tpch.apx_agent_timeline with prefix apx_my_agent (2 statements)"
    ]


# ---------------------------------------------------------------------------
# Test 4: provision_memory_backends still SEES a SESSION-only lakebase config
# (no [tool.apx.agent.memory] block). Lakebase needs no provisioning now — the
# connection is host + OAuth token — but the session-only branch must not be
# swallowed by the `cfg.memory is None` early-return (the original regression).
# ---------------------------------------------------------------------------


def test_provision_session_only_lakebase_is_not_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session-only lakebase config reaches provisioning and emits the no-op line."""
    import apx_agent._inspection as _inspection
    import apx_agent._defaults as _defaults

    session = types.SimpleNamespace(
        type="lakebase", host="${LAKEBASE_HOST}", database="my_agent", table_name=None
    )
    cfg = types.SimpleNamespace(memory=None, session=session)
    monkeypatch.setattr(_inspection, "_load_agent_config", lambda **_: cfg)
    ws = MagicMock()
    monkeypatch.setattr(_defaults, "_make_workspace_client", lambda: ws)

    lines = provision_memory_backends()

    # No instance is ever created (that path is gone), but the branch fired.
    ws.database.create_database_instance_and_wait.assert_not_called()
    assert any("skip   lakebase" in l for l in lines), lines


# ---------------------------------------------------------------------------
# Shared explicit-value-or-env defaulting: both _resolve_target and
# _resolve_tracking_uri delegate to one private helper, so both must behave
# identically — including the asymmetry that only the explicit value is
# checked for truthiness (an env var set to "" comes back as "").
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("resolver", "env_var", "default"),
    [
        (_resolve_target, "BUNDLE_TARGET", _DEFAULT_BUNDLE_TARGET),
        (_resolve_tracking_uri, "MLFLOW_TRACKING_URI", _DEFAULT_MLFLOW_TRACKING_URI),
    ],
    ids=["target", "tracking-uri"],
)
class TestSharedEnvDefaulting:
    def test_explicit_value_wins_over_env(
        self,
        resolver: Callable[[str | None], str],
        env_var: str,
        default: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(env_var, "from-env")
        assert resolver("explicit-value") == "explicit-value"

    def test_none_falls_back_to_env(
        self,
        resolver: Callable[[str | None], str],
        env_var: str,
        default: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(env_var, "from-env")
        assert resolver(None) == "from-env"

    def test_missing_env_var_gives_default(
        self,
        resolver: Callable[[str | None], str],
        env_var: str,
        default: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.delenv(env_var, raising=False)
        assert resolver(None) == default

    def test_empty_explicit_value_falls_back_to_env(
        self,
        resolver: Callable[[str | None], str],
        env_var: str,
        default: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(env_var, "from-env")
        assert resolver("") == "from-env"

    def test_env_set_to_empty_string_is_returned_as_is(
        self,
        resolver: Callable[[str | None], str],
        env_var: str,
        default: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv(env_var, "")
        assert resolver(None) == ""
