"""expense-approval — a 3-step durable workflow with a human approval gate.

Steps:
1. ``fetch_expenses``   — runs the fetch program as a subprocess. Deployed on
   managed Omnigent the shim already lives inside the Databricks Sandbox host,
   so the subprocess inherits that isolation (the design's "same sandbox
   (self)" row); ``agent.py`` declares apx's ``sandbox_tool`` for reaching a
   second sandbox from the LLM surface.
2. ``summarize``        — deterministic totals; replay-safe.
3. ``post_reimbursement`` — gated: an ASK ``PolicyGate`` raises
   ``ApprovalRequired`` BEFORE the side effect, pausing the run. On approval
   the resume replays steps 1-2 from the engine and runs step 3 exactly once.

The gate deliberately sits OUTSIDE ``engine.step``: an ``ApprovalRequired``
raised inside a step would be persisted as a failed step and re-raised on
replay. Instead the workflow asks the gate only when the gated step has no
completed record yet, then executes it through the engine.

Contract the Omnigent runtime shim (``apx agents deploy --target omnigent``)
expects: ``build_gate(store)`` and ``build_workflow(engine, gate, **overrides)``
returning an object with ``async run(employee, run_id=None) -> run_id``.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
from typing import Any, Awaitable, Callable

from apx_agent._policy import (
    ApprovalRequired,
    ApprovalStore,
    FunctionPolicy,
    PolicyAction,
    PolicyEvent,
    PolicyGate,
    PolicyResult,
)
from apx_agent.workflow import WorkflowEngine

WORKFLOW_NAME = "expense-approval"
GATED_TOOL = "post_reimbursement"
STEP_KEYS = ("fetch_expenses", "summarize", "post_reimbursement")

# Synthetic source of truth: deterministic per employee so the demo is stable.
_FETCH_PROGRAM = """\
import hashlib, json, sys
employee = sys.argv[1]
seed = int(hashlib.sha256(employee.encode()).hexdigest(), 16)
catalog = [("travel", 42.0), ("meals", 8.5), ("supplies", 15.25)]
rows = [
    {"id": f"e{i + 1}", "amount": amount, "currency": "USD", "category": category}
    for i, (category, amount) in enumerate(catalog[: 1 + seed % len(catalog)])
]
print(json.dumps(rows))
"""


def ask_before_reimbursement(event: PolicyEvent) -> PolicyResult | None:
    """ASK before any reimbursement post — a human approves every payment."""
    if event.tool_name != GATED_TOOL:
        return None
    return PolicyResult(
        action=PolicyAction.ASK,
        reason="Posting a reimbursement moves money; a human approves each one.",
    )


def build_gate(store: ApprovalStore | None = None) -> PolicyGate:
    """The ASK gate over an :class:`ApprovalStore` (private one when omitted)."""
    return PolicyGate(
        [FunctionPolicy(ask_before_reimbursement, name="ask_before_reimbursement")],
        approval_store=store,
    )


def summarize_expenses(expenses: list[dict[str, Any]]) -> dict[str, Any]:
    """Total and group the expense rows. Pure, so replay is safe."""
    total = round(sum(float(row["amount"]) for row in expenses), 2)
    currencies = sorted({str(row.get("currency", "USD")) for row in expenses})
    by_category: dict[str, int] = {}
    for row in expenses:
        category = str(row.get("category", "other"))
        by_category[category] = by_category.get(category, 0) + 1
    return {
        "total": total,
        "currency": currencies[0] if len(currencies) == 1 else "MIXED",
        "count": len(expenses),
        "by_category": by_category,
    }


async def fetch_expenses_via_sandbox(employee: str) -> list[dict[str, Any]]:
    """Step 1 default: run the fetch program in a child Python process.

    Inside the managed Sandbox host the child inherits the sandbox isolation.
    """
    completed = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-c", _FETCH_PROGRAM, employee],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"expense fetch failed: {completed.stderr.strip()}")
    return json.loads(completed.stdout)


async def post_reimbursement_stub(payload: dict[str, Any]) -> dict[str, Any]:
    """Step 3 default: a stand-in for the payroll/ERP post.

    Returns a deterministic receipt; the engine persists it as the step
    output, which is the audit record that the post ran once.
    """
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:8]
    return {"receipt_id": f"reimb-{digest}", "status": "posted", **payload}


async def _value(result: Any) -> Any:
    return result


class ExpenseApprovalWorkflow:
    """The 3-step workflow over a :class:`WorkflowEngine` and an ASK gate."""

    def __init__(
        self,
        engine: WorkflowEngine,
        gate: PolicyGate,
        *,
        fetch_expenses: Callable[[str], Awaitable[list[dict[str, Any]]]],
        post_reimbursement: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> None:
        self._engine = engine
        self._gate = gate
        self._fetch = fetch_expenses
        self._post = post_reimbursement

    async def _already_completed(self, run_id: str, step_key: str) -> bool:
        snapshot = await self._engine.get_run(run_id)
        return snapshot is not None and any(
            step.step_key == step_key and step.status == "completed" for step in snapshot.steps
        )

    async def run(self, employee: str, run_id: str | None = None) -> str:
        """Run or resume; returns the run id.

        :raises ApprovalRequired: the ASK gate paused the run (status
            ``paused``); approve and call ``run`` again with the same run_id.
        :raises PermissionError: the approval was refused (status ``cancelled``).
        """
        rid = await self._engine.start_run(WORKFLOW_NAME, {"employee": employee}, run_id=run_id)
        try:
            expenses = await self._engine.step(rid, "fetch_expenses", lambda: self._fetch(employee))
            summary = await self._engine.step(rid, "summarize", lambda: _value(summarize_expenses(expenses)))
            args = {"payee": employee, "amount": summary["total"], "currency": summary["currency"]}
            # Ask the gate only when the side effect has not run yet — a
            # completed run replays clean instead of re-asking.
            if not await self._already_completed(rid, GATED_TOOL):
                self._gate(GATED_TOOL, args)
            receipt = await self._engine.step(rid, GATED_TOOL, lambda: self._post(args))
        except ApprovalRequired:
            await self._engine.finish_run(rid, "paused")
            raise
        except PermissionError:
            await self._engine.finish_run(rid, "cancelled")
            raise
        except Exception:
            await self._engine.finish_run(rid, "failed")
            raise
        await self._engine.finish_run(rid, "completed", output=receipt)
        return rid


def build_workflow(
    engine: WorkflowEngine,
    gate: PolicyGate,
    *,
    fetch_expenses: Callable[[str], Awaitable[list[dict[str, Any]]]] | None = None,
    post_reimbursement: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
) -> ExpenseApprovalWorkflow:
    """Wire the workflow with the default side effects (overridable in tests)."""
    return ExpenseApprovalWorkflow(
        engine,
        gate,
        fetch_expenses=fetch_expenses or fetch_expenses_via_sandbox,
        post_reimbursement=post_reimbursement or post_reimbursement_stub,
    )
