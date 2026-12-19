"""Compile apx-agent declarative agents to a LangGraph runtime.

Translates apx-agent's BaseAgent tree into a LangGraph StateGraph that runs on
Databricks' supported primitives (LangGraph + databricks-langchain). Tools
expressed as plain typed Python functions are adapted into langchain
StructuredTools; FastAPI ``Dependencies.*`` parameters are resolved at compile
time and captured in closures so the LLM never sees them.

User-scoped OBO auth is preserved separately from the ambient App service
client. Compiled tools close over the client selected by their declared
dependency, so downstream Databricks calls run under the intended identity.

Supported agent types and their LangGraph topologies:

  * ``LlmAgent``        → ``langchain.agents.create_agent`` node
  * ``SequentialAgent`` → linear ``StateGraph`` (START → s_0 → ... → s_n → END)
  * ``ParallelAgent``   → fan-out / fan-in via ``add_messages`` reducer
  * ``LoopAgent``       → outer loop w/ ``finish_loop`` sentinel + iteration cap
  * ``RouterAgent``     → router decision node + conditional edges to targets
  * ``HandoffAgent``    → conditional edges driven by ``transfer_to_*`` tool calls

Requires ``langgraph`` (included in apx-agent's required dependencies).
"""

from __future__ import annotations

import contextvars
import inspect
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

# Hoisted so TypedDicts defined inside compile functions (e.g. LoopState) can
# reference ``Annotated[list, add_messages]``. ``get_type_hints`` evaluates the
# class body in the module's globals later, not in the function's local scope.
from typing_extensions import Annotated, TypedDict

try:  # pragma: no cover — defensive guard
    from langgraph.graph.message import add_messages
except ImportError:  # pragma: no cover — let downstream code raise on use
    add_messages = None  # type: ignore[assignment]

from ._agents import (
    BaseAgent,
    GraphAgent,
    HandoffAgent,
    KeywordRouter,
    LlmAgent,
    LoopAgent,
    ParallelAgent,
    RouterAgent,
    SEQUENTIAL_CONTINUATION,
    SequentialAgent,
    _has_typed_output,
    _has_step_policy,
    handoff_transfer_description,
)
from ._defaults import (
    _get_principal,
    _get_progress,
    _get_request,
    _get_request_context,
    _get_sql_runner,
    _get_tenant_sql_runner,
    _get_user_client,
    _get_workspace_client,
    get_databricks_headers,
)
from ._budget import cap_for, usd_cap_for
from ._contracts import HANDOFF_PATH_KEY
from ._errors import OutputValidationError
from ._mlflow_tracing import emit_progress
from ._tool_search import (
    deferred_tools_middleware,
    is_deferred,
    make_tool_search_fn,
)
from ._obo import _header_lookup, remote_hop_headers
from ._remote import RemoteDatabricksAgent, _RemoteLeafBinding
from ._inspection import (
    _EmptyToolInput,
    _inspect_tool_fn,
    _make_input_model,
    _state_param_name,
    _tool_dependency_callables,
)
from ._state_tool import _make_stateful_langchain_tool

if TYPE_CHECKING:
    from databricks.sdk import WorkspaceClient
    from fastapi import Request
    from ._eval_fixtures import _FixtureReplay
    from ._event_sink import EventSink
    from ._tenant_sql import TenantSqlSession

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Compile context
# ---------------------------------------------------------------------------


@dataclass
class CompileContext:
    """Per-compile context with distinct service and user credentials.

    The user client is absent when no forwarded identity is available. Tools
    close over the client selected by their declared dependency; a missing
    user client never falls back to the service client.
    """

    service_ws: "WorkspaceClient | None"
    user_ws: "WorkspaceClient | None"
    model: str
    headers: Any | None = None  # DatabricksAppsHeaders or None for local dev
    checkpointer: Any | None = None
    """Optional LangGraph checkpointer (BaseCheckpointSaver) for thread-scoped
    short-term memory. Applied to the ``create_agent`` runtime (LlmAgent path).
    Must be process-scoped (shared across per-request compiles) to persist
    across turns. Requires a ``thread_id`` in the invoke config."""
    request: "Request | None" = None
    remote_leaf_bindings: Mapping[str, _RemoteLeafBinding] = field(default_factory=dict)
    logical_predecessor: str | None = None
    logical_name: str | None = None
    escalate_failures: bool = False
    step_path: tuple[str, ...] = ()
    step_output: bool = False
    """This leaf is a ``SequentialAgent`` step: its validated output is a step
    output (#1467). Set for every sequence step; ``step_path`` stays empty for
    non-protected sequences, so it cannot signal this alone."""
    fixture_replay: _FixtureReplay | None = None
    platform_tools: dict[str, list[Any]] | None = None
    """agent.toml tools by id, already materialized (see _platform_tools).
    None = not provided (only the durable host materializes them)."""
    tenant_mode: bool = False
    """The agent declares ``tenant_sql``: principals are tenant-scoped."""
    tenant: "TenantSqlSession | None" = None
    """The request's resolved tenant; never stored on ``user_ws``."""
    tenant_fallback_warehouse: str | None = None
    """``query_identity=`` only (#1448): the request named no claim, so
    ``Dependencies.TenantSql`` runs on this warehouse as the OBO user when one
    is present, else as the app service principal."""
    steering: Any | None = None
    """Optional ``SteeringDrain`` (#1404): drained at every ``before_model``
    loop boundary, so pending steering input enters as user messages between
    model calls, never mid tool call."""
    request_context: Mapping[str, Any] | None = None
    """The turn's structured per-request app data (#1454), injected into tools
    that declare ``Dependencies.RequestContext``. Shared by every member of a
    composite agent through this one context; never in model input."""
    event_sink: "EventSink | None" = None
    """The root agent's event sink (#1467): one ``step.output`` event per
    validated step output. None (the default) emits nothing."""


def _request_principal(ctx: CompileContext) -> str | None:
    """The memory principal: the OBO user, tenant-scoped when a claim resolved."""
    user_id = ctx.headers.user_id if ctx.headers else None
    if not ctx.tenant_mode:
        return user_id
    if ctx.tenant is None:
        # query_identity= with no claim on the request: the caller's own
        # principal (or None for the app SP), never tenant-scoped.
        return user_id if ctx.tenant_fallback_warehouse is not None else None
    from ._tenant_sql import tenant_principal

    return tenant_principal(user_id, ctx.tenant.tenant_id)


# ---------------------------------------------------------------------------
# Dependency resolution registry
# ---------------------------------------------------------------------------


def _tenant_sql_runner(ctx: CompileContext) -> Any:
    """The ``Dependencies.TenantSql`` runner for ``ctx``, or ``None`` (refused).

    A resolved tenant runs as its claim token. ``query_identity=`` with no
    claim on the request runs as the OBO user when one is present, else as the
    app service principal — always on the pinned warehouse, never auto-selected.
    """
    from ._sql import run_sql

    if ctx.tenant is not None:
        return ctx.tenant.run
    if ctx.tenant_fallback_warehouse is None:
        return None
    ws = ctx.user_ws if ctx.user_ws is not None else ctx.service_ws
    if ws is None:
        return None
    warehouse_id = ctx.tenant_fallback_warehouse
    return lambda q: run_sql(ws, q, warehouse_id=warehouse_id, warm_up=False)


_EMPTY_REQUEST_CONTEXT: Mapping[str, Any] = MappingProxyType({})


def _request_context_view(ctx: CompileContext) -> Mapping[str, Any]:
    """A read-only view of the turn's request context (#1454) for one tool."""
    if ctx.request_context is None:
        return _EMPTY_REQUEST_CONTEXT
    return MappingProxyType(dict(ctx.request_context))


def _make_dep_resolvers(ctx: CompileContext) -> dict[Any, Any]:
    """Map FastAPI dependency callables to their resolved values for ``ctx``."""
    from ._sql import run_sql

    user_ws = ctx.user_ws
    return {
        _get_workspace_client: ctx.service_ws,
        _get_user_client: user_ws,
        get_databricks_headers: ctx.headers,
        _get_sql_runner: None if user_ws is None else lambda q: run_sql(user_ws, q),
        _get_tenant_sql_runner: _tenant_sql_runner(ctx),
        _get_principal: _request_principal(ctx),  # E3b
        _get_progress: emit_progress,  # tool progress → trace span events
        _get_request: ctx.request,
        _get_request_context: _request_context_view(ctx),
    }


def _resolve_deps_for_fn(fn: Any, ctx: CompileContext) -> dict[str, Any]:
    """Resolve all FastAPI dependency parameters of ``fn`` against ``ctx``."""
    resolvers = _make_dep_resolvers(ctx)

    resolved: dict[str, Any] = {}
    for dep_name, target in _tool_dependency_callables(fn).items():
        if target is _get_workspace_client and ctx.service_ws is None:
            raise ValueError(
                f"Tool {fn.__name__!r} requires a service WorkspaceClient for "
                f"dependency {dep_name!r}, but none was provided."
            )
        if target is _get_request and ctx.request is None:
            raise ValueError(
                f"Tool {fn.__name__!r} requires request context for dependency "
                f"{dep_name!r}, but none was provided."
            )
        if target not in resolvers:
            raise ValueError(
                f"No compile-time resolver registered for {target.__qualname__!r} "
                f"(parameter {dep_name!r} of tool {fn.__name__!r}). "
                f"Register it in _make_dep_resolvers."
            )
        resolved[dep_name] = resolvers[target]
    return resolved


# ---------------------------------------------------------------------------
# Tool adapter: apx-agent typed fn → langchain StructuredTool
# ---------------------------------------------------------------------------


def _make_langchain_tool(fn: Any, ctx: CompileContext) -> Any:
    """Wrap an apx-agent tool function as a langchain ``StructuredTool``.

    Dependencies resolve against ``ctx`` and are captured in a closure; the
    LLM-visible schema contains only plain typed parameters.
    """
    from langchain_core.tools import StructuredTool

    signature = _inspect_tool_fn(fn)
    input_model = _make_input_model(fn, signature.plain_params)
    if input_model is None:
        # Zero-argument tool: without an explicit args_schema, langchain infers
        # one from the **kwargs wrapper and emits "additionalProperties": true,
        # which FMAPI rejects with 400 at the first LLM call (#439).
        input_model = _EmptyToolInput
    resolved_deps = _resolve_deps_for_fn(fn, ctx)
    is_async = inspect.iscoroutinefunction(fn)
    state_param = _state_param_name(fn)
    dep_targets = _tool_dependency_callables(fn)
    dependencies = set(dep_targets.values())
    missing_user_identity = ctx.user_ws is None and bool(
        dependencies & {_get_user_client, _get_sql_runner}
    )
    # A TenantSql tool with no resolved runner — no claim token, and no
    # query_identity fallback (pinned warehouse plus a client) — is refused,
    # never run under another identity.
    missing_tenant = any(
        target is _get_tenant_sql_runner and resolved_deps.get(name) is None
        for name, target in dep_targets.items()
    )

    if missing_user_identity or missing_tenant:
        from ._obo import ApxIdentityError

        message = (
            f"Tool {fn.__name__!r} requires a resolved tenant, but this request "
            "did not provide one; refusing."
            if missing_tenant
            else f"Tool {fn.__name__!r} requires an OBO user identity, but this request "
            "did not provide one."
        )
        if is_async:
            async def _reject_missing_user_async(**kwargs: Any) -> Any:
                raise ApxIdentityError(message)

            _reject_missing_user_async.__name__ = fn.__name__
            _reject_missing_user_async.__doc__ = fn.__doc__
            fn = _reject_missing_user_async
        else:
            def _reject_missing_user_sync(**kwargs: Any) -> Any:
                raise ApxIdentityError(message)

            _reject_missing_user_sync.__name__ = fn.__name__
            _reject_missing_user_sync.__doc__ = fn.__doc__
            fn = _reject_missing_user_sync

    if state_param is not None:
        return _make_stateful_langchain_tool(
            fn, state_param, resolved_deps, input_model, is_async
        )

    if is_async:
        async def _async_wrapper(**kwargs: Any) -> Any:
            return await fn(**kwargs, **resolved_deps)

        def _sync_bridge(**kwargs: Any) -> Any:
            # langgraph's *sync* graph.invoke() path (used by the Apps
            # /invocations and ChatAgent runtimes) calls tools synchronously —
            # and a coroutine-only StructuredTool raises "does not support sync
            # invocation". Bridge to the coroutine here so async tools (sql_tool,
            # genie_tool, uc_function_tool, ...) work in the sync path too.
            return _run_coroutine_sync(lambda: fn(**kwargs, **resolved_deps))

        _async_wrapper.__name__ = _sync_bridge.__name__ = fn.__name__
        _async_wrapper.__doc__ = _sync_bridge.__doc__ = fn.__doc__
        return StructuredTool.from_function(
            func=_sync_bridge,
            coroutine=_async_wrapper,
            name=fn.__name__,
            description=(fn.__doc__ or fn.__name__).strip(),
            args_schema=input_model,
        )

    def _sync_wrapper(**kwargs: Any) -> Any:
        from ._step_contract import run_sync_tool

        return run_sync_tool(fn, **kwargs, **resolved_deps)

    _sync_wrapper.__name__ = fn.__name__
    _sync_wrapper.__doc__ = fn.__doc__
    return StructuredTool.from_function(
        func=_sync_wrapper,
        name=fn.__name__,
        description=(fn.__doc__ or fn.__name__).strip(),
        args_schema=input_model,
    )


# ---------------------------------------------------------------------------
# Model factory — UC AI Gateway client, with provider request-shape quirks
# ---------------------------------------------------------------------------


