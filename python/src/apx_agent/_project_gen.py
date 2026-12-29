"""Project generator — writes a deployable Databricks Apps project from an AgentConfig.

Given an ``AgentConfig`` and a target directory, ``generate_project`` writes:

  target_dir/pyproject.toml             — TOML envelope derived from AgentConfig
  target_dir/agent.py                   — Python agent declaration
  target_dir/agent_server/              — Bundle compatibility hosts only
  target_dir/databricks.yml             — Bundle compatibility targets only
  target_dir/app.yml                    — Bundle compatibility targets only

Native projects are standard Agent Bricks projects (ADR 0001) that pass
``agentbricks doctor`` as generated: ``agent.toml`` and ``.agentbricks/project.toml``
(authored after scaffold), plus the APX-generated ``server.py`` entrypoint and
``app.yaml``. No Bundle is generated.
The agent always has a single Python definition: when the YAML spec sets ``template:``,
``render_agent_py`` codegens a top-level ``agent.py`` that constructs the template
agent in code (ADK-style); the agent is always ``agent`` in ``agent.py``.
"""

from __future__ import annotations

import inspect
import keyword
import re
import tomllib
from collections.abc import Iterable
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._project_yml import _build_app_yml, _build_databricks_yml

if TYPE_CHECKING:
    from ._models import AgentConfig


# ---------------------------------------------------------------------------
# TOML helpers (string-building, no third-party library required)
# ---------------------------------------------------------------------------


