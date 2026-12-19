"""Agent types — BaseAgent and all composition patterns."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel
from typing_extensions import TypedDict, Unpack

from ._contracts import check_contract_edge, resolve_contract_refs, resolve_contract_switches
from ._models import (
    AfterAgentCallback,
    AfterModelHook,
    AfterToolHook,
    AgentContext,
    AgentTool,
    BeforeAgentCallback,
    BeforeModelHook,
    BeforeToolHook,
    GatewayConfig,
    DataConfig,
    ExampleBackendConfig,
    ExampleWorkflow,
    GuardrailsConfig,
    InputGuardrailFn,
    MemoryBackendConfig,
    NativeBinding,
    Message,
    OnModelErrorCallback,
    OnToolErrorCallback,
    OutputGuardrailFn,
    QueryIdentityConfig,
    RuntimeTarget,
    SessionBackendConfig,
    TenantSqlConfig,
    _ToolFn,
    FLOW_GRAPH_TOOL_NAME,
    message_input_schema,
    normalize_memory_knob,
    structured_input_schema,
)
from ._service_policies import ServicePoliciesConfig
from ._inspection import (
    _inspect_tool_fn,
    _make_input_model,
    _make_route_handler,
    _schema_for_model,
    _schema_for_return,
)
from ._tool_search import validate_tool_loading

if TYPE_CHECKING:
    from httpx import AsyncClient

    from ._event_sink import EventSink
    from ._sub_agent_tasks import SubAgentManager

logger = logging.getLogger(__name__)

# Sub-agent card fetch (#440): bounded retry at startup, lazy repair on first
# use. Boot order in a fleet is not controllable, so a peer that is still
# starting refuses connections for a few seconds — retry cheap failures with
# short backoff, but never hold serving startup past the budget.
_CARD_FETCH_ATTEMPTS = 3
_CARD_FETCH_BACKOFF_S = 0.5
_CARD_FETCH_BUDGET_S = 5.0


def _card_structured_input_schema(card: dict[str, Any]) -> dict[str, Any] | None:
    """The peer card's ``inputSchema`` when it defines the whole-agent interface.

    A config-declared sub-agent becomes ONE delegate tool addressing the peer
    as a whole. Only when the card advertises exactly one skill with a usable
    structured ``inputSchema`` is that schema the agent's interface (#442);
    multi-skill peers keep the free-text ``{message}`` wrapper — their own
    LLM routes across skills internally.
    """
    skills = card.get("skills")
    if not isinstance(skills, list):
        return None
    skills = [
        skill for skill in skills
        if isinstance(skill, dict)
        and (skill.get("name") or skill.get("id")) != FLOW_GRAPH_TOOL_NAME
    ]
    if len(skills) != 1:
        return None
    skill = skills[0]
    return structured_input_schema(skill.get("inputSchema"))


class AgentSettings(TypedDict, total=False):
    """apx runtime settings any agent may declare (agent-toml-source-of-truth.md, sub-project 2)."""

    model: str
    target: RuntimeTarget
    identity: str
    recovery: bool
    gateway: GatewayConfig
    service_policies: ServicePoliciesConfig
    guardrails: GuardrailsConfig
    knowledge: str
    vector_search_index: str
    bindings: dict[str, str | NativeBinding]
    url: str
    registry: str
    api_prefix: str
    examples: list[str]
    workflows: list[ExampleWorkflow]
    data: DataConfig
    executor: str
    example: ExampleBackendConfig
    app_state: dict[str, Any]
    tenant_sql: TenantSqlConfig
    query_identity: QueryIdentityConfig
    event_sink: "EventSink"


class CompositeSettings(AgentSettings, total=False):
    """AgentSettings plus ``description``, which LlmAgent takes as its own argument."""

    description: str


class BaseAgent:
    """Abstract base for all agent types.

    Subclass to create custom orchestration patterns, or use the built-in
    ``LlmAgent`` (alias: ``Agent``), ``SequentialAgent``, and ``ParallelAgent``.
    """

    model: str | None = None
    target: RuntimeTarget | None = None
    identity: str | None = None
    recovery: bool | None = None
    gateway: GatewayConfig | None = None
    service_policies: ServicePoliciesConfig | None = None
    guardrails: GuardrailsConfig | None = None
    knowledge: str | None = None
    vector_search_index: str | None = None
    bindings: dict[str, str | NativeBinding] | None = None
    url: str | None = None
    registry: str | None = None
    api_prefix: str | None = None
    examples: list[str] | None = None
    workflows: list[ExampleWorkflow] | None = None
    data: DataConfig | None = None
    executor: str | None = None
    example: ExampleBackendConfig | None = None
    app_state: dict[str, Any] | None = None
    """Deploy-time constants seeded as ``app:<key>`` on every invoke (#1233)."""
    tenant_sql: TenantSqlConfig | None = None
    """Bring-your-own per-tenant SQL credentials for row-level filtering (deprecated; use ``query_identity``)."""
    query_identity: QueryIdentityConfig | None = None
    """One identity setting — the query identity resolves per request (#1448)."""
    event_sink: "EventSink | None" = None
    """Receives one ``step.output`` event per validated step output (#1467).

    Declare it on the root composed agent; every host that compiles the agent
    uses it. None (the default) emits nothing. A serve-time alternative is the
    ``EVENT_SINK`` contextvar."""
    _prompt_variables: dict[str, dict[str, str | int | float | bool]] | None = None
    """Values for the ``{{ name }}`` placeholders of pinned prompt templates, keyed by binding key (#1350)."""
    _description: str | None = None
    _overrides: Mapping[str, Any] = MappingProxyType({})
    """Per-agent values that differ from the app's; written by resolve_settings."""
    _platform_operations: tuple[Any, ...] = ()
    """Declared Databricks SDK operations for ``generate_platform_client`` (#946)."""

    def overlay_instructions(self, overlay: str) -> None:
        """Compose *overlay* above this agent's own (e.g. schema-grounded) instructions, once.

        The same composition the agent's settings instructions always got at finalize (persona
        above grounding); generated agent.py uses it for template-built agents (3b-3b)."""
        from ._prompt_assembly import compose_instructions

        if not hasattr(self, "_instructions"):
            raise TypeError(f"{type(self).__name__} has no instructions to overlay")
        if overlay.strip() and not getattr(self, "_persona_overlaid", False):
            setattr(self, "_instructions", compose_instructions(base=getattr(self, "_instructions"), overlay=overlay))
            self._persona_overlaid = True
            self._persona_overlay = overlay

    def configure(self, **settings: Any) -> None:
        """Declare apx runtime settings after construction (same keys as the constructor's).

        Generated agent.py uses it for agents built by a third-party template, whose
        build() takes no settings. Literal keywords here are read statically, like the
        constructor's, so deploy sees target/memory/session before importing agent.py."""
        self._set_settings(settings)

    def _set_settings(self, settings: Mapping[str, Any]) -> None:
        unknown = sorted(set(settings) - set(CompositeSettings.__annotations__))
        if unknown:
            raise TypeError(f"unknown agent setting(s): {', '.join(unknown)}")
        identity = settings.get("identity")
        if identity is not None:
            from ._tool_scope import _validate_identity

            try:
                _validate_identity(identity)
            except ValueError as exc:
                raise ValueError(f"identity: {exc}") from exc
        if settings.get("recovery") and settings.get("target") == "responses_agent":
            raise ValueError("recovery requires target='durable_agent_server'")
        if settings.get("tenant_sql") is not None and settings.get("query_identity") is not None:
            raise ValueError("declare identity once: query_identity= replaces tenant_sql=; set one, not both")
        sink = settings.get("event_sink")
        if sink is not None and not callable(getattr(sink, "emit", None)):
            raise TypeError("event_sink must provide emit(event)")
        from pydantic import TypeAdapter

        from ._models import AgentConfig

        description = settings.get("description")
        if isinstance(description, str):
            self._description = description  # the attribute LlmAgent uses for its own description
        for key, value in settings.items():
            if key == "description" or value is None:  # None means "not declared here"
                continue
            if key == "app_state":
                # The field annotation is dict[str, Any]; normalize here so the
                # AgentConfig validator (prefixes, JSON values) still runs.
                from ._app_state import normalize_app_state

                setattr(self, key, normalize_app_state(value))
                continue
            if key == "event_sink":
                # A Python sink object (validated above), never AgentConfig/TOML data.
                setattr(self, key, value)
                continue
            # Generated agent.py passes dicts; validate into the AgentConfig field's type (3b-3b).
            setattr(self, key, TypeAdapter(AgentConfig.model_fields[key].annotation).validate_python(value))

    async def run(self, messages: list[Message], request: Request) -> str:
        """Run and return the final text response."""
        raise NotImplementedError

    async def stream(self, messages: list[Message], request: Request) -> AsyncGenerator[str, None]:
        """Yield text chunks as the agent produces them.

        The default implementation runs to completion and yields the result
        as a single chunk. Override for true token streaming.
        """
        yield await self.run(messages, request)

    def get_tool_routers(self) -> list[APIRouter]:
        """Return FastAPI routers for this agent's tool endpoints."""
        return []

    def collect_tools(self) -> list[AgentTool]:
        """Return AgentTool descriptors for all local tools in this agent tree."""
        return []

    async def fetch_remote_tools(self) -> list[AgentTool]:
        """Fetch AgentTool descriptors from remote sub-agents (A2A)."""
        return []


def _normalized_prompt_variables(
    declared: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, dict[str, str | int | float | bool]] | None:
    """Constructor shape check for pinned-template values (#1350).

    Placeholder names are checked against the pinned templates at pin load,
    not here: the constructor cannot see the registry.
    """
    if declared is None:
        return None
    normalized: dict[str, dict[str, str | int | float | bool]] = {}
    for key, values in declared.items():
        if not isinstance(key, str) or not isinstance(values, Mapping):
            raise TypeError(
                "prompt_variables must map an [experimental.prompts] binding key "
                "to a mapping of placeholder name to value"
            )
        checked: dict[str, str | int | float | bool] = {}
        for name, value in values.items():
            if not isinstance(name, str) or not isinstance(value, (str, int, float, bool)):
                raise TypeError(
                    f"prompt_variables[{key!r}] must map placeholder names to str, int, float, or bool values"
                )
            checked[name] = value
        normalized[key] = checked
    return normalized if normalized else None


def _validated_session_budget(session_budget: Mapping[str, Any] | None) -> dict[str, int | float] | None:
    """A cumulative per-session ``tokens`` and/or ``usd`` cap (#768, #836), validated; None = uncapped."""
    if session_budget is None:
        return None
    extra = set(session_budget) - {"tokens", "usd"}
    if extra or not session_budget:
        raise ValueError(f"session_budget supports 'tokens' and/or 'usd', got {sorted(session_budget)}")
    stored: dict[str, int | float] = {}
    if "tokens" in session_budget:
        tokens = session_budget["tokens"]
        # bool is an int subclass — reject it explicitly. A non-positive cap
        # would refuse every turn; a non-int crashes the first comparison.
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens <= 0:
            raise ValueError(f"session_budget['tokens'] must be a positive int, got {tokens!r}")
        stored["tokens"] = tokens
    if "usd" in session_budget:
        usd = session_budget["usd"]
        if isinstance(usd, bool) or not isinstance(usd, (int, float)) or not math.isfinite(usd) or usd <= 0:
            raise ValueError(f"session_budget['usd'] must be a positive finite number, got {usd!r}")
        stored["usd"] = float(usd)
    return stored


def _analyze_tools(fns: list[_ToolFn]) -> list[Any]:
    """(fn, plain params, dependency names, input model) per tool, shared by LlmAgent and GraphAgent."""
    analyzed: list[Any] = []
    for fn in fns:
        signature = _inspect_tool_fn(fn)
        analyzed.append((fn, signature.plain_params, signature.dep_param_names,
                         _make_input_model(fn, signature.plain_params)))
    return analyzed


def _tool_descriptors(analyzed: list[Any]) -> list[AgentTool]:
    """The card / MCP descriptors for analyzed tools (injected Dependencies stay hidden)."""
    from ._tool_scope import get_scope  # noqa: PLC0415

    return [
        AgentTool(
            name=fn.__name__,
            description=(fn.__doc__ or "").strip(),
            input_schema=_schema_for_model(input_model),
            output_schema=_schema_for_return(fn),
            callers=scope.callers if (scope := get_scope(fn)) else (),
        )
        for fn, _, _, input_model in analyzed
    ]


def _tool_router(analyzed: list[Any]) -> APIRouter:
    """A POST /tools/<name> route per analyzed tool, with its ToolScope caller check."""
    from fastapi import Depends  # noqa: PLC0415

    from ._tool_scope import caller_dependency  # noqa: PLC0415

    router = APIRouter()
    for fn, _plain_params, dep_names, input_model in analyzed:
        check = caller_dependency(fn)
        router.add_api_route(
            f"/tools/{fn.__name__}",
            _make_route_handler(fn, input_model, dep_names),
            methods=["POST"],
            operation_id=fn.__name__,
            summary=fn.__doc__ or fn.__name__,
            response_model=None,
            dependencies=[Depends(check)] if check else None,
        )
    return router


class LlmAgent(BaseAgent):
    """LLM-powered agent with tool calling via Mosaic AI Model Serving.

    Typed tool functions are registered at construction time. Parameters typed
    as ``Dependencies.*`` are injected by FastAPI and excluded from the schema;
    all other typed parameters become tool inputs derived from their type hints.
    ``tools`` may be omitted — an orchestrator whose only capabilities are
    remote ``sub_agents`` (constructor or config-declared) has no local tools.

    ``instructions`` sets a system prompt prepended to every conversation.
    When omitted, falls back to the project's declared ``instructions`` setting. Use the constructor param to override per-agent within a
    ``SequentialAgent`` or ``ParallelAgent`` composition.

    ``prompt_variables`` supplies values for the ``{{ name }}`` placeholders of
    a pinned Prompt Registry template (#1350): the outer key is the
    ``[experimental.prompts]`` binding key, the inner mapping the placeholder
    name to a str/int/float/bool value. A fully supplied template pin can
    become the agent's instructions; a missing or extra value fails startup.

    ``output_schema`` declares a Pydantic model for the final JSON answer.
    ``input_schema`` and ``input_key`` declare a bounded native domain object
    and its keyed-state slot, available to tools through ``Dependencies.State``.
    ``input_preparation`` is a trusted Python callable on a bound native leaf;
    it receives detached keyed state and returns its next input before validation.
    ``output_tool`` names the one Python tool whose successful execution result
    must be published instead of the model's final JSON. Skipped/repeated calls fail.
    ``output_status_path`` selects a nested JSON field for recorded native domain
    status; the default is the output's top-level ``status`` field.
    ``output_message_path`` names the output field a person reads when this step
    ends a ``SequentialAgent``, by halting it or by being its last step. The
    sequence then ends with that text as a plain assistant message (an empty
    field adds none); a step that can do neither is refused at compile time.
    ``output_replies_path`` (requires ``output_message_path``) names a list of 1-4
    short strings the native chat page offers as quick-reply buttons under that answer.
    ``output_table_path`` (requires ``output_message_path``) names a list of flat
    records shown as a markdown table under that answer (at most 8 columns and 50 rows).
    ``output_slots_path`` (requires ``output_message_path``) names a ``{slot: value | null}``
    object of at most 16 entries, shown above the answer as a Slot/Value table with
    ``—`` for missing slots. Both go into the answer text, so every client sees them;
    cells are escaped so they never render as links, images or HTML, and any other
    shape adds nothing.
    Native outputs retain exact JSON and verified DataParts in the reserved
    ``apx_native_artifacts`` state map, indexed by output key (or leaf name).
    The compiled producer validates strictly before publishing JSON-compatible
    data to ``output_key`` or calling ``after_agent_callback``. ``run`` still
    returns a string (serialized validated JSON); ``stream`` buffers typed
    answers until validation. A mismatch raises ``OutputValidationError`` and
    stops the sequence. ``SequentialAgent(on_failure="escalate")`` opts into a
    structured failure packet; no retry occurs. ``timeout_s`` optionally bounds
    waiting for a leaf invocation, without promising rollback of tool effects.

    Example::

        def query_genie(question: str, space_id: str, ws: Dependencies.UserClient) -> str:
            \"\"\"Answer a question using a Genie Space.\"\"\"
            return ws.genie.ask(space_id=space_id, question=question).answer or ""

        agent = LlmAgent(
            tools=[query_genie],
            instructions="You are a helpful data analyst. Always cite the source.",
        )
    """

    def __init__(
        self,
        tools: list[_ToolFn] | None = None,
        sub_agents: list[str] | None = None,
        instructions: str = "",
        instruction: str = "",
        prompt_variables: Mapping[str, Mapping[str, Any]] | None = None,
        description: str = "",
        temperature: float | None = None,
        max_tokens: int | None = None,
        max_iterations: int | None = None,
        before_tool: BeforeToolHook | None = None,
        after_tool: AfterToolHook | None = None,
        before_model: BeforeModelHook | None = None,
        after_model: AfterModelHook | None = None,
        before_tool_callback: BeforeToolHook | None = None,
        after_tool_callback: AfterToolHook | None = None,
        before_model_callback: BeforeModelHook | None = None,
        after_model_callback: AfterModelHook | None = None,
        before_agent_callback: BeforeAgentCallback | None = None,
        after_agent_callback: AfterAgentCallback | None = None,
        on_model_error_callback: OnModelErrorCallback | None = None,
        on_tool_error_callback: OnToolErrorCallback | None = None,
        input_guardrails: list[InputGuardrailFn] | None = None,
        output_guardrails: list[OutputGuardrailFn] | None = None,
        context_window_tokens: int | None = None,
        name: str | None = None,
        memory: "str | MemoryBackendConfig | Mapping[str, Any]" = "off",
        session: "SessionBackendConfig | Mapping[str, Any] | None" = None,
        output_key: str | None = None,
        session_budget: dict[str, int | float] | None = None,
        tool_loading: str = "eager",
        output_schema: type[BaseModel] | str | None = None,
        input_schema: type[BaseModel] | str | None = None,
        input_key: str | None = None,
        input_preparation: Callable[[dict[str, Any]], dict[str, Any] | Awaitable[dict[str, Any]]] | None = None,
        output_tool: str | None = None,
        timeout_s: float | None = None,
        output_status_path: tuple[str, ...] | None = None,
        output_message_path: tuple[str, ...] | None = None,
        output_replies_path: tuple[str, ...] | None = None,
        output_table_path: tuple[str, ...] | None = None,
        output_slots_path: tuple[str, ...] | None = None,
        grounded: bool = False,
        **settings: Unpack[AgentSettings],
    ) -> None:
        # tools is optional (#449): an orchestrator whose only capabilities are
        # config-declared sub_agents has no local tools. None → a fresh list
        # per instance (never a shared mutable default).
        from ._platform_tools import PlatformToolRef  # noqa: PLC0415

        tools = [] if tools is None else tools
        self._platform_tool_refs = [t for t in tools if isinstance(t, PlatformToolRef)]
        self._tool_fns = [t for t in tools if not isinstance(t, PlatformToolRef)]
        self._sub_agent_urls = sub_agents or []
        # Sub-agent URLs already materialized as callable tools (idempotency
        # guard for repeated fetch_remote_tools calls). See #436.
        self._materialized_sub_agent_urls: set[str] = set()
        # URL → the degraded AgentTool descriptor registered when the card
        # fetch failed at startup; repaired lazily on first use (#440).
        self._degraded_sub_agents: dict[str, AgentTool] = {}
        # Durable async sub-agent task manager (#1407), created lazily on the
        # first materialized sub-agent — an agent with no sub-agents never
        # pays for it.
        self._sub_agent_manager: SubAgentManager | None = None
        self._instructions = instructions or instruction
        self._prompt_variables = _normalized_prompt_variables(prompt_variables)
        # G3: when set, the agent's final text is written to the shared state
        # channel under this key (readable by later steps via {key} templating).
        self._output_key = output_key
        # A str output_schema is a contract ref (agent:<id> / tool:<id>),
        # resolved against sibling steps at composite construction (#1466).
        self._output_schema_ref: str | None = output_schema if isinstance(output_schema, str) else None
        if self._output_schema_ref is None and output_schema is not None and (
            not isinstance(output_schema, type)
            or not issubclass(output_schema, BaseModel)
            or output_schema is BaseModel
        ):
            raise TypeError("output_schema must be a Pydantic BaseModel subclass or a contract ref 'agent:<id>'/'tool:<id>'")
        self._output_schema = None if isinstance(output_schema, str) else output_schema
        from ._native_input import NATIVE_ARTIFACTS_KEY, validate_input_declaration

        validate_input_declaration(input_schema, input_key)
        if output_key == NATIVE_ARTIFACTS_KEY:
            raise ValueError("output_key must be a non-reserved domain state slot")
        if output_key is not None and output_key.startswith("app:"):
            raise ValueError(
                "output_key cannot write an app: key; declare it in app_state. "
                "App constants are deploy-time config."
            )
        if input_preparation is not None and (not callable(input_preparation) or input_schema is None):
            raise ValueError("input_preparation requires a callable and declared input_schema")
        if output_tool is not None and (output_schema is None or output_tool not in {fn.__name__ for fn in self._tool_fns}):
            raise ValueError("output_tool requires an output_schema and a declared Python tool name")
        decorations = (("output_replies_path", output_replies_path), ("output_table_path", output_table_path),
                       ("output_slots_path", output_slots_path))
        for label, path in (("output_status_path", output_status_path), ("output_message_path", output_message_path),
                            *decorations):
            if path is not None and (
                output_schema is None or not isinstance(path, tuple) or not 1 <= len(path) <= 8
                or any(not isinstance(key, str) or not 1 <= len(key) <= 64 or not key.isascii() or not key.isidentifier()
                       for key in path)
            ):
                raise ValueError(f"{label} requires an output_schema and 1-8 safe JSON field names of at most 64 characters")
        for label, path in decorations:
            if path is not None and output_message_path is None:
                raise ValueError(f"{label} requires output_message_path")
        self._input_schema_ref: str | None = input_schema if isinstance(input_schema, str) else None
        self._input_schema = None if isinstance(input_schema, str) else input_schema
        self._input_key = input_key
        # grounded=True appends quote-only-input-figures to the system message (#1466).
        self._grounded = grounded
        self._input_preparation = input_preparation
        self._output_tool = output_tool
        self._output_status_path = output_status_path
        self._output_message_path = output_message_path
        self._output_replies_path = output_replies_path
        self._output_table_path = output_table_path
        self._output_slots_path = output_slots_path
        if timeout_s is not None:
            if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0:
                raise ValueError("timeout_s must be a positive finite number")
        self._timeout_s = timeout_s
        # Cumulative per-session token and/or usd cap (#768, #836). Enforced at
        # the served-turn boundary against the checkpointer-persisted running
        # total (see _budget.py). None = uncapped.
        self._session_budget = _validated_session_budget(session_budget)
        # Deferred tool loading (#767): "eager" binds every author tool on the
        # first compiled hop (today's behavior). "deferred" advertises only
        # tool_search until a match writes names into state["bound_tools"].
        self._tool_loading = validate_tool_loading(tool_loading)
        self._description = description
        self._name = name
        self._temperature = temperature
        self._max_tokens = max_tokens
        self._max_iterations = max_iterations
        self._before_tool = before_tool_callback or before_tool
        self._after_tool = after_tool_callback or after_tool
        self._before_model = before_model_callback or before_model
        self._after_model = after_model_callback or after_model
        self._before_agent_callback = before_agent_callback
        self._after_agent_callback = after_agent_callback
        self._on_model_error_callback = on_model_error_callback
        self._on_tool_error_callback = on_tool_error_callback
        self._input_guardrails = input_guardrails or []
        self._output_guardrails = output_guardrails or []
        self._context_window_tokens = context_window_tokens
        self._set_settings(settings)
        self.memory_config: MemoryBackendConfig | None
        self.session_config: SessionBackendConfig | None
        if isinstance(memory, str):
            memory_config, session_config = normalize_memory_knob(
                memory,
                catalog=getattr(self, "catalog", None),
                schema=getattr(self, "schema", None),
                name=self._name,
            )
        else:
            # Explicit backend (3b-3a): the models validate it; no session is invented.
            memory_config, session_config = MemoryBackendConfig.model_validate(memory), None
        if session is not None:
            session_config = SessionBackendConfig.model_validate(session)
        self._session_explicit = session is not None
        self.memory_config, self.session_config = memory_config, session_config

        # Pre-analyze all functions at construction time
        self._analyzed = _analyze_tools(self._tool_fns)
        # Monotonic counter bumped whenever the runtime callable tool set changes.
        self._tools_version = 0

    async def _apply_input_guardrails(self, messages: list[Message]) -> str | None:
        for guard in self._input_guardrails:
            result = await self._call_hook(guard, messages)
            if result is not None:
                return result
        return None

    async def _apply_output_guardrails(self, text: str) -> str | None:
        for guard in self._output_guardrails:
            result = await self._call_hook(guard, text)
            if result is not None:
                return result
        return None

    async def _invoke_callback(self, callback: Any, *args: Any) -> None:
        if callback is None:
            return
        await self._call_hook(callback, *args)

    @staticmethod
    async def _call_hook(callback: Any, *args: Any, **kwargs: Any) -> Any:
        from ._step_contract import has_deadline, run_sync_tool

        if has_deadline() and not inspect.iscoroutinefunction(callback):
            import asyncio

            result = await asyncio.to_thread(run_sync_tool, callback, *args, **kwargs)
        else:
            result = callback(*args, **kwargs)
        if inspect.isawaitable(result):
            return await result
        return result

    async def run(self, messages: list[Message], request: Request) -> str:
        from ._compile_run import run_via_compile

        if self._output_schema is not None or self._timeout_s is not None:
            # The producer wrapper owns validation, guards and success hooks.
            return await run_via_compile(self, messages, request)
        await self._invoke_callback(self._before_agent_callback, messages)
        if rejection := await self._apply_input_guardrails(messages):
            return rejection
        text = await run_via_compile(
            self, messages, request, instructions=self._instructions
        )
        if replacement := await self._apply_output_guardrails(text):
            return replacement
        await self._invoke_callback(self._after_agent_callback, text)
        return text

    async def stream(self, messages: list[Message], request: Request) -> AsyncGenerator[str, None]:
        from ._compile_run import stream_via_compile

        if self._output_schema is not None or self._timeout_s is not None:
            async for chunk in stream_via_compile(self, messages, request):
                yield chunk
            return
        await self._invoke_callback(self._before_agent_callback, messages)
        if rejection := await self._apply_input_guardrails(messages):
            yield rejection
            return

        full_text = ""
        async for chunk in stream_via_compile(
            self, messages, request, instructions=self._instructions
        ):
            full_text += chunk
            yield chunk

        # NOTE: In streaming mode, earlier tokens have already been delivered to the
        # client. The guardrail replacement is appended rather than substituted.
        # Callers requiring full replacement should use run() instead of stream().
        if replacement := await self._apply_output_guardrails(full_text):
            yield f"\n\n---\n**[Content filtered]** {replacement}"
        await self._invoke_callback(self._after_agent_callback, full_text)


    def build_router(self) -> APIRouter:
        """Build an APIRouter with a POST route for each tool."""
        return _tool_router(self._analyzed)

    def get_tool_routers(self) -> list[APIRouter]:
        return [self.build_router()]

    def _register_tool(self, fn: _ToolFn) -> None:
        """Append a tool post-construction, keeping _tool_fns and _analyzed in sync.

        Run-time compile reads _tool_fns; collect_tools()/build_router() read
        _analyzed. Both must grow together or a tool added after __init__ is
        invisible to the A2A card / MCP surface / per-tool routes.
        """
        self._tool_fns.append(fn)
        signature = _inspect_tool_fn(fn)
        plain_params = signature.plain_params
        dep_names = signature.dep_param_names
        input_model = _make_input_model(fn, plain_params)
        self._analyzed.append((fn, plain_params, dep_names, input_model))
        self._tools_version += 1
        # A scoped tool registered after the first guard snapshot must still
        # be enforced. attach_scope_guard is a no-op when a live guard is
        # already on this leaf; otherwise it wires one now.
        from ._tool_scope import attach_scope_guard  # noqa: PLC0415

        attach_scope_guard(self)

    @property
    def tools_version(self) -> int:
        """Monotonic version of the runtime callable tool set."""
        return self._tools_version

    def register_tool(self, fn: _ToolFn) -> None:
        """Add or replace a tool on a live agent, post-construction."""
        name = getattr(fn, "__name__", None)
        if name is not None:
            self._tool_fns = [
                existing for existing in self._tool_fns
                if existing.__name__ != name
            ]
            self._analyzed = [
                row for row in self._analyzed
                if row[0].__name__ != name
            ]
        self._register_tool(fn)

    def unregister_tool(self, name: str) -> bool:
        """Remove a tool by name. Returns True when a tool was removed."""
        before = len(self._tool_fns)
        self._tool_fns = [fn for fn in self._tool_fns if fn.__name__ != name]
        self._analyzed = [row for row in self._analyzed if row[0].__name__ != name]
        removed = len(self._tool_fns) < before
        if removed:
            self._tools_version += 1
        return removed

    def collect_tools(self) -> list[AgentTool]:
        return _tool_descriptors(self._analyzed)

    async def fetch_remote_tools(self) -> list[AgentTool]:
        """Fetch agent cards from sub-agent URLs and build tools from them.

        Uses the workspace client's auth headers to authenticate with
        Databricks Apps (which require OAuth/bearer tokens).

        Besides returning the card descriptors (the A2A/MCP advertisement
        surface), each sub-agent is also **materialized as a callable tool**
        in ``_tool_fns`` via ``_ensure_sub_agent_tool`` — the compiled graph
        builds its tool set from ``_tool_fns`` only, so without this step the
        card advertised delegation the LLM could never perform (#436).

        A failed card fetch is retried a few times within a small budget
        (fleet boot races — #440); if it still fails, a degraded fallback
        descriptor is registered and repaired lazily on the tool's first
        invocation (see ``_upgrade_sub_agent``).
        """
        from httpx import AsyncClient

        from ._env import resolve_env_var

        resolved_urls: list[str] = []
        for raw_url in self._sub_agent_urls:
            url = resolve_env_var(raw_url)
            if not url:
                logger.warning(f"sub_agent env var {raw_url} not set — skipping")
                continue
            resolved_urls.append(url)
        if not resolved_urls:
            return []

        from databricks.sdk import WorkspaceClient

        # Get auth headers from the workspace client for app-to-app calls
        try:
            ws = WorkspaceClient()
            auth_headers = ws.config.authenticate()
        except Exception:
            auth_headers = {}

        tools: list[AgentTool] = []
        async with AsyncClient(timeout=10.0) as client:
            for url in resolved_urls:
                base_url = url.rstrip("/")
                card = await self._fetch_sub_agent_card(client, base_url, auth_headers)

                degraded = self._degraded_sub_agents.get(base_url)
                structured: dict[str, Any] | None = None
                if card is not None:
                    # A card may advertise an empty description; normalize it
                    # so the sub-agent tool always states a purpose (#635).
                    description = routing_description(
                        card.get("description"), f"Agent at {url}"
                    )
                    if degraded is not None:
                        # A repeated fetch found the previously-degraded peer
                        # alive. The callable delegate keeps its startup name
                        # (the compiled graph binds by function name) — repair
                        # the description in place and reuse that name here.
                        # The delegate was also registered with the {message}
                        # wrapper, so the descriptor must keep advertising it:
                        # advertised and callable stay in lockstep.
                        self._upgrade_sub_agent(base_url, description)
                        tool_name = degraded.name
                    else:
                        raw_name = card.get("name", url.split("/")[-1])
                        tool_name = raw_name.replace("-", "_").replace(" ", "_")
                        # Carry the card's real input schema instead of
                        # collapsing every peer to {message: string} (#442).
                        structured = _card_structured_input_schema(card)
                else:
                    # Derive name from URL — the sub-agent is still callable at
                    # runtime via the user's OBO token even if the card fetch
                    # fails (e.g. Databricks Apps OAuth proxy).
                    parts = url.rstrip("/").split("/")[-1].split(".")[0].split("-")[0:-1]
                    raw_name = "-".join(parts) if parts else url.split("/")[-1]
                    description = f"Remote agent at {url} (card fetch failed — tool is still callable)"
                    tool_name = raw_name.replace("-", "_").replace(" ", "_")

                descriptor = AgentTool(
                    name=tool_name,
                    description=description,
                    input_schema=structured if structured is not None else message_input_schema(),
                    output_schema={"type": "string"},
                    sub_agent_url=base_url,
                )
                # Advertised AND callable must come from the same loop: register
                # the matching delegate tool so the compiled graph can invoke
                # it, and advertise only once that succeeded — a name collision
                # otherwise promises delegation the graph cannot perform (#636).
                if not self._ensure_sub_agent_tool(
                    tool_name, description, base_url, input_schema=structured
                ):
                    continue
                tools.append(descriptor)
                # #1407: every materialized sub-agent is also spawnable in the
                # background via spawn_sub_agent (durable task state).
                self._sub_agent_task_manager().register_remote_target(tool_name, base_url)
                if card is None and base_url in self._materialized_sub_agent_urls:
                    self._degraded_sub_agents.setdefault(base_url, descriptor)
                    logger.warning(
                        "sub-agent %s: card fetch failed after %d attempts — "
                        "registered degraded stub %r; will repair on first use",
                        base_url,
                        _CARD_FETCH_ATTEMPTS,
                        tool_name,
                    )
                else:
                    logger.info(f"Registered sub-agent '{tool_name}' from {url}")

        self._ensure_sub_agent_lifecycle_tools()
        return tools

    async def _fetch_sub_agent_card(
        self, client: AsyncClient, base_url: str, auth_headers: dict[str, str]
    ) -> dict[str, Any] | None:
        """GET a sub-agent's A2A card, retrying fast failures within a budget.

        Boot order in a fleet is not controllable: a peer that is still
        starting refuses connections for a few seconds (#440). Cheap failures
        (connection refused) are retried with short backoff; a slow failure
        (timeout) burns the budget and stops the loop, so one dead peer never
        holds serving startup for more than roughly ``_CARD_FETCH_BUDGET_S``
        plus a single request timeout.
        """
        card_url = f"{base_url}/.well-known/agent.json"
        started = time.monotonic()
        for attempt in range(1, _CARD_FETCH_ATTEMPTS + 1):
            try:
                response = await client.get(card_url, headers=auth_headers)
                response.raise_for_status()
                return response.json()
            except Exception as e:
                logger.warning(
                    f"Failed to fetch agent card from {card_url} "
                    f"(attempt {attempt}/{_CARD_FETCH_ATTEMPTS}): {e}"
                )
            if (
                attempt == _CARD_FETCH_ATTEMPTS
                or time.monotonic() - started >= _CARD_FETCH_BUDGET_S
            ):
                break
            await asyncio.sleep(_CARD_FETCH_BACKOFF_S * attempt)
        return None

    def _upgrade_sub_agent(self, base_url: str, description: str) -> None:
        """Repair a degraded sub-agent entry once its card became fetchable (#440).

        Upgrades the advertised descriptor and the delegate's LLM-facing
        ``__doc__`` in place (``collect_tools`` and the compiled graph both
        read ``__doc__`` live). The tool NAME stays as registered at startup:
        the compiled graph binds tools by function name and the A2A card
        snapshot is frozen at startup, so renaming would desync advertised
        from callable.
        """
        if not description:
            return
        descriptor = self._degraded_sub_agents.pop(base_url, None)
        if descriptor is None:
            return
        descriptor.description = description
        for fn in self._tool_fns:
            if fn.__name__ == descriptor.name:
                fn.__doc__ = description
        logger.info(
            "sub-agent %s: card fetch recovered — tool %r description repaired "
            "(tool name is fixed at startup; the A2A card snapshot refreshes "
            "on restart)",
            base_url,
            descriptor.name,
        )

    def _ensure_sub_agent_tool(
        self,
        name: str,
        description: str,
        base_url: str,
        input_schema: dict[str, Any] | None = None,
    ) -> bool:
        """Register the callable delegate tool for a sub-agent URL (idempotent).

        Returns whether the sub-agent is callable under ``name`` — ``False``
        only when an existing tool already owns that name, so the caller can
        avoid advertising a delegation it cannot perform (#636).

        The A2A card advertises sub-agents from ``fetch_remote_tools``; the
        compiled LangGraph builds its tools from ``_tool_fns``. Before #436
        those never met — the card promised delegation the graph could not
        perform, and the orchestrator LLM hallucinated the sub-agent's answer.
        Registering here (from the same loop that builds the card descriptor)
        keeps the two surfaces derived from one source of truth.

        ``input_schema`` (the peer card's structured ``inputSchema``, already
        vetted by ``structured_input_schema``) makes the delegate expose the
        peer's real typed parameters instead of one ``message`` string (#442).

        Card-fetch failures never reach this method as errors: the caller
        passes the degraded name/description, and the delegate itself returns
        a clear ``"sub-agent at <url> unreachable: ..."`` string if invoked
        while the peer is down — startup never hard-fails on a dead peer.
        The ``on_card`` hook reports the peer's card back the moment any
        invocation observes it, repairing a degraded registration (#440).
        """
        if base_url in self._materialized_sub_agent_urls:
            # Retroactively stamp an already-registered delegate so Topology
            # can hide it from uses-tool after a hot-apply / older process.
            for fn in self._tool_fns:
                if getattr(fn, "__name__", None) == name:
                    fn.__apx_sub_agent_url__ = base_url  # type: ignore[attr-defined]
            return True
        if any(fn.__name__ == name for fn in self._tool_fns):
            logger.warning(
                "sub-agent tool %r collides with an existing tool name — the "
                "existing tool keeps that name, so the sub-agent at %s is "
                "not advertised and not callable. Rename one of them.",
                name,
                base_url,
            )
            return False
        from ._agent_tool import remote_agent_tool  # noqa: PLC0415 — avoid import cycle

        tool = remote_agent_tool(
            base_url,
            name=name,
            description=description,
            input_schema=input_schema,
            on_card=lambda card: self._upgrade_sub_agent(base_url, card.description),
        )
        # Topology uses this to avoid double-drawing the same peer as both
        # uses-tool and delegates-to (hot-apply materializes a callable tool
        # AND keeps the URL in ``_sub_agent_urls``).
        tool.__apx_sub_agent_url__ = base_url  # type: ignore[attr-defined]
        self._register_tool(tool)
        self._materialized_sub_agent_urls.add(base_url)
        return True

    def _sub_agent_task_manager(self) -> "SubAgentManager":
        """The agent's durable async sub-agent task manager (#1407).

        Created lazily on first use — only agents that actually declare
        sub-agents pay for the rehydration pass over the task store.
        """
        if self._sub_agent_manager is None:
            from ._sub_agent_tasks import SubAgentManager, default_store  # noqa: PLC0415

            self._sub_agent_manager = SubAgentManager(default_store())
        return self._sub_agent_manager

    def _ensure_sub_agent_lifecycle_tools(self) -> None:
        """Register spawn/check/cancel once sub-agents are spawnable (#1407).

        Idempotent: skips names an existing tool already owns (same
        advertised-equals-callable posture as #636) and no-ops until at least
        one sub-agent target is registered.
        """
        manager = self._sub_agent_task_manager()
        if not manager.targets:
            return
        from ._sub_agent_tasks import make_sub_agent_tools  # noqa: PLC0415

        for fn in make_sub_agent_tools(manager):
            if any(existing.__name__ == fn.__name__ for existing in self._tool_fns):
                continue
            self._register_tool(fn)


class _FinishLoopBody(BaseModel):
    reason: str = "Task complete"


class LoopAgent(BaseAgent):
    """Runs a sub-agent repeatedly until it calls ``finish_loop()`` or ``max_iterations`` is reached."""

    FINISH_TOOL = "finish_loop"

    def __init__(self, agent: LlmAgent, max_iterations: int = 5, **settings: Unpack[CompositeSettings]) -> None:
        self._set_settings(settings)
        self._inner = agent
        self._max_iterations = max_iterations

    def collect_tools(self) -> list[AgentTool]:
        tools = self._inner.collect_tools()
        tools.append(AgentTool(
            name=self.FINISH_TOOL,
            description="Signal that the iterative task is complete and return the final result.",
            input_schema={
                "type": "object",
                "properties": {"reason": {"type": "string", "description": "Why the task is complete"}},
                "required": [],
            },
        ))
        return tools

    def get_tool_routers(self) -> list[APIRouter]:
        routers = self._inner.get_tool_routers()
        router = APIRouter()

        async def finish_loop_handler(request: Request, body: _FinishLoopBody) -> str:
            request.state.loop_done = True
            return body.reason

        finish_loop_handler.__name__ = self.FINISH_TOOL
        router.add_api_route(
            f"/tools/{self.FINISH_TOOL}",
            finish_loop_handler,
            methods=["POST"],
            operation_id=self.FINISH_TOOL,
            summary="Signal loop completion",
            response_model=None,
        )
        routers.append(router)
        return routers

    async def run(self, messages: list[Message], request: Request) -> str:
        # The LoopAgent compile already encodes finish_loop semantics and
        # max_iterations as conditional edges in the LangGraph; we just need
        # to compile + invoke. The outer Python loop is no longer needed.
        from ._compile_run import run_via_compile

        return await run_via_compile(
            self, messages, request, instructions=self._inner._instructions
        )

    async def stream(self, messages: list[Message], request: Request) -> AsyncGenerator[str, None]:
        from ._compile_run import stream_via_compile

        async for chunk in stream_via_compile(
            self, messages, request, instructions=self._inner._instructions
        ):
            yield chunk

    async def fetch_remote_tools(self) -> list[AgentTool]:
        return await self._inner.fetch_remote_tools()


# Internal continuation turn inserted between SequentialAgent steps so the
# conversation handed to the next step ends with a user message. Prefill-strict
# serving endpoints (e.g. Claude) reject a request whose conversation ends with
# an assistant message. Shared by SequentialAgent.run()/.stream() and the
# compiled-graph path (_compile._sequential_continuation) so the two stay aligned.
SEQUENTIAL_CONTINUATION = "Continue with the next step based on the results above."


def _has_typed_output(agent: BaseAgent) -> bool:
    """Whether a composition needs the compiled typed-state handoff."""
    from ._topology import _iter_child_agents

    if isinstance(agent, LlmAgent):
        return agent._output_schema is not None
    return any(_has_typed_output(child) for _, child in _iter_child_agents(agent))


def _has_step_policy(agent: BaseAgent) -> bool:
    """Whether invocation must preserve the compiled deadline/failure contract."""
    from ._topology import _iter_child_agents

    if isinstance(agent, LlmAgent):
        return agent._timeout_s is not None
    if isinstance(agent, SequentialAgent) and agent._on_failure == "escalate":
        return True
    return any(_has_step_policy(child) for _, child in _iter_child_agents(agent))


class SequentialAgent(BaseAgent):
    """Runs agents in order, each receiving the previous agent's output as context."""

    def __init__(
        self,
        agents: list[BaseAgent | dict[type[BaseModel], BaseAgent]],
        instructions: str = "",
        name: str | None = None,
        on_failure: Literal["raise", "escalate"] = "raise",
        session_keys: tuple[str, ...] = (),
        halt_statuses: tuple[str, ...] = (),
        **settings: Unpack[CompositeSettings],
    ) -> None:
        self._set_settings(settings)
        if not agents:
            raise ValueError("SequentialAgent requires at least one agent")
        steps = list(agents)
        resolve_contract_refs(steps)
        self._agents = resolve_contract_switches(steps)
        for i in range(len(self._agents) - 1):
            producer, consumer = self._agents[i], self._agents[i + 1]
            check_contract_edge(
                getattr(producer, "_name", None) or f"step_{i}", producer,
                getattr(consumer, "_name", None) or f"step_{i + 1}", consumer,
                check_keys=True,
            )
        self._instructions = instructions
        self._name = name
        if on_failure not in {"raise", "escalate"}:
            raise ValueError("on_failure must be 'raise' or 'escalate'")
        self._on_failure = on_failure
        # Allow-listed state persisted across turns of a durable session (composite-session-keys.md).
        if any(not k or ":" in k for k in session_keys) or len(set(session_keys)) != len(session_keys):
            raise ValueError("session_keys must be distinct unprefixed state keys (no user:/app: scope)")
        self._session_keys = tuple(session_keys)
        if any(not s for s in halt_statuses):
            raise ValueError("halt_statuses must be non-empty status values")
        self._halt_statuses = frozenset(halt_statuses)

    def _prepend_instructions(self, messages: list[Message]) -> list[Message]:
        if not self._instructions:
            return list(messages)
        return [Message(role="system", content=self._instructions), *messages]

    async def run(self, messages: list[Message], request: Request) -> str:
        if _has_typed_output(self) or _has_step_policy(self):
            from ._compile_run import run_via_compile

            return await run_via_compile(self, messages, request)
        context = self._prepend_instructions(messages)
        result = ""
        for i, sub in enumerate(self._agents):
            if i > 0:
                # Append previous result and a continuation prompt so the
                # conversation ends with a user message (required by some models)
                context.append(Message(role="assistant", content=result))
                context.append(Message(role="user", content=SEQUENTIAL_CONTINUATION))
            result = await sub.run(context, request)
        return result

    async def stream(self, messages: list[Message], request: Request) -> AsyncGenerator[str, None]:
        """Stream all steps — emit each step's output as it completes.

        This keeps the SSE connection alive during long pipelines (6+ steps)
        by yielding text between steps instead of waiting for everything to
        finish before streaming the last step.
        """
        if _has_typed_output(self) or _has_step_policy(self):
            from ._compile_run import stream_via_compile

            async for chunk in stream_via_compile(self, messages, request):
                yield chunk
            return
        context = self._prepend_instructions(messages)
        total = len(self._agents)
        result = ""
        for i, sub in enumerate(self._agents):
            step_num = i + 1
            if i > 0:
                context.append(Message(role="assistant", content=result))
                context.append(Message(role="user", content=SEQUENTIAL_CONTINUATION))

            # Emit step header so the user sees progress
            yield f"\n\n---\n**Step {step_num}/{total}**\n\n"

            # Stream this step if it supports streaming, otherwise run and yield
            if hasattr(sub, 'stream') and sub is self._agents[-1]:
                # Only truly stream the last step (token-by-token)
                result = ""
                async for chunk in sub.stream(context, request):
                    result += chunk
                    yield chunk
            else:
                result = await sub.run(context, request)
                yield result

    def get_tool_routers(self) -> list[APIRouter]:
        routers: list[APIRouter] = []
        for sub in self._agents:
            routers.extend(sub.get_tool_routers())
        return routers

    def collect_tools(self) -> list[AgentTool]:
        tools: list[AgentTool] = []
        for sub in self._agents:
            tools.extend(sub.collect_tools())
        return tools

    async def fetch_remote_tools(self) -> list[AgentTool]:
        tools: list[AgentTool] = []
        for sub in self._agents:
            tools.extend(await sub.fetch_remote_tools())
        return tools


class ParallelAgent(BaseAgent):
    """Runs all agents concurrently with the same input and merges their responses."""

    def __init__(self, agents: list[BaseAgent], instructions: str = "", **settings: Unpack[CompositeSettings]) -> None:
        self._set_settings(settings)
        if not agents:
            raise ValueError("ParallelAgent requires at least one agent")
        self._agents = agents
        self._instructions = instructions

    def _prepend_instructions(self, messages: list[Message]) -> list[Message]:
        if not self._instructions:
            return list(messages)
        return [Message(role="system", content=self._instructions), *messages]

    async def run(self, messages: list[Message], request: Request) -> str:
        import asyncio

        if _has_typed_output(self):
            raise ValueError("output_schema is not supported on ParallelAgent branches")
        if _has_step_policy(self):
            raise ValueError("Step timeouts and escalation are not supported on ParallelAgent branches")
        context = self._prepend_instructions(messages)
        results = await asyncio.gather(*[sub.run(context, request) for sub in self._agents])
        return "\n\n".join(str(r) for r in results)

    async def stream(self, messages: list[Message], request: Request) -> AsyncGenerator[str, None]:
        yield await self.run(messages, request)

    def get_tool_routers(self) -> list[APIRouter]:
        routers: list[APIRouter] = []
        for sub in self._agents:
            routers.extend(sub.get_tool_routers())
        return routers

    def collect_tools(self) -> list[AgentTool]:
        tools: list[AgentTool] = []
        for sub in self._agents:
            tools.extend(sub.collect_tools())
        return tools

    async def fetch_remote_tools(self) -> list[AgentTool]:
        tools: list[AgentTool] = []
        for sub in self._agents:
            tools.extend(await sub.fetch_remote_tools())
        return tools


class _TransferBody(BaseModel):
    context: str = ""


def routing_description(raw: str | None, fallback: str) -> str:
    """Return a non-empty description for an LLM-visible routing tool (#635).

    A blank description gives the routing LLM a tool with no stated purpose,
    which is worse than generic text. Blank (or whitespace-only) falls back.
    """
    text = raw.strip() if isinstance(raw, str) else ""
    return text or fallback


def _normalize_router_agents(
    agents: list[tuple[str, str, "BaseAgent"]] | list["BaseAgent"],
) -> list[tuple[str, str, "BaseAgent"]]:
    """Normalize either form to ``[(name, description, agent), ...]``."""
    if not agents:
        raise ValueError("RouterAgent requires at least one agent")
    if isinstance(agents[0], tuple):
        # Explicit triples still go through description normalization — an
        # empty string here reached the transfer-tool schema verbatim (#635).
        return [
            (name, routing_description(desc, f"Routes to the {name} agent."), sub)
            for name, desc, sub in agents  # type: ignore[misc]
        ]
    routes: list[tuple[str, "BaseAgent", "BaseAgent"]] = []
    for agent in agents:
        name = getattr(agent, "_name", None)
        if not name:
            raise ValueError(
                "RouterAgent: each agent must have name= set when passed as a list. "
                f"Got {agent!r} with no name."
            )
        desc = routing_description(
            getattr(agent, "_description", None), f"Routes to the {name} agent."
        )
        routes.append((name, desc, agent))  # type: ignore[arg-type]
    return routes  # type: ignore[return-value]


class RouterAgent(BaseAgent):
    """Routes to one of several sub-agents based on a single LLM routing call.

    Accepts either an explicit ``(name, description, agent)`` triple list, or a
    plain ``list[BaseAgent]`` where each agent supplies its own ``name`` and
    ``description``::

        billing = Agent(
            name="billing",
            description="Handles billing questions and invoice disputes.",
            tools=[lookup_invoice],
        )
        support = Agent(
            name="support",
            description="Answers product and technical support questions.",
            tools=[search_docs],
        )

        router = RouterAgent(agents=[billing, support])
    """

    def __init__(
        self,
        agents: list[tuple[str, str, BaseAgent]] | list[BaseAgent],
        instructions: str = "",
        **settings: Unpack[CompositeSettings],
    ) -> None:
        self._set_settings(settings)
        self._routes = _normalize_router_agents(agents)
        self._instructions = instructions

    def _transfer_tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {
                "type": "function",
                "function": {
                    "name": f"transfer_to_{name}",
                    "description": description,
                    "parameters": {"type": "object", "properties": {}},
                },
            }
            for name, description, _ in self._routes
        ]

    async def _select_route(self, messages: list[Message], request: Request) -> str | None:
        """One Unity Gateway chat call to pick a route. Returns agent name or None (fallback)."""
        from databricks.sdk import WorkspaceClient
        from httpx import AsyncClient

        from ._llm import AI_GATEWAY_CHAT_PATH, ai_gateway_chat_model

        ctx: AgentContext = request.app.state.agent_context
        ws: WorkspaceClient = request.app.state.workspace_client

        auth_headers = ws.config.authenticate()
        endpoint_url = f"{ws.config.host.rstrip('/')}{AI_GATEWAY_CHAT_PATH}"
        model = ai_gateway_chat_model(ctx.config.model)

        system_content = " ".join(filter(None, [
            self._instructions,
            "Based on the user's request, select the most appropriate agent by calling the transfer function.",
        ]))
        payload_messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_content},
            *[{"role": m.role, "content": m.content} for m in messages],
        ]

        async with AsyncClient() as client:
            try:
                response = await client.post(
                    endpoint_url,
                    json={
                        "model": model,
                        "messages": payload_messages,
                        "tools": self._transfer_tool_schemas(),
                    },
                    headers=auth_headers,
                    timeout=30.0,
                )
                response.raise_for_status()
                data = response.json()
            except Exception as exc:
                logger.warning(f"RouterAgent routing call failed ({exc}) — falling back to first agent")
                return None

        tool_calls = data["choices"][0]["message"].get("tool_calls", [])
        if not tool_calls:
            return None

        tool_name: str = tool_calls[0]["function"]["name"]
        for name, _, _ in self._routes:
            if tool_name == f"transfer_to_{name}":
                logger.info(f"RouterAgent → {name}")
                return name
        return None

    async def run(self, messages: list[Message], request: Request) -> str:
        # The compile path encodes the routing decision as a graph node with
        # conditional edges — no manual HTTP call needed. ``_select_route``
        # stays around for callers that want the routing decision in isolation.
        from ._compile_run import run_via_compile

        return await run_via_compile(
            self, messages, request, instructions=self._instructions
        )

    async def stream(self, messages: list[Message], request: Request) -> AsyncGenerator[str, None]:
        from ._compile_run import stream_via_compile

        async for chunk in stream_via_compile(
            self, messages, request, instructions=self._instructions
        ):
            yield chunk

    def collect_tools(self) -> list[AgentTool]:
        tools: list[AgentTool] = []
        for _, _, agent in self._routes:
            tools.extend(agent.collect_tools())
        return tools

    def get_tool_routers(self) -> list[APIRouter]:
        routers: list[APIRouter] = []
        for _, _, agent in self._routes:
            routers.extend(agent.get_tool_routers())
        return routers

    async def fetch_remote_tools(self) -> list[AgentTool]:
        tools: list[AgentTool] = []
        for _, _, agent in self._routes:
            tools.extend(await agent.fetch_remote_tools())
        return tools


