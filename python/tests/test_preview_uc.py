"""Preview environments, stage 4 (#1320): Unity Catalog schema clones per preview."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import click
import pytest
from click.testing import CliRunner
from databricks.sdk.errors import NotFound

from apx_agent import _preview as pv
from apx_agent import _preview_genie as pgenie
from apx_agent import _preview_uc as puc
from apx_agent import _genie_space_as_code as gs
from apx_agent.catalog import UC_TABLE_OVERRIDES_ENV, apply_table_override
from apx_agent.cli import main

HOST = "https://example-workspace.cloud.databricks.com"
MAIN_ID = "01ef0123456789abcdef0123456789ab"
COPY_ID = "02ef0123456789abcdef0123456789ab"
MARKER = "[apx-preview branch=feature-x]"


@pytest.fixture(autouse=True)
def _clean_ci_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """CI/TTY guards must see a local shell: no CI markers, no head-ref leak."""
    for var in ("CI", "GITHUB_ACTIONS", "GITHUB_HEAD_REF"):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# project fixtures
# ---------------------------------------------------------------------------

_PYPROJECT = """\
[project]
name = "proof"
version = "0"

[tool.apx.deploy]
name = "proof"
backend = "apps_api"
entrypoint = "app"

[tool.apx.preview]
warehouse_id = "wh-1"
uc_tables = ["main.sales.customers"]
"""

_PLAIN_PYPROJECT = """\
[project]
name = "proof"
version = "0"

