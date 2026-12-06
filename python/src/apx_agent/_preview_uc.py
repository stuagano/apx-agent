"""Per-preview Unity Catalog schema clones — stage 4 (#1320).

A preview reads main's UC tables until this stage. With ``--clone-tables``
(or ``[tool.apx.preview] clone_tables = true``), ``preview up`` creates one
schema per source schema in the same catalog — ``<schema>__<slug>``, stamped
at creation with the ``[apx-preview branch=<slug>]`` comment marker — and
clones every declared table into it with ``CREATE TABLE ... SHALLOW CLONE``
(the default) or ``DEEP CLONE`` (``--clone-mode deep``; over the
``deep_clone_confirm_bytes`` threshold it needs ``--yes``). The tables to
clone are the ``uc_table`` resource specs read statically from ``agent.py``
plus the explicit ``[tool.apx.preview] uc_tables`` include list.

The preview app is bound to the clones, not to main:

* ``prepare`` injects ``APX_UC_TABLE_OVERRIDES`` — a JSON map of main's table
  to its clone — and, when every declared table shares one catalog.schema,
  ``APX_CATALOG`` / ``APX_SCHEMA`` (the scaffold convention);
* tools that build SQL from a hard-coded three-level name honor the map
  through ``apx_agent.catalog.apply_table_override``; code that reads neither
  the map nor the env pair keeps reading main (a documented limit);
* the Genie provider rewrites each copy's data sources (tables and metric
  views) through the same map, handed over per run via
  ``PreviewContext.handoff`` — never a module global — and updates a reused
  copy in place when its sources differ.

Seam placement: ``env`` / ``plan`` / ``down_plan`` read local files only, so
``--dry-run`` makes no workspace or SQL calls. The schema and clones are
created in ``prepare`` — after the workspace client exists, before the app
rolls out — so the app starts already bound. Re-running ``preview up`` reuses
a schema that carries the marker, refuses an unmarked one, and keeps tables
that are already cloned (an existing clone is never re-cloned; drop it with
``preview down`` and re-up to refresh). A view, or a table that cannot be
cloned, keeps main's identifier and is reported; ``--strict`` fails the run
instead. Grants for the preview app principal — USE CATALOG, USE SCHEMA,
SELECT on the clones only, never on main — are printed in ``up`` and applied
only with ``--apply-grants``, as the invoking user, one outcome per
statement. ``preview down`` drops each clone schema after the Genie copies
are deleted (providers tear down in reverse order): only a schema carrying
this slug's marker is dropped, already-gone is tolerated, an unmarked schema
is refused, and main's schema is never written. The clone SQL needs a SQL
warehouse: ``[tool.apx.preview] warehouse_id``, else a declared Genie file's
warehouse.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

from ._genie_access import GenieGrantPlan, _quoted, apply_grant_plan
from ._preview_lakebase import read_preview_table
from ._sql import run_sql
from ._sql_escape import sql_str_literal
from .catalog import UC_TABLE_OVERRIDES_ENV

if TYPE_CHECKING:
    from ._preview import PreviewContext

CLONE_SCHEMA_SEPARATOR = "__"
MAX_CLONE_SCHEMA_LEN = 128
"""Our cap on the generated clone schema name (UC allows 255); see ``clone_schema_name``."""
DEFAULT_DEEP_CLONE_CONFIRM_BYTES = 10 * 1024**3
"""``--clone-mode deep`` over this estimated size needs ``--yes`` (10 GiB)."""

_CLONABLE_TABLE_TYPES = frozenset({"MANAGED", "EXTERNAL", "MANAGED_SHALLOW_CLONE", "EXTERNAL_SHALLOW_CLONE"})
_CLONE_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9_]+")


def _marker_comment(slug: str) -> str:
    from ._preview import preview_marker  # noqa: PLC0415

    return preview_marker(slug)


def _handoff_key() -> str:
    from ._preview import UC_TABLE_MAP_HANDOFF_KEY  # noqa: PLC0415

    return UC_TABLE_MAP_HANDOFF_KEY


# ---------------------------------------------------------------------------
# Name validation and the clone schema naming rule
# ---------------------------------------------------------------------------


def parse_table_name(name: str, *, origin: str) -> list[str]:
    """Split and validate ``catalog.schema.table``; SQL is built only from validated parts.

    Parts are always backtick-quoted at statement build time, so the one
    character a part may never contain is a backtick. Everything else (a
    hyphenated catalog, a space) stays legal inside the quotes.
    """
    parts = [part.strip() for part in name.split(".")]
    if len(parts) != 3:
        raise click.ClickException(
            f"{origin}: {name!r} is not a three-level catalog.schema.table name."
        )
    for part in parts:
        if not part:
            raise click.ClickException(f"{origin}: {name!r} has an empty name part.")
        if "`" in part:
            raise click.ClickException(
                f"{origin}: {name!r} contains a backtick; names are quoted for you — drop it."
            )
    return parts


def clone_schema_name(source_schema: str, slug: str) -> str:
    """``<schema>__<slug>``: letters, digits and underscores, capped at 128 chars.

    Non-alphanumerics (branch hyphens included) collapse to underscores so the
    name is safe quoted and unquoted. Over the cap the tail is replaced by a
    stable hash of the full name — the same rule as the app name and the
    Lakebase branch id — so two long names that share a prefix stay distinct
    and one (schema, slug) pair always yields the same name.
    """
    raw = f"{source_schema}{CLONE_SCHEMA_SEPARATOR}{slug}"
    cleaned = _CLONE_NAME_UNSAFE.sub("_", raw).strip("_")
    if not cleaned:
        raise click.ClickException(
            f"Source schema {source_schema!r} and slug {slug!r} yield no usable clone schema name."
        )
    if len(cleaned) <= MAX_CLONE_SCHEMA_LEN:
        return cleaned
    from ._preview import _stable_hash  # noqa: PLC0415

    suffix = _stable_hash(raw)
    keep = MAX_CLONE_SCHEMA_LEN - len(suffix) - 1
    return f"{cleaned[:keep].rstrip('_')}_{suffix}"


# ---------------------------------------------------------------------------
# Declared tables (local files only — safe for --dry-run)
# ---------------------------------------------------------------------------


def _uc_table_identifiers(agent_py: Path) -> list[str]:
    """Statically read ``ResourceSpec("uc_table", "<table>")`` literals from agent.py.

    Mirrors the Lakebase provider's reader: never imports, so ``--dry-run``
    stays side-effect free and a static read cannot run another project's
    import-time code. Specs attached dynamically (DataAgent grounding) are not
    visible here — declare those under ``[tool.apx.preview] uc_tables``.
    """
    if not agent_py.is_file():
        return []
    try:
        tree = ast.parse(agent_py.read_text())
    except (OSError, SyntaxError, ValueError):
        return []
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name != "ResourceSpec":
            continue
        args: dict[str, Any] = {}
        for position, key in enumerate(("kind", "identifier")):
            if position >= len(node.args):
                continue
            arg = node.args[position]
            if isinstance(arg, ast.Constant):
                args[key] = arg.value
        for keyword in node.keywords:
            value = keyword.value
            if keyword.arg in ("kind", "identifier") and isinstance(value, ast.Constant):
                args[keyword.arg] = value.value
        if args.get("kind") == "uc_table" and isinstance(args.get("identifier"), str):
            found.append(args["identifier"])
    return list(dict.fromkeys(found))


def _uc_include_list(cwd: Path) -> list[str]:
    """``[tool.apx.preview] uc_tables`` — validated three-level names, in order."""
    raw = read_preview_table(cwd).get("uc_tables")
    if raw is None:
        return []
    if not isinstance(raw, list) or any(not isinstance(entry, str) or not entry.strip() for entry in raw):
        raise click.ClickException(
            "[tool.apx.preview] uc_tables must be a list of catalog.schema.table names."
        )
    names: list[str] = []
    for entry in raw:
        parts = parse_table_name(entry, origin="[tool.apx.preview] uc_tables")
        names.append(".".join(parts))
    return names


def resolve_clone_tables(cwd: Path) -> list[str]:
    """The tables to clone: agent.py ``uc_table`` specs + the ``uc_tables`` list, deduped."""
    names: list[str] = []
    for name in _uc_table_identifiers(cwd / "agent.py"):
        parts = parse_table_name(name, origin="agent.py ResourceSpec")
        names.append(".".join(parts))
    names.extend(_uc_include_list(cwd))
    return list(dict.fromkeys(names))


# ---------------------------------------------------------------------------
# Settings resolution (flag > [tool.apx.preview] > default)
# ---------------------------------------------------------------------------


def resolve_clone_enabled(flag: bool, cwd: Path) -> bool:
    """``--clone-tables`` wins; then ``[tool.apx.preview] clone_tables``; default off."""
    if flag:
        return True
    raw = read_preview_table(cwd).get("clone_tables")
    if raw is None:
        return False
    if not isinstance(raw, bool):
        raise click.ClickException("[tool.apx.preview] clone_tables must be true or false.")
    return raw


def resolve_warehouse_id(cwd: Path) -> str | None:
    """``[tool.apx.preview] warehouse_id``; else the first declared Genie file's warehouse."""
    raw = read_preview_table(cwd).get("warehouse_id")
    if raw is not None:
        if not isinstance(raw, str) or not raw.strip():
            raise click.ClickException("[tool.apx.preview] warehouse_id must be a warehouse id string.")
        return raw.strip()
    from ._preview_genie import _load_declared, resolve_genie_space_files  # noqa: PLC0415

    for path in resolve_genie_space_files(cwd):
        return _load_declared(path).warehouse_id
    return None


