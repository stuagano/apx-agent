"""publish_to_supervisor — register an apx-agent as a Mosaic AI Supervisor sub-agent.

Closes the multi-agent topology loop: once an apx-agent is deployed (as a
Databricks App), this module registers it as a tool on an existing Supervisor Agent so the
supervisor can route to it alongside Knowledge Assistants, Genie spaces,
and other sub-agents.

The Mosaic AI Supervisor Agent SDK lives at
``databricks.sdk.service.supervisoragents`` and is currently in preview.
This module imports it lazily and raises a friendly error if the
installed Databricks SDK version doesn't include it yet — bumping the SDK
is opt-in.

Two entry points:

  * ``create_supervisor_agent(...)`` — create a new Supervisor Agent.
    Wraps ``WorkspaceClient.supervisor_agents.create_supervisor_agent``
    with positional-arg-style ergonomics.

  * ``publish_to_supervisor(...)`` — add a sub-agent backed by either a
    Model Serving endpoint or a Databricks App (apx-agent or any other
    Mosaic AI agent) to an existing Supervisor Agent.

The Supervisor SDK surface is preview; expect field names and tool-type
literals to settle over the next few releases. This helper is structured
so the dataclass-shape is at one place and easy to update.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from databricks.sdk import WorkspaceClient

logger = logging.getLogger(__name__)


_SUPERVISOR_SDK_MISSING = (
    "publish_to_supervisor / create_supervisor_agent require the "
    "supervisoragents service from databricks-sdk. The installed SDK "
    "doesn't include it (likely too old). Upgrade with:\n"
    "    pip install --upgrade databricks-sdk\n"
    "If the supervisor surface is still preview in your workspace, this "
    "feature won't work until it lands."
)


def _load_supervisor_sdk() -> Any:
    """Return the supervisoragents service module, or raise a friendly ImportError."""
    try:
        from databricks.sdk.service import supervisoragents  # pyright: ignore[reportAttributeAccessIssue]
    except ImportError as e:  # pragma: no cover — exercised only on older SDKs
        raise ImportError(_SUPERVISOR_SDK_MISSING) from e
    return supervisoragents


def _ensure_ws(ws: "WorkspaceClient | None") -> "WorkspaceClient":
    if ws is not None:
        return ws
    from databricks.sdk import WorkspaceClient as _WS
    return _WS()


def _slug(text: str) -> str:
    """Normalise a string into a safe tool_id (letters / digits / underscores)."""
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", text).strip("_").lower()
    return cleaned or "tool"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def create_supervisor_agent(
    *,
    display_name: str,
    description: str,
    instructions: str,
    ws: "WorkspaceClient | None" = None,
) -> Any:
    """Create a Mosaic AI Supervisor Agent.

    Args:
        display_name: Human-readable name shown in the Databricks UI.
        description: Short description for the supervisor's metadata.
        instructions: System prompt for the supervisor's routing behavior.
        ws: Optional ``WorkspaceClient``. Default-constructed when omitted.

    Returns:
        The created supervisor agent record (SDK response object).
    """
    sdk = _load_supervisor_sdk()
    SupervisorAgent = sdk.SupervisorAgent  # noqa: N806

    ws = _ensure_ws(ws)
    return ws.supervisor_agents.create_supervisor_agent(  # pyright: ignore[reportAttributeAccessIssue]
        supervisor_agent=SupervisorAgent(
            display_name=display_name,
            description=description,
            instructions=instructions,
        )
    )


def publish_to_supervisor(
    *,
    supervisor_agent_id: str,
    serving_endpoint: str | None = None,
    app_name: str | None = None,
    description: str,
    display_name: str | None = None,
    tool_id: str | None = None,
    ws: "WorkspaceClient | None" = None,
    extra_tool_kwargs: dict[str, Any] | None = None,
) -> Any:
    """Register a deployed agent as a Supervisor sub-agent.

    This is how a deployed apx-agent becomes routable from a Supervisor.
    The supervisor's LLM picks among its declared sub-agents at runtime;
    when it picks the one you publish here, the call flows to the target
    with identity passthrough scoped to its declared resources.

    Exactly one of ``serving_endpoint`` (a Model Serving endpoint,
    ``tool_type="serving_endpoint"``) or ``app_name`` (a Databricks App,
    ``tool_type="app"``) must be given.

    Args:
        supervisor_agent_id: ID of the existing Supervisor Agent to attach
            the sub-agent to. Obtainable from
            ``ws.supervisor_agents.list_supervisor_agents()``.
        serving_endpoint: Name of the Model Serving endpoint that hosts
            the sub-agent (e.g. ``"data-triage"`` if you deployed via
            ``databricks.agents.deploy("main.agents.data_triage", ...)``).
        app_name: Name of the Databricks App that hosts the sub-agent
            (e.g. ``"payroll-coworker"`` if you deployed via
            ``apx-agent agents deploy --target apps``). Requires
            databricks-sdk >= 0.120 (the first release whose
            ``supervisoragents`` surface carries the ``App`` tool type).
        description: How the supervisor's LLM should think about when to
            route to this sub-agent. Treat this like a tool description —
            it's what drives routing accuracy.
        display_name: Human-readable name shown in the Databricks UI.
            Defaults to the endpoint / app name.
        tool_id: Stable identifier for this sub-agent within the
            supervisor. Defaults to a slug derived from the endpoint /
            app name. Use a stable value if you want idempotent updates
            on re-publish.
        ws: Optional ``WorkspaceClient``. Default-constructed when omitted.
        extra_tool_kwargs: Escape hatch for additional fields on the
            ``Tool`` dataclass that this helper doesn't expose explicitly.
            The Supervisor SDK is in preview — use this if the field
            surface evolves before the helper is updated.

    Returns:
        The created Tool record (SDK response object).
    """
    if (serving_endpoint is None) == (app_name is None):
        raise ValueError(
            "publish_to_supervisor requires exactly one of serving_endpoint "
            "(Model Serving) or app_name (Databricks App) — got "
            f"serving_endpoint={serving_endpoint!r}, app_name={app_name!r}."
        )

    sdk = _load_supervisor_sdk()
    Tool = sdk.Tool  # noqa: N806

    ws = _ensure_ws(ws)

    target = app_name or serving_endpoint
    assert target is not None
    name = display_name or target
    final_tool_id = tool_id or _slug(target)

    if app_name is not None:
        App = getattr(sdk, "App", None)  # noqa: N806
        if App is None:
            raise ImportError(
                "The installed databricks-sdk's supervisoragents surface has "
                "no App tool type, so app-hosted agents can't be supervisor "
                "tools with it. Upgrade with:\n"
                "    pip install --upgrade 'databricks-sdk>=0.120'"
            )
        tool_kwargs: dict[str, Any] = {
            "tool_type": "app",
            "app": App(name=app_name),
            "description": description,
        }
    else:
        tool_kwargs = {
            "tool_type": "serving_endpoint",
            "name": serving_endpoint,
            "description": description,
        }
    if extra_tool_kwargs:
        tool_kwargs.update(extra_tool_kwargs)

    tool = Tool(**tool_kwargs)

    logger.info(
        "Publishing %s %s as Supervisor sub-agent %s (tool_id=%s, display_name=%s)",
        "app" if app_name is not None else "serving endpoint",
        target, supervisor_agent_id, final_tool_id, name,
    )
    return ws.supervisor_agents.create_tool(  # pyright: ignore[reportAttributeAccessIssue]
        parent=f"supervisor-agents/{supervisor_agent_id}",
        tool=tool,
        tool_id=final_tool_id,
    )


_GENIE_SPACE_TOOL_MISSING = (
    "The installed databricks-sdk's supervisoragents surface has no "
    "GenieSpace type, so Genie spaces can't be supervisor tools with it. "
    "Upgrade with:\n"
    "    pip install --upgrade databricks-sdk"
)


def publish_genie_space_to_supervisor(
    *,
    supervisor_agent_id: str,
    space_id: str,
    description: str,
    tool_id: str | None = None,
    ws: "WorkspaceClient | None" = None,
    extra_tool_kwargs: dict[str, Any] | None = None,
) -> Any:
    """Register a Genie space as a Supervisor ``genie_space`` tool.

    The sibling of :func:`publish_to_supervisor` for spaces: the supervisor
    routes matching questions straight to the space, with no agent in
    between. ``apx-agent handoff generate`` calls this once per declared
    space; ``apx-agent handoff plan`` shows what it would register.

    Args:
        supervisor_agent_id: ID of the existing Supervisor Agent.
        space_id: The Genie space ID the tool wraps.
        description: How the supervisor's LLM should think about when to
            route to this space — it drives routing accuracy. Use the
            space's own description; a space without one routes poorly.
        tool_id: Stable identifier within the supervisor. Pass a stable
            value so re-runs stay idempotent; defaults to a slug derived
            from the space ID.
        ws: Optional ``WorkspaceClient``. Default-constructed when omitted.
        extra_tool_kwargs: Escape hatch for additional fields on the
            ``Tool`` dataclass, as on :func:`publish_to_supervisor`.

    Returns:
        The created Tool record (SDK response object).
    """
    sdk = _load_supervisor_sdk()
    Tool = sdk.Tool  # noqa: N806
    GenieSpace = getattr(sdk, "GenieSpace", None)  # noqa: N806
    if GenieSpace is None:
        raise ImportError(_GENIE_SPACE_TOOL_MISSING)

    ws = _ensure_ws(ws)

    final_tool_id = tool_id or _slug(f"genie_{space_id}")
    tool_kwargs: dict[str, Any] = {
        "tool_type": "genie_space",
        "genie_space": GenieSpace(id=space_id),
        "description": description,
    }
    if extra_tool_kwargs:
        tool_kwargs.update(extra_tool_kwargs)
    tool = Tool(**tool_kwargs)

    logger.info(
        "Publishing Genie space %s as Supervisor tool %s (tool_id=%s)",
        space_id, supervisor_agent_id, final_tool_id,
    )
    return ws.supervisor_agents.create_tool(  # pyright: ignore[reportAttributeAccessIssue]
        parent=f"supervisor-agents/{supervisor_agent_id}",
        tool=tool,
        tool_id=final_tool_id,
    )


# ---------------------------------------------------------------------------
# UC Delta agent registry
# ---------------------------------------------------------------------------

# Routing-ledger value sets (#1436). Writers validate against these before
# recording a row so orchestrators can rely on a closed vocabulary.
RUNTIME_TARGETS = frozenset({"app", "sandbox", "model-serving"})
STAGES = frozenset({"preview", "prod", "retired"})


def validate_runtime_target(value: str) -> str:
    """Return *value* when it is an allowed ``runtime_target``, else ``ValueError``."""
    if value not in RUNTIME_TARGETS:
        raise ValueError(f"runtime_target must be one of {sorted(RUNTIME_TARGETS)}, got {value!r}")
    return value


def validate_stage(value: str) -> str:
    """Return *value* when it is an allowed ``stage``, else ``ValueError``."""
    if value not in STAGES:
        raise ValueError(f"stage must be one of {sorted(STAGES)}, got {value!r}")
    return value


_RUNTIME_TARGET_BY_ENDPOINT_TYPE = {"apps": "app", "model-serving": "model-serving"}


def runtime_target_for_endpoint_type(endpoint_type: str) -> str:
    """Map the legacy ``endpoint_type`` to a validated ``runtime_target``."""
    return validate_runtime_target(
        _RUNTIME_TARGET_BY_ENDPOINT_TYPE.get(endpoint_type, endpoint_type)
    )


_REGISTRY_BASE_COLUMNS = (
    "agent_id      STRING  COMMENT 'Stable key: name + workspace host'",
    "name          STRING  COMMENT 'Serving endpoint / app name'",
    "display_name  STRING",
    "description   STRING",
    "endpoint_url  STRING",
    "endpoint_type STRING  COMMENT 'apps or model-serving'",
    "workspace_host STRING",
    "supervisor_agent_id STRING COMMENT 'Supervisor Agent ID if registered'",
    "published_by  STRING",
    "published_at  DOUBLE",
    "updated_at    DOUBLE",
)

# The routing-ledger columns (#1436): where the agent runs, which stage it is
# in, who owns it, which identity it runs as, what version it is, when it
# expires, and its A2A card. All nullable so pre-migration rows stay valid;
# see docs/running/agent-registry.md.
REGISTRY_LEDGER_COLUMNS = (
    "runtime_target STRING COMMENT 'Where the agent runs: app, sandbox, or model-serving'",
    "stage         STRING COMMENT 'Lifecycle stage: preview, prod, or retired'",
    "owner         STRING COMMENT 'Principal that owns this registration'",
    "run_as        STRING COMMENT 'Identity the agent runs as'",
    "version       STRING COMMENT 'Deployed agent version'",
    "git_sha       STRING COMMENT 'Commit the deployment was built from'",
    "sandbox_name  STRING COMMENT 'Sandbox name when runtime_target is sandbox'",
    "expires_at    DOUBLE COMMENT 'Epoch seconds after which the row expires; NULL = never'",
    "status        STRING COMMENT 'Last reported runtime status'",
    "last_seen     DOUBLE COMMENT 'Epoch seconds the agent was last seen'",
    "card_json     STRING COMMENT 'A2A agent card as serialized JSON'",
)

_REGISTRY_DDL = (
    "CREATE TABLE IF NOT EXISTS {table} (\n  "
    + ",\n  ".join(_REGISTRY_BASE_COLUMNS + REGISTRY_LEDGER_COLUMNS)
    + "\n) USING DELTA\n"
    "  COMMENT 'apx-agent org registry — all published agents in this workspace'\n"
)

# Idempotent migration for tables created before the ledger columns existed:
# ADD COLUMNS IF NOT EXISTS is a no-op once they are present, and the backfill
# only fills NULLs, so both statements are safe to re-run.
_REGISTRY_MIGRATION_ALTER = (
    "ALTER TABLE {table} ADD COLUMNS IF NOT EXISTS (\n  "
    + ",\n  ".join(REGISTRY_LEDGER_COLUMNS)
    + "\n)"
)

_REGISTRY_MIGRATION_BACKFILL = """
UPDATE {table} SET
  runtime_target = CASE endpoint_type
    WHEN 'apps' THEN 'app'
    WHEN 'model-serving' THEN 'model-serving'
    ELSE runtime_target END,
  owner = COALESCE(owner, published_by),
  stage = COALESCE(stage, 'prod')
