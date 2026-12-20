"""Tests for the Omnigent approval and checkpoint bridge (issue #1426).

Covers, against the expense-approval example run through the bridge with a
fake Omnigent client: durable step outputs and approval decisions, the
distinct denied state that blocks dependent steps regardless of agent
instructions, approver identity/decision/timestamp on every decision,
exactly-once delivery of an answer submitted while the runner was down,
and replay of finished steps after a restart without re-running them.
"""
from __future__ import annotations

import copy
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import pytest

from apx_agent._omnigent_bridge import OmnigentBridge
from apx_agent.workflow import InMemoryEngine

pytestmark = pytest.mark.asyncio

_EXAMPLE = Path(__file__).parents[1] / "examples" / "omnigent-expense-approval" / "workflow.py"
_DECIDED_BY = "manager@example.com"
_DECIDED_AT = "2026-12-19T12:00:00+00:00"


class FakeOmnigentClient:
    """In-memory stand-in for the Omnigent state client.

    Deep-copies on put/get the way a real client's serialization boundary
    would, so no object aliases survive a round trip.
    """

    def __init__(self) -> None:
        self._state: dict[str, Any] = {}

    async def put(self, key: str, value: Any) -> None:
        self._state[key] = copy.deepcopy(value)

    async def get(self, key: str) -> Any | None:
        value = self._state.get(key)
        return copy.deepcopy(value) if value is not None else None

    async def delete(self, key: str) -> None:
        self._state.pop(key, None)


class _Calls:
    """Counts handler invocations — the replay assertions read these."""

    def __init__(self) -> None:
        self.fetch = 0
        self.post = 0


def _load_example() -> Any:
    assert _EXAMPLE.exists(), "omnigent-expense-approval example is missing workflow.py"
    spec = spec_from_file_location("omnigent_expense_approval_workflow", _EXAMPLE)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bridge(
    client: FakeOmnigentClient, calls: _Calls, engine: InMemoryEngine | None = None
) -> OmnigentBridge:
    module = _load_example()

    async def fetch(employee: str) -> list[dict[str, Any]]:
        calls.fetch += 1
        return [
            {"id": "e1", "amount": 42.0, "currency": "USD", "category": "travel"},
            {"id": "e2", "amount": 8.5, "currency": "USD", "category": "meals"},
        ]

    async def post(payload: dict[str, Any]) -> dict[str, Any]:
        calls.post += 1
        return {"receipt_id": "reimb-test", "status": "posted", **payload}

    def factory(wf_engine: Any, gate: Any) -> Any:
        return module.build_workflow(
            wf_engine, gate, fetch_expenses=fetch, post_reimbursement=post
        )

    return OmnigentBridge(
        client=client, workflow_factory=factory, gate_factory=module.build_gate, engine=engine
    )


async def _answer(client: FakeOmnigentClient, approval_id: str | None, decision: str) -> None:
    """The platform storing the human's answer — possibly while the runner is down."""
    await client.put(
        "answer",
        {
            "approval_id": approval_id,
            "decision": decision,
            "decided_by": _DECIDED_BY,
            "decided_at": _DECIDED_AT,
        },
    )


async def test_full_run_stores_step_outputs_and_decisions_in_the_client() -> None:
    client, calls = FakeOmnigentClient(), _Calls()
    engine = InMemoryEngine()
    bridge = _bridge(client, calls, engine)

    paused = await bridge.run_step("alice")
    assert paused.status == "paused" and paused.approval_id
    assert calls.fetch == 1 and calls.post == 0

    await _answer(client, paused.approval_id, "approved")
    done = await bridge.run_step("alice")
    assert done.status == "completed"
    assert done.output["receipt_id"] == "reimb-test" and done.output["amount"] == 50.5

    # Step outputs and the decision are durably in the client, not just the process.
    steps = await client.get(f"steps/{done.run_id}")
    assert sorted(steps) == ["fetch_expenses", "post_reimbursement", "summarize"]
    assert all(record["output"] is not None for record in steps.values())
    decisions = await client.get("decisions")
    assert len(decisions) == 1
    run_state = await client.get("run")
    assert run_state["status"] == "completed" and run_state["output"] == done.output

    snap = await engine.get_run(done.run_id)
    assert snap is not None and snap.status == "completed"
    assert [s.step_key for s in snap.steps] == ["fetch_expenses", "summarize", "post_reimbursement"]