[tool.apx.deploy]
name = "proof"
backend = "apps_api"
entrypoint = "app"
"""

_AGENT_PY = (
    "from apx_agent import LlmAgent\n"
    "from apx_agent._resources import ResourceSpec\n"
    'orders = ResourceSpec("uc_table", "main.sales.orders")\n'
    'by_kind = ResourceSpec(kind="uc_table", identifier="main.sales.payments")\n'
    'other = ResourceSpec("lakebase_instance", "proof-db")\n'
    'agent = LlmAgent(name="proof", instructions="Be helpful.")\n'
)


def _project(tmp_path: Path, *, agent_py: bool = True) -> Path:
    (tmp_path / "pyproject.toml").write_text(_PYPROJECT)
    if agent_py:
        (tmp_path / "agent.py").write_text(_AGENT_PY)
    return tmp_path


def _ctx(
    cwd: Path,
    *,
    slug: str = "feature-x",
    clone_tables: bool = True,
    clone_mode: str = "shallow",
    strict: bool = False,
    apply_grants: bool = False,
    assume_yes: bool = False,
) -> pv.PreviewContext:
    return pv.PreviewContext(
        base_app_name="proof", app_name="proof-feature-x", slug=slug,
        branch="feature/x", pr=None, bundle_target="dev", profile="ci",
        cwd=cwd, branch_ttl_seconds=86400,
        clone_tables=clone_tables, clone_mode=clone_mode, strict=strict,
        apply_grants=apply_grants, assume_yes=assume_yes,
    )


_PROVIDER = puc.UC_CLONE_PROVIDER


# ---------------------------------------------------------------------------
# fake SQL executor (injected — no live workspace)
# ---------------------------------------------------------------------------


@dataclass
class FakeSql:
    """Injectable replacement for ``apx_agent._preview_uc.run_sql``.

    Records every statement and answers the information_schema / DESCRIBE
    reads from in-memory state; anything matching ``fail_on`` raises.
    """

    schema_comments: dict[str, str | None] = field(default_factory=dict)
    """``catalog.schema`` -> marker comment; a missing key means the schema does not exist."""
    table_types: dict[str, dict[str, str]] = field(default_factory=dict)
    """``catalog.schema`` -> {table: table_type}; also the existing-clone listing."""
    sizes: dict[str, int] = field(default_factory=dict)
    """``catalog.schema.table`` -> sizeInBytes for DESCRIBE DETAIL."""
    fail_on: set[str] = field(default_factory=set)
    statements: list[str] = field(default_factory=list)
    warehouses: list[str | None] = field(default_factory=list)

    def __call__(self, ws: Any, statement: str, **kwargs: Any) -> list[dict[str, Any]]:
        self.statements.append(statement)
        self.warehouses.append(kwargs.get("warehouse_id"))
        for needle in self.fail_on:
            if needle in statement:
                raise RuntimeError(f"boom: {needle}")
        catalog = statement.split("`")[1]
        params = {p["name"]: p["value"] for p in kwargs.get("parameters") or []}
        schema = params.get("schema_name")
        if "information_schema.schemata" in statement:
            key = f"{catalog}.{schema}"
            if key not in self.schema_comments:
                return []
            return [{"schema_name": schema, "comment": self.schema_comments[key]}]
        if "information_schema.tables" in statement:
            types = self.table_types.get(f"{catalog}.{schema}", {})
            if "table_type" in statement:
                return [{"table_name": name, "table_type": kind} for name, kind in types.items()]
            return [{"table_name": name} for name in types]
        if statement.startswith("DESCRIBE DETAIL"):
            name = statement.removeprefix("DESCRIBE DETAIL ").replace("`", "")
            if name not in self.sizes:
                return []
            return [{"sizeInBytes": self.sizes[name]}]
        return []

    def writes(self) -> list[str]:
        return [s for s in self.statements if s.startswith(("CREATE", "DROP", "GRANT"))]


@pytest.fixture
def sql(monkeypatch: pytest.MonkeyPatch) -> FakeSql:
    fake = FakeSql()
    monkeypatch.setattr("apx_agent._preview_uc.run_sql", fake)
    # apply_grant_plan imports run_sql lazily from _sql, so patch the source too
    monkeypatch.setattr("apx_agent._sql.run_sql", fake)
    return fake


def _ws() -> Any:
    ws = MagicMock(name="ws")
    ws.apps.get.return_value = SimpleNamespace(service_principal_client_id="sp-1")
    return ws


def _no_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "databricks.sdk.WorkspaceClient",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("workspace client built during --dry-run")),
    )


# ---------------------------------------------------------------------------
# naming
# ---------------------------------------------------------------------------


def test_clone_schema_name_basic() -> None:
    assert puc.clone_schema_name("sales", "feature-x") == "sales__feature_x"
    assert puc.clone_schema_name("sales", "pr-42") == "sales__pr_42"
    # a hyphenated source schema is sanitized too; the name is safe unquoted
    assert puc.clone_schema_name("my-schema", "feature-x") == "my_schema__feature_x"


def test_clone_schema_name_cap_and_stable_hash() -> None:
    long_slug = "release-" + "x" * 200
    name = puc.clone_schema_name("sales", long_slug)
    assert len(name) == puc.MAX_CLONE_SCHEMA_LEN
    assert name == puc.clone_schema_name("sales", long_slug)  # stable
    # a stable hash suffix keeps colliding prefixes distinct
    other = puc.clone_schema_name("sales", "release-" + "x" * 199 + "y")
    assert name != other
    assert all(ch.isalnum() or ch == "_" for ch in name)


def test_parse_table_name_validates() -> None:
    assert puc.parse_table_name("main.sales.orders", origin="test") == ["main", "sales", "orders"]
    with pytest.raises(click.ClickException, match="three-level"):
        puc.parse_table_name("sales.orders", origin="test")
    with pytest.raises(click.ClickException, match="empty name part"):
        puc.parse_table_name("main..orders", origin="test")
    with pytest.raises(click.ClickException, match="backtick"):
        puc.parse_table_name("main.sales.`orders`", origin="test")


# ---------------------------------------------------------------------------
# declared tables and settings
# ---------------------------------------------------------------------------


def test_resolve_clone_tables_reads_agent_py_and_the_include_list(tmp_path: Path) -> None:
    _project(tmp_path)
    tables = puc.resolve_clone_tables(tmp_path)
    # positional and keyword ResourceSpec forms, the include list; other kinds excluded
    assert tables == ["main.sales.orders", "main.sales.payments", "main.sales.customers"]


def test_resolve_clone_tables_dedupes_and_validates(tmp_path: Path) -> None:
    _project(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        _PLAIN_PYPROJECT + '\n[tool.apx.preview]\nuc_tables = ["main.sales.orders", "main.sales.orders"]\n'
    )
    # agent.py contributes orders and payments; the include list repeats orders
    assert puc.resolve_clone_tables(tmp_path) == ["main.sales.orders", "main.sales.payments"]
    (tmp_path / "pyproject.toml").write_text(
        _PLAIN_PYPROJECT + '\n[tool.apx.preview]\nuc_tables = "main.sales.orders"\n'
    )
    with pytest.raises(click.ClickException, match="must be a list"):
        puc.resolve_clone_tables(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        _PLAIN_PYPROJECT + '\n[tool.apx.preview]\nuc_tables = ["two.parts"]\n'
    )
    with pytest.raises(click.ClickException, match="three-level"):
        puc.resolve_clone_tables(tmp_path)


def test_resolve_clone_enabled_flag_beats_config(tmp_path: Path) -> None:
    _project(tmp_path)
    assert puc.resolve_clone_enabled(False, tmp_path) is False
    assert puc.resolve_clone_enabled(True, tmp_path) is True
    (tmp_path / "pyproject.toml").write_text(_PLAIN_PYPROJECT + "\n[tool.apx.preview]\nclone_tables = true\n")
    assert puc.resolve_clone_enabled(False, tmp_path) is True
    (tmp_path / "pyproject.toml").write_text(_PLAIN_PYPROJECT + "\n[tool.apx.preview]\nclone_tables = 1\n")
    with pytest.raises(click.ClickException, match="true or false"):
        puc.resolve_clone_enabled(False, tmp_path)


def test_resolve_warehouse_id_precedence(tmp_path: Path) -> None:
    _project(tmp_path)
    assert puc.resolve_warehouse_id(tmp_path) == "wh-1"  # the config wins
    # the declared Genie file's warehouse is the fallback
    (tmp_path / "pyproject.toml").write_text(
        _PLAIN_PYPROJECT + '\n[tool.apx.preview]\ngenie_spaces = ["genie/sales.yml"]\n'
    )
    genie_dir = tmp_path / "genie"
    genie_dir.mkdir()
    gs.dump_config(
        gs.GenieSpaceConfig(
            title="Sales", warehouse_id="wh-genie",
            serialized_space={"version": 2, "data_sources": {"tables": []}},
            deployments={},
        ),
        genie_dir / "sales.yml",
    )
    assert puc.resolve_warehouse_id(tmp_path) == "wh-genie"
    (tmp_path / "pyproject.toml").write_text(_PLAIN_PYPROJECT)
    assert puc.resolve_warehouse_id(tmp_path) is None
    with pytest.raises(click.ClickException, match="needs a SQL warehouse"):
        puc.require_warehouse_id(tmp_path)


def test_deep_clone_confirm_bytes_validation(tmp_path: Path) -> None:
    _project(tmp_path)
    assert puc._deep_clone_confirm_bytes(tmp_path) == puc.DEFAULT_DEEP_CLONE_CONFIRM_BYTES
    assert puc.DEFAULT_DEEP_CLONE_CONFIRM_BYTES == 10 * 1024**3  # documented default
    (tmp_path / "pyproject.toml").write_text(
        _PLAIN_PYPROJECT + "\n[tool.apx.preview]\ndeep_clone_confirm_bytes = 1024\n"
    )
    assert puc._deep_clone_confirm_bytes(tmp_path) == 1024
    (tmp_path / "pyproject.toml").write_text(
        _PLAIN_PYPROJECT + '\n[tool.apx.preview]\ndeep_clone_confirm_bytes = "lots"\n'
    )
    with pytest.raises(click.ClickException, match="positive byte count"):
        puc._deep_clone_confirm_bytes(tmp_path)


# ---------------------------------------------------------------------------
# plan lines (side-effect free)
# ---------------------------------------------------------------------------


def test_plan_disabled_points_at_the_flag(tmp_path: Path) -> None:
    _project(tmp_path)
    plan = _PROVIDER.plan(_ctx(tmp_path, clone_tables=False))
    assert "--clone-tables" in plan and "clone_tables = true" in plan
    assert "no SQL calls" in plan


def test_plan_names_schema_tables_mode_rewrite_bind_and_grants(tmp_path: Path) -> None:
    _project(tmp_path)
    plan = _PROVIDER.plan(_ctx(tmp_path))
    assert "`main`.`sales__feature_x`" in plan
    assert MARKER in plan
    assert "reused when marked, refused when unmarked" in plan
    assert "shallow-clone `main.sales.orders` -> `main.sales__feature_x.orders`" in plan
    assert UC_TABLE_OVERRIDES_ENV in plan
    assert "APX_CATALOG/APX_SCHEMA" in plan
    assert "metric views" in plan and "updated in place" in plan
    assert "keeps main's identifier" in plan
    assert "GRANT USE CATALOG / USE SCHEMA / SELECT" in plan and "--apply-grants" in plan
    assert "never on main" in plan
    assert "--yes" not in plan  # shallow needs no confirmation


def test_plan_deep_mode_names_the_threshold(tmp_path: Path) -> None:
    _project(tmp_path)
    plan = _PROVIDER.plan(_ctx(tmp_path, clone_mode="deep"))
    assert "deep-clone" in plan
    assert "deep_clone_confirm_bytes" in plan and "--yes" in plan


def test_down_plan_names_drop_marker_tolerance_and_order(tmp_path: Path) -> None:
    _project(tmp_path)
    down_plan = _PROVIDER.down_plan(_ctx(tmp_path))
    assert "drop schema `main`.`sales__feature_x` CASCADE" in down_plan
    assert MARKER in down_plan
    assert "already-gone tolerated" in down_plan and "unmarked refused" in down_plan
    assert "after the Genie copies are deleted" in down_plan


def test_down_plan_without_declarations_is_quiet(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(_PLAIN_PYPROJECT)
    assert "no clone schemas to drop" in _PROVIDER.down_plan(_ctx(tmp_path))


# ---------------------------------------------------------------------------
# prepare: schema, clones, idempotence, bind env
# ---------------------------------------------------------------------------


def test_prepare_creates_the_marked_schema_and_shallow_clones(tmp_path: Path, sql: FakeSql) -> None:
    _project(tmp_path)
    sql.table_types["main.sales"] = {"orders": "MANAGED", "payments": "EXTERNAL", "customers": "MANAGED"}
    ctx = _ctx(tmp_path)
    env = _PROVIDER.prepare(ctx, _ws())
    creates = [s for s in sql.writes() if s.startswith("CREATE")]
    assert (
        f"CREATE SCHEMA IF NOT EXISTS `main`.`sales__feature_x` COMMENT '{MARKER}'" in creates
    )
    clones = sorted(s for s in creates if s.startswith("CREATE TABLE"))
    assert clones == [
        "CREATE TABLE `main`.`sales__feature_x`.`customers` SHALLOW CLONE `main`.`sales`.`customers`",
        "CREATE TABLE `main`.`sales__feature_x`.`orders` SHALLOW CLONE `main`.`sales`.`orders`",
        "CREATE TABLE `main`.`sales__feature_x`.`payments` SHALLOW CLONE `main`.`sales`.`payments`",
    ]
    expected = {
        "main.sales.customers": "main.sales__feature_x.customers",
        "main.sales.orders": "main.sales__feature_x.orders",
        "main.sales.payments": "main.sales__feature_x.payments",
    }
    assert json.loads(env[UC_TABLE_OVERRIDES_ENV]) == expected
    assert ctx.handoff[pv.UC_TABLE_MAP_HANDOFF_KEY] == expected
    # the single-schema scaffold convention: catalog/schema env points at the clone
    assert env["APX_CATALOG"] == "main"
    assert env["APX_SCHEMA"] == "sales__feature_x"
    assert all(warehouse == "wh-1" for warehouse in sql.warehouses)


def test_prepare_multi_schema_binds_only_the_map(tmp_path: Path, sql: FakeSql) -> None:
    _project(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        _PLAIN_PYPROJECT
        + '\n[tool.apx.preview]\nwarehouse_id = "wh-1"\nuc_tables = ["main.sales.orders", "mart.core.facts"]\n'
    )
    sql.table_types["main.sales"] = {"orders": "MANAGED"}
    sql.table_types["mart.core"] = {"facts": "MANAGED"}
    env = _PROVIDER.prepare(_ctx(tmp_path), _ws())
    assert json.loads(env[UC_TABLE_OVERRIDES_ENV]) == {
        "main.sales.orders": "main.sales__feature_x.orders",
        "mart.core.facts": "mart.core__feature_x.facts",
    }
    assert "APX_CATALOG" not in env and "APX_SCHEMA" not in env
    assert "CREATE SCHEMA IF NOT EXISTS `mart`.`core__feature_x` COMMENT" in "\n".join(sql.writes())


def test_prepare_reup_reuses_the_marked_schema_and_keeps_existing_clones(
    tmp_path: Path, sql: FakeSql
) -> None:
    _project(tmp_path)
    sql.schema_comments["main.sales__feature_x"] = MARKER  # a previous up created it
    sql.table_types["main.sales"] = {"orders": "MANAGED", "payments": "MANAGED", "customers": "MANAGED"}
    sql.table_types["main.sales__feature_x"] = {"orders": "MANAGED"}  # orders already cloned
    env = _PROVIDER.prepare(_ctx(tmp_path), _ws())
    creates = sql.writes()
    assert not any(s.startswith("CREATE SCHEMA") for s in creates)  # the marked schema is reused
    assert not any("orders" in s for s in creates if s.startswith("CREATE TABLE"))  # kept, never re-cloned
    assert "CREATE TABLE `main`.`sales__feature_x`.`payments` SHALLOW CLONE" in "\n".join(creates)
    assert json.loads(env[UC_TABLE_OVERRIDES_ENV])["main.sales.orders"] == "main.sales__feature_x.orders"


def test_prepare_refuses_an_unmarked_schema(tmp_path: Path, sql: FakeSql) -> None:
    _project(tmp_path)
    sql.schema_comments["main.sales__feature_x"] = "someone else's schema"
    with pytest.raises(click.ClickException, match="refusing to use it as a preview clone schema"):
        _PROVIDER.prepare(_ctx(tmp_path), _ws())
    assert sql.writes() == []  # nothing created or cloned


def test_prepare_deep_clone_needs_the_flag_and_confirms_over_the_threshold(
    tmp_path: Path, sql: FakeSql
) -> None:
    _project(tmp_path)
    sql.table_types["main.sales"] = {"orders": "MANAGED", "payments": "MANAGED", "customers": "MANAGED"}
    sql.sizes = {
        "main.sales.orders": 6 * 1024**3,
        "main.sales.payments": 5 * 1024**3,
        "main.sales.customers": 1024,
    }
    deep_ctx = _ctx(tmp_path, clone_mode="deep")
    with pytest.raises(click.ClickException, match="Rerun with --yes"):
        _PROVIDER.prepare(deep_ctx, _ws())
    assert not any(s.startswith("CREATE TABLE") for s in sql.writes())  # refused before any copy
    assert not any("SHALLOW" in s for s in sql.statements)  # deep never falls back to shallow
    confirmed = _PROVIDER.prepare(_ctx(tmp_path, clone_mode="deep", assume_yes=True), _ws())
    statements = "\n".join(sql.statements)
    assert "CREATE TABLE `main`.`sales__feature_x`.`orders` DEEP CLONE `main`.`sales`.`orders`" in statements
    assert confirmed[UC_TABLE_OVERRIDES_ENV]


def test_prepare_deep_clone_under_the_threshold_proceeds(tmp_path: Path, sql: FakeSql) -> None:
    _project(tmp_path)
    sql.table_types["main.sales"] = {"orders": "MANAGED", "payments": "MANAGED", "customers": "MANAGED"}
    sql.sizes = {"main.sales.orders": 100, "main.sales.payments": 100, "main.sales.customers": 100}
    env = _PROVIDER.prepare(_ctx(tmp_path, clone_mode="deep"), _ws())
    assert "DEEP CLONE" in "\n".join(sql.statements)
    assert env[UC_TABLE_OVERRIDES_ENV]


def test_prepare_skips_views_and_missing_tables_with_a_reason(
    tmp_path: Path, sql: FakeSql, capsys: Any
) -> None:
    _project(tmp_path)
    sql.table_types["main.sales"] = {
        "orders": "MANAGED",
        "payments": "VIEW",
        # customers absent from information_schema: function, volume, model, or a typo
    }
    env = _PROVIDER.prepare(_ctx(tmp_path), _ws())
    err = capsys.readouterr().err
    assert "skipped main.sales.payments (a view; only tables are cloned)" in err
    assert "skipped main.sales.customers" in err and "out of scope" in err
    # skipped tables keep main's identifier: neither the map nor the app env points at a clone
    assert json.loads(env[UC_TABLE_OVERRIDES_ENV]) == {"main.sales.orders": "main.sales__feature_x.orders"}


def test_prepare_reports_a_failed_clone_without_failing(tmp_path: Path, sql: FakeSql, capsys: Any) -> None:
    _project(tmp_path)
    sql.table_types["main.sales"] = {"orders": "MANAGED", "payments": "MANAGED", "customers": "MANAGED"}
    sql.fail_on.add("payments")
    env = _PROVIDER.prepare(_ctx(tmp_path), _ws())
    err = capsys.readouterr().err
    assert "clone failed for main.sales.payments" in err
    assert "keeps main's table" in err
    assert json.loads(env[UC_TABLE_OVERRIDES_ENV]) == {
        "main.sales.customers": "main.sales__feature_x.customers",
        "main.sales.orders": "main.sales__feature_x.orders",
    }


def test_prepare_strict_fails_on_an_unclonable_table(tmp_path: Path, sql: FakeSql) -> None:
    _project(tmp_path)
    sql.table_types["main.sales"] = {"orders": "MANAGED", "payments": "MANAGED", "customers": "MANAGED"}
    sql.fail_on.add("payments")
    with pytest.raises(click.ClickException, match="--strict"):
        _PROVIDER.prepare(_ctx(tmp_path, strict=True), _ws())


def test_prepare_disabled_makes_no_sql_calls(tmp_path: Path, sql: FakeSql) -> None:
    _project(tmp_path)
    assert _PROVIDER.prepare(_ctx(tmp_path, clone_tables=False), _ws()) == {}
    assert sql.statements == []


def test_prepare_without_a_warehouse_fails_clearly(tmp_path: Path, sql: FakeSql) -> None:
    _project(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        _PLAIN_PYPROJECT + '\n[tool.apx.preview]\nuc_tables = ["main.sales.orders"]\n'
    )
    with pytest.raises(click.ClickException, match="needs a SQL warehouse"):
        _PROVIDER.prepare(_ctx(tmp_path), _ws())
    assert sql.writes() == []


def test_prepare_only_reads_main_never_writes_it(tmp_path: Path, sql: FakeSql) -> None:
    _project(tmp_path)
    sql.table_types["main.sales"] = {"orders": "MANAGED", "payments": "MANAGED", "customers": "MANAGED"}
    _PROVIDER.prepare(_ctx(tmp_path), _ws())
    for statement in sql.writes():
        # every write targets the clone schema; main's schema appears only as a CLONE source
        assert "sales__feature_x" in statement


# ---------------------------------------------------------------------------
# up: printed grants and the --apply-grants path
# ---------------------------------------------------------------------------


def _prepared_ctx(tmp_path: Path, sql: FakeSql, **kwargs: Any) -> pv.PreviewContext:
    _project(tmp_path)
    ctx = _ctx(tmp_path, **kwargs)
    sql.table_types["main.sales"] = {"orders": "MANAGED", "payments": "MANAGED", "customers": "MANAGED"}
    _PROVIDER.prepare(ctx, _ws())
    sql.statements.clear()
    return ctx


def test_up_prints_grants_and_applies_nothing_without_the_flag(
    tmp_path: Path, sql: FakeSql, capsys: Any
) -> None:
    ctx = _prepared_ctx(tmp_path, sql)
    _PROVIDER.up(ctx, _ws())
    err = capsys.readouterr().err
    assert "GRANT USE CATALOG ON CATALOG `main` TO `sp-1`" in err
    assert "GRANT USE SCHEMA ON SCHEMA `main`.`sales__feature_x` TO `sp-1`" in err
    assert "GRANT SELECT ON TABLE `main`.`sales__feature_x`.`orders` TO `sp-1`" in err
    assert "never on main" in err and "--apply-grants" in err
    assert "main`.`sales`" not in err  # main's schema is never granted on
    assert sql.statements == []  # printed only: no GRANT ran


def test_up_apply_grants_runs_per_statement_outcomes(tmp_path: Path, sql: FakeSql, capsys: Any) -> None:
    ctx = _prepared_ctx(tmp_path, sql, apply_grants=True)
    sql.fail_on.add("sales__feature_x`.`payments")
    with pytest.raises(click.ClickException, match="grant statements failed"):
        _PROVIDER.up(ctx, _ws())
    grants = [s for s in sql.statements if s.startswith("GRANT")]
    assert grants[0].startswith("GRANT USE CATALOG")
    assert any(s.startswith("GRANT USE SCHEMA") for s in grants)
    assert all("sales__feature_x" in s or "USE CATALOG" in s for s in grants)  # clones only
    err = capsys.readouterr().err
    assert "granted — GRANT SELECT ON TABLE `main`.`sales__feature_x`.`orders`" in err
    assert "GRANT FAILED — GRANT SELECT ON TABLE `main`.`sales__feature_x`.`payments`" in err


def test_up_apply_grants_prints_each_statement_once(tmp_path: Path, sql: FakeSql, capsys: Any) -> None:
    """#1342: --apply-grants prints one line per statement (its outcome), not the list twice."""
    ctx = _prepared_ctx(tmp_path, sql, apply_grants=True)
    _PROVIDER.up(ctx, _ws())
    err = capsys.readouterr().err
    table_map = ctx.handoff[pv.UC_TABLE_MAP_HANDOFF_KEY]
    for statement in puc.grant_statements(table_map, "sp-1"):
        assert err.count(statement) == 1
        assert f"# uc: granted — {statement}" in err
    assert "needs these grants" not in err  # no print-the-list-then-apply duplication