def _build_chat_databricks(
    endpoint: str,
    *,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> Any:
    """Build the ChatDatabricks for an agent's compile path.

    Delegates to the public ``get_llm`` factory, which always sets
    ``use_ai_gateway=True`` and routes by model-name prefix for
    provider-specific quirk defenses (e.g., stripping ``temperature``/``top_p``
    for GPT-5 family models). See ``apx_agent._llm`` for the full
    provider-compat rationale.

    ``temperature``/``max_tokens`` are forwarded to the underlying client only
    when set, so ``LlmAgent`` generation knobs take effect. Models that reject
    a knob (e.g. the GPT-5 reasoning family strips ``temperature``) still drop
    it defensively inside ``get_llm``.
    """
    from ._llm import get_llm

    kwargs: dict[str, Any] = {}
    if temperature is not None:
        kwargs["temperature"] = temperature
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    return get_llm(endpoint, **kwargs)


# ---------------------------------------------------------------------------
# Per-agent compilers
# ---------------------------------------------------------------------------


def _gateway_refusal_middleware() -> Any:
    """Turn a gateway DENY raised by the chat model into the assistant message.

    ``get_llm`` raises :class:`GatewayRefusal` when the completion carries
    ``databricks_service_policy``. Leaving that exception to escape the graph
    is a generic failed turn. The refusal text is the user-visible reply.
    """
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import AIMessage

    from ._errors import GatewayRefusal

    class _GatewayRefusalMiddleware(AgentMiddleware):
        def wrap_model_call(self, request: Any, handler: Any) -> Any:
            try:
                return handler(request)
            except GatewayRefusal as exc:
                return AIMessage(content=str(exc))

        async def awrap_model_call(self, request: Any, handler: Any) -> Any:
            try:
                return await handler(request)
            except GatewayRefusal as exc:
                return AIMessage(content=str(exc))

    return _GatewayRefusalMiddleware()


def _governance_exception_middleware() -> Any:
    """Middleware that converts governance exceptions into tool error results.

    ``before_tool`` guards (Governance reject, PolicyGate DENY/ASK) and
    cancellable tools signal via exceptions — ``PermissionError`` (incl.
    ``ApprovalRequired``) and ``ToolCancelled``. A tool author also opts a
    plain operational failure into containment by raising ``ToolError`` (#562):
    a denied query or missing table an investigation agent should *reason
    about*, not die on. Without this middleware LangGraph's tool node re-raises
    all of them, which kills the WHOLE turn — in a ``SequentialAgent`` one
    tool raise aborts every downstream step as an opaque HTTP 500.

    Converting them to error ``ToolMessage``s keeps the loop alive — the
    LLM reads the reason (the exception message carries it) and can
    respond. Genuine bugs (TypeError, KeyError, a bare RuntimeError) are NOT
    ``ToolError`` and still propagate and fail loud, so a real defect is never
    hidden behind a plausible tool message.

    Implements BOTH the sync (``wrap_tool_call``) and async
    (``awrap_tool_call``) hooks: the served ``/invocations``/ChatAgent paths
    call tools synchronously, but ``LangGraphExecutor`` drives the graph with
    ``astream``. A sync-only middleware made tool-calling agents raise
    ``NotImplementedError`` on the async path (#243).

    :returns: An ``AgentMiddleware`` for ``create_agent(middleware=[...])``.
    """
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import ToolMessage

    from ._cancellation import ToolCancelled
    from ._errors import ToolError

    # Exceptions a tool call may raise that are legible signals, not bugs:
    # governance rejections/cancellation and an author-declared operational
    # failure (ToolError, #562). Each is contained as an error ToolMessage;
    # anything not in this tuple propagates and fails loud.
    _CONTAINED = (PermissionError, ToolCancelled, ToolError)

    def _to_error(request: Any, exc: Exception) -> ToolMessage:
        return ToolMessage(
            content=f"Error: {exc}",
            tool_call_id=request.tool_call["id"],
            status="error",
        )

    class _GovernanceErrorMiddleware(AgentMiddleware):
        def wrap_tool_call(self, request: Any, handler: Any) -> Any:
            try:
                return handler(request)
            except _CONTAINED as exc:
                return _to_error(request, exc)

        async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
            try:
                return await handler(request)
            except _CONTAINED as exc:
                return _to_error(request, exc)

    return _GovernanceErrorMiddleware()


def _authoritative_output_middleware(tool_name: str) -> Any:
    """Stop after the current invocation's output-tool batch, before another model call."""
    from langchain.agents.middleware import AgentMiddleware, AgentState, hook_config
    from langchain_core.messages import AIMessage

    class OutputState(AgentState):
        _apx_output_start: int

    class _AuthoritativeOutputMiddleware(AgentMiddleware):
        state_schema = OutputState

        def before_agent(self, state: Any, runtime: Any) -> dict[str, Any]:
            return {"_apx_output_start": len(state["messages"])}

        @hook_config(can_jump_to=["end"])
        def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
            # ToolNode has finished the entire batch; the outer wrapper validates it.
            if any(call["name"] == tool_name
                   for message in state["messages"][state["_apx_output_start"]:]
                   if isinstance(message, AIMessage) for call in message.tool_calls):
                return {"jump_to": "end"}
            return None

    return _AuthoritativeOutputMiddleware()


def _trim_to_window(messages: list[Any], fixed: list[Any], budget: int) -> list[Any]:
    """Drop the oldest turns so ``fixed + kept`` fits ``budget`` approximate tokens.

    A turn starts at a ``HumanMessage`` and carries its AI tool calls and their
    ``ToolMessage`` results, so cutting only at turn starts never splits a pair.
    System messages are always kept. The latest turn is kept even if it alone
    is over budget. Tokens are estimated by langchain's
    ``count_tokens_approximately`` (~4 chars per token plus per-message overhead).
    """
    from langchain_core.messages import HumanMessage, SystemMessage
    from langchain_core.messages.utils import count_tokens_approximately

    system = [m for m in messages if isinstance(m, SystemMessage)]
    rest = [m for m in messages if not isinstance(m, SystemMessage)]
    starts = [0, *(i for i, m in enumerate(rest) if i and isinstance(m, HumanMessage))]
    start = next(
        (i for i in starts if count_tokens_approximately([*fixed, *system, *rest[i:]]) <= budget),
        starts[-1],
    )
    return [*system, *rest[start:]]


def _context_window_middleware(budget: int) -> Any:
    """Fit what each model call sees to ``context_window_tokens`` (#1086, #1403).

    Layered compaction, least to most lossy, stopping as soon as the prompt
    fits: stage 1 clears old tool-result bodies and binary blocks outside the
    recent window (:func:`_compaction.clear_old_tool_results`); stage 3 drops
    the oldest whole turns (``_trim_to_window``) only when the cleared prompt
    still exceeds the budget. Stage 2 (summarizing older history into a
    stored compaction item) runs earlier, at conversation-history load. Only
    the request sent to the model is overridden; graph state (and so the
    checkpointed conversation history) keeps every message.
    """
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages.utils import count_tokens_approximately

    from ._compaction import clear_old_tool_results

    def _compacted(request: Any) -> Any:
        fixed = [m for m in (request.system_message,) if m is not None]
        if count_tokens_approximately([*fixed, *request.messages]) <= budget:
            return request
        cleared = clear_old_tool_results(request.messages)
        return request.override(messages=_trim_to_window(cleared, fixed, budget))

    class _ContextWindowMiddleware(AgentMiddleware):
        def wrap_model_call(self, request: Any, handler: Any) -> Any:
            return handler(_compacted(request))

        async def awrap_model_call(self, request: Any, handler: Any) -> Any:
            return await handler(_compacted(request))

    return _ContextWindowMiddleware()


def _memory_recall_middleware(agent: LlmAgent, ctx: CompileContext) -> Any | None:
    """Inject the caller's recalled memories into the system prompt each turn (#1087).

    Active when declared ``memory=`` attached a store and ``auto_recall`` is on.
    The principal is resolved exactly like the declared ``recall`` tool: the
    per-request OBO user (``X-Forwarded-User``) wins, else the attach-time
    default. The block rides on the model request's system message only, so it
    never enters graph state or the saved conversation history. A failed recall
    is logged and the turn continues without memories.
    """
    store = getattr(agent, "_apx_memory_store", None)
    cfg = getattr(agent, "_apx_memory_config", None)
    if store is None or cfg is None or not cfg.auto_recall:
        return None
    request_principal = _request_principal(ctx)
    # Tenant mode never recalls under the attach-time default principal.
    principal = request_principal if ctx.tenant_mode else (
        request_principal or getattr(agent, "_apx_memory_principal", None)
    )
    if not principal:
        return None

    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import HumanMessage, SystemMessage

    from ._memory import RecallOptions
    from ._prompt_assembly import assemble_memory_context

    def _block(query: str) -> str:
        try:
            return assemble_memory_context(
                store,
                RecallOptions(
                    principal_id=principal,
                    query=query,
                    k=cfg.recall_k,
                ),
                min_score=cfg.recall_min_score,
                namespaces=cfg.recalled_namespaces(),
            )
        except Exception as exc:  # a broken store must not fail the turn
            logger.warning("memory auto-recall failed; continuing without memories: %s", exc)
            return ""

    def _with_memories(request: Any) -> Any:
        queries = [m.text for m in request.messages if isinstance(m, HumanMessage)]
        if not queries:
            return request
        block = _block(queries[-1])
        if not block:
            return request
        base = request.system_message
        text = block if base is None else f"{base.text}\n\n{block}"
        return request.override(system_message=SystemMessage(content=text))

    class _MemoryRecallMiddleware(AgentMiddleware):
        def wrap_model_call(self, request: Any, handler: Any) -> Any:
            return handler(_with_memories(request))

        async def awrap_model_call(self, request: Any, handler: Any) -> Any:
            return await handler(_with_memories(request))

    return _MemoryRecallMiddleware()


def _steering_middleware(steering: Any) -> Any:
    """Drain pending steering input into the turn at every model-call boundary.

    ``before_model`` runs at the head of every agent loop iteration — after a
    tool batch has fully returned, never in the middle of a tool call — so an
    injected ``HumanMessage`` always lands after complete tool results, and is
    persisted with the turn in application order (#1404).
    """
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.messages import HumanMessage

    def _drained() -> list[Any]:
        return [
            HumanMessage(content=p.content, id=p.message_id)
            for p in steering.drain()
        ]

    class _SteeringMiddleware(AgentMiddleware):
        def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
            messages = _drained()
            return {"messages": messages} if messages else None

        async def abefore_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
            return self.before_model(state, runtime)

    return _SteeringMiddleware()


def _compile_llm_agent(
    agent: LlmAgent,
    ctx: CompileContext,
    *,
    bake_prompt: bool = True,
    extra_tools: list[Any] | None = None,
) -> Any:
    """Compile an ``LlmAgent`` into a ``create_agent`` runnable.

    ``bake_prompt=False`` builds the agent with no system prompt — used for
    ``{key}``-templated agents, where the wrapper node renders the instructions
    from state per-invocation and injects them as a SystemMessage (G3).

    ``extra_tools`` are appended after the agent's own tools — used by
    ``LoopAgent`` (finish-loop tool) and ``HandoffAgent`` (transfer tools) so a
    wrapped inner agent is compiled through this governed path (middleware,
    callbacks, state_schema, generation config) instead of a bare create_agent.
    """
    from langchain.agents import create_agent

    from ._callbacks import build_callback_handler

    unresolved = agent._output_schema_ref if agent._output_schema_ref is not None else agent._input_schema_ref
    if unresolved is not None:
        # Composite constructors resolve refs against sibling steps; one left
        # here was declared outside any composition that can resolve it.
        raise ValueError(
            f"unresolved contract ref {unresolved!r} on {agent._name!r}: declare the "
            "referenced agent or tool as a sibling step of the same SequentialAgent "
            "or HandoffAgent"
        )

    author_fns = list(agent._tool_fns)
    tools = [
        ctx.fixture_replay.tool(fn, ctx.step_path) if ctx.fixture_replay is not None
        else _make_langchain_tool(fn, ctx)
        for fn in author_fns
    ]
    # agent.toml tools stay always visible (like extra_tools) under deferred loading.
    if agent._platform_tool_refs and ctx.platform_tools is None:
        raise ValueError(
            f"{agent._name}: platform_tools() requires the durable_agent_server runtime, "
            "which materializes agent.toml tools; this host does not."
        )
    available = ctx.platform_tools or {}
    platform = [
        t
        for ref in agent._platform_tool_refs
        for i in sorted(ref.ids or available)
        for t in available.get(i, [])
    ]
    extra = [*platform, *(extra_tools or [])]
    if extra:
        tools = tools + extra
    # MCP servers name their own tools, so a clash only shows once materialized.
    names = [t.name for t in tools]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise ValueError(f"{agent._name}: duplicate tool name(s) {', '.join(map(repr, duplicates))}; "
                         "rename the Python tool or the platform tool.")
    middleware = [_gateway_refusal_middleware(), _governance_exception_middleware()]
    if ctx.steering is not None:
        middleware.append(_steering_middleware(ctx.steering))
    if agent._output_tool is not None:
        middleware.append(_authoritative_output_middleware(agent._output_tool))
    if ctx.escalate_failures:
        from ._step_contract import unavailable_middleware

        middleware.append(unavailable_middleware())
    if ctx.fixture_replay is not None:
        middleware.append(ctx.fixture_replay.middleware(ctx.step_path))
    # Recall first (outer) so the context window budgets the memory block too.
    if (recall := _memory_recall_middleware(agent, ctx)) is not None:
        middleware.append(recall)
    if agent._context_window_tokens is not None:
        middleware.append(_context_window_middleware(agent._context_window_tokens))
    # Deferred loading (#767) still registers every author tool on create_agent
    # so ToolNode can execute a revealed call. Middleware hides those tools
    # from the model until tool_search writes their names into state.
    # extra_tools (Loop finish_loop, Handoff transfer_to_*) stay always visible.
    if is_deferred(agent):
        search_fn = make_tool_search_fn(author_fns)
        search_tool = _make_langchain_tool(search_fn, ctx)
        searchable = tools[: len(author_fns)]
        tools = [search_tool, *tools]
        middleware.append(
            deferred_tools_middleware(
                searchable_tools=searchable,
                search_tool=search_tool,
                always_visible=extra,
            )
        )
    llm = _build_chat_databricks(
        agent._overrides.get("model", ctx.model),
        temperature=getattr(agent, "_temperature", None),
        max_tokens=getattr(agent, "_max_tokens", None),
    )
    create_kwargs: dict[str, Any] = {
        "model": llm,
        "tools": tools,
        "system_prompt": (_instructions_with_grounding(agent) or None) if bake_prompt else None,
        "middleware": middleware,
    }
    # The keyed ``state`` channel is needed by state tools, session_budget
    # (state["session_tokens"]), and deferred tool_search (state["bound_tools"]).
    if (
        _agent_has_state_tool(agent)
        or cap_for(agent) is not None
        or usd_cap_for(agent) is not None
        or is_deferred(agent)
    ):
        create_kwargs["state_schema"] = state_schema()
    if ctx.checkpointer is not None:
        # Thread-scoped short-term memory: the create_agent runtime persists
        # graph state per ``thread_id`` between turns via this saver.
        create_kwargs["checkpointer"] = ctx.checkpointer
    runnable = create_agent(**create_kwargs)
    config: dict[str, Any] = {}
    handler = build_callback_handler(agent)
    if handler is not None:
        # LangChain's with_config propagates callbacks to every chain hop
        # inside the agent (LLM calls + tool calls), which is exactly the
        # surface our hooks want to observe.
        config["callbacks"] = [handler]
    # Cap tool-calling loops when the author set max_iterations.
    # Use ``is not None`` so ``max_iterations=0`` is an explicit cap
    # (recursion_limit=1), not a silent fall-through (#632).
    max_iter = getattr(agent, "_max_iterations", None)
    if max_iter is not None:
        # Each agent round is one LLM superstep plus (optionally) a tool
        # superstep; allow two graph supersteps per requested iteration so a
        # tool-calling turn isn't cut off mid-round, plus a small margin for
        # the terminal answer hop.
        # Authoritative completion adds one entry node and one gate per round.
        config["recursion_limit"] = max_iter * 3 + 3 if agent._output_tool is not None else max_iter * 2 + 1
    if config:
        runnable = runnable.with_config(**config)
    return runnable


def _sequential_continuation(state: dict[str, Any]) -> dict[str, Any]:
    """Between two sequential steps, append a user turn if the conversation ends
    with an assistant message.

    A compiled ``SequentialAgent`` shares one ``messages`` channel, so each step
    leaves its final ``AIMessage`` on the tail. The next LLM step would then send
    a conversation ending in an assistant message, which prefill-strict endpoints
    (e.g. Claude) reject. This mirrors ``SequentialAgent.run()``; the conditional
    fires only when a trailing assistant message actually exists, so it adds no
    turn for non-LLM tails and doesn't sniff the endpoint.
    """
    from langchain_core.messages import AIMessage, HumanMessage

    messages = state.get("messages") or []
    if messages and isinstance(messages[-1], AIMessage):
        return {"messages": [HumanMessage(content=SEQUENTIAL_CONTINUATION)]}
    return {}


def _compile_sequential_agent(agent: SequentialAgent, ctx: CompileContext) -> Any:
    """Compile a ``SequentialAgent`` into a linear ``StateGraph``."""
    from copy import deepcopy

    from langchain_core.messages import SystemMessage
    from langchain_core.runnables import RunnableLambda
    from langgraph.graph import END, START, StateGraph

    graph = StateGraph(state_schema())
    node_names: list[str] = []
    escalate = ctx.escalate_failures or agent._on_failure == "escalate"
    protected = escalate or _has_step_policy(agent) or ctx.fixture_replay is not None
    path = ctx.step_path or (agent._name or "sequence",)

    def _step(sub: BaseAgent, name: str, predecessor: str | None) -> Any:
        step_path = (*path, name)
        child_ctx = replace(ctx, escalate_failures=escalate, step_path=step_path if protected else ctx.step_path,
                            step_output=True, logical_predecessor=predecessor, logical_name=name)
        compiled = _compile_any(sub, child_ctx)
        if not agent._instructions and not protected:
            return compiled

        async def _node(state: dict[str, Any]) -> dict[str, Any]:
            from ._step_contract import StepTimeoutError, StepUnavailableError, escalation_message

            # Inject only within this sequence; nested instructions must not
            # become conversation state visible to later sibling sequences.
            child_input = deepcopy(state) if protected else dict(state)
            messages = child_input["messages"]
            if agent._instructions:
                messages = [SystemMessage(content=agent._instructions), *messages]
            evidence = state.get("_apx_step_evidence", [])
            try:
                result = await compiled.ainvoke({**child_input, "messages": messages})
            except (StepTimeoutError, StepUnavailableError, OutputValidationError) as exc:
                if not escalate:
                    raise
                if isinstance(exc, OutputValidationError):
                    if any(e["type"] in {"input_guardrail", "output_guardrail"} for e in exc.errors):
                        raise
                    reason, error, capability = "schema_miss", "Step output failed its declared schema.", "agent"
                elif isinstance(exc, StepTimeoutError):
                    reason, error, capability = "timeout", "Step exceeded its declared time budget.", "agent"
                else:
                    reason, error, capability = "unavailable", "Step capability is unavailable.", exc.capability
                packet = {
                    "status": "escalated", "availability": "unavailable", "capability": capability,
                    "error": error, "reason": reason, "failed_step": list(step_path), "evidence": evidence,
                }
                return {"messages": [escalation_message(packet)], "_apx_escalation": packet}

            packet = result.get("_apx_escalation")
            if packet is not None:
                return {"messages": [escalation_message(packet)], "_apx_escalation": packet}

            if protected:
                completed = result.get("_apx_step_evidence", evidence)
                result = {**result, "_apx_step_evidence": completed}
            if agent._instructions:
                result = {**result, "messages": result["messages"][len(messages):]}
            return result

        return RunnableLambda(lambda state: _invoke_node_sync(_node, state), afunc=_node)

    def _step_start_event(i: int, name: str) -> Any:
        """A node that emits one ``step_started`` custom stream event (#1468)
        just before step ``name`` runs — including wrapped (``output_schema``)
        steps, whose first output would otherwise surface only at completion.
        It also records the step's start clock (#1480) for the completed
        marker's ``duration_s``."""
        payload: dict[str, Any] = {
            "type": "step_started",
            "sequence": agent._name or "sequence",
            "step": name,
            "index": i,
            "path": [*path, name],
        }
        t0_key = "/".join((*path, name))

        async def _emit(state: dict[str, Any]) -> dict[str, Any]:
            from langgraph.config import get_stream_writer

            get_stream_writer()(payload)
            return {"_apx_step_t0": {**(state.get("_apx_step_t0") or {}), t0_key: time.monotonic()}}

        return RunnableLambda(lambda state: _invoke_node_sync(_emit, state), afunc=_emit)

    def _step_completed_event(i: int, name: str, halted: Callable[[dict[str, Any]], bool] | None) -> Any:
        """A node that emits one ``step_completed`` custom stream event (#1480)
        just after step ``name`` finishes: the ``step_started`` identity fields
        plus ``status`` (completed / halted / escalated) and wall-clock
        ``duration_s`` since the step's start marker (omitted when unknown,
        e.g. a turn resumed from a checkpoint written before this event)."""
        t0_key = "/".join((*path, name))

        def _payload(state: dict[str, Any]) -> dict[str, Any]:
            t0 = (state.get("_apx_step_t0") or {}).get(t0_key)
            if protected and state.get("_apx_escalation") is not None:
                status = "escalated"
            elif halted is not None and halted(state):
                status = "halted"
            else:
                status = "completed"
            payload: dict[str, Any] = {
                "type": "step_completed",
                "sequence": agent._name or "sequence",
                "step": name,
                "index": i,
                "path": [*path, name],
                "status": status,
            }
            if t0 is not None:
                payload["duration_s"] = round(time.monotonic() - t0, 3)
            return payload

        async def _emit(state: dict[str, Any]) -> dict[str, Any]:
            from langgraph.config import get_stream_writer

            get_stream_writer()(_payload(state))
            return {}

        return RunnableLambda(lambda state: _invoke_node_sync(_emit, state), afunc=_emit)

    start_names: list[str] = []
    done_names: list[str] = []
    for i, sub in enumerate(agent._agents):
        name = getattr(sub, "_name", None) or f"step_{i}"
        if name in node_names or name in start_names:
            name = f"{name}_{i}"  # disambiguate accidental collisions
        node_names.append(name)
        start = f"_apx_step_start_{i}"
        while start in node_names or start in start_names:
            start += "_"
        start_names.append(start)
        graph.add_node(start, _step_start_event(i, name))
        graph.add_node(name, _step(sub, name, node_names[-2] if i else ctx.logical_predecessor))
        graph.add_edge(start, name)

    if protected and not ctx.step_path:
        # Do not let caller-supplied or prior-turn failure/evidence state affect
        # a fresh sequence invocation. Nested sequences inherit this turn only.
        init_name = "_apx_sequence_start"
        while init_name in node_names:
            init_name += "_"
        graph.add_node(init_name, lambda state: {"_apx_escalation": None, "_apx_step_evidence": [], "_apx_step_t0": {}})
        graph.add_edge(START, init_name)
        entry_from = init_name
    else:
        entry_from = START
    from ._native_input import typed_entry_step

    entry = typed_entry_step(agent) if not ctx.step_path else None
    if entry is None:
        graph.add_edge(entry_from, start_names[0])
    else:
        # A typed data part skips the untyped intake and starts at the first typed step.
        typed_start = start_names[entry]
        graph.add_conditional_edges(
            entry_from,
            lambda state: typed_start if state.get("state", {}).get("_apx_typed_entry") == entry else start_names[0],
            {typed_start: typed_start, start_names[0]: start_names[0]},
        )
    def _halted(sub: BaseAgent, statuses: frozenset[str]) -> Callable[[dict[str, Any]], bool] | None:
        """A step's halt check: its declared status (output_key at output_status_path) is a halt
        status. A nested sequence halts its parent when any of its own steps halted it."""
        if isinstance(sub, SequentialAgent):
            checks = [c for c in (_halted(child, sub._halt_statuses) for child in sub._agents) if c is not None]
            return (lambda state: any(c(state) for c in checks)) if checks else None
        key, status_path = getattr(sub, "_output_key", None), getattr(sub, "_output_status_path", None)
        if not statuses or not key or not status_path:
            return None

        def check(state: dict[str, Any]) -> bool:
            value = _state_path(state, key, status_path)
            return isinstance(value, str) and value in statuses
        return check

    def _state_path(state: dict[str, Any], key: str, path: tuple[str, ...]) -> Any:
        value: Any = state.get("state", {}).get(key)
        for part in path:
            value = value.get(part) if isinstance(value, dict) else None
        return value

    def _halt_message(sub: BaseAgent) -> Callable[[dict[str, Any]], dict[str, Any]] | None:
        """The declared answer a person reads when this step ends the sequence (halted or last):
        its message, plus any declared slot summary, table and quick replies."""
        key, path = getattr(sub, "_output_key", None), getattr(sub, "_output_message_path", None)
        if not key or not path:
            return None

        def emit(state: dict[str, Any]) -> dict[str, Any]:
            from langchain_core.messages import AIMessage

            text = _state_path(state, key, path)
            if not isinstance(text, str) or not text:
                return {}
            # Carry the step's typed DataParts: Responses/A2A callers read the final assistant message.
            step = next((m for m in reversed(state.get("messages", [])) if isinstance(m, AIMessage)), None)
            parts = step.additional_kwargs.get("apx_data_parts") if step is not None else None
            extra = {"apx_data_parts": parts} if parts else {}
            replies_path = getattr(sub, "_output_replies_path", None)
            replies = _state_path(state, key, replies_path) if replies_path else None
            if (isinstance(replies, list) and 1 <= len(replies) <= 4
                    and all(isinstance(r, str) and 1 <= len(r.strip()) <= 40 for r in replies)):
                extra["apx_replies"] = [r.strip() for r in replies]
            table_path = getattr(sub, "_output_table_path", None)
            table = _records_table(_state_path(state, key, table_path)) if table_path else None
            if table:
                text = text + "\n\n" + table
            slots_path = getattr(sub, "_output_slots_path", None)
            slots = _slots_table(_state_path(state, key, slots_path)) if slots_path else None
            if slots:
                text = slots + "\n\n" + text
            return {"messages": [AIMessage(content=text, additional_kwargs={"apx_answer": True, **extra})]}
        return emit

    for i, step in enumerate(agent._agents[:-1]):
        if getattr(step, "_output_message_path", None) is not None and _halted(step, agent._halt_statuses) is None:
            raise ValueError(f"output_message_path on step {node_names[i]!r} is never shown: "
                             "it neither halts the sequence (output_status_path + halt_statuses) nor is its last step")
    for i, (src, dst) in enumerate(zip(node_names, node_names[1:])):
        # A completed marker runs after each step (#1480), before the routing
        # decision — the marker changes no state, so routing is unchanged.
        halted = _halted(agent._agents[i], agent._halt_statuses)
        done = f"_apx_step_done_{i}"
        while done in node_names or done in start_names or done in done_names:
            done += "_"
        done_names.append(done)
        graph.add_node(done, _step_completed_event(i, node_names[i], halted))
        graph.add_edge(src, done)
        # Insert a continuation node so dst never receives a conversation that
        # ends with src's assistant message (see _sequential_continuation).
        cont = f"_continue_{i}"
        graph.add_node(cont, _sequential_continuation)  # type: ignore[arg-type]  # langgraph StateNode generic can't infer state->dict nodes
        if protected or halted is not None:
            def route(state: dict[str, Any], halted: Callable[[dict[str, Any]], bool] | None = halted) -> str:
                if protected and state.get("_apx_escalation") is not None:
                    return "stop"
                return "halt" if halted is not None and halted(state) else "next"
            emit = _halt_message(agent._agents[i]) if halted is not None else None
            if emit is not None:
                graph.add_node(f"_halt_{i}", emit)  # type: ignore[arg-type]  # langgraph StateNode generic can't infer state->dict nodes
                graph.add_edge(f"_halt_{i}", END)
            graph.add_conditional_edges(done, route, {"stop": END, "next": cont, "halt": f"_halt_{i}" if emit else END})
        else:
            graph.add_edge(done, cont)
        graph.add_edge(cont, start_names[i + 1])
        graph.add_edge(start_names[i + 1], dst)
    # The last step's declared message is the answer, whether it halted or finished the sequence.
    last = len(node_names) - 1
    done = f"_apx_step_done_{last}"
    while done in node_names or done in start_names or done in done_names:
        done += "_"
    graph.add_node(done, _step_completed_event(last, node_names[last], _halted(agent._agents[last], agent._halt_statuses)))
    graph.add_edge(node_names[-1], done)
    last_emit = _halt_message(agent._agents[last])
    if last_emit is not None:
        graph.add_node(f"_halt_{last}", last_emit)  # type: ignore[arg-type]  # langgraph StateNode generic can't infer state->dict nodes
        graph.add_edge(done, f"_halt_{last}")
        graph.add_edge(f"_halt_{last}", END)
    else:
        graph.add_edge(done, END)

    return graph.compile()


def _compile_parallel_agent(agent: ParallelAgent, ctx: CompileContext) -> Any:
    """Compile a ``ParallelAgent`` into a fan-out / fan-in ``StateGraph``.

    All sub-agents fire concurrently (same superstep, all triggered by START)
    and their outputs merge via ``MessagesState``'s ``add_messages`` reducer.
    No explicit join node — LangGraph handles message accumulation natively.
    """
    from langgraph.graph import END, START, StateGraph

    if _has_typed_output(agent):
        raise ValueError("output_schema is not supported on ParallelAgent branches")
    graph = StateGraph(state_schema())
    node_names: list[str] = []
    for i, sub in enumerate(agent._agents):
        name = getattr(sub, "_name", None) or f"branch_{i}"
        if name in node_names:
            name = f"{name}_{i}"
        node_names.append(name)
        compiled = _compile_parallel_branch(sub, ctx)
        # One merged system for the branch = the ParallelAgent's own instructions
        # + the leaf's baked instructions (folded here, not baked, so the branch
        # never receives two consecutive system messages — see F3/#769). Incoming
        # system text is merged at runtime in the node.
        static_system = "\n".join(
            p
            for p in (agent._instructions.strip(), _branch_leaf_instructions(sub).strip())
            if p
        )
        graph.add_node(name, _isolated_branch_node(compiled, static_system))
        graph.add_edge(START, name)
        graph.add_edge(name, END)
    return graph.compile()


def _branch_leaf_instructions(sub: BaseAgent) -> str:
    """Leaf instructions to fold into the branch's single merged system (#769).

    Empty for non-``LlmAgent`` leaves and for ``{key}``-templated leaves (whose
    instructions are rendered per-invocation by the node wrap, so folding them
    here would duplicate them).
    """
    if isinstance(sub, LlmAgent) and not _has_template(sub) and sub._output_schema is None:
        return _instructions_with_grounding(sub)
    return ""


def _compile_parallel_branch(sub: BaseAgent, ctx: CompileContext) -> Any:
    """Compile one ParallelAgent branch runnable.

    An ``LlmAgent`` leaf is compiled with ``bake_prompt=False`` so it injects no
    system prompt of its own — its instructions are folded into the branch's
    single merged system by the caller (F3/#769). Bound remote leaves still go
    through ``_compile_any`` so ``#777`` named bindings are not compiled as a
    local LlmAgent. Non-``LlmAgent`` branches compile normally.
    """
    if isinstance(sub, LlmAgent):
        leaf_name = sub._name
        binding = None if leaf_name is None else ctx.remote_leaf_bindings.get(leaf_name)
        if binding is not None:
            return _compile_any(sub, ctx)
        runnable = _compile_llm_agent(sub, ctx, bake_prompt=False)
        if _agent_needs_node_wrap(sub):
            runnable = _wrap_agent_node(sub, runnable, templated=_has_template(sub))
        return runnable
    return _compile_any(sub, ctx)


def _isolate_parallel_branch_input(messages: list[Any], system_text: str) -> list[Any]:
    """Trim a ``ParallelAgent`` branch's input to ``[system?] + [last user?]``.

    Each branch runs independently, so it must not see the whole shared history
    — only the triggering user turn plus one ``SystemMessage`` (``system_text``,
    already merged by the caller). Prior assistant/user turns are dropped, and a
    branch with a system source but no user turn still runs with ``[system]``
    (no short-circuit to empty). See PRD #769.
    """
    from langchain_core.messages import HumanMessage, SystemMessage

    isolated: list[Any] = []
    if system_text.strip():
        isolated.append(SystemMessage(content=system_text.strip()))
    last_user = next(
        (m for m in reversed(messages) if isinstance(m, HumanMessage)), None
    )
    if last_user is not None:
        isolated.append(last_user)
    return isolated


def _isolated_branch_node(compiled: Any, static_system: str) -> Any:
    """Wrap a compiled branch so it sees an isolated per-branch input.

    ``static_system`` is the compile-time merged system (ParallelAgent + leaf
    instructions); incoming ``SystemMessage`` text is merged in per-invocation.
    The node is sync (``compiled.invoke``) because the served runtime drives the
    top graph via sync ``graph.invoke``/``graph.stream`` (``_chat_agent`` /
    ``_responses_agent``); LangGraph cannot run an async-only node under a sync
    invoke, so a sync branch node is what actually executes on the served path.

    New-message extraction is by object identity, not a positional slice, so a
    leaf that trims/reorders its history (e.g. a summarizing pre_model_hook)
    still contributes exactly its newly-produced messages to the ``add_messages``
    fan-in (F4/#769).
    """
    from langchain_core.messages import SystemMessage

    def _node(state: dict) -> dict[str, Any]:
        messages = state["messages"]
        incoming_system = "\n".join(
            _ai_message_text(m) for m in messages if isinstance(m, SystemMessage)
        )
        system_text = "\n".join(
            p for p in (static_system.strip(), incoming_system.strip()) if p
        )
        isolated = _isolate_parallel_branch_input(messages, system_text)
        input_ids = {id(m) for m in isolated}
        result = compiled.invoke({"messages": isolated, "state": state.get("state", {})})
        msgs = result.get("messages", []) if isinstance(result, dict) else []
        return {"messages": [m for m in msgs if id(m) not in input_ids]}

    return _node


def _build_synthetic_tool(
    name: str, description: str, marker: str, *, return_direct: bool = False
) -> Any:
    """Build a langchain StructuredTool that just records 'I was called'.

    Used for control-flow sentinels (``finish_loop``, ``transfer_to_*``). The
    tool itself is a no-op returning a marker string; routing logic inspects
    the most recent AIMessage's tool_calls to detect that the LLM called it.

    ``return_direct=True`` ends the calling agent's tool loop as soon as this
    sentinel returns (HandoffAgent's ``transfer_ends_turn``). The default
    keeps LoopAgent's ``finish_loop`` an ordinary tool call.
    """
    from langchain_core.tools import StructuredTool
    from pydantic import BaseModel, Field

    class _SyntheticInput(BaseModel):
        context: str = Field(default="", description="Optional context message")

    def _sentinel(context: str = "") -> str:
        return f"{marker}:{context}" if context else marker

    return StructuredTool.from_function(
        func=_sentinel,
        name=name,
        description=description,
        args_schema=_SyntheticInput,
        return_direct=return_direct,
    )


def _last_ai_tool_call_name(messages: list[Any]) -> str | None:
    """Return the name of the most recent AIMessage tool_call, or None."""
    from langchain_core.messages import AIMessage

    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and msg.tool_calls:
            return msg.tool_calls[-1].get("name") if msg.tool_calls else None
    return None


def _build_subagent_input_messages(
    messages: list[Any],
    prior_agent_name: str,
    target_name: str,
    *,
    transfer_context: str = "",
    hop_outputs: list[tuple[str, Any]] | None = None,
    visited_path: list[str] | None = None,
    keyed: dict[str, Any] | None = None,
    inbox: list[Any] | None = None,
) -> list[Any]:
    """Build a clean message tail for a sub-agent receiving a handoff.

    Databricks-Claude's ``/chat/completions`` rejects conversations whose tail
    is an ``AIMessage`` ("assistant message prefill" is not supported). The
    accumulated graph state after a transfer ends with the prior sub-agent's
    ``AIMessage`` (the one that called ``transfer_to_<target>``), so we must
    not pass the raw state into the next sub-agent's ``create_agent`` call.

    The boring, definitely-accepted shape: pass the original user query
    (the first ``HumanMessage`` we ever saw) followed by a synthetic
    ``HumanMessage`` carrying the handoff context. Using a ``ToolMessage``
    here would trade one validation error ("prefill") for another
    ("orphan tool_result" — no matching ``tool_call_id``). Stay with
    plain user messages.

    Args:
        messages: The accumulated ``state["messages"]`` from the graph.
        prior_agent_name: Name of the sub-agent that just emitted the
            transfer call. Surfaced in the handoff-context message so the
            downstream agent has provenance.
        target_name: Name of the sub-agent that is about to run. Used in
            the handoff-context message for clarity.
        transfer_context: The ``context`` argument of the transfer call that
            routed here (#1451). Empty when contracts are not declared.
        hop_outputs: ``(agent, validated output)`` pairs from earlier hops,
            in order. Only populated when contracts are declared.
        visited_path: Member names visited so far, in order. Only populated
            when contracts are declared.
        keyed: The keyed ``state`` channel; domain slots published by earlier
            steps (e.g. a typed ``SequentialAgent`` step wrapping this
            ``HandoffAgent``) are forwarded when contracts are declared.
        inbox: The conversation the handoff's start member saw (#1453). When
            given, it replaces ``[original_query]`` as the prefix so a member
            nested in a ``SequentialAgent`` also receives the earlier sequence
            steps' outputs, not just the original user query.

    Returns:
        A short list ``[original_query, handoff_context]`` (or
        ``[*inbox, handoff_context]`` when ``inbox`` is given) — no
        ``AIMessage`` on the tail, no orphan tool messages. Falls back to the
        raw messages list if no ``HumanMessage`` is found (defensive —
        shouldn't happen in a normal invocation since the user query is
        always present).
    """
    from langchain_core.messages import HumanMessage

    lines = [f"[Routed from {prior_agent_name} to {target_name}] Please help with the request above."]
    if transfer_context:
        lines.append(f"Transfer context: {transfer_context}")
    if visited_path:
        lines.append(f"Visited path: {' -> '.join(visited_path)}")
    if hop_outputs:
        lines.append("Validated outputs from earlier steps:")
        lines.extend(
            f"- {name}: {json.dumps(output, ensure_ascii=False, allow_nan=False)}"
            for name, output in hop_outputs
        )
    if keyed:
        from ._native_input import NATIVE_ARTIFACTS_KEY

        domain = {
            key: value for key, value in keyed.items()
            if ":" not in key and key not in {NATIVE_ARTIFACTS_KEY, HANDOFF_PATH_KEY}
        }
        if domain:
            lines.append("State from earlier steps:")
            lines.extend(
                f"- {key}: {json.dumps(value, ensure_ascii=False, allow_nan=False)}"
                for key, value in domain.items()
            )
    note = HumanMessage(content="\n".join(lines))
    if inbox is not None:
        return [*inbox, note]
    original_query = next(
        (m for m in messages if isinstance(m, HumanMessage)),
        None,
    )
    if original_query is None:
        # Defensive: no user query in state — fall back to the raw list.
        # This shouldn't happen in practice (every graph.invoke starts with
        # a HumanMessage), but we don't want to silently break callers.
        return list(messages)
    return [original_query, note]


def _transfer_context_arg(messages: list[Any], target_name: str) -> str:
    """The ``context`` argument of the transfer call that routed to ``target_name`` (#1451)."""
    from langchain_core.messages import AIMessage

    want = f"{HandoffAgent.TRANSFER_PREFIX}{target_name}"
    for message in reversed(messages):
        if isinstance(message, AIMessage) and message.tool_calls:
            for call in reversed(message.tool_calls):
                if call.get("name") == want:
                    args = call.get("args") or {}
                    context = args.get("context", "")
                    return context if isinstance(context, str) else ""
            return ""
    return ""


def _recover_stray_json(text: str) -> str | None:
    """The single JSON value in ``text`` when strict parsing fails only on a
    Markdown code fence or one stray trailing brace (#1466); None otherwise.
    Everything else is returned unrepaired so strict validation still fails."""
    body = text.strip()
    if body.startswith("```"):
        newline = body.find("\n")
        if newline == -1 or not body.endswith("```"):
            return None
        body = body[newline + 1:-3].strip()
    try:
        _, end = json.JSONDecoder().raw_decode(body)
    except ValueError:
        return None
    if body[end:].strip() not in ("", "}"):
        return None
    return body[:end]


def _validated_member_output(agent: LlmAgent, new_messages: list[Any]) -> Any:
    """Validate a handoff member's output against its output contract (#1451).

    The output is the member's last content-bearing ``AIMessage`` — the
    terminal message may be a bare ``transfer_to_*`` call. A failure raises
    ``OutputValidationError`` so the invalid output is never passed on.
    """
    from langchain_core.messages import AIMessage
    from pydantic import ValidationError

    assert agent._output_schema is not None
    last_content = next(
        (m for m in reversed(new_messages) if isinstance(m, AIMessage) and _ai_message_text(m).strip()),
        None,
    )
    if last_content is None:
        raise OutputValidationError(agent._name, agent._output_key, [{"loc": (), "type": "missing_final_answer"}])
    raw = _ai_message_text(last_content)
    text = _recover_stray_json(raw) or raw
    try:
        validated = agent._output_schema.model_validate_json(text, strict=True)
    except ValidationError as exc:
        raise OutputValidationError(
            agent._name, agent._output_key,
            exc.errors(include_url=False, include_context=False, include_input=False),
        ) from None
    except Exception as exc:
        # Custom validators can raise outside Pydantic's ValidationError.
        raise OutputValidationError(
            agent._name, agent._output_key, [{"loc": (), "type": f"validator_{type(exc).__name__}"}],
        ) from None
    return validated.model_dump(mode="json", by_alias=True)


def _validate_received_input(agent: LlmAgent, payload: Any) -> None:
    """Validate a sender's output against the receiving member's input contract (#1451)."""
    from pydantic import ValidationError

    assert agent._input_schema is not None
    try:
        agent._input_schema.model_validate_json(
            json.dumps(payload, ensure_ascii=False, allow_nan=False), strict=True
        )
    except ValidationError as exc:
        raise OutputValidationError(
            agent._name, agent._input_key,
            exc.errors(include_url=False, include_context=False, include_input=False),
        ) from None
    except Exception as exc:
        raise OutputValidationError(
            agent._name, agent._input_key, [{"loc": (), "type": f"validator_{type(exc).__name__}"}],
        ) from None


def _compile_loop_agent(agent: LoopAgent, ctx: CompileContext) -> Any:
    """Compile a ``LoopAgent`` — runs the inner LlmAgent until ``finish_loop``
    is called or ``max_iterations`` is hit.

    Topology::

        START → inner_agent → check_done → (loop back) or END
                                  ↑___________|

    ``finish_loop`` is added to the inner agent's tools at compile time. The
    check_done node increments iteration count and inspects the most recent
    AIMessage's tool_calls for ``finish_loop``; the conditional edge routes
    accordingly.
    """
    from langgraph.graph import END, START, StateGraph

    inner = agent._inner
    if inner._output_schema is not None:
        raise ValueError("output_schema is not supported on LoopAgent bodies")
    max_iter = agent._max_iterations

    class LoopState(TypedDict):
        messages: Annotated[list, add_messages]
        state: Annotated[dict[str, Any], _merge_state]
        iteration: int

    leaf_name = inner._name
    binding = None if leaf_name is None else ctx.remote_leaf_bindings.get(leaf_name)
    if binding is not None:
        # Remote loop body: the peer signals finish_loop over the wire as a
        # ControlSignal, which the bound-leaf node reconstructs as the sentinel
        # tool_call _route already reads. No local finish_tool — the remote
        # decides completion.
        inner_node = _compile_bound_remote_leaf(inner, binding, ctx)
    else:
        # Build the inner react agent with finish_loop appended to its tools.
        finish_tool = _build_synthetic_tool(
            name=LoopAgent.FINISH_TOOL,
            description=(
                "Signal that the iterative task is complete and exit the loop. "
                "Call this tool when no further iterations are needed."
            ),
            marker="LOOP_FINISHED",
        )
        # Compile the inner agent through the governed path so its middleware,
        # callbacks, state_schema, and generation config survive being looped
        # (#370); the finish-loop tool rides along as an extra tool.
        inner_node = _compile_llm_agent(inner, ctx, extra_tools=[finish_tool])

    def _check_done_node(state: dict) -> dict[str, Any]:
        return {"iteration": state.get("iteration", 0) + 1}

    def _route(state: dict) -> str:
        if state.get("iteration", 0) >= max_iter:
            return END
        if _last_ai_tool_call_name(state["messages"]) == LoopAgent.FINISH_TOOL:
            return END
        return "agent"

    graph = StateGraph(LoopState)
    graph.add_node("agent", inner_node)
    graph.add_node("check", _check_done_node)  # type: ignore[arg-type]  # langgraph StateNode generic can't infer state->dict nodes
    graph.add_edge(START, "agent")
    graph.add_edge("agent", "check")
    graph.add_conditional_edges("check", _route, {"agent": "agent", END: END})
    return graph.compile()


def _compile_router_agent(agent: RouterAgent, ctx: CompileContext) -> Any:
    """Compile a ``RouterAgent`` — one LLM call picks a target, then runs it.

    Topology::

        START → router_decision → (conditional) → target_a OR target_b OR ... → END

    The router_decision node makes a single LLM call with bound
    ``transfer_to_<name>`` tools, returns the chosen name in state. The
    conditional edge dispatches to the matching sub-agent node.
    """
    from langchain_core.messages import SystemMessage
    from langgraph.graph import END, START, StateGraph

    class RouterState(TypedDict):
        messages: Annotated[list, add_messages]
        state: Annotated[dict[str, Any], _merge_state]
        _apx_escalation: dict[str, Any] | None
        _apx_step_evidence: list[dict[str, Any]]
        chosen: str

    routes = list(agent._routes)  # [(name, description, sub_agent), ...]
    route_names = [r[0] for r in routes]
    transfer_tools = [
        _build_synthetic_tool(
            name=f"transfer_to_{name}",
            description=description,
            marker=f"ROUTE:{name}",
        )
        for name, description, _ in routes
    ]
    fallback = route_names[0]

    def _router_decision(state: dict) -> dict[str, Any]:
        llm = _build_chat_databricks(agent._overrides.get("model", ctx.model)).bind_tools(transfer_tools)
        sys_msg = SystemMessage(content=(
            (agent._instructions or "").strip()
            + "\nBased on the user's request, select the most appropriate agent "
            "by calling exactly one transfer function."
        ))
        result = llm.invoke([sys_msg, *state["messages"]])
        chosen = fallback
        for tc in getattr(result, "tool_calls", None) or []:
            name = tc.get("name", "")
            if name.startswith("transfer_to_"):
                candidate = name[len("transfer_to_") :]
                if candidate in route_names:
                    chosen = candidate
                    break
        return {"chosen": chosen}

    graph = StateGraph(RouterState)
    graph.add_node("router", _router_decision)  # type: ignore[arg-type]  # langgraph StateNode generic can't infer state->dict nodes
    for name, _, sub in routes:
        graph.add_node(name, _compile_any(sub, ctx))
        graph.add_edge(name, END)
    graph.add_edge(START, "router")
    graph.add_conditional_edges(
        "router",
        lambda s: s["chosen"],
        {name: name for name in route_names},
    )
    return graph.compile()


def _compile_keyword_router(agent: KeywordRouter, ctx: CompileContext) -> Any:
    """Compile a ``KeywordRouter`` — zero-LLM substring match picks a branch.

    Topology::

        START → keyword_match → (conditional) → branch_a OR ... OR default → END

    The keyword_match node inspects the latest ``HumanMessage`` in state
    and writes the chosen branch name. No LLM call.
    """
    from langchain_core.messages import HumanMessage
    from langgraph.graph import END, START, StateGraph

    class KeywordRouterState(TypedDict):
        messages: Annotated[list, add_messages]
        state: Annotated[dict[str, Any], _merge_state]
        _apx_escalation: dict[str, Any] | None
        _apx_step_evidence: list[dict[str, Any]]
        chosen: str

    branches = list(agent._branches)
    branch_names = [name for name, _, _ in branches]
    default_label = KeywordRouter.DEFAULT_LABEL

    def _keyword_match(state: dict) -> dict[str, Any]:
        text = ""
        for msg in reversed(state["messages"]):
            if isinstance(msg, HumanMessage):
                content = msg.content
                text = content if isinstance(content, str) else str(content)
                break
        chosen = agent.match(text) or default_label
        return {"chosen": chosen}

    graph = StateGraph(KeywordRouterState)
    graph.add_node("router", _keyword_match)  # type: ignore[arg-type]  # langgraph StateNode generic can't infer state->dict nodes
    for name, sub, _ in branches:
        graph.add_node(name, _compile_any(sub, ctx))
        graph.add_edge(name, END)
    graph.add_node(default_label, _compile_any(agent._default, ctx))
    graph.add_edge(default_label, END)
    graph.add_edge(START, "router")
    graph.add_conditional_edges(
        "router",
        lambda s: s["chosen"],
        {**{n: n for n in branch_names}, default_label: default_label},
    )
    return graph.compile()


def _compile_handoff_agent(agent: HandoffAgent, ctx: CompileContext) -> Any:
    """Compile a ``HandoffAgent`` — each agent can transfer mid-conversation.

    Topology::

        START → start_agent → check → (transfer? → target_agent → check → ...) or END

    Each agent's tool list is augmented with ``transfer_to_<other>`` synthetic
    tools. After each agent runs, the check node inspects the last AIMessage
    for a transfer call; conditional edge routes to the named target or END.
    ``max_handoffs`` enforced via state counter.
    """
    from langgraph.graph import END, START, StateGraph

    from ._event_sink import emit_step_output

    agents = dict(agent._agents)  # {name: LlmAgent}
    for member_name, member in agents.items():
        if not isinstance(member, LlmAgent):
            # Rejected here rather than at construction: remote-leaf binding
            # resolution legitimately builds such trees before compile (#1453).
            raise ValueError(
                f"HandoffAgent member {member_name!r} must be an LlmAgent, got "
                f"{type(member).__name__}. To run steps in a fixed order, put the "
                "HandoffAgent inside a SequentialAgent instead."
            )
    names = list(agents.keys())
    max_handoffs = agent._max_handoffs
    start_name = agent._start
    prefix = HandoffAgent.TRANSFER_PREFIX
    allowed = agent._handoffs  # {name: frozenset(targets)} | None (#1452)

    def _transfer_allowed(source: str, target: str) -> bool:
        # Without an allowlist every member may transfer to every other
        # member; with one, only the listed targets (#1452).
        return allowed is None or target in allowed.get(source, frozenset())

    class HandoffState(TypedDict):
        messages: Annotated[list, add_messages]
        state: Annotated[dict[str, Any], _merge_state]
        handoffs: int
        next_hop: str
        inbox_len: int
        entry: str

    def _first(state: dict) -> str:
        # The member this turn started at: the route hook's pick (#1452),
        # else the configured start. `__entry__` rewrites it per invocation,
        # so a durable thread's next turn re-decides.
        return state.get("entry") or start_name

    def _hop_target(last_call: str | None, source: str) -> str:
        """The member a fresh transfer call names, or "" when the member that
        just ran did not transfer (#1453). Computed from that member's own new
        messages only, so an earlier, already-consumed transfer cannot re-route
        the receiver. A transfer to a member that isn't allowed from here does
        not route (#1452)."""
        if last_call and last_call.startswith(prefix):
            target = last_call[len(prefix):]
            if target in names and _transfer_allowed(source, target):
                return target
        return ""

    # Contracts (#1451): the enriched handoff input (transfer context, visited
    # path, validated outputs, keyed state) applies only when at least one
    # member declares an input or output contract. Hop records are always kept
    # so a receiving member sees which member sent it.
    contracted = any(
        member._output_schema is not None or member._input_schema is not None
        for member in agents.values()
    )

    def _hop_path(state: dict, current_name: str, record: dict[str, Any]) -> list[dict[str, Any]]:
        prior = (state.get("state") or {}).get(HANDOFF_PATH_KEY) or []
        # The first member of the turn opens each invocation, so its record
        # resets the path (keyed state can survive across turns of a durable
        # session).
        return [record] if current_name == _first(state) else [*prior, record]

    def _build_node(current_name: str) -> Any:
        inner = agents[current_name]
        binding = ctx.remote_leaf_bindings.get(current_name)
        if binding is not None:
            # Remote handoff peer: it signals transfer_to:<target> over the wire
            # as a ControlSignal; the bound-leaf node reconstructs the sentinel
            # tool_call _route reads and validates the target against the local
            # sibling allowlist (FR-4). No local transfer_tools bound. The hop
            # record keeps the real sender visible to local members (#1451);
            # contract validation on a remote leaf is the bound transport's job.
            remote = _compile_bound_remote_leaf(inner, binding, ctx)

            def _remote_node(state: dict) -> dict[str, Any]:
                update = remote.invoke(state)
                out_messages = update.get("messages", [])
                result: dict[str, Any] = {
                    "messages": out_messages,
                    "next_hop": _hop_target(_last_ai_tool_call_name(out_messages), current_name),
                    "state": {
                        **(update.get("state") or {}),
                        HANDOFF_PATH_KEY: _hop_path(state, current_name, {"agent": current_name}),
                    },
                }
                if current_name == _first(state):
                    result["inbox_len"] = len(state["messages"])
                return result

            return _remote_node
        transfer_tools = [
            _build_synthetic_tool(
                name=f"{prefix}{other}",
                # Same description the in-process path gives the routing LLM —
                # the specialist's own description when it has one (#634).
                description=handoff_transfer_description(agents[other], other),
                marker=f"HANDOFF:{other}",
                # return_direct ends the member's ReAct loop right after the
                # transfer call (#1449), so a later self-tool call can't bury
                # the transfer before ``_route`` reads it.
                return_direct=agent._transfer_ends_turn,
            )
            for other in names
            if other != current_name and _transfer_allowed(current_name, other)
        ]
        # Compile each sub-agent through the governed path so its middleware,
        # callbacks, state_schema, and generation config survive the handoff
        # (#370); the transfer tools ride along as extra tools.
        react = _compile_llm_agent(inner, ctx, extra_tools=transfer_tools)

        # Every non-start sub-agent reaches this node only after a handoff —
        # i.e. the prior sub-agent's AIMessage with a transfer_to_* tool
        # call is now the tail of the accumulated state. Databricks-Claude
        # rejects that ("assistant message prefill"). The member node scrubs
        # the input THIS node sends to the LLM down to a clean
        # [HumanMessage, ...] tail; the graph's outer state["messages"] keeps
        # accumulating via add_messages, and ONLY the newly produced messages
        # are returned so the synthetic handoff input doesn't leak into outer
        # state (which would surface as a 'user' role in the final
        # ResponsesAgent output items, failing pydantic validation downstream).
        # The first member's conversation tail is already user — no scrub.
        def _member_node(state: dict) -> dict[str, Any]:
            first = current_name == _first(state)
            keyed = dict(state.get("state") or {})
            records: list[dict[str, Any]] = keyed.get(HANDOFF_PATH_KEY) or []
            if first:
                scrubbed = list(state["messages"])
            else:
                sender = records[-1]["agent"] if records else "unknown"
                if (
                    inner._input_schema is not None
                    and records
                    and records[-1]["agent"] != current_name
                    and records[-1].get("output") is not None
                ):
                    _validate_received_input(inner, records[-1]["output"])
                # The first member recorded how long the conversation was when
                # this handoff began; that prefix carries earlier sequence
                # steps' outputs to a transferred-to member (#1453).
                inbox_len = state.get("inbox_len") or 0
                inbox = list(state["messages"])[:inbox_len] if inbox_len else None
                scrubbed = _build_subagent_input_messages(
                    state["messages"],
                    prior_agent_name=sender,
                    target_name=current_name,
                    transfer_context=_transfer_context_arg(state["messages"], current_name) if contracted else "",
                    hop_outputs=[(r["agent"], r["output"]) for r in records if "output" in r] if contracted else None,
                    visited_path=[r["agent"] for r in records] if contracted else None,
                    keyed=keyed if contracted else None,
                    inbox=inbox,
                )
            # The first member always saw the keyed state channel (it was the
            # raw react runnable); contracted members get it too so their tools
            # read what earlier steps published. Tool writes ride back out.
            invoke_input: dict[str, Any] = {"messages": scrubbed}
            if first or contracted:
                invoke_input["state"] = keyed
            inner_result = react.invoke(invoke_input)
            inner_messages = inner_result.get("messages", []) if isinstance(
                inner_result, dict
            ) else []
            new_only = inner_messages[len(scrubbed) :]
            record: dict[str, Any] = {"agent": current_name}
            if inner._output_schema is not None:
                record["output"] = _validated_member_output(inner, new_only)
                # Validation passed, so this is a validated member output (#1467).
                emit_step_output(current_name, record["output"], ctx.event_sink)
            # First-member tool writes always reached the outer keyed state (it
            # was the raw react runnable); contracted members get the same so
            # their tools share state with earlier steps. Uncontracted members
            # keep the previous drop-on-the-floor behavior.
            merged: dict[str, Any] = (
                dict(inner_result.get("state") or {})
                if first or contracted
                else {}
            )
            merged[HANDOFF_PATH_KEY] = _hop_path(state, current_name, record)
            update: dict[str, Any] = {
                "messages": new_only,
                "state": merged,
                "next_hop": _hop_target(_last_ai_tool_call_name(new_only), current_name),
            }
            if first:
                # The conversation this handoff started with; later members
                # replay it so earlier sequence steps' outputs survive (#1453).
                update["inbox_len"] = len(state["messages"])
            return update

        return _member_node

    def _check_handoff(state: dict) -> dict[str, Any]:
        return {"handoffs": state.get("handoffs", 0) + 1}

    def _route(state: dict) -> str:
        if state.get("handoffs", 0) >= max_handoffs + 1:
            return END
        # The member that just ran recorded its own routing decision (#1453);
        # scanning state["messages"] here would re-find the earlier, already
        # consumed transfer and re-run the receiver until max_handoffs.
        return state.get("next_hop") or END

    route_hook = agent._route  # (#1452)

    def _entry_member(state: dict) -> str:
        """The member this turn starts at: the hook's pick, else ``start``."""
        if route_hook is None:
            return start_name
        picked = route_hook(list(state["messages"]), ctx.request)
        # Anything that is not a member name — including None — starts at start.
        return picked if picked in agents else start_name

    graph = StateGraph(HandoffState)
    graph.add_node("__check__", _check_handoff)  # type: ignore[arg-type]  # langgraph StateNode generic can't infer state->dict nodes
    for name in names:
        graph.add_node(name, _build_node(name))  # type: ignore[arg-type]  # langgraph StateNode generic can't infer state->dict nodes
        graph.add_edge(name, "__check__")
    if route_hook is not None:

        def _entry_node(state: dict) -> dict[str, Any]:
            return {"entry": _entry_member(state)}

        # The hook picks the first member per turn without a model call
        # (#1452); `entry` drives the first-member mechanics in the member
        # nodes and is rewritten on every invocation.
        graph.add_node("__entry__", _entry_node)  # type: ignore[arg-type]  # langgraph StateNode generic can't infer state->dict nodes
        graph.add_edge(START, "__entry__")
        graph.add_conditional_edges(
            "__entry__",
            lambda state: state["entry"],
            {n: n for n in names},
        )
    else:
        graph.add_edge(START, start_name)
    graph.add_conditional_edges(
        "__check__",
        _route,
        {**{n: n for n in names}, END: END},
    )
    return graph.compile()


def _ai_message_text(message: Any) -> str:
    """Flatten a message's content to plain text (list/multimodal → text parts)."""
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return "" if content is None else str(content)


_REASONING_BLOCK_TYPES = frozenset({"reasoning", "thinking", "redacted_thinking"})


def _content_without_reasoning(content: Any) -> Any:
    """Return ``content`` with reasoning-only blocks removed, or the identical
    object when there is nothing to strip.

    An upstream reasoning model's assistant message can carry its chain of
    thought as content blocks (``[{"type": "reasoning", ...}, ...]``), or as
    that list JSON-stringified (a chat-model wrapper's message conversion
    coerces list content to a string). Replayed verbatim into the next node's
    model call, reasoning-enabled gateways can answer ``content_filter`` with
    zero tokens and no tool calls (#1399). Non-reasoning blocks keep their
    original form; an all-reasoning message collapses to ``""``.
    """
    blocks: Any = content
    if isinstance(content, str):
        stripped = content.lstrip()
        # Same prefilter as content_to_text: only strings that look like a
        # content-block array are candidates.
        if not (stripped.startswith("[") and '"type"' in stripped):
            return content
        try:
            blocks = json.loads(content)
        except ValueError:
            return content
    if not isinstance(blocks, list):
        return content
    if not any(isinstance(b, dict) and b.get("type") in _REASONING_BLOCK_TYPES for b in blocks):
        return content
    kept = [b for b in blocks if not (isinstance(b, dict) and b.get("type") in _REASONING_BLOCK_TYPES)]
    return kept if kept else ""


def _strip_replayed_reasoning(messages: list[Any]) -> list[Any]:
    """Copy assistant messages with reasoning content blocks stripped (#1399).

    For the downstream node's model call only — the caller's ``state["messages"]``
    keeps the originals. Non-assistant messages pass through; ids, tool_calls
    and metadata survive via ``model_copy``. Messages without reasoning blocks
    are returned by identity (no copy).
    """
    from langchain_core.messages import AIMessage

    out: list[Any] = []
    for message in messages:
        if isinstance(message, AIMessage):
            cleaned = _content_without_reasoning(message.content)
            if cleaned is not message.content:
                message = message.model_copy(update={"content": cleaned})
        out.append(message)
    return out


# ── G3: keyed shared state (docs/design/keyed-shared-state.md) ────────────────

_TEMPLATE_KEY = re.compile(r"\{((?:user:|app:|temp:)?[a-zA-Z_][a-zA-Z0-9_]*)\}")
_APX_STATE_CLS: Any = None


def _merge_state(old: Any, new: Any) -> dict[str, Any]:
    """Reducer for the keyed ``state`` channel: shallow dict merge, last write
    wins per key. Tolerates ``None`` (the channel's pre-first-write value)."""
    return {**(old or {}), **(new or {})}


def state_schema() -> Any:
    """The compiled-graph state: ``messages`` (unchanged) plus a keyed ``state``
    dict. Cached so every ``StateGraph`` shares one class. Backward compatible —
    ``graph.invoke({"messages": [...]})`` still works (``state`` defaults empty),
    and ``result["messages"]`` is unchanged.
    """
    global _APX_STATE_CLS
    if _APX_STATE_CLS is None:
        from typing import Annotated

        from langgraph.graph import MessagesState

        class ApxState(MessagesState):
            state: Annotated[dict[str, Any], _merge_state]
            _apx_escalation: dict[str, Any] | None
            _apx_step_evidence: list[dict[str, Any]]
            # Per-step start timestamps (#1480), keyed by step path, written by
            # each step's start marker and read by its completed marker.
            _apx_step_t0: dict[str, float]

        _APX_STATE_CLS = ApxState
    return _APX_STATE_CLS


def _has_template(agent: LlmAgent) -> bool:
    return bool(agent._instructions and _TEMPLATE_KEY.search(agent._instructions))


def _render_template(template: str, keyed: dict[str, Any]) -> str:
    """Substitute ``{key}`` from ``keyed``; leave unknown keys literal."""
    def _value(match: re.Match[str]) -> str:
        if match.group(1) not in keyed:
            return match.group(0)
        value = keyed[match.group(1)]
        return json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)

    return _TEMPLATE_KEY.sub(
        _value,
        template,
    )


