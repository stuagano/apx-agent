"""Offline application of a reviewed migrate plan into an apx-agent project (#1518).

Reads the plan dict ``migrate plan`` wrote (``mapping.json``, plan format 1,
see docs/design/migrate-plan-format.md) and writes it into an existing apx
scaffold: the rewritten instructions, the generated Knowledge Assistant
document tools and the turn limit go into ``agent.py``'s agent declaration,
the platform bindings into ``agent.toml`` ``[[tools]]``, and the generated
Genie Agent as a pushable ``genie-spaces/<name>.json``. The user API scopes
the wired tools need are declared in ``[auth.user]`` with ``required = true``,
so the migrated agent works on first run.

A plan with unresolved blockers is refused: the human decision comes first,
never a half-applied migration. Every anchor is validated and every write is
rendered before anything lands, so a failed apply never leaves a half-migrated
project. Each write is checked against current content, so a rerun with the
same plan changes nothing, and anything apply does not own — comments,
ordering and spacing in agent.toml, other arguments of the agent declaration —
survives.

Apply is offline and writes only the target project. Bindings whose target
does not exist yet (a Genie Agent no one has created, a nested agent with no
deployed URL) are written as far as possible and reported as pending, with the
exact command or plan field that completes them on a rerun.
"""

from __future__ import annotations

import ast
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .._agent_toml import load_agent_toml, union_agent_toml_scopes
from .._genie_space_as_code import (
    GenieSpaceConfig,
    GenieSpaceConfigError,
    dump_config,
    load_config,
    validate_serialized_space,
)

SUPPORTED_PLAN_VERSION = 1

#: A migrated agent carries Genie agent-mode document tools that poll
#: (ask → poll → query_result) plus the other bindings; 20 leaves room for
#: multi-tool turns where the default cap of 10 does not.
MIGRATED_MAX_ITERATIONS = 20

#: Where apply writes the generated Genie Agent as code, ready for
#: ``apx-agent genie-space push``.
GENIE_SPACES_DIR = "genie-spaces"

_AGENT_TOML = "agent.toml"
_AGENT_PY = "agent.py"

# The chat model of a durable agent goes through Unity Gateway (#1267), so its
# user API scope is always declared; the other scopes reuse the canonical
# resource kind → scope map (``_KIND_TO_SCOPE``) instead of duplicating it.
_BASE_SCOPE = "ai-gateway"

_TOOL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_AGENT_ASSIGN = re.compile(r"^agent\s*=\s*")
_AGENT_IMPORT = re.compile(r"^from apx_agent import (?P<names>.+?)\s*$")
_AUTH_USER_HEADER = re.compile(r"^\s*\[\s*auth\.user\s*\]\s*(#.*)?$")
_REQUIRED_KEY = re.compile(r"^\s*required\s*=")
_STAR_PLATFORM = "*platform_tools("

# agent.py keyword arguments apply owns; every other argument of the
# declaration is preserved verbatim across applies. instructions is owned
# only when the plan carries a non-empty one (see _render_agent_py).
_OWNED_KWARGS = ("tools", "max_iterations", "sub_agents")


@dataclass
class ApplyOutcome:
    """What one apply run changed, and what still needs a human or a live step."""

    changes: list[str] = field(default_factory=list)
    pending: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Binding:
    """One ``[[tools]]`` row to declare in agent.toml with user auth."""

    tool_id: str
    kind: str  # genie_agent | uc_function | mcp
    coordinate: str  # "space_id" | "function" | "service"
    value: str


@dataclass
class _GenieFile:
    """One generated Genie Agent as code, and the file's state on disk."""

    name: str
    config: GenieSpaceConfig
    existing: GenieSpaceConfig | None = None  # what the file carries now, when valid


@dataclass
class _AgentLine:
    """The ``agent = ...`` declaration and the line index it sits on."""

    call: ast.Call
    line_index: int


@dataclass
class _ToolElements:
    """The literal tools list's own elements, and the platform ids it star-refs."""

    elements: list[str] = field(default_factory=list)
    platform: set[str] = field(default_factory=set)