def _toml_value(v: Any) -> str:
    """Render a Python value as a TOML inline value."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        escaped = (
            v.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\b", "\\b")
            .replace("\t", "\\t")
            .replace("\n", "\\n")
            .replace("\f", "\\f")
            .replace("\r", "\\r")
        )
        escaped = re.sub(
            r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]",
            lambda match: f"\\u{ord(match.group()):04x}",
            escaped,
        )
        return f'"{escaped}"'
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value(i) for i in v) + "]"
    if v is None:
        return '""'
    return str(v)


_TOML_HEADER = re.compile(r"^\s*\[\[?\s*([^\]]+?)\s*\]\]?\s*(#.*)?$")


class _TOMLSectionMissing(ValueError):
    """_set_toml_key_text: the [section] is absent and ``add_section`` is false."""


def _set_toml_key_text(
    text: str, section: str, key: str, value: str, *, add_section: bool = True
) -> str:
    """Set ``key = <value>`` inside ``[section]`` of *text*, leaving every other line alone.

    *value* is an already-formatted TOML value (e.g. from ``_toml_value``) so
    lists and bools work. Comments, sibling keys and later sections survive
    the rewrite, and the result is validated as TOML before it is returned.
    With ``add_section=False`` a missing section raises ``_TOMLSectionMissing``
    instead of being appended; a result that isn't valid TOML raises
    ``ValueError`` (the caller writes nothing).
    """
    line = f"{key} = {value}\n"
    lines = text.splitlines(keepends=True)
    headers = [(i, m.group(1)) for i, raw in enumerate(lines) if (m := _TOML_HEADER.match(raw))]
    start = next((i for i, name in headers if name == section), None)
    if start is None:
        if not add_section:
            raise _TOMLSectionMissing(f"no [{section}] section")
        body = "".join(lines)
        if body and not body.endswith("\n"):
            body += "\n"
        out = body + ("\n" if body else "") + f"[{section}]\n" + line
    else:
        end = next((i for i, _ in headers if i > start), len(lines))
        pattern = re.compile(rf"^\s*{re.escape(key)}\s*=")
        hit = next((i for i in range(start + 1, end) if pattern.match(lines[i])), None)
        if hit is None:
            lines.insert(start + 1, line)
        else:
            lines[hit] = line
        out = "".join(lines)
    try:
        tomllib.loads(out)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"setting {key} in [{section}] would not be valid TOML: {exc}") from exc
    return out


def _write_toml_section(
    lines: list[str],
    header: str,
    fields: dict[str, Any],
    *,
    skip_none: bool = True,
) -> None:
    """Append a ``[header]`` TOML section to *lines*.

    Fields with ``None`` values are skipped when *skip_none* is True.
    """
    lines.append(f"[{header}]")
    for key, value in fields.items():
        if skip_none and value is None:
            continue
        lines.append(f"{key} = {_toml_value(value)}")
    lines.append("")


# ---------------------------------------------------------------------------
# File content builders
# ---------------------------------------------------------------------------


def _toml_value_nested(v: Any) -> str:
    """Render a Python value as a TOML inline value, including nested dicts.

    Extends ``_toml_value`` with dict support so that tool tables with nested
    structures (e.g. MCP tool args lists) serialise correctly.

    :param v: Python value to render.
    :returns: A TOML inline representation of *v*.
    """
    if isinstance(v, dict):
        pairs = ", ".join(f"{k} = {_toml_value_nested(val)}" for k, val in v.items())
        return "{" + pairs + "}"
    if isinstance(v, list):
        return "[" + ", ".join(_toml_value_nested(i) for i in v) + "]"
    return _toml_value(v)


def _build_pyproject(config: "AgentConfig") -> str:
    """Build pyproject.toml content for *config*.

    Serializes the runtime envelope. Tool declarations belong in the generated
    Python package, never in ``[[tool.apx.tools]]``.

    :param config: Validated ``AgentConfig`` to serialize.
    :returns: Complete pyproject.toml content as a string.
    """
    lines: list[str] = []

    # [project]
    lines.append("[project]")
    lines.append(f'name = "{config.name}"')
    lines.append('version = "0.1.0"')
    lines.append('requires-python = ">=3.11"')
    lines.append("dependencies = [")
    needs_agentkit = config.target == "durable_agent_server" or (
        config.memory is not None and config.memory.type == "managed"
    )
    extra = "eval,agentbricks" if needs_agentkit else "eval"
    if any(
        backend is not None and backend.type == "lakebase"
        for backend in (config.session, config.memory, config.example)
    ):
        extra += ",lakebase"
    lines.append(f'    "apx-agent[{extra}]",')
    if config.target == "durable_agent_server":
        # server.py imports AgentKit directly; declare it (agentbricks doctor checks this).
        lines.append('    "databricks-agentbricks[langgraph]",')
    lines.append("]")
    lines.append("")

    # [tool.apx.deploy] — runtime settings live on the agent in agent.py (3b-3b).
    deploy_table: dict[str, Any] = {"name": config.name}
    if config.host is not None:
        deploy_table["host"] = config.host
    if config.deploy is not None:
        deploy_table.update(config.deploy.model_dump(
            exclude_none=True, exclude_unset=True, exclude={"autoscale", "resources"}))
    _write_toml_section(lines, "tool.apx.deploy", deploy_table)
    if config.bindings:
        lines.append("[tool.apx.deploy.bindings]")
        for key, binding in config.bindings.items():
            value = binding if isinstance(binding, str) else binding.model_dump()
            lines.append(f"{key} = {_toml_value_nested(value)}")
        lines.append("")
    if config.deploy is not None:
        if config.deploy.autoscale is not None:
            _write_toml_section(lines, "tool.apx.deploy.autoscale", config.deploy.autoscale.model_dump())
        for resource in config.deploy.resources:
            _write_toml_section(lines, "[tool.apx.deploy.resources]", resource.model_dump())
    return "\n".join(lines)


_START_SERVER_CONTENT = '''\
"""Native APX DurableAgentServer target. Install databricks-agentbricks to use it."""
import os
from pathlib import Path

os.environ.setdefault("APX_RUNTIME", "apps")

from agent import agent
from apx_agent import compile_agent
from apx_agent._defaults import _make_workspace_client
from apx_agent._inspection import _load_agent_config
from apx_agent._settings import resolve_settings

config = resolve_settings(agent, _load_agent_config())
ws = _make_workspace_client()
app = compile_agent(
    agent, config=config, target="durable_agent_server",
    model=os.environ.get("APX_MODEL", config.model), service_ws=ws,
    session_store=os.environ.get("AGENT_SESSION_STORE"), project_root=Path.cwd(),
)
'''


_SERVER_PY = """\
# Generated by APX from agent declarations; do not edit.
\"\"\"Agent Bricks entrypoint. The runtime is compiled by apx_agent from agent.py.\"\"\"
from databricks_agentkit import DurableAgentServer
from databricks_agentkit.langgraph import checkpointer