def test_up_without_a_principal_fails_loudly(tmp_path: Path, sql: FakeSql) -> None:
    ctx = _prepared_ctx(tmp_path, sql)
    ws = MagicMock(name="ws")
    ws.apps.get.return_value = SimpleNamespace(service_principal_client_id=None)
    with pytest.raises(click.ClickException, match="has no service principal"):
        _PROVIDER.up(ctx, ws)


def test_up_without_clones_is_quiet(tmp_path: Path, sql: FakeSql, capsys: Any) -> None:
    _project(tmp_path)
    _PROVIDER.up(_ctx(tmp_path, clone_tables=False), _ws())
    assert sql.statements == []
    assert capsys.readouterr().err == ""


def test_grant_statements_orders_catalog_schema_tables() -> None:
    statements = puc.grant_statements(
        {"main.sales.orders": "main.sales__feature_x.orders",
         "main.sales.customers": "main.sales__feature_x.customers"},
        "sp-1",
    )
    assert statements == [
        "GRANT USE CATALOG ON CATALOG `main` TO `sp-1`",
        "GRANT USE SCHEMA ON SCHEMA `main`.`sales__feature_x` TO `sp-1`",
        "GRANT SELECT ON TABLE `main`.`sales__feature_x`.`orders` TO `sp-1`",
        "GRANT SELECT ON TABLE `main`.`sales__feature_x`.`customers` TO `sp-1`",
    ]