_GROUNDED_INSTRUCTION = "Quote only figures present in your input; never invent or estimate a figure."


def _instructions_with_grounding(agent: LlmAgent) -> str:
    """``grounded=True`` appends the quote-only-input-figures rule (#1466)."""
    if not agent._grounded:
        return agent._instructions
    return f"{agent._instructions}\n{_GROUNDED_INSTRUCTION}".strip()


def _agent_has_state_tool(agent: LlmAgent) -> bool:
    """True if any tool fn declares a Dependencies.State parameter."""
    return any(_state_param_name(fn) is not None for fn in agent._tool_fns)


def _agent_needs_node_wrap(agent: LlmAgent) -> bool:
    return bool(
        agent._input_guardrails
        or agent._output_guardrails
        or agent._before_agent_callback is not None
        or agent._after_agent_callback is not None
        or getattr(agent, "_output_key", None)
        or agent._output_schema is not None
        or agent._input_schema is not None
        or _has_template(agent)
    )


def _wrap_agent_node(agent: LlmAgent, runnable: Any, *, templated: bool, escalate_failures: bool = False, step_path: tuple[str, ...] = (), step_output: bool = False, fixture_replay: _FixtureReplay | None = None, checkpointer: Any | None = None, native_remote: bool = False, logical_predecessor: str | None = None, logical_name: str | None = None, event_sink: "EventSink | None" = None) -> Any:
    """Wrap an ``LlmAgent``'s runnable in a graph node that applies the served
    hooks (G1) and keyed-state surface (G3): ``{key}`` instruction templating
    on the way in, ``output_key`` on the way out.

    No-op for agents that declare none — ``_compile_any`` returns the runnable
    unchanged so they keep full streaming. Wrapped agents buffer (the inner
    agent runs to completion in the node), which the served paths surface as one
    ``stream_mode="updates"`` node update.
    """
    from copy import deepcopy

    from langchain_core.messages import AIMessage, SystemMessage, ToolMessage
    from langchain_core.runnables import RunnableLambda
    from langgraph.graph import END, START, StateGraph
    from pydantic import ValidationError
    from ._step_contract import StepTimeoutError
    from ._event_sink import emit_step_output
    from ._native_input import NATIVE_ARTIFACTS_KEY, native_data_part
    from ._native_remote import _NATIVE_INVOCATION, emit_native_step, native_leaf_input

    async def _node(state: dict[str, Any]) -> dict[str, Any]:
        input_msgs = list(state["messages"])
        keyed = dict(state.get("state") or {})
        native = _NATIVE_INVOCATION.get() is not None
        if agent._input_preparation is not None:
            if not native or not native_remote:
                raise ValueError("input_preparation requires a bound native leaf")
            keyed[agent._input_key] = await agent._call_hook(agent._input_preparation, deepcopy(keyed))
            state = {**state, "state": keyed}
        input_part = None
        if agent._input_schema is not None:
            input_part = native_leaf_input(agent, state) if native else native_data_part(agent._input_schema, keyed.get(agent._input_key))

        await agent._invoke_callback(agent._before_agent_callback, input_msgs)
        rejection = await agent._apply_input_guardrails(input_msgs)
        if rejection is not None:
            if agent._output_schema is not None:
                raise OutputValidationError(agent._name, agent._output_key, [{"loc": (), "type": "input_guardrail"}])
            return {"messages": [AIMessage(content=rejection)]}

        # Strip reasoning blocks replayed from upstream steps before this
        # node's model call sees them (#1399). Graph state keeps the originals.
        input_msgs = _strip_replayed_reasoning(input_msgs)

        # {key} templating: the runnable was built with no baked system prompt;
        # render the instructions from state and inject them as a SystemMessage
        # (internal to this call — not added to the conversation).
        if templated or agent._output_schema is not None:
            rendered = _render_template(_instructions_with_grounding(agent), keyed)
            if agent._output_schema is not None:
                rendered += (
                    "\nReturn your final answer as JSON matching this schema. "
                    "Do not include Markdown fences or prose outside the JSON.\n"
                    + json.dumps(await agent._call_hook(agent._output_schema.model_json_schema), ensure_ascii=False)
                )
            if agent._output_schema is not None:
                # Keep parent instructions and the contract in one system turn.
                parent = [str(m.content) for m in input_msgs if isinstance(m, SystemMessage)]
                inner_msgs = [
                    SystemMessage(content="\n".join([*parent, rendered])),
                    *[m for m in input_msgs if not isinstance(m, SystemMessage)],
                ]
            else:
                inner_msgs = [SystemMessage(content=rendered), *input_msgs]
        else:
            inner_msgs = input_msgs
        result = await runnable.ainvoke({**state, "messages": inner_msgs})
        new_msgs = list(result.get("messages", []))[len(inner_msgs):]

        last_ai = next(
            (m for m in reversed(new_msgs) if isinstance(m, AIMessage)), None
        )
        text = _ai_message_text(last_ai) if last_ai is not None else ""

        if agent._output_tool is not None and not native_remote:
            calls = [call for message in new_msgs if isinstance(message, AIMessage)
                     for call in message.tool_calls if call["name"] == agent._output_tool]
            outputs = [message for message in new_msgs if isinstance(message, ToolMessage)
                       and any(message.tool_call_id == call["id"] for call in calls)]
            if len(calls) != 1 or len(outputs) != 1 or outputs[0].status != "success" or last_ai is None:
                raise OutputValidationError(agent._name, agent._output_key, [{"loc": (), "type": "required_tool_execution"}])
            # Only this leaf's executed result can become evidence, never the model's rewrite.
            tool_text = outputs[0].content
            if not isinstance(tool_text, str):
                raise OutputValidationError(agent._name, agent._output_key, [{"loc": (), "type": "output_tool_json_text"}])
            text = tool_text
            # This is deterministic completion, not another model generation.
            authoritative = AIMessage(content=text)
            new_msgs.append(authoritative)
            last_ai = authoritative

        guard_text = text
        if last_ai is not None and agent._output_guardrails:
            from ._a2a_models import data_parts

            guard_parts = data_parts(last_ai.additional_kwargs)
            if guard_parts:
                guard_text += "\n" + json.dumps(guard_parts, ensure_ascii=False, allow_nan=False)
        replacement = await agent._apply_output_guardrails(guard_text)
        if replacement is not None:
            if agent._output_schema is not None:
                raise OutputValidationError(agent._name, agent._output_key, [{"loc": (), "type": "output_guardrail"}])
            # Matches LlmAgent.run: a replacement is returned as-is, after_agent
            # is NOT fired, and it is NOT written to output_key.
            if last_ai is not None:
                new_msgs = [
                    AIMessage(content=replacement, id=last_ai.id) if m is last_ai else m
                    for m in new_msgs
                ]
            else:
                new_msgs = [AIMessage(content=replacement)]
            return {"messages": new_msgs}

        if escalate_failures and last_ai is not None:
            from ._a2a_models import data_parts
            from ._step_contract import check_unavailable, escalation_message, get_escalation

            packet = get_escalation(last_ai)
            if packet is not None:
                remote_evidence = [{**item, "step": [*step_path, *item["step"]]} for item in packet["evidence"]]
                packet = {**packet, "failed_step": [*step_path, *packet["failed_step"]], "evidence": [*state.get("_apx_step_evidence", []), *remote_evidence]}
                return {"messages": [escalation_message(packet)], "_apx_escalation": packet}
            for part in data_parts(last_ai.additional_kwargs):
                check_unavailable(part["data"])

        payload: Any = text
        native_part = None
        if agent._output_schema is not None:
            if last_ai is None or last_ai.tool_calls:
                raise OutputValidationError(agent._name, agent._output_key, [{"loc": (), "type": "missing_final_answer"}])
            try:
                from ._a2a_models import data_parts

                parts = last_ai.additional_kwargs.get("apx_data_parts", []) if native else data_parts(last_ai.additional_kwargs)
                if parts:
                    if len(parts) != 1:
                        raise ValueError("A typed output requires exactly one DataPart")
                    # Preserve strict JSON semantics (e.g. date/UUID strings)
                    # while validating the attached object, never the prose.
                    validated = await agent._call_hook(agent._output_schema.model_validate_json,
                        json.dumps(parts[0]["data"], ensure_ascii=False, allow_nan=False), strict=True,
                    )
                else:
                    validated = await agent._call_hook(
                        agent._output_schema.model_validate_json,
                        _recover_stray_json(text) or text, strict=True,
                    )
                if native and agent._output_schema.model_json_schema().get("type") == "object":
                    payload = parts[0]["data"] if parts else json.loads(text)
                    supplied = parts[0] if parts else None
                    if supplied is not None and not native_remote and set(supplied) == {"kind", "data"}:
                        if supplied["kind"] != "data":
                            raise ValueError("Native output requires a data artifact")
                        supplied = None
                    native_part = native_data_part(agent._output_schema, payload, supplied)
            except StepTimeoutError:
                raise
            except ValidationError as exc:
                raise OutputValidationError(
                    agent._name, agent._output_key,
                    exc.errors(include_url=False, include_context=False, include_input=False),
                ) from None
            except Exception as exc:
                # Custom validators can raise outside Pydantic's ValidationError.
                # Preserve a safe diagnostic without exposing their input values.
                raise OutputValidationError(
                    agent._name, agent._output_key,
                    [{"loc": (), "type": f"validator_{type(exc).__name__}"}],
                ) from None
            try:
                payload = native_part["data"] if native_part is not None else await agent._call_hook(validated.model_dump, mode="json", by_alias=True)
                text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
            except (ValueError, TypeError):
                raise OutputValidationError(
                    agent._name, agent._output_key, [{"loc": (), "type": "json_serialization"}],
                ) from None
            # Explicit text blocks keep application JSON arrays with a `type`
            # key from being mistaken for provider reasoning/content blocks.
            content = [{"type": "text", "text": text}]
            extra = dict(last_ai.additional_kwargs)
            # A2A DataPart is object-valued. RootModel arrays/scalars retain the
            # existing canonical text contract rather than inventing a wrapper.
            extra.pop("apx_data_parts", None)
            if isinstance(payload, dict):
                extra["apx_data_parts"] = [native_part if native_part is not None else {**(parts[0] if parts else {}), "kind": "data", "data": payload}]
            new_msgs = [m.model_copy(update={"content": content, "additional_kwargs": extra}) if m is last_ai else m for m in new_msgs]

        await agent._invoke_callback(agent._after_agent_callback, text)
        update: dict[str, Any] = {"messages": new_msgs}
        inner_state = result.get("state")          # tool writes from the inner agent
        merged_state: dict[str, Any] = dict(inner_state) if inner_state else {}
        if native_part is not None:
            artifacts = deepcopy(keyed.get(NATIVE_ARTIFACTS_KEY, {}))
            artifacts[agent._output_key or logical_name or agent._name or "agent"] = deepcopy(native_part)
            merged_state[NATIVE_ARTIFACTS_KEY] = artifacts
        if agent._output_key:
            from ._session_state import note_unpersisted_scope

            note_unpersisted_scope(agent._output_key)
            # app: is deploy-time config. Construction rejects this key; a later
            # assignment must still not replace the seeded value.
            if not agent._output_key.startswith("app:"):
                merged_state[agent._output_key] = deepcopy(payload) if step_path or native_part is not None else payload
        if merged_state:
            update["state"] = merged_state
        if step_path and agent._output_schema is not None:
            update["_apx_step_evidence"] = [*state.get("_apx_step_evidence", []), {"step": list(step_path), "output_key": agent._output_key, "data": deepcopy(payload)}]
        if step_output and agent._output_schema is not None:
            # Validation passed above, so this is a validated step output (#1467).
            emit_step_output(logical_name or agent._name, payload, event_sink)
        if fixture_replay is not None:
            fixture_replay.record(step_path, payload)
        if native_part is not None:
            assert last_ai is not None
            child = last_ai.additional_kwargs.get("apx_native_invocation") if native_remote else None
            emit_native_step(agent, native_part, input_part, child, logical_predecessor)
        return update

    node = RunnableLambda(lambda state: _invoke_node_sync(_node, state), afunc=_node)
    if agent._timeout_s is not None:
        from ._step_contract import invoke_with_timeout

        untimed_node = node

        async def _timed(state: dict[str, Any]) -> dict[str, Any]:
            return await invoke_with_timeout(untimed_node, deepcopy(state), agent._timeout_s)

        node = RunnableLambda(lambda state: _invoke_node_sync(_timed, state), afunc=_timed)
    graph = StateGraph(state_schema())
    graph.add_node("agent", node)  # type: ignore[arg-type]  # StateNode generic cannot infer state->dict nodes
    graph.add_edge(START, "agent")
    graph.add_edge("agent", END)
    return graph.compile(checkpointer=checkpointer)


