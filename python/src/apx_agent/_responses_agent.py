"""Compile an apx-agent ``BaseAgent`` to the MLflow ``ResponsesAgent`` runtime.

The ``responses_agent`` target runs on Databricks Apps through the scaffolded
``agent_server/start_server.py`` (the ``samples-*`` apps use it). New native
projects default to ``DurableAgentServer`` (``durable_agent_server``).

This is the **Apps-native peer** of :func:`apx_agent._chat_agent.compile_to_chat_agent`.
Same agent definition, different runtime contract:

  * **ChatAgent** (``_chat_agent.py``): the ``/invocations`` route, dev UI and eval.
    Wire shape is ``ChatAgentRequest`` (messages-style).
  * **Databricks Apps** (this module): ``mlflow.genai.agent_server`` decorators
    on plain functions, deployed via ``databricks bundle deploy && bundle run``.
    Wire shape is ``ResponsesAgentRequest`` (input items + custom_inputs).

Author writes the agent once. The ``--target`` flag picks the runtime at deploy
time. The single load-bearing requirement is that **OBO header passthrough is
identical** — both runtimes route through :func:`apx_agent._obo.extract_obo_headers`,
so a tool sees the calling user's WorkspaceClient regardless of which runtime
served the request.

Decorator-vs-function tuple shape
---------------------------------

``mlflow.genai.agent_server.invoke()`` and ``stream()`` are *register-on-import*
decorators — each can be applied to one function per module, and applying them
installs the handler globally in the ``AgentServer`` registry. That makes them
unsafe to call inside this compile function (calling twice in the same process
would clobber the prior registration; calling in a test would leak global state).

So :func:`compile_to_responses_agent` returns a **tuple of plain functions**:

    ``(non_streaming_fn, streaming_fn)``

The Apps scaffold's ``agent_server/agent.py`` is responsible for module-level
application of the decorators::

    # agent_server/agent.py — generated scaffold file
    from mlflow.genai.agent_server import invoke, stream
    from apx_agent import compile_to_responses_agent
    from my_agent import root_agent

    non_streaming, streaming = compile_to_responses_agent(
        root_agent, model="databricks-claude-sonnet-4-6"
    )

    invoke()(non_streaming)   # module-level — registers once
    stream()(streaming)       # module-level — registers once

Requires the ``eval`` extra (mlflow >= 3.x for
``mlflow.genai.agent_server`` and ``mlflow.types.responses``)::

    pip install 'apx-agent[eval]'
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Generator, NamedTuple

from ._a2a_models import output_data_parts, with_input_data_parts
from ._agents import BaseAgent
from ._budget import accrue_turn, cap_for, enforce_after_turn, enforce_before_turn, usd_cap_for
from ._audit import (
    AuditAttrs,
    set_audit_attrs,
    user_hash,
)
from ._chat_agent import _pending_interrupt, _resume_decision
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
from ._executor import content_to_text as _content_to_text
from ._mlflow_tracing import (
    continue_trace_from_headers,
    response_id_for_current_trace,
    safe_span,
    set_span_attribute,
    set_span_outputs,
    set_trace_session,
    set_trace_tags,
)
from ._stream import (
    is_completion_echo,
    is_control_flow_message,
    note_namespace,
    streams_live,
    turn_event,
)

if TYPE_CHECKING:
    from databricks.sdk import WorkspaceClient
    from langchain_core.messages import BaseMessage

logger = logging.getLogger(__name__)


_APPS_MISSING_MSG = (
    "compile_to_responses_agent requires mlflow>=3.x (mlflow.genai.agent_server "
    "and mlflow.types.responses). Install with: pip install 'apx-agent[eval]' "
    "(ensure mlflow>=3.12 is installed)."
)


@dataclass(frozen=True)
class _ResponsesTypes:
    request_cls: Any
    response_cls: Any
    stream_event_cls: Any


@dataclass(frozen=True)
class _WsAuth:
    """Distinct user/service clients and optional request identity headers."""

    user_ws: "WorkspaceClient | None"
    service_ws: "WorkspaceClient"
    headers: Any  # DatabricksAppsHeaders | None


@dataclass(frozen=True)
class _ConvLoad:
    """Loaded or created conversation with its stored items.

    :param conversation_id: The conversation key from ``custom_inputs``,
        e.g. ``"thread-abc123"``.
    :param items: Ascending-ordered ConversationItems already persisted for
        this conversation. Empty list for a brand-new conversation.
    :param is_new: ``True`` when the conversation row was just created (first
        turn). Used to gate title synthesis so we only set it once.
    """

    conversation_id: str
    items: list[ConversationItem]
    is_new: bool = False


class CompiledResponsesAgent(NamedTuple):
    non_streaming: Callable[..., Any]
    streaming: Callable[..., Generator[Any, None, None]]


# ---------------------------------------------------------------------------
# Lazy / best-effort imports from mlflow.genai.agent_server + mlflow.types.responses
# ---------------------------------------------------------------------------


def _import_responses_types() -> _ResponsesTypes:
    """Best-effort import of the Responses contract types.

    Returns:
        ``_ResponsesTypes`` with request_cls, response_cls, stream_event_cls.

    Raises:
        NotImplementedError: if the optional mlflow >= 3.x install is missing.
    """
    try:
        from mlflow.types.responses import (
            ResponsesAgentRequest,
            ResponsesAgentResponse,
            ResponsesAgentStreamEvent,
        )
    except ImportError as e:  # pragma: no cover
        raise NotImplementedError(_APPS_MISSING_MSG) from e
    return _ResponsesTypes(
        request_cls=ResponsesAgentRequest,
        response_cls=ResponsesAgentResponse,
        stream_event_cls=ResponsesAgentStreamEvent,
    )


def _maybe_import_request_headers() -> Callable[[], dict[str, str]] | None:
    """Return ``agent_server.get_request_headers`` if available, else ``None``.

    Tests invoke the compiled functions directly without an Apps context, in
    which case ``get_request_headers`` either isn't importable or raises.
    Treat both as "no headers" and fall back to ``custom_inputs`` only.
    """
    try:
        from mlflow.genai.agent_server import get_request_headers
    except ImportError:
        return None
    return get_request_headers


def _request_headers() -> dict[str, str]:
    """Read AgentServer request headers, or return an empty mapping."""
    getter = _maybe_import_request_headers()
    if getter is None:
        return {}
    try:
        return getter() or {}
    except Exception:
        return {}


def _scope_session_by_principal(
    custom_inputs: dict[str, Any], tenant_id: str | None = None
) -> dict[str, Any]:
    """Namespace the client thread_id/session_id by the OBO principal (#491) so
    the checkpoint thread + conversation key can't collide across users. Resolves
    the principal from custom_inputs + the Apps proxy's X-Forwarded-User header,
    the same sources ``_resolve_ws_and_headers_for_request`` uses. In tenant
    mode the tenant id is folded in too."""
    from ._obo import extract_obo_headers, scope_session_key

    http_headers = _request_headers()
    principal = extract_obo_headers(
        custom_inputs=custom_inputs, headers=http_headers
    ).get("user_id")
    scoped = scope_session_key(custom_inputs, principal, tenant_id)
    return scoped if scoped is not None else custom_inputs


def _request_tenant_id(agent: Any, custom_inputs: dict[str, Any]) -> str | None:
    """The request's tenant in tenant mode (else ``None``); refuses when untrusted.

    The upstream caller is read only from the Apps proxy headers
    (``X-Forwarded-User`` / ``X-Forwarded-Email``), never from ``custom_inputs``.
    ``query_identity=`` (#1448) resolves ``None`` when no claim is named.
    """
    from ._tenant_sql import tenant_sql_for

    cfg = tenant_sql_for(agent)
    if cfg is None:
        return None
    if getattr(agent, "query_identity", None) is not None:
        from ._tenant_sql import resolve_optional_request_tenant_id

        return resolve_optional_request_tenant_id(cfg, _request_headers(), custom_inputs)
    from ._tenant_sql import resolve_request_tenant_id

    return resolve_request_tenant_id(cfg, _request_headers(), custom_inputs)


def _open_request_tenant(agent: Any, tenant_id: str | None, service_ws: Any) -> Any:
    """The per-request tenant SQL session, on the app's own workspace host."""
    if tenant_id is None:
        return None
    from ._tenant_sql import open_tenant_session, tenant_sql_for

    cfg = tenant_sql_for(agent)
    assert cfg is not None  # a tenant resolved only because the claim path exists
    return open_tenant_session(cfg, tenant_id, host=service_ws.config.host)


# ---------------------------------------------------------------------------
# Auth resolution
# ---------------------------------------------------------------------------


def _resolve_ws_and_headers_for_request(
    custom_inputs: dict[str, Any] | None,
) -> _WsAuth:
    """Resolve distinct user/service clients and request identity headers.

    For the Apps runtime (this module), identity can come from both
    ``custom_inputs`` (beats) and ``X-Forwarded-User`` HTTP headers injected by
    the Apps proxy. Both sources are normalized by ``extract_obo_headers`` in
    precedence order so ws-identity and memory-principal are always consistent.

    Returns:
        Separate optional user and required service clients plus ``headers``.
        Headers are a
        :class:`DatabricksAppsHeaders` instance when a ``user_id`` is
        resolvable, else ``None``.
    """
    from pydantic import SecretStr

    from ._defaults import DatabricksAppsHeaders, _make_workspace_client
    from ._obo import extract_obo_headers

    http_headers = _request_headers()

    obo = extract_obo_headers(custom_inputs=custom_inputs, headers=http_headers)

    if obo.get("user_token"):
        user_ws = _make_workspace_client(
            token=obo["user_token"],
            host=obo.get("workspace_host"),
        )
    else:
        user_ws = None

    service_ws = _make_workspace_client()

    # Build headers when we have a user_token OR a user_id. The token is the
    # load-bearing field for A2A forwarding, so a request with a token but no
    # user_id (a valid Model Serving shape) must still produce headers — else
    # the sub-agent hop launders the caller's privilege away. Requests with
    # neither still see headers=None (principal=None → NO_PRINCIPAL).
    req_headers: Any = None
    token_raw = obo.get("user_token")
    if token_raw or obo.get("user_id"):
        req_headers = DatabricksAppsHeaders(
            host=obo.get("workspace_host"),
            user_name=None,
            user_id=obo.get("user_id"),
            user_email=obo.get("user_email"),
            request_id=None,
            token=SecretStr(token_raw) if token_raw else None,
        )

    return _WsAuth(
        user_ws=user_ws,
        service_ws=service_ws,
        headers=req_headers,
    )


# ---------------------------------------------------------------------------
# Message conversion: ResponsesAgentRequest.input ↔ langchain BaseMessage
# ---------------------------------------------------------------------------


def _input_item_role(item: Any) -> str | None:
    """Extract a role from a ResponsesAgent input item (Message or OutputItem).

    Handles the discriminated union heuristically: ``Message``s have a ``role``;
    function-call output items don't.
    """
    if hasattr(item, "model_dump"):
        d = item.model_dump()
    elif isinstance(item, dict):
        d = item
    else:
        return None
    return d.get("role")


def _input_item_content(item: Any) -> str:
    """Best-effort extraction of plain text from an input item."""
    if hasattr(item, "model_dump"):
        d = item.model_dump()
    elif isinstance(item, dict):
        d = item
    else:
        return ""
    content = d.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for piece in content:
            if isinstance(piece, dict):
                t = piece.get("text")
                if t:
                    parts.append(str(t))
        return "".join(parts)
    return ""


def _responses_input_to_langchain(input_items: list[Any]) -> list[Any]:
    """Convert ResponsesAgentRequest.input to a langchain BaseMessage list."""
    from langchain_core.messages import (
        AIMessage,
        HumanMessage,
        SystemMessage,
        ToolMessage,
    )

    out: list[Any] = []
    for item in input_items:
        d = _input_item_dict(item)
        item_type = d.get("type")

        # Function-call echo items carry no ``role``; map them to an assistant
        # AIMessage with reconstructed tool_calls so the following
        # function_call_output (ToolMessage) isn't orphaned.
        if item_type == "function_call":
            call_id = str(d.get("call_id") or d.get("id") or "")
            out.append(
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": d.get("name", ""),
                            "args": _coerce_args(d.get("arguments")),
                            "id": call_id,
                        }
                    ],
                )
            )
            continue
        if item_type == "function_call_output":
            out.append(
                ToolMessage(
                    content=_function_call_output_text(d),
                    tool_call_id=str(d.get("call_id") or d.get("tool_call_id") or ""),
                )
            )
            continue

        role = _input_item_role(item)
        content = _input_item_content(item)
        if role == "system":
            out.append(SystemMessage(content=content))
        elif role == "assistant":
            out.append(AIMessage(content=content))
        elif role == "tool":
            out.append(
                ToolMessage(
                    content=content,
                    tool_call_id=str(d.get("tool_call_id") or d.get("call_id") or ""),
                )
            )
        else:
            # Default to user — Responses input is human turns by convention.
            out.append(HumanMessage(content=content))
    return out