@dataclass
class _Writes:
    """Everything one apply pass will write, rendered before anything lands."""

    agent_py: str | None = None
    bindings: list[_Binding] = field(default_factory=list)
    genie_files: list[_GenieFile] = field(default_factory=list)
    scopes: set[str] = field(default_factory=set)
    user_auth: bool = False
    pending: list[str] = field(default_factory=list)


def apply_plan(plan: dict[str, Any], project_root: Path) -> ApplyOutcome:
    """Write one reviewed plan into the apx scaffold at *project_root*.

    Purely offline: reads the plan and the project files, writes the project,
    calls nothing. Raises ValueError naming every problem — unsupported plan
    version, unresolved blockers, a missing anchor — before any write, so a
    failed apply never leaves the project half-migrated. Returns the changes
    made this run and the pending steps that complete the remaining bindings.
    """
    _validate_plan(plan)
    _validate_project(project_root)
    writes = _plan_writes(plan, project_root)
    outcome = ApplyOutcome()
    _write_bindings(project_root, writes, outcome)
    _write_auth(project_root, writes, outcome)
    _write_agent_py(project_root, writes, outcome)
    _write_genie_configs(project_root, writes, outcome)
    outcome.pending = writes.pending
    return outcome


# ---------------------------------------------------------------------------
# Validation — every check runs before any write
# ---------------------------------------------------------------------------


def _validate_plan(plan: dict[str, Any]) -> None:
    version = plan.get("plan_format_version")
    if version != SUPPORTED_PLAN_VERSION:
        raise ValueError(
            f"plan_format_version {version!r}: this apx-agent applies format "
            f"{SUPPORTED_PLAN_VERSION}; replan with `migrate plan` or upgrade"
        )
    agent = plan.get("agent")
    if not isinstance(agent, dict) or not isinstance(agent.get("instructions"), str):
        raise ValueError(
            "the plan carries no agent.instructions string; mapping.json is not "
            "a `migrate plan` artifact"
        )
    blockers = plan.get("blockers", [])
    if blockers:
        lines = "\n".join(
            f"  - `{blocker.get('source_tool_id')}` ({blocker.get('source_tool_type')}): "
            f"{blocker.get('reason')}"
            for blocker in blockers
        )
        raise ValueError(
            "the plan carries unresolved blockers; decide each one by hand first — map "
            "the tool or remove its row in mapping.json, clear `blockers`, then rerun:\n"
            + lines
        )
    if not isinstance(plan.get("tools"), list):
        raise ValueError("the plan carries no tools[] list")


def _validate_project(project_root: Path) -> None:
    if not project_root.is_dir():
        raise ValueError(f"{project_root}: no such directory")
    missing = [
        name
        for name in (_AGENT_TOML, _AGENT_PY, "pyproject.toml")
        if not (project_root / name).is_file()
    ]
    if missing:
        raise ValueError(
            f"{project_root} is missing {', '.join(missing)}: apply writes into an "
            "apx scaffold; create one with `apx-agent agents scaffold <name> "
            "--runtime durable_agent_server` first"
        )
    project = _load_project(project_root)
    if str(project.framework) != "langgraph" or str(project.server) != "agentbricks":
        raise ValueError(
            f"{_AGENT_TOML}: framework = {project.framework!s}, server = {project.server!s} — "
            'apply needs the apx scaffold: set [agent] framework = "langgraph", '
            'server = "agentbricks"'
        )
    source = (project_root / _AGENT_PY).read_text()
    if not any(_AGENT_IMPORT.match(line) for line in source.splitlines()):
        raise ValueError(f"{_AGENT_PY}: no `from apx_agent import ...` line")
    _parse_agent_declaration(source)
    auth_lines = (project_root / _AGENT_TOML).read_text().splitlines()
    if not any(_AUTH_USER_HEADER.match(line) for line in auth_lines):
        raise ValueError(
            f"{_AGENT_TOML}: no [auth.user] section — add one with required = true "
            "and additional_api_scopes = []; apply declares the migrated tools' user auth there"
        )


