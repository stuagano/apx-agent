"""Hand orchestration to a Databricks supervisor: plan and generate (#1325).

``apx-agent handoff plan`` shows what a supervisor built from the agent's
declared Genie spaces would look like — one ``genie_space`` tool per space,
routed on each space's description — before anything is created.
``apx-agent handoff generate --create`` creates it: the supervisor (through
:func:`apx_agent.create_supervisor_agent`) and one tool per space (through
:func:`apx_agent.publish_genie_space_to_supervisor`). Generation is
idempotent: existing tools are matched by their stable tool-ID slug, created
when missing, updated when the description changed, and never deleted.

The inventory comes from :func:`apx_agent._genie_access.collect_genie_inventory`
(agent.toml ``genie_agent`` bindings, the Python factories, ``DataAgent``,
YAML) — the same set doctor checks. Genie One bindings are workspace-wide:
they have no single space and are listed as not hand-off-able as a space
tool. Unresolved space IDs are listed, not guessed.

Nothing here writes to ``agent.toml`` or adds keys to it. The supervisor ID
is reused from ``[tool.apx.deploy] supervisor_id`` when set, and a new one is
saved by the CLI the way ``supervisor create`` saves it.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable

from ._genie_access import SpaceBinding, collect_genie_inventory

if TYPE_CHECKING:
    from ._resources import ResourceSpec

logger = logging.getLogger(__name__)

# Attribute names as constants: the no-getattr-literal lint bans literal
# attribute names in new files.
_A_TITLE = "title"
_A_DESCRIPTION = "description"
_A_SERIALIZED_SPACE = "serialized_space"
_A_TOOL_ID = "tool_id"
_A_GENIE_SPACE = "genie_space"
_A_USER_NAME = "user_name"
_A_ID = "id"
_A_SUPERVISOR_AGENT_ID = "supervisor_agent_id"


@dataclass(frozen=True)
class HandoffToolPlan:
    """One ``genie_space`` tool ``generate`` would create on the supervisor."""

    tool_id: str
    space_id: str
    title: str | None
    description: str
    proposed: bool  # True when the description is proposed, not the space's own
    origin: str


@dataclass(frozen=True)
class SpaceSummary:
    """What the plan knows about one declared space."""

    binding: SpaceBinding
    title: str | None
    description: str | None
    own_text: str | None  # the space's instruction text, when readable
    error: str | None  # set when the space could not be read at all


@dataclass(frozen=True)
class AccessFinding:
    """The invoking user's access verdict for one space (#1316 checks)."""

    space_id: str
    status: str  # "ok" | "warn" | "fail" | "unknown"
    detail: str


@dataclass(frozen=True)
class HandoffPlan:
    """Everything ``handoff plan`` prints and ``handoff generate`` consumes."""

    supervisor_name: str
    supervisor_description: str
    supervisor_instructions: str
    tools: tuple[HandoffToolPlan, ...]
    spaces: tuple[SpaceSummary, ...]
    findings: tuple[AccessFinding, ...]
    genie_one: tuple[str, ...]
    unresolved: tuple[str, ...]
    principal: str | None  # the invoking user the findings were checked for


@dataclass(frozen=True)
class ToolSyncOutcome:
    """What one planned tool became on the supervisor."""

    action: str  # "created" | "updated" | "unchanged" | "conflict"
    tool: HandoffToolPlan
    detail: str | None = None


@dataclass(frozen=True)
class GenerateResult:
    """The supervisor ``generate`` used and what it did to its tools."""

    supervisor_id: str
    supervisor_created: bool
    outcomes: tuple[ToolSyncOutcome, ...]


class HandoffError(RuntimeError):
    """A handoff step cannot run; the message says what to fix."""


# ---------------------------------------------------------------------------
# Space reading
# ---------------------------------------------------------------------------