def require_warehouse_id(cwd: Path) -> str:
    """The warehouse for the clone SQL, or a clear failure naming both ways to set one."""
    warehouse = resolve_warehouse_id(cwd)
    if warehouse is None:
        raise click.ClickException(
            "UC clone SQL needs a SQL warehouse; set [tool.apx.preview] warehouse_id "
            "or declare a Genie space file (its warehouse_id is the fallback)."
        )
    return warehouse


def _deep_clone_confirm_bytes(cwd: Path) -> int:
    raw = read_preview_table(cwd).get("deep_clone_confirm_bytes")
    if raw is None:
        return DEFAULT_DEEP_CLONE_CONFIRM_BYTES
    if not isinstance(raw, int) or isinstance(raw, bool) or raw <= 0:
        raise click.ClickException(
            "[tool.apx.preview] deep_clone_confirm_bytes must be a positive byte count."
        )
    return raw


# ---------------------------------------------------------------------------
# The deterministic clone plan (pure — shared by plan/prepare/down)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ClonePlan:
    """The clone schema and clone table name every declared table gets for one slug."""

    tables: list[str]
    """Declared main tables, validated, in declaration order."""
    table_map: dict[str, str]
    """main table -> clone table, for every declared table."""
    schemas: dict[str, str]
    """``catalog.schema`` -> clone schema name, in first-seen order."""


