"""Wrap an apx-agent BaseAgent as an MLflow ``ChatAgent``.

The ``ChatAgent`` interface is the supported Mosaic AI agent contract: agents
that subclass it can be logged via ``mlflow.pyfunc.log_model`` and evaluated
with Agent Evaluation.
The Review App and AI Playground both speak this protocol.

Public surface in this module:

  * ``chat_agent_for(agent, *, model)`` / ``compile_to_chat_agent(agent, *, model)``
    — return a lazy MLflow ChatAgent wrapping the apx-agent tree. The two
    names are interchangeable; ``compile_to_chat_agent`` is the canonical name
    matching the DSL story (apx-agent compiles to a ChatAgent).

User-scoped OBO auth is preserved by passing the OBO token through
``custom_inputs={"user_token": "<token>"}``; the caller (a Databricks App's
route, typically) is responsible for forwarding the ``X-Forwarded-Access-Token``
header.

Hosting decision matrix:

  Databricks Apps host (recommended for user-scope):
      Read X-Forwarded-Access-Token in your FastAPI route, then either:
        (a) call ``compile_to_langgraph(agent, ws=user_ws, ...)`` directly
            (simpler, no MLflow overhead at runtime), or
        (b) instantiate ``ApxChatAgent`` and call ``predict(messages,
            custom_inputs={"user_token": token})`` (uniform interface, useful
            if the same app also wants the agent loggable to MLflow).

Requires the ``eval`` extra (mlflow)::

    pip install 'apx-agent[eval]'
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Generator, cast

from ._a2a_models import output_data_parts, with_input_data_parts
from ._agents import BaseAgent
from ._budget import accrue_turn, cap_for, enforce_after_turn, enforce_before_turn, usd_cap_for
from ._audit import (
    AuditAttrs,
    set_audit_attrs,
    user_hash,
)
from ._compaction import SUMMARY_PREFIX, maybe_compact_history
from ._compile import _build_chat_databricks, compile_to_langgraph
from ._request_context import extract_request_context
from ._conversation import (
    CompactionData,
    ConversationItem,
    ConversationStore,
    FunctionCallData,
    FunctionCallOutputData,
    MessageData,
    NewConversationItem,
    drop_orphaned_tool_outputs,
    synthesize_conversation_title,
)
from ._mlflow_tracing import safe_span, set_span_outputs
from ._stream import (
    is_completion_echo,
    is_control_flow_message,
    note_namespace,
    streams_live,
    turn_event,
)

if TYPE_CHECKING:
    from mlflow.types.agent import (
        ChatAgentChunk,
        ChatAgentMessage,
        ChatAgentResponse,
        ChatContext,
    )

logger = logging.getLogger(__name__)

# ── ConversationStore ↔ ChatAgentMessage conversion ──────────────────────────


def _chat_msg_to_new_items(
    msg: "ChatAgentMessage",
    model: str,
    response_id: str,
) -> list[NewConversationItem]:
    """Convert a single ChatAgentMessage to one or more NewConversationItem objects.

    Tool-call assistant messages expand to N ``function_call`` items sharing the
    same ``response_id``; plain text messages become a single ``message`` item;
    tool result messages (role ``"tool"``) become ``function_call_output`` items.

    :param msg: The MLflow ChatAgentMessage to convert.
    :param model: The model/endpoint name, e.g. ``"databricks-claude-sonnet-4-6"``.
        Required for assistant-role items.
    :param response_id: Logical turn ID linking input and output items,
        e.g. ``"turn_abc123"``.
    :returns: A list of :class:`NewConversationItem` objects (may be empty for
        unsupported roles).
    """
    if msg.role == "tool":
        return [NewConversationItem(
            type="function_call_output",
            response_id=response_id,
            data=FunctionCallOutputData(
                call_id=msg.tool_call_id or "",  # str field; ChatAgentMessage.tool_call_id is Optional
                output=msg.content or "",        # str field; ChatAgentMessage.content is Optional
            ),
        )]

    if msg.role == "assistant" and msg.tool_calls:
        items: list[NewConversationItem] = []
        # An assistant turn can carry prose alongside its tool calls; persist the
        # text as its own message item too (the Responses path already does),
        # else it's dropped from the stored transcript and from replay (#493).
        if msg.content:
            items.append(NewConversationItem(
                type="message",
                response_id=response_id,
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": msg.content}],
                    agent=model,
                ),
            ))
        for tc in msg.tool_calls:
            tc_d = tc.model_dump() if hasattr(tc, "model_dump") else tc
            if not isinstance(tc_d, dict):
                continue
            fn = tc_d.get("function") or {}
            if not isinstance(fn, dict):
                fn = {}
            items.append(NewConversationItem(
                type="function_call",
                response_id=response_id,
                data=FunctionCallData(
                    agent=model,
                    name=fn.get("name") or "",        # str field; tool_call dicts may omit name
                    arguments=fn.get("arguments") or "{}",  # str field; default to empty JSON obj
                    call_id=tc_d.get("id") or "",     # str field; tool_call dicts may omit id
                ),
            ))
        return items

    if msg.role not in ("user", "assistant"):
        logger.warning(
            "Skipping conversation item with unsupported role %r (only 'user', "
            "'assistant', 'tool' are stored)", msg.role
        )
        return []

    content_type = "output_text" if msg.role == "assistant" else "input_text"
    return [NewConversationItem(
        type="message",
        response_id=response_id,
        data=MessageData(
            role=msg.role,  # type: ignore[arg-type]
            content=[{"type": content_type, "text": msg.content or ""}],  # str field
            agent=model if msg.role == "assistant" else None,
        ),
    )]


def _conv_items_to_chat_msgs(items: list[ConversationItem]) -> list["ChatAgentMessage"]:
    """Convert a list of ConversationItems to ChatAgentMessage objects for history replay.

    Consecutive ``function_call`` items sharing the same ``response_id`` are
    coalesced into a single assistant ChatAgentMessage with ``tool_calls`` set,
    matching the format the LangGraph chat loop expects.

    :param items: Ascending-ordered ConversationItems from the store.
    :returns: A list of :class:`ChatAgentMessage` objects suitable for prepending
        to the current turn's messages.
    """
    from mlflow.types.agent import ChatAgentMessage

    # Drop any tool result whose function_call was never stored (e.g. an approval
    # turn's tool-call lived only in a since-gone checkpointer) — replaying an
    # orphaned tool message makes the LLM reject the whole request.
    items = drop_orphaned_tool_outputs(items)

    result: list[ChatAgentMessage] = []
    i = 0
    while i < len(items):
        item = items[i]
        if item.type == "message":
            data: MessageData = item.data  # type: ignore[assignment]
            text = "".join(
                b.get("text", "") for b in data.content
                if isinstance(b, dict) and "text" in b
            )
            result.append(ChatAgentMessage(role=data.role, content=text, id=item.id))
            i += 1
        elif item.type == "function_call":
            # Coalesce consecutive function_call items with the same response_id
            # into one assistant message so the LLM sees paired tool_call/tool_result.
            current_rid = item.response_id
            tool_calls: list[dict[str, Any]] = []
            while (
                i < len(items)
                and items[i].type == "function_call"
                and items[i].response_id == current_rid
            ):
                fc: FunctionCallData = items[i].data  # type: ignore[assignment]
                tool_calls.append({
                    "id": fc.call_id,
                    "type": "function",
                    "function": {"name": fc.name, "arguments": fc.arguments},
                })
                i += 1
            result.append(ChatAgentMessage(
                role="assistant",
                content="",
                id=items[i - 1].id,
                tool_calls=cast("Any", tool_calls) if tool_calls else None,
            ))
        elif item.type == "function_call_output":
            fco: FunctionCallOutputData = item.data  # type: ignore[assignment]
            result.append(ChatAgentMessage(
                role="tool",
                content=fco.output,
                id=item.id,
                # mlflow requires a name on tool messages; the item doesn't
                # carry one — same fallback as _from_langchain_message.
                name="tool",
                tool_call_id=fco.call_id,
            ))
            i += 1
        elif item.type == "compaction":
            # Replay the summary in place of the items it covers (the covered
            # items were already dropped by collapse_compaction upstream).
            compaction: CompactionData = item.data  # type: ignore[assignment]
            result.append(ChatAgentMessage(
                role="system",
                content=f"{SUMMARY_PREFIX}\n{compaction.summary}",
                id=item.id,
            ))
            i += 1
        else:
            i += 1  # skip reasoning, native_tool
    return result


@dataclass(frozen=True)
class _WsAndHeaders:
    user_ws: Any | None
    service_ws: Any
    headers: Any


@dataclass(frozen=True)
class _ChatConvLoad:
    """Loaded or created conversation with its history as ChatAgentMessages.

    :param conversation_id: The conversation key from ``custom_inputs``,
        e.g. ``"session-abc123"``.
    :param messages: History messages already persisted for this conversation,
        converted to ``ChatAgentMessage`` format. Empty list for a new conversation.
    :param is_new: ``True`` when the conversation row was just created (first
        turn). Used to gate title synthesis so we only set it once.
    """

    conversation_id: str
    messages: list[Any]  # list[ChatAgentMessage]; Any avoids mlflow import at class-def time
    is_new: bool = False


# ---------------------------------------------------------------------------
# Auth resolution — closure-based, identical scheme to _defaults._make_workspace_client
# ---------------------------------------------------------------------------


def _resolve_ws_and_headers(
    custom_inputs: dict[str, Any] | None,
) -> _WsAndHeaders:
    """Resolve distinct user/service clients and request identity headers.

    User credentials and headers come from one :func:`extract_obo_headers`
    call. The service client always uses the ambient App/default auth chain.

    Returns:
        Separate user and service clients plus ``headers``. Headers are a
        :class:`DatabricksAppsHeaders` instance when ``custom_inputs`` carries
        a ``user_id``, else ``None``.
        Keeping ``headers=None`` when there is no identity preserves the
        existing null-principal behaviour for requests without a user context.
    """
    from pydantic import SecretStr

    from ._defaults import DatabricksAppsHeaders, _make_workspace_client
    from ._obo import _in_databricks_app, extract_obo_headers

    # Model Serving has no HTTP-header source for identity — custom_inputs only.
    obo = extract_obo_headers(custom_inputs=custom_inputs)

    # Build the per-request WorkspaceClient (same logic as _resolve_ws_for_request).
    if obo.get("user_token"):
        user_ws = _make_workspace_client(
            token=obo["user_token"],
            host=obo.get("workspace_host"),
        )
    elif not _in_databricks_app():
        user_ws = _make_workspace_client()
    else:
        user_ws = None

    service_ws = _make_workspace_client()

    # Build headers when we have a user_token OR a user_id. The token is the
    # load-bearing field — it's what A2A forwarding passes downstream — so a
    # request that carries a token but no user_id (a valid Model Serving shape,
    # where the token IS the identity) must still produce headers, else the
    # sub-agent hop launders the caller's privilege away. We still skip building
    # an all-None DatabricksAppsHeaders when neither is present, to preserve the
    # null-principal semantics tools rely on via ``if ctx.headers``.
    headers: Any = None
    token_raw = obo.get("user_token")
    if token_raw or obo.get("user_id"):
        headers = DatabricksAppsHeaders(
            host=obo.get("workspace_host"),
            user_name=None,
            user_id=obo.get("user_id"),
            user_email=obo.get("user_email"),
            request_id=None,
            token=SecretStr(token_raw) if token_raw else None,
        )

    return _WsAndHeaders(
        user_ws=user_ws,
        service_ws=service_ws,
        headers=headers,
    )


@dataclass(frozen=True)
class _ChatTurnScope:
    custom_inputs: dict[str, Any] | None
    tenant_id: str | None


def _scoped_chat_inputs(
    agent: BaseAgent, custom_inputs: dict[str, Any] | None
) -> _ChatTurnScope:
    """Resolve the turn's tenant (tenant mode) and namespace its session key.

    #491: the client ``session_id`` is namespaced by the OBO principal so the
    checkpoint thread and conversation key cannot collide across users. In
    tenant mode the tenant, read only from trusted route headers and
    ``custom_inputs`` (never the model), is folded in too; an unresolved
    tenant raises :class:`~apx_agent.TenantRefusedError` before anything runs.
    ``query_identity=`` folds in only a claim the request actually names.
    """
    from ._obo import extract_obo_headers, scope_session_key
    from ._tenant_sql import tenant_sql_for

    cfg = tenant_sql_for(agent)
    tenant_id = None
    if cfg is not None:
        if getattr(agent, "query_identity", None) is not None:
            from ._tenant_sql import chat_optional_tenant_id

            # query_identity= (#1448): no claim named → the OBO user or the
            # app service principal runs; a claim still needs a trusted caller.
            tenant_id = chat_optional_tenant_id(cfg, custom_inputs)
        else:
            from ._tenant_sql import chat_tenant_id

            tenant_id = chat_tenant_id(cfg, custom_inputs)
    principal = extract_obo_headers(custom_inputs=custom_inputs).get("user_id") if custom_inputs else None
    return _ChatTurnScope(scope_session_key(custom_inputs, principal, tenant_id), tenant_id)


def _tenant_compile_kwargs(agent: BaseAgent, tenant_id: str | None, service_ws: Any) -> dict[str, Any]:
    """``compile_to_langgraph`` kwargs carrying the turn's tenant SQL session."""
    if tenant_id is None:
        return {}
    from ._tenant_sql import open_tenant_session, tenant_sql_for

    cfg = tenant_sql_for(agent)
    assert cfg is not None
    return {"tenant": open_tenant_session(cfg, tenant_id, host=service_ws.config.host)}


