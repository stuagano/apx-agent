"""Function inspection helpers — introspect tool functions, build schemas, load config."""

from __future__ import annotations

import ast
import inspect
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Callable, get_args, get_origin, get_type_hints

from fastapi import params
from pydantic import BaseModel, ConfigDict, create_model

from ._models import AgentConfig, _ToolFn
from ._pyproject_finder import _find_pyproject_upward
from ._state_marker import _STATE_DEP


@dataclass(frozen=True)
class ToolSignature:
    """Tool parameters and the FastAPI callables that inject dependencies."""

    plain_params: dict[str, tuple[Any, Any]]
    dep_param_names: list[str]
    dependency_callables: dict[str, Callable[..., Any]]

    def __iter__(self):
        yield self.plain_params
        yield self.dep_param_names


def _annotated_args(annotation: Any) -> tuple[Any, ...] | None:
    """Return the annotation's ``get_args`` if it is ``Annotated``, else None."""
    if get_origin(annotation) is not Annotated:
        return None
    return get_args(annotation)


def _is_fastapi_dependency(annotation: Any) -> bool:
    """Return True if the annotation is a FastAPI Depends (Dependencies.*)."""
    args = _annotated_args(annotation)
    return args is not None and any(isinstance(arg, params.Depends) for arg in args)


def _is_state_dependency(annotation: Any) -> bool:
    """Return True if the annotation is ``Dependencies.State``."""
    args = _annotated_args(annotation)
    return args is not None and any(arg is _STATE_DEP for arg in args)


def _state_param_name(fn: _ToolFn) -> str | None:
    """Return the name of the fn's Dependencies.State parameter, or None."""
    try:
        hints = get_type_hints(fn, include_extras=True)
    except Exception:
        hints = {}
    for name in inspect.signature(fn).parameters:
        if _is_state_dependency(hints.get(name, Any)):
            return name
    return None


def _inspect_tool_fn(fn: _ToolFn) -> ToolSignature:
    """Inspect a tool function's signature.

    Returns:
        plain_params: {name: (type, default)} for tool input parameters
        dep_param_names: list of parameter names that are FastAPI dependencies
    """
    try:
        hints = get_type_hints(fn, include_extras=True)
    except Exception:
        hints = {}

    sig = inspect.signature(fn)
    plain_params: dict[str, tuple[Any, Any]] = {}
    dep_param_names: list[str] = []
    dependency_callables: dict[str, Callable[..., Any]] = {}

    for name, param in sig.parameters.items():
        annotation = hints.get(name, Any)
        if _is_state_dependency(annotation):
            continue                            # injected per-call, not in schema/deps
        if _is_fastapi_dependency(annotation):
            dep_param_names.append(name)
            depends = next(
                (arg for arg in get_args(annotation) if isinstance(arg, params.Depends)),
                None,
            )
            if depends is not None and callable(depends.dependency):
                dependency_callables[name] = depends.dependency
        else:
            default = param.default if param.default is not inspect.Parameter.empty else ...
            plain_params[name] = (annotation, default)

    return ToolSignature(
        plain_params=plain_params,
        dep_param_names=dep_param_names,
        dependency_callables=dependency_callables,
    )


def _tool_dependency_callables(fn: _ToolFn) -> dict[str, Callable[..., Any]]:
    """Return the FastAPI dependency callable for each inspected tool parameter."""
    signature = _inspect_tool_fn(fn)
    for name in signature.dep_param_names:
        if name not in signature.dependency_callables:
            raise ValueError(
                f"Parameter {name!r} of {fn.__name__!r} is not a FastAPI dependency"
            )
    return signature.dependency_callables


class _EmptyToolInput(BaseModel):
    """Input model for a zero-argument tool.

    Binding a zero-arg tool with ``args_schema=None`` makes langchain infer a
    schema from the ``**kwargs`` wrapper — ``{"kwargs": {"additionalProperties":
    true, ...}}`` — which FMAPI rejects with 400 'the "additionalProperties"
    keyword must be False or not specified', 500-ing every conversation at the
    first LLM call (#439). ``extra="forbid"`` keeps the emitted schema a plain
    empty object.
    """

    model_config = ConfigDict(extra="forbid")


#: The empty-object input schema FMAPI accepts for zero-argument tools (#439).
_EMPTY_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}