def plan_clones(tables: list[str], slug: str) -> ClonePlan:
    """Map every declared table to its clone name; pure naming, no I/O."""
    table_map: dict[str, str] = {}
    schemas: dict[str, str] = {}
    for name in tables:
        catalog, schema, table = parse_table_name(name, origin="declared uc_table")
        key = f"{catalog}.{schema}"
        clone_schema = schemas.get(key)
        if clone_schema is None:
            clone_schema = clone_schema_name(schema, slug)
            schemas[key] = clone_schema
        table_map[name] = f"{catalog}.{clone_schema}.{table}"
    return ClonePlan(tables=tables, table_map=table_map, schemas=schemas)


# ---------------------------------------------------------------------------
# SQL helpers (online; never called during --dry-run)
# ---------------------------------------------------------------------------


def _schema_rows(ws: Any, warehouse_id: str, catalog: str, schema: str) -> list[dict[str, Any]]:
    """information_schema rows for one schema; empty when the schema does not exist."""
    return run_sql(
        ws,
        f"SELECT schema_name, comment FROM {_quoted(catalog)}.information_schema.schemata "
        "WHERE schema_name = :schema_name",
        warehouse_id=warehouse_id,
        parameters=[{"name": "schema_name", "value": schema, "type": "STRING"}],
    )