# ---------------------------------------------------------------------------
# down: marker-guarded drop
# ---------------------------------------------------------------------------


def test_down_drops_only_the_marked_schema(tmp_path: Path, sql: FakeSql) -> None:
    _project(tmp_path)
    sql.schema_comments["main.sales__feature_x"] = MARKER
    _PROVIDER.down(_ctx(tmp_path), _ws())
    assert sql.writes() == ["DROP SCHEMA IF EXISTS `main`.`sales__feature_x` CASCADE"]


def test_down_tolerates_already_gone_and_a_second_run(tmp_path: Path, sql: FakeSql) -> None:
    _project(tmp_path)
    _PROVIDER.down(_ctx(tmp_path), _ws())  # schema never existed
    assert sql.writes() == []
    sql.schema_comments["main.sales__feature_x"] = MARKER
    _PROVIDER.down(_ctx(tmp_path), _ws())
    assert sql.writes() == ["DROP SCHEMA IF EXISTS `main`.`sales__feature_x` CASCADE"]


def test_down_refuses_an_unmarked_schema(tmp_path: Path, sql: FakeSql) -> None:
    _project(tmp_path)
    sql.schema_comments["main.sales__feature_x"] = "not ours"
    with pytest.raises(click.ClickException, match="Refusing to drop"):
        _PROVIDER.down(_ctx(tmp_path), _ws())
    assert sql.writes() == []