def _invoke_node_sync(node: Any, state: dict[str, Any]) -> dict[str, Any]:
    """Run an async producer node for sync predict/stream, preserving context."""
    import asyncio
    import concurrent.futures
    import contextvars

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(node(state))
    context = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(context.run, lambda: asyncio.run(node(state))).result()


def _compile_bound_remote_leaf(
    logical_leaf: BaseAgent,
    binding: _RemoteLeafBinding,
    ctx: CompileContext,
) -> Any:
    """Compile one bound logical leaf through the private remote transport."""
    from langchain_core.messages import AIMessage, ToolMessage
    from langchain_core.runnables import RunnableLambda
    from langgraph.graph import END, START, StateGraph

    from ._chat_agent import _from_langchain_message
    from ._models import Message
    from ._responses_agent import _langchain_to_output_item

    remote = RemoteDatabricksAgent(binding.card_url)

    def _incoming_headers() -> dict[str, str]:
        headers = ctx.headers
        if headers is None:
            return {}
        if isinstance(headers, Mapping):
            token = _header_lookup(headers, "X-Forwarded-Access-Token")
            authorization = _header_lookup(headers, "Authorization")
            host = _header_lookup(headers, "X-Forwarded-Host")
        else:
            secret = getattr(headers, "token", None)
            token = secret.get_secret_value() if secret is not None else None
            resolve = getattr(headers, "auth_headers", None)
            if token is None and resolve is not None:
                # Durable host (#904): ask the SDK's request-user client now. A
                # closed request context raises here — fail closed, nothing sent.
                token = resolve()["Authorization"].removeprefix("Bearer ")
            authorization = f"Bearer {token}" if token else None
            host = getattr(headers, "host", None)
        forwarded = remote_hop_headers(token, host)
        if authorization:
            # A caller-supplied Authorization rides through as-is.
            forwarded["Authorization"] = authorization
        return forwarded

    async def _node(state: dict[str, Any]) -> dict[str, Any]:
        messages: list[Message | dict[str, Any]] = []
        if binding.transport == "native":
            from ._native_remote import invoke_native_leaf

            return await invoke_native_leaf(logical_leaf, binding, state, _incoming_headers(), ctx.logical_predecessor)
        for index, message in enumerate(state["messages"]):
            if isinstance(message, ToolMessage) or (
                isinstance(message, AIMessage) and message.tool_calls
            ):
                item = _langchain_to_output_item(message, index)
                messages.extend(item.get("_multi", [item]))
            else:
                messages.append(
                    Message.model_validate(_from_langchain_message(message, index).model_dump())
                )
            parts = getattr(message, "additional_kwargs", {}).get("apx_data_parts")
            if parts:
                last = messages[-1]
                item = last if isinstance(last, dict) else last.model_dump()
                messages[-1] = {**item, "apx_data_parts": parts}
        try:
            reply = await remote.run_with_control(messages, _incoming_headers())
        except Exception as exc:
            raise RuntimeError(f"Stage {binding.logical_name!r} failed") from exc
        control = reply.control
        extra = {"apx_data_parts": reply.data_parts} if reply.data_parts else {}
        if control is None:
            return {"messages": [AIMessage(content=reply.text, additional_kwargs=extra)]}
        # A control reply: reconstruct the sentinel tool_call so the existing
        # router (_last_ai_tool_call_name) consumes it exactly as in-process,
        # while reply.text stays on the AIMessage content (FR-6 coexistence).
        prefix = HandoffAgent.TRANSFER_PREFIX
        if control.name.startswith(prefix):
            target = control.name[len(prefix) :]
            if target not in binding.transfer_targets:
                # FR-4: a peer may only transfer to a target in the local graph.
                # Name the logical binding + target; never the URL/transport.
                raise RuntimeError(
                    f"remote handoff peer {binding.logical_name!r} requested "
                    f"transfer to unknown target {target!r}"
                )
        return {
            "messages": [
                AIMessage(
                    content=reply.text,
                    additional_kwargs=extra,
                    tool_calls=[
                        {
                            "name": control.name,
                            "args": control.args,
                            "id": control.id or f"{binding.logical_name}-control",
                        }
                    ],
                )
            ]
        }

    name = getattr(logical_leaf, "_name", None) or binding.logical_name
    graph = StateGraph(state_schema())
    graph.add_node(name, RunnableLambda(lambda state: _invoke_node_sync(_node, state), afunc=_node))  # type: ignore[arg-type]  # StateNode generic cannot infer state->dict nodes
    graph.add_edge(START, name)
    graph.add_edge(name, END)
    return graph.compile()