def _has_marker(comment: Any, slug: str) -> bool:
    return isinstance(comment, str) and comment.startswith(_marker_comment(slug))


def _ensure_schema(ws: Any, warehouse_id: str, catalog: str, clone_schema: str, slug: str) -> None:
    """Get-or-create the clone schema; the marker is set at creation and required to reuse."""
    rows = _schema_rows(ws, warehouse_id, catalog, clone_schema)
    if rows:
        if not _has_marker(rows[0].get("comment"), slug):
            raise click.ClickException(
                f"Schema `{catalog}`.`{clone_schema}` exists without the {_marker_comment(slug)} "
                "marker; refusing to use it as a preview clone schema."
            )
        click.echo(f"# uc: reusing schema `{catalog}`.`{clone_schema}` (marker verified)", err=True)
        return
    run_sql(
        ws,
        f"CREATE SCHEMA IF NOT EXISTS {_quoted(f'{catalog}.{clone_schema}')} "
        f"COMMENT {sql_str_literal(_marker_comment(slug))}",
        warehouse_id=warehouse_id,
    )
    click.echo(f"# uc: created schema `{catalog}`.`{clone_schema}` (marked {_marker_comment(slug)})", err=True)


def _source_table_types(ws: Any, warehouse_id: str, catalog: str, schema: str) -> dict[str, str]:
    """table_name -> table_type for one main schema (a read of main; never a write)."""
    rows = run_sql(
        ws,
        f"SELECT table_name, table_type FROM {_quoted(catalog)}.information_schema.tables "
        "WHERE table_schema = :schema_name",
        warehouse_id=warehouse_id,
        parameters=[{"name": "schema_name", "value": schema, "type": "STRING"}],
    )
    return {str(row.get("table_name")): str(row.get("table_type") or "UNKNOWN") for row in rows}


def _clone_table_names(ws: Any, warehouse_id: str, catalog: str, clone_schema: str) -> set[str]:
    rows = run_sql(
        ws,
        f"SELECT table_name FROM {_quoted(catalog)}.information_schema.tables "
        "WHERE table_schema = :schema_name",
        warehouse_id=warehouse_id,
        parameters=[{"name": "schema_name", "value": clone_schema, "type": "STRING"}],
    )
    return {str(row.get("table_name")) for row in rows}


def _table_size_bytes(ws: Any, warehouse_id: str, table: str) -> int | None:
    """``DESCRIBE DETAIL`` sizeInBytes for one main table; None when unknowable."""
    rows = run_sql(ws, f"DESCRIBE DETAIL {_quoted(table)}", warehouse_id=warehouse_id)
    if not rows:
        return None
    raw = rows[0].get("sizeInBytes")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Bind env and grants
# ---------------------------------------------------------------------------


def _bind_env(plan: ClonePlan, cloned_map: dict[str, str]) -> dict[str, str]:
    """The env the preview app starts with: the table map, plus APX_CATALOG/APX_SCHEMA.

    ``APX_CATALOG`` / ``APX_SCHEMA`` (the scaffold convention) are set only
    when every declared table shares one catalog.schema — there the whole
    grounding moves to the clone schema. Multi-schema projects get the map
    alone; tools honor it through ``catalog.apply_table_override``.
    """
    if not cloned_map:
        return {}
    env = {UC_TABLE_OVERRIDES_ENV: json.dumps(cloned_map, sort_keys=True)}
    scopes = {name.rsplit(".", 1)[0] for name in plan.tables}
    if len(scopes) == 1:
        scope = next(iter(scopes))
        env["APX_CATALOG"] = scope.split(".", 1)[0]
        env["APX_SCHEMA"] = plan.schemas[scope]
    return env