def _load_project(project_root: Path) -> Any:
    try:
        project = load_agent_toml(project_root)
    except Exception as exc:
        raise ValueError(f"{_AGENT_TOML}: {exc}") from exc
    if project is None:  # unreachable: _validate_project checked the file first
        raise ValueError(f"{_AGENT_TOML}: could not be loaded")
    return project


# ---------------------------------------------------------------------------
# Planning — render every write from the plan, purely
# ---------------------------------------------------------------------------


def _plan_writes(plan: dict[str, Any], project_root: Path) -> _Writes:
    from .._resources import _KIND_TO_SCOPE

    writes = _Writes()
    platform_ids: list[str] = []
    vector_exprs: list[str] = []
    sub_urls: list[str] = []
    for row in plan["tools"]:
        row_id = row.get("source_tool_id")
        target = row.get("target")
        if not isinstance(target, dict):
            raise ValueError(
                f"tool {row_id!r} has no target: map it in mapping.json or remove the row"
            )
        kind = target.get("kind")
        name = row.get("new_tool_name")
        if kind in ("genie_space", "uc_function", "mcp_service", "web_search", "vector_search"):
            _check_tool_id(name, row_id)
        if kind == "genie_space":
            space_id = _required(target, "space_id", row_id)
            platform_ids.append(name)
            writes.bindings.append(_Binding(name, "genie_agent", "space_id", space_id))
            writes.scopes.add(_KIND_TO_SCOPE["genie_space"])
        elif kind == "uc_function":
            function = _required(target, "function", row_id)
            platform_ids.append(name)
            writes.bindings.append(_Binding(name, "uc_function", "function", function))
            writes.scopes.add(_KIND_TO_SCOPE["uc_function"])
        elif kind == "mcp_service":
            service = _required(target, "service", row_id)
            platform_ids.append(name)
            writes.bindings.append(_Binding(name, "mcp", "service", service))
        elif kind == "web_search":
            platform_ids.append(name)
            writes.bindings.append(_Binding(name, "mcp", "service", "system.ai.web_search"))
        elif kind == "vector_search":
            index_name = _required(target, "index_name", row_id)
            vector_exprs.append(_vector_expr(name, index_name, target.get("description"), None))
            writes.scopes.add(_KIND_TO_SCOPE["vector_search_index"])
        elif kind == "document_tools":
            _plan_document_tools(writes, row, platform_ids, vector_exprs, project_root)
        elif kind == "sub_agent":
            url = target.get("url")
            if isinstance(url, str) and url:
                sub_urls.append(url)
            else:
                writes.pending.append(
                    f"nested agent {row_id!r}: migrate and deploy it as its own apx-agent "
                    "project, then put its URL in mapping.json (tools[].target.url) and rerun"
                )
        elif kind == "serving_endpoint":
            endpoint = target.get("endpoint")
            writes.pending.append(
                f"serving endpoint {endpoint!r} (tool {row_id!r}): apx calls models through "
                "Unity Gateway — put the endpoint behind a Unity Gateway model service, "
                "then declare it with foundation_model_tool in agent.py"
            )
        elif kind == "volume":
            writes.pending.append(
                f"UC volume {target.get('volume')!r} (tool {row_id!r}): no automatic apx "
                "binding for raw volume file access — attach the volume to a Genie Agent "
                "(document tools) or wire a custom tool by hand"
            )
        else:
            raise ValueError(f"tool {row_id!r}: unknown target kind {kind!r}")
    writes.user_auth = bool(writes.bindings) or bool(writes.scopes)
    if writes.user_auth:
        writes.scopes.add(_BASE_SCOPE)
    if platform_ids:
        vector_exprs.insert(0, f"{_STAR_PLATFORM}{', '.join(repr(i) for i in sorted(platform_ids))})")
    writes.agent_py = _render_agent_py(
        (project_root / _AGENT_PY).read_text(),
        instructions=plan["agent"]["instructions"],
        tool_exprs=vector_exprs,
        max_iterations=MIGRATED_MAX_ITERATIONS,
        sub_urls=sorted(set(sub_urls)),
    )
    return writes