def _begin_steering(
    conv_id: str | None,
    custom_inputs: dict[str, Any] | None,
    tenant_id: str | None,
) -> Any | None:
    """Register the running turn's owner and return its steering drain (#1404).

    ``None`` when there is no conversation to steer. The owner is the same
    effective principal ``scope_session_key`` namespaces the conversation id
    with, so ``steer()`` accepts exactly the callers who can resume the
    conversation.
    """
    if conv_id is None:
        return None
    from ._obo import extract_obo_headers
    from ._steering import DEFAULT_REGISTRY, SteeringDrain

    principal = extract_obo_headers(custom_inputs=custom_inputs).get("user_id") if custom_inputs else None
    if tenant_id is not None:
        from ._tenant_sql import tenant_principal

        principal = tenant_principal(principal, tenant_id)
    DEFAULT_REGISTRY.begin_turn(conv_id, principal)
    return SteeringDrain(DEFAULT_REGISTRY, conv_id)


def _end_steering(conv_id: str | None) -> None:
    """Mark the turn finished; queued steering input survives for the next turn."""
    if conv_id is None:
        return
    from ._steering import DEFAULT_REGISTRY

    DEFAULT_REGISTRY.end_turn(conv_id)


# ---------------------------------------------------------------------------
# Message conversion: ChatAgentMessage ↔ langchain BaseMessage
# ---------------------------------------------------------------------------


