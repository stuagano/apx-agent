"""A2A v0.3.0 task-execution surface — JSON-RPC over ``POST /``.

Backs the discovery card's claims (``/.well-known/agent.json``) with the actual
protocol: ``message/send`` runs the SAME agent the ``/invocations`` path runs and
returns a terminal ``Task``; ``tasks/get`` fetches it from an in-process bounded
store; ``tasks/cancel`` cancels an in-flight task for real (#1407) — the turn
runs supervised by a ``CancelToken`` (``_cancellation.py``) and the cancelled
client sees a ``canceled`` task — while terminal tasks still report
non-cancelable. ``message/stream`` and push notifications are deferred. See
docs/design/a2a-tasks-surface.md.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import OrderedDict
from typing import Any, TypeVar

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from ._a2a_models import (
    Artifact,
    JsonRpcErrorBody,
    JsonRpcError,
    JsonRpcRequest,
    JsonRpcSuccess,
    Message,
    MessageSendParams,
    Task,
    TaskIdParams,
    TaskQueryParams,
    TaskState,
    TaskStatus,
    TextPart,
    DataPart,
    data_parts,
)
from ._agents import BaseAgent
from ._audit import AuditAttrs
from ._cancellation import CancelToken, ToolCancelled, run_supervised
from ._clock import _new_id, _now
from ._invocations import _inbound_request_span
from ._models import AgentConfig

logger = logging.getLogger(__name__)

MAX_TASKS = 100

# JSON-RPC 2.0 standard codes + A2A-specific codes.
_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602
_INTERNAL_ERROR = -32603
_TASK_NOT_FOUND = -32001
_TASK_NOT_CANCELABLE = -32002


class _OwnedTask:
    """Task plus the principal that created it (#617)."""

    __slots__ = ("task", "owner")

    def __init__(self, task: Task, owner: str | None) -> None:
        self.task = task
        self.owner = owner


class _InflightTask:
    """The ``CancelToken`` supervising an in-flight turn, plus its owner (#1407)."""

    __slots__ = ("token", "owner")

    def __init__(self, token: CancelToken, owner: str | None) -> None:
        self.token = token
        self.owner = owner


# ``get`` and ``get_inflight`` share one owner-checked lookup over either dict.
_EntryT = TypeVar("_EntryT", _OwnedTask, _InflightTask)


class TaskStore:
    """Per-process bounded ring of recent tasks, mirroring ``_trace_store``.

    Ephemeral and per-replica by design (MVP): ``tasks/get`` is a best-effort
    recent lookup, not durable storage. Thread-safe; evicts oldest over capacity.

    Each entry is bound to the creating principal (#617). ``get`` returns the
    task only when ``caller`` matches that owner (both ``None`` for local
    unauthenticated turns). Mismatches look like ``Task not found`` so callers
    cannot probe other users' task ids.

    In-flight turns are tracked separately (#1407): ``message/send`` registers
    its ``CancelToken`` under the task id while the turn runs, and
    ``tasks/cancel`` flips it — the same ``_cancellation.py`` machinery that
    backs ``cancel_sub_agent``.
    """

    def __init__(self, max_tasks: int = MAX_TASKS) -> None:
        self._max = max_tasks
        self._store: "OrderedDict[str, _OwnedTask]" = OrderedDict()
        self._inflight: dict[str, _InflightTask] = {}
        self._lock = threading.Lock()

    def put(self, task: Task, *, owner: str | None = None) -> None:
        with self._lock:
            self._store[task.id] = _OwnedTask(task, owner)
            self._store.move_to_end(task.id)
            while len(self._store) > self._max:
                self._store.popitem(last=False)

    def _owner_matched(
        self, entries: dict[str, _EntryT], task_id: str, caller: str | None
    ) -> _EntryT | None:
        """The *entries* item for *task_id* when *caller* owns it, else ``None``.

        One definition of the #617 owner check for ``get`` and
        ``get_inflight``: a missing id and a mismatched owner are both
        ``None`` so callers cannot probe other users' ids, and a ``None``
        owner matches only a ``None`` caller.
        """
        with self._lock:
            entry = entries.get(task_id)
            if entry is None or entry.owner != caller:
                return None
            return entry

    def get(self, task_id: str, *, caller: str | None = None) -> Task | None:
        owned = self._owner_matched(self._store, task_id, caller)
        return owned.task if owned is not None else None

    def put_inflight(self, task_id: str, token: CancelToken, *, owner: str | None = None) -> None:
        with self._lock:
            self._inflight[task_id] = _InflightTask(token, owner)

    def get_inflight(self, task_id: str, *, caller: str | None = None) -> CancelToken | None:
        """The in-flight turn's token, owner-checked like ``get`` (#617)."""
        inflight = self._owner_matched(self._inflight, task_id, caller)
        return inflight.token if inflight is not None else None

    def remove_inflight(self, task_id: str) -> None:
        with self._lock:
            self._inflight.pop(task_id, None)

    def reset(self) -> None:
        with self._lock:
            self._store.clear()
            self._inflight.clear()


def _reply_text(response: Any) -> str:
    """Pull the final assistant text out of a ``ChatAgentResponse``."""
    for msg in reversed(response.messages or []):
        if msg.role == "assistant" and msg.content:
            return str(msg.content)
    return ""


def _approval_ask_text(payload: Any) -> str:
    """A2A-appropriate approval prose — resume is via ``configuration.apx_resume``,
    NOT the ChatAgent's ``custom_inputs`` (which is meaningless over A2A)."""
    tool = payload.get("tool_name") if isinstance(payload, dict) else None
    reason = payload.get("reason") if isinstance(payload, dict) else None
    return (
        f"Approval required to run {tool!r}"
        + (f": {reason}" if reason else "")
        + ". Resume by sending message/send on the same contextId with "
        + "configuration={'apx_resume': 'approve' or 'deny'}."
    )


async def _await_terminal(
    store: TaskStore, task_id: str, caller: str | None, *, timeout_s: float = 2.0
) -> Task | None:
    """Poll *store* until the task leaves ``working`` (bounded).

    Used by ``tasks/cancel`` after flipping the token: the supervised turn
    notices within one poll interval (~100 ms) and writes the terminal
    (``canceled``) task. On timeout the last-seen task is returned as-is —
    honest even if the worker is stuck.
    """
    deadline = time.monotonic() + timeout_s
    task = store.get(task_id, caller=caller)
    while task is not None and task.status.state == TaskState.working:
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.05)
        task = store.get(task_id, caller=caller)
    return task