def _read_space_summary(ws: Any, binding: SpaceBinding) -> SpaceSummary:
    """Title, description and instruction text for one space. Never raises."""
    space: Any = None
    error: str | None = None
    try:
        space = ws.genie.get_space(binding.space_id, include_serialized_space=True)
    except Exception as exc:  # noqa: BLE001 — a plan reports, never raises
        try:
            space = ws.genie.get_space(binding.space_id)
        except Exception as exc2:  # noqa: BLE001 — unreadable either way
            error = f"{type(exc2).__name__}: {str(exc2)[:120]}"
            logger.debug("handoff plan: could not read space %s (%s)", binding.space_id, exc)
    if space is None:
        # Both reads failed; ``error`` is always set on this path.
        return SpaceSummary(binding, None, None, None, error)
    title = getattr(space, _A_TITLE, None)
    description = getattr(space, _A_DESCRIPTION, None)
    return SpaceSummary(
        binding,
        title if isinstance(title, str) and title else None,
        description if isinstance(description, str) and description.strip() else None,
        _own_text(space),
        None,
    )


def _own_text(space: Any) -> str | None:
    """The space's first instruction text, when the serialized space carries one."""
    serialized = getattr(space, _A_SERIALIZED_SPACE, None)
    if not isinstance(serialized, str) or not serialized:
        return None
    try:
        doc = json.loads(serialized)
    except ValueError:
        return None
    instructions = doc.get("instructions") if isinstance(doc, dict) else None
    items = instructions.get("text_instructions") if isinstance(instructions, dict) else None
    if not isinstance(items, list):
        return None
    for item in items:
        content = item.get("content") if isinstance(item, dict) else None
        if isinstance(content, str) and content.strip():
            return " ".join(content.split())
    return None


def _propose_description(summary: SpaceSummary) -> str:
    """A routing description proposed from the title and the space's own text."""
    subject = summary.title if summary.title is not None else f"space {summary.binding.space_id}"
    if summary.own_text is not None:
        snippet = summary.own_text[:200]
        return f"{subject} — {snippet}"
    return f"Answers natural-language questions about {subject}."


# ---------------------------------------------------------------------------
# The plan
# ---------------------------------------------------------------------------


def _slug_tool_id(space_id: str, title: str | None) -> str:
    """A stable tool-ID slug for one space: title-based when readable."""
    from ._publish import _slug  # noqa: PLC0415

    if title is not None:
        return _slug(f"genie_{title}")
    return _slug(f"genie_{space_id}")


def _default_instructions(name: str, tools: tuple[HandoffToolPlan, ...]) -> str:
    lines = [
        f"You are {name}. Route each user question to the Genie space tool whose "
        "description best matches it. Ask a clarifying question when no space fits, "
        "instead of guessing.",
        "",
        "Spaces:",
    ]
    lines.extend(f"- {tool.tool_id}: {tool.description}" for tool in tools)
    return "\n".join(lines)


def _access_finding(ws: Any, summary: SpaceSummary, principal: str) -> AccessFinding:
    """The invoking user's access verdict for one space, via the #1316 check."""
    from ._genie_access import inspect_space  # noqa: PLC0415

    binding = summary.binding
    report = inspect_space(ws, SpaceBinding(binding.space_id, "user", binding.origin), principal)
    if report.space_missing:
        return AccessFinding(binding.space_id, "fail", f"space {binding.space_id} does not exist")
    if report.unreadable is not None:
        return AccessFinding(
            binding.space_id, "unknown", f"could not read the space ({report.unreadable})"
        )
    if report.missing:
        detail = f"missing: {'; '.join(report.missing)}"
        if report.unverifiable:
            detail += f"; unverified: {', '.join(report.unverifiable)}"
        return AccessFinding(binding.space_id, "fail", detail)
    if report.unverifiable or report.definition_unverified:
        unverified = list(report.unverifiable)
        if report.definition_unverified:
            unverified.append("tables and volumes (no serialized_space)")
        return AccessFinding(
            binding.space_id, "warn", f"unverified: {', '.join(unverified)}"
        )
    return AccessFinding(
        binding.space_id, "ok",
        "CAN RUN on the space, CAN USE on its warehouse, and read access to its data",
    )


def _calling_user(ws: Any) -> str | None:
    """The identity running the CLI, or None when it cannot be resolved."""
    try:
        name = getattr(ws.current_user.me(), _A_USER_NAME, None)
    except Exception:  # noqa: BLE001 — findings are then reported as unknown
        return None
    return name if isinstance(name, str) and name else None


