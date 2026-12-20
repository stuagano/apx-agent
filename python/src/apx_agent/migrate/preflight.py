"""Read-only preflight for a Supervisor Agent migration (#1522).

Every check reads: the supervisor record, each of its tools, and the Apps,
SQL warehouse and model-service prerequisites of the target workspace.
Nothing here creates, updates or deletes any workspace object, so checking a
production supervisor is always safe.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

from .._doctor import (
    Check,
    Status,
    check_databricks_auth,
    check_databricks_workspace,
    check_model_service,
)
from .._llm import model_service_name

SUPERVISOR_PREFIX = "supervisor-agents/"
DEFAULT_MIGRATE_MODEL = "databricks-claude-sonnet-4-6"
PROMPT_FILENAME = "migrate-preflight-prompt.md"

_SKIP_DETAIL = "skipped — fix Databricks auth first"


def supervisor_resource_name(supervisor_id: str) -> str:
    """Full resource name from a bare id or an existing ``supervisor-agents/`` name."""
    value = supervisor_id.strip().rstrip("/")
    if value.startswith(SUPERVISOR_PREFIX):
        return value
    return SUPERVISOR_PREFIX + value


@dataclasses.dataclass(frozen=True)
class _Read:
    """One read-only probe: the checks it produced and what it managed to read."""

    checks: tuple[Check, ...]
    record: Any | None = None
    tools: tuple[Any, ...] | None = None


@dataclasses.dataclass(frozen=True)
class PreflightReport:
    """Everything one preflight run learned. ``ok`` gates the coding-agent prompt."""

    supervisor: str
    checks: tuple[Check, ...]
    prompt_path: Path | None = None

    @property
    def ok(self) -> bool:
        # A SKIP means readiness was never confirmed (no auth), so a prompt
        # must not go out; a WARN is inconclusive, not a confirmed blocker.
        return all(check.status in (Status.OK, Status.WARN) for check in self.checks)


def _short(exc: BaseException) -> str:
    """One-line reason from an SDK exception, without dumping its whole body."""
    return f"{type(exc).__name__}: {str(exc)[:160]}"


def _client(ws: Any | None) -> Any:
    """The workspace client to probe with, built from the environment when not injected."""
    if ws is not None:
        return ws
    from databricks.sdk import WorkspaceClient

    return WorkspaceClient()


def _check_supervisor(ws: Any, name: str, *, auth_ok: bool) -> _Read:
    """GET the supervisor record — the access check for the supervisor itself."""
    label = f"Supervisor ({name})"
    if not auth_ok:
        return _Read((Check(label, Status.SKIP, _SKIP_DETAIL, None),))
    try:
        record = ws.supervisor_agents.get_supervisor_agent(name=name)
    except Exception as exc:  # noqa: BLE001 — a failed read is the finding
        return _Read((Check(
            label, Status.FAIL,
            f"could not read the supervisor record ({_short(exc)})",
            "Confirm the supervisor ID, and ask its owner for CAN_QUERY on it — "
            "the migration exports this record.",
        ),))
    detail = "record readable"
    if isinstance(record.display_name, str) and record.display_name:
        detail = f"{record.display_name!r} readable"
    if isinstance(record.endpoint_name, str) and record.endpoint_name:
        detail += f"; serving endpoint {record.endpoint_name}"
    return _Read((Check(label, Status.OK, detail, None),), record=record)


def _check_tools(ws: Any, name: str, *, auth_ok: bool) -> _Read:
    """List the supervisor's tools, then GET each one — per-tool access."""
    label = "Supervisor tools"
    if not auth_ok:
        return _Read((Check(label, Status.SKIP, _SKIP_DETAIL, None),))
    try:
        tools = tuple(ws.supervisor_agents.list_tools(parent=name))
    except Exception as exc:  # noqa: BLE001
        return _Read((Check(
            label, Status.FAIL,
            f"could not list the supervisor's tools ({_short(exc)})",
            f"Tool access is granted through the supervisor: ask its owner for "
            f"CAN_QUERY on {name}.",
        ),))
    if not tools:
        return _Read((Check(
            label, Status.WARN,
            "no tools declared — the migrated agent would be chat-only",
            None,
        ),))
    checks: list[Check] = []
    for tool in tools:
        tool_id = tool.tool_id or tool.name or "unnamed"
        try:
            ws.supervisor_agents.get_tool(name=tool.name)
        except Exception as exc:  # noqa: BLE001
            checks.append(Check(
                f"Tool {tool_id}", Status.FAIL,
                f"{tool.tool_type} tool could not be read ({_short(exc)})",
                f"Ask the supervisor's owner for CAN_QUERY on {name}, or remove "
                f"{tool_id} from the supervisor before migrating.",
            ))
            continue
        checks.append(Check(f"Tool {tool_id}", Status.OK, f"{tool.tool_type} tool readable", None))
    return _Read(tuple(checks), tools=tools)


