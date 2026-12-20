"""Static acceptance checks for a migrated apx-agent project (#1519).

Reads the migrated project's local files only — the plan (``mapping.json``
from ``migrate plan``), ``agent.toml``, ``agent.py`` and ``pyproject.toml`` —
so a finished migration can be verified offline, in CI and by a reviewer,
without touching the project or any workspace.

The checks: every planned tool is bound in the project, the instructions use
the new tool ids (not the old source names), the user API scopes the bindings
need are declared in ``agent.toml``, and the Agent Bricks runtime dependency
is version-pinned. Tools the planner could not map fail the check unless they
were explicitly accepted in ``migrate-accepted.json``. Findings use doctor's
``Check`` shape: FAIL fails the command (exit 1), WARN needs a human look.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any

from .._doctor import Check, Status

CHECKED_PLAN_VERSION = 1
PLAN_FILENAME = "mapping.json"
ACCEPTED_FILENAME = "migrate-accepted.json"

_PLAN = "plan"
_TOOL = "tool"
_INSTRUCTIONS = "instructions"
_AUTH = "auth"
_PIN = "version pin"
_PARITY = "parity"

# Plan target kind -> the user API scopes its binding runs under (the same
# scopes deploy derives from the compiled bindings; docs/tools/overview.md).
_TARGET_SCOPES: dict[str, tuple[str, ...]] = {
    "genie_space": ("genie",),
    "vector_search": ("vector-search",),
    "uc_function": ("sql",),
    "serving_endpoint": ("model-serving",),
    "mcp_service": ("ai-gateway",),
    "web_search": ("ai-gateway",),
}

# databricks-agentbricks with a version constraint, per PEP 508.
_PINNED_AGENTBRICKS = re.compile(r"databricks[-_]agentbricks(\[[^\]]*\])?\s*[=<>~!]")
_AGENTBRICKS_DEP = re.compile(r"databricks[-_]agentbricks(\[|\s|$)")


def check_migrated_project(
    project: Path, plan_path: Path | None = None, *, parity_path: Path | None = None
) -> list[Check]:
    """Check a migrated project against its plan. Offline; reads only.

    ``project`` is the migrated apx-agent project directory; ``plan_path``
    defaults to ``<project>/mapping.json``. ``parity_path`` is the optional
    parity results file from the comparison step. Returns doctor ``Check``
    findings; any FAIL means the migration is not done.
    """
    findings: list[Check] = []
    plan = _load_plan(plan_path if plan_path is not None else project / PLAN_FILENAME, findings)
    accepted = _read_accepted(project, findings)
    toml = _read_agent_toml(project, findings)
    agent_py = _read_text(project / "agent.py")
    if plan is not None:
        findings.extend(_check_tools(plan, accepted, toml or {}, agent_py))
        if toml is not None:
            findings.extend(_check_auth(plan, toml))
    _check_pin(project, findings)
    _check_parity(parity_path, findings)
    return findings


def _load_plan(path: Path, findings: list[Check]) -> dict[str, Any] | None:
    """Read the plan, checking ``plan_format_version`` before anything else."""
    fix = f"Run `apx-agent migrate plan` to write {PLAN_FILENAME}, or pass --plan."
    try:
        parsed = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        findings.append(Check(_PLAN, Status.FAIL, f"cannot read {path}: {exc}", fix))
        return None
    if not isinstance(parsed, dict):
        findings.append(Check(_PLAN, Status.FAIL, f"{path} is not a migrate plan JSON object", fix))
        return None
    version = parsed.get("plan_format_version")
    if version is None:
        findings.append(
            Check(_PLAN, Status.FAIL, f"{path} has no plan_format_version; not a migrate plan", fix)
        )
        return None
    if version != CHECKED_PLAN_VERSION:
        findings.append(
            Check(
                _PLAN,
                Status.FAIL,
                f"plan format version {version!r}; this apx-agent reads version {CHECKED_PLAN_VERSION}",
                "Re-plan with a matching apx-agent version.",
            )
        )
        return None
    return parsed


def _read_accepted(project: Path, findings: list[Check]) -> dict[str, str]:
    """The explicitly accepted unmapped tools: ``{"accepted": [{"source_tool_id", "reason"}]}``.

    A bare list of ids is also read, so a hand-written decision file stays
    small. Anything else is unreadable, which is itself a failure: an
    acceptance the check cannot read is no acceptance.
    """
    path = project / ACCEPTED_FILENAME
    if not path.is_file():
        return {}
    try:
        parsed = json.loads(path.read_text())
    except ValueError as exc:
        findings.append(
            Check(
                _PLAN,
                Status.FAIL,
                f"{ACCEPTED_FILENAME} does not parse: {exc}",
                f'Write {{"accepted": [{{"source_tool_id": "<id>", "reason": "..."}}]}}.',
            )
        )
        return {}
    entries = parsed.get("accepted") if isinstance(parsed, dict) else parsed
    if not isinstance(entries, list):
        findings.append(
            Check(
                _PLAN,
                Status.FAIL,
                f"{ACCEPTED_FILENAME} must be {{\"accepted\": [...]}} or a list of ids",
                f'Write {{"accepted": [{{"source_tool_id": "<id>", "reason": "..."}}]}}.',
            )
        )
        return {}
    out: dict[str, str] = {}
    for entry in entries:
        if isinstance(entry, str):
            out[entry] = ""
        elif isinstance(entry, dict) and entry.get("source_tool_id"):
            reason = entry.get("reason")
            out[str(entry["source_tool_id"])] = reason if isinstance(reason, str) else ""
    return out


def _read_agent_toml(project: Path, findings: list[Check]) -> dict[str, Any] | None:
    """The parsed agent.toml, or ``None`` with a FAIL finding."""
    path = project / "agent.toml"
    if not path.is_file():
        findings.append(
            Check(
                _AUTH,
                Status.FAIL,
                "no agent.toml in the project",
                "Write one — it is the platform's source of truth for [[tools]] bindings and [auth.user].",
            )
        )
        return None
    try:
        return tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as exc:
        findings.append(Check(_AUTH, Status.FAIL, f"agent.toml does not parse: {exc}", "Fix the TOML."))
        return None


def _read_text(path: Path) -> str | None:
    return path.read_text() if path.is_file() else None


def _tool_ids(toml: dict[str, Any]) -> set[str]:
    """The ``[[tools]]`` ids agent.toml declares."""
    return {
        str(entry["id"]) for entry in toml.get("tools") or [] if isinstance(entry, dict) and entry.get("id")
    }


def _row_tool_names(row: dict[str, Any]) -> list[str]:
    """Every tool name one plan row binds: the new tool name plus generated vector search tools."""
    names: list[str] = []
    new = row.get("new_tool_name")
    if isinstance(new, str) and new:
        names.append(new)
    for tool in (row.get("target") or {}).get("vector_search_tools") or []:
        name = tool.get("name") if isinstance(tool, dict) else None
        if isinstance(name, str) and name:
            names.append(name)
    return names


def _bound(name: str, toml_ids: set[str], agent_py: str | None) -> bool:
    """Whether one tool name is bound in the project.

    A binding is a ``[[tools]]`` entry with that id in agent.toml, or a tool
    function / referenced name in agent.py — the two places an apx project
    binds tools. Lexical on purpose: the check never imports the project.
    """
    if name in toml_ids:
        return True
    if agent_py is None:
        return False
    if re.search(rf"\bdef {re.escape(name)}\s*\(", agent_py):
        return True
    return f'"{name}"' in agent_py or f"'{name}'" in agent_py


def _check_tools(
    plan: dict[str, Any], accepted: dict[str, str], toml: dict[str, Any], agent_py: str | None
) -> list[Check]:
    """Binding and unmapped-tool findings, plus the instructions check."""
    findings: list[Check] = []
    toml_ids = _tool_ids(toml)
    old_refs: list[tuple[str, str]] = []
    unused: list[str] = []
    mapped = 0
    for row in plan.get("tools") or []:
        if not isinstance(row, dict):
            continue
        label = str(
            row.get("new_tool_name") or row.get("source_tool_id") or row.get("source_tool_type") or "tool"
        )
        target = row.get("target") or {}
        blockers = [b for b in row.get("blockers") or [] if isinstance(b, dict)]
        names = _row_tool_names(row)
        if target:
            mapped += 1
            unbound = [name for name in names if not _bound(name, toml_ids, agent_py)]
            if unbound:
                findings.append(
                    Check(
                        _TOOL,
                        Status.FAIL,
                        f"{label}: not bound in the project: {', '.join(unbound)}",
                        "Declare each under [[tools]] in agent.toml or define it as a tool in agent.py.",
                    )
                )
            else:
                findings.append(Check(_TOOL, Status.OK, f"{label}: bound ({', '.join(names)})"))
            for blocker in blockers:
                reason = blocker.get("reason")
                findings.append(
                    Check(
                        _TOOL,
                        Status.WARN,
                        f"{label}: pending decision — {reason}",
                        "Settle it before deploy; the binding above is provisional.",
                    )
                )
        elif blockers:
            reason = blockers[0].get("reason")
            if str(row.get("source_tool_id")) in accepted:
                note = accepted[str(row.get("source_tool_id"))]
                detail = f"{label}: unmapped; accepted by decision"
                if reason:
                    detail += f" ({reason})"
                if note:
                    detail += f": {note}"
                findings.append(Check(_TOOL, Status.WARN, detail, "Wire it by hand before deploy."))
            else:
                findings.append(
                    Check(
                        _TOOL,
                        Status.FAIL,
                        f"{label}: unmapped ({reason or 'needs a decision'})",
                        f"Wire it by hand, or record the decision in {ACCEPTED_FILENAME}: "
                        '{"accepted": [{"source_tool_id": "<id>", "reason": "..."}]}.',
                    )
                )
        new = row.get("new_tool_name")
        if not (isinstance(new, str) and new):
            continue
        for old in (row.get("source_name"), row.get("source_tool_id")):
            if isinstance(old, str) and old and old != new:
                old_refs.append((old, new))
        if agent_py is not None and not any(
            re.search(rf"(?<![\w/-]){re.escape(name)}(?![\w/-])", agent_py) for name in names
        ):
            unused.append(new)

    if mapped and agent_py is None:
        findings.append(
            Check(_INSTRUCTIONS, Status.WARN, "no agent.py in the project; instructions not checked",
                  "Run this against the project directory that holds agent.py.")
        )
    old_hits = 0
    for old, new in old_refs:
        if agent_py is not None and re.search(rf"(?<![\w/-]){re.escape(old)}(?![\w/-])", agent_py):
            old_hits += 1
            findings.append(
                Check(
                    _INSTRUCTIONS,
                    Status.FAIL,
                    f"instructions still reference {old!r} instead of {new!r}",
                    f"Replace {old!r} with {new!r} in the instructions.",
                )
            )
    for new in unused:
        findings.append(
            Check(_INSTRUCTIONS, Status.WARN, f"instructions never mention {new!r}",
                  "Check the instructions actually use the new tool.")
        )
    if mapped and agent_py is not None and not old_hits and not unused:
        findings.append(Check(_INSTRUCTIONS, Status.OK, "instructions use the new tool ids"))
    return findings


def _needed_scopes(row: dict[str, Any]) -> set[str]:
    """The user API scopes one plan row's binding runs under."""
    target = row.get("target") or {}
    kind = target.get("kind")
    if kind == "document_tools":
        scopes: set[str] = set()
        if target.get("genie_agent"):
            scopes.add("genie")
        if target.get("vector_search_tools"):
            scopes.add("vector-search")
        return scopes
    if not isinstance(kind, str):
        return set()
    return set(_TARGET_SCOPES.get(kind, ()))