def _input_item_dict(item: Any) -> dict[str, Any]:
    """Normalize a Responses input item (pydantic model or dict) to a dict."""
    if hasattr(item, "model_dump"):
        return item.model_dump()
    if isinstance(item, dict):
        return item
    return {}


def _function_call_output_text(d: dict[str, Any]) -> str:
    """Best-effort plain text from a function_call_output item's ``output``."""
    output = d.get("output")
    if isinstance(output, str):
        return output
    if output is None:
        return ""
    return str(output)


def _langchain_to_output_item(msg: Any, idx: int) -> dict[str, Any]:
    """Convert a langchain BaseMessage to a Responses output item dict.

    Dicts (not subclass instances) are used because
    ``ResponsesAgentResponse.output`` validates entries via the ``OutputItem``
    base class — passing a ``ResponseOutputMessage`` instance directly fails
    pydantic validation. Dicts go through the typed dispatcher.
    """
    from langchain_core.messages import AIMessage, ToolMessage

    msg_id = getattr(msg, "id", None) or f"msg-{idx}"
    text = _content_to_text(msg.content)

    if isinstance(msg, AIMessage) and (msg.tool_calls or []):
        # Surface tool calls as function_call items per the Responses spec.
        items: list[dict[str, Any]] = []
        if text:
            items.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "id": msg_id,
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": text, "annotations": []}
                    ],
                }
            )
        for tc in msg.tool_calls or []:
            items.append(
                {
                    "type": "function_call",
                    "call_id": tc.get("id", "") or f"call-{idx}",
                    "name": tc.get("name", ""),
                    "arguments": _json_str(tc.get("args", {})),
                    "id": f"fc-{idx}-{tc.get('id', '')}",
                }
            )
        # When we have multiple items, return them as a single "wrapper" dict
        # under the first-item key. The caller flattens via _emit.
        return {"_multi": items}

    if isinstance(msg, ToolMessage):
        return {
            "type": "function_call_output",
            "call_id": str(msg.tool_call_id or ""),
            "output": text,
        }

    # Plain assistant / system / user / fallthrough
    role = "assistant"
    if hasattr(msg, "type"):
        if msg.type == "system":
            role = "system"
        elif msg.type == "human":
            role = "user"
    return {
        "type": "message",
        "role": role,
        "id": msg_id,
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _approval_output_item(payload: Any, thread_id: str | None) -> dict[str, Any]:
    """A ResponsesAgent output message item stating a mid-turn approval ask.

    Reuses the ChatAgent prose builder keyed on ``thread_id`` (ResponsesAgent's
    convention) so the resume instruction names the right ``custom_inputs`` field.
    """
    from ._chat_agent import approval_prose  # noqa: PLC0415

    return {
        "type": "message",
        "role": "assistant",
        "id": f"appr-{uuid.uuid4().hex[:8]}",
        "status": "completed",
        "content": [
            {
                "type": "output_text",
                "text": approval_prose(payload, thread_id, key="thread_id"),
                "annotations": [],
            }
        ],
    }


def _json_str(value: Any) -> str:
    """Render ``value`` as a JSON string; safe fallback for non-serializables."""
    import json

    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, default=str)
    except Exception:
        return str(value)