WHERE runtime_target IS NULL OR owner IS NULL OR stage IS NULL
"""


def migrate_registry_schema(
    ws: "WorkspaceClient",
    *,
    registry_table: str,
    warehouse_id: str | None = None,
) -> None:
    """Bring an existing registry table up to the routing-ledger schema (#1436).

    Idempotent: adds the ledger columns when missing, then backfills
    ``runtime_target`` from ``endpoint_type``, ``owner`` from ``published_by``
    and ``stage='prod'`` on rows that predate the columns. Rows written by
    newer writers keep their values (the backfill only touches NULLs).
    """
    from ._sql import run_sql
    from ._memory import validate_table_name as _validate_table_name

    _validate_table_name(registry_table)
    run_sql(ws, _REGISTRY_MIGRATION_ALTER.format(table=registry_table), warehouse_id=warehouse_id)
    run_sql(ws, _REGISTRY_MIGRATION_BACKFILL.format(table=registry_table), warehouse_id=warehouse_id)

_REGISTRY_MERGE = """
MERGE INTO {table} AS target
USING (SELECT
  {agent_id}   AS agent_id,
  {name}       AS name,
  {display_name} AS display_name,
  {description} AS description,
  {endpoint_url} AS endpoint_url,
  {endpoint_type} AS endpoint_type,
  {workspace_host} AS workspace_host,
  {supervisor_agent_id} AS supervisor_agent_id,
  {published_by} AS published_by,
  {published_at} AS published_at,
  {updated_at}  AS updated_at,
  {runtime_target} AS runtime_target,
  {stage}       AS stage,
  {owner}       AS owner
) AS src ON target.agent_id = src.agent_id
WHEN MATCHED THEN UPDATE SET
  name = src.name,
  display_name = src.display_name,
  description = src.description,
  endpoint_url = src.endpoint_url,
  endpoint_type = src.endpoint_type,
  workspace_host = src.workspace_host,
  supervisor_agent_id = COALESCE(src.supervisor_agent_id, target.supervisor_agent_id),
  published_by = src.published_by,
  updated_at = src.updated_at,
  runtime_target = src.runtime_target,
  stage = COALESCE(target.stage, src.stage),
  owner = COALESCE(target.owner, src.owner)
WHEN NOT MATCHED THEN INSERT (
  agent_id, name, display_name, description, endpoint_url, endpoint_type,
  workspace_host, supervisor_agent_id, published_by, published_at, updated_at,
  runtime_target, stage, owner
) VALUES (
  src.agent_id, src.name, src.display_name, src.description, src.endpoint_url,
  src.endpoint_type, src.workspace_host, src.supervisor_agent_id,
  src.published_by, src.published_at, src.updated_at,
  src.runtime_target, src.stage, src.owner
)
"""


def _q(s: str | None) -> str:
    """Render a value as a safe single-quoted SQL literal, or ``NULL``."""
    if s is None:
        return "NULL"
    from ._sql import sql_str_literal  # lazy: keep SDK import off module load

    return sql_str_literal(str(s))


def _current_principal(ws: "WorkspaceClient") -> str:
    """The calling principal's name, or ``"unknown"`` when it can't be resolved."""
    try:
        me = ws.current_user.me()
        return getattr(me, "user_name", None) or getattr(me, "display_name", None) or "unknown"
    except Exception:
        return "unknown"


_REGISTRY_OWNER_SELECT = "SELECT published_by FROM {table} WHERE agent_id = {agent_id}"


def _assert_registry_owner(
    ws: "WorkspaceClient",
    *,
    table: str,
    agent_id: str,
    caller: str,
    warehouse_id: str | None,
) -> None:
    """Raise ``PermissionError`` when *agent_id* is provably owned by someone else.

    Registry rows are keyed on ``agent_id = slug(name + workspace-host)`` — both
    values are public, so without an ownership gate any workspace user who can
    write the registry table could overwrite another user's ``endpoint_url`` or
    unregister their agent (sub-agent spoofing). Ownership is the row's
    ``published_by``; a row with an ``unknown``/NULL owner is unattributable and
    left claimable. Requires the table to already exist (publish creates it first).

    This gate only DENIES when it can positively read a foreign owner. If the
    ownership SELECT itself fails (no SELECT grant, infra error), it logs and
    proceeds — the UC grant on the table is the real security boundary, and a
    read failure must not turn a legitimately-granted publish/delete into a
    crash (mirrors the dependents-scan "notice, not crash" contract).

    ponytail: check-then-write, not an atomic predicate — deploy-time
    registration is rare, so the tiny TOCTOU window between this SELECT and the
    MERGE/DELETE is accepted rather than reaching for a locking scheme.
    """
    from ._sql import run_sql

    try:
        rows = run_sql(
            ws,
            _REGISTRY_OWNER_SELECT.format(table=table, agent_id=_q(agent_id)),
            warehouse_id=warehouse_id,
        )
    except Exception as e:
        logger.warning(
            "registry ownership check skipped for %s (%s); relying on UC grants.",
            agent_id, e,
        )
        return
    if not rows:
        return
    owner = rows[0]["published_by"]
    if owner and owner != "unknown" and owner != caller:
        raise PermissionError(
            f"agent_id {agent_id!r} is registered by {owner!r}; "
            f"{caller!r} may not overwrite or remove it."
        )


def publish_to_registry(
    *,
    name: str,
    description: str,
    display_name: str | None = None,
    endpoint_url: str | None = None,
    endpoint_type: str = "apps",
    supervisor_agent_id: str | None = None,
    registry_table: str,
    ws: "WorkspaceClient | None" = None,
    warehouse_id: str | None = None,
) -> str:
    """Upsert an agent record into the UC Delta agent registry table.

    Creates the table (and schema) automatically on first use. Safe to
    call on every ``apx-agent publish`` — MERGE is idempotent.

    Args:
        name: Serving endpoint or app name (used as the stable key with host).
        description: What this agent does.
        display_name: Human-readable label. Defaults to ``name``.
        endpoint_url: Full URL of the deployed agent.
        endpoint_type: ``"apps"`` or ``"model-serving"``.
        supervisor_agent_id: Set when also registering with Supervisor Agent.
        registry_table: Fully-qualified UC table, e.g. ``<catalog>.apx.agent_registry``.
        ws: Optional ``WorkspaceClient``.
        warehouse_id: SQL warehouse to use; auto-discovered when omitted.
    """
    import time

    from ._data_governance import apply_default_agent_tags
    from ._sql import run_sql
    from ._memory import validate_table_name as _validate_table_name

    _validate_table_name(registry_table)
    # Validate the deployment type before any SQL runs: the MERGE records the
    # mapped routing-ledger value (#1436), so an unmappable type is rejected.
    # This writer handles production app / model-serving publishes; the
    # sandbox preview writer is register_sandbox_preview (#1437), and the
    # app-deploy promotion writer is promote_agent_to_prod (#1438).
    runtime_target = runtime_target_for_endpoint_type(endpoint_type)
    ws = _ensure_ws(ws)

    host = getattr(getattr(ws, "config", None), "host", None) or ""
    agent_id = _registry_agent_id(name, host)

    # Ensure the schema exists before the table.
    parts = registry_table.split(".")
    if len(parts) == 3:
        schema_fqn = f"{parts[0]}.{parts[1]}"
        try:
            run_sql(ws, f"CREATE SCHEMA IF NOT EXISTS {schema_fqn}", warehouse_id=warehouse_id)
        except Exception:
            pass  # may lack CREATE SCHEMA; table creation will surface the real error

    try:
        run_sql(ws, _REGISTRY_DDL.format(table=registry_table), warehouse_id=warehouse_id)
        # CREATE TABLE IF NOT EXISTS leaves a pre-#1436 table untouched, so add
        # the ledger columns before the MERGE below references them (idempotent).
        migrate_registry_schema(ws, registry_table=registry_table, warehouse_id=warehouse_id)
    except Exception as e:
        logger.warning("Could not create registry table %s: %s", registry_table, e)
        raise
    apply_default_agent_tags(registry_table, kind="registry", ws=ws, warehouse_id=warehouse_id)

    now = time.time()
    published_by = _current_principal(ws)

    # Ownership gate: an existing row keyed on this (public) agent_id may only be
    # rewritten by the principal that published it — otherwise anyone could
    # repoint or unregister another user's agent (sub-agent spoofing).
    _assert_registry_owner(
        ws, table=registry_table, agent_id=agent_id,
        caller=published_by, warehouse_id=warehouse_id,
    )

    run_sql(
        ws,
        _REGISTRY_MERGE.format(
            table=registry_table,
            agent_id=_q(agent_id),
            name=_q(name),
            display_name=_q(display_name or name),
            description=_q(description),
            endpoint_url=_q(endpoint_url),
            endpoint_type=_q(endpoint_type),
            workspace_host=_q(host),
            supervisor_agent_id=_q(supervisor_agent_id),
            published_by=_q(published_by),
            published_at=str(now),
            updated_at=str(now),
            runtime_target=_q(runtime_target),
            stage=_q("prod"),
            owner=_q(published_by),
        ),
        warehouse_id=warehouse_id,
    )
    logger.info("Registered %s in registry table %s", name, registry_table)
    return agent_id


# ---------------------------------------------------------------------------
# Sandbox preview writer (#1437)
# ---------------------------------------------------------------------------

#: Default TTL for a sandbox preview row: a sandbox is capped at 24h per start,
#: so the row outlives its host only briefly when ``down`` never runs.
SANDBOX_PREVIEW_TTL_S = 24 * 3600.0


def _registry_agent_id(name: str, host: str) -> str:
    """Stable registry key for a named app/endpoint: name + workspace."""
    return _slug(f"{name}_{host.replace('https://', '').split('.')[0]}")


def _sandbox_agent_id(sandbox_name: str, host: str) -> str:
    """Stable registry key for a sandbox-hosted preview: sandbox + workspace."""
    return _slug(f"{sandbox_name}_{host.replace('https://', '').split('.')[0]}")


_SANDBOX_PREVIEW_MERGE = """
MERGE INTO {table} AS target
USING (SELECT
  {agent_id}   AS agent_id,
  {name}       AS name,
  {display_name} AS display_name,
  {description} AS description,
  {workspace_host} AS workspace_host,
  {published_by} AS published_by,
  {published_at} AS published_at,
  {updated_at}  AS updated_at,
  'sandbox'    AS runtime_target,
  'preview'    AS stage,
  {owner}      AS owner,
  {version}    AS version,
  {sandbox_name} AS sandbox_name,
  {expires_at} AS expires_at,
  {status}     AS status,
  {last_seen}  AS last_seen
) AS src ON target.agent_id = src.agent_id
WHEN MATCHED THEN UPDATE SET
  name = src.name,
  display_name = src.display_name,
  description = src.description,
  workspace_host = src.workspace_host,
  published_by = src.published_by,
  updated_at = src.updated_at,
  runtime_target = src.runtime_target,
  stage = src.stage,
  owner = COALESCE(target.owner, src.owner),
  version = src.version,
  sandbox_name = src.sandbox_name,
  expires_at = src.expires_at,
  status = src.status,
  last_seen = src.last_seen
WHEN NOT MATCHED THEN INSERT (
  agent_id, name, display_name, description, workspace_host, published_by,
  published_at, updated_at, runtime_target, stage, owner, version,
  sandbox_name, expires_at, status, last_seen
) VALUES (
  src.agent_id, src.name, src.display_name, src.description, src.workspace_host,
  src.published_by, src.published_at, src.updated_at, src.runtime_target,
  src.stage, src.owner, src.version, src.sandbox_name, src.expires_at,
  src.status, src.last_seen
)
"""

_SANDBOX_PREVIEW_RETIRE = """
UPDATE {table} SET stage = 'retired', status = 'stopped', updated_at = {now}
WHERE agent_id = {agent_id}
"""

_SANDBOX_PREVIEW_TOUCH = """
UPDATE {table} SET last_seen = {now}
WHERE agent_id = {agent_id} AND stage = 'preview'
"""


def register_sandbox_preview(
    *,
    name: str,
    sandbox_name: str,
    version: str | None,
    registry_table: str,
    ws: "WorkspaceClient | None" = None,
    warehouse_id: str | None = None,
    ttl_seconds: float = SANDBOX_PREVIEW_TTL_S,
    now: float | None = None,
) -> str:
    """Upsert the preview row for a sandbox-hosted agent (#1437).

    Same create-migrate-MERGE contract as ``publish_to_registry``, keyed on
    the sandbox name (one row per sandbox per workspace) with
    ``runtime_target='sandbox'``, ``stage='preview'`` and ``expires_at`` at
    ``now + ttl_seconds`` — the sandbox's 24h cap by default. Re-registering
    (``apx sandbox up`` again) extends the TTL and re-activates a retired row.
    Returns the agent_id.
    """
    import time

    from ._sql import run_sql
    from ._memory import validate_table_name as _validate_table_name

    _validate_table_name(registry_table)
    ws = _ensure_ws(ws)
    host = getattr(getattr(ws, "config", None), "host", None) or ""
    agent_id = _sandbox_agent_id(sandbox_name, host)
    now = time.time() if now is None else now
    published_by = _current_principal(ws)

    parts = registry_table.split(".")
    if len(parts) == 3:
        schema_fqn = f"{parts[0]}.{parts[1]}"
        try:
            run_sql(ws, f"CREATE SCHEMA IF NOT EXISTS {schema_fqn}", warehouse_id=warehouse_id)
        except Exception:
            pass  # may lack CREATE SCHEMA; table creation will surface the real error
    run_sql(ws, _REGISTRY_DDL.format(table=registry_table), warehouse_id=warehouse_id)
    # CREATE TABLE IF NOT EXISTS leaves a pre-#1436 table untouched; add the
    # ledger columns before the MERGE references them (idempotent).
    migrate_registry_schema(ws, registry_table=registry_table, warehouse_id=warehouse_id)

    # Same ownership gate as publish: only the principal that registered this
    # sandbox's row may rewrite it.
    _assert_registry_owner(
        ws, table=registry_table, agent_id=agent_id,
        caller=published_by, warehouse_id=warehouse_id,
    )

    run_sql(
        ws,
        _SANDBOX_PREVIEW_MERGE.format(
            table=registry_table,
            agent_id=_q(agent_id),
            name=_q(name),
            display_name=_q(name),
            description=_q(f"Sandbox-hosted preview of {name}"),
            workspace_host=_q(host),
            published_by=_q(published_by),
            published_at=str(now),
            updated_at=str(now),
            owner=_q(published_by),
            version=_q(version),
            sandbox_name=_q(sandbox_name),
            expires_at=str(now + ttl_seconds),
            status=_q("ready"),
            last_seen=str(now),
        ),
        warehouse_id=warehouse_id,
    )
    logger.info("Registered sandbox preview %s in registry table %s", sandbox_name, registry_table)
    return agent_id


def retire_sandbox_preview(
    *,
    sandbox_name: str,
    registry_table: str,
    ws: "WorkspaceClient | None" = None,
    warehouse_id: str | None = None,
    now: float | None = None,
) -> str:
    """Mark a sandbox's preview row ``retired`` (#1437).

    Idempotent, and a no-op when no row exists (e.g. ``up`` ran with
    ``--no-registry``). Returns the retired agent_id.
    """
    import time

    from ._sql import run_sql
    from ._memory import validate_table_name as _validate_table_name

    _validate_table_name(registry_table)
    ws = _ensure_ws(ws)
    host = getattr(getattr(ws, "config", None), "host", None) or ""
    agent_id = _sandbox_agent_id(sandbox_name, host)
    now = time.time() if now is None else now
    # Same ownership gate as unregister: only the principal that registered
    # this sandbox's row may retire it.
    _assert_registry_owner(
        ws, table=registry_table, agent_id=agent_id,
        caller=_current_principal(ws), warehouse_id=warehouse_id,
    )
    run_sql(
        ws,
        _SANDBOX_PREVIEW_RETIRE.format(table=registry_table, agent_id=_q(agent_id), now=str(now)),
        warehouse_id=warehouse_id,
    )
    logger.info("Retired sandbox preview %s in registry table %s", sandbox_name, registry_table)
    return agent_id


def touch_sandbox_preview(
    *,
    sandbox_name: str,
    registry_table: str,
    ws: "WorkspaceClient | None" = None,
    warehouse_id: str | None = None,
    now: float | None = None,
) -> None:
    """Refresh ``last_seen`` on a live sandbox's preview row (#1437).

    Restricted to rows still in ``stage='preview'`` so a retired row stays
    frozen; a no-op when no row exists.
    """
    import time

    from ._sql import run_sql
    from ._memory import validate_table_name as _validate_table_name

    _validate_table_name(registry_table)
    ws = _ensure_ws(ws)
    host = getattr(getattr(ws, "config", None), "host", None) or ""
    agent_id = _sandbox_agent_id(sandbox_name, host)
    now = time.time() if now is None else now
    run_sql(
        ws,
        _SANDBOX_PREVIEW_TOUCH.format(table=registry_table, agent_id=_q(agent_id), now=str(now)),
        warehouse_id=warehouse_id,
    )


# ---------------------------------------------------------------------------
# App-deploy promotion writer (#1438)
# ---------------------------------------------------------------------------

# Unlike _REGISTRY_MERGE, promotion forces stage = src.stage on an existing
# row: a deploy of the app is the promotion, so a preview row under the same
# key must not linger. run_as / version fill gaps only (COALESCE src, target),
# and so does endpoint_url — a promote whose app-URL read failed must not erase
# the URL an earlier deploy recorded (#1456).
_PROMOTE_MERGE = """
MERGE INTO {table} AS target
USING (SELECT
  {agent_id}   AS agent_id,
  {name}       AS name,
  {display_name} AS display_name,
  {description} AS description,
  {endpoint_url} AS endpoint_url,
  'apps'       AS endpoint_type,
  {workspace_host} AS workspace_host,
  {published_by} AS published_by,
  {published_at} AS published_at,
  {updated_at}  AS updated_at,
  'app'        AS runtime_target,
  'prod'       AS stage,
  {owner}      AS owner,
  {run_as}     AS run_as,
  {version}    AS version
) AS src ON target.agent_id = src.agent_id
WHEN MATCHED THEN UPDATE SET
  name = src.name,
  display_name = src.display_name,
  description = src.description,
  endpoint_url = COALESCE(src.endpoint_url, target.endpoint_url),
  endpoint_type = src.endpoint_type,
  workspace_host = src.workspace_host,
  published_by = src.published_by,
  updated_at = src.updated_at,
  runtime_target = src.runtime_target,
  stage = src.stage,
  owner = COALESCE(target.owner, src.owner),
  run_as = COALESCE(src.run_as, target.run_as),
  version = COALESCE(src.version, target.version)
WHEN NOT MATCHED THEN INSERT (
  agent_id, name, display_name, description, endpoint_url, endpoint_type,
  workspace_host, published_by, published_at, updated_at, runtime_target,
  stage, owner, run_as, version
) VALUES (
  src.agent_id, src.name, src.display_name, src.description, src.endpoint_url,
  src.endpoint_type, src.workspace_host, src.published_by, src.published_at,
  src.updated_at, src.runtime_target, src.stage, src.owner, src.run_as,
  src.version
)
"""

# The preview the deploy replaced: the caller's same-named rows still at
# stage='preview' (e.g. the sandbox preview of the same project), never the
# promoted row itself and never another principal's rows.
_RETIRE_REPLACED_PREVIEWS = """
UPDATE {table} SET stage = 'retired', status = 'stopped', updated_at = {now}
WHERE name = {name} AND stage = 'preview' AND owner = {owner} AND agent_id != {agent_id}
"""


def promote_agent_to_prod(
    *,
    name: str,
    description: str,
    display_name: str | None = None,
    endpoint_url: str | None = None,
    version: str | None = None,
    run_as: str | None = None,
    registry_table: str,
    ws: "WorkspaceClient | None" = None,
    warehouse_id: str | None = None,
    now: float | None = None,
) -> str:
    """Upsert the prod row for an app deploy and retire the preview it replaced (#1438).

    Same create-migrate-MERGE contract as ``publish_to_registry``, keyed on
    the app name with ``runtime_target='app'`` and ``stage='prod'`` — forced
    on update, so a preview row under the same key flips to prod. A follow-up
    UPDATE retires the caller's same-named ``preview`` rows (the replaced
    preview, e.g. its sandbox row) under their own agent_ids. ``endpoint_url``
    is the deployed app's URL; on update it fills gaps only, so a promote that
    could not read the URL never erases one an earlier deploy recorded (#1456).
    Returns the promoted agent_id.
    """
    import time

    from ._sql import run_sql
    from ._memory import validate_table_name as _validate_table_name

    _validate_table_name(registry_table)
    ws = _ensure_ws(ws)
    host = getattr(getattr(ws, "config", None), "host", None) or ""
    agent_id = _registry_agent_id(name, host)
    now = time.time() if now is None else now
    published_by = _current_principal(ws)

    parts = registry_table.split(".")
    if len(parts) == 3:
        schema_fqn = f"{parts[0]}.{parts[1]}"
        try:
            run_sql(ws, f"CREATE SCHEMA IF NOT EXISTS {schema_fqn}", warehouse_id=warehouse_id)
        except Exception:
            pass  # may lack CREATE SCHEMA; table creation will surface the real error
    run_sql(ws, _REGISTRY_DDL.format(table=registry_table), warehouse_id=warehouse_id)
    # CREATE TABLE IF NOT EXISTS leaves a pre-#1436 table untouched; add the
    # ledger columns before the MERGE references them (idempotent).
    migrate_registry_schema(ws, registry_table=registry_table, warehouse_id=warehouse_id)

    # Same ownership gate as publish: only the principal that published this
    # agent's row may promote it.
    _assert_registry_owner(
        ws, table=registry_table, agent_id=agent_id,
        caller=published_by, warehouse_id=warehouse_id,
    )

    run_sql(
        ws,
        _PROMOTE_MERGE.format(
            table=registry_table,
            agent_id=_q(agent_id),
            name=_q(name),
            display_name=_q(display_name or name),
            description=_q(description),
            endpoint_url=_q(endpoint_url),
            workspace_host=_q(host),
            published_by=_q(published_by),
            published_at=str(now),
            updated_at=str(now),
            owner=_q(published_by),
            run_as=_q(run_as),
            version=_q(version),
        ),
        warehouse_id=warehouse_id,
    )
    run_sql(
        ws,
        _RETIRE_REPLACED_PREVIEWS.format(
            table=registry_table, name=_q(name), owner=_q(published_by),
            agent_id=_q(agent_id), now=str(now),
        ),
        warehouse_id=warehouse_id,
    )
    logger.info("Promoted %s to prod in registry table %s", name, registry_table)
    return agent_id


def _retire_expired_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Report rows past ``expires_at`` as ``stage='retired'`` (#1437).

    Short-lived previews expire even when ``down`` never runs; readers treat
    the expired row as retired so orchestrators stop routing to a dead host
    instead of waiting on a cleanup sweep (#1439).
    """
    import time

    now = time.time()
    for row in rows:
        expires_at = row.get("expires_at")
        if expires_at is None:
            continue
        try:
            expired = float(expires_at) <= now
        except (TypeError, ValueError):
            continue
        if expired:
            row["stage"] = "retired"
    return rows


# ---------------------------------------------------------------------------
# Agent tools registry
# ---------------------------------------------------------------------------

_TOOLS_DDL = """
CREATE TABLE IF NOT EXISTS {table} (
  tool_id       STRING  COMMENT 'Stable key: agent_id (or standalone) + tool name',
  agent_id      STRING  COMMENT 'FK to apx_agent_registry.agent_id; NULL for standalone tools',
  agent_name    STRING  COMMENT 'NULL for standalone tools',
  name          STRING,
  description   STRING,
  input_schema  STRING  COMMENT 'JSON string',
  uc_function_name STRING COMMENT 'Fully-qualified UC function name, if applicable',
  tool_type     STRING  COMMENT 'python, uc_function, sub_agent, genie, mcp, http, or unknown',
  sub_agent_url STRING,
  updated_at    DOUBLE
) USING DELTA
  COMMENT 'apx-agent org tools registry — standalone and agent-attached tools'
"""

_TOOLS_DELETE = "DELETE FROM {table} WHERE agent_id = {agent_id}"
_TOOLS_DELETE_STANDALONE = "DELETE FROM {table} WHERE name = {name} AND agent_id IS NULL"

_TOOLS_INSERT = """
INSERT INTO {table} (
  tool_id, agent_id, agent_name, name, description,
  input_schema, uc_function_name, tool_type, sub_agent_url, updated_at
) VALUES (
  {tool_id}, {agent_id}, {agent_name}, {name}, {description},
  {input_schema}, {uc_function_name}, {tool_type}, {sub_agent_url}, {updated_at}
)
"""


def _infer_tool_type(tool_fn: Any) -> str:
    """Best-effort classification of a tool function's backing type."""
    try:
        from ._tool import get_tool_metadata
        meta = get_tool_metadata(tool_fn)
        if meta and meta.uc_name:
            return "uc_function"
    except Exception:
        pass
    module = getattr(tool_fn, "__module__", "") or ""
    if "genie" in module:
        return "genie"
    if "mcp" in module:
        return "mcp"
    if "http" in module or "openapi" in module:
        return "http"
    if "foundation_model" in module:
        return "foundation_model"
    if "vector_search" in module:
        return "vector_search"
    if "sql" in module:
        return "sql"
    return "python"


def publish_tools_to_registry(
    *,
    agent_id: str,
    agent_name: str,
    tool_fns: list[Any],
    tools_table: str,
    ws: "WorkspaceClient | None" = None,
    warehouse_id: str | None = None,
) -> int:
    """Upsert this agent's tool list into the UC Delta tools registry.

    Replaces all existing rows for ``agent_id`` with a fresh snapshot so
    the registry always reflects the currently deployed tool set.

    Args:
        agent_id: The stable agent key from ``publish_to_registry``.
        agent_name: Human-readable agent name (denormalised for easy queries).
        tool_fns: List of tool callables (the ``_tool_fns`` from the agent).
        tools_table: Fully-qualified UC table, e.g. ``<catalog>.apx.agent_tools``.
        ws: Optional ``WorkspaceClient``.
        warehouse_id: SQL warehouse to use; auto-discovered when omitted.

    Returns:
        Number of tool rows written.
    """
    import json
    import time

    from ._data_governance import apply_default_agent_tags
    from ._sql import run_sql
    from ._memory import validate_table_name as _validate_table_name

    _validate_table_name(tools_table)
    ws = _ensure_ws(ws)

    # Ensure schema exists.
    parts = tools_table.split(".")
    if len(parts) == 3:
        schema_fqn = f"{parts[0]}.{parts[1]}"
        try:
            run_sql(ws, f"CREATE SCHEMA IF NOT EXISTS {schema_fqn}", warehouse_id=warehouse_id)
        except Exception:
            pass

    try:
        run_sql(ws, _TOOLS_DDL.format(table=tools_table), warehouse_id=warehouse_id)
    except Exception as e:
        logger.warning("Could not create tools table %s: %s", tools_table, e)
        raise
    apply_default_agent_tags(tools_table, kind="tools", ws=ws, warehouse_id=warehouse_id)

    # Delete stale rows for this agent then re-insert.
    run_sql(
        ws,
        _TOOLS_DELETE.format(table=tools_table, agent_id=_q(agent_id)),
        warehouse_id=warehouse_id,
    )

    now = time.time()
    count = 0
    for fn in tool_fns:
        count += _insert_tool_row(
            ws=ws,
            table=tools_table,
            fn=fn,
            agent_id=agent_id,
            agent_name=agent_name,
            now=now,
            warehouse_id=warehouse_id,
        )

    # The DELETE already ran, so a partial insert leaves the registry advertising
    # FEWER tools than the agent actually has. Fail loudly (#382) instead of
    # silently returning a short count — re-running the publish restores the set.
    if count != len(tool_fns):
        raise RuntimeError(
            f"Published only {count}/{len(tool_fns)} tool rows for agent "
            f"{agent_name!r} to {tools_table} — the registry is now incomplete "
            f"(see the prior warnings for the failed rows). Re-run the publish."
        )

    logger.info("Published %d tools for agent %s to %s", count, agent_name, tools_table)
    return count


def _insert_tool_row(
    *,
    ws: Any,
    table: str,
    fn: Any,
    agent_id: str | None,
    agent_name: str | None,
    now: float,
    warehouse_id: str | None,
) -> int:
    """Insert a single tool row; returns 1 on success, 0 on failure."""
    import json
    from ._sql import run_sql

    try:
        name = getattr(fn, "__name__", None) or str(fn)
        doc = (getattr(fn, "__doc__", None) or "").strip().splitlines()
        description = doc[0] if doc else ""
        tool_type = _infer_tool_type(fn)

        input_schema: str | None = None
        try:
            schema = getattr(fn, "args_schema", None)
            if schema:
                input_schema = json.dumps(
                    schema.model_json_schema() if hasattr(schema, "model_json_schema") else schema.schema()
                )
        except Exception:
            pass

        uc_function_name: str | None = None
        try:
            from ._tool import get_tool_metadata
            meta = get_tool_metadata(fn)
            if meta:
                uc_function_name = meta.uc_name
        except Exception:
            pass

        sub_agent_url: str | None = None
        try:
            sub_agent_url = getattr(fn, "_sub_agent_url", None)
        except Exception:
            pass

        prefix = agent_id or "standalone"
        tool_id = _slug(f"{prefix}_{name}")
        run_sql(
            ws,
            _TOOLS_INSERT.format(
                table=table,
                tool_id=_q(tool_id),
                agent_id=_q(agent_id),
                agent_name=_q(agent_name),
                name=_q(name),
                description=_q(description),
                input_schema=_q(input_schema),
                uc_function_name=_q(uc_function_name),
                tool_type=_q(tool_type),
                sub_agent_url=_q(sub_agent_url),
                updated_at=str(now),
            ),
            warehouse_id=warehouse_id,
        )
        return 1
    except Exception as e:
        logger.warning("Could not insert tool row for %s: %s", getattr(fn, "__name__", fn), e)
        return 0


STANDALONE_TOOLS_REGISTRY_ENV = "APX_ALLOW_STANDALONE_TOOLS_REGISTRY"
"""Set to 1 to keep publishing standalone rows to ``agent_tools`` without the
deprecation warning (#1430). The write path is frozen for one release; the Tool
Registry source of truth is the Unity Catalog objects themselves."""


def standalone_tools_registry_notice() -> str:
    """The deprecation notice for standalone writes to the ``agent_tools`` table."""
    return (
        "Writing standalone tool rows to the agent_tools table is deprecated "
        "(#1430): the Tool Registry source of truth is the Unity Catalog objects "
        "themselves — UC functions, UC MCP services and Genie spaces reached "
        "through Unity Gateway. Publish UC functions with 'apx-agent uc publish' "
        "and list every governed kind with 'apx-agent tools list'; see "
        "docs/design/tool-registry-source-of-truth.md for the migration. Existing "
        "agent_tools rows stay readable. To keep publishing standalone rows for "
        f"one more release, set {STANDALONE_TOOLS_REGISTRY_ENV}=1."
    )


def _warn_standalone_tools_registry() -> None:
    import os  # noqa: PLC0415 — matches this module's lazy-import style
    import warnings  # noqa: PLC0415

    if os.environ.get(STANDALONE_TOOLS_REGISTRY_ENV):
        return
    warnings.warn(standalone_tools_registry_notice(), DeprecationWarning, stacklevel=3)


def publish_standalone_tools_to_registry(
    *,
    tool_fns: list[Any],
    uc_names: dict[str, str] | None = None,
    tools_table: str,
    ws: "WorkspaceClient | None" = None,
    warehouse_id: str | None = None,
) -> int:
    """Upsert standalone (agent-independent) tools into the tools registry.

    Use this when you publish UC functions that any agent can call — they
    live in Unity Catalog independently and shouldn't be tied to a single
    agent. Rows are written with ``agent_id = NULL``.

    Deprecated (#1430): the Tool Registry source of truth is the Unity Catalog
    objects themselves (UC functions, UC MCP services and Genie spaces through
    Unity Gateway). This write emits a ``DeprecationWarning`` and is removed in
    a future release; reads of ``agent_tools`` are unaffected. Set
    ``APX_ALLOW_STANDALONE_TOOLS_REGISTRY=1`` to restore the previous silent
    behavior for one release.

    Args:
        tool_fns: List of tool callables decorated with ``@tool(uc=...)``.
        uc_names: Optional override map ``{function_name: uc_fqn}`` for cases
            where the UC name can't be read from the function's metadata.
        tools_table: Fully-qualified UC table.
        ws: Optional ``WorkspaceClient``.
        warehouse_id: SQL warehouse to use; auto-discovered when omitted.

    Returns:
        Number of tool rows written.
    """
    _warn_standalone_tools_registry()
    import time

    from ._data_governance import apply_default_agent_tags
    from ._sql import run_sql
    from ._memory import validate_table_name as _validate_table_name

    _validate_table_name(tools_table)
    ws = _ensure_ws(ws)

    parts = tools_table.split(".")
    if len(parts) == 3:
        schema_fqn = f"{parts[0]}.{parts[1]}"
        try:
            run_sql(ws, f"CREATE SCHEMA IF NOT EXISTS {schema_fqn}", warehouse_id=warehouse_id)
        except Exception:
            pass

    try:
        run_sql(ws, _TOOLS_DDL.format(table=tools_table), warehouse_id=warehouse_id)
    except Exception as e:
        logger.warning("Could not create tools table %s: %s", tools_table, e)
        raise
    apply_default_agent_tags(tools_table, kind="tools", ws=ws, warehouse_id=warehouse_id)

    now = time.time()
    count = 0
    for fn in tool_fns:
        fn_name = getattr(fn, "__name__", None) or str(fn)
        # Delete the existing standalone row for this tool before re-inserting.
        # The insert is a plain INSERT (not a MERGE), so it MUST be gated on the
        # delete succeeding — a swallowed delete failure would leave a duplicate
        # (name, agent_id IS NULL) row that multiplies on every republish.
        try:
            run_sql(
                ws,
                _TOOLS_DELETE_STANDALONE.format(table=tools_table, name=_q(fn_name)),
                warehouse_id=warehouse_id,
            )
        except Exception as exc:
            logger.error(
                "Skipping republish of tool %r: deleting its existing registry "
                "row failed (%s) — inserting now would duplicate it.", fn_name, exc,
            )
            continue
        count += _insert_tool_row(
            ws=ws,
            table=tools_table,
            fn=fn,
            agent_id=None,
            agent_name=None,
            now=now,
            warehouse_id=warehouse_id,
        )

    logger.info("Published %d standalone tools to %s", count, tools_table)
    return count


# ---------------------------------------------------------------------------
# Registry deregistration + dependents scan (issue #446)
# ---------------------------------------------------------------------------

_REGISTRY_DELETE = "DELETE FROM {table} WHERE agent_id = {agent_id}"

_DEPENDENT_REGISTRY_SELECT = """
SELECT name, endpoint_url, supervisor_agent_id, updated_at FROM {table}
WHERE agent_id NOT IN ({agent_ids}) AND ({refs})
"""

_DEPENDENT_TOOLS_SELECT = """
SELECT agent_name, name, sub_agent_url, updated_at FROM {table}
WHERE (agent_id IS NULL OR agent_id NOT IN ({agent_ids})) AND ({refs})
"""


def remove_from_registry(
    *,
    agent_id: str,
    registry_table: str,
    tools_table: str,
    ws: "WorkspaceClient | None" = None,
    warehouse_id: str | None = None,
) -> None:
    """Delete an agent's advertise rows from the registry + tools tables.

    The inverse of ``publish_to_registry`` + ``publish_tools_to_registry``:
    removes the agent's row from ``registry_table`` and all of its tool rows
    from ``tools_table`` so discovery stops advertising a deleted agent.
    Raises on failure — callers decide whether that is fatal.

    Args:
        agent_id: The stable agent key (same slug ``publish_to_registry``
            derives from name + workspace host).
        registry_table: Fully-qualified UC table, e.g. ``<catalog>.apx.agent_registry``.
        tools_table: Fully-qualified UC table, e.g. ``<catalog>.apx.agent_tools``.
        ws: Optional ``WorkspaceClient``.
        warehouse_id: SQL warehouse to use; auto-discovered when omitted.
    """
    from ._sql import run_sql
    from ._memory import validate_table_name as _validate_table_name

    _validate_table_name(registry_table)
    _validate_table_name(tools_table)
    ws = _ensure_ws(ws)

    # Same ownership gate as publish: only the principal that registered an
    # agent_id may unregister it (else any writer could delete another's rows).
    _assert_registry_owner(
        ws, table=registry_table, agent_id=agent_id,
        caller=_current_principal(ws), warehouse_id=warehouse_id,
    )

    run_sql(
        ws,
        _REGISTRY_DELETE.format(table=registry_table, agent_id=_q(agent_id)),
        warehouse_id=warehouse_id,
    )
    run_sql(
        ws,
        _TOOLS_DELETE.format(table=tools_table, agent_id=_q(agent_id)),
        warehouse_id=warehouse_id,
    )
    logger.info(
        "Removed registry rows for agent_id %s from %s and %s",
        agent_id, registry_table, tools_table,
    )


def find_registry_dependents(
    *,
    agent_ids: list[str],
    references: list[str],
    registry_table: str,
    tools_table: str,
    ws: "WorkspaceClient | None" = None,
    warehouse_id: str | None = None,
) -> list[dict[str, Any]]:
    """Find registry rows that reference an agent about to be deleted.

    Scans ``tools_table`` for sub-agent tool rows whose ``sub_agent_url``
    mentions any of ``references`` (the victim's UC name, endpoint name, or
    app name), and ``registry_table`` for other agents whose ``endpoint_url``
    or ``supervisor_agent_id`` mentions them. Rows belonging to the victim
    itself (``agent_ids``) are excluded.

    Substring matching is intentionally loose — this feeds a pre-delete
    warning, so a false positive is cheap and a miss is silent breakage.

    Returns:
        Row dicts with ``agent`` (the dependent's name), ``via`` (the
        referencing URL/id), and ``updated_at`` (epoch seconds when that
        row was last advertised; None when the column is empty).
    """
    from ._sql import run_sql
    from ._memory import validate_table_name as _validate_table_name

    _validate_table_name(registry_table)
    _validate_table_name(tools_table)

    refs = [r for r in references if r]
    ids = [a for a in agent_ids if a]
    if not refs or not ids:
        return []

    ws = _ensure_ws(ws)
    ids_sql = ", ".join(_q(a) for a in ids)

    def _likes(column: str) -> str:
        return " OR ".join(f"{column} LIKE {_q('%' + r + '%')}" for r in refs)

    dependents: list[dict[str, Any]] = []
    for row in run_sql(
        ws,
        _DEPENDENT_REGISTRY_SELECT.format(
            table=registry_table,
            agent_ids=ids_sql,
            refs=f"{_likes('endpoint_url')} OR {_likes('supervisor_agent_id')}",
        ),
        warehouse_id=warehouse_id,
    ):
        dependents.append({
            "agent": row.get("name"),
            "via": row.get("endpoint_url") or row.get("supervisor_agent_id"),
            "updated_at": row.get("updated_at"),
        })
    for row in run_sql(
        ws,
        _DEPENDENT_TOOLS_SELECT.format(
            table=tools_table,
            agent_ids=ids_sql,
            refs=_likes("sub_agent_url"),
        ),
        warehouse_id=warehouse_id,
    ):
        dependents.append({
            "agent": row.get("agent_name") or row.get("name"),
            "via": row.get("sub_agent_url"),
            "updated_at": row.get("updated_at"),
        })
    return dependents


_REGISTRY_LIST_BASE_COLUMNS = (
    "agent_id", "name", "display_name", "description", "endpoint_url",
    "endpoint_type", "workspace_host", "published_by", "updated_at",
)

_REGISTRY_LIST_LEDGER_COLUMNS = tuple(
    col.split()[0] for col in REGISTRY_LEDGER_COLUMNS
)


def list_registry_agents(
    *,
    registry_table: str,
    ws: "WorkspaceClient | None" = None,
    warehouse_id: str | None = None,
    include_stale: bool = False,
) -> list[dict[str, Any]]:
    """List agents in the UC agent registry table.

    Reads rows from ``registry_table`` and returns them as dicts. Expired and
    retired rows are hidden by default (#1439) — callers routing to an agent
    must not see a dead host; ``include_stale=True`` returns them for audit
    and cleanup views. If the table doesn't exist (registry never created),
    returns an empty list with a clear log message. A table not yet migrated
    to the routing-ledger schema (#1436) is read with the pre-migration column
    set, so readers keep working before and after the migration.

    Args:
        registry_table: Fully-qualified UC table, e.g. ``<catalog>.apx.agent_registry``.
        ws: Optional ``WorkspaceClient``.
        warehouse_id: SQL warehouse to use; auto-discovered when omitted.
        include_stale: Also return rows whose effective stage is ``retired``
            (stored, or past ``expires_at``). Default hides them.

    Returns:
        List of agent row dicts with agent_id, name, display_name, description,
        endpoint_url, endpoint_type, workspace_host, published_by, updated_at —
        plus the routing-ledger columns (runtime_target, stage, owner, run_as,
        version, git_sha, sandbox_name, expires_at, status, last_seen,
        card_json) when the table has been migrated. Rows past their
        ``expires_at`` are reported with ``stage='retired'`` (#1437): an
        expired preview is a dead host, so readers retire it on read rather
        than waiting on the lifecycle commands or a cleanup sweep.
    """
    from ._sql import run_sql
    from ._memory import validate_table_name as _validate_table_name

    _validate_table_name(registry_table)
    ws = _ensure_ws(ws)

    try:
        try:
            rows = run_sql(
                ws,
                (
                    "SELECT " + ", ".join(
                        _REGISTRY_LIST_BASE_COLUMNS + _REGISTRY_LIST_LEDGER_COLUMNS
                    ) + f" FROM {registry_table}"
                ),
                warehouse_id=warehouse_id,
            )
        except Exception as e:
            if "UNRESOLVED_COLUMN" not in str(e):
                raise
            # Pre-migration table without the ledger columns: read the base set.
            logger.info(
                "Registry table %s predates the routing-ledger columns; reading base columns",
                registry_table,
            )
            rows = run_sql(
                ws,
                (
                    "SELECT " + ", ".join(_REGISTRY_LIST_BASE_COLUMNS)
                    + f" FROM {registry_table}"
                ),
                warehouse_id=warehouse_id,
            )
        rows = _retire_expired_rows(list(rows))
        if include_stale:
            return rows
        return [row for row in rows if row.get("stage") != "retired"]
    except Exception as e:
        # Table doesn't exist (registry never created) — return empty list with log.
        if "TABLE_OR_VIEW_NOT_FOUND" in str(e):
            logger.info("Registry table %s does not exist; returning empty list", registry_table)
            return []
        # Other errors are real and should propagate — naming the table, since
        # "catalog not accessible" alone doesn't say which registry was read.
        raise RuntimeError(f"agent registry {registry_table}: {e}") from e


# ---------------------------------------------------------------------------
# Name resolution (#1439)
# ---------------------------------------------------------------------------


def resolve_agent_endpoint(
    name: str,
    *,
    stage: str = "prod",
    registry_table: str | None = None,
    ws: "WorkspaceClient | None" = None,
    warehouse_id: str | None = None,
) -> str:
    """Resolve a registered agent name to its current endpoint URL (#1439).

    The reusable name-plus-stage lookup behind ``remote_agent_tool(agent=...)``
    and the ``spawn_sub_agent`` registry fallback — and the lookup a runtime
    binder for workflow ``steps[i].agent`` can call (docs/design/workflow-spec.md).
    Reads the routing ledger fresh on every call, so callers follow the agent's
    current location across redeploys and sandbox-to-app moves.

    Args:
        name: Registry ``name`` of the agent.
        stage: Lifecycle stage to route to — the current ``prod`` row by
            default; ``preview`` targets the sandbox preview row.
        registry_table: Fully-qualified UC table. Defaults to the
            ``APX_REGISTRY_TABLE`` env var (deploy records it in the app
            environment).
        ws: Optional ``WorkspaceClient``.
        warehouse_id: SQL warehouse to use; auto-discovered when omitted.

    Returns:
        The row's ``endpoint_url``.

    Raises:
        RuntimeError: No registry table configured, or the read failed.
        KeyError: No live row for this name at this stage (the message names
            the agent and the stages it does have).
        ValueError: The matching row records no routable ``endpoint_url``.
    """
    import os

    from ._registry import REGISTRY_TABLE_ENV  # noqa: PLC0415 — lazy, avoids a cycle

    table = registry_table or os.environ.get(REGISTRY_TABLE_ENV)
    if not table:
        raise RuntimeError(
            f"cannot resolve agent {name!r}: no registry table — pass "
            f"registry_table= or set {REGISTRY_TABLE_ENV} (deploy records it "
            "in the app environment)"
        )
    validate_stage(stage)
    ws = _ensure_ws(ws)
    rows = list_registry_agents(
        registry_table=table, ws=ws, warehouse_id=warehouse_id, include_stale=True
    )
    named = [row for row in rows if row.get("name") == name]
    if not named:
        raise KeyError(f"no agent named {name!r} in registry {table}")
    live = [row for row in named if row.get("stage") != "retired"]
    at_stage = [row for row in live if row.get("stage") == stage]
    if not at_stage:
        stages = sorted({str(row.get("stage")) for row in named})
        raise KeyError(
            f"agent {name!r} has no live {stage!r} row in registry {table} "
            f"(stages: {', '.join(stages)})"
        )
    host = getattr(getattr(ws, "config", None), "host", None)

    def _rank(row: dict[str, Any]) -> "tuple[bool, float]":
        # This workspace's own row first, then the freshest — a name published
        # from several workspaces routes to the local one.
        try:
            updated = float(row.get("updated_at") or 0)
        except (TypeError, ValueError):
            updated = 0.0
        return (row.get("workspace_host") == host, updated)

    url = max(at_stage, key=_rank).get("endpoint_url")
    if not url:
        raise ValueError(
            f"agent {name!r} (stage={stage!r}) records no routable endpoint_url "
            f"in registry {table}"
        )
    return str(url)


# ---------------------------------------------------------------------------
# Expired-row cleanup (#1439)
# ---------------------------------------------------------------------------

# Only rows past expires_at that are not already retired; only their stage is
# ever rewritten — cleanup never deletes ledger rows.
_EXPIRED_REGISTRY_ROWS_SELECT = """
SELECT agent_id, name, stage, expires_at FROM {table}
WHERE expires_at IS NOT NULL AND expires_at <= {now}
  AND (stage IS NULL OR stage != 'retired')
"""

_RETIRE_EXPIRED_ROWS_UPDATE = """
UPDATE {table} SET stage = 'retired'
WHERE expires_at IS NOT NULL AND expires_at <= {now}
  AND (stage IS NULL OR stage != 'retired')
"""


def retire_expired_registry_rows(
    *,
    registry_table: str,
    ws: "WorkspaceClient | None" = None,
    warehouse_id: str | None = None,
    apply: bool = False,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Mark expired registry rows ``retired`` — dry-run unless ``apply`` (#1439).

    Expired rows are previews whose host outlived its sandbox; readers already
    report them as ``retired`` (``_retire_expired_rows``), so the UPDATE only
    persists what readers already see — it cannot change routing. It never
    deletes rows, and touches nothing but ``stage`` on expired rows in this
    table.

    Args:
        registry_table: Fully-qualified UC table, e.g. ``<catalog>.apx.agent_registry``.
        ws: Optional ``WorkspaceClient``.
        warehouse_id: SQL warehouse to use; auto-discovered when omitted.
        apply: Run the retiring UPDATE. Default (``False``) is a dry-run.
        now: Epoch seconds to compare ``expires_at`` against; defaults to the
            current time.

    Returns:
        The expired rows the dry-run would retire, or that ``apply`` retired.
    """
    import time

    from ._sql import run_sql
    from ._memory import validate_table_name as _validate_table_name

    _validate_table_name(registry_table)
    ws = _ensure_ws(ws)
    now = time.time() if now is None else now
    try:
        rows = run_sql(
            ws,
            _EXPIRED_REGISTRY_ROWS_SELECT.format(table=registry_table, now=str(now)),
            warehouse_id=warehouse_id,
        )
    except Exception as e:
        # A pre-migration table has no expires_at column — and therefore no
        # expirable rows (every writer migrates before writing one).
        if "UNRESOLVED_COLUMN" in str(e):
            logger.info(
                "Registry table %s predates the routing-ledger columns; no expired rows",
                registry_table,
            )
            return []
        raise RuntimeError(f"agent registry {registry_table}: {e}") from e
    expired = list(rows)
    if expired and apply:
        run_sql(
            ws,
            _RETIRE_EXPIRED_ROWS_UPDATE.format(table=registry_table, now=str(now)),
            warehouse_id=warehouse_id,
        )
        logger.info("Retired %d expired rows in registry table %s", len(expired), registry_table)
    return expired