async def test_decision_records_approver_identity_decision_and_timestamp() -> None:
    client, calls = FakeOmnigentClient(), _Calls()
    bridge = _bridge(client, calls)
    paused = await bridge.run_step("alice")

    await _answer(client, paused.approval_id, "approved")
    await bridge.run_step("alice")

    (record,) = await client.get("decisions")
    assert record["approval_id"] == paused.approval_id
    assert record["decision"] == "approved"
    assert record["decided_by"] == _DECIDED_BY
    assert record["decided_at"] == _DECIDED_AT


async def test_denial_ends_path_in_denied_state_and_blocks_dependent_steps() -> None:
    client, calls = FakeOmnigentClient(), _Calls()
    engine = InMemoryEngine()
    bridge = _bridge(client, calls, engine)
    paused = await bridge.run_step("alice")

    await _answer(client, paused.approval_id, "denied")
    denied = await bridge.run_step("alice")
    assert denied.status == "denied"
    assert calls.post == 0  # the gated side effect never ran
    snap = await engine.get_run(denied.run_id)
    assert snap is not None and snap.status == "denied"  # distinct from completed
    run_state = await client.get("run")
    assert run_state["status"] == "denied"

    # The agent retrying the step — whatever it is instructed — cannot move
    # past the denial: the bridge short-circuits without executing anything.
    again = await bridge.run_step("alice")
    assert again.status == "denied"
    assert calls.fetch == 1 and calls.post == 0
    assert await client.get("decisions") == [
        {
            "approval_id": paused.approval_id,
            "decision": "denied",
            "decided_by": _DECIDED_BY,
            "decided_at": _DECIDED_AT,
        }
    ]


async def test_answer_while_runner_down_delivered_exactly_once() -> None:
    client, calls = FakeOmnigentClient(), _Calls()
    bridge = _bridge(client, calls)
    paused = await bridge.run_step("alice")

    # The runner is down; the human answers and the platform stores it.
    await _answer(client, paused.approval_id, "approved")

    # The runner returns as a fresh process: new bridge, new engine, same handlers.
    resumed = _bridge(client, calls, InMemoryEngine())
    done = await resumed.run_step("alice")
    assert done.status == "completed" and calls.post == 1
    assert await client.get("answer") is None  # acknowledged after delivery
    assert len(await client.get("decisions")) == 1

    # A later invocation re-delivers nothing.
    replay = await resumed.run_step("alice")
    assert replay.status == "completed"
    assert len(await client.get("decisions")) == 1
    assert calls.post == 1


async def test_restart_replays_finished_steps_without_rerunning_them() -> None:
    client, calls = FakeOmnigentClient(), _Calls()
    bridge = _bridge(client, calls)
    paused = await bridge.run_step("alice")
    assert calls.fetch == 1  # finished before the pause

    # Interruption: the process (and its in-memory engine) is gone. Only the
    # client's stored outputs survive.
    resumed = _bridge(client, calls, InMemoryEngine())
    await _answer(client, paused.approval_id, "approved")
    done = await resumed.run_step("alice")

    assert done.status == "completed" and done.output["amount"] == 50.5
    assert calls.fetch == 1  # replayed from the stored output, not re-run
    assert calls.post == 1  # the gated side effect ran exactly once


async def test_example_runs_through_bridge_end_to_end() -> None:
    """The example's own fetch (subprocess) and stub post, no test overrides."""
    client = FakeOmnigentClient()
    module = _load_example()
    bridge = OmnigentBridge(
        client=client,
        workflow_factory=module.build_workflow,
        gate_factory=module.build_gate,
        engine=InMemoryEngine(),
    )

    paused = await bridge.run_step("alice")
    assert paused.status == "paused" and paused.approval_id
    await _answer(client, paused.approval_id, "approved")
    done = await bridge.run_step("alice")

    assert done.status == "completed"
    assert done.output["amount"] == 65.75  # the example's real fetch: all 3 rows for alice
    assert done.output["status"] == "posted"
    assert (await client.get("run"))["status"] == "completed"