def _hooked_and_contained(tool: Any, agent: GraphAgent) -> Any:
    """Run the agent's tool hooks inside the tool and contain governance errors there.

    A callback raising in ``on_tool_start`` escapes the tool's own error handling, so a
    blocked call would abort the author's ToolNode. Inside the tool, the same exceptions
    ``_governance_exception_middleware`` contains become an error ToolMessage in any
    ToolNode; interrupts (approvals) and genuine bugs still propagate. The ``after_tool``
    hook runs inside the same containment so a tool-result policy DENY (PermissionError)
    replaces the output with the reason instead of aborting the author's graph. Hooks
    are read at call time, so config guards composed onto ``agent._before_tool`` apply.
    """
    from langchain_core.tools import ToolException

    from ._callbacks import _run_hook
    from ._cancellation import ToolCancelled
    from ._errors import ToolError

    contained = (PermissionError, ToolCancelled, ToolError)
    inner, inner_async = tool.func, tool.coroutine

    def before(arguments: dict[str, Any]) -> None:
        if agent._before_tool is not None:
            _run_hook(agent._before_tool, tool.name, arguments)

    def after(arguments: dict[str, Any], output: Any) -> None:
        if agent._after_tool is not None:
            _run_hook(agent._after_tool, tool.name, arguments, output)

    if inner is not None:
        def run(**arguments: Any) -> Any:
            try:
                before(arguments)
                output = inner(**arguments)
                after(arguments, output)
            except contained as exc:
                raise ToolException(f"Error: {exc}") from exc
            return output

        tool.func = run
    if inner_async is not None:
        async def arun(**arguments: Any) -> Any:
            try:
                before(arguments)
                output = await inner_async(**arguments)
                after(arguments, output)
            except contained as exc:
                raise ToolException(f"Error: {exc}") from exc
            return output

        tool.coroutine = arun
    tool.handle_tool_error = True  # ToolException -> ToolMessage(status="error", content=message)
    return tool


