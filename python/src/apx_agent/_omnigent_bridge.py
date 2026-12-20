"""
Omnigent approval and checkpoint bridge.

Runs an apx durable workflow as the body of one managed Omnigent workflow
step, supplying the two behaviors managed Omnigent lacks today (issue
#1426):

- **Approvals** — the ASK gate (``PolicyGate`` + ``ApprovalStore``) pauses
  the run; the bridge applies the human's decision, records it with the
  approver identity, decision and timestamp, and a denial ends the path in
  a distinct ``denied`` state that no later invocation (agent instructed to
  continue or not) can move past.
- **Checkpoints** — every completed step's output is stored through the
  Omnigent client, outside the sandbox, so a restarted runner replays
  finished steps from the stored outputs instead of re-running them.

An answer submitted while the runner is down is stored by the platform and
delivered by the bridge exactly once when the runner returns.

This is a stopgap until the platform provides gates, checkpoints and audit
natively; it changes nothing in Omnigent itself. See
``docs/design/omnigent-bridge.md`` for the design and its limits.
"""
from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal, Protocol, runtime_checkable

from ._clock import _now
from ._policy import Approval, ApprovalRequired, ApprovalStore, PolicyGate
from .workflow import InMemoryEngine, RunFilter, RunSnapshot, RunStatus, RunSummary, WorkflowEngine

BridgeStatus = Literal["completed", "paused", "denied", "failed"]

# Durable state keys, namespaced by the bridge under the client the platform
# hands the step. "steps/<run_id>" holds the checkpoint mirror; the rest hold
# the run record, the pending approval, the undelivered answer, and the
# append-only decision log.
_RUN_KEY = "run"
_PENDING_KEY = "pending"
_ANSWER_KEY = "answer"
_DECISIONS_KEY = "decisions"


@runtime_checkable
class OmnigentClient(Protocol):
    """The Omnigent platform surface the bridge needs.

    Durable key/value state owned by the workflow, living outside the
    sandbox: ``put`` stores a JSON-serializable value, ``get`` returns it
    (``None`` when absent), ``delete`` removes it. A managed workflow backs
    this with the platform's state API; tests substitute an in-memory fake.
    """

    async def put(self, key: str, value: Any) -> None: ...
    async def get(self, key: str) -> Any | None: ...
    async def delete(self, key: str) -> None: ...


@runtime_checkable
class WorkflowRunner(Protocol):
    """What ``workflow_factory`` must return: a resumable workflow run."""

    async def run(self, employee: str, run_id: str | None = None) -> str: ...


@dataclass
class BridgeResult:
    """What one Omnigent step invocation of the bridge produced.

    :param status: ``"completed"`` (final output in ``output``), ``"paused"``
        (a pending approval waits; its id is in ``approval_id``), ``"denied"``
        (the gate refused; the path is closed), or ``"failed"`` (a step
        raised; ``detail`` carries the message).
    """

    status: BridgeStatus
    run_id: str
    approval_id: str | None = None
    output: Any = None
    detail: str | None = None


def _constant(value: Any) -> Callable[[], Awaitable[Any]]:
    """A step handler that yields a stored output (checkpoint replay)."""

    async def _run() -> Any:
        return value

    return _run


def _dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list) else []


class _CheckpointedEngine:
    """WorkflowEngine wrapper that mirrors every completed step into the client.

    Within a process the inner engine answers replays; across runner
    restarts the client mirror does — a step found in the mirror is seeded
    into the inner engine from its stored output, so its handler never
    re-runs. Every other call delegates to the inner engine.
    """

    def __init__(self, inner: WorkflowEngine, client: OmnigentClient) -> None:
        self._inner = inner
        self._client = client

    async def _mirror(self, run_id: str) -> dict[str, Any]:
        return _dict(await self._client.get(f"steps/{run_id}"))

    async def start_run(
        self, workflow_name: str, input: Any, run_id: str | None = None
    ) -> str:
        return await self._inner.start_run(workflow_name, input, run_id=run_id)

    async def step(
        self, run_id: str, step_key: str, handler: Callable[[], Awaitable[Any]]
    ) -> Any:
        cached = (await self._mirror(run_id)).get(step_key)
        if isinstance(cached, dict):
            # Replay from the stored output; seed the inner engine so the
            # rest of the run replays from it natively.
            return await self._inner.step(run_id, step_key, _constant(cached.get("output")))
        result = await self._inner.step(run_id, step_key, handler)
        mirror = await self._mirror(run_id)
        mirror[step_key] = {"output": copy.deepcopy(result), "recorded_at": _now()}
        await self._client.put(f"steps/{run_id}", mirror)
        return result

    async def finish_run(self, run_id: str, status: RunStatus, output: Any = None) -> None:
        await self._inner.finish_run(run_id, status, output)

    async def get_run(self, run_id: str) -> RunSnapshot | None:
        return await self._inner.get_run(run_id)

    async def list_runs(self, filter: RunFilter | None = None) -> list[RunSummary]:
        return await self._inner.list_runs(filter)