def _coerce_tool_args(arguments: Any) -> dict[str, Any]:
    """Coerce a tool-call ``arguments`` value to the dict langchain requires.

    ``ChatAgentMessage`` tool calls carry ``arguments`` as a JSON string on the
    wire (and so does anything round-tripped through ``session.history``);
    langchain ``AIMessage.tool_calls[*].args`` validates as a dict and raises on
    a string. Parse JSON strings; fall back to an empty dict for unparseable or
    non-dict values rather than crashing the whole conversion.
    """
    import json

    if isinstance(arguments, dict):
        return arguments
    if isinstance(arguments, str) and arguments.strip():
        try:
            parsed = json.loads(arguments)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _to_langchain_messages(messages: list["ChatAgentMessage"]) -> list[Any]:
    """Convert MLflow ChatAgentMessage list to langchain BaseMessage list."""
    from langchain_core.messages import (
        AIMessage,
        HumanMessage,
        SystemMessage,
        ToolMessage,
    )

    out: list[Any] = []
    for m in messages:
        if m.role == "system":
            out.append(SystemMessage(content=m.content or ""))
        elif m.role == "user":
            out.append(HumanMessage(content=m.content or ""))
        elif m.role == "assistant":
            tool_calls = []
            for tc in m.tool_calls or []:
                # ``tc`` may be a pydantic ToolCall (m.tool_calls path) or a
                # plain dict (history-prepend path). Normalize to a dict so we
                # don't silently drop name/args/id — which would orphan the
                # following ToolMessage (Databricks-Claude rejects a tool_result
                # whose tool_call_id matches no AIMessage tool call).
                tc_d = tc.model_dump() if hasattr(tc, "model_dump") else tc
                if not isinstance(tc_d, dict):
                    tc_d = {}
                fn = tc_d.get("function", {})
                if not isinstance(fn, dict):
                    fn = {}
                tool_calls.append({
                    "name": fn.get("name", ""),
                    # langchain validates args as a dict and raises on a JSON
                    # string (the wire shape persisted to session history).
                    "args": _coerce_tool_args(fn.get("arguments", {})),
                    "id": tc_d.get("id", ""),
                })
            out.append(AIMessage(content=m.content or "", tool_calls=tool_calls))
        elif m.role == "tool":
            out.append(ToolMessage(content=m.content or "", tool_call_id=m.tool_call_id or ""))
        else:
            logger.warning("Unknown message role %r — coercing to HumanMessage", m.role)
            out.append(HumanMessage(content=m.content or ""))
    return out


def _from_langchain_message(msg: Any, idx: int) -> "ChatAgentMessage":
    """Convert a single langchain BaseMessage to a ChatAgentMessage."""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
    from mlflow.types.agent import ChatAgentMessage

    msg_id = getattr(msg, "id", None) or f"msg-{idx}"
    from ._executor import content_to_text

    content = content_to_text(msg.content)

    if isinstance(msg, AIMessage):
        import json
        tool_calls = []
        for tc in msg.tool_calls or []:
            # ChatAgentMessage requires `arguments` to be a JSON string;
            # langchain hands them back as a dict.
            args = tc.get("args", {})
            tool_calls.append({
                "id": tc.get("id", ""),
                "type": "function",
                "function": {
                    "name": tc.get("name", ""),
                    "arguments": args if isinstance(args, str) else json.dumps(args),
                },
            })
        return ChatAgentMessage(
            role="assistant",
            content=content,
            id=msg_id,
            tool_calls=tool_calls or None,
        )
    if isinstance(msg, ToolMessage):
        # ChatAgentMessage requires both name and tool_call_id for tool msgs.
        return ChatAgentMessage(
            role="tool",
            content=content,
            id=msg_id,
            name=getattr(msg, "name", None) or "tool",
            tool_call_id=msg.tool_call_id or "",
        )
    if isinstance(msg, SystemMessage):
        return ChatAgentMessage(role="system", content=content, id=msg_id)
    if isinstance(msg, HumanMessage):
        return ChatAgentMessage(role="user", content=content, id=msg_id)

    # Unknown type — pass through as assistant
    return ChatAgentMessage(role="assistant", content=content, id=msg_id)


# ---------------------------------------------------------------------------
# Mid-turn approval (LangGraph interrupt) — serving helpers
# ---------------------------------------------------------------------------


def _resume_decision(custom_inputs: dict[str, Any] | None) -> Any | None:
    """The approval decision from a resume request, or ``None`` for a fresh turn.

    A client resumes a paused mid-turn approval by resending with
    ``custom_inputs={"session_id": <thread>, "resume": "approve"|"deny"|<value>}``.
    """
    if not custom_inputs:
        return None
    return custom_inputs.get("resume")


def _pending_interrupt(graph: Any, lg_config: dict[str, Any] | None) -> Any | None:
    """Approval payload if the run paused at a gated tool, else ``None``."""
    if lg_config is None:
        return None
    try:
        interrupts = graph.get_state(lg_config).interrupts
    except Exception:
        return None
    return interrupts[0].value if interrupts else None


def approval_prose(payload: Any, thread_id: str | None, key: str = "session_id") -> str:
    """Prose stating a mid-turn approval ask and how to resume.

    ``key`` is the ``custom_inputs`` field the caller keys the thread by —
    ``"session_id"`` on the ChatAgent surface, ``"thread_id"`` on ResponsesAgent
    — so the instruction names the right field on each served path.
    """
    tool = payload.get("tool_name") if isinstance(payload, dict) else None
    reason = payload.get("reason") if isinstance(payload, dict) else None
    return (
        f"Approval required to run {tool!r}"
        + (f": {reason}" if reason else "")
        + f". Resume by resending with custom_inputs={{{key!r}: {thread_id!r}, "
        + "'resume': 'approve' or 'deny'}."
    )