def _run_coroutine_sync(make_coro: Callable[[], Any]) -> Any:
    """Run a coroutine to completion from sync code, off-thread if a loop is already running."""
    import asyncio

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(make_coro())
    import concurrent.futures

    # The worker gets the caller's contextvars, so LangGraph's get_runtime()/get_config() still resolve.
    ctx = contextvars.copy_context()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        return ex.submit(ctx.run, lambda: asyncio.run(make_coro())).result()


def _bridge_async_nodes(graph: Any) -> None:
    """Give async-only nodes a sync entrypoint (#1162), descending into subgraphs.

    apx drives turns with sync ``graph.invoke`` / ``graph.stream``; an ``async def`` node has only
    ``afunc``, and LangGraph refuses to call it synchronously. The async path keeps the native coroutine.
    """
    from langgraph._internal._runnable import RunnableCallable
    from langgraph.pregel import Pregel

    for node in graph.nodes.values():
        bound = node.bound
        if isinstance(bound, Pregel):
            _bridge_async_nodes(bound)
        elif isinstance(bound, RunnableCallable) and bound.func is None and bound.afunc is not None:
            afunc = bound.afunc
            # kwargs (config, runtime, store, ...) were resolved from afunc's signature; pass them through.
            bound.func = lambda *args, _afunc=afunc, **kwargs: _run_coroutine_sync(lambda: _afunc(*args, **kwargs))