def test_down_without_a_warehouse_notes_and_never_blocks(tmp_path: Path, sql: FakeSql, capsys: Any) -> None:
    _project(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        _PLAIN_PYPROJECT + '\n[tool.apx.preview]\nuc_tables = ["main.sales.orders"]\n'
    )
    _PROVIDER.down(_ctx(tmp_path), _ws())
    assert "no warehouse to verify or drop clone schemas" in capsys.readouterr().err
    assert sql.statements == []


def test_down_without_declarations_is_a_quiet_noop(tmp_path: Path, sql: FakeSql) -> None:
    (tmp_path / "pyproject.toml").write_text(_PLAIN_PYPROJECT)
    _PROVIDER.down(_ctx(tmp_path), _ws())
    assert sql.statements == []


# ---------------------------------------------------------------------------
# the runtime helper: catalog.apply_table_override
# ---------------------------------------------------------------------------


def test_apply_table_override_rebinds_only_inside_a_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    mapping = {"main.sales.orders": "main.sales__feature_x.orders"}
    monkeypatch.setenv(UC_TABLE_OVERRIDES_ENV, json.dumps(mapping))
    assert apply_table_override("main.sales.orders") == "main.sales__feature_x.orders"
    assert apply_table_override("main.sales.other") == "main.sales.other"
    monkeypatch.delenv(UC_TABLE_OVERRIDES_ENV)
    assert apply_table_override("main.sales.orders") == "main.sales.orders"
    monkeypatch.setenv(UC_TABLE_OVERRIDES_ENV, "{malformed")
    assert apply_table_override("main.sales.orders") == "main.sales.orders"