def build_handoff_plan(
    project_root: Path | None,
    *,
    ws: Any,
    agent: Any = None,
    user_specs: Iterable["ResourceSpec"] = (),
    service_specs: Iterable["ResourceSpec"] = (),
    name: str | None = None,
    description: str | None = None,
    instructions: str | None = None,
    check_access: bool = True,
) -> HandoffPlan:
    """The supervisor and tools ``handoff generate`` would create. Creates nothing.

    One tool per statically declared space (deduplicated by space ID — a
    space declared for both the app and the user identity becomes one
    tool). A space with an empty description is flagged and given a proposed
    description, marked as proposed, because the supervisor routes on
    descriptions. When ``check_access`` is set, each space is checked for
    the invoking user with the #1316 access checks and the findings ride
    along on the plan.
    """
    inventory = collect_genie_inventory(
        project_root, user_specs=user_specs, service_specs=service_specs, agent=agent
    )

    seen: set[str] = set()
    spaces: list[SpaceSummary] = []
    for binding in inventory.spaces:
        if binding.space_id in seen:
            continue
        seen.add(binding.space_id)
        spaces.append(_read_space_summary(ws, binding))

    tools: list[HandoffToolPlan] = []
    for summary in spaces:
        if summary.error is not None:
            continue  # unreadable spaces are listed on the plan, not turned into tools
        if summary.description is not None:
            text, proposed = summary.description, False
        else:
            text, proposed = _propose_description(summary), True
        tools.append(
            HandoffToolPlan(
                tool_id=_slug_tool_id(summary.binding.space_id, summary.title),
                space_id=summary.binding.space_id,
                title=summary.title,
                description=text,
                proposed=proposed,
                origin=summary.binding.origin,
            )
        )

    supervisor_name = name if name is not None else "Genie supervisor"
    supervisor_description = (
        description
        if description is not None
        else f"Routes questions to {len(tools)} Genie space(s) handed off from this agent."
    )
    supervisor_instructions = (
        instructions
        if instructions is not None
        else _default_instructions(supervisor_name, tuple(tools))
    )

    principal: str | None = None
    findings: list[AccessFinding] = []
    if check_access:
        principal = _calling_user(ws)
        for summary in spaces:
            if summary.error is not None:
                findings.append(
                    AccessFinding(summary.binding.space_id, "unknown", summary.error)
                )
            elif principal is None:
                findings.append(
                    AccessFinding(
                        summary.binding.space_id, "unknown",
                        "the calling user could not be resolved; access is unverified",
                    )
                )
            else:
                findings.append(_access_finding(ws, summary, principal))

    return HandoffPlan(
        supervisor_name=supervisor_name,
        supervisor_description=supervisor_description,
        supervisor_instructions=supervisor_instructions,
        tools=tuple(tools),
        spaces=tuple(spaces),
        findings=tuple(findings),
        genie_one=inventory.genie_one,
        unresolved=inventory.unresolved,
        principal=principal,
    )


# ---------------------------------------------------------------------------
# Generation (create missing, update changed, never delete)
# ---------------------------------------------------------------------------


def _existing_tools(ws: Any, supervisor_id: str) -> dict[str, Any]:
    """The supervisor's current tools, keyed by tool ID."""
    existing: dict[str, Any] = {}
    parent = f"supervisor-agents/{supervisor_id}"
    for tool in ws.supervisor_agents.list_tools(parent=parent):
        tool_id = getattr(tool, _A_TOOL_ID, None) or getattr(tool, _A_ID, None)
        if isinstance(tool_id, str) and tool_id:
            existing[tool_id] = tool
    return existing


def _tool_space_id(tool: Any) -> str | None:
    spec = getattr(tool, _A_GENIE_SPACE, None)
    space_id = getattr(spec, _A_ID, None) if spec is not None else None
    return space_id if isinstance(space_id, str) and space_id else None