def _error_response(
    req_id: str | int | None, code: int, message: str, data: Any = None
) -> JSONResponse:
    """A JSON-RPC error — HTTP 200 with an ``error`` body, per the spec."""
    body = JsonRpcError(id=req_id, error=JsonRpcErrorBody(code=code, message=message, data=data))
    return JSONResponse(body.model_dump(mode="json"))


def _success_response(req_id: str | int | None, result: Any) -> JSONResponse:
    body = JsonRpcSuccess(id=req_id, result=result)
    return JSONResponse(body.model_dump(mode="json"))


def mount_a2a_route(
    app: FastAPI,
    agent: BaseAgent,
    config: AgentConfig,
    conversation_store: Any | None = None,
    checkpointer: Any | None = None,
) -> bool:
    """Mount the A2A JSON-RPC surface at ``POST /`` onto ``app``.

    Mounts alongside ``mount_invocations_route`` and reuses the same agent: a
    single ``chat_agent_for(...)`` built here serves every ``message/send``.
    Returns ``False`` (logged) when the MLflow ChatAgent dep is missing, so a
    missing optional dep never breaks app startup — same posture as
    ``mount_invocations_route``.

    :param checkpointer: Optional durable LangGraph checkpointer (e.g. a Lakebase
        ``PostgresSaver``). Threaded into the ChatAgent so multi-turn A2A memory
        — and a pending mid-turn approval — survive a restart. ``None`` falls
        back to an in-process ``InMemorySaver``.

    Mid-turn approval over A2A: when a gated tool suspends, ``message/send``
    returns an ``input-required`` Task whose status message states the ask. The
    client resumes on the SAME ``contextId`` by sending ``message/send`` with
    ``configuration={"apx_resume": "approve"|"deny"}`` — approve runs the tool,
    deny blocks it. A message WITHOUT ``apx_resume`` (or on a context that isn't
    awaiting approval) is treated as a normal new turn, never as a resume.
    """
    try:
        from ._chat_agent import chat_agent_for
        from mlflow.types.agent import ChatAgentMessage
    except ImportError as exc:
        logger.warning(
            "Cannot mount A2A surface: %s. Install apx-agent[eval] to enable it.",
            exc,
        )
        return False

    chat_agent = chat_agent_for(
        agent, model=config.model, conversation_store=conversation_store,
        agent_id=config.name, checkpointer=checkpointer,
    )
    store = TaskStore()
    app.state.a2a_task_store = store

    def _run_message_send(params: MessageSendParams, request: Request) -> Task:
        """Run the agent to completion and return a terminal Task."""
        from ._obo import extract_obo_headers

        message = params.message
        context_id = message.contextId or _new_id()
        task_id = _new_id()

        custom_inputs: dict[str, Any] = dict(
            extract_obo_headers(custom_inputs={}, headers=request.headers)
        )
        # contextId → session_id so multi-turn threads through the conversation
        # store exactly as the /invocations context bridge does.
        custom_inputs.setdefault("session_id", context_id)
        inbound_data = [p.model_dump(mode="json", exclude_none=True) for p in message.parts if isinstance(p, DataPart)]
        if inbound_data:
            custom_inputs["apx_data_parts"] = inbound_data
        owner = custom_inputs.get("user_id")

        # Resume only when the client sent apx_resume AND this thread is actually
        # paused awaiting a decision — checked against the DURABLE checkpointer, so
        # a resume works after a restart / on another replica, not just in-process.
        # Otherwise it's a normal new turn.
        cfg = params.configuration or {}
        apx_resume = cfg.get("apx_resume")

        inbound = message.model_copy(update={"taskId": task_id, "contextId": context_id})
        # Track the turn as in-flight so tasks/get shows it working and
        # tasks/cancel can stop it (#1407). The token supervises predict via
        # run_supervised (_cancellation.py).
        token = CancelToken()
        store.put(
            Task(
                id=task_id,
                contextId=context_id,
                status=TaskStatus(state=TaskState.working, timestamp=_now()),
                history=[inbound],
            ),
            owner=owner,
        )
        store.put_inflight(task_id, token, owner=owner)
        try:
            # thread_interrupt compiles the graph, resolves OBO (can raise
            # ApxIdentityError from the fail-closed guard), and reads checkpointer
            # state (can raise on a Lakebase/get_state error). Keep it INSIDE the
            # try so those become a failed Task, not a raw HTTP 500 (#374).
            resume = (
                apx_resume
                if apx_resume is not None
                and chat_agent.thread_interrupt(context_id, custom_inputs) is not None
                else None
            )
            if resume is not None:
                custom_inputs["resume"] = resume
                predict_messages: list[Any] = []  # resume feeds Command, not input
            else:
                predict_messages = [ChatAgentMessage(role="user", content=message.text())]
            response = run_supervised(
                lambda: chat_agent.predict(
                    predict_messages,
                    custom_inputs=custom_inputs or None,
                ),
                token,
                name=f"a2a-task-{task_id[:8]}",
            )

            # Mid-turn approval: a gated tool suspended → input-required Task.
            approval = (response.custom_outputs or {}).get("approval_required")
            if approval is not None:
                ask_msg = Message(
                    role="agent",
                    parts=[TextPart(text=_approval_ask_text(approval))],
                    messageId=_new_id(),
                    taskId=task_id,
                    contextId=context_id,
                )
                task = Task(
                    id=task_id,
                    contextId=context_id,
                    status=TaskStatus(
                        state=TaskState.input_required, timestamp=_now(), message=ask_msg
                    ),
                    history=[inbound, ask_msg],
                )
                store.put(task, owner=owner)
                return task

            reply = _reply_text(response)
            reply_parts = [TextPart(text=reply), *[DataPart.model_validate(p) for p in data_parts(response.custom_outputs)]]
            agent_msg = Message(
                role="agent",
                parts=reply_parts,
                messageId=_new_id(),
                taskId=task_id,
                contextId=context_id,
            )
            task = Task(
                id=task_id,
                contextId=context_id,
                status=TaskStatus(state=TaskState.completed, timestamp=_now()),
                history=[inbound, agent_msg],
                artifacts=[Artifact(artifactId=_new_id(), parts=reply_parts)],
            )
        except ToolCancelled as exc:
            # tasks/cancel flipped the token mid-turn (#1407). The canceled
            # task is terminal; the orphaned worker's late result is discarded
            # by run_supervised, never written back here.
            logger.info("A2A task %s cancelled: %s", task_id, exc.reason)
            err_msg = Message(
                role="agent",
                parts=[TextPart(text=str(exc))],
                messageId=_new_id(),
                taskId=task_id,
                contextId=context_id,
            )
            task = Task(
                id=task_id,
                contextId=context_id,
                status=TaskStatus(
                    state=TaskState.canceled, timestamp=_now(), message=err_msg
                ),
                history=[inbound],
            )
        except Exception as exc:  # noqa: BLE001 — surface as a failed Task, not a 500
            logger.exception("A2A message/send execution failed")
            err_msg = Message(
                role="agent",
                parts=[TextPart(text=str(exc))],
                messageId=_new_id(),
                taskId=task_id,
                contextId=context_id,
            )
            task = Task(
                id=task_id,
                contextId=context_id,
                status=TaskStatus(
                    state=TaskState.failed, timestamp=_now(), message=err_msg
                ),
                history=[inbound],
            )
        finally:
            store.remove_inflight(task_id)
        store.put(task, owner=owner)
        return task

    @app.post("/", include_in_schema=False)
    async def a2a_jsonrpc(request: Request) -> Any:
        try:
            raw = await request.json()
        except Exception:
            return _error_response(None, _PARSE_ERROR, "Parse error: invalid JSON")
        if not isinstance(raw, dict):
            return _error_response(None, _INVALID_REQUEST, "Invalid Request")
        try:
            rpc = JsonRpcRequest(**raw)
        except ValidationError as exc:
            return _error_response(
                raw.get("id"), _INVALID_REQUEST, "Invalid Request", data=exc.errors()
            )

        req_id = rpc.id
        method = rpc.method
        params = rpc.params or {}
        # A notification is a request without an ``id`` member; per JSON-RPC 2.0
        # the server MUST run it for side effects but MUST NOT send a response.
        is_notification = "id" not in raw

        with _inbound_request_span(
            request.headers,
            name="POST / (A2A)",
            attributes={"apx.a2a_method": method, AuditAttrs.AGENT_NAME: config.name},
        ):
            if method == "message/send":
                try:
                    send_params = MessageSendParams(**params)
                except ValidationError as exc:
                    resp = _error_response(
                        req_id, _INVALID_PARAMS, "Invalid params", data=exc.errors()
                    )
                else:
                    # Offload the sync agent turn to a worker thread so it
                    # doesn't block the event loop for the whole turn. Only
                    # request.headers is read inside (sync); the body was
                    # already consumed above.
                    try:
                        task = await asyncio.to_thread(_run_message_send, send_params, request)
                        resp = _success_response(req_id, task)
                    except Exception as exc:  # noqa: BLE001 — JSON-RPC error, not a raw 500 (#374)
                        logger.exception("A2A message/send failed before producing a Task")
                        resp = _error_response(
                            req_id, _INTERNAL_ERROR, f"message/send failed: {exc}"
                        )
            elif method == "tasks/get":
                try:
                    q = TaskQueryParams(**params)
                except ValidationError as exc:
                    resp = _error_response(
                        req_id, _INVALID_PARAMS, "Invalid params", data=exc.errors()
                    )
                else:
                    from ._obo import extract_obo_headers

                    caller = extract_obo_headers(
                        custom_inputs={}, headers=request.headers
                    ).get("user_id")
                    task = store.get(q.id, caller=caller)
                    if task is None:
                        resp = _error_response(req_id, _TASK_NOT_FOUND, "Task not found")
                    else:
                        resp = _success_response(req_id, task)
            elif method == "tasks/cancel":
                try:
                    c = TaskIdParams(**params)
                except ValidationError as exc:
                    resp = _error_response(
                        req_id, _INVALID_PARAMS, "Invalid params", data=exc.errors()
                    )
                else:
                    from ._obo import extract_obo_headers

                    caller = extract_obo_headers(
                        custom_inputs={}, headers=request.headers
                    ).get("user_id")
                    token = store.get_inflight(c.id, caller=caller)
                    if token is not None:
                        # In-flight turn (#1407): flip the token — the supervised
                        # predict raises ToolCancelled and the task transitions
                        # to canceled. Wait (bounded) for that transition so the
                        # caller gets the terminal task back.
                        token.cancel("cancelled via tasks/cancel")
                        task = await _await_terminal(store, c.id, caller)
                        if task is None:
                            # Evicted between cancel and read-back (bounded ring).
                            resp = _error_response(req_id, _TASK_NOT_FOUND, "Task not found")
                        else:
                            resp = _success_response(req_id, task)
                    else:
                        task = store.get(c.id, caller=caller)
                        if task is None:
                            resp = _error_response(req_id, _TASK_NOT_FOUND, "Task not found")
                        else:
                            # Terminal tasks (completed/failed/canceled/input-required
                            # after the turn returned) have nothing left to cancel.
                            resp = _error_response(
                                req_id, _TASK_NOT_CANCELABLE, "Task is not cancelable"
                            )
            else:
                resp = _error_response(
                    req_id, _METHOD_NOT_FOUND, f"Method not found: {method}"
                )

        # Notifications get no body; the work above (and its side effects) still ran.
        if is_notification:
            return Response(status_code=204)
        return resp

    logger.info("Mounted A2A task surface (POST /) for agent %r", config.name)
    return True