def _approval_required_response(payload: Any, thread_id: str | None) -> Any:
    """A ChatAgentResponse conveying a mid-turn approval request.

    The structured ``payload`` (approval_id / tool_name / arguments / reason) is
    returned under ``custom_outputs["approval_required"]`` so a client can render
    an approve/deny control; the assistant message states the ask in prose.
    """
    from mlflow.types.agent import ChatAgentMessage, ChatAgentResponse

    return ChatAgentResponse(
        messages=[
            ChatAgentMessage(
                role="assistant",
                content=approval_prose(payload, thread_id),
                id=f"appr-{uuid.uuid4().hex[:8]}",
            )
        ],
        custom_outputs={"approval_required": payload},
    )


def _approval_required_chunk(payload: Any, thread_id: str | None) -> Any:
    """A ChatAgentChunk conveying a mid-turn approval request (streaming path).

    Same payload/prose convention as :func:`_approval_required_response`, but as
    a single streamed delta so ``predict_stream`` can surface the ask and stop.
    """
    from mlflow.types.agent import ChatAgentChunk, ChatAgentMessage

    return ChatAgentChunk(
        delta=ChatAgentMessage(
            role="assistant",
            content=approval_prose(payload, thread_id),
            id=f"appr-{uuid.uuid4().hex[:8]}",
        ),
        custom_outputs={"approval_required": payload},
    )


def _step_started_chunk(payload: dict[str, Any]) -> Any:
    """A ChatAgentChunk announcing that a sequential step began (#1468).

    Empty delta — no client-visible text — with the event under
    ``custom_outputs["step_started"]``, mirroring ``_approval_required_chunk``.
    """
    from mlflow.types.agent import ChatAgentChunk, ChatAgentMessage

    return ChatAgentChunk(
        delta=ChatAgentMessage(
            role="assistant",
            content="",
            id=f"step-{uuid.uuid4().hex[:8]}",
        ),
        custom_outputs={"step_started": payload},
    )


def _step_completed_chunk(payload: dict[str, Any]) -> Any:
    """A ChatAgentChunk announcing that a sequential step finished (#1480).

    Empty delta — no client-visible text — with the event under
    ``custom_outputs["step_completed"]``, mirroring ``_step_started_chunk``.
    """
    from mlflow.types.agent import ChatAgentChunk, ChatAgentMessage

    return ChatAgentChunk(
        delta=ChatAgentMessage(
            role="assistant",
            content="",
            id=f"step-{uuid.uuid4().hex[:8]}",
        ),
        custom_outputs={"step_completed": payload},
    )


# ---------------------------------------------------------------------------
# ApxChatAgent — the MLflow-compatible wrapper
# ---------------------------------------------------------------------------


