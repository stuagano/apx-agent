"""Durable async sub-agent tasks — spawn, check and cancel (#1407).

Sub-agent calls are synchronous: ``agent_tool`` / ``remote_agent_tool`` wait
for the peer to finish before the parent continues. This module adds the
async lifecycle the issue asks for, exposed to the parent LLM as three tools:

* ``spawn_sub_agent`` — start a declared sub-agent as a background task and
  return its task handle immediately, so the parent can start several
  sub-agents, keep working, and collect results later.
* ``check_sub_agents`` — report status (``running`` / ``completed`` /
  ``failed`` / ``cancelled``) and a bounded tail of recent activity without
  blocking.
* ``cancel_sub_agent`` — stop a running task; cancelling a finished one is a
  clear non-cancelable result.

Design notes:

* **Durable state.** Every task record is persisted as one JSON file per task
  (:class:`SubAgentTaskStore`), so a handle survives a process restart and the
  status reads back truthfully afterwards: tasks that were ``running`` when the
  process died come back ``failed`` ("process restarted"), never silently
  ``running`` forever.
* **Caller identity, never app identity.** The caller's OBO material is
  snapshotted at spawn time on the request thread
  (:func:`capture_caller_identity`) — the background task outlives the request,
  and the durable host's ``auth_headers()`` raises once the request context
  closes. Like the sync delegation path, a caller with no resolvable user
  identity fails closed in the Apps runtime rather than running the sub-agent
  as the app service principal. The token lives only in the thread closure —
  it is never written to the persisted record.
* **Cancellation builds on ``_cancellation.py``.** Each task gets a
  caller-owned :class:`~apx_agent._cancellation.CancelToken`; ``cancel`` flips
  it and :func:`~apx_agent._cancellation.await_supervised` cancels the inner
  coroutine for real (an in-flight HTTP call aborts). The same primitives back
  A2A ``tasks/cancel`` (see ``_a2a.py``).
* **Bounded.** Concurrent running tasks per caller are capped
  (``max_concurrent``) and finished records are evicted past ``max_finished``,
  oldest first.

Each task runs on its own daemon thread with its own event loop: the compiled
graph's sync bridge runs async tools in a per-call ``asyncio.run`` loop that
closes when the tool returns, so a background task must not share it.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal

from pydantic import BaseModel, Field, ValidationError

from ._cancellation import CancelToken, ToolCancelled, await_supervised
from ._defaults import Dependencies
from ._tool_factory import build_tool

if TYPE_CHECKING:
    from ._defaults import DatabricksAppsHeaders

logger = logging.getLogger(__name__)

TaskStatus = Literal["running", "completed", "failed", "cancelled"]
TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled"})

# How many activity entries a record keeps; check returns at most this tail.
_ACTIVITY_TAIL = 20
# check_sub_agents returns at most this many activity entries per task.
_CHECK_ACTIVITY_LIMIT = 10


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id() -> str:
    return uuid.uuid4().hex


class SubAgentTaskRecord(BaseModel):
    """The durable state of one spawned sub-agent task (#1407).

    Persisted as JSON by :class:`SubAgentTaskStore`; never carries credential
    material — the caller's token lives only in the worker thread's closure.
    """

    id: str
    sub_agent: str
    message: str
    owner: str | None
    status: TaskStatus
    created_at: str
    updated_at: str
    result: str | None = None
    error: str | None = None
    activity: list[str] = Field(default_factory=list)


class NotCancelableError(RuntimeError):
    """``cancel_sub_agent`` on a task already in a terminal state (#1407)."""


class SubAgentTaskStore:
    """JSON-file-per-task durable store.

    Writes are atomic (tmp file + replace). The directory is created lazily on
    the first save, so constructing a store is side-effect free. Thread-safe.
    """

    def __init__(self, directory: Path) -> None:
        self._dir = directory
        self._lock = threading.Lock()

    def save(self, record: SubAgentTaskRecord) -> None:
        """Persist *record*, replacing any prior state for its id."""
        with self._lock:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = self._dir / f".{record.id}.tmp"
            tmp.write_text(record.model_dump_json(), encoding="utf-8")
            tmp.replace(self._dir / f"{record.id}.json")

    def load_all(self) -> list[SubAgentTaskRecord]:
        """Every persisted record, skipping (and logging) unreadable files."""
        if not self._dir.is_dir():
            return []
        records: list[SubAgentTaskRecord] = []
        for path in sorted(self._dir.glob("*.json")):
            try:
                records.append(
                    SubAgentTaskRecord.model_validate_json(path.read_text(encoding="utf-8"))
                )
            except (OSError, ValidationError):
                logger.warning("skipping unreadable sub-agent task file %s", path, exc_info=True)
        return records

    def delete(self, task_id: str) -> None:
        """Drop the persisted file for *task_id* (eviction of finished tasks)."""
        with self._lock:
            (self._dir / f"{task_id}.json").unlink(missing_ok=True)


def default_store() -> SubAgentTaskStore:
    """The process-default durable store: ``~/.apx/sub-agent-tasks/``."""
    return SubAgentTaskStore(Path.home() / ".apx" / "sub-agent-tasks")


@dataclass(frozen=True)
class CallerIdentity:
    """The caller's OBO material, snapshotted at spawn time (#1407).

    ``owner`` is the A2A-style principal (``user_id``); both ``owner`` and
    ``token`` are ``None`` only outside the Apps runtime (local dev), where the
    remote hop falls back to ambient SDK credentials exactly like the sync
    delegation path.
    """

    owner: str | None
    token: str | None
    host: str | None


def capture_caller_identity(headers: "DatabricksAppsHeaders | None") -> CallerIdentity:
    """Snapshot the caller's OBO material on the request thread.

    Spawn-time resolution is the only safe moment: the background task outlives
    the request, and the durable host's ``auth_headers()`` raises once the
    request context closes — that raise happens HERE, so a spawn whose identity
    cannot be resolved fails before any work starts rather than falling back to
    the app service principal (same fail-closed posture as the sync path, G2).
    """
    from ._obo import resolve_no_obo_or_raise

    if headers is None:
        # Local dev / compile path without request headers: no-op outside
        # Apps; raises ApxIdentityError inside Apps without an opt-out.
        resolve_no_obo_or_raise()
        return CallerIdentity(owner=None, token=None, host=None)
    token = headers.token.get_secret_value() if headers.token is not None else None
    if token is None and headers.auth_headers is not None:
        # Durable host: resolve the request-user token NOW; a closed request
        # context raises here — fail closed, nothing is spawned.
        token = headers.auth_headers()["Authorization"].removeprefix("Bearer ")
    if token is None:
        resolve_no_obo_or_raise()
    return CallerIdentity(owner=headers.user_id, token=token, host=headers.host)


# A spawnable sub-agent: takes the user message, the caller identity snapshot
# and the task's cancel token; returns the final text (sync or awaitable).
Target = Callable[[str, CallerIdentity, CancelToken], "Awaitable[str] | str"]


@dataclass
class _RunningEntry:
    """Bookkeeping for one in-flight task: its token, thread and owner."""

    token: CancelToken
    thread: threading.Thread
    owner: str | None


class SubAgentManager:
    """Owns spawnable sub-agent targets and their durable task state (#1407).

    Rehydrates from the store at construction: records that were ``running``
    when the previous process died are marked ``failed`` — the worker thread
    died with the process, and a truthful ``failed`` beats a handle that looks
    alive forever.
    """

    def __init__(
        self,
        store: SubAgentTaskStore | None = None,
        *,
        max_concurrent: int = 4,
        max_finished: int = 64,
    ) -> None:
        self._store = store
        self._max_concurrent = max_concurrent
        self._max_finished = max_finished
        self._targets: dict[str, Target] = {}
        self._records: dict[str, SubAgentTaskRecord] = {}
        self._running: dict[str, _RunningEntry] = {}
        self._lock = threading.Lock()
        if store is not None:
            for record in store.load_all():
                if record.status == "running":
                    record.status = "failed"
                    record.error = "process restarted before the task finished"
                    record.updated_at = _now()
                    self._append_activity(record, "failed: process restarted")
                    self._persist(record)
                self._records[record.id] = record

    @property
    def targets(self) -> list[str]:
        """Names of the registered spawnable sub-agents (sorted)."""
        with self._lock:
            return sorted(self._targets)

    def register_target(self, name: str, target: Target) -> None:
        """Register *target* as spawnable under *name* (idempotent)."""
        with self._lock:
            self._targets[name] = target

    def register_remote_target(self, name: str, base_url: str) -> None:
        """Register a declared remote sub-agent URL as spawnable under *name*.

        The runner mirrors ``remote_agent_tool``: one ``RemoteDatabricksAgent``
        per spawn, invoked over direct HTTP with the caller's forwarded OBO
        headers. Cancelling aborts the in-flight HTTP request for real.
        """
        base = base_url.rstrip("/")

        def _run(message: str, identity: CallerIdentity, token: CancelToken) -> Awaitable[str]:
            from ._models import Message  # noqa: PLC0415 — avoid import cycle
            from ._obo import remote_hop_headers  # noqa: PLC0415
            from ._remote import RemoteDatabricksAgent  # noqa: PLC0415

            remote = RemoteDatabricksAgent(f"{base}/.well-known/agent.json")
            forwarded = remote_hop_headers(identity.token, identity.host)
            return remote._run_with_incoming_headers(
                [Message(role="user", content=message)], forwarded
            )

        self.register_target(name, _run)

    def spawn(self, name: str, message: str, *, identity: CallerIdentity) -> SubAgentTaskRecord:
        """Start *name* in the background; return a snapshot of the new record.

        The returned record is a copy — callers never observe the live record's
        later mutation. Raises ``KeyError`` for an unknown sub-agent and
        ``ValueError`` when the caller already has ``max_concurrent`` running.
        """
        with self._lock:
            target = self._targets.get(name)
            if target is None:
                known = ", ".join(sorted(self._targets))
                if not known:
                    known = "(none declared)"
                raise KeyError(f"unknown sub-agent {name!r}; declared sub-agents: {known}")
            for task_id, entry in list(self._running.items()):
                if not entry.thread.is_alive():
                    del self._running[task_id]
            live = sum(1 for entry in self._running.values() if entry.owner == identity.owner)
            if live >= self._max_concurrent:
                raise ValueError(
                    f"concurrent sub-agent limit ({self._max_concurrent}) reached — "
                    "cancel or await a running task before spawning more"
                )
            now = _now()
            record = SubAgentTaskRecord(
                id=_new_id(),
                sub_agent=name,
                message=message,
                owner=identity.owner,
                status="running",
                created_at=now,
                updated_at=now,
            )
            self._append_activity(record, "spawned")
            token = CancelToken()
            thread = threading.Thread(
                target=self._run_task,
                args=(record.id, target, message, identity, token),
                name=f"apx-sub-agent-{record.id[:8]}",
                daemon=True,
            )
            # Persist BEFORE registering anything: a handle that exists must
            # be durable, and a persist failure fails the spawn cleanly with
            # no stale running record left behind.
            self._persist(record)
            self._records[record.id] = record
            self._running[record.id] = _RunningEntry(token=token, thread=thread, owner=identity.owner)
            self._evict_finished()
            thread.start()
            return record.model_copy(deep=True)

    def check(self, *, identity: CallerIdentity, task_id: str | None = None) -> list[SubAgentTaskRecord]:
        """Snapshot the caller's tasks (one when *task_id* is given).

        Owner-mismatched ids raise ``KeyError`` — other callers' tasks look
        like missing ones, so handles can't be probed across principals (#617
        posture, same as the A2A TaskStore).
        """
        with self._lock:
            if task_id is not None:
                record = self._records.get(task_id)
                if record is None or record.owner != identity.owner:
                    raise KeyError(task_id)
                return [record.model_copy(deep=True)]
            owned = [r for r in self._records.values() if r.owner == identity.owner]
            owned.sort(key=lambda r: r.created_at)
            return [r.model_copy(deep=True) for r in owned]

    def cancel(self, task_id: str, *, identity: CallerIdentity) -> SubAgentTaskRecord:
        """Cancel a running task; return a snapshot of the cancelled record.

        The record transitions to ``cancelled`` immediately; flipping the token
        then makes ``await_supervised`` cancel the worker's coroutine for real.
        A worker that finishes anyway cannot clobber the terminal state
        (:meth:`_finish` only transitions out of ``running``).

        Raises ``KeyError`` for unknown/foreign ids and
        :class:`NotCancelableError` for tasks already in a terminal state.
        """
        with self._lock:
            record = self._records.get(task_id)
            if record is None or record.owner != identity.owner:
                raise KeyError(task_id)
            if record.status in TERMINAL_STATUSES:
                raise NotCancelableError(
                    f"sub-agent task {task_id} is not cancelable: already {record.status}"
                )
            record.status = "cancelled"
            record.error = "cancelled via cancel_sub_agent"
            record.updated_at = _now()
            self._append_activity(record, "cancelled: cancel_sub_agent")
            entry = self._running.pop(task_id, None)
            self._persist(record)
            snapshot = record.model_copy(deep=True)
        if entry is not None:
            entry.token.cancel("cancelled via cancel_sub_agent")
        return snapshot

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _run_task(
        self,
        task_id: str,
        target: Target,
        message: str,
        identity: CallerIdentity,
        token: CancelToken,
    ) -> None:
        """Worker-thread body: run the target, record the terminal state."""
        try:
            outcome = target(message, identity, token)
            if inspect.isawaitable(outcome):
                result = asyncio.run(
                    await_supervised(outcome, token, name=f"sub-agent-{task_id[:8]}")
                )
            else:
                result = outcome
        except ToolCancelled as exc:
            reason = exc.reason if exc.reason is not None else "cancelled"
            self._finish(task_id, "cancelled", error=reason)
        except BaseException as exc:  # noqa: BLE001 — recorded on the task, not lost
            self._finish(task_id, "failed", error=f"{type(exc).__name__}: {exc}")
        else:
            self._finish(task_id, "completed", result=str(result))

    def _finish(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        result: str | None = None,
        error: str | None = None,
    ) -> None:
        with self._lock:
            record = self._records.get(task_id)
            if record is None or record.status != "running":
                # cancel() already set the terminal state — never clobber it.
                return
            record.status = status
            record.result = result
            record.error = error
            record.updated_at = _now()
            self._append_activity(record, f"{status}" + (f": {error}" if error else ""))
            self._running.pop(task_id, None)
            try:
                self._persist(record)
            except OSError:
                # In-memory state is correct; only durability is degraded. A
                # disk failure must not lose the finished task's result.
                logger.error("could not persist sub-agent task %s", task_id, exc_info=True)
            self._evict_finished()

    def _append_activity(self, record: SubAgentTaskRecord, entry: str) -> None:
        record.activity.append(f"{_now()} {entry}")
        record.activity = record.activity[-_ACTIVITY_TAIL:]

    def _persist(self, record: SubAgentTaskRecord) -> None:
        if self._store is not None:
            self._store.save(record)

    def _evict_finished(self) -> None:
        finished = [r for r in self._records.values() if r.status in TERMINAL_STATUSES]
        if len(finished) <= self._max_finished:
            return
        finished.sort(key=lambda r: r.updated_at)
        for record in finished[: len(finished) - self._max_finished]:
            self._records.pop(record.id, None)
            if self._store is not None:
                self._store.delete(record.id)


# ---------------------------------------------------------------------------
# The LLM-facing lifecycle tools
# ---------------------------------------------------------------------------

_SPAWN_DESCRIPTION = (
    "Start a sub-agent as a background task and return its task handle "
    "(task_id) immediately, without waiting for it to finish. The sub_agent "
    "argument names a declared sub-agent, or an agent registered in the agent "
    "registry — a registered name resolves to its current prod endpoint. Use "
    "this to run several sub-agents in parallel: spawn each one, keep working, "
    "then collect results with check_sub_agents. The sub-agent runs with the "
    "caller's identity; spawning fails rather than falling back to the app "
    "identity."
)
_CHECK_DESCRIPTION = (
    "Report spawned sub-agent task status without blocking. With task_id: that "
    "task's status (running/completed/failed/cancelled), its result when "
    "finished, and a bounded tail of recent activity. Without task_id: every "
    "sub-agent task the caller owns."
)
_CANCEL_DESCRIPTION = (
    "Cancel a running spawned sub-agent task. Returns the cancelled task. "
    "Cancelling an already finished task returns a clear not-cancelable result."
)


def _record_payload(record: SubAgentTaskRecord) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "task_id": record.id,
        "sub_agent": record.sub_agent,
        "status": record.status,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "activity": record.activity[-_CHECK_ACTIVITY_LIMIT:],
    }
    if record.result is not None:
        payload["result"] = record.result
    if record.error is not None:
        payload["error"] = record.error
    return payload


def make_sub_agent_tools(manager: SubAgentManager) -> list[Callable[..., Any]]:
    """Build the ``spawn_sub_agent`` / ``check_sub_agents`` / ``cancel_sub_agent``
    tools bound to *manager* (#1407).

    Unknown or other-callers' task ids, the concurrency limit and
    not-cancelable cancels come back as clear error strings — one bad call
    degrades that tool result rather than killing the turn (same posture as
    ``remote_agent_tool``). Identity failures raise: they are auth rejections,
    not tool errors.
    """

    async def spawn_sub_agent(sub_agent: str, message: str, headers: Dependencies.Headers) -> str:
        identity = capture_caller_identity(headers)
        try:
            record = manager.spawn(sub_agent, message, identity=identity)
        except KeyError as unknown:
            # Not declared locally: fall back to the agent registry (#1439) —
            # a registered name resolves to its current prod endpoint and
            # becomes spawnable like a declared URL. With no registry
            # configured, the declared-targets error is the useful one.
            import os  # noqa: PLC0415 — lazy, matches the module's style

            from ._registry import REGISTRY_TABLE_ENV  # noqa: PLC0415

            if not os.environ.get(REGISTRY_TABLE_ENV):
                return f"cannot spawn sub-agent: {unknown}"
            try:
                from ._publish import resolve_agent_endpoint  # noqa: PLC0415

                url = resolve_agent_endpoint(sub_agent)
            except Exception as exc:
                return (
                    f"cannot spawn sub-agent: {unknown}; "
                    f"registry lookup for {sub_agent!r} failed too: {exc}"
                )
            manager.register_remote_target(sub_agent, url)
            try:
                record = manager.spawn(sub_agent, message, identity=identity)
            except (KeyError, ValueError) as exc:
                return f"cannot spawn sub-agent: {exc}"
        except ValueError as exc:
            return f"cannot spawn sub-agent: {exc}"
        return json.dumps(_record_payload(record), ensure_ascii=False)

    async def check_sub_agents(headers: Dependencies.Headers, task_id: str | None = None) -> str:
        identity = capture_caller_identity(headers)
        try:
            records = manager.check(identity=identity, task_id=task_id)
        except KeyError:
            return f"no such sub-agent task: {task_id}"
        if task_id is not None:
            return json.dumps(_record_payload(records[0]), ensure_ascii=False)
        return json.dumps(
            {"tasks": [_record_payload(r) for r in records]}, ensure_ascii=False
        )

    async def cancel_sub_agent(task_id: str, headers: Dependencies.Headers) -> str:
        identity = capture_caller_identity(headers)
        try:
            record = manager.cancel(task_id, identity=identity)
        except KeyError:
            return f"no such sub-agent task: {task_id}"
        except NotCancelableError as exc:
            return str(exc)
        return json.dumps(_record_payload(record), ensure_ascii=False)

    return [
        build_tool(spawn_sub_agent, name="spawn_sub_agent", description=_SPAWN_DESCRIPTION),
        build_tool(check_sub_agents, name="check_sub_agents", description=_CHECK_DESCRIPTION),
        build_tool(cancel_sub_agent, name="cancel_sub_agent", description=_CANCEL_DESCRIPTION),
    ]


__all__ = [
    "CallerIdentity",
    "NotCancelableError",
    "SubAgentManager",
    "SubAgentTaskRecord",
    "SubAgentTaskStore",
    "capture_caller_identity",
    "default_store",
    "make_sub_agent_tools",
]