class OmnigentBridge:
    """Run (and resume) one apx durable workflow as one Omnigent workflow step.

    :param client: Durable state client (the platform's state API in a
        managed workflow; an in-memory fake in tests).
    :param workflow_factory: The workflow module's ``build_workflow(engine,
        gate, **overrides)`` — returns the runner.
    :param gate_factory: The workflow module's ``build_gate(store)`` — builds
        the workflow's ASK :class:`PolicyGate` over the bridge-owned
        approval store.
    :param engine: The apx workflow engine. ``InMemoryEngine`` (default)
        keeps the run in-process; ``DeltaEngine`` also persists it to SQL.
        Either way the client mirror replays finished steps across runner
        restarts.

    One bridge instance drives one Omnigent run: the workflow's input (the
    example's employee id) is fixed at the first invocation and preserved
    across resumes.
    """

    def __init__(
        self,
        *,
        client: OmnigentClient,
        workflow_factory: Callable[[WorkflowEngine, PolicyGate], WorkflowRunner],
        gate_factory: Callable[[ApprovalStore], PolicyGate],
        engine: WorkflowEngine | None = None,
    ) -> None:
        self._client = client
        self._engine = _CheckpointedEngine(
            engine if engine is not None else InMemoryEngine(), client
        )
        self._workflow_factory = workflow_factory
        self._gate_factory = gate_factory

    async def run_step(self, employee: str) -> BridgeResult:
        """Run or resume the workflow for one step invocation; never raises.

        The first invocation starts the run; an ASK gate pauses it and
        returns the pending approval id for the platform to surface. Later
        invocations resume: an answer the human submitted while the runner
        was down is delivered exactly once, finished steps replay from the
        stored outputs, and a denied run stays denied.
        """
        state = _dict(await self._client.get(_RUN_KEY))
        run_id = str(state.get("run_id") or f"apx-{uuid.uuid4().hex[:12]}")
        if state:
            employee = str(state.get("employee") or employee)
            if state.get("status") == "denied":
                # The path ended at the gate; no invocation re-opens it.
                return BridgeResult(
                    "denied", run_id, detail=_text(state.get("detail"))
                )
            if state.get("status") == "completed":
                return BridgeResult("completed", run_id, output=state.get("output"))

        store = ApprovalStore()
        pending = _dict(await self._client.get(_PENDING_KEY))
        decision = await self._deliver_answer(pending)
        if pending:
            approval = _approval_from_record(pending)
            if decision is not None:
                approval.status = "approved" if decision.get("decision") == "approved" else "denied"
                approval.decided_by = _text(decision.get("decided_by"))
                approval.decided_at = _text(decision.get("decided_at"))
            store.restore(approval)

        gate = self._gate_factory(store)
        workflow = self._workflow_factory(self._engine, gate)
        try:
            await workflow.run(employee, run_id=run_id)
        except ApprovalRequired as paused:
            approval = paused.approval
            await self._client.put(
                _PENDING_KEY,
                {
                    "id": approval.id,
                    "tool_name": approval.tool_name,
                    "arguments": approval.arguments,
                    "reason": approval.reason,
                    "fingerprint": approval.fingerprint,
                },
            )
            await self._client.put(
                _RUN_KEY, {"status": "paused", "run_id": run_id, "employee": employee}
            )
            return BridgeResult("paused", run_id, approval_id=approval.id)
        except PermissionError as refused:
            await self._client.put(
                _RUN_KEY,
                {
                    "status": "denied",
                    "run_id": run_id,
                    "employee": employee,
                    "detail": str(refused),
                },
            )
            await self._client.delete(_ANSWER_KEY)  # delivered — its effect is the denial
            await self._client.delete(_PENDING_KEY)
            return BridgeResult("denied", run_id, detail=str(refused))
        except Exception as err:  # reported, not swallowed
            await self._client.put(
                _RUN_KEY,
                {
                    "status": "failed",
                    "run_id": run_id,
                    "employee": employee,
                    "detail": str(err),
                },
            )
            return BridgeResult("failed", run_id, detail=str(err))

        snapshot = await self._engine.get_run(run_id)
        output = snapshot.output if snapshot is not None else None
        await self._client.put(
            _RUN_KEY,
            {"status": "completed", "run_id": run_id, "employee": employee, "output": output},
        )
        # The gated step's output is checkpointed by now, so the answer that
        # unblocked it has been fully delivered — acknowledge it exactly once.
        await self._client.delete(_ANSWER_KEY)
        await self._client.delete(_PENDING_KEY)
        return BridgeResult("completed", run_id, output=output)

    async def _deliver_answer(self, pending: dict[str, Any]) -> dict[str, Any] | None:
        """Turn a stored answer into a durable decision record — exactly once.

        The platform stores the human's answer while the runner is down.
        On return the bridge records it once, keyed by the approval id: a
        replay finds the record and does not append again. The answer is
        acknowledged (deleted) by the caller only after the workflow it
        unblocks has finished, so a crash in between re-delivers into this
        idempotent apply instead of losing the decision.
        """
        if not pending:
            return None
        answer = _dict(await self._client.get(_ANSWER_KEY))
        if answer.get("approval_id") != pending.get("id"):
            return None
        records = _list(await self._client.get(_DECISIONS_KEY))
        for record in records:
            if isinstance(record, dict) and record.get("approval_id") == pending.get("id"):
                return record
        decision = {
            "approval_id": pending.get("id"),
            "decision": answer.get("decision"),
            "decided_by": answer.get("decided_by"),
            "decided_at": answer.get("decided_at"),
        }
        records.append(decision)
        await self._client.put(_DECISIONS_KEY, records)
        return decision


def _approval_from_record(record: dict[str, Any]) -> Approval:
    """Rebuild the :class:`Approval` the pending record persisted."""
    return Approval(
        id=str(record.get("id")),
        tool_name=str(record.get("tool_name")),
        arguments=_dict(record.get("arguments")),
        fingerprint=str(record.get("fingerprint")),
        status="pending",
        reason=_text(record.get("reason")),
    )


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None
