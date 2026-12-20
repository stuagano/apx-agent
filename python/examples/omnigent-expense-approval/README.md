# omnigent-expense-approval

## What it does

A 3-step **durable workflow** with a **human approval gate**, run through the
**Omnigent bridge** (`apx_agent._omnigent_bridge.OmnigentBridge`) — the
apx-agent workflow engine executing as the body of one managed-Omnigent
workflow step:

1. `fetch_expenses` — runs the fetch program in a child process.
2. `summarize` — deterministic totals.
3. `post_reimbursement` — **gated**: the ASK `PolicyGate` raises
   `ApprovalRequired` before the side effect; the bridge ends the step
   `paused` and the platform surfaces the pending approval. The human's
   decision is recorded with approver identity, decision and timestamp; an
   approval resumes the run (steps 1-2 replay from stored outputs, the post
   executes exactly once), and a **denial** ends the path in the distinct
   `denied` state — dependent steps never run, even if the agent is
   instructed to continue.

The bridge, not the agent, enforces all of this. Step outputs and approval
decisions are stored through the `OmnigentClient` — durable state outside
the sandbox — so answers submitted while the runner is down are delivered
exactly once when it returns, and a restarted runner replays finished steps
instead of re-running them. See
[docs/design/omnigent-bridge.md](../../../docs/design/omnigent-bridge.md)
for the design and its limits.

## Part 1: Workspace setup

None for the bridge itself. The bridge stores state through the
`OmnigentClient` the managed workflow provides; locally, a fake client (an
in-memory dict, as in `python/tests/test_omnigent_bridge.py`) stands in.
Optionally pass a `DeltaEngine` as the bridge's `engine` to also persist the
run log to SQL (a warehouse and a scratch schema) — the client mirror alone
already replays finished steps across restarts.

## Part 2: Local development (offline — no workspace, no endpoint)

```python
import asyncio

from apx_agent._omnigent_bridge import OmnigentBridge
from apx_agent.workflow import InMemoryEngine
from workflow import build_gate, build_workflow


class FakeClient:
    """Stand-in for the platform's state API (any put/get/delete store)."""

    def __init__(self):
        self.state = {}

    async def put(self, key, value):
        self.state[key] = value

    async def get(self, key):
        return self.state.get(key)

    async def delete(self, key):
        self.state.pop(key, None)


async def main():
    client = FakeClient()
    bridge = OmnigentBridge(
        client=client,
        workflow_factory=build_workflow,
        gate_factory=build_gate,
        engine=InMemoryEngine(),
    )
    paused = await bridge.run_step("alice")
    print(paused.status, paused.approval_id)          # paused appr-xxxxxxxx
    # The human answers in the platform UI; the platform stores the answer
    # (even while the runner is down) and the runner returns:
    await client.put("answer", {
        "approval_id": paused.approval_id,
        "decision": "approved",
        "decided_by": "manager@example.com",
        "decided_at": "2026-12-19T12:00:00+00:00",
    })
    done = await bridge.run_step("alice")              # resume
    print(done.status, done.output)                    # completed {...receipt...}

asyncio.run(main())
```

Swap the answer's `decision` to `"denied"` and the resume returns `denied`:
nothing is posted, the run state reads `denied`, and every later
`run_step` returns the same denial without executing anything. The same
flow, plus the resume-after-restart and exactly-once cases, is asserted in
`python/tests/test_omnigent_bridge.py`.

## Part 3: Run inside a managed Omnigent workflow

Declare one workflow step whose body constructs the bridge with the
platform-provided state client and calls `run_step(<employee id>)` with the
step's input:

- First invocation → `paused`; return the pending approval id so the
  platform raises its approval UI.
- When the human answers, the platform stores the answer and re-invokes the
  step; the bridge delivers it exactly once, resumes, and returns
  `completed` (or `denied`).
- Any later invocation of a finished run replays the stored output without
  re-running steps.

## Limits

- Identity narrows to the session owner: every call the bridge or workflow
  makes acts as the session owner; per-hop user delegation is a platform
  feature the bridge does not add. Approver identity comes from the answer
  the platform stores; if the platform's answer carries no identity, the
  decision record has none.
- One pending approval at a time per run; the bridge is single-writer over
  its state keys (one runner per Omnigent run).
- This is a stopgap until the platform provides gates, checkpoints and
  audit natively; the bridge changes nothing in Omnigent itself.