from apx_agent._serve import create_app, serve


def build_server(auth_policy, invoke):
    app = DurableAgentServer(auth_policy=auth_policy)
    app.invoke(invoke)
    return app


app = create_app(build_server=build_server, build_saver=lambda store: checkpointer(store))

if __name__ == "__main__":
    serve(app)
"""


_START_HOST_CONTENT = '''\
"""Databricks Apps host selector — framework boilerplate, do not edit.

The only Apps host is DurableAgentServer.
"""
from __future__ import annotations

import os


def main() -> None:
    os.environ.setdefault("APX_RUNTIME", "apps")
    os.execvp(
        "uvicorn",
        ["uvicorn", "agent_server.start_server:app", "--host", "0.0.0.0", "--port", "8000"],
    )


if __name__ == "__main__":
    main()
'''


_TEMPLATE_TARGETS = {
    "coworker": ("apx_agent.coworker", "CoworkerAgent"),
    "data": ("apx_agent.data_agent", "DataAgent"),
}


_AGENT_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class _PyExpr(str):
    """String that should be emitted as Python source, not repr() quoted."""


def _agent_var(name: str) -> str:
    """Return a Python variable name for a graph node name."""
    candidate = name.replace("-", "_")
    if not _AGENT_NAME_RE.match(candidate) or keyword.iskeyword(candidate):
        raise ValueError(f"Invalid graph agent name: {name!r}")
    return candidate


def _ctor_kwargs(spec: dict[str, Any]) -> str:
    """Render constructor kwargs, skipping ``None`` values."""
    return ", ".join(
        f"{k}={v if isinstance(v, _PyExpr) else repr(v)}"
        for k, v in spec.items()
        if v is not None
    )


# bindings are deploy-time wiring: generated agent.py stays transport-agnostic, so they go to
# [tool.apx.deploy.bindings] (3b-3b).
_SPEC_ONLY = frozenset({"tools", "skills", "agents", "root", "template", "deploy", "host", "name", "bindings"})
_LLM_ONLY = ("instructions", "temperature", "max_tokens", "max_iterations", "sub_agents", "memory", "session")


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", exclude_none=True)
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    return value


def _settings_kwargs(config: "AgentConfig", *, llm_root: bool) -> dict[str, Any]:
    """Declared runtime fields of *config*, as constructor kwargs for the root agent (3b-3b).

    For a graph root (a composite), top-level ``sub_agents`` is dropped as it always was
    (the graph's leaves carry their own); the other LlmAgent-only fields are an error."""
    out: dict[str, Any] = {}
    for field in sorted(config.model_fields_set - _SPEC_ONLY):
        value = getattr(config, field)
        if value is None:
            continue
        if field in _LLM_ONLY and not llm_root:
            if field == "sub_agents":
                continue
            raise ValueError(f"{field} can't go on a graph root; set it on a leaf in agents:")
        out[field] = _jsonable(value)
    return out


def _render_leaf_tools(
    name: str,
    spec: dict[str, Any],
    blocks: list[str],
    modules: dict[str, str] | None,
) -> str | None:
    """Render leaf tools with explicit factories and flattened toolkit results."""
    from ._tool_codegen import render_tool_group

    raw_tools = spec.pop("tools", None)
    extra_tools = spec.pop("extra_tools", None)
    if raw_tools is None and extra_tools is None:
        return None
    for tools in (raw_tools, extra_tools):
        if tools is not None and not isinstance(tools, list):
            raise ValueError(f"Graph agent {name!r} tools must be a list")
    return _PyExpr(render_tool_group(
        (raw_tools or []) + (extra_tools or []),
        f"{_agent_var(name)}_tools", blocks, modules,
    ))


# Resolved leaf kind -> the apx_agent class the render path forwards kwargs to.
# Aliases collapse to the same class so the allowed-key set is derived once from
# the constructor the generated code actually calls (R-1: never drift from render).
_LEAF_CLASSES = {
    "agent": "Agent",
    "llm": "Agent",
    "llm_agent": "Agent",
    "data": "DataAgent",
    "data_agent": "DataAgent",
    "coworker": "CoworkerAgent",
    "coworker_agent": "CoworkerAgent",
}


@lru_cache(maxsize=None)
def _leaf_ctor_params(class_name: str) -> frozenset[str]:
    """Every named ``__init__`` param across the class and its bases.

    These are exactly the keys the render path may forward to the constructor,
    so validating declared leaf keys against them rejects an unknown key at
    codegen instead of letting it become an import-time ``TypeError`` (FR-3).
    Imported lazily to avoid an import cycle at module load.
    """
    import apx_agent

    cls = getattr(apx_agent, class_name)
    names: set[str] = set()
    for base in cls.__mro__:
        init = base.__dict__.get("__init__")
        if init is None:
            continue
        for pname, param in inspect.signature(init).parameters.items():
            if pname != "self" and param.kind in (
                param.POSITIONAL_OR_KEYWORD,
                param.KEYWORD_ONLY,
            ):
                names.add(pname)
    return frozenset(names)


# Remote leaf keys: RemoteDatabricksAgent params + the YAML ``url`` alias for the
# positional ``card_url``. Hardcoded (not introspected) because ``url`` is a
# render-path alias with no matching constructor param.
_REMOTE_LEAF_KEYS = frozenset(
    {
        "type",
        "url",
        "card_url",
        "app_name",
        "headers",
        "timeout",
        "long_task",
        "max_continuations",
    }
)


def _render_remote_leaf(
    name: str, var: str, spec: dict[str, Any], imports: set[str]
) -> str:
    """Render a ``RemoteDatabricksAgent`` leaf (the A2A / sub_agents story)."""
    imports.add("RemoteDatabricksAgent")
    unknown = set(spec) - _REMOTE_LEAF_KEYS
    if unknown:
        raise ValueError(
            f"Remote graph agent {name!r} has unknown key(s): {sorted(unknown)}"
        )
    url = spec.get("url")
    if url is None:
        url = spec.get("card_url")
    if not isinstance(url, str) or not url:
        raise ValueError(f"Remote graph agent {name!r} requires a non-empty url")
    kwargs = {k: v for k, v in spec.items() if k not in {"type", "url", "card_url"}}
    rendered = _ctor_kwargs(kwargs)
    args = ", ".join([repr(url)] + ([rendered] if rendered else []))
    return f"{var} = RemoteDatabricksAgent({args})"


def _render_leaf(
    name: str, spec: dict[str, Any], imports: set[str],
    blocks: list[str], modules: dict[str, str] | None,
) -> str:
    """Render one YAML graph leaf as a Python assignment."""
    kind = str(spec.get("type", "agent")).replace("-", "_").lower()
    var = _agent_var(name)

    if kind in {"remote", "remote_databricks"}:
        return _render_remote_leaf(name, var, spec, imports)

    class_name = _LEAF_CLASSES.get(kind)
    if class_name is None:
        raise ValueError(f"Unsupported graph agent type {kind!r} for {name!r}")
    # FR-3: reject a leaf key that is not valid for the resolved type, before it
    # becomes an opaque constructor TypeError at import. ``tools`` is a render-path
    # alias (mapped to tools/extra_tools below), so it is always allowed.
    allowed = _leaf_ctor_params(class_name) | {"type", "tools"}
    unknown = set(spec) - allowed
    if unknown:
        raise ValueError(
            f"Graph agent {name!r} ({kind}) has unknown key(s): {sorted(unknown)}"
        )

    kwargs = {k: v for k, v in spec.items() if k != "type"}
    kwargs.setdefault("name", name)
    tools_expr = _render_leaf_tools(name, kwargs, blocks, modules)
    if tools_expr is not None:
        kwargs["tools"] = tools_expr if kind in {"agent", "llm", "llm_agent"} else None
        if kind not in {"agent", "llm", "llm_agent"}:
            kwargs["extra_tools"] = tools_expr

    if kind in {"agent", "llm", "llm_agent"}:
        imports.add("Agent")
        return f"{var} = Agent({_ctor_kwargs(kwargs)})"

    if kind in {"data", "data_agent", "coworker", "coworker_agent"}:
        class_name = _LEAF_CLASSES[kind]
        imports.add(class_name)
        catalog = kwargs.pop("catalog", None)
        schema = kwargs.pop("schema", None)
        if catalog is None or schema is None:
            label = class_name.removesuffix("Agent")
            raise ValueError(f"{label} graph agent {name!r} requires catalog and schema")
        args = ", ".join([repr(catalog), repr(schema), _ctor_kwargs(kwargs)]).rstrip(
            ", "
        )
        return f"{var} = {class_name}({args})"

    raise ValueError(
        f"Unsupported graph agent type {kind!r} for {name!r}"
    )  # pragma: no cover


def _render_root(
    root: dict[str, Any],
    agent_names: set[str],
    imports: set[str],
    remote_names: set[str],
) -> str:
    """Render the YAML graph root assignment."""
    kind = str(root.get("type", "router")).replace("-", "_").lower()

    # Keys each root kind consumes below. Anything else is rejected (FR-2) rather
    # than silently dropped by the previous ``root.get`` reads.
    allowed_keys = {
        "router": {"type", "agents", "instructions"},
        "sequential": {"type", "agents", "instructions"},
        "parallel": {"type", "agents", "instructions"},
        "handoff": {"type", "agents", "start"},
        "loop": {"type", "agent", "max_iterations"},
    }.get(kind)
    if allowed_keys is None:
        raise ValueError(f"Unsupported graph root type {kind!r}")
    if kind in {"handoff", "loop"} and "instructions" in root:
        raise ValueError(
            f"instructions is only supported on router/sequential/parallel roots, not {kind!r}"
        )
    unknown = set(root) - allowed_keys
    if unknown:
        raise ValueError(f"{kind} root has unknown key(s): {sorted(unknown)}")

    def _refs(key: str = "agents") -> list[str]:
        names = root.get(key)
        if not isinstance(names, list) or not names:
            raise ValueError(f"{kind} root requires a non-empty {key} list")
        missing = [n for n in names if n not in agent_names]
        if missing:
            raise ValueError(f"{kind} root references unknown agents: {missing}")
        return [_agent_var(n) for n in names]

    def _ref(key: str) -> str:
        name = root.get(key)
        if not isinstance(name, str) or not name:
            raise ValueError(f"{kind} root requires {key}")
        if name not in agent_names:
            raise ValueError(f"{kind} root references unknown agent: {name!r}")
        return _agent_var(name)

    def _reject_remote_members() -> None:
        # router/handoff build routing tools that read each member's name at
        # construction; RemoteDatabricksAgent only learns its name from an async
        # card fetch, so a remote member would fail at import. Reject at codegen
        # (consistent with FR-2/FR-3) instead of emitting a graph that dies later.
        remotes = [n for n in root["agents"] if n in remote_names]
        if remotes:
            raise ValueError(
                f"{kind} root cannot reference remote leaf/leaves {sorted(remotes)}: "
                f"{kind} needs a synchronous agent name and RemoteDatabricksAgent has none "
                f"until its card is fetched. Use a sequential/parallel/loop root."
            )

    list_roots = {
        "router": "RouterAgent",
        "sequential": "SequentialAgent",
        "parallel": "ParallelAgent",
    }
    if kind in list_roots:
        cls = list_roots[kind]
        imports.add(cls)
        refs = ", ".join(_refs())
        if kind == "router":
            _reject_remote_members()
        instructions = root.get("instructions")
        extra = f", instructions={instructions!r}" if instructions else ""
        return f"agent = {cls}(agents=[{refs}]{extra})"

    if kind == "handoff":
        imports.add("HandoffAgent")
        refs = ", ".join(_refs())
        _reject_remote_members()
        start = root.get("start")
        if start is not None and start not in agent_names:
            raise ValueError(f"handoff root references unknown start agent: {start!r}")
        extra = f", start={start!r}" if start else ""
        return f"agent = HandoffAgent(agents=[{refs}]{extra})"

    if kind == "loop":
        imports.add("LoopAgent")
        max_iterations = root.get("max_iterations", 5)
        # bool is an int subclass — reject it too (FR-5).
        if (
            not isinstance(max_iterations, int)
            or isinstance(max_iterations, bool)
            or max_iterations <= 0
        ):
            raise ValueError(
                f"loop root max_iterations must be a positive int, got {max_iterations!r}"
            )
        return f"agent = LoopAgent({_ref('agent')}, max_iterations={max_iterations})"

    raise ValueError(f"Unsupported graph root type {kind!r}")  # pragma: no cover


def _render_graph_agent_py(
    config: "AgentConfig", modules: dict[str, str] | None = None,
) -> str:
    """Codegen a top-level ``agent.py`` from YAML graph declarations."""
    if not config.agents or config.root is None:
        raise ValueError("YAML graph generation requires both agents and root")
    if config.template is not None:
        raise ValueError("YAML graph generation cannot also set template")
    if config.tools or config.skills:
        raise ValueError("Graph tools and skills must be declared on a leaf, not at the top level")

    # Distinct leaf names must not collapse to the same Python variable (e.g.
    # "my-agent" and "my_agent" both sanitize to `my_agent`), or one leaf would
    # silently shadow the other and root refs would point at the wrong agent.
    by_var: dict[str, str] = {}
    for name in config.agents:
        var = _agent_var(name)
        if var in by_var:
            raise ValueError(
                f"Graph agent names {by_var[var]!r} and {name!r} both map to variable {var!r}"
            )
        by_var[var] = name

    imports: set[str] = set()
    tool_blocks: list[str] = []
    leaves = [
        _render_leaf(name, spec, imports, tool_blocks, modules)
        for name, spec in config.agents.items()
    ]
    remote_names = {
        name
        for name, spec in config.agents.items()
        if str(spec.get("type", "agent")).replace("-", "_").lower()
        in {"remote", "remote_databricks"}
    }
    root = _render_root(config.root, set(config.agents), imports, remote_names)
    extra = _settings_kwargs(config, llm_root=False)
    if extra:
        root = root[:-1] + ", " + _ctor_kwargs(extra) + ")"
    blocks = ["from apx_agent import " + ", ".join(sorted(imports)), *tool_blocks]
    blocks.extend(leaves)
    blocks.append(root)
    return "\n\n".join(blocks) + "\n"


def render_agent_py(
    config: "AgentConfig", *, tool_modules: dict[str, str] | None = None,
) -> str:
    """Codegen a top-level ``agent.py`` that builds the template agent in code.

    The YAML/config deploy path used to ship a config-only project (the runtime
    rebuilt the agent from the agent's template via the registry). This
    emits an ADK-style ``agent = CoworkerAgent("cat", "sch", persona=...)`` instead
    so the agent has a single Python definition — editable, debuggable, and visible
    in the dev-UI Edit page. The template's ``build()`` is a pure spec->kwargs
    forward (see coworker.py / data_agent.py), so the constructed agent is identical.

    ``ws`` is intentionally omitted: at import time there is no workspace client,
    and DataAgent/CoworkerAgent fall back to the baked ``.apx/schema.json`` for
    grounding (ws is resolved by the serving runtime later).

    :param config: Validated ``AgentConfig`` whose ``template`` selects the agent.
    :returns: Complete ``agent.py`` source.
    """
    from ._tool_codegen import render_tool_group

    if config.agents or config.root is not None:
        return _render_graph_agent_py(config, tool_modules)

    spec = {k: v for k, v in (config.template or {}).items() if k != "name"}
    raw_tools = list(config.tools)
    for key in ("tools", "extra_tools"):
        extra = spec.pop(key, [])
        if not isinstance(extra, list):
            raise ValueError(f"Template {key} must be a list")
        raw_tools.extend(extra)
    raw_tools.extend({
        "type": "skill", "name": skill.name, "description": skill.description,
        "path": f"skills/{skill.name}.md",
    } for skill in config.skills)
    blocks: list[str] = []
    tools = render_tool_group(raw_tools, "declared", blocks, tool_modules)
    if config.template is None:
        blocks.insert(0, "from apx_agent import LlmAgent")
        settings = _ctor_kwargs(_settings_kwargs(config, llm_root=True))
        blocks.append(f"agent = LlmAgent(name={config.name!r}, tools={tools}" + (f", {settings})" if settings else ")"))
        return "\n\n".join(blocks) + "\n"

    name = config.template.get("name")
    if raw_tools:
        spec["extra_tools"] = _PyExpr(tools)
    if config.knowledge is not None and "knowledge" not in spec:
        spec["knowledge"] = config.knowledge
    target = _TEMPLATE_TARGETS.get(name or "")
    declared = _settings_kwargs(config, llm_root=True)
    # Top-level instructions overlay a template's grounding (they always composed, never
    # replaced); the other declared fields are constructor/configure kwargs (3b-3b).
    overlay = declared.pop("instructions", None)
    if target is None:
        # LlmAgent-only fields reach a third-party template through its build spec;
        # settings go through configure() after build (3b-3b).
        for key in [k for k in declared if k in _LLM_ONLY]:
            spec.setdefault(key, declared.pop(key))
        # Preserve third-party template construction; tools are already callables.
        blocks.insert(0, "from apx_agent._template import template_registry")
        values = ", ".join(
            f"{key!r}: {value if isinstance(value, _PyExpr) else repr(value)}"
            for key, value in spec.items()
        )
        blocks.append(f"agent = template_registry.build({name!r}, {{{values}}})")
        if declared:
            # build() takes no settings; configure() takes the same keys, read statically.
            blocks.append(f"agent.configure({_ctor_kwargs(declared)})")
    else:
        module, cls = target
        # Declared top-level settings beat the template spec's own keys: they used to live in
        # [tool.apx.agent], which won over the template's knobs (3b-3b keeps that precedence).
        spec.update(declared)
        catalog = spec.pop("catalog", None)
        schema = spec.pop("schema", None)
        spec.setdefault("name", config.name)
        pos = [repr(v) for v in (catalog, schema) if v is not None]
        args = ", ".join([*pos, _ctor_kwargs(spec)]).rstrip(", ")
        blocks.insert(0, f"from {module} import {cls}")
        blocks.append(f"agent = {cls}({args})")
    if overlay:
        blocks.append(f"agent.overlay_instructions({overlay!r})")
    return "\n\n".join(blocks) + "\n"


_KEEPALIVE_CONTENT = '''\
"""Scheduled keepalive — pings /readyz to prevent cold starts. Do not edit."""
import sys
import urllib.request

url = sys.argv[1]
try:
    urllib.request.urlopen(url, timeout=10)
    print(f"OK: {url}")
except Exception as exc:
    print(f"WARN: {url} — {exc}")
'''


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def generate_project(
    config: "AgentConfig",
    target_dir: Path,
    *,
    source_dir: Path | None = None,
) -> None:
    """Write a deployable Databricks Apps project to *target_dir*.

    *target_dir* is created if it does not exist. Any files that already exist
    in the directory are overwritten.

    When ``config.skills`` is non-empty, each skill's markdown file is copied
    from *source_dir* (or ``target_dir.parent`` when *source_dir* is ``None``)
    into ``target_dir/skills/<skill.name>.md``.

    :param config: Validated ``AgentConfig`` describing the agent.
    :param target_dir: Destination directory for the generated project.
    :param source_dir: Base directory for resolving relative skill paths.
        Defaults to ``target_dir.parent`` when ``None``.
    """
    # Validate declarations and collisions before writing any project files.
    tool_modules: dict[str, str] = {}
    agent_source = render_agent_py(config, tool_modules=tool_modules)
    if tool_modules:
        for name in ("tools.py", "tools"):
            path = target_dir / name
            if path.exists() or path.is_symlink():
                raise ValueError(f"Cannot generate tools package: {path} already exists")
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "pyproject.toml").write_text(_build_pyproject(config))
    (target_dir / "agent.py").write_text(agent_source)
    if tool_modules:
        tools_dir = target_dir / "tools"
        tools_dir.mkdir()
        (tools_dir / "__init__.py").write_text('"""Project-authored tool declarations."""\n')
        for name, source in tool_modules.items():
            (tools_dir / f"{name}.py").write_text(source)

    # Apps API projects deploy without a Bundle even into an App Space (#1361).
    from ._models import is_native_durable_project

    native = is_native_durable_project(config)
    if native:
        # Validate scaling without generating a Bundle just to discard it.
        from ._agentbricks_deploy import compile_native_app

        compile_native_app(config)
    else:
        # Existing Bundle/App Space hosts retain their generated entrypoints.
        agent_server_dir = target_dir / "agent_server"
        agent_server_dir.mkdir(exist_ok=True)
        (agent_server_dir / "__init__.py").write_text("")
        (agent_server_dir / "start_server.py").write_text(_START_SERVER_CONTENT)
        (agent_server_dir / "start_host.py").write_text(_START_HOST_CONTENT)
        (agent_server_dir / "keepalive.py").write_text(_KEEPALIVE_CONTENT)
        (target_dir / "databricks.yml").write_text(_build_databricks_yml(config))
        (target_dir / "app.yml").write_text(_build_app_yml(config))

    # skills/ — copy each declared skill file into the project
    if config.skills:
        _base = source_dir if source_dir is not None else target_dir.parent
        skills_dir = target_dir / "skills"
        skills_dir.mkdir(exist_ok=True)
        for skill in config.skills:
            src = Path(skill.path)
            if not src.is_absolute():
                src = _base / skill.path
            (skills_dir / f"{skill.name}.md").write_text(src.read_text())
    if config.target == "durable_agent_server":
        write_agentbricks_project(target_dir)