def _token_text(chunk: Any) -> str:
    """Extract plain text from an LLM message chunk streamed in ``messages`` mode.

    ``stream_mode="messages"`` yields ``AIMessageChunk``s whose ``content`` is a
    string for most providers, or a list of content-block dicts (Anthropic-style)
    from which the ``text`` blocks are concatenated. Non-text chunks (e.g. tool-
    call argument deltas carry empty content) yield ``""`` and are not emitted as
    output-text deltas.
    """
    content = chunk.content
    if isinstance(content, (str, list)):
        return _content_to_text(content)
    return ""


def _flatten_output_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten ``_multi`` wrapper dicts, dropping non-emittable echoes.

    The Responses output contract only accepts assistant messages, function
    calls, and function-call outputs. Workflow agents (e.g. ``RouterAgent``)
    inject ``HumanMessage`` / system messages into the graph state when handing
    off to a sub-agent; those surface as ``role: user`` / ``role: system``
    message items, which ``ResponsesAgentStreamEvent`` rejects ("Invalid role:
    user. Must be 'assistant'."). Skip them — they are input echoes, not agent
    output.
    """
    out: list[dict[str, Any]] = []
    for item in items:
        candidates = item["_multi"] if isinstance(item, dict) and "_multi" in item else [item]
        for c in candidates:
            if (
                isinstance(c, dict)
                and c.get("type") == "message"
                and c.get("role") not in (None, "assistant")
            ):
                continue
            out.append(c)
    return out


# ---------------------------------------------------------------------------
# ConversationStore helpers (thread_id convention)
# ---------------------------------------------------------------------------


def _load_or_create_conversation(
    store: ConversationStore | None,
    custom_inputs: dict[str, Any] | None,
    agent_id: str | None = None,
) -> _ConvLoad | None:
    """Load or create the conversation keyed by ``custom_inputs.thread_id``.

    Apps convention: the per-conversation key is ``thread_id`` (cf. the Model
    Serving ``session_id`` convention used by ``_chat_agent.py``). Both are
    plumbed through ``custom_inputs`` so the ConversationStore handles them.

    On failure the agent degrades to sessionless rather than blocking the response.

    :param store: The conversation store, or ``None`` for no-op.
    :param custom_inputs: Per-request custom inputs, e.g.
        ``{"thread_id": "my_conv_id"}``.
    :param agent_id: Agent identifier bound on conversation creation,
        e.g. ``"my-agent"``. Readers that filter by agent (the dev-UI
        History panel) only see conversations bound to their agent —
        creating without it makes the conversation invisible to them.
    :returns: A :class:`_ConvLoad` on success; ``None`` otherwise.
    """
    if store is None or not custom_inputs:
        return None
    conv_id = custom_inputs.get("thread_id") or custom_inputs.get("session_id")
    if not conv_id:
        return None
    try:
        existing = store.get_conversation(conv_id)
        is_new = existing is None
        if is_new:
            store.create_conversation(id=conv_id, agent_id=agent_id)
    except Exception as exc:
        # Can't resolve the conversation key → degrade to a sessionless turn.
        logger.warning(
            "_load_or_create_conversation(%s) degraded to sessionless: %s", conv_id, exc
        )
        return None
    # History load is separate: a transient list_items failure must NOT lose the
    # turn (#488). Keep the resolved conv_id so this turn still persists — it just
    # runs without prior context for this one turn — instead of returning None
    # (which no-ops the persist and drops the whole exchange permanently).
    try:
        # Replay the MOST RECENT items, not the oldest: order="desc" returns
        # newest-first, so a long conversation sees its recent turns instead of
        # freezing on ancient history. Reverse back to chronological order; a
        # function_call_output orphaned at the older edge is dropped downstream.
        page = store.list_items(conv_id, order="desc", limit=10_000)
        items = list(reversed(page.data))
    except Exception as exc:
        logger.warning(
            "_load_or_create_conversation(%s): history unavailable this turn "
            "(turn still persisted, runs without prior context): %s", conv_id, exc
        )
        items = []
    return _ConvLoad(conversation_id=conv_id, items=items, is_new=is_new)


def _conv_items_to_lc_messages(items: list[ConversationItem]) -> list[Any]:
    """Convert ConversationStore items to langchain BaseMessages for history replay.

    Consecutive ``function_call`` items sharing the same ``response_id`` are
    coalesced into a single AIMessage so the LLM sees properly paired
    tool_call/tool_result sequences.

    :param items: Ascending-ordered ConversationItems from the store.
    :returns: A list of langchain BaseMessage objects.
    """
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

    # Drop any tool result whose function_call was never stored (e.g. an approval
    # turn's tool-call lived only in a since-gone checkpointer) — an orphaned tool
    # message replays as a tool_result with no matching call and the LLM rejects it.
    items = drop_orphaned_tool_outputs(items)

    result: list[Any] = []
    i = 0
    while i < len(items):
        item = items[i]
        if item.type == "message":
            data: MessageData = item.data  # type: ignore[assignment]
            text = "".join(
                b.get("text", "") for b in data.content
                if isinstance(b, dict) and "text" in b
            )
            if data.role == "user":
                result.append(HumanMessage(content=text))
            else:
                result.append(AIMessage(content=text))
            i += 1
        elif item.type == "function_call":
            # Coalesce consecutive function_call items with the same response_id
            # into one AIMessage with tool_calls, to avoid orphaned ToolMessages.
            current_rid = item.response_id
            tool_calls: list[dict[str, Any]] = []
            while (
                i < len(items)
                and items[i].type == "function_call"
                and items[i].response_id == current_rid
            ):
                fc: FunctionCallData = items[i].data  # type: ignore[assignment]
                tool_calls.append({
                    "name": fc.name,
                    "args": _coerce_args(fc.arguments),
                    "id": fc.call_id,
                })
                i += 1
            result.append(AIMessage(content="", tool_calls=tool_calls))
        elif item.type == "function_call_output":
            fco: FunctionCallOutputData = item.data  # type: ignore[assignment]
            result.append(ToolMessage(content=fco.output, tool_call_id=fco.call_id))
            i += 1
        elif item.type == "compaction":
            # Replay the summary in place of the items it covers (the covered
            # items were already dropped by collapse_compaction upstream).
            compaction: CompactionData = item.data  # type: ignore[assignment]
            result.append(SystemMessage(content=f"{SUMMARY_PREFIX}\n{compaction.summary}"))
            i += 1
        else:
            i += 1  # skip reasoning, native_tool
    return result


def _maybe_compact_conv_items(
    agent: Any,
    store: ConversationStore | None,
    conv_id: str | None,
    items: list[ConversationItem],
    model_name: str,
    *,
    replay_active: bool,
) -> list[ConversationItem]:
    """Layered compaction stage 2 for the replayed history (#1403).

    Collapses covered items onto the latest stored compaction summary; when
    the replayed prompt would still exceed the agent's
    ``context_window_tokens`` after stage-1 clearing, summarizes the older
    turns into a new stored ``compaction`` item. Summarization is skipped
    when a checkpointer owns the transcript (``replay_active=False``) —
    history is not replayed in that mode.
    """
    if not items or store is None or conv_id is None:
        return items
    budget = getattr(agent, "_context_window_tokens", None) if replay_active else None
    return maybe_compact_history(
        items,
        budget=budget,
        instructions=getattr(agent, "_instructions", None),
        to_messages=_conv_items_to_lc_messages,
        model_factory=lambda: _build_chat_databricks(model_name),
        model_name=model_name,
        append=lambda item: store.append(conv_id, [item])[0],
    )


def _coerce_args(arguments: Any) -> dict[str, Any]:
    """Coerce a tool-call ``arguments`` value to the dict langchain requires.

    The Responses contract carries function-call ``arguments`` as a JSON
    string; langchain ``AIMessage.tool_calls[*].args`` validates as a dict and
    raises on a string. Parse JSON strings; fall back to an empty dict for
    unparseable / non-dict values rather than crashing the whole conversion.

    :param arguments: Raw arguments value from a function call, either a dict
        or a JSON string, e.g. ``'{"query": "hello"}'``.
    :returns: A dict of parsed arguments, e.g. ``{"query": "hello"}``.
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


def _resp_item_to_new_conv_items(
    item: Any,
    model: str,
    response_id: str,
) -> list[NewConversationItem]:
    """Convert a single Responses API item to NewConversationItem objects.

    Handles message, function_call, and function_call_output item types.
    Items that cannot be converted (unknown types) are skipped with a warning.

    :param item: A Responses API item — either a Pydantic model with
        ``model_dump()`` or a plain dict.
    :param model: The model/endpoint name, e.g. ``"databricks-claude-sonnet-4-6"``.
        Required for assistant-role and function_call items.
    :param response_id: Logical turn ID linking input and output items,
        e.g. ``"turn_abc123"``.
    :returns: A list of :class:`NewConversationItem` objects.
    """
    d: dict[str, Any] = item.model_dump() if hasattr(item, "model_dump") else dict(item)
    item_type = d.get("type", "")

    if item_type == "function_call":
        return [NewConversationItem(
            type="function_call",
            response_id=response_id,
            data=FunctionCallData(
                agent=model,
                name=d.get("name") or "",
                arguments=d.get("arguments") or "{}",
                call_id=d.get("call_id") or "",
            ),
        )]

    if item_type == "function_call_output":
        return [NewConversationItem(
            type="function_call_output",
            response_id=response_id,
            data=FunctionCallOutputData(
                call_id=d.get("call_id") or "",
                output=str(d.get("output") or ""),
            ),
        )]

    if item_type == "message":
        role = d.get("role", "user")
        if role not in ("user", "assistant"):
            logger.warning(
                "Skipping Responses message item with unsupported role %r", role
            )
            return []
        content_raw = d.get("content", "")
        if isinstance(content_raw, list):
            text = "".join(
                str(p.get("text", "")) for p in content_raw if isinstance(p, dict)
            )
        else:
            text = str(content_raw)
        content_type = "output_text" if role == "assistant" else "input_text"
        return [NewConversationItem(
            type="message",
            response_id=response_id,
            data=MessageData(
                role=role,  # type: ignore[arg-type]
                content=[{"type": content_type, "text": text}],
                agent=model if role == "assistant" else None,
            ),
        )]

    return []


def _persist_conv_turn(
    store: ConversationStore | None,
    conv_id: str | None,
    *,
    input_items: list[Any],
    output_items: list[Any],
    model: str,
    response_id: str,
    is_new: bool = False,
) -> None:
    """Append Responses API input and output items to the ConversationStore.

    On failure the turn is silently dropped rather than crashing the response.

    :param store: The conversation store, or ``None`` for no-op.
    :param conv_id: The conversation id to append to, or ``None`` for no-op.
    :param input_items: Responses API input items for this turn.
    :param output_items: Responses API output items generated this turn.
    :param model: Model/endpoint name, e.g. ``"databricks-claude-sonnet-4-6"``.
    :param response_id: Logical turn ID linking input and output items.
    :param is_new: ``True`` when the conversation was just created. When set,
        a title is synthesized from the first user message and persisted via
        ``update_conversation``.
    """
    if store is None or conv_id is None:
        return
    all_items = list(input_items) + list(output_items)
    new_items = [
        ci
        for it in all_items
        for ci in _resp_item_to_new_conv_items(it, model, response_id)
    ]
    try:
        store.append(conv_id, new_items)
        if is_new:
            user_item = next(
                (it for it in new_items
                 if it.type == "message" and isinstance(it.data, MessageData)
                 and it.data.role == "user"),
                None,
            )
            if user_item is not None and isinstance(user_item.data, MessageData):
                title = synthesize_conversation_title(user_item.data.content)
                if title:
                    store.update_conversation(conv_id, title=title)
    except Exception as exc:
        logger.warning(
            "_persist_conv_turn(%s) failed — turn not saved: %s", conv_id, exc
        )


# ---------------------------------------------------------------------------
# Executor-seam helpers (Phase C)
# ---------------------------------------------------------------------------


def _lc_to_openai_messages(messages: list["BaseMessage"]) -> list[dict[str, Any]]:
    """Convert LangChain ``BaseMessage`` objects to OpenAI chat-completions dicts.

    Handles the four message types that appear in apx-agent conversation history:
    ``HumanMessage`` (``type="human"``), ``AIMessage`` (``type="ai"``),
    ``ToolMessage`` (``type="tool"``), and ``SystemMessage`` (``type="system"``).
    All other types fall back to ``role="user"``.

    :param messages: A list of LangChain ``BaseMessage`` instances (or any
        objects with ``type`` and ``content`` attributes).
    :returns: A list of dicts in OpenAI chat-completions message format, e.g.
        ``[{"role": "user", "content": "Hello"}]``.
    """
    import json as _json

    result: list[dict[str, Any]] = []
    for m in messages:
        msg_type = getattr(m, "type", "human")
        content = _content_to_text(m.content)
        if msg_type == "human":
            result.append({"role": "user", "content": content})
        elif msg_type == "ai":
            tool_calls = getattr(m, "tool_calls", None) or []
            if tool_calls:
                tc_list = [
                    {
                        "id": tc.get("id", ""),
                        "type": "function",
                        "function": {
                            "name": tc.get("name", ""),
                            "arguments": _json.dumps(tc.get("args", {})),
                        },
                    }
                    for tc in tool_calls
                ]
                result.append(
                    {
                        "role": "assistant",
                        "content": content if content else " ",
                        "tool_calls": tc_list,
                    }
                )
            else:
                result.append({"role": "assistant", "content": content})
        elif msg_type == "tool":
            result.append(
                {
                    "role": "tool",
                    "tool_call_id": str(getattr(m, "tool_call_id", "") or ""),
                    "content": content,
                }
            )
        elif msg_type == "system":
            result.append({"role": "system", "content": content})
        else:
            result.append({"role": "user", "content": content})
    return result


def _run_executor_sync(executor: Any, messages: list[dict[str, Any]]) -> list[Any]:
    """Run *executor.run_turn()* synchronously in an isolated event loop.

    Launches a :class:`~concurrent.futures.ThreadPoolExecutor` thread that owns
    a fresh asyncio event loop via :func:`asyncio.run`.  This prevents
    ``RuntimeError: This event loop is already running`` when called from a
    synchronous function inside an async WSGI/ASGI server (e.g. MLflow's
    ``AgentServer`` backed by uvicorn).

    :param executor: An :class:`~apx_agent._executor.Executor` instance whose
        ``run_turn`` async generator will be drained.
    :param messages: Conversation messages in OpenAI chat-completions format,
        e.g. ``[{"role": "user", "content": "Hello"}]``.
    :returns: A list of :class:`~apx_agent._executor.ExecutorEvent` objects
        collected from the full turn, ending with
        :class:`~apx_agent._executor.TurnComplete` or
        :class:`~apx_agent._executor.ExecutorError`.
    """
    import asyncio
    import concurrent.futures

    async def _collect() -> list[Any]:
        return [e async for e in executor.run_turn(messages, [], "", None)]

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _collect()).result()


def _executor_events_to_items(events: list[Any]) -> list[dict[str, Any]]:
    """Convert :class:`~apx_agent._executor.ExecutorEvent` objects to Responses output items.

    Maps the executor's streaming events to the structured output-item dicts
    expected by ``ResponsesAgentResponse.output``:

    - :class:`~apx_agent._executor.TextChunk` — text is accumulated and emitted
      as a ``message`` item when followed by a tool call or at
      :class:`~apx_agent._executor.TurnComplete`.
    - :class:`~apx_agent._executor.ToolCallRequest` — flushes any accumulated
      text first, then emits a ``function_call`` item.
    - :class:`~apx_agent._executor.ToolCallComplete` — emits a
      ``function_call_output`` item.
    - :class:`~apx_agent._executor.TurnComplete` — flushes remaining text; if
      no :class:`~apx_agent._executor.TextChunk` events were seen in this
      round, uses ``TurnComplete.response`` as the final message text.
    - :class:`~apx_agent._executor.ExecutorError` — raises :exc:`RuntimeError`.

    :param events: A flat list of executor events from one turn, as returned by
        :func:`_run_executor_sync`.
    :returns: A list of output-item dicts in the ``message``, ``function_call``,
        and ``function_call_output`` shapes accepted by
        ``ResponsesAgentResponse.output``.
    :raises RuntimeError: If any event is an
        :class:`~apx_agent._executor.ExecutorError`.
    """
    import json as _json

    from ._executor import (
        ExecutorError,
        TextChunk,
        ToolCallComplete,
        ToolCallRequest,
        TurnComplete,
    )

    output_items: list[dict[str, Any]] = []
    text_parts: list[str] = []
    item_index = 0

    def _flush_text() -> bool:
        """Emit accumulated text as a message item; return True if text was flushed."""
        nonlocal text_parts, item_index
        text = "".join(text_parts)
        text_parts = []
        if not text:
            return False
        output_items.append(
            {
                "type": "message",
                "role": "assistant",
                "id": f"msg-{item_index}",
                "status": "completed",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }
        )
        item_index += 1
        return True

    for event in events:
        if isinstance(event, TextChunk):
            if event.text:
                text_parts.append(event.text)
        elif isinstance(event, ToolCallRequest):
            _flush_text()
            args = event.args if event.args is not None else {}
            output_items.append(
                {
                    "type": "function_call",
                    "call_id": event.call_id or "",
                    "name": event.name or "",
                    "arguments": (
                        _json.dumps(args) if isinstance(args, dict) else str(args)
                    ),
                    "id": f"fc-{item_index}",
                }
            )
            item_index += 1
        elif isinstance(event, ToolCallComplete):
            result_val = event.result if event.error is None else event.error
            output_items.append(
                {
                    "type": "function_call_output",
                    "call_id": event.call_id or "",
                    "output": (
                        result_val
                        if isinstance(result_val, str)
                        else _json.dumps(result_val, default=str)
                    ),
                }
            )
        elif isinstance(event, TurnComplete):
            had_chunks = bool(text_parts)
            _flush_text()
            # Fallback: if no TextChunk events were received in this round, the full
            # response text lives only in TurnComplete.response.
            if not had_chunks and event.response:
                output_items.append(
                    {
                        "type": "message",
                        "role": "assistant",
                        "id": f"msg-{item_index}",
                        "status": "completed",
                        "content": [
                            {
                                "type": "output_text",
                                "text": event.response,
                                "annotations": [],
                            }
                        ],
                    }
                )
                item_index += 1
        elif isinstance(event, ExecutorError):
            raise RuntimeError(f"Executor error: {event.message}")

    return output_items


# ---------------------------------------------------------------------------
# Public compile entry point
# ---------------------------------------------------------------------------


def compile_to_responses_agent(
    agent: BaseAgent,
    *,
    model: str,
    conversation_store: ConversationStore | None = None,
    executor: str = "langgraph",
    agent_id: str | None = None,
    checkpointer: Any | None = None,
) -> CompiledResponsesAgent:
    """Compile an apx-agent ``BaseAgent`` to the Databricks Apps ResponsesAgent contract.

    Returns two plain (undecorated) functions; the caller is responsible for
    applying ``@invoke()`` / ``@stream()`` at module level in the scaffold's
    ``agent_server/agent.py``. See the module docstring for the rationale.

    Args:
        agent: The apx-agent root agent to wrap. Compiles to a LangGraph
            per-request, just like the ChatAgent path.
        model: Databricks serving endpoint name passed through to compile.
        conversation_store: Optional :class:`ConversationStore` for multi-turn
            memory. When set, the compiled functions read
            ``custom_inputs["thread_id"]`` (Apps convention) — falling back to
            ``session_id`` for symmetry — and prepend prior conversation items
            before running the agent. After the run, the new output is appended
            and persisted. When the key is absent the session machinery no-ops.
        executor: Inference backend selector.  ``"langgraph"`` (default) uses
            the existing :func:`~apx_agent._compile.compile_to_langgraph` path.
            ``"openai-compat"`` uses
            :class:`~apx_agent._claude_sdk_executor.OpenAICompatExecutor` — a
            direct OpenAI-compatible loop without LangGraph overhead.  Only
            effective when *agent* is a :class:`~apx_agent._agents.LlmAgent`;
            composite agents silently fall back to ``"langgraph"``.
        agent_id: Identifier bound to conversations created by these handlers,
            e.g. ``"my-agent"``. Pass the SAME name the reader filters by —
            the dev-UI History panel lists ``list_conversations(agent_id=
            config.name)``, so the ``[tool.apx.deploy]`` ``name`` is the
            right value. Falls back to ``agent.name`` when omitted.

    Returns:
        ``(non_streaming_fn, streaming_fn)``::

          non_streaming_fn(request: ResponsesAgentRequest) -> ResponsesAgentResponse
          streaming_fn(request: ResponsesAgentRequest)
              -> Generator[ResponsesAgentStreamEvent, None, None]

    Raises:
        NotImplementedError: if the optional mlflow >= 3.x Responses extras
            are not installed. The compile is lazy so a process that never
            calls this function won't trip the import.
    """
    _types = _import_responses_types()
    ResponsesAgentRequest = _types.request_cls
    ResponsesAgentResponse = _types.response_cls
    ResponsesAgentStreamEvent = _types.stream_event_cls

    # Snapshot for closure capture
    _agent = agent
    _model = model
    _conversation_store = conversation_store
    from ._executor_factory import resolve_executor_name  # noqa: PLC0415

    _executor_name = resolve_executor_name(executor)
    _agent_id = agent_id if agent_id is not None else getattr(agent, "_name", None)
    # Short-term memory (mirrors chat_agent_for): default a served LlmAgent to a
    # process-scoped InMemorySaver when neither a checkpointer nor a durable
    # conversation store was wired — so it remembers across turns within a
    # thread_id, in-process. Not for the openai-compat path (no LangGraph) and not
    # for composite agents (compile_to_langgraph would raise). See #329.
    _checkpointer = checkpointer
    if (
        _checkpointer is None
        and _conversation_store is None
        and _executor_name != "openai-compat"
    ):
        from ._agents import LlmAgent as _LlmAgentCp  # noqa: PLC0415

        if isinstance(_agent, _LlmAgentCp):
            from langgraph.checkpoint.memory import InMemorySaver  # noqa: PLC0415

            _checkpointer = InMemorySaver()
            logger.info(
                "Short-term memory: in-process (InMemorySaver) for ResponsesAgent "
                "%r — per-replica, resets on restart. Configure "
                "session= on the agent for durable memory.",
                _agent_id,
            )

    # -----------------------------------------------------------------------
    # Non-streaming
    # -----------------------------------------------------------------------

    def non_streaming(request: Any) -> Any:
        """``@invoke()`` handler — non-streaming ResponsesAgent endpoint."""
        if not isinstance(request, ResponsesAgentRequest):
            # Accept dict for easier testing; coerce via pydantic.
            request = ResponsesAgentRequest(**dict(request))

        # Idempotent, never-raises: ensure the in-process trace-capture
        # SpanProcessor is attached to the live provider so the dev-UI Trace
        # detail can serve this run from memory (FEVM blob egress is blocked).
        from ._trace_store import ensure_capture_processor
        ensure_capture_processor()

        custom_inputs: dict[str, Any] = dict(request.custom_inputs or {})
        # #491: scope the session/thread key by the OBO principal before it keys
        # the conversation and checkpoint thread (covers both derivations below).
        # Tenant mode: resolve the tenant from trusted request context (or
        # refuse) before it scopes the session key.
        tenant_id = _request_tenant_id(_agent, custom_inputs)
        custom_inputs = _scope_session_by_principal(custom_inputs, tenant_id)
        # #1454: the side-channel request context rides the per-turn compile,
        # never the input items. Validated before the turn runs.
        request_context = extract_request_context(custom_inputs, agent=_agent)
        conv = _load_or_create_conversation(_conversation_store, custom_inputs, agent_id=_agent_id)
        conv_id = conv.conversation_id if conv is not None else None
        conv_items = conv.items if conv is not None else []

        effective_model = _resolve_model(_model)
        user_token_provided = bool(
            _peek_user_token(custom_inputs)
        )

        with continue_trace_from_headers(_request_headers()), safe_span(
            "ApxResponsesAgent.invoke",
            span_type="AGENT",
            inputs={"input": [str(i) for i in request.input]},
            attributes={
                AuditAttrs.OPERATION: "invoke",
                AuditAttrs.AGENT_NAME: _agent_id,
                AuditAttrs.MODEL_ENDPOINT: effective_model,
                AuditAttrs.MODEL_INPUT_MESSAGES: len(request.input),
                AuditAttrs.USER_TOKEN_PROVIDED: user_token_provided,
                AuditAttrs.SESSION_ID: conv_id,
                AuditAttrs.MODEL_STREAMING: False,
            },
        ) as span:
            # Harness version + version-correlation are automatic via safe_span
            # defaults on AGENT spans. set_trace_session below stays explicit —
            # it prefers thread_id, resolved after span entry.
            auth = _resolve_ws_and_headers_for_request(custom_inputs)
            set_audit_attrs(
                span,
                user_hash=user_hash(auth.headers.user_id if auth.headers else None),
            )
            user_ws, service_ws, req_headers = (
                auth.user_ws,
                auth.service_ws,
                auth.headers,
            )
            tenant = _open_request_tenant(_agent, tenant_id, service_ws)

            # Short-term memory: when a checkpointer is active + a thread key is
            # present, it owns the transcript — send only the new turn (no
            # history prepend) and key state by thread_id. See #329.
            thread_id = custom_inputs.get("thread_id") or custom_inputs.get("session_id")
            set_trace_session(span, thread_id or conv_id)
            # #1406: the response id carries the turn's trace id, so a trace is
            # findable from a response. Untraced turns fall back to a random id
            # (legacy shape). Stamped on the trace so the id is recorded even
            # when the turn continued an inbound trace.
            resp_id = response_id_for_current_trace() or f"resp-{uuid.uuid4().hex[:12]}"
            set_span_attribute(span, AuditAttrs.RESPONSE_ID, resp_id)
            set_trace_tags({AuditAttrs.RESPONSE_ID: resp_id})
            cp: Any = _checkpointer if thread_id else None
            lg_config = {"configurable": {"thread_id": thread_id}} if cp else None

            conv_items = _maybe_compact_conv_items(
                _agent, _conversation_store, conv_id, conv_items, effective_model,
                replay_active=cp is None,
            )
            lc_history = _conv_items_to_lc_messages(conv_items)
            lc_input = with_input_data_parts(
                _responses_input_to_langchain(list(request.input)), custom_inputs,
            )
            graph_input = lc_input if cp else lc_history + lc_input

            structured_output: dict[str, Any] = {}
            # The openai-compat executor binds no per-tenant client.
            _use_sdk = _executor_name == "openai-compat" and tenant is None
            if _use_sdk:
                from ._agents import LlmAgent as _LlmAgent
                if not isinstance(_agent, _LlmAgent):
                    logger.warning(
                        "executor='openai-compat' is only supported for LlmAgent; "
                        "falling back to langgraph for %s",
                        type(_agent).__name__,
                    )
                    _use_sdk = False
            if _use_sdk:
                from ._executor_factory import governance_guards_present
                if _gov := governance_guards_present(_agent):
                    logger.warning(
                        "executor='openai-compat' cannot enforce configured "
                        "governance (%s); using the governed langgraph path so "
                        "before_tool/before_model guards and input/output "
                        "guardrails are not silently bypassed.",
                        _gov,
                    )
                    _use_sdk = False

            if _use_sdk:
                from ._agents import LlmAgent as _LlmAgent
                from ._claude_sdk_executor import OpenAICompatExecutor as _CSE
                # Guaranteed by the guard above (_use_sdk is set False unless
                # _agent is an LlmAgent); narrows _agent for the type checker.
                assert isinstance(_agent, _LlmAgent)
                _sdk_exec = _CSE(
                    model=effective_model,
                    tools=list(_agent._tool_fns),
                    instructions=_agent._instructions,
                    ws=user_ws,
                )
                events = _run_executor_sync(_sdk_exec, _lc_to_openai_messages(graph_input))
                output_items = _executor_events_to_items(events)
            else:
                with safe_span(
                    "compile_to_langgraph",
                    span_type="CHAIN",
                    attributes={AuditAttrs.MODEL_ENDPOINT: effective_model},
                ):
                    graph = compile_to_langgraph(
                        _agent,
                        ws=user_ws,
                        service_ws=service_ws,
                        model=effective_model,
                        headers=req_headers,
                        request=request,
                        **({"request_context": request_context}
                           if request_context is not None else {}),
                        **({"tenant": tenant} if tenant is not None else {}),
                        **({"checkpointer": cp} if cp else {}),
                    )
                from ._graph_turn import run_graph_turn

                resume = _resume_decision(custom_inputs) if lg_config else None
                if resume is not None:
                    set_audit_attrs(span, approval_decision=str(resume))
                turn = run_graph_turn(
                    graph, _agent, graph_input, config=lg_config, resume=resume,
                    read_interrupt=_pending_interrupt,
                )

                # Mid-turn approval: a gated tool suspended the run → return an
                # approval-required response (tool NOT run) before persisting.
                paused = turn.approval_required
                if paused is not None:
                    response = ResponsesAgentResponse(
                        id=resp_id,
                        output=[_approval_output_item(paused, thread_id)],
                        custom_outputs={"approval_required": paused},
                    )
                    set_span_outputs(span, response.model_dump())
                    # Persist the user's input (+ title) on the approval turn;
                    # the tool result + answer are appended on resume. Without
                    # this the prompt is lost when the turn pauses.
                    if conv_id is not None:
                        _persist_conv_turn(
                            _conversation_store,
                            conv_id,
                            input_items=list(request.input),
                            output_items=[],
                            model=effective_model,
                            response_id=str(uuid.uuid4()),
                            is_new=conv.is_new if conv is not None else False,
                        )
                    return response

                new_lc = turn.messages
                raw_items = [_langchain_to_output_item(m, i) for i, m in enumerate(new_lc)]
                output_items = _flatten_output_items(raw_items)
                structured_output = output_data_parts(new_lc)

            response = ResponsesAgentResponse(
                id=resp_id,
                output=output_items,
                custom_outputs=structured_output or None,
            )
            set_span_outputs(span, response.model_dump())

            if conv_id is not None:
                response_id = str(uuid.uuid4())
                _persist_conv_turn(
                    _conversation_store,
                    conv_id,
                    # On resume the client resends the original input, but it was
                    # already persisted on the pause turn (and Command(resume) is
                    # fed, not the messages). Persist empty input here to avoid
                    # double-writing the prompt (#375).
                    input_items=[] if resume is not None else list(request.input),
                    output_items=output_items,
                    model=effective_model,
                    response_id=response_id,
                    is_new=conv.is_new if conv is not None else False,
                )

            return response

    non_streaming.__doc__ = (
        "ResponsesAgent non-streaming handler compiled from "
        f"apx-agent {type(agent).__name__}. Apply ``@invoke()`` at module level."
    )

    # -----------------------------------------------------------------------
    # Streaming
    # -----------------------------------------------------------------------

    def streaming(request: Any) -> Generator[Any, None, None]:
        """``@stream()`` handler — streaming ResponsesAgent endpoint.

        Emits one ``response.output_item.done`` event per langchain message
        produced by the graph, followed by a terminal ``response.completed``
        event carrying the full response. This is the contract documented in
        the MLflow Responses streaming guide.
        """
        if not isinstance(request, ResponsesAgentRequest):
            request = ResponsesAgentRequest(**dict(request))

        # See non_streaming — idempotent capture-processor install (never raises).
        from ._trace_store import ensure_capture_processor
        ensure_capture_processor()

        custom_inputs: dict[str, Any] = dict(request.custom_inputs or {})
        # #491: scope the session/thread key by the OBO principal before it keys
        # the conversation and checkpoint thread (covers both derivations below).
        # Tenant mode: resolve the tenant from trusted request context (or
        # refuse) before it scopes the session key.
        tenant_id = _request_tenant_id(_agent, custom_inputs)
        custom_inputs = _scope_session_by_principal(custom_inputs, tenant_id)
        # #1454: see invoke — validated once, rides the per-turn compile.
        request_context = extract_request_context(custom_inputs, agent=_agent)
        conv = _load_or_create_conversation(_conversation_store, custom_inputs, agent_id=_agent_id)
        conv_id = conv.conversation_id if conv is not None else None
        conv_items = conv.items if conv is not None else []
        effective_model = _resolve_model(_model)
        user_token_provided = bool(_peek_user_token(custom_inputs))

        with continue_trace_from_headers(_request_headers()), safe_span(
            "ApxResponsesAgent.stream",
            span_type="AGENT",
            inputs={"input": [str(i) for i in request.input]},
            attributes={
                AuditAttrs.OPERATION: "stream",
                AuditAttrs.AGENT_NAME: _agent_id,
                AuditAttrs.MODEL_ENDPOINT: effective_model,
                AuditAttrs.MODEL_INPUT_MESSAGES: len(request.input),
                AuditAttrs.USER_TOKEN_PROVIDED: user_token_provided,
                AuditAttrs.SESSION_ID: conv_id,
                AuditAttrs.MODEL_STREAMING: True,
            },
        ) as span:
            # Harness version + version-correlation are automatic via safe_span
            # defaults on AGENT spans. set_trace_session below stays explicit —
            # it prefers thread_id, resolved after span entry.
            auth = _resolve_ws_and_headers_for_request(custom_inputs)
            set_audit_attrs(
                span,
                user_hash=user_hash(auth.headers.user_id if auth.headers else None),
            )
            user_ws, service_ws, req_headers = (
                auth.user_ws,
                auth.service_ws,
                auth.headers,
            )
            tenant = _open_request_tenant(_agent, tenant_id, service_ws)

            # Short-term memory (see non-streaming): checkpointer active + thread
            # key → send only the new turn, key state by thread_id. The stream's
            # "updates" mode yields only new messages, so no slice fix is needed.
            thread_id = custom_inputs.get("thread_id") or custom_inputs.get("session_id")
            set_trace_session(span, thread_id or conv_id)
            # #1406: response id carries the turn's trace id (see non-streaming).
            resp_id = response_id_for_current_trace() or f"resp-{uuid.uuid4().hex[:12]}"
            set_span_attribute(span, AuditAttrs.RESPONSE_ID, resp_id)
            set_trace_tags({AuditAttrs.RESPONSE_ID: resp_id})
            cp: Any = _checkpointer if thread_id else None
            lg_config = {"configurable": {"thread_id": thread_id}} if cp else None

            conv_items = _maybe_compact_conv_items(
                _agent, _conversation_store, conv_id, conv_items, effective_model,
                replay_active=cp is None,
            )
            lc_history = _conv_items_to_lc_messages(conv_items)
            lc_input = with_input_data_parts(
                _responses_input_to_langchain(list(request.input)), custom_inputs,
            )
            graph_input = lc_input if cp else lc_history + lc_input

            # The openai-compat executor binds no per-tenant client.
            _use_sdk = _executor_name == "openai-compat" and tenant is None
            if _use_sdk:
                from ._agents import LlmAgent as _LlmAgent
                if not isinstance(_agent, _LlmAgent):
                    logger.warning(
                        "executor='openai-compat' is only supported for LlmAgent; "
                        "falling back to langgraph for %s",
                        type(_agent).__name__,
                    )
                    _use_sdk = False
            if _use_sdk:
                from ._executor_factory import governance_guards_present
                if _gov := governance_guards_present(_agent):
                    logger.warning(
                        "executor='openai-compat' cannot enforce configured "
                        "governance (%s); using the governed langgraph path so "
                        "before_tool/before_model guards and input/output "
                        "guardrails are not silently bypassed.",
                        _gov,
                    )
                    _use_sdk = False

            output_items: list[dict[str, Any]] = []
            output_index = 0
            structured_output: dict[str, Any] = {}

            if _use_sdk:
                from ._agents import LlmAgent as _LlmAgent
                from ._claude_sdk_executor import OpenAICompatExecutor as _CSE
                # Guaranteed by the guard above (_use_sdk is set False unless
                # _agent is an LlmAgent); narrows _agent for the type checker.
                assert isinstance(_agent, _LlmAgent)
                _sdk_exec = _CSE(
                    model=effective_model,
                    tools=list(_agent._tool_fns),
                    instructions=_agent._instructions,
                    ws=user_ws,
                )
                events = _run_executor_sync(_sdk_exec, _lc_to_openai_messages(graph_input))
                output_items = _executor_events_to_items(events)
                for item in output_items:
                    yield ResponsesAgentStreamEvent(
                        type="response.output_item.done",
                        item=item,
                        output_index=output_index,
                    )
                    output_index += 1
            else:
                graph = compile_to_langgraph(
                    _agent,
                    ws=user_ws,
                    service_ws=service_ws,
                    model=effective_model,
                    headers=req_headers,
                    request=request,
                    **({"request_context": request_context}
                       if request_context is not None else {}),
                    **({"tenant": tenant} if tenant is not None else {}),
                    **({"checkpointer": cp} if cp else {}),
                )
                # Session budget (#768): refuse before running if already over.
                # Key cross-turn persistence on `cp` (checkpointer), not lg_config.
                budget_cap = cap_for(_agent)
                usd_cap = usd_cap_for(_agent)
                budget_config = lg_config if cp is not None else None
                budget_prior = (
                    enforce_before_turn(graph, budget_config, budget_cap, usd_cap=usd_cap)
                    if budget_cap is not None or usd_cap is not None
                    else 0
                )
                turn_lc_messages: list[Any] = []
                # Approval resume: a checkpointed thread resends
                # {"resume": <decision>} to continue from the paused tool call.
                resume = _resume_decision(custom_inputs) if lg_config else None
                if resume is not None:
                    set_audit_attrs(span, approval_decision=str(resume))
                    from langgraph.types import Command  # noqa: PLC0415
                    stream_input: Any = Command(resume=resume)
                else:
                    stream_input = {"messages": graph_input}
                from ._app_state import graph_input_with_app_state  # noqa: PLC0415

                stream_input = graph_input_with_app_state(_agent, stream_input)
                # Combined stream: "messages" surfaces LLM token chunks (emitted
                # as response.output_text.delta for true word-by-word streaming),
                # "updates" surfaces completed graph steps (kept as the existing
                # response.output_item.done events for tool-call/step surfacing).
                # Clients correlate deltas to their done item via item_id (the
                # langchain message id, shared by a message's chunks and its final
                # assembled message). subgraphs=True (#1450): nested members
                # stream live under their own namespace; the outer graph's
                # per-member completion update replays those messages, so echo
                # updates are skipped and control-flow messages never surface.
                # Budget accounting keeps the outer-updates view, unchanged.
                subgraphs = streams_live(_agent)
                echoes: list[tuple[str, ...]] = []
                for item in graph.stream(
                    stream_input,
                    stream_mode=["updates", "messages", "custom"],
                    subgraphs=subgraphs,
                    **({"config": lg_config} if lg_config else {}),
                ):
                    namespace, mode, data = turn_event(item, subgraphs)
                    note_namespace(echoes, namespace)
                    if mode == "messages":
                        msg_chunk = data[0] if isinstance(data, tuple) else data
                        if is_control_flow_message(msg_chunk):
                            continue
                        delta = _token_text(msg_chunk)
                        if delta:
                            # Mirror _langchain_to_output_item's id fallback so a
                            # chunk without an id still correlates to its done item.
                            item_id = msg_chunk.id or f"msg-{output_index}"
                            yield ResponsesAgentStreamEvent(
                                type="response.output_text.delta",
                                delta=delta,
                                item_id=item_id,
                                output_index=output_index,
                                content_index=0,
                            )
                        continue
                    if mode == "custom":
                        # Per-step agent start/completed events (#1468, #1480):
                        # new event types clients that ignore them never see.
                        if isinstance(data, dict):
                            if data.get("type") == "step_completed":
                                yield ResponsesAgentStreamEvent.model_validate(
                                    {"type": "response.apx_step_completed", "step_completed": data}
                                )
                            else:
                                yield ResponsesAgentStreamEvent.model_validate(
                                    {"type": "response.apx_step_started", "step_started": data}
                                )
                        continue
                    if not isinstance(data, dict):
                        continue
                    for node_name, node_output in data.items():
                        if not isinstance(node_output, dict):
                            continue
                        echo = is_completion_echo(echoes, namespace, node_name)
                        for lc_msg in node_output.get("messages", []) or []:
                            if not namespace:
                                turn_lc_messages.append(lc_msg)
                            if echo or is_control_flow_message(lc_msg):
                                continue
                            raw = _langchain_to_output_item(lc_msg, output_index)
                            for item in _flatten_output_items([raw]):
                                output_items.append(item)
                                yield ResponsesAgentStreamEvent(
                                    type="response.output_item.done",
                                    item=item,
                                    output_index=output_index,
                                )
                                output_index += 1

                # Mid-turn approval: a gated tool suspended the run → surface the
                # ask (done item + completed event carrying the payload). The tool
                # has NOT run; only the user's input is persisted here (the tool
                # result + answer are appended on resume).
                paused = _pending_interrupt(graph, lg_config)
                if paused is not None:
                    # Count the model tokens spent up to the pause (#768) so a
                    # repeatedly-pausing session can't bypass the cumulative cap.
                    if budget_cap is not None or usd_cap is not None:
                        accrue_turn(
                            graph, budget_config, budget_prior, turn_lc_messages,
                            usd_cap=usd_cap, model=effective_model,
                        )
                    appr_item = _approval_output_item(paused, thread_id)
                    yield ResponsesAgentStreamEvent(
                        type="response.output_item.done",
                        item=appr_item,
                        output_index=output_index,
                    )
                    yield ResponsesAgentStreamEvent(
                        type="response.completed",
                        response={
                            "id": resp_id,
                            "object": "response",
                            "output": [appr_item],
                        },
                        custom_outputs={"approval_required": paused},
                    )
                    if conv_id is not None:
                        _persist_conv_turn(
                            _conversation_store,
                            conv_id,
                            input_items=list(request.input),
                            output_items=[],
                            model=effective_model,
                            response_id=str(uuid.uuid4()),
                            is_new=conv.is_new if conv is not None else False,
                        )
                    return

                # Session budget: add this turn's usage, persist, raise if crossed.
                if budget_cap is not None or usd_cap is not None:
                    enforce_after_turn(
                        graph, budget_config, budget_prior, turn_lc_messages, budget_cap,
                        usd_cap=usd_cap, model=effective_model,
                    )

            if not _use_sdk:
                structured_output = output_data_parts(turn_lc_messages)

            # Terminal event with the assembled response
            final_response = {
                "id": resp_id,
                "object": "response",
                "output": output_items,
            }
            yield ResponsesAgentStreamEvent(
                type="response.completed",
                response=final_response,
                custom_outputs=structured_output or None,
            )

            if conv_id is not None:
                response_id = str(uuid.uuid4())
                _persist_conv_turn(
                    _conversation_store,
                    conv_id,
                    # On resume the client resends the original input, but it was
                    # already persisted on the pause turn (and Command(resume) is
                    # fed, not the messages). Persist empty input here to avoid
                    # double-writing the prompt (#375).
                    input_items=[] if resume is not None else list(request.input),
                    output_items=output_items,
                    model=effective_model,
                    response_id=response_id,
                    is_new=conv.is_new if conv is not None else False,
                )

    streaming.__doc__ = (
        "ResponsesAgent streaming handler compiled from "
        f"apx-agent {type(agent).__name__}. Apply ``@stream()`` at module level."
    )

    return CompiledResponsesAgent(non_streaming=non_streaming, streaming=streaming)


# ---------------------------------------------------------------------------
# Internal helpers shared by both handlers
# ---------------------------------------------------------------------------


def _resolve_model(default: str) -> str:
    """Return the effective model for this request.

    Reads ``APX_AGENT_MODEL_OVERRIDE`` at runtime so operators can hot-swap
    the LLM of a deployed agent without rebuilding it.  This is a sanctioned
    exception to Design Principle 1 (Spec Self-Containment) — the override is
    deployment-scoped config set by the operator (e.g. as an App env var), never
    ambient server state.  See ``designs/DESIGN_PRINCIPLES.md`` §Sanctioned Exceptions.

    :param default: The compile-time model from the agent spec.
    :returns: ``APX_AGENT_MODEL_OVERRIDE`` if set on this endpoint, else ``default``.
    """
    import os

    return os.environ.get("APX_AGENT_MODEL_OVERRIDE") or default


def _peek_user_token(custom_inputs: dict[str, Any] | None) -> str | None:
    """Quick peek for the audit attribute — doesn't need full normalization."""
    if not custom_inputs:
        return None
    tok = custom_inputs.get("user_token")
    if tok:
        return str(tok)
    # We don't read headers here — only the runtime path does — but the audit
    # bit is conservative: only "True" if we definitely saw a token.
    return None