def _check_apps(ws: Any, *, auth_ok: bool) -> _Read:
    """The migrated project deploys as a Databricks App, so Apps must be enabled.

    Unlike the doctor's soft check, a confirmed-disabled Apps is a FAIL here:
    it blocks the migration target, not just one deploy path.
    """
    label = "Databricks Apps"
    if not auth_ok:
        return _Read((Check(label, Status.SKIP, _SKIP_DETAIL, None),))
    try:
        next(iter(ws.apps.list()), None)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).lower()
        if "404" in msg or "feature" in msg or "disabled" in msg or "not available" in msg:
            return _Read((Check(
                label, Status.FAIL,
                "Apps is not enabled in this workspace",
                "Ask a workspace admin to enable Databricks Apps — the migrated "
                "project deploys as an App.",
            ),))
        return _Read((Check(
            label, Status.WARN, f"could not confirm Apps is enabled ({_short(exc)})", None,
        ),))
    return _Read((Check(label, Status.OK, "enabled in this workspace", None),))


def _check_warehouse(ws: Any, *, auth_ok: bool) -> _Read:
    """Genie and other data tools behind the migrated agent query through a SQL warehouse."""
    label = "SQL warehouse"
    if not auth_ok:
        return _Read((Check(label, Status.SKIP, _SKIP_DETAIL, None),))
    try:
        warehouses = list(ws.warehouses.list())
    except Exception as exc:  # noqa: BLE001
        return _Read((Check(
            label, Status.WARN, f"could not list warehouses ({_short(exc)})", None,
        ),))
    if not warehouses:
        return _Read((Check(
            label, Status.FAIL,
            "no SQL warehouse in this workspace",
            "Create one in the Databricks UI (SQL Warehouses) or ask an admin — "
            "Genie and other data tools need a warehouse to query through.",
        ),))
    return _Read((Check(label, Status.OK, f"{len(warehouses)} available", None),))


def _check_model(ws: Any, model: str, *, auth_ok: bool) -> _Read:
    """The migrated agent declares a chat model routed through UC AI Gateway."""
    label = f"Model service ({model})"
    if not auth_ok:
        return _Read((Check(label, Status.SKIP, _SKIP_DETAIL, None),))
    service = model_service_name(model)
    if service is None:
        return _Read((Check(
            label, Status.WARN,
            f"{model!r} is not a model-service name; the migrated agent must "
            "declare a usable chat model",
            "Use a databricks-* foundation endpoint or a catalog.schema.service "
            "name from Unity Gateway.",
        ),))
    return _Read((check_model_service(service, ws, label),))


def build_prompt(name: str, record: Any | None, tools: tuple[Any, ...] | None) -> str:
    """The filled-in coding-agent prompt a passing preflight writes."""
    head = f"Supervisor: {name}"
    if record is not None and isinstance(record.display_name, str) and record.display_name:
        head += f" ({record.display_name})"
    lines = ["Migrate a Databricks Supervisor Agent to an apx-agent project.", "", head]
    if record is not None and isinstance(record.instructions, str) and record.instructions.strip():
        lines += ["", "Declared instructions:", "", record.instructions.strip()]
    if tools:
        lines += ["", "Tools to map:", ""]
        for tool in tools:
            tool_id = tool.tool_id or tool.name or "unnamed"
            lines.append(f"- {tool_id} ({tool.tool_type})")
    lines += [
        "",
        "The preflight passed: auth, supervisor and tool access, and the Apps, "
        "warehouse and model prerequisites all check out. Continue the migration "
        "in order:",
        "",
        "1. Export the definition read-only (`apx-agent migrate export-supervisor`).",
        "2. Plan the tool mapping into an apx-agent project (`apx-agent migrate plan`).",
        "3. Apply the plan, then run the acceptance checks and the parity comparison.",
        "",
        "Follow the bundled skill apx_agent/_skills/migrate-agent-bricks/SKILL.md "
        "(inside your installed apx-agent package) for the full procedure, "
        "decisions and pitfalls.",
        "",
        "Treat the source supervisor and its tools as read-only at every step.",
    ]
    return "\n".join(lines) + "\n"


def write_prompt(path: Path, text: str) -> Path:
    """Write the prompt file, refusing to write through a symlink."""
    if path.is_symlink():
        raise ValueError(f"refusing to write a symlinked {path}")
    path.write_text(text)
    return path


def run_preflight(
    supervisor: str,
    *,
    ws: Any | None = None,
    model: str = DEFAULT_MIGRATE_MODEL,
    output: Path | None = None,
) -> PreflightReport:
    """Run the migration preflight, read-only; write the prompt only when all checks pass.

    ``ws`` injects the workspace client (tests); without it one is built from
    the environment. Every probe is a read, so checking a production
    supervisor never changes it.
    """
    name = supervisor_resource_name(supervisor)
    auth = check_databricks_auth()
    auth_ok = auth.status is Status.OK
    checks: list[Check] = [auth, check_databricks_workspace(auth_ok=auth_ok)]
    record: Any | None = None
    tools: tuple[Any, ...] | None = None
    if auth_ok:
        client = _client(ws)
        supervisor_read = _check_supervisor(client, name, auth_ok=True)
        checks.extend(supervisor_read.checks)
        record = supervisor_read.record
        tools_read = _check_tools(client, name, auth_ok=True)
        checks.extend(tools_read.checks)
        tools = tools_read.tools
        checks.extend(_check_apps(client, auth_ok=True).checks)
        checks.extend(_check_warehouse(client, auth_ok=True).checks)
        checks.extend(_check_model(client, model, auth_ok=True).checks)
    report = PreflightReport(supervisor=name, checks=tuple(checks))
    if report.ok and record is not None:
        prompt_path = write_prompt(output or Path(PROMPT_FILENAME), build_prompt(name, record, tools))
        return dataclasses.replace(report, prompt_path=prompt_path)
    return report