# ---------------------------------------------------------------------------
# the Genie rewrite (through the handoff)
# ---------------------------------------------------------------------------

_GENIE_PYPROJECT = """\
[project]
name = "proof"
version = "0"

[tool.apx.deploy]
name = "proof"
backend = "apps_api"
entrypoint = "app"

[tool.apx.preview]
warehouse_id = "wh-1"
uc_tables = ["main.sales.orders"]
genie_spaces = ["genie/sales.yml"]
"""

_SPACE = {
    "version": 2,
    "data_sources": {
        "tables": [{"identifier": "main.sales.orders"}, {"identifier": "main.sales.uncloned"}],
        "metric_views": [{"identifier": "main.sales.orders"}],
    },
    "instructions": {"text_instructions": [{"id": "01ef0123456789abcdef0123456789ab", "content": ["hi"]}]},
}


@dataclass
class FakeGenie:
    """Stateful fake Genie API; the workspace client delegates to it."""

    spaces: dict[str, Any] = field(default_factory=dict)

    def get_space(self, space_id: str, include_serialized_space: bool = False) -> Any:
        if space_id not in self.spaces:
            raise NotFound(f"no space {space_id}")
        return self.spaces[space_id]

    def list_spaces(self, page_token: Any = None) -> Any:
        return SimpleNamespace(
            spaces=[SimpleNamespace(space_id=s.space_id, title=s.title) for s in self.spaces.values()],
            next_page_token=None,
        )

    def create_space(self, **kwargs: Any) -> Any:
        space = SimpleNamespace(
            space_id=COPY_ID, title=kwargs["title"], description=kwargs.get("description"),
            warehouse_id=kwargs["warehouse_id"], serialized_space=kwargs["serialized_space"],
        )
        self.spaces[COPY_ID] = space
        return space


@dataclass
class FakeWs:
    ws: Any
    genie: FakeGenie
    app: Any = None


def _live_space(space_id: str, title: str, space: dict[str, Any]) -> Any:
    return SimpleNamespace(
        space_id=space_id, title=title, description="d",
        warehouse_id="wh-1", serialized_space=json.dumps(space),
    )