def _plan_document_tools(
    writes: _Writes,
    row: dict[str, Any],
    platform_ids: list[str],
    vector_exprs: list[str],
    project_root: Path,
) -> None:
    """Wire one Knowledge Assistant row's generated tools (#1517 shapes)."""
    from .._resources import _KIND_TO_SCOPE

    row_id = row.get("source_tool_id")
    target = row["target"]
    name = row.get("new_tool_name")
    if not isinstance(name, str) or not name:
        raise ValueError(
            f"tool {row_id!r} carries no new_tool_name; set tools[].new_tool_name "
            "in mapping.json and rerun"
        )
    genie = target.get("genie_agent")
    existing: GenieSpaceConfig | None = None
    if genie is not None:
        if not isinstance(genie, dict):
            raise ValueError(f"tool {row_id!r}: target.genie_agent must be a mapping")
        warehouse = genie.get("warehouse_id")
        if not isinstance(warehouse, str) or not warehouse:
            raise ValueError(
                f"tool {row_id!r}: the generated Genie Agent carries no warehouse_id — set "
                "tools[].target.genie_agent.warehouse_id in mapping.json and rerun"
            )
        title = genie.get("title")
        if not isinstance(title, str) or not title:
            raise ValueError(f"tool {row_id!r}: the generated Genie Agent carries no title")
        errors = validate_serialized_space(genie.get("serialized_space"))
        if errors:
            raise ValueError(
                f"tool {row_id!r}: the plan's serialized_space breaks a Genie Agent rule: "
                + "; ".join(errors)
            )
        existing = _read_genie_file(project_root / GENIE_SPACES_DIR / f"{name}.json")
        writes.genie_files.append(_GenieFile(name, GenieSpaceConfig(
            title=title,
            warehouse_id=warehouse,
            serialized_space=genie["serialized_space"],
            description=genie.get("description"),
        ), existing))
        writes.scopes.add(_KIND_TO_SCOPE["genie_space"])
    for tool in target.get("vector_search_tools") or []:
        tool_name = tool.get("name")
        _check_tool_id(tool_name, row_id)
        index_name = _required(tool, "index_name", row_id)
        vector_exprs.append(
            _vector_expr(tool_name, index_name, tool.get("description"), tool.get("columns"))
        )
        writes.scopes.add(_KIND_TO_SCOPE["vector_search_index"])
    # The space the generated Genie Agent binds: the reviewer may write its id
    # into the plan (target.genie_agent.space_id), or `genie-space push` may
    # have recorded it in the config file's deployments.
    space_id = genie.get("space_id") if isinstance(genie, dict) else None
    if not (isinstance(space_id, str) and space_id) and existing is not None:
        space_id = next((v for _, v in sorted(existing.deployments.items())), None)
    if isinstance(space_id, str) and space_id and genie is not None:
        platform_ids.append(name)
        writes.bindings.append(_Binding(name, "genie_agent", "space_id", space_id))
    elif genie is not None:
        writes.pending.append(
            f"Genie Agent {name!r} (tool {row_id!r}): no space yet — run "
            f"`apx-agent genie-space push {GENIE_SPACES_DIR}/{name}.json`, then rerun apply "
            "to wire it as a tool"
        )


def _read_genie_file(path: Path) -> GenieSpaceConfig | None:
    """The genie-space config file's current content, or None when absent.

    A file that exists but does not parse is an anchor problem: it is named at
    validation time, before any write, never silently overwritten.
    """
    if not path.is_file():
        return None
    try:
        return load_config(path)
    except GenieSpaceConfigError as exc:
        raise ValueError(
            f"{path}: exists but is not a valid genie-space config ({exc}); "
            "fix or remove it and rerun"
        ) from exc


def _required(target: dict[str, Any], key: str, row_id: Any) -> str:
    value = target.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(
            f"tool {row_id!r}: target carries no {key}; set tools[].target.{key} "
            "in mapping.json and rerun"
        )
    return value