def _update_tool_description(ws: Any, supervisor_id: str, planned: HandoffToolPlan) -> None:
    """PATCH the one mutable field of a genie_space tool: its description."""
    from google.protobuf.field_mask_pb2 import FieldMask  # noqa: PLC0415

    from ._publish import _load_supervisor_sdk  # noqa: PLC0415

    sdk = _load_supervisor_sdk()
    GenieSpace = getattr(sdk, "GenieSpace", None)  # noqa: N806
    if GenieSpace is None:
        from ._publish import _GENIE_SPACE_TOOL_MISSING  # noqa: PLC0415

        raise ImportError(_GENIE_SPACE_TOOL_MISSING)
    tool = sdk.Tool(
        tool_type="genie_space",
        genie_space=GenieSpace(id=planned.space_id),
        description=planned.description,
    )
    ws.supervisor_agents.update_tool(
        name=f"supervisor-agents/{supervisor_id}/tools/{planned.tool_id}",
        tool=tool,
        update_mask=FieldMask(paths=["description"]),
    )


def sync_genie_tools(ws: Any, supervisor_id: str, tools: tuple[HandoffToolPlan, ...]) -> list[ToolSyncOutcome]:
    """Reconcile the planned tools with the supervisor. Never deletes.

    A planned tool ID that is absent is created through
    :func:`publish_genie_space_to_supervisor`. One that exists with the same
    space and description is left unchanged. One whose description changed
    is updated in place. A tool ID that exists with a different (or
    unreadable) space is a conflict: tool specs are immutable, and the
    helper never deletes, so it is reported and skipped.
    """
    from ._publish import publish_genie_space_to_supervisor  # noqa: PLC0415

    existing = _existing_tools(ws, supervisor_id)
    outcomes: list[ToolSyncOutcome] = []
    for planned in tools:
        current = existing.get(planned.tool_id)
        if current is None:
            publish_genie_space_to_supervisor(
                supervisor_agent_id=supervisor_id,
                space_id=planned.space_id,
                description=planned.description,
                tool_id=planned.tool_id,
                ws=ws,
            )
            outcomes.append(ToolSyncOutcome("created", planned))
            continue
        current_space = _tool_space_id(current)
        if current_space != planned.space_id:
            outcomes.append(
                ToolSyncOutcome(
                    "conflict", planned,
                    f"tool_id {planned.tool_id!r} exists with space "
                    f"{current_space if current_space is not None else '(unreadable)'}; "
                    "tool specs cannot be updated and tools are never deleted — "
                    "resolve it in the Databricks UI",
                )
            )
            continue
        current_description = getattr(current, _A_DESCRIPTION, None)
        if current_description == planned.description:
            outcomes.append(ToolSyncOutcome("unchanged", planned))
            continue
        _update_tool_description(ws, supervisor_id, planned)
        outcomes.append(ToolSyncOutcome("updated", planned))
    return outcomes


def generate_handoff(
    plan: HandoffPlan,
    *,
    ws: Any,
    supervisor_id: str | None = None,
) -> GenerateResult:
    """Create the supervisor (when needed) and sync its ``genie_space`` tools.

    ``supervisor_id`` reuses an existing supervisor (verified to exist);
    when omitted, one is created from the plan's name, description and
    instructions and its ID is returned for the CLI to save.
    """
    from ._publish import create_supervisor_agent  # noqa: PLC0415

    created = False
    if supervisor_id is None:
        result = create_supervisor_agent(
            display_name=plan.supervisor_name,
            description=plan.supervisor_description,
            instructions=plan.supervisor_instructions,
            ws=ws,
        )
        supervisor_id = (
            getattr(result, _A_SUPERVISOR_AGENT_ID, None)
            or getattr(result, _A_ID, None)
            or (result.get(_A_SUPERVISOR_AGENT_ID) or result.get(_A_ID) if isinstance(result, dict) else None)
        )
        if not isinstance(supervisor_id, str) or not supervisor_id:
            raise HandoffError(
                "the supervisor was created but its ID could not be read from the response"
            )
        created = True
    else:
        try:
            ws.supervisor_agents.get_supervisor_agent(name=f"supervisor-agents/{supervisor_id}")
        except Exception as exc:  # noqa: BLE001 — surfaced as a clear handoff error
            raise HandoffError(
                f"supervisor {supervisor_id} could not be read ({type(exc).__name__}: "
                f"{str(exc)[:120]}). Create one with `apx-agent handoff generate --create` "
                "without a saved supervisor_id, or fix the saved ID."
            ) from exc

    outcomes = sync_genie_tools(ws, supervisor_id, plan.tools)
    return GenerateResult(supervisor_id, created, tuple(outcomes))