def _load_project_agent(root: Path) -> Any:
    """Import and finalize *root*'s agent as deploy does, without leaking its modules."""
    import sys
    from contextlib import chdir

    from .cli import _load_finalized_agent

    def project_modules() -> dict[str, Any]:
        return {n: m for n, m in sys.modules.items() if n.split(".")[0] in ("agent", "tools")}

    saved_path, saved_bytecode, shadowed = list(sys.path), sys.dont_write_bytecode, project_modules()
    for name in shadowed:  # another project's agent/tools must not stand in for this one
        del sys.modules[name]
    sys.dont_write_bytecode = True  # leave no __pycache__ in the generated project
    try:
        with chdir(root):
            return _load_finalized_agent("agent:agent")
    finally:
        sys.path[:] = saved_path
        sys.dont_write_bytecode = saved_bytecode
        for name in project_modules():
            del sys.modules[name]
        sys.modules.update(shadowed)


def write_agentbricks_project(root: Path, *, extra_user_scopes: Iterable[str] = ()) -> None:
    """Write what makes *root* a standard Agent Bricks project (ADR 0001).

    Every durable project gets ``agent.toml``, which deploy stages and never
    generates; it is authored after scaffold, so it is written only when absent.
    ``extra_user_scopes`` pre-declares scopes the scaffold flags imply (#1330).
    Projects deployed by the ``agentbricks`` CLI also get ``.agentbricks/project.toml``
    (written when absent) and the APX-generated ``server.py`` and ``app.yaml``
    (refreshed while they carry the marker). App Space and ``apps_api`` hosts keep
    their own entrypoints.
    """
    import yaml
    from databricks_agentbricks.projects.config import write_project_metadata

    from . import _apps_authorization
    from ._agent_toml import write_agent_toml
    from ._agentbricks_deploy import MARKER, compile_native_app

    from ._inspection import _load_agent_config
    from ._settings import resolve_settings

    agent = _load_project_agent(root)
    config = resolve_settings(agent, _load_agent_config(pyproject_path=root / "pyproject.toml"))
    cli = config.deploy is None or (config.deploy.space is None and config.deploy.backend != "apps_api")
    generated = {}
    if cli:
        runtime = yaml.safe_dump(compile_native_app(config)["config"], sort_keys=False)
        generated = {"server.py": _SERVER_PY, "app.yaml": f"{MARKER}\n{runtime}"}
    for name, content in generated.items():
        path = root / name
        if path.is_symlink():
            raise ValueError(f"Refusing to write a symlinked {path}")
        if not path.exists() or path.read_text().startswith(MARKER):
            path.write_text(content)
    for path in (root / "agent.toml", root / ".agentbricks" / "project.toml"):
        if path.is_symlink():
            raise ValueError(f"Refusing to write a symlinked {path}")
    if not (root / "agent.toml").exists():
        plan = _apps_authorization.compile_authorization_plan(
            agent, model=config.model, agent_identity=config.identity)
        write_agent_toml(root, config, plan, agent, extra_scopes=extra_user_scopes)
    if cli and not (root / ".agentbricks" / "project.toml").exists():
        write_project_metadata(root, framework="langgraph", template="apx")