def _make_input_model(fn: _ToolFn, plain_params: dict[str, tuple[Any, Any]]) -> type[BaseModel] | None:
    """Dynamically create a Pydantic input model from the plain parameters."""
    if not plain_params:
        return None
    fields = {name: (annotation, default) for name, (annotation, default) in plain_params.items()}
    return create_model(f"{fn.__name__}_input", **fields)  # type: ignore


def _make_route_handler(
    fn: _ToolFn,
    input_model: type[BaseModel] | None,
    dep_param_names: list[str],
) -> Any:
    """Create a FastAPI route handler that calls fn with injected dependencies."""
    hints = get_type_hints(fn, include_extras=True)
    dep_annotations = {name: hints[name] for name in dep_param_names if name in hints}

    _is_async = inspect.iscoroutinefunction(fn)

    if input_model is not None:
        # Build a handler: (body: InputModel, dep1: Dep1, ...) -> return_type
        if _is_async:
            async def handler_with_body(body: Any, **kwargs: Any) -> Any:
                return await fn(**body.model_dump(), **kwargs)
        else:
            async def handler_with_body(body: Any, **kwargs: Any) -> Any:  # type: ignore[misc]
                return fn(**body.model_dump(), **kwargs)

        handler_with_body.__annotations__ = {
            "body": input_model,
            **dep_annotations,
            "return": hints.get("return", Any),
        }
        _patch_handler_signature(handler_with_body, input_model, dep_annotations)
        handler_with_body.__name__ = fn.__name__  # type: ignore[method-assign]
        handler_with_body.__doc__ = fn.__doc__  # type: ignore[method-assign]
        return handler_with_body
    else:
        if _is_async:
            async def handler_no_body(**kwargs: Any) -> Any:
                return await fn(**kwargs)
        else:
            async def handler_no_body(**kwargs: Any) -> Any:  # type: ignore[misc]
                return fn(**kwargs)

        handler_no_body.__annotations__ = {**dep_annotations, "return": hints.get("return", Any)}
        _patch_handler_signature(handler_no_body, None, dep_annotations)
        handler_no_body.__name__ = fn.__name__  # type: ignore[method-assign]
        handler_no_body.__doc__ = fn.__doc__  # type: ignore[method-assign]
        return handler_no_body


def _patch_handler_signature(
    handler: Any,
    input_model: type[BaseModel] | None,
    dep_annotations: dict[str, Any],
) -> None:
    """Replace handler's inspect.Signature so FastAPI sees the right parameters."""
    parameters: list[inspect.Parameter] = []

    if input_model is not None:
        parameters.append(
            inspect.Parameter("body", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=input_model)
        )

    for dep_name, dep_annotation in dep_annotations.items():
        parameters.append(
            inspect.Parameter(dep_name, inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=dep_annotation)
        )

    handler.__signature__ = inspect.Signature(parameters)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Config loading
# ---------------------------------------------------------------------------


_AGENT_SECTION = ("tool", "apx", "agent")
DEV_KEYS = ("profile", "experiment", "memory_store", "example_store", "summarize_fn")
"""Dev-loop CLI keys: top-level [tool.apx] (and .apx.local [tool.apx]). Sub-project 3b-1; the
memory/example store defaults joined in 3d."""
REGISTRATION_KEYS = (
    "registered_model", "catalog", "schema", "supervisor_id",
    "registry_table", "tools_table", "registry_grants",
)
"""Registration/publishing CLI keys: [tool.apx.deploy]. Sub-project 3b-1."""


def static_agent_setting(agent_py: Path, key: str) -> Any:
    """Literal ``key=`` declared for ``agent`` in *agent_py*, or None.

    Reads the constructor assigned to ``agent`` and any later top-level
    ``agent.configure(...)`` call (the later literal wins). Never imports: heuristics
    (target detection, scans across projects, the shell prompt, deploy's pre-import
    config) must not run another project's import-time code. Anything that isn't a
    literal keyword there is None (sub-project 3b-2/3b-3b)."""
    import ast

    try:
        tree = ast.parse(agent_py.read_text())
    except (OSError, SyntaxError, ValueError):
        return None

    def _literal(call: ast.Call) -> Any:
        for keyword in call.keywords:
            if keyword.arg == key:
                try:
                    return ast.literal_eval(keyword.value)
                except (ValueError, TypeError, SyntaxError):
                    return None
        return None

    found: Any = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign):
            targets, value = [node.target], node.value
        elif (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
              and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "configure"
              and isinstance(node.value.func.value, ast.Name) and node.value.func.value.id == "agent"):
            literal = _literal(node.value)
            found = literal if literal is not None else found
            continue
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == "agent" for t in targets):
            found = _literal(value) if isinstance(value, ast.Call) else None
    return found