def _check_tool_id(name: Any, row_id: Any) -> None:
    """Genie bindings need a function-name id; every id must be manifest-safe."""
    if not isinstance(name, str) or not _TOOL_ID.fullmatch(name):
        raise ValueError(f"tool {row_id!r}: new tool name {name!r} is not a valid agent.toml tool id")


def _vector_expr(
    name: Any, index_name: str, description: Any, columns: Any
) -> str:
    parts = [f"index_name={index_name!r}", f"name={name!r}"]
    if isinstance(description, str) and description:
        parts.append(f"description={description!r}")
    if isinstance(columns, list) and columns:
        parts.append(f"columns={columns!r}")
    return f"vector_search_tool({', '.join(parts)})"


# ---------------------------------------------------------------------------
# agent.py — rewrite the single-line agent declaration, preserve the rest
# ---------------------------------------------------------------------------


def _parse_agent_declaration(source: str) -> _AgentLine:
    """The ``agent = <agent>(...)`` call and the line index it sits on."""
    for index, line in enumerate(source.splitlines()):
        if not _AGENT_ASSIGN.match(line):
            continue
        try:
            statement = ast.parse(line, mode="exec").body[0]
        except SyntaxError as exc:
            raise ValueError(
                f"{_AGENT_PY}: the `agent = ...` declaration spans several lines or does "
                f"not parse ({exc.msg}); apply rewrites it as a single line — collapse it, "
                "or wire the migrated tools by hand"
            ) from exc
        if (
            isinstance(statement, ast.Assign)
            and len(statement.targets) == 1
            and isinstance(statement.targets[0], ast.Name)
            and statement.targets[0].id == "agent"
            and isinstance(statement.value, ast.Call)
        ):
            return _AgentLine(statement.value, index)
        raise ValueError(
            f"{_AGENT_PY}: `{line.strip()}` is not a plain `agent = <agent>(...)` call; "
            "apply rewrites that one declaration"
        )
    raise ValueError(f"{_AGENT_PY}: no `agent = ...` declaration line to anchor the writes on")


def _render_agent_py(
    source: str,
    *,
    instructions: str,
    tool_exprs: list[str],
    max_iterations: int,
    sub_urls: list[str],
) -> str:
    """The new agent.py: same file, with apply's values set on the declaration."""
    agent_line = _parse_agent_declaration(source)
    line_index = agent_line.line_index
    call = agent_line.call
    raw_lines = source.splitlines(keepends=True)
    raw = raw_lines[line_index]
    ending = raw[len(raw.rstrip("\r\n")):]
    line = raw.rstrip("\r\n")
    func = _segment(line, call.func)
    positional = [_segment(line, arg) for arg in call.args]
    preserved: list[str] = []
    owned: dict[str, str] = {"max_iterations": str(max_iterations)}
    existing_tools: list[str] = []
    existing_platform: set[str] = set()
    existing_urls: list[str] = []
    existing_instructions: str | None = None
    for keyword in call.keywords:
        if keyword.arg is None:
            raise ValueError(
                f"{_AGENT_PY}: the agent declaration uses **{_segment(line, keyword.value)}; "
                "apply cannot preserve it — spell the arguments out and rerun"
            )
        segment = f"{keyword.arg}={_segment(line, keyword.value)}"
        if keyword.arg == "tools":
            split = _split_tool_elements(line, keyword.value)
            existing_tools = split.elements
            existing_platform = split.platform
        elif keyword.arg == "sub_agents":
            existing_urls = _literal_strings(line, keyword.value, "sub_agents")
        elif keyword.arg == "instructions":
            existing_instructions = segment
        elif keyword.arg not in _OWNED_KWARGS:
            preserved.append(segment)
    merged = _merged_tools(existing_tools, existing_platform, tool_exprs)
    owned["tools"] = f"[{', '.join(merged)}]"
    if instructions.strip():
        owned["instructions"] = repr(instructions)
    elif existing_instructions is not None:
        preserved.append(existing_instructions)
    urls = sorted(set(existing_urls) | set(sub_urls))
    if urls:
        owned["sub_agents"] = repr(urls)
    rendered = (
        f"agent = {func}({', '.join(positional + preserved + [f'{k}={v}' for k, v in owned.items()])})"
    )
    trailing = line[call.end_col_offset:]
    if trailing:
        rendered += trailing  # a trailing same-line comment survives
    if rendered == line:
        return _merge_imports(source, tool_exprs)
    raw_lines[line_index] = rendered + ending
    return _merge_imports("".join(raw_lines), tool_exprs)