def _normalize_handoff_agents(
    agents: dict[str, "LlmAgent"] | list["LlmAgent"],
) -> dict[str, "LlmAgent"]:
    """Normalize either form to ``{name: agent}``."""
    if isinstance(agents, dict):
        return agents
    result: dict[str, "LlmAgent"] = {}
    for agent in agents:
        name = getattr(agent, "_name", None)
        if not name:
            raise ValueError(
                "HandoffAgent: each agent must have name= set when passed as a list. "
                f"Got {agent!r} with no name."
            )
        result[name] = agent
    return result


def handoff_transfer_description(sub: Any, name: str) -> str:
    """Describe a ``transfer_to_<name>`` tool for the routing LLM.

    Shared by the in-process ``HandoffAgent`` path and the compiled graph so
    the served agent routes on the same information as the local one (#634).
    """
    description = (getattr(sub, "_description", None) or "").strip()
    return description or f"Hand off to the {name} agent."


class HandoffAgent(BaseAgent):
    """Multi-agent system where each agent can hand off control to another mid-conversation.

    Accepts either a ``{name: agent}`` dict or a plain ``list[LlmAgent]``
    where each agent supplies its own ``name``::

        triage = Agent(name="triage", description="Classifies incoming requests.", tools=[...])
        billing = Agent(name="billing", description="Handles billing questions.", tools=[...])
        support = Agent(name="support", description="Answers product questions.", tools=[...])

        agent = HandoffAgent(agents=[triage, billing, support], start="triage")
    """

    TRANSFER_PREFIX = "transfer_to_"

    def __init__(
        self,
        agents: dict[str, LlmAgent] | list[LlmAgent],
        start: str | None = None,
        max_handoffs: int = 5,
        transfer_ends_turn: bool = True,
        handoffs: dict[str, list[str]] | None = None,
        route: Callable[[list[Any], Any], str | None] | None = None,
        **settings: Unpack[CompositeSettings],
    ) -> None:
        self._set_settings(settings)
        agents_dict = _normalize_handoff_agents(agents)
        resolve_contract_refs(list(agents_dict.values()))
        if start is None:
            start = next(iter(agents_dict))
        if start not in agents_dict:
            raise ValueError(f"HandoffAgent start='{start}' not found in agents dict")
        self._agents = agents_dict
        self._start = start
        self._max_handoffs = max_handoffs
        # transfer_ends_turn=True builds the compiled transfer_to_* tools with
        # return_direct so a member's loop stops right after it transfers
        # (#1449); False keeps the legacy plain-tool-call behavior.
        self._transfer_ends_turn = transfer_ends_turn
        # Per-member transfer allowlist (#1452): None lets every member
        # transfer to every other member; a dict restricts each member to its
        # listed targets (a member missing from the dict gets none).
        if handoffs is None:
            self._handoffs: dict[str, frozenset[str]] | None = None
        else:
            for source_name, targets in handoffs.items():
                if source_name not in agents_dict:
                    raise ValueError(
                        f"HandoffAgent handoffs key '{source_name}' is not a member of the agents dict"
                    )
                for target_name in targets:
                    if target_name not in agents_dict:
                        raise ValueError(
                            f"HandoffAgent handoffs['{source_name}'] target '{target_name}' "
                            "is not a member of the agents dict"
                        )
                    if target_name == source_name:
                        raise ValueError(
                            f"HandoffAgent handoffs['{source_name}'] cannot include the member itself"
                        )
            self._handoffs = {name: frozenset(handoffs.get(name, ())) for name in agents_dict}
        # Direct-routing hook (#1452): picks the first member of a turn without
        # a model call; None (or an unknown name) starts at `start`.
        self._route = route
        # Member contracts are checked along the transfers that can happen:
        # every edge without an allowlist, allowed edges only with one.
        for source_name, source in agents_dict.items():
            for target_name, target in agents_dict.items():
                if source_name != target_name and (
                    self._handoffs is None or target_name in self._handoffs[source_name]
                ):
                    check_contract_edge(source_name, source, target_name, target, check_keys=False)

    def _transfer_tools_for(self, current_name: str) -> list[AgentTool]:
        allowed = None if self._handoffs is None else self._handoffs[current_name]
        return [
            AgentTool(
                name=f"{self.TRANSFER_PREFIX}{name}",
                description=handoff_transfer_description(sub, name),
                input_schema={
                    "type": "object",
                    "properties": {
                        "context": {
                            "type": "string",
                            "description": "Brief context for the next agent about what has been done so far.",
                        }
                    },
                    "required": [],
                },
            )
            for name, sub in self._agents.items()
            if name != current_name and (allowed is None or name in allowed)
        ]

    def get_tool_routers(self) -> list[APIRouter]:
        routers: list[APIRouter] = []
        for agent in self._agents.values():
            routers.extend(agent.get_tool_routers())

        router = APIRouter()
        for name in self._agents:
            target_name = name

            async def transfer_handler(request: Request, body: _TransferBody, _name: str = target_name) -> str:
                request.state.handoff_to = _name
                return f"Transferring to {_name}"

            transfer_handler.__name__ = f"{self.TRANSFER_PREFIX}{name}"
            router.add_api_route(
                f"/tools/{self.TRANSFER_PREFIX}{name}",
                transfer_handler,
                methods=["POST"],
                operation_id=f"{self.TRANSFER_PREFIX}{name}",
                summary=f"Hand off to {name}",
                response_model=None,
            )
        routers.append(router)
        return routers

    def collect_tools(self) -> list[AgentTool]:
        tools: list[AgentTool] = []
        for agent in self._agents.values():
            tools.extend(agent.collect_tools())
        return tools

    async def run(self, messages: list[Message], request: Request) -> str:
        # The HandoffAgent compile encodes the transfer-tool routing as
        # conditional edges from a shared __check__ node, with ``max_handoffs``
        # enforced via a state counter. The whole outer Python loop is now
        # the LangGraph itself.
        from ._compile_run import run_via_compile

        return await run_via_compile(self, messages, request)

    async def stream(self, messages: list[Message], request: Request) -> AsyncGenerator[str, None]:
        from ._compile_run import stream_via_compile

        async for chunk in stream_via_compile(self, messages, request):
            yield chunk

    async def fetch_remote_tools(self) -> list[AgentTool]:
        tools: list[AgentTool] = []
        for agent in self._agents.values():
            tools.extend(await agent.fetch_remote_tools())
        return tools