def chat_agent_for(
    agent: BaseAgent,
    *,
    model: str,
    conversation_store: ConversationStore | None = None,
    agent_id: str | None = None,
    checkpointer: Any | None = None,
) -> Any:
    """Return an MLflow ``ChatAgent`` wrapping ``agent``.

    Args:
        agent: An apx-agent ``BaseAgent`` (currently ``LlmAgent`` or
            ``SequentialAgent`` — see ``compile_to_langgraph`` for the list).
        model: Databricks serving endpoint name passed through to compile.
        conversation_store: Optional :class:`ConversationStore` for multi-turn
            memory. When provided, the returned ChatAgent reads ``session_id``
            from ``custom_inputs`` (or ``conversation_id`` from ``context``,
            bridged in ``_invocations.py``) and uses it to load prior turns
            before the LLM sees the new turn, then appends new items and persists.
            When the key is absent, multi-turn memory is silently skipped.
        agent_id: Identifier bound to conversations created by this agent,
            e.g. ``"my-agent"``. Pass the SAME name readers filter by — the
            dev-UI History panel lists ``list_conversations(agent_id=
            config.name)``. Falls back to ``agent.name`` when omitted.
        checkpointer: Optional LangGraph checkpointer (BaseCheckpointSaver) for
            thread-scoped short-term memory.

    Short-term memory — what you wire decides where state lives:
        * **Durable checkpointer** — pass a ``checkpointer`` (a Lakebase
          ``PostgresSaver``; ``resolve_checkpointer`` wires one for a
          ``type='lakebase'`` session). It owns thread state keyed by
          ``session_id``, so context AND a **pending mid-turn approval** survive
          a restart and span replicas (#329 Slice C). Composes with a
          ``conversation_store`` — the store still persists completed turns for
          the dev-UI / observability; the checkpointer owns live context (no
          replay).
        * **Conversation-store replay** — pass a ``conversation_store``
          (Lakebase/Delta) with no checkpointer. Prior *completed* turns are
          replayed and persisted across restarts/replicas — but this cannot
          resurrect a pending approval (that's checkpoint state, never persisted
          to the store).
        * **In-process (default)** — wire NEITHER and (for an ``LlmAgent``) this
          defaults to a process-scoped ``InMemorySaver``: remembers across turns
          within one replica, but **forgets on restart and does not span
          replicas**.
        Auto-injection never stacks: the ``InMemorySaver`` default is added only
        when NEITHER a checkpointer nor a store is wired (an in-process saver
        alongside a store would lose its history on restart). An *explicitly*
        passed checkpointer is always used as-is, store or not.

    Returns:
        An instance of an ``mlflow.pyfunc.ChatAgent`` subclass. Usable
        directly, or loggable via ``mlflow.pyfunc.log_model(python_model=...)``.

    The returned object is a lazy MLflow ChatAgent — instantiation does NOT
    compile the agent. Compilation happens per request inside ``predict`` so
    the per-request user-scoped WorkspaceClient can be threaded through.
    """
    from mlflow.pyfunc import ChatAgent  # type: ignore[attr-defined]  # re-exported from mlflow.pyfunc.model; stub omits it
    from mlflow.types.agent import (
        ChatAgentChunk,
        ChatAgentResponse,
    )

    class _ApxChatAgent(ChatAgent):
        """MLflow ChatAgent backed by an apx-agent declarative tree."""

        def __init__(
            self,
            inner: BaseAgent,
            model_endpoint: str,
            conversation_store: ConversationStore | None = None,
            agent_id: str | None = None,
            checkpointer: Any | None = None,
        ) -> None:
            self._agent = inner
            self._model = model_endpoint
            self._conversation_store = conversation_store
            # Process-scoped LangGraph checkpointer (BaseCheckpointSaver) for
            # thread-scoped short-term memory. When set, the checkpointer owns
            # the transcript: we DON'T replay history (avoids double-context),
            # key state by the session id, and still persist to the
            # conversation store for the dev-UI / observability.
            self._checkpointer = checkpointer
            # Bound onto conversations at creation so agent-filtered readers
            # (dev-UI History panel) can see them.
            self._agent_id = agent_id if agent_id is not None else getattr(inner, "name", None)

        def _short_term_thread(
            self, custom_inputs: dict[str, Any] | None
        ) -> str | None:
            """Session id to key short-term memory by, or ``None`` for a
            stateless (history-replay) turn.

            Returns an id only when a checkpointer is wired AND the caller
            supplied a ``session_id`` — a checkpointer-compiled graph requires a
            ``thread_id``, and the served ``graph.invoke``/``stream`` path is not
            covered by the executor's guard, so a missing id must fall back to
            stateless rather than crash.
            """
            if self._checkpointer is None or not custom_inputs:
                return None
            return custom_inputs.get("session_id")

        def _resolve_model(self) -> str:
            """Return the model endpoint to use for this request.

            Honors the ``APX_AGENT_MODEL_OVERRIDE`` env var if set — lets an
            operator change a deployed agent's LLM without rebuilding it. Falls back to the compile-time model
            otherwise.
            """
            return os.environ.get("APX_AGENT_MODEL_OVERRIDE") or self._model

        def thread_interrupt(
            self, session_id: str, custom_inputs: dict[str, Any] | None = None
        ) -> Any | None:
            """The pending mid-turn approval payload for ``session_id``'s thread,
            or ``None`` if it isn't paused.

            Durable: reads the checkpointer state, so a paused approval is detected
            after a restart or on another replica — unlike an in-process routing
            hint. Callers (e.g. the A2A surface) use this to tell a resume decision
            from a fresh turn. Returns ``None`` when no checkpointer is wired.
            """
            if self._checkpointer is None or not session_id:
                return None
            # Namespace the thread key by the OBO principal so it matches the
            # scoped key predict() stores under (#491) — else an A2A pause-check
            # with the raw contextId wouldn't find predict's namespaced interrupt.
            # In tenant mode the tenant is part of that key too.
            raw = {**(custom_inputs or {}), "session_id": session_id}
            scoped = _scoped_chat_inputs(self._agent, raw).custom_inputs
            thread_key = (scoped or {}).get("session_id", session_id)
            lg_config = {"configurable": {"thread_id": thread_key}}
            auth = _resolve_ws_and_headers(custom_inputs)
            graph = compile_to_langgraph(
                self._agent,
                ws=auth.user_ws,
                service_ws=auth.service_ws,
                model=self._resolve_model(),
                headers=auth.headers, checkpointer=self._checkpointer,
            )
            return _pending_interrupt(graph, lg_config)

        def _load_or_create_conversation(
            self,
            custom_inputs: dict[str, Any] | None,
        ) -> _ChatConvLoad | None:
            """Load the conversation and return its id and history.

            Returns ``None`` when no conversation store is configured or no
            session key is present in ``custom_inputs``. On backend failure,
            logs a warning and returns ``None`` (degrades to a sessionless turn).

            :param custom_inputs: Per-request custom inputs dict from the caller,
                e.g. ``{"session_id": "my_session"}``.
            :returns: A :class:`_ChatConvLoad` on success; ``None`` otherwise.
            """
            if self._conversation_store is None or not custom_inputs:
                return None
            conv_id = custom_inputs.get("session_id")
            if not conv_id:
                return None
            try:
                existing = self._conversation_store.get_conversation(conv_id)
                is_new = existing is None
                if is_new:
                    self._conversation_store.create_conversation(
                        id=conv_id, agent_id=self._agent_id
                    )
            except Exception as exc:
                # Can't resolve the conversation key → degrade to a sessionless
                # turn (nothing to key it to).
                logger.warning(
                    "_load_or_create_conversation(%s) degraded to sessionless: %s",
                    conv_id, exc,
                )
                return None
            # History load is separate: a transient list_items failure must NOT
            # lose the turn (#488). Keep the resolved conv_id so this turn still
            # persists — it just runs without prior context for this one turn —
            # instead of returning None (which no-ops the persist and drops the
            # whole exchange permanently).
            try:
                # Replay the MOST RECENT items, not the oldest: order="desc"
                # returns newest-first (highest positions), so a long conversation
                # sees its recent turns instead of freezing on ancient history.
                # Reverse back to chronological order for replay; a
                # function_call_output orphaned at the window's older edge is
                # dropped by _conv_items_to_chat_msgs.
                page = self._conversation_store.list_items(
                    conv_id, order="desc", limit=10_000
                )
                items = self._maybe_compact_items(
                    conv_id, list(reversed(page.data)), custom_inputs
                )
                history = _conv_items_to_chat_msgs(items)
            except Exception as exc:
                logger.warning(
                    "_load_or_create_conversation(%s): history unavailable this "
                    "turn (turn still persisted, runs without prior context): %s",
                    conv_id, exc,
                )
                history = []
            return _ChatConvLoad(
                conversation_id=conv_id, messages=history, is_new=is_new
            )

        def _maybe_compact_items(
            self,
            conv_id: str,
            items: list[ConversationItem],
            custom_inputs: dict[str, Any] | None,
        ) -> list[ConversationItem]:
            """Layered compaction stage 2 for the replayed history (#1403).

            Collapses covered items onto the latest stored compaction
            summary; when the replayed prompt would still exceed
            ``context_window_tokens`` after stage-1 clearing, summarizes the
            older turns into a new stored ``compaction`` item. Summarization
            is skipped when a checkpointer owns the transcript — history is
            not replayed in that mode.
            """
            if not items or self._conversation_store is None:
                return items
            store = self._conversation_store
            budget = (
                None
                if self._short_term_thread(custom_inputs) is not None
                else getattr(self._agent, "_context_window_tokens", None)
            )
            model = self._resolve_model()
            return maybe_compact_history(
                items,
                budget=budget,
                instructions=getattr(self._agent, "_instructions", None),
                to_messages=lambda its: _to_langchain_messages(
                    _conv_items_to_chat_msgs(its)
                ),
                model_factory=lambda: _build_chat_databricks(model),
                model_name=model,
                append=lambda item: store.append(conv_id, [item])[0],
            )

        def _persist_conv_turn(
            self,
            conv_id: str | None,
            *,
            input_messages: list[ChatAgentMessage],
            new_messages: list[ChatAgentMessage],
            model: str,
            response_id: str,
            is_new: bool = False,
        ) -> None:
            """Append the inbound + outbound messages as ConversationStore items.

            No-ops when ``conv_id`` is ``None`` or no conversation store is set.
            On backend failure, logs a warning (degrades to ephemeral turn).

            :param conv_id: The conversation id to append to.
            :param input_messages: User-sent messages for this turn.
            :param new_messages: Agent-generated messages produced this turn.
            :param model: Model endpoint name, e.g. ``"databricks-claude-sonnet-4-6"``.
            :param response_id: Logical turn ID linking input and output items.
            :param is_new: ``True`` when the conversation was just created. When
                set, a title is synthesized from the first user message and
                persisted via ``update_conversation``.
            """
            if conv_id is None or self._conversation_store is None:
                return
            all_msgs = list(input_messages) + list(new_messages)
            new_items = [
                item
                for msg in all_msgs
                for item in _chat_msg_to_new_items(msg, model, response_id)
            ]
            try:
                self._conversation_store.append(conv_id, new_items)
                if is_new:
                    user_item = next(
                        (it for it in new_items
                         if it.type == "message" and isinstance(it.data, MessageData)
                         and it.data.role == "user"),
                        None,
                    )
                    if user_item is not None:
                        assert isinstance(user_item.data, MessageData)
                        title = synthesize_conversation_title(user_item.data.content)
                        if title:
                            self._conversation_store.update_conversation(
                                conv_id, title=title
                            )
            except Exception as exc:
                logger.warning(
                    "_persist_conv_turn(%s) failed — turn not saved: %s", conv_id, exc
                )

        def predict(
            self,
            messages: list[ChatAgentMessage],
            context: ChatContext | None = None,
            custom_inputs: dict[str, Any] | None = None,
        ) -> ChatAgentResponse:
            # Idempotent, never-raises: ensure the in-process trace-capture
            # SpanProcessor is attached so the dev-UI Trace detail can serve
            # this run from memory (FEVM blob egress is blocked).
            from ._trace_store import ensure_capture_processor
            ensure_capture_processor()

            # #491 + tenant mode: namespace the client session_id by the OBO
            # principal (and tenant). Both _load_or_create_conversation and
            # _short_term_thread read the scoped session_id, so this one rewrite
            # covers both. A tenant-mode turn with no trusted tenant refuses here.
            turn = _scoped_chat_inputs(self._agent, custom_inputs)
            custom_inputs = turn.custom_inputs
            # #1454: the side-channel request context rides the per-turn
            # compile, never the messages. Validated before the turn runs.
            request_context = extract_request_context(custom_inputs, agent=self._agent)

            conv = self._load_or_create_conversation(custom_inputs)
            conv_id = conv.conversation_id if conv is not None else None
            history_msgs = conv.messages if conv is not None else []

            # Short-term memory: when a checkpointer is active it holds the
            # transcript, so send ONLY the new turn (no replay → no double
            # context) and key state by thread_id. Otherwise replay history.
            thread_id = self._short_term_thread(custom_inputs)
            checkpointer = self._checkpointer if thread_id else None
            lg_config = {"configurable": {"thread_id": thread_id}} if thread_id else None
            effective_messages: list[ChatAgentMessage] = (
                list(messages)
                if thread_id
                else (history_msgs + list(messages) if history_msgs else list(messages))
            )

            user_token_provided = bool(
                custom_inputs and custom_inputs.get("user_token")
            )
            effective_model = self._resolve_model()
            with safe_span(
                "ApxChatAgent.predict",
                span_type="AGENT",
                inputs={"messages": [m.model_dump() for m in effective_messages]},
                attributes={
                    AuditAttrs.OPERATION: "predict",
                    AuditAttrs.MODEL_ENDPOINT: effective_model,
                    AuditAttrs.MODEL_INPUT_MESSAGES: len(effective_messages),
                    AuditAttrs.USER_TOKEN_PROVIDED: user_token_provided,
                    AuditAttrs.SESSION_ID: conv_id or thread_id,
                    AuditAttrs.MODEL_STREAMING: False,
                },
            ) as span:
                # Session trace-stamp, harness version, and version-correlation
                # are all automatic via safe_span defaults on AGENT spans — no
                # explicit calls needed here.
                _auth = _resolve_ws_and_headers(custom_inputs)
                set_audit_attrs(
                    span,
                    user_hash=user_hash(_auth.headers.user_id if _auth.headers else None),
                )
                # Steering (#1404): register this turn so concurrent callers
                # can append input the running loop drains at safe boundaries.
                steering = _begin_steering(conv_id, custom_inputs, turn.tenant_id)
                try:
                    with safe_span(
                        "compile_to_langgraph", span_type="CHAIN",
                        attributes={AuditAttrs.MODEL_ENDPOINT: effective_model},
                    ):
                        graph = compile_to_langgraph(
                            self._agent,
                            ws=_auth.user_ws,
                            service_ws=_auth.service_ws,
                            model=effective_model,
                            headers=_auth.headers,
                            steering=steering,
                            **({"request_context": request_context}
                               if request_context is not None else {}),
                            **_tenant_compile_kwargs(self._agent, turn.tenant_id, _auth.service_ws),
                            **({"checkpointer": checkpointer} if checkpointer else {}),
                        )

                    # Session budget (#768): refuse before running if this session's
                    # cumulative token total already crossed the cap; else remember
                    # the prior total to add this turn's usage after the run.
                    budget_cap = cap_for(self._agent)
                    usd_cap = usd_cap_for(self._agent)
                    # Cross-turn persistence needs a checkpointer, so key on it, not
                    # lg_config (conv-store-without-checkpointer leaves lg_config set).
                    budget_config = lg_config if checkpointer is not None else None
                    budget_prior = (
                        enforce_before_turn(graph, budget_config, budget_cap, usd_cap=usd_cap)
                        if budget_cap is not None or usd_cap is not None
                        else 0
                    )

                    lc_input = with_input_data_parts(_to_langchain_messages(effective_messages), custom_inputs)
                    input_count = len(lc_input)
                    # With a checkpointer, invoke returns the FULL thread state
                    # (prior history + this turn's input + output), not just
                    # input+output — so slice the new output past the prior state
                    # too, or turn 2+ would echo prior turns. (Mirrors
                    # _responses_agent; the #333 test only checked get_state.)
                    pre_count = 0
                    if checkpointer is not None:
                        try:
                            pre_count = len(graph.get_state(lg_config).values.get("messages", []))
                        except Exception:
                            pre_count = 0
                    # Approval resume: when the caller sends {"resume": <decision>}
                    # for a checkpointed thread, feed a Command(resume=…) instead of
                    # new messages — the graph continues from the paused tool call.
                    resume = _resume_decision(custom_inputs) if lg_config else None
                    if resume is not None:
                        set_audit_attrs(span, approval_decision=str(resume))
                        from langgraph.types import Command  # noqa: PLC0415

                        graph_input: Any = Command(resume=resume)
                    else:
                        graph_input = {"messages": lc_input}
                    from ._app_state import graph_input_with_app_state  # noqa: PLC0415

                    graph_input = graph_input_with_app_state(self._agent, graph_input)
                    with safe_span("graph.invoke", span_type="CHAIN") as inv_span:
                        result = graph.invoke(
                            graph_input,
                            **({"config": lg_config} if lg_config else {}),
                        )
                        set_audit_attrs(
                            inv_span,
                            model_input_messages=input_count,
                        )
                finally:
                    _end_steering(conv_id)

                # Mid-turn approval: if a gated tool suspended the run, return an
                # approval-required response instead of output. The client
                # approves/denies by resending with {"resume": "approve"|"deny"}.
                paused = _pending_interrupt(graph, lg_config)
                if paused is not None:
                    # Count model tokens spent up to the pause (#768) so an
                    # approval-gated session can't bypass the cap by pausing.
                    if budget_cap is not None or usd_cap is not None:
                        accrue_turn(
                            graph, budget_config, budget_prior,
                            result["messages"][pre_count:],
                            usd_cap=usd_cap, model=effective_model,
                        )
                    response = _approval_required_response(paused, thread_id)
                    set_span_outputs(span, response.model_dump())
                    # Persist the user's prompt (+ synthesize the title) on the
                    # approval turn — the tool result + answer are appended on
                    # resume. Without this the prompt is lost if the turn pauses.
                    self._persist_conv_turn(
                        conv_id,
                        input_messages=messages,
                        new_messages=[],
                        model=effective_model,
                        response_id=str(uuid.uuid4()),
                        is_new=conv.is_new if conv is not None else False,
                    )
                    return response

                # No new input on a resume turn — slice only past the prior state.
                slice_start = pre_count if resume is not None else pre_count + input_count
                new_lc_messages = result["messages"][slice_start:]
                new_messages = [
                    _from_langchain_message(m, idx)
                    for idx, m in enumerate(new_lc_messages)
                ]
                # Session budget: add this turn's usage, persist the new total,
                # raise if the cumulative crossed the cap (turn-boundary).
                if budget_cap is not None or usd_cap is not None:
                    enforce_after_turn(
                        graph, budget_config, budget_prior, new_lc_messages, budget_cap,
                        usd_cap=usd_cap, model=effective_model,
                    )
                response = ChatAgentResponse(
                    messages=new_messages, custom_outputs=output_data_parts(new_lc_messages) or None,
                )
                set_span_outputs(span, response.model_dump())

                self._persist_conv_turn(
                    conv_id,
                    # On resume the client resends the original input, but it was
                    # already persisted on the pause turn (and Command(resume) is
                    # fed, not the messages). Persist empty input here to avoid
                    # double-writing the prompt (#375).
                    input_messages=[] if resume is not None else messages,
                    new_messages=new_messages,
                    model=effective_model,
                    response_id=str(uuid.uuid4()),
                    is_new=conv.is_new if conv is not None else False,
                )

                return response

        def predict_stream(
            self,
            messages: list[ChatAgentMessage],
            context: ChatContext | None = None,
            custom_inputs: dict[str, Any] | None = None,
        ) -> Generator[ChatAgentChunk, None, None]:
            # See predict — idempotent capture-processor install (never raises).
            from ._trace_store import ensure_capture_processor
            ensure_capture_processor()

            # See predict — principal/tenant-scoped session key, or refuse.
            turn = _scoped_chat_inputs(self._agent, custom_inputs)
            custom_inputs = turn.custom_inputs
            # #1454: see predict — validated once, rides the per-turn compile.
            request_context = extract_request_context(custom_inputs, agent=self._agent)

            conv = self._load_or_create_conversation(custom_inputs)
            conv_id = conv.conversation_id if conv is not None else None
            history_msgs = conv.messages if conv is not None else []

            # Short-term memory: see predict — checkpointer active → send only
            # the new turn (no replay) and key state by thread_id.
            thread_id = self._short_term_thread(custom_inputs)
            checkpointer = self._checkpointer if thread_id else None
            lg_config = {"configurable": {"thread_id": thread_id}} if thread_id else None
            effective_messages: list[ChatAgentMessage] = (
                list(messages)
                if thread_id
                else (history_msgs + list(messages) if history_msgs else list(messages))
            )

            user_token_provided = bool(
                custom_inputs and custom_inputs.get("user_token")
            )
            effective_model = self._resolve_model()
            with safe_span(
                "ApxChatAgent.predict_stream",
                span_type="AGENT",
                inputs={"messages": [m.model_dump() for m in effective_messages]},
                attributes={
                    AuditAttrs.OPERATION: "predict_stream",
                    AuditAttrs.MODEL_ENDPOINT: effective_model,
                    AuditAttrs.MODEL_INPUT_MESSAGES: len(effective_messages),
                    AuditAttrs.USER_TOKEN_PROVIDED: user_token_provided,
                    AuditAttrs.SESSION_ID: conv_id or thread_id,
                    AuditAttrs.MODEL_STREAMING: True,
                },
            ) as span:
                # Session trace-stamp, harness version, and version-correlation
                # are all automatic via safe_span defaults on AGENT spans — no
                # explicit calls needed here.
                _auth = _resolve_ws_and_headers(custom_inputs)
                set_audit_attrs(
                    span,
                    user_hash=user_hash(_auth.headers.user_id if _auth.headers else None),
                )
                # Steering (#1404): register this turn so concurrent callers
                # can append input the running loop drains at safe boundaries.
                steering = _begin_steering(conv_id, custom_inputs, turn.tenant_id)
                try:
                    graph = compile_to_langgraph(
                        self._agent,
                        ws=_auth.user_ws,
                        service_ws=_auth.service_ws,
                        model=effective_model,
                        headers=_auth.headers,
                        steering=steering,
                        **({"request_context": request_context}
                           if request_context is not None else {}),
                        **_tenant_compile_kwargs(self._agent, turn.tenant_id, _auth.service_ws),
                        **({"checkpointer": checkpointer} if checkpointer else {}),
                    )
                    # Session budget (#768): refuse before running if already over.
                    budget_cap = cap_for(self._agent)
                    usd_cap = usd_cap_for(self._agent)
                    # Cross-turn persistence needs a checkpointer, so key on it, not
                    # lg_config (conv-store-without-checkpointer leaves lg_config set).
                    budget_config = lg_config if checkpointer is not None else None
                    budget_prior = (
                        enforce_before_turn(graph, budget_config, budget_cap, usd_cap=usd_cap)
                        if budget_cap is not None or usd_cap is not None
                        else 0
                    )

                    lc_input = with_input_data_parts(_to_langchain_messages(effective_messages), custom_inputs)
                    emitted = 0  # deltas yielded to the client
                    seq = 0  # monotonic id-fallback across every processed message
                    new_messages: list[ChatAgentMessage] = []
                    turn_lc_messages: list[Any] = []

                    # Approval resume: a checkpointed thread resends
                    # {"resume": <decision>} to continue from the paused tool call
                    # instead of sending new messages (mirrors predict).
                    resume = _resume_decision(custom_inputs) if lg_config else None
                    if resume is not None:
                        set_audit_attrs(span, approval_decision=str(resume))
                        from langgraph.types import Command  # noqa: PLC0415
                        stream_input: Any = Command(resume=resume)
                    else:
                        stream_input = {"messages": lc_input}
                    from ._app_state import graph_input_with_app_state  # noqa: PLC0415

                    stream_input = graph_input_with_app_state(self._agent, stream_input)

                    # stream_mode="updates" yields {node_name: {"messages": [...new...]}}
                    # per node completion. subgraphs=True (#1450): nested members
                    # stream live under their own namespace; the outer graph's
                    # per-member completion update replays those messages, so
                    # echo updates are bookkeeping-only and control-flow messages
                    # never reach the client. Persistence and budget accounting
                    # keep the outer-updates view, unchanged.
                    subgraphs = streams_live(self._agent)
                    echoes: list[tuple[str, ...]] = []
                    for item in graph.stream(
                        stream_input, stream_mode=["updates", "custom"], subgraphs=subgraphs,
                        **({"config": lg_config} if lg_config else {}),
                    ):
                        namespace, mode, chunk = turn_event(item, subgraphs)
                        if mode == "custom":
                            # Per-step agent start/completed events (#1468,
                            # #1480): an empty delta carrying the event in
                            # custom_outputs.
                            if isinstance(chunk, dict):
                                if chunk.get("type") == "step_completed":
                                    yield _step_completed_chunk(chunk)
                                else:
                                    yield _step_started_chunk(chunk)
                            continue
                        if not isinstance(chunk, dict):
                            continue
                        note_namespace(echoes, namespace)
                        for node_name, node_output in chunk.items():
                            if not isinstance(node_output, dict):
                                continue
                            echo = is_completion_echo(echoes, namespace, node_name)
                            for msg in node_output.get("messages", []) or []:
                                delta = _from_langchain_message(msg, seq)
                                seq += 1
                                if not namespace:
                                    turn_lc_messages.append(msg)
                                    new_messages.append(delta)
                                if echo or is_control_flow_message(msg):
                                    continue
                                emitted += 1
                                yield ChatAgentChunk(delta=delta)
                finally:
                    _end_steering(conv_id)
                if span is not None:
                    try:
                        span.set_attribute("apx.chunks_emitted", emitted)
                    except Exception:  # pragma: no cover
                        pass

                # Mid-turn approval: if a gated tool suspended the run, surface
                # the ask as a final chunk and stop — the tool has NOT run, and
                # nothing is persisted (mirrors predict's early return).
                # ponytail: updates mode emits the empty-content tool-call delta
                # before this chunk; consistent with predict's state, left as-is.
                paused = _pending_interrupt(graph, lg_config)
                if paused is not None:
                    # Count model tokens spent up to the pause (#768) so a
                    # repeatedly-pausing session can't bypass the cumulative cap.
                    if budget_cap is not None or usd_cap is not None:
                        accrue_turn(
                            graph, budget_config, budget_prior, turn_lc_messages,
                            usd_cap=usd_cap, model=effective_model,
                        )
                    yield _approval_required_chunk(paused, thread_id)
                    # Persist the user's prompt (+ title) on the approval turn;
                    # the tool result + answer are appended on resume.
                    self._persist_conv_turn(
                        conv_id,
                        input_messages=messages,
                        new_messages=[],
                        model=effective_model,
                        response_id=str(uuid.uuid4()),
                        is_new=conv.is_new if conv is not None else False,
                    )
                    return

                # Session budget: add this turn's usage, persist the new total,
                # raise if cumulative crossed the cap (after the streaming turn).
                if budget_cap is not None or usd_cap is not None:
                    enforce_after_turn(
                        graph, budget_config, budget_prior, turn_lc_messages, budget_cap,
                        usd_cap=usd_cap, model=effective_model,
                    )

                # Persist the inbound turn + the new messages — mirrors
                # ``predict`` so streaming multi-turn conversations remember
                # prior turns instead of forgetting them. On an approval resume
                # the prompt was already persisted on the pause turn, so don't
                # write it again (#375 — the guard predict already applies).
                self._persist_conv_turn(
                    conv_id,
                    input_messages=[] if resume is not None else messages,
                    new_messages=new_messages,
                    model=effective_model,
                    response_id=str(uuid.uuid4()),
                    is_new=conv.is_new if conv is not None else False,
                )

    # Short-term memory is on by default for a served LlmAgent: when the caller
    # wired neither a checkpointer NOR a (durable) conversation store to own the
    # transcript, default to a process-scoped InMemorySaver. This makes an
    # otherwise-stateless agent remember within a ``session_id`` — and it's
    # non-regressing: agents WITH a durable conversation store keep their replay
    # path untouched (swapping in an in-process saver would lose history on
    # restart). Only LlmAgent — composite agents can't take a checkpointer
    # (``compile_to_langgraph`` raises). InMemory is per-process; for a durable
    # cross-restart checkpointer (so a pending approval survives a restart), a
    # Lakebase session wires a PostgresSaver — see ``resolve_checkpointer`` (#329
    # Slice C).
    if checkpointer is None and conversation_store is None:
        from ._agents import LlmAgent  # noqa: PLC0415

        if isinstance(agent, LlmAgent):
            from langgraph.checkpoint.memory import InMemorySaver  # noqa: PLC0415

            checkpointer = InMemorySaver()
            logger.info(
                "Short-term memory: in-process (InMemorySaver) for agent %r — "
                "remembers within a replica per session_id, but resets on "
                "restart and does not span replicas. Configure a "
                "session={\"type\": \"lakebase\"} on the agent for a durable "
                "cross-restart checkpointer (PostgresSaver) so thread state and "
                "pending approvals survive restarts.",
                getattr(agent, "name", None),
            )

    return _ApxChatAgent(
        agent, model, conversation_store=conversation_store, agent_id=agent_id,
        checkpointer=checkpointer,
    )


# ---------------------------------------------------------------------------
# Public DSL-aligned names
# ---------------------------------------------------------------------------


def compile_to_chat_agent(
    agent: BaseAgent,
    *,
    model: str,
    conversation_store: ConversationStore | None = None,
    agent_id: str | None = None,
    checkpointer: Any | None = None,
) -> Any:
    """Canonical name for ``chat_agent_for`` — apx-agent compiles to a ChatAgent.

    Returns the same MLflow ChatAgent that ``chat_agent_for`` does. Use this
    name when the DSL framing matters at the call site::

        from apx_agent import Agent, compile_to_chat_agent
        chat = compile_to_chat_agent(my_agent, model="databricks-claude-sonnet-4-6")
    """
    return chat_agent_for(
        agent, model=model, conversation_store=conversation_store, agent_id=agent_id,
        checkpointer=checkpointer,
    )


# ---------------------------------------------------------------------------
# mlflow.pyfunc.log_model convenience
# ---------------------------------------------------------------------------