def _segment(line: str, node: ast.expr) -> str:
    segment = ast.get_source_segment(line, node)
    if segment is None:  # pragma: no cover - positions come from parsing this line
        raise ValueError(f"{_AGENT_PY}: could not read back a declaration argument")
    return segment


def _split_tool_elements(line: str, node: ast.expr) -> _ToolElements:
    """The literal tools list's own elements, and the platform ids it star-refs."""
    if not isinstance(node, ast.List):
        raise ValueError(
            f"{_AGENT_PY}: the agent declaration's tools= is not a literal list; wire the "
            "migrated tools by hand"
        )
    split = _ToolElements()
    for element in node.elts:
        if (
            isinstance(element, ast.Starred)
            and isinstance(element.value, ast.Call)
            and isinstance(element.value.func, ast.Name)
            and element.value.func.id == "platform_tools"
        ):
            split.platform.update(_literal_strings(line, element.value, "platform_tools"))
        else:
            split.elements.append(_segment(line, element))
    return split


def _literal_strings(line: str, node: ast.expr, label: str) -> list[str]:
    """The positional string constants of a call or list literal."""
    parts: list[ast.expr]
    if isinstance(node, ast.Call):
        parts = node.args
    elif isinstance(node, ast.List):
        parts = node.elts
    else:
        raise ValueError(f"{_AGENT_PY}: expected {label}(...) or a list literal")
    values: list[str] = []
    for part in parts:
        if (
            isinstance(part, ast.Starred)
            or not isinstance(part, ast.Constant)
            or not isinstance(part.value, str)
        ):
            raise ValueError(f"{_AGENT_PY}: {label} entries must be string literals")
        values.append(part.value)
    return values


def _merged_tools(
    existing: list[str], existing_platform: set[str], planned: list[str]
) -> list[str]:
    """Existing tool expressions first, then the plan's, deduplicated by text."""
    merged = [expr for expr in existing if not expr.startswith(_STAR_PLATFORM)]
    platform = set(existing_platform)
    for expr in planned:
        if expr.startswith(_STAR_PLATFORM):
            platform.update(re.findall(r"'([^']*)'", expr))
        elif expr not in merged:
            merged.append(expr)
    if platform:
        merged.insert(0, f"{_STAR_PLATFORM}{', '.join(repr(i) for i in sorted(platform))})")
    return merged


def _merge_imports(source: str, tool_exprs: list[str]) -> str:
    needed: set[str] = set()
    if any(expr.startswith(_STAR_PLATFORM) for expr in tool_exprs):
        needed.add("platform_tools")
    if any(not expr.startswith(_STAR_PLATFORM) for expr in tool_exprs):
        needed.add("vector_search_tool")
    if not needed:
        return source
    raw_lines = source.splitlines(keepends=True)
    for index, raw in enumerate(raw_lines):
        content = raw.rstrip("\r\n")
        match = _AGENT_IMPORT.match(content)
        if match is None:
            continue
        names = [name.strip() for name in match.group("names").split(",")]
        added = sorted(needed - set(names))
        if not added:
            return source
        ending = raw[len(content):]
        raw_lines[index] = f"from apx_agent import {', '.join(names + added)}{ending}"
        return "".join(raw_lines)
    return source  # unreachable: _validate_project checked the import line


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------