class KeywordRouter(BaseAgent):
    """Routes to one of several branches by substring match — zero LLM cost.

    Use when the route is determined by keywords in the user's latest message
    (e.g. "investigate" → investigation pipeline; everything else → general
    fallback). Pairs cheaply with branches that are themselves expensive
    (multi-step pipelines, LLM-heavy specialists) — the routing decision
    avoids the round trip ``RouterAgent`` would pay an LLM for.

    For semantic routing where the model should pick the branch, use
    :class:`RouterAgent` instead.

    Example::

        investigation_pipeline = SequentialAgent(agents=[step1, step2, step3])
        general_agent = Agent(instructions="...", tools=[...])

        agent = KeywordRouter(
            branches=[
                ("investigation", investigation_pipeline,
                 ["missing", "investigate", "root cause", "why is",
                  "failed", "stale", "data gap"]),
            ],
            default=general_agent,
        )
    """

    DEFAULT_LABEL = "__default__"

    def __init__(
        self,
        branches: list[tuple[str, BaseAgent, list[str]]],
        default: BaseAgent,
        **settings: Unpack[CompositeSettings],
    ) -> None:
        self._set_settings(settings)
        if not branches:
            raise ValueError("KeywordRouter requires at least one branch")
        seen: set[str] = set()
        for name, _, _ in branches:
            if not name or name == self.DEFAULT_LABEL:
                raise ValueError(
                    f"Invalid branch name {name!r} (empty or reserved)"
                )
            if name in seen:
                raise ValueError(f"Duplicate branch name: {name!r}")
            seen.add(name)
        self._branches = branches
        self._default = default

    def match(self, text: str) -> str | None:
        """Return the branch name whose keywords appear in ``text``, else ``None``.

        Case-insensitive substring match. First branch with a hit wins, so
        list more specific branches first when keywords overlap.
        """
        lowered = text.lower()
        for name, _, keywords in self._branches:
            if any(kw.lower() in lowered for kw in keywords):
                return name
        return None

    def _select_agent(self, messages: list[Message]) -> BaseAgent:
        text = next(
            (m.content for m in reversed(messages) if m.role == "user"),
            "",
        )
        name = self.match(text)
        if name is None:
            return self._default
        for branch_name, agent, _ in self._branches:
            if branch_name == name:
                return agent
        return self._default

    async def run(self, messages: list[Message], request: Request) -> str:
        from ._compile_run import run_via_compile

        return await run_via_compile(self, messages, request, instructions="")

    async def stream(
        self, messages: list[Message], request: Request
    ) -> AsyncGenerator[str, None]:
        from ._compile_run import stream_via_compile

        async for chunk in stream_via_compile(
            self, messages, request, instructions=""
        ):
            yield chunk

    def collect_tools(self) -> list[AgentTool]:
        tools: list[AgentTool] = []
        for _, agent, _ in self._branches:
            tools.extend(agent.collect_tools())
        tools.extend(self._default.collect_tools())
        return tools

    def get_tool_routers(self) -> list[APIRouter]:
        routers: list[APIRouter] = []
        for _, agent, _ in self._branches:
            routers.extend(agent.get_tool_routers())
        routers.extend(self._default.get_tool_routers())
        return routers

    async def fetch_remote_tools(self) -> list[AgentTool]:
        tools: list[AgentTool] = []
        for _, agent, _ in self._branches:
            tools.extend(await agent.fetch_remote_tools())
        tools.extend(await self._default.fetch_remote_tools())
        return tools


