"""Mount the MLflow ChatAgent ``/invocations`` route onto a FastAPI app.

This bridges apx-agent's declarative DSL to the **supported** Mosaic AI agent
serving protocol. The ``/invocations`` endpoint is what AI Playground, the
Review App, Model Serving, the dev UI, and remote peers use. There is no
separate ``/responses`` route.

Wire shape (the contract):

  POST /invocations
  {
    "messages": [{"role": "user", "content": "..."}],
    "custom_inputs": {},
    "context": {"conversation_id": "...", "user_id": "..."},
    "stream": false
  }

  The route ALSO accepts the MLflow ResponsesAgent request shape
  (``{"input": [...]}``) — the deployed Apps runtime's contract, and what
  ``RemoteDatabricksAgent._call_via_http`` posts. Such a request is mapped
  onto ``messages``, executed identically, and answered in the Responses
  reply shape (``{"output": [{"content": [{"text": ...}]}]}``) so the poster's
  parser works unchanged (#438). A body with NEITHER key is a 422 — never a
  silently-empty conversation.

  Response (200, application/json, non-streaming):
  {
    "messages": [{"role": "assistant", "content": "...", "id": "..."}],
    "finish_reason": null,
    "custom_outputs": {},
    "usage": {}
  }

  Response (200, text/event-stream, streaming):
  data: {<ChatAgentChunk JSON>}

  data: {<ChatAgentChunk JSON>}

  ...

OBO auth bridge:

  When running inside Databricks Apps, the proxy injects
  ``X-Forwarded-Access-Token``. If present, this route forwards it as
  ``custom_inputs["user_token"]`` (and ``DATABRICKS_HOST`` as
  ``workspace_host``), so the ChatAgent's per-request compile builds a
  user-scoped ``WorkspaceClient``. Every tool then runs as the calling user.
  This is THE seam that preserves enterprise user-scope auth across the move
  to the supported runtime.

Requires the ``eval`` extra (mlflow)::

    pip install 'apx-agent[eval]'
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

from ._agents import BaseAgent
from ._async_bridge import make_async_stream
from ._audit import (
    CONVERSATION_HEADER,
    TRACEPARENT_HEADER,
    AuditAttrs,
    sampled_traceparent,
    stamp_caller_correlation,
    valid_conversation_id,
)
from ._mlflow_tracing import (
    _ACTIVE_CONVERSATION,
    current_session_id,
    safe_span,
    stamp_trace_conversation,
)

if TYPE_CHECKING:
    from ._models import AgentConfig

logger = logging.getLogger(__name__)


@contextmanager
def _inbound_request_span(
    headers: Mapping[str, str],
    *,
    name: str,
    attributes: dict[str, Any],
):
    """Open and stamp the request span for an inbound HTTP request.

    Every turn is a local root trace (#1384, #1388, #1391): the hosting proxy
    injects and rewrites ``traceparent``, and full-trace export drops any span
    with a remote parent, so a continued turn would never export. The turn is
    correlated by trace id instead — stamped only when the inbound
    ``traceparent`` is valid and sampled (#1386); an unsampled, malformed or
    missing header records nothing.

    A valid ``x-apx-conversation`` header (#1391) is bound for the turn's own
    outbound calls and stamped as the trace's ``mlflow.trace.session`` when
    the turn ends — after the inner spans, which stamp the local session as
    they run, so the conversation id wins. With no valid header the exit
    stamp re-stamps that same local session (the fallback).
    """
    conversation = valid_conversation_id(headers.get(CONVERSATION_HEADER))
    token = _ACTIVE_CONVERSATION.set(conversation)
    try:
        with safe_span(
            name,
            span_type="CHAIN",
            attributes=attributes,
        ) as span:
            traceparent = headers.get(TRACEPARENT_HEADER)
            if traceparent is not None and sampled_traceparent(traceparent):
                stamp_caller_correlation(span, headers)
            try:
                yield span
            finally:
                stamp_trace_conversation(conversation or current_session_id())
    finally:
        _ACTIVE_CONVERSATION.reset(token)


async def _traced_stream(
    *,
    headers: Mapping[str, str],
    name: str,
    attributes: dict[str, Any],
    stream_factory: Callable[[], AsyncIterator[str]],
) -> AsyncIterator[str]:
    """Keep the request span open for the stream body lifetime."""
    with _inbound_request_span(headers, name=name, attributes=attributes):
        async for item in stream_factory():
            yield item


def _last_user_text(input_items: Any, max_len: int = 120) -> str:
    """Extract the last user message text from a /responses or /invocations input."""
    if isinstance(input_items, str):
        text = input_items
    elif isinstance(input_items, list):
        text = ""
        for item in reversed(input_items):
            if not isinstance(item, dict):
                continue
            if item.get("role") not in ("user", None):
                continue
            content = item.get("content", "")
            if isinstance(content, str):
                text = content
                break
            if isinstance(content, list):
                parts = [
                    p.get("text", "")
                    for p in content
                    if isinstance(p, dict) and p.get("type") == "text"
                ]
                text = " ".join(parts).strip()
                if text:
                    break
    else:
        return ""
    text = text.strip()
    if len(text) > max_len:
        text = text[:max_len] + "…"
    return text


def _input_items_to_chat_messages(input_items: Any) -> list[dict[str, Any]]:
    """Map a Responses-shape ``input`` payload to ChatAgent ``messages`` dicts.

    Handles the two forms clients send: a bare string (one user turn) and a
    list of role/content items where content is a string or a list of
    ``{"type": ..., "text": ...}`` parts. Items without extractable text
    (function_call / reasoning items) are skipped — the ChatAgent conversation
    is the text turns.
    """
    if isinstance(input_items, str):
        return [{"role": "user", "content": input_items}]
    if not isinstance(input_items, list):
        return []
    messages: list[dict[str, Any]] = []
    for item in input_items:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, list):
            parts = [
                p["text"]
                for p in content
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            ]
            content = "\n".join(parts)
        if not isinstance(content, str) or not content:
            continue
        role = item.get("role")
        if role not in ("system", "user", "assistant"):
            role = "user"
        messages.append({"role": role, "content": content})
    return messages


def _responses_shaped_reply(response: Any) -> dict[str, Any]:
    """Re-shape a ``ChatAgentResponse`` as a ResponsesAgent-style reply.

    Callers that POSTed the Responses shape (``{"input": [...]}``) — e.g.
    ``RemoteDatabricksAgent._call_via_http`` — parse
    the last ``message`` item in ``data["output"]`` for the final assistant text
    (#438), and ``function_call`` items for control sentinels such as
    ``finish_loop`` (``_extract_remote_control``). ``custom_outputs`` carries
    data parts.
    """
    text = ""
    msg_id = "msg-0"
    calls: list[dict[str, Any]] = []
    for m in response.messages:
        if m.role != "assistant":
            continue
        for tc in m.tool_calls or []:
            calls.append({
                "type": "function_call",
                "call_id": tc.id,
                "name": tc.function.name,
                "arguments": tc.function.arguments,
            })
        if isinstance(m.content, str) and m.content:
            text = m.content
            if m.id:
                msg_id = m.id
    reply: dict[str, Any] = {
        "output": [
            *calls,
            {
                "type": "message",
                "role": "assistant",
                "id": msg_id,
                "status": "completed",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            },
        ]
    }
    if response.custom_outputs:
        reply["custom_outputs"] = response.custom_outputs
    return reply


def mount_invocations_route(
    app: FastAPI,
    agent: BaseAgent,
    config: "AgentConfig",
    conversation_store: Any | None = None,
    checkpointer: Any | None = None,
) -> bool:
    """Mount POST ``/invocations`` (MLflow ChatAgent protocol) onto ``app``.

    Args:
        app: The FastAPI app to mount the route onto.
        agent: The apx-agent ``BaseAgent`` to serve. Currently must be a type
            ``compile_to_langgraph`` supports (``LlmAgent``,
            ``SequentialAgent``); unsupported types raise on first request,
            not at mount.
        config: The ``AgentConfig`` — ``config.model`` is the serving endpoint
            the compiled graph uses for LLM calls.
        conversation_store: Optional ``ConversationStore`` for multi-turn memory.
            When provided, conversation history is persisted across requests keyed
            by the ``conversation_id`` in ``context``.
        checkpointer: Optional durable LangGraph checkpointer (e.g. a Lakebase
            ``PostgresSaver``). When provided it owns thread state, so a pending
            mid-turn approval survives a restart; when ``None`` the ChatAgent
            defaults to an in-process ``InMemorySaver``.

    Returns:
        ``True`` if the route was mounted; ``False`` if the ``eval`` extra
        (mlflow) is missing (warning is logged). Mounting is best-effort: a
        missing dep at startup never breaks the whole app.
    """
    try:
        from ._chat_agent import chat_agent_for
        from mlflow.types.agent import ChatAgentMessage
    except ImportError as e:
        logger.warning(
            "Cannot mount /invocations: %s. "
            "Install apx-agent[eval] to enable the MLflow ChatAgent route.",
            e,
        )
        return False

    # agent_id binds created conversations to the name agent-filtered readers
    # (dev-UI History panel) look up.
    chat_agent = chat_agent_for(
        agent,
        model=config.model,
        conversation_store=conversation_store,
        agent_id=config.name,
        checkpointer=checkpointer,
    )

    @app.post("/invocations", include_in_schema=False)
    async def invocations(request: Request) -> Any:
        try:
            body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON: {exc}")

        # Dual-shape acceptance (#438): "messages" is the native ChatAgent
        # contract; "input" is the ResponsesAgent contract the deployed Apps
        # runtime (and RemoteDatabricksAgent) speaks. Neither present is a
        # malformed request — reject it loudly rather than silently running
        # an empty conversation.
        messages_present = body.get("messages") is not None
        if not messages_present and body.get("input") is None:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Request body must carry either 'messages' (MLflow "
                    'ChatAgent shape: {"messages": [{"role": ..., '
                    "\"content\": ...}]}) or 'input' (MLflow ResponsesAgent "
                    'shape: {"input": [...]}); got neither.'
                ),
            )
        if messages_present:
            messages_raw = body["messages"]
        else:
            messages_raw = _input_items_to_chat_messages(body["input"])
        custom_inputs: dict[str, Any] = dict(body.get("custom_inputs") or {})
        stream = bool(body.get("stream", False))

        user_text = _last_user_text(messages_raw)
        if user_text:
            logger.info("[user] %s", user_text)

        # --- context.conversation_id → custom_inputs.session_id bridge ----
        # AI Playground and Model Serving send the session key in the standard
        # MLflow ChatAgent ``context`` field. The ChatAgent reads it from
        # ``custom_inputs["session_id"]``. Bridge here so multi-turn memory
        # works without callers knowing the internal key name.
        context_raw: dict[str, Any] = body.get("context") or {}
        if context_raw.get("conversation_id"):
            custom_inputs.setdefault("session_id", context_raw["conversation_id"])

        # --- OBO header bridge ---------------------------------------------
        # Unified extractor handles both runtime conventions:
        #   - custom_inputs.user_token (caller-supplied; wins)
        #   - X-Forwarded-Access-Token header (Apps runtime injection)
        # Identity keys: Apps proxy wins when present (#615).
        from ._obo import apply_obo_to_custom_inputs, extract_obo_headers

        obo = extract_obo_headers(custom_inputs=custom_inputs, headers=request.headers)
        apply_obo_to_custom_inputs(custom_inputs, obo)

        try:
            messages = [ChatAgentMessage(**m) for m in messages_raw]
        except Exception as exc:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid ChatAgentMessage in messages: {exc}",
            )

        span_attributes = {
            "http.route": "/invocations",
            AuditAttrs.AGENT_NAME: config.name,
            "apx.streaming": stream,
            "apx.user_scoped": bool(custom_inputs.get("user_token")),
            "apx.message_count": len(messages),
        }
        if stream:
            # Copy the request headers before returning; Starlette streams the
            # body after this route coroutine exits.
            request_headers = dict(request.headers)
            return StreamingResponse(
                _traced_stream(
                    headers=request_headers,
                    name="POST /invocations",
                    attributes=span_attributes,
                    stream_factory=lambda: make_async_stream(
                        lambda _req: _stream_chunks(
                            chat_agent,
                            messages,
                            custom_inputs,
                            responses_shape=not messages_present,
                            trusted_headers=request_headers,
                        )
                    )(None),
                ),
                media_type="text/event-stream",
            )

        with _inbound_request_span(
            request.headers,
            name="POST /invocations",
            attributes=span_attributes,
        ):
            from ._tenant_sql import TenantRefusedError, trusted_request_headers

            # Offload the sync agent turn to a worker thread so one slow tool
            # call doesn't freeze the event loop (and every other request).
            # to_thread copies the context, so the trusted headers ride along.
            try:
                with trusted_request_headers(request.headers):
                    response = await asyncio.to_thread(
                        chat_agent.predict, messages, custom_inputs=custom_inputs or None
                    )
            except TenantRefusedError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            if not messages_present:
                # The caller spoke Responses — answer in the shape it parses.
                return _responses_shaped_reply(response)
            return response.model_dump()

    logger.info(
        "Mounted /invocations (MLflow ChatAgent protocol) for agent %r",
        config.name,
    )
    return True


def _responses_stream_event(chunk: Any) -> dict[str, Any]:
    """One ChatAgentChunk as the Responses stream event the UIs already parse."""
    delta = chunk.delta
    role = delta.role or "assistant"
    content = delta.content or ""
    tool_calls = delta.tool_calls or []
    if role == "tool":
        return {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call_output",
                "call_id": delta.tool_call_id or delta.id or "",
                "name": delta.name,
                "output": content,
            },
        }
    if tool_calls:
        call = tool_calls[0]
        fn = call.get("function", call) if isinstance(call, dict) else {}
        return {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
                "call_id": call.get("id", "") if isinstance(call, dict) else "",
                "name": fn.get("name", ""),
                "arguments": fn.get("arguments", ""),
            },
        }
    if content:
        return {"type": "response.output_text.delta", "delta": content}
    return {
        "type": "response.output_item.done",
        "item": {"type": "message", "content": []},
    }


def _stream_chunks(
    chat_agent: Any,
    messages: list,
    custom_inputs: dict[str, Any],
    *,
    responses_shape: bool = False,
    trusted_headers: dict[str, str],
):
    """SSE generator — one ``data:`` frame per chunk.

    ChatAgent callers get ``ChatAgentChunk`` JSON. Callers that posted the
    Responses ``input`` shape get the Responses stream events the dev UI and
    root chat already parse (``response.output_text.delta``, tool items).

    A **sync** generator: it runs to completion on one worker thread (via
    :func:`~apx_agent._async_bridge.make_async_stream`) so ``predict_stream``
    never blocks the event loop and the OTel span context stays on one thread.
    """
    from ._tenant_sql import trusted_request_headers

    custom = custom_inputs or None
    try:
        # The whole generator runs on one worker thread, so the trusted
        # headers stay set for the full turn (tenant mode reads them).
        with trusted_request_headers(trusted_headers):
            for chunk in chat_agent.predict_stream(messages, custom_inputs=custom):
                payload = (
                    json.dumps(_responses_stream_event(chunk))
                    if responses_shape
                    else chunk.model_dump_json()
                )
                yield f"data: {payload}\n\n"
    except Exception as exc:
        logger.exception("Error during /invocations stream")
        # Stay within the data-only SSE contract (see module docstring): emit
        # the error as a ``data:`` frame rather than a named ``event: error``
        # frame, so consumers parsing only ``data:`` lines still observe it.
        err = json.dumps({"error": type(exc).__name__, "message": str(exc)})
        yield f"data: {err}\n\n"