def _bound_tools(graph: Any) -> list[Any]:
    """Every tool bound in a compiled graph's tool nodes, descending into subgraphs."""
    from langgraph.prebuilt import ToolNode
    from langgraph.pregel import Pregel

    found: list[Any] = []
    for node in graph.nodes.values():
        if isinstance(node.bound, ToolNode):
            found.extend(node.bound.tools_by_name.values())
        elif isinstance(node.bound, Pregel):
            found.extend(_bound_tools(node.bound))
    return found


def _compile_graph_agent(agent: GraphAgent, ctx: CompileContext) -> Any:
    """Build the author's graph from apx-governed tools; tool hooks ride its callbacks."""
    from langgraph.pregel import Pregel

    from ._callbacks import _AgentCallbackHandler

    tools = [_hooked_and_contained(_make_langchain_tool(fn, ctx), agent) for fn in agent._tool_fns]
    # A build that declares `model` gets the agent's configured model (APX_MODEL), built the way an
    # LlmAgent's is; two-argument builds keep owning their model.
    wants_model = "model" in inspect.signature(agent._build).parameters
    graph = agent._build(tools, ctx.checkpointer, **({"model": _build_chat_databricks(ctx.model)} if wants_model else {}))
    if not isinstance(graph, Pregel):
        # Only a compiled graph can be inspected for ungoverned tools, so anything else fails closed.
        raise TypeError(
            f"GraphAgent build must return a compiled LangGraph graph (got {type(graph).__name__}); "
            "call .compile() on your StateGraph and return it unwrapped."
        )
    _bridge_async_nodes(graph)
    if agent.app_state and "state" not in graph.channels:
        raise ValueError(
            f"GraphAgent {agent._name or ''}: app_state needs a `state: dict` channel "
            "so deploy-time app constants can be seeded."
        )
    if agent._session_budget is not None and "state" not in graph.channels:
        # The running total is persisted with update_state(..., {"state": ...}); without the channel
        # that write fails and is only logged, so the cap would silently never accumulate.
        raise ValueError(
            f"GraphAgent {agent._name or ''}: session_budget needs a `state: dict` channel in the graph's "
            "state schema, where apx keeps the session's running total."
        )
    governed = {id(tool) for tool in tools}
    ungoverned = sorted({t.name for t in _bound_tools(graph) if id(t) not in governed} - agent._ungoverned)
    if ungoverned:
        raise ValueError(
            f"GraphAgent {agent._name or ''}: tool(s) {', '.join(map(repr, ungoverned))} are bound in the "
            "graph but were not passed through tools=, so apx can't govern them. Pass them in "
            "GraphAgent(tools=[...]) and build with the tools build() receives, or name them in "
            "ungoverned=[...] to opt out explicitly."
        )
    # The hooks run inside each governed tool; this handler only adds the same tool-call audit
    # attributes an LlmAgent's does (callbacks reach the author's own ToolNode).
    if agent._before_tool is None and agent._after_tool is None:
        return graph
    return graph.with_config(callbacks=[_AgentCallbackHandler()])