def _write_bindings(project_root: Path, writes: _Writes, outcome: ApplyOutcome) -> None:
    if not writes.bindings:
        return
    from databricks_agentbricks.errors import AgentCliError
    from databricks_agentbricks.projects.agent_project import ToolSource, ToolSpec

    project = _load_project(project_root)
    declared = {spec.id: spec for spec in project.tools}
    added = 0
    for binding in writes.bindings:
        if binding.coordinate == "space_id":
            source = ToolSource(kind=binding.kind, space_id=binding.value)
        elif binding.coordinate == "function":
            source = ToolSource(kind=binding.kind, function=binding.value)
        else:
            source = ToolSource(kind=binding.kind, service=binding.value)
        spec = ToolSpec(id=binding.tool_id, source=source, auth="user")
        existing = declared.get(binding.tool_id)
        if existing is not None:
            if existing == spec:
                continue
            raise ValueError(
                f"{_AGENT_TOML}: tool {binding.tool_id!r} is already declared with a "
                f"different binding ({existing.source.kind}); edit agent.toml by hand or "
                "run `agentbricks tools remove` first, then rerun"
            )
        try:
            project.add_tool(spec)
        except AgentCliError as exc:
            raise ValueError(f"{_AGENT_TOML}: {exc}") from exc
        added += 1
        outcome.changes.append(f"{_AGENT_TOML}: declared tool {binding.tool_id!r} ({binding.kind})")
    if added:
        project.write()


def _write_auth(project_root: Path, writes: _Writes, outcome: ApplyOutcome) -> None:
    if not writes.user_auth:
        return
    path = project_root / _AGENT_TOML
    if _set_required_true(path):
        outcome.changes.append(f"{_AGENT_TOML}: [auth.user] required = true")
    added = union_agent_toml_scopes(project_root, sorted(writes.scopes))
    if added:
        outcome.changes.append(
            f"{_AGENT_TOML}: declared user API scopes: {', '.join(added)}"
        )


def _set_required_true(path: Path) -> bool:
    """Set ``[auth.user] required = true`` in place, touching only that line."""
    lines = path.read_text().splitlines(keepends=True)
    start = next((i for i, raw in enumerate(lines) if _AUTH_USER_HEADER.match(raw)), None)
    if start is None:
        raise ValueError(f"{path}: no [auth.user] section to declare the migrated user auth in")
    end = next((i for i in range(start + 1, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    hit = next((i for i in range(start + 1, end) if _REQUIRED_KEY.match(lines[i])), None)
    if hit is not None:
        try:
            if tomllib.loads(lines[hit]).get("required") is True:
                return False
        except tomllib.TOMLDecodeError:
            pass
        hit_line = lines[hit]
        lines[hit] = "required = true" + (hit_line[len(hit_line.rstrip("\r\n")):] or "\n")
    else:
        lines.insert(start + 1, "required = true\n")
    out = "".join(lines)
    tomllib.loads(out)  # the rewrite must stay valid TOML before it lands
    path.write_text(out)
    project = _load_project(path.parent)
    if not project.user_auth.required:
        raise ValueError(f"{path}: the required = true rewrite did not survive an SDK load; edit it by hand")
    return True


def _write_agent_py(project_root: Path, writes: _Writes, outcome: ApplyOutcome) -> None:
    path = project_root / _AGENT_PY
    if writes.agent_py is None or writes.agent_py == path.read_text():
        return
    path.write_text(writes.agent_py)
    _parse_agent_declaration(path.read_text())  # read-after-write: it must still parse
    outcome.changes.append(f"{_AGENT_PY}: rewrote the agent declaration")


def _write_genie_configs(project_root: Path, writes: _Writes, outcome: ApplyOutcome) -> None:
    """Write each generated Genie Agent as code, when its content differs."""
    if not writes.genie_files:
        return
    spaces_dir = project_root / GENIE_SPACES_DIR
    for genie_file in writes.genie_files:
        existing = genie_file.existing
        config = genie_file.config
        if existing is not None and (
            existing.title == config.title
            and existing.description == config.description
            and existing.warehouse_id == config.warehouse_id
            and existing.serialized_space == config.serialized_space
        ):
            continue  # a pushed file keeps its recorded deployments untouched
        path = spaces_dir / f"{genie_file.name}.json"
        spaces_dir.mkdir(parents=True, exist_ok=True)
        dump_config(config, path)
        state = "updated" if existing is not None else "wrote"
        outcome.changes.append(f"{state} {path}")