def _check_auth(plan: dict[str, Any], toml: dict[str, Any]) -> list[Check]:
    """Whether [auth.user] declares every user API scope the plan's bindings need."""
    needed: set[str] = set()
    for row in plan.get("tools") or []:
        if isinstance(row, dict):
            needed |= _needed_scopes(row)
    if not needed:
        return [Check(_AUTH, Status.OK, "no user API scopes needed by the plan")]
    auth = (toml.get("auth") or {}).get("user") or {}
    declared = {str(scope) for scope in auth.get("additional_api_scopes") or []}
    missing = sorted(needed - declared)
    if not auth.get("required"):
        return [
            Check(
                _AUTH,
                Status.FAIL,
                f"[auth.user] required is not true but the bindings run as the user ({', '.join(sorted(needed))})",
                "Set [auth.user] required = true in agent.toml.",
            )
        ]
    if missing:
        return [
            Check(
                _AUTH,
                Status.FAIL,
                f"user API scopes not declared: {', '.join(missing)}",
                "Add them to [auth.user] additional_api_scopes in agent.toml.",
            )
        ]
    return [Check(_AUTH, Status.OK, f"auth scopes set: {', '.join(sorted(needed))}")]


def _check_pin(project: Path, findings: list[Check]) -> None:
    """Whether the project pins the Agent Bricks runtime it was migrated against."""
    path = project / "pyproject.toml"
    try:
        data = tomllib.loads(path.read_text())
    except OSError:
        findings.append(
            Check(
                _PIN,
                Status.FAIL,
                "no pyproject.toml in the project",
                "Add one declaring a pinned databricks-agentbricks dependency.",
            )
        )
        return
    except tomllib.TOMLDecodeError as exc:
        findings.append(Check(_PIN, Status.FAIL, f"pyproject.toml does not parse: {exc}", "Fix the TOML."))
        return
    dependencies = (data.get("project") or {}).get("dependencies") or []
    dep = next(
        (d for d in dependencies if isinstance(d, str) and _AGENTBRICKS_DEP.match(d.strip())),
        None,
    )
    if dep is None:
        findings.append(
            Check(
                _PIN,
                Status.FAIL,
                "no databricks-agentbricks dependency",
                "Add databricks-agentbricks[langgraph] to [project] dependencies in pyproject.toml.",
            )
        )
    elif _PINNED_AGENTBRICKS.search(dep):
        findings.append(Check(_PIN, Status.OK, f"version pin present: {dep.strip()}"))
    else:
        findings.append(
            Check(
                _PIN,
                Status.FAIL,
                f"databricks-agentbricks is not version-pinned ({dep.strip()})",
                'Pin it, e.g. "databricks-agentbricks[langgraph]>=0.9.0,<0.14".',
            )
        )


def _check_parity(parity_path: Path | None, findings: list[Check]) -> None:
    """Parity results are optional input; their absence or a bad result is a WARN, not a failure."""
    if parity_path is None:
        findings.append(
            Check(
                _PARITY,
                Status.WARN,
                "no parity results provided",
                "Run the parity comparison against the source agent before cutover.",
            )
        )
        return
    try:
        parsed = json.loads(parity_path.read_text())
    except (OSError, ValueError) as exc:
        findings.append(
            Check(_PARITY, Status.WARN, f"parity results unreadable: {exc}",
                  "Check the parity results file, or omit --parity.")
        )
        return
    status = parsed.get("status") if isinstance(parsed, dict) else None
    if status == "pass":
        findings.append(Check(_PARITY, Status.OK, "parity results pass"))
    else:
        findings.append(
            Check(
                _PARITY,
                Status.WARN,
                f"parity status {status!r}",
                "Review the parity results before cutover.",
            )
        )