def _compile_any(agent: BaseAgent, ctx: CompileContext) -> Any:
    """Dispatch to the right per-agent compiler."""
    if isinstance(agent, (ParallelAgent, LoopAgent, HandoffAgent)) and (ctx.escalate_failures or _has_step_policy(agent)):
        raise ValueError("Step timeouts and escalation are supported on sequential leaves, not parallel/loop/handoff compositions")
    if isinstance(agent, LlmAgent):
        leaf_name = agent._name
        binding = None if leaf_name is None else ctx.remote_leaf_bindings.get(leaf_name)
        if agent._input_preparation is not None and (binding is None or binding.transport != "native"):
            raise ValueError("input_preparation requires a bound native leaf")
        templated = _has_template(agent)
        wrapped = _agent_needs_node_wrap(agent) or ctx.escalate_failures or agent._timeout_s is not None or ctx.fixture_replay is not None
        if binding is not None:
            runnable = _compile_bound_remote_leaf(agent, binding, ctx)
        else:
            runnable = _compile_llm_agent(
                agent, replace(ctx, checkpointer=None) if wrapped else ctx, bake_prompt=not templated and agent._output_schema is None,
            )
        if wrapped:
            runnable = _wrap_agent_node(agent, runnable, templated=templated, escalate_failures=ctx.escalate_failures, step_path=ctx.step_path, step_output=ctx.step_output, fixture_replay=ctx.fixture_replay, checkpointer=ctx.checkpointer, native_remote=binding is not None and binding.transport == "native", logical_predecessor=ctx.logical_predecessor, logical_name=ctx.logical_name, event_sink=ctx.event_sink)
        return runnable
    if isinstance(agent, SequentialAgent):
        return _compile_sequential_agent(agent, ctx)
    if isinstance(agent, ParallelAgent):
        return _compile_parallel_agent(agent, ctx)
    if isinstance(agent, LoopAgent):
        return _compile_loop_agent(agent, ctx)
    if isinstance(agent, RouterAgent):
        return _compile_router_agent(agent, ctx)
    if isinstance(agent, KeywordRouter):
        return _compile_keyword_router(agent, ctx)
    if isinstance(agent, HandoffAgent):
        return _compile_handoff_agent(agent, ctx)
    if isinstance(agent, GraphAgent):
        return _compile_graph_agent(agent, ctx)
    raise NotImplementedError(
        f"compile_to_langgraph: agent type {type(agent).__name__!r} not supported. "
        f"Supported: LlmAgent, SequentialAgent, ParallelAgent, LoopAgent, "
        f"RouterAgent, KeywordRouter, HandoffAgent, GraphAgent."
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


_CELL_TYPES = (str, int, float, bool, type(None))


def _markdown_table(header: list[str], rows: list[list[Any]]) -> str:
    def cell(value: Any) -> str:
        # Model-written text stays literal: no image, link or HTML can render from a cell.
        text = " ".join(("" if value is None else str(value)).split())[:80]
        text = re.sub(r"([\\`*_\[\]()<>|!#~@])", r"\\\1", text)
        # Break GFM autolinks too (scheme://, www., email); other ':' and '.' stay readable.
        return re.sub(r"(?i)\bwww\.", lambda m: m.group()[:3] + "\\.", text.replace("://", "\\://"))

    lines = [header, ["---"] * len(header), *rows]
    return "\n".join("| " + " | ".join(cell(v) for v in line) + " |" for line in lines)


def _records_table(value: Any) -> str | None:
    """A declared ``output_table_path`` value (a list of flat records) as a markdown table."""
    if (not isinstance(value, list) or not value
            or not all(isinstance(r, dict) and all(isinstance(v, _CELL_TYPES) for v in r.values()) for r in value)):
        return None
    columns = list(dict.fromkeys(k for r in value for k in r))[:8]
    if not columns:
        return None
    table = _markdown_table(columns, [[r.get(c) for c in columns] for r in value[:50]])
    # The blank line ends the GFM table, so the note isn't parsed as another row.
    return table + f"\n\n… {len(value) - 50} more rows" if len(value) > 50 else table


def _slots_table(value: Any) -> str | None:
    """A declared ``output_slots_path`` value (``{slot: value | null}``) as a Slot/Value table; ``—`` marks missing."""
    if not isinstance(value, dict) or not 1 <= len(value) <= 16 or not all(isinstance(v, _CELL_TYPES) for v in value.values()):
        return None
    return _markdown_table(["Slot", "Value"], [[k, "—" if v is None or v == "" else v] for k, v in value.items()])

def compile_to_langgraph(
    agent: BaseAgent,
    *,
    ws: "WorkspaceClient | None",
    service_ws: "WorkspaceClient | None" = None,
    model: str,
    headers: Any | None = None,
    checkpointer: Any | None = None,
    request: Any | None = None,
    platform_tools: dict[str, list[Any]] | None = None,
    tenant: "TenantSqlSession | None" = None,
    steering: Any | None = None,
    request_context: "Mapping[str, Any] | None" = None,
) -> Any:
    """Compile an apx-agent declarative agent tree to a LangGraph runtime.

    Args:
        agent: The apx-agent ``BaseAgent`` to compile (currently ``LlmAgent``
            or ``SequentialAgent``; more types coming).
        ws: The user-scoped ``WorkspaceClient`` that ``Dependencies.UserClient``,
            ``Dependencies.Workspace``, and ``Dependencies.Sql`` close over.
            Build it per request from the OBO header
            (``X-Forwarded-Access-Token``). ``None`` never falls back to service
            credentials.
        service_ws: The App service-principal ``WorkspaceClient`` that
            ``Dependencies.Client`` closes over. Direct callers that declare a
            service-client tool must pass this explicitly; it is never inferred
            from ``ws`` or created during compilation.
        model: A Databricks serving endpoint (e.g.
            ``"databricks-claude-sonnet-4-6"``).
        headers: Optional ``DatabricksAppsHeaders``, surfaced to tools that
            declare ``Dependencies.Headers``.
        request: The request this compile serves, surfaced to a
            ``HandoffAgent``'s ``route`` hook (#1452). Compile is per request
            on the paths that pass one, so the closure never crosses turns.
        platform_tools: Materialized agent.toml tools by id, bound to every
            leaf that references them with ``platform_tools(...)``.
        tenant: The request's resolved tenant (the claim path), which
            ``Dependencies.TenantSql`` closes over. ``None`` refuses those
            tools under ``tenant_sql=``; under ``query_identity=`` they run as
            the OBO user or the app service principal on the pinned warehouse
            instead. Either way, every tool must be able to run under the
            claim path or compilation raises.
        steering: Optional ``SteeringDrain`` (#1404). When set, pending
            steering input is drained into the turn as user messages at every
            model-call boundary. Applies to the ``create_agent`` (LlmAgent)
            path; author-built ``GraphAgent`` graphs manage their own loop.
        request_context: The turn's structured per-request app data (#1454),
            surfaced to tools that declare ``Dependencies.RequestContext``.
            Served hosts pass ``custom_inputs["request_context"]`` here; it is
            app data, never an identity source, and never enters model input.

    Returns:
        A LangGraph ``CompiledStateGraph``. Invoke with
        ``{"messages": [HumanMessage(content="...")]}`` or stream via
        ``.astream(..., stream_mode="updates", subgraphs=True)``.

    Example::

        from langchain_core.messages import HumanMessage
        from apx_agent import (
            Dependencies, LlmAgent, SequentialAgent, compile_to_langgraph,
        )

        def scan(lookback_hours: int, ws: Dependencies.UserClient) -> str:
            \"\"\"Scan demand clusters for the lookback window.\"\"\"
            ...

        pipeline = SequentialAgent(agents=[
            LlmAgent(name="scanner", tools=[scan], instructions="..."),
            ...
        ])

        # ws is user-only — see _defaults._get_user_client
        graph = compile_to_langgraph(
            pipeline, ws=ws, model="databricks-claude-sonnet-4-6"
        )
        result = graph.invoke({"messages": [HumanMessage(content=prompt)]})
    """
    if checkpointer is not None and not isinstance(agent, (LlmAgent, GraphAgent)):
        # Scope: thread-scoped short-term memory is wired only on the LlmAgent
        # (create_agent) path and GraphAgent (the saver goes to the author's build()).
        # Composite agents (Sequential/Parallel/Loop/Router/Handoff) would need the
        # saver threaded into each graph.compile() site — deferred until something needs it.
        raise NotImplementedError(
            "checkpointer (short-term memory) is currently supported only for "
            f"LlmAgent and GraphAgent, not {type(agent).__name__}."
        )
    from ._tenant_sql import tenant_sql_for

    tenant_cfg = tenant_sql_for(agent)
    if tenant_cfg is not None:
        from ._tenant_sql import require_tenant_safe_tools

        require_tenant_safe_tools(agent, tenant_cfg)
    fallback_warehouse = None
    if tenant_cfg is not None and getattr(agent, "query_identity", None) is not None:
        # query_identity= (#1448): a request naming no claim runs TenantSql
        # tools as the OBO user or the app service principal on the pinned
        # warehouse; a resolved claim still runs as its own token.
        fallback_warehouse = tenant_cfg.warehouse_id
    sink = getattr(agent, "event_sink", None)
    if sink is None:
        # Serve-time injection (#1467). Resolved at compile, not at emit: the
        # served hosts compile per turn inside the request context, and node
        # executors do not carry contextvars across.
        from ._event_sink import EVENT_SINK

        sink = EVENT_SINK.get()
    ctx = CompileContext(
        service_ws=service_ws,
        user_ws=ws,
        model=model,
        headers=headers,
        checkpointer=checkpointer,
        request=request,
        remote_leaf_bindings=getattr(agent, "_apx_remote_leaf_bindings", {}),
        platform_tools=None if platform_tools is None else dict(platform_tools),
        tenant_mode=tenant_cfg is not None,
        tenant=tenant,
        tenant_fallback_warehouse=fallback_warehouse,
        steering=steering,
        request_context=request_context,
        event_sink=sink,
    )
    return _compile_any(agent, ctx)