def grant_statements(table_map: dict[str, str], principal: str) -> list[str]:
    """USE CATALOG / USE SCHEMA / SELECT on the clones — never on main's schema.

    The full set is printed every time; GRANT is idempotent, so applying it
    again grants nothing twice. Catalog first, then schema, then tables.
    """
    if "`" in principal:
        raise click.ClickException(f"Refusing to build GRANTs for principal {principal!r}: backtick.")
    grantee = f"`{principal}`"
    catalogs: dict[str, None] = {}
    schemas: dict[str, None] = {}
    tables: dict[str, None] = {}
    for clone in table_map.values():
        catalog, schema, _table = parse_table_name(clone, origin="clone")
        catalogs.setdefault(catalog)
        schemas.setdefault(f"{catalog}.{schema}")
        tables.setdefault(clone)
    statements = [f"GRANT USE CATALOG ON CATALOG {_quoted(c)} TO {grantee}" for c in catalogs]
    statements += [f"GRANT USE SCHEMA ON SCHEMA {_quoted(s)} TO {grantee}" for s in schemas]
    statements += [f"GRANT SELECT ON TABLE {_quoted(t)} TO {grantee}" for t in tables]
    return statements


def _app_principal(ctx: PreviewContext, ws: Any) -> str:
    try:
        principal = ws.apps.get(ctx.app_name).service_principal_client_id
    except AttributeError:
        principal = None
    if not isinstance(principal, str) or not principal:
        raise click.ClickException(
            f"Cannot grant on the clones: the preview app {ctx.app_name!r} has no service principal."
        )
    return principal