def _genie_project(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text(_GENIE_PYPROJECT)
    (tmp_path / "agent.py").write_text(
        "from apx_agent import LlmAgent\nagent = LlmAgent(name=\"proof\", instructions=\"Be helpful.\")\n"
    )
    genie_dir = tmp_path / "genie"
    genie_dir.mkdir()
    gs.dump_config(
        gs.GenieSpaceConfig(
            title="Sales", warehouse_id="wh-1", serialized_space=copy_of(_SPACE),
            deployments={HOST: MAIN_ID},
        ),
        genie_dir / "sales.yml",
    )
    return tmp_path


def copy_of(space: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(space))


def _genie_ws() -> FakeWs:
    fake = FakeWs(
        ws=MagicMock(name="ws"),
        genie=FakeGenie(spaces={MAIN_ID: _live_space(MAIN_ID, "Sales", copy_of(_SPACE))}),
    )
    fake.ws.config.host = HOST + "/"
    fake.ws.genie.get_space.side_effect = fake.genie.get_space
    fake.ws.genie.list_spaces.side_effect = fake.genie.list_spaces
    fake.ws.genie.create_space.side_effect = fake.genie.create_space

    def get_app(name: str) -> Any:
        if fake.app is None:
            raise NotFound(name)
        return fake.app

    fake.ws.apps.get.side_effect = get_app
    return fake


def _prepare_both(ctx: pv.PreviewContext, ws: Any, sql: FakeSql) -> dict[str, str]:
    """Run the providers in cli order: UC first, then Genie (the handoff path)."""
    sql.table_types["main.sales"] = {"orders": "MANAGED"}
    env = _PROVIDER.prepare(ctx, ws)
    env.update(pgenie.GENIE_COPY_PROVIDER.prepare(ctx, ws))
    return env


def test_genie_copy_is_created_with_sources_rewritten_to_the_clones(
    tmp_path: Path, sql: FakeSql
) -> None:
    _genie_project(tmp_path)
    before = (tmp_path / "genie" / "sales.yml").read_bytes()
    fake = _genie_ws()
    ctx = _ctx(tmp_path)
    _prepare_both(ctx, fake.ws, sql)
    created = fake.genie.spaces[COPY_ID]
    assert created.title == "Sales [preview feature-x]"
    sources = json.loads(created.serialized_space)["data_sources"]
    # cloned table and metric view point at the clone; the uncloned table keeps main's identifier
    assert sources["tables"] == [
        {"identifier": "main.sales__feature_x.orders"},
        {"identifier": "main.sales.uncloned"},
    ]
    assert sources["metric_views"] == [{"identifier": "main.sales__feature_x.orders"}]
    # every other field is kept, and the committed file is untouched
    assert json.loads(created.serialized_space)["instructions"] == _SPACE["instructions"]
    assert (tmp_path / "genie" / "sales.yml").read_bytes() == before
    # main's recorded space is never updated
    fake.ws.genie.update_space.assert_not_called()


def test_genie_reused_copy_is_updated_in_place_when_sources_differ(
    tmp_path: Path, sql: FakeSql
) -> None:
    _genie_project(tmp_path)
    fake = _genie_ws()
    fake.genie.spaces[COPY_ID] = _live_space(COPY_ID, "Sales [preview feature-x]", copy_of(_SPACE))
    _prepare_both(_ctx(tmp_path), fake.ws, sql)
    fake.ws.genie.create_space.assert_not_called()  # reused, not recreated
    args, kwargs = fake.ws.genie.update_space.call_args
    assert args == (COPY_ID,)  # the copy is updated in place — never main's recorded space
    sources = json.loads(kwargs["serialized_space"])["data_sources"]
    assert sources["tables"][0] == {"identifier": "main.sales__feature_x.orders"}
    assert kwargs["title"] == "Sales [preview feature-x]"  # every other field kept
    live_main = json.loads(fake.genie.spaces[MAIN_ID].serialized_space)
    assert live_main["data_sources"]["tables"][0] == {"identifier": "main.sales.orders"}


def test_genie_reused_copy_is_not_updated_once_converged(tmp_path: Path, sql: FakeSql) -> None:
    _genie_project(tmp_path)
    fake = _genie_ws()
    _prepare_both(_ctx(tmp_path), fake.ws, sql)  # first up creates the rewritten copy
    _prepare_both(_ctx(tmp_path), fake.ws, sql)  # second up: fixed point, no update
    fake.ws.genie.update_space.assert_not_called()


def test_genie_prepare_without_the_handoff_keeps_mains_tables(tmp_path: Path, sql: FakeSql) -> None:
    _genie_project(tmp_path)
    fake = _genie_ws()
    ctx = _ctx(tmp_path, clone_tables=False)
    pgenie.GENIE_COPY_PROVIDER.prepare(ctx, fake.ws)  # no UC prepare ran: no handoff
    sources = json.loads(fake.genie.spaces[COPY_ID].serialized_space)["data_sources"]
    assert sources["tables"] == _SPACE["data_sources"]["tables"]
    fake.ws.genie.update_space.assert_not_called()


# ---------------------------------------------------------------------------
# CLI: dry-run plans make no workspace calls; ordering; promote
# ---------------------------------------------------------------------------


def test_up_dry_run_prints_the_clone_plan_and_makes_no_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path)
    (tmp_path / "pyproject.toml").write_text(_PYPROJECT + "clone_tables = true\n")
    monkeypatch.chdir(tmp_path)
    _no_workspace(monkeypatch)
    result = CliRunner().invoke(
        main, ["preview", "up", "--branch", "feature/x", "--clone-mode", "deep", "--dry-run"]
    )
    assert result.exit_code == 0, result.output
    assert "`main`.`sales__feature_x`" in result.output
    assert "deep-clone `main.sales.orders` -> `main.sales__feature_x.orders`" in result.output
    assert UC_TABLE_OVERRIDES_ENV in result.output
    assert "GRANT USE CATALOG / USE SCHEMA / SELECT" in result.output
    assert "--apply-grants" in result.output
    assert "updated in place" in result.output  # the Genie rewrite note
    assert "--yes" in result.output  # the deep confirmation


def test_up_dry_run_without_the_flag_shows_clones_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _no_workspace(monkeypatch)
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "UC clones off" in result.output
    assert "sales__feature_x" not in result.output