class GraphAgent(BaseAgent):
    """Host a hand-written LangGraph graph, with apx governing its tools (#1037).

    ``build(tools, checkpointer)`` is your existing graph factory. apx calls it at compile
    time with ``tools`` already wrapped the way an ``LlmAgent``'s are (injected
    ``Dependencies``, request identity) and the run's checkpointer. ``before_tool`` /
    ``after_tool`` fire for every tool call inside your graph.

    Declare a third ``model`` parameter, ``build(tools, checkpointer, model)``, to receive the
    agent's configured chat model (``APX_MODEL``), built the way an ``LlmAgent``'s is; bind
    ``tools`` onto it with ``model.bind_tools(tools)``. Without it, the graph owns its model.

    The graph keeps its own state shape (it must have a ``messages`` channel). Typed caller
    input is validated against ``input_schema`` and ``input(data)`` maps it onto the graph's
    own keys; ``output(state)`` maps the final state to the response's ``output``.

    A graph with a ``context_schema`` gets its LangGraph runtime context from ``context()``, called
    once per turn (e.g. ``context=Context``). Take caller identity from tool ``Dependencies``, not
    from the request body.

    Compile refuses a graph whose tool nodes (including nested subgraphs) bind a tool that
    isn't one of the governed objects ``build`` received; name a deliberate exception in
    ``ungoverned=[...]``. A node that calls a raw function directly can't be detected.

    ``session_budget={"tokens": N, "usd": D}`` caps a session's cumulative spend, as on
    ``LlmAgent``; apx keeps the running total in the graph's ``state: dict`` channel, which the
    graph must then declare.

    Example::

        def build(tools, checkpointer):
            return build_rca_graph(tools=tools, checkpointer=checkpointer)

        agent = GraphAgent(
            build=build, tools=[query_kpis, write_findings], name="rca",
            input_schema=RcaInput, input=lambda data: {"tenant": data["tenant"]},
            output=lambda state: {"anomalies": state["anomalies"]},
        )
    """

    # Typed input is admitted into this domain slot, then mapped onto the graph's own keys.
    INPUT_KEY = "graph_input"

    def __init__(
        self,
        build: Callable[..., Any],
        tools: list[_ToolFn] | None = None,
        *,
        name: str | None = None,
        input_schema: type[BaseModel] | None = None,
        input: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        output: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        context: Callable[[], Any] | None = None,
        ungoverned: list[str] | None = None,
        session_budget: dict[str, int | float] | None = None,
        before_tool: BeforeToolHook | None = None,
        after_tool: AfterToolHook | None = None,
        **settings: Unpack[CompositeSettings],
    ) -> None:
        if not callable(build):
            raise TypeError("GraphAgent build must be callable: build(tools, checkpointer[, model]) -> compiled graph")
        if (input is None) != (input_schema is None):
            raise ValueError("input= requires input_schema (and input_schema requires input=)")
        if input is not None and not callable(input):
            raise TypeError("input= must be callable: input(data) -> graph state keys")
        if output is not None and not callable(output):
            raise TypeError("output= must be callable: output(state) -> response output")
        if context is not None and not callable(context):
            raise TypeError("context= must be callable: context() -> the graph's runtime context")
        if ungoverned is not None and (not isinstance(ungoverned, list)
                                       or not all(isinstance(n, str) and n for n in ungoverned)):
            raise TypeError("ungoverned= must be a list of tool names")
        from ._native_input import validate_input_declaration

        input_key = None if input_schema is None else self.INPUT_KEY
        validate_input_declaration(input_schema, input_key)
        self._set_settings(settings)
        self._build = build
        self._tool_fns = [] if tools is None else list(tools)
        self._analyzed = _analyze_tools(self._tool_fns)
        self._name = name
        self._input_schema = input_schema
        self._input_key = input_key
        self._input_map = input
        self._output_map = output
        self._context = context
        self._ungoverned = frozenset(ungoverned or ())
        self._session_budget = _validated_session_budget(session_budget)
        self._before_tool = before_tool
        self._after_tool = after_tool

    async def run(self, messages: list[Message], request: Request) -> str:
        from ._compile_run import run_via_compile

        return await run_via_compile(self, messages, request, instructions="")

    async def stream(
        self, messages: list[Message], request: Request
    ) -> AsyncGenerator[str, None]:
        from ._compile_run import stream_via_compile

        async for chunk in stream_via_compile(self, messages, request, instructions=""):
            yield chunk

    def collect_tools(self) -> list[AgentTool]:
        return _tool_descriptors(self._analyzed)

    def get_tool_routers(self) -> list[APIRouter]:
        return [_tool_router(self._analyzed)]