# ---------------------------------------------------------------------------
# The provider
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UcCloneProvider:
    """One marked clone schema per source schema, with a clone of each declared table (#1320)."""

    name: str = "uc-clones"

    def env(self, ctx: PreviewContext) -> dict[str, str]:
        """Static env: none — the map names only tables that actually cloned, known after ``prepare``."""
        return {}

    def plan(self, ctx: PreviewContext) -> str:
        if not ctx.clone_tables:
            return (
                "UC clones off — pass --clone-tables or set [tool.apx.preview] clone_tables = true "
                "to give the preview its own clones of the declared tables; no SQL calls"
            )
        tables = resolve_clone_tables(ctx.cwd)
        if not tables:
            return "no declared uc_table resources or [tool.apx.preview] uc_tables; no clones — no SQL calls"
        plan = plan_clones(tables, ctx.slug)
        parts: list[str] = []
        for key, clone_schema in plan.schemas.items():
            catalog = key.split(".", 1)[0]
            parts.append(
                f"get-or-create schema `{catalog}`.`{clone_schema}` marked {_marker_comment(ctx.slug)} "
                "(reused when marked, refused when unmarked)"
            )
        for main, clone in plan.table_map.items():
            parts.append(
                f"{ctx.clone_mode}-clone `{main}` -> `{clone}` (a view or un-clonable table is skipped "
                "with a reason and keeps main's identifier — reported, unless --strict fails; "
                "an existing clone is kept, never re-cloned)"
            )
        if ctx.clone_mode == "deep":
            parts.append(
                "a deep clone over the deep_clone_confirm_bytes threshold "
                f"(default {DEFAULT_DEEP_CLONE_CONFIRM_BYTES} bytes) requires --yes"
            )
        parts.append(
            f"bind {UC_TABLE_OVERRIDES_ENV}=<main table → clone> (plus APX_CATALOG/APX_SCHEMA "
            "when every declared table shares one catalog.schema)"
        )
        parts.append(
            "rewrite each Genie copy's data sources (tables and metric views) to the clones; "
            "a reused copy is updated in place; skipped or failed tables keep main's identifier"
        )
        parts.append(
            "print GRANT USE CATALOG / USE SCHEMA / SELECT on the clones for the preview app "
            "principal (applied only with --apply-grants, as the invoking user; never on main)"
        )
        return "; ".join(parts)

    def down_plan(self, ctx: PreviewContext) -> str:
        tables = resolve_clone_tables(ctx.cwd)
        if not tables:
            return "no declared UC tables; no clone schemas to drop — no SQL calls"
        plan = plan_clones(tables, ctx.slug)
        parts: list[str] = []
        for key, clone_schema in plan.schemas.items():
            catalog = key.split(".", 1)[0]
            parts.append(
                f"drop schema `{catalog}`.`{clone_schema}` CASCADE (only when it carries the "
                f"{_marker_comment(ctx.slug)} marker; already-gone tolerated; unmarked refused)"
            )
        parts.append("runs after the Genie copies are deleted (providers tear down in reverse order)")
        return "; ".join(parts)

    def prepare(self, ctx: PreviewContext, ws: Any) -> dict[str, str]:
        """Create/reuse the marked schemas and clone the declared tables; return the bind env.

        Runs after the workspace client exists — never during ``--dry-run``.
        The main→clone map covers only tables that cloned (or were already
        cloned); it goes to the Genie provider through ``ctx.handoff`` and to
        the app as ``APX_UC_TABLE_OVERRIDES``.
        """
        if not ctx.clone_tables:
            return {}
        tables = resolve_clone_tables(ctx.cwd)
        if not tables:
            click.echo(
                "# uc: clone enabled but no uc_table resources or [tool.apx.preview] uc_tables "
                "declared; nothing to clone",
                err=True,
            )
            return {}
        plan = plan_clones(tables, ctx.slug)
        warehouse = require_warehouse_id(ctx.cwd)
        for key, clone_schema in plan.schemas.items():
            _ensure_schema(ws, warehouse, key.split(".", 1)[0], clone_schema, ctx.slug)
        type_cache: dict[str, dict[str, str]] = {}
        existing_cache: dict[str, set[str]] = {}
        cloned_map: dict[str, str] = {}
        to_clone: list[str] = []
        skipped: list[str] = []
        for main in plan.tables:
            catalog, schema, table = parse_table_name(main, origin="declared uc_table")
            scope = f"{catalog}.{schema}"
            if scope not in type_cache:
                type_cache[scope] = _source_table_types(ws, warehouse, catalog, schema)
            table_type = type_cache[scope].get(table)
            if table_type is None:
                skipped.append(
                    f"{main} (not a table in `{catalog}`.`{schema}`; functions, volumes and "
                    "models are out of scope)"
                )
                continue
            if table_type not in _CLONABLE_TABLE_TYPES:
                skipped.append(f"{main} (a {table_type.lower().replace('_', ' ')}; only tables are cloned)")
                continue
            clone = plan.table_map[main]
            clone_schema = plan.schemas[scope]
            if clone_schema not in existing_cache:
                existing_cache[clone_schema] = _clone_table_names(ws, warehouse, catalog, clone_schema)
            if table in existing_cache[clone_schema]:
                click.echo(
                    f"# uc: clone `{clone}` already exists; keeping it "
                    "(preview down + up refreshes)",
                    err=True,
                )
                cloned_map[main] = clone
                continue
            to_clone.append(main)
        if ctx.clone_mode == "deep" and to_clone:
            _confirm_deep_clone(ctx, ws, warehouse, to_clone)
        failed: list[str] = []
        for main in to_clone:
            clone = plan.table_map[main]
            statement = f"CREATE TABLE {_quoted(clone)} {ctx.clone_mode.upper()} CLONE {_quoted(main)}"
            try:
                run_sql(ws, statement, warehouse_id=warehouse)
            except Exception as exc:  # noqa: BLE001 — reported unless --strict; the run continues
                failed.append(f"{main} ({type(exc).__name__}: {str(exc)[:120]})")
                continue
            cloned_map[main] = clone
            click.echo(f"# uc: {ctx.clone_mode}-cloned `{main}` -> `{clone}`", err=True)
        for line in skipped:
            click.echo(f"# uc: skipped {line}; the preview keeps main's identifier", err=True)
        for line in failed:
            click.echo(f"# uc: clone failed for {line}; the preview keeps main's table", err=True)
        if failed and ctx.strict:
            raise click.ClickException(
                f"--strict: {len(failed)} declared table(s) could not be cloned: "
                + "; ".join(failed)
            )
        ctx.handoff[_handoff_key()] = cloned_map
        return _bind_env(plan, cloned_map)

    def up(self, ctx: PreviewContext, ws: Any) -> None:
        """Print the clone GRANTs for the preview app principal; apply only with --apply-grants.

        Grants cover the clones only — main's schema is never granted on. Without
        ``--apply-grants`` the full list is printed with the rerun guidance and
        nothing is applied. With ``--apply-grants`` each statement prints once,
        together with its outcome — the apply path runs as the invoking user
        through the shared helper. Nothing is ever granted automatically, and
        there is no prompt (CI and --json-output safe).
        """
        if not ctx.clone_tables:
            return
        table_map = ctx.handoff.get(_handoff_key())
        if not table_map:
            return
        principal = _app_principal(ctx, ws)
        statements = grant_statements(table_map, principal)
        if not ctx.apply_grants:
            click.echo(
                "# uc: the preview app principal needs these grants on the clones (never on main); "
                "rerun with --apply-grants to apply them as yourself, or run them by hand:",
                err=True,
            )
            for statement in statements:
                click.echo(f"#   {statement}", err=True)
            return
        warehouse = require_warehouse_id(ctx.cwd)
        outcomes = apply_grant_plan(ws, GenieGrantPlan(tuple(statements), warehouse))
        failures = 0
        for outcome in outcomes:
            if outcome.ok:
                click.echo(f"# uc: granted — {outcome.statement}", err=True)
            else:
                failures += 1
                click.echo(f"# uc: GRANT FAILED — {outcome.statement} ({outcome.detail})", err=True)
        if failures:
            raise click.ClickException(
                f"{failures} of {len(outcomes)} clone grant statements failed; fix the "
                "privileges and rerun `preview up --apply-grants`."
            )

    def down(self, ctx: PreviewContext, ws: Any) -> None:
        """Drop each clone schema — marked only, after the Genie copies are deleted.

        Candidates come from the declared tables. Already-gone is tolerated
        (a second ``down`` and ``down`` with the app gone both succeed) and an
        unmarked schema is refused. Without a resolvable warehouse the check
        cannot run, so a note is printed and teardown is never blocked.
        """
        tables = resolve_clone_tables(ctx.cwd)
        if not tables:
            return
        plan = plan_clones(tables, ctx.slug)
        warehouse = resolve_warehouse_id(ctx.cwd)
        if warehouse is None:
            click.echo(
                "# uc: no warehouse to verify or drop clone schemas (set [tool.apx.preview] "
                "warehouse_id); if a previous `preview up --clone-tables` created them, drop "
                "the clone schemas by hand",
                err=True,
            )
            return
        for key, clone_schema in plan.schemas.items():
            catalog = key.split(".", 1)[0]
            rows = _schema_rows(ws, warehouse, catalog, clone_schema)
            if not rows:
                click.echo(f"# uc: schema `{catalog}`.`{clone_schema}` already gone", err=True)
                continue
            if not _has_marker(rows[0].get("comment"), ctx.slug):
                raise click.ClickException(
                    f"Refusing to drop `{catalog}`.`{clone_schema}`: it does not carry the "
                    f"{_marker_comment(ctx.slug)} marker, so `preview down` cannot own it."
                )
            run_sql(
                ws,
                f"DROP SCHEMA IF EXISTS {_quoted(f'{catalog}.{clone_schema}')} CASCADE",
                warehouse_id=warehouse,
            )
            click.echo(f"# uc: dropped schema `{catalog}`.`{clone_schema}` (CASCADE)", err=True)


def _confirm_deep_clone(ctx: PreviewContext, ws: Any, warehouse: str, to_clone: list[str]) -> None:
    """Estimate the deep-copy size from main's tables; over the threshold requires --yes."""
    threshold = _deep_clone_confirm_bytes(ctx.cwd)
    total = 0
    unknown: list[str] = []
    for main in to_clone:
        size = _table_size_bytes(ws, warehouse, main)
        if size is None:
            unknown.append(main)
        else:
            total += size
    if unknown:
        click.echo(
            f"# uc: deep clone size unknown for {', '.join(unknown)} "
            "(DESCRIBE DETAIL returned no size); not counted toward the threshold",
            err=True,
        )
    gib = 1024**3
    if total > threshold and not ctx.assume_yes:
        raise click.ClickException(
            f"Deep clone would copy ~{total / gib:.1f} GiB from main (over the "
            f"deep_clone_confirm_bytes threshold of {threshold / gib:.1f} GiB). "
            "Rerun with --yes to confirm, or use --clone-mode shallow."
        )


UC_CLONE_PROVIDER = UcCloneProvider()