def test_down_dry_run_prints_the_drop_and_makes_no_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _project(tmp_path)
    monkeypatch.chdir(tmp_path)
    _no_workspace(monkeypatch)
    result = CliRunner().invoke(main, ["preview", "down", "--branch", "feature/x", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "drop schema `main`.`sales__feature_x` CASCADE" in result.output
    assert MARKER in result.output
    assert "after the Genie copies are deleted" in result.output


def test_up_end_to_end_clones_binds_rewrites_and_prints_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _genie_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    fake = _genie_ws()
    sql = FakeSql()
    sql.table_types["main.sales"] = {"orders": "MANAGED"}
    monkeypatch.setattr("apx_agent._preview_uc.run_sql", sql)
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: fake.ws)
    monkeypatch.setattr("apx_agent._preview.store_capacity_warning", lambda _ws: None)
    captured: dict[str, Any] = {}

    def fake_deploy(**kwargs: Any) -> str:
        captured.update(kwargs)
        fake.app = SimpleNamespace(service_principal_client_id="sp-1", description=MARKER)
        return "https://preview.example.com"

    monkeypatch.setattr("apx_agent.cli._deploy_apps", fake_deploy)
    before = (tmp_path / "genie" / "sales.yml").read_bytes()
    result = CliRunner().invoke(main, ["preview", "up", "--branch", "feature/x", "--clone-tables", "--profile", "ci"])
    assert result.exit_code == 0, result.output
    # the app starts bound to the clones
    env = dict(pair.split("=", 1) for pair in captured["env_pairs"])
    assert json.loads(env[UC_TABLE_OVERRIDES_ENV]) == {"main.sales.orders": "main.sales__feature_x.orders"}
    assert (env["APX_CATALOG"], env["APX_SCHEMA"]) == ("main", "sales__feature_x")
    # the Genie copy reads the clone
    sources = json.loads(fake.genie.spaces[COPY_ID].serialized_space)["data_sources"]
    assert sources["tables"][0] == {"identifier": "main.sales__feature_x.orders"}
    # grants printed, never applied without --apply-grants
    assert "GRANT SELECT ON TABLE `main`.`sales__feature_x`.`orders` TO `sp-1`" in result.output
    assert "never on main" in result.output
    assert not any(s.startswith("GRANT") for s in sql.statements)
    # committed files untouched
    assert (tmp_path / "genie" / "sales.yml").read_bytes() == before


def test_down_deletes_the_genie_copy_before_dropping_the_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _genie_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    fake = _genie_ws()
    fake.genie.spaces[COPY_ID] = _live_space(COPY_ID, "Sales [preview feature-x]", copy_of(_SPACE))
    sql = FakeSql()
    sql.schema_comments["main.sales__feature_x"] = MARKER
    events: list[str] = []

    def trash(space_id: str) -> None:
        events.append(f"trash:{space_id}")
        if space_id not in fake.genie.spaces:
            raise NotFound(space_id)
        del fake.genie.spaces[space_id]

    def record_sql(ws: Any, statement: str, **kwargs: Any) -> list[dict[str, Any]]:
        rows = sql(ws, statement, **kwargs)
        if statement.startswith("DROP"):
            events.append("drop-schema")
        return rows

    monkeypatch.setattr("apx_agent._preview_uc.run_sql", record_sql)
    fake.ws.genie.trash_space.side_effect = trash
    fake.ws.apps.get.side_effect = NotFound("gone")  # the app is already gone
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: fake.ws)
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda *a: None)
    result = CliRunner().invoke(
        main, ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"]
    )
    assert result.exit_code == 0, result.output
    assert events == [f"trash:{COPY_ID}", "drop-schema"]  # reverse provider order
    assert COPY_ID not in fake.genie.spaces
    assert MAIN_ID in fake.genie.spaces  # main's space is never deleted


def test_down_works_when_the_app_is_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _genie_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    fake = _genie_ws()
    sql = FakeSql()
    sql.schema_comments["main.sales__feature_x"] = MARKER
    monkeypatch.setattr("apx_agent._preview_uc.run_sql", sql)
    fake.ws.apps.get.side_effect = NotFound("gone")
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: fake.ws)
    monkeypatch.setattr("apx_agent.cli.delete_deploy_state", lambda *a: None)
    args = ["preview", "down", "--branch", "feature/x", "--profile", "ci", "--yes"]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert "nothing to do" in result.output  # the app is gone
    assert sql.writes() == ["DROP SCHEMA IF EXISTS `main`.`sales__feature_x` CASCADE"]
    again = CliRunner().invoke(main, args)
    assert again.exit_code == 0, again.output  # idempotent


def test_promote_never_touches_the_clones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _genie_project(tmp_path)
    monkeypatch.chdir(tmp_path)
    fake = _genie_ws()
    fake.genie.spaces[MAIN_ID] = _live_space(MAIN_ID, "Sales", {"version": 2})  # main is behind the branch
    sql = FakeSql()
    monkeypatch.setattr("apx_agent._preview_uc.run_sql", sql)
    monkeypatch.setattr("databricks.sdk.WorkspaceClient", lambda *a, **k: fake.ws)
    monkeypatch.setattr("apx_agent._prompt_pins._run_command", lambda cmd, cwd: "true")
    result = CliRunner().invoke(main, ["preview", "promote", "--pr", "12", "--profile", "ci"])
    assert result.exit_code == 0, result.output
    assert sql.statements == []  # no clone SQL of any kind
    # promote updates main's recorded space only; cloned data is never moved or referenced
    args, kwargs = fake.ws.genie.update_space.call_args
    assert args == (MAIN_ID,)
    assert "sales__feature_x" not in json.dumps(kwargs)
    fake.ws.genie.create_space.assert_not_called()
    fake.ws.genie.trash_space.assert_not_called()