def parse_python_source(path: Path) -> ast.Module | None:
    """Statically parse *path* without importing it.

    Returns None when the file is missing, unreadable or unparseable (the same
    tolerance ``static_agent_setting`` applies). Parse errors the caller must
    see are raised only when the caller parses the file itself."""
    try:
        return ast.parse(path.read_text())
    except (OSError, SyntaxError, ValueError):
        return None


def named_callee(call: ast.Call) -> str | None:
    """The resolved callee name of *call*: bare ``Name`` (``DataAgent(...)``)
    or ``Attribute`` attr (``mod.DataAgent(...)``); other shapes are None.
    Shared by ``iter_named_calls`` and the durable entrypoint surface scan,
    which must walk once so surface calls and route decorators keep their
    entry order."""
    fn = call.func
    if isinstance(fn, ast.Name):
        return fn.id
    if isinstance(fn, ast.Attribute):
        return fn.attr
    return None


def iter_named_calls(tree: ast.Module, names: set[str]) -> Iterator[tuple[str, ast.Call]]:
    """Yield ``(callee_name, call)`` for each call whose resolved callee is in *names*.

    Shared static scan behind the agent.py constructor checks (doctor data
    source, UI knowledge grounding, preview resource specs)."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = named_callee(node)
        if name is not None and name in names:
            yield name, node


def _fold_deploy_table(data: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    """Merge ``[tool.apx.deploy]`` (name, host, bindings, DeployConfig keys) into agent *fields*; other keys stay put."""
    table = data.get("tool", {}).get("apx", {}).get("deploy")
    if not table:
        return fields
    from ._models import DeployConfig

    merged = dict(fields)
    deploy = dict(merged.get("deploy", {}))
    for key, value in table.items():
        # Only 3a's keys fold in; Apps-target metadata (target, bundle_name, app_name) has its own readers.
        if key not in ("name", "host", "bindings") and key not in DeployConfig.model_fields:
            continue
        if key in ("name", "host", "bindings"):
            target, label, suffix = merged, key, ""
        else:
            target, label, suffix = deploy, f"deploy.{key}", ".deploy"
        if key in target and target[key] != value:
            raise ValueError(f"{label} is declared in both [tool.apx.agent{suffix}] and [tool.apx.deploy] "
                             "with different values; keep [tool.apx.deploy].")
        target[key] = value
    if deploy:
        merged["deploy"] = deploy
    if merged and "name" not in merged:
        name = data.get("project", {}).get("name")
        if name:
            merged["name"] = name
    return merged


def _agent_config_fields(
    path: Path, section_path: tuple[str, ...], from_agent_py: set[str] | None = None,
) -> dict[str, Any] | None:
    """AgentConfig fields declared at ``section_path`` in *path*, or None.

    For the APX section, ``[tool.apx.deploy]`` is folded in (sub-project 3a). Keys
    read statically from agent.py are added to *from_agent_py* when given."""
    import tomllib

    with open(path, "rb") as f:
        data = tomllib.load(f)
    section = data
    for key in section_path:
        section = section.get(key, {})
        if not section:
            break
    # [tool.apx.agent] is rejected, not read. Deploy keys and agent.py literals still fold in below.
    if section_path == _AGENT_SECTION or not section:
        fields: dict[str, Any] = {}
    else:
        fields = {k: v for k, v in section.items() if k in AgentConfig.model_fields}
    static = from_agent_py if from_agent_py is not None else set()
    if section_path == _AGENT_SECTION:
        fields = _fold_deploy_table(data, fields)
        if fields:
            # Deploy routes on target, and checks/provisions stores, before importing agent.py;
            # read literal declarations statically when the TOML has none (3b-3b). A non-literal
            # Python value (e.g. MemoryBackendConfig(...)) is left to the post-import merge.
            agent_py = path.parent / "agent.py"
            for key in ("target", "model"):  # model too, so a bad one fails before deploy side effects
                value = static_agent_setting(agent_py, key) if key not in fields else None
                if isinstance(value, str):
                    fields[key] = value
                    static.add(key)
            for key in ("memory", "session"):
                value = static_agent_setting(agent_py, key) if key not in fields else None
                if isinstance(value, dict):
                    fields[key] = value
                    static.add(key)
    # Deploy-envelope keys alone do not declare an agent config.
    return fields if fields else None


def _resolve_agent_pyproject(
    section_path: tuple[str, ...] = ("tool", "apx", "agent"),
    pyproject_path: Path | str | None = None,
) -> Path | None:
    """Locate the project used by agent loading and evaluation.

    ``section_path`` defaults to ``("tool", "apx", "agent")`` for APX compatibility.
    Override to e.g. ``("tool", "agent")`` for standalone projects.

    ``pyproject_path`` can be an explicit path to the pyproject.toml file.
    When omitted, the search order is:

    1. Walk up from ``Path.cwd()`` — but only if the found pyproject declares
       agent config in ``section_path``. The operator ran the command from the
       project, so that IS the project (#437: the ``apx-agent`` console script
       lives in the framework venv's ``bin/``, so the ``__main__`` walk-up used
       to find the framework repo's pyproject and shadow the project's).
    2. Walk up from ``__main__.__file__`` — the entry-point module (e.g. the
       consumer's ``app.py``). Covers serving a project from elsewhere, such
       as deployed Databricks Apps launching ``app.py`` directly.
    3. Walk up from ``Path.cwd()`` unconditionally — final fallback for
       interactive / test use.
    """
    import os
    import sys

    env_pyproject = os.environ.get("APX_PYPROJECT")
    if pyproject_path is not None:
        resolved = Path(pyproject_path)
    elif env_pyproject:
        # Explicit override — `apx-agent run <spec>.yaml` sets this to the
        # generated project's pyproject so config resolution can't fall through
        # to a nearer pyproject (e.g. the consumer's top-level project) via
        # the cwd/__main__ heuristics.
        resolved = Path(env_pyproject)
    else:
        resolved = None
        # 1. cwd, when its pyproject actually declares agent config (#437).
        cwd_pyproject = _find_pyproject_upward(Path.cwd())
        if cwd_pyproject is not None and _agent_config_fields(cwd_pyproject, section_path) is not None:
            resolved = cwd_pyproject
        # 2. __main__'s location — the consumer's entry point when serving
        #    from outside the project directory.
        if resolved is None:
            main_mod = sys.modules.get("__main__")
            main_file = getattr(main_mod, "__file__", None) if main_mod else None
            if main_file:
                resolved = _find_pyproject_upward(Path(main_file).parent)
        # 3. Fallback to cwd even without agent config (returns None below).
        if resolved is None:
            resolved = cwd_pyproject

    return resolved


def _load_agent_config(
    section_path: tuple[str, ...] = ("tool", "apx", "agent"),
    pyproject_path: Path | str | None = None,
) -> AgentConfig | None:
    """Read config from the resolved agent project. Returns None if absent."""
    import logging
    import os

    resolved = _resolve_agent_pyproject(section_path, pyproject_path)
    if resolved is None or not resolved.exists():
        return None

    from ._tool_config import reject_legacy_tool_config

    reject_legacy_tool_config(str(resolved))
    from_agent_py: set[str] = set()
    fields = _agent_config_fields(resolved, section_path, from_agent_py)
    if fields is None:
        return None
    runtime_name = os.environ.get("APX_AGENT_NAME")
    if runtime_name is not None:
        runtime_name = runtime_name.strip()
        if not runtime_name:
            raise ValueError("APX_AGENT_NAME must not be blank")
        fields["name"] = runtime_name
    config = AgentConfig(**fields)
    config._from_agent_py = frozenset(from_agent_py)
    logging.getLogger(__name__).info(
        "[%s] loaded from %s (name=%s)", ".".join(section_path), resolved, config.name
    )
    return config


# ---------------------------------------------------------------------------
# Schema helpers
# ---------------------------------------------------------------------------


def _schema_for_model(model: type[BaseModel] | None) -> dict[str, Any]:
    """JSON schema for a tool input model.

    A zero-argument tool (``model is None``) advertises the empty-object
    schema — never ``null`` — so the A2A card's ``inputSchema`` matches what
    the LLM bind sends to FMAPI (#439).
    """
    if model is None:
        return dict(_EMPTY_INPUT_SCHEMA)
    return model.model_json_schema()


def _schema_for_return(fn: _ToolFn) -> dict[str, Any] | None:
    hints = get_type_hints(fn)
    return_type = hints.get("return")
    if return_type is None or return_type is type(None):
        return None
    if isinstance(return_type, type) and issubclass(return_type, BaseModel):
        return return_type.model_json_schema()
    return {"type": "string"}
