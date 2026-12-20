# Omnigent approval and checkpoint bridge

**Status:** implemented (this design matches `python/src/apx_agent/_omnigent_bridge.py`)
**Issue:** [#1426](https://github.com/stuagano/apx-agent/issues/1426) · narrows the draft in #1421 to the bridge
**Example:** [`python/examples/omnigent-expense-approval/`](../../python/examples/omnigent-expense-approval/README.md)

Managed Omnigent workflows run steps with an agent in the loop, and today
three things go wrong at the edges: a gate denial is recorded as the step
being done, so dependent steps run anyway; the approver's identity is not
recorded; and an answer submitted while the runner is disconnected can be
lost. Finished steps are skipped on resume only because the agent chooses to
read its journal. apx's durable workflow engine already persists each step's
output and replays it, and its `PolicyGate` enforces approvals — so, until
the platform provides gates, checkpoints and audit natively, a workflow step
can run the apx engine through this bridge and inherit those behaviors.

## Shape

One Omnigent workflow step = one apx durable workflow. The step's body
constructs the bridge and calls it once per invocation:

```python
bridge = OmnigentBridge(
    client=<platform state client>,       # OmnigentClient: put/get/delete
    workflow_factory=build_workflow,      # (engine, gate) -> runner
    gate_factory=build_gate,              # (store) -> PolicyGate
    engine=InMemoryEngine(),              # or DeltaEngine for SQL-persisted runs
)
result = await bridge.run_step(employee)  # BridgeResult
```

`BridgeResult.status` is what the step reports: `paused` (pending approval,
`approval_id` set), `completed` (final `output`), `denied`, or `failed`.

The bridge is generic over the workflow: it owns durability, the approval
store and the resume loop; the workflow module owns the steps, the gate
policy and the side effects (`build_gate` / `build_workflow` contract).

## Durable state (through the Omnigent client)

All state lives outside the sandbox, under keys the bridge owns:

| Key | Contents |
| --- | --- |
| `run` | `{status, run_id, employee, output?, detail?}` — status is `paused`, `completed`, `denied` or `failed` |
| `steps/<run_id>` | one record per completed step: `{output, recorded_at}` — the checkpoint mirror |
| `pending` | the paused run's pending approval: `{id, tool_name, arguments, reason, fingerprint}` |
| `answer` | the human's answer as the platform stored it: `{approval_id, decision, decided_by, decided_at}` — present only until delivered |
| `decisions` | append-only decision log: `{approval_id, decision, decided_by, decided_at}` per decision |

## Flows

**Pause.** The workflow's ASK gate raises `ApprovalRequired` before the
gated side effect; the bridge stores the pending approval and returns
`paused` with the approval id for the platform's approval UI.

**Resume with a decision.** The platform stores the answer whenever the
human acts — including while the runner is down. On the next invocation the
bridge applies it before the workflow runs: it records the decision once in
`decisions` (approver identity, decision, timestamp; a replay finds the
record and does not append again), rebuilds the approval in the store with
its original id via `ApprovalStore.restore`, and lets the gate consume the
grant or refusal. The answer is acknowledged (deleted) only after the run it
unblocks has finished and the gated step's output is checkpointed, so a
crash in between re-delivers into the idempotent apply instead of losing
the decision — the answer is delivered exactly once.

**Denial.** The gate refuses the retry (`consume_denied` → `PermissionError`),
the workflow finishes the apx run with the distinct `denied` status, and the
bridge records `denied` run state. Every later invocation short-circuits to
the same denial without executing anything: dependent steps do not run even
if the agent is instructed to continue. Enforcement is the bridge's, not the
agent's.

**Checkpoint and replay.** The bridge wraps the workflow engine so every
completed step's output is mirrored into `steps/<run_id>` as it completes.
A restarted runner (fresh process, fresh in-memory engine) seeds each
mirrored step from its stored output, so finished steps replay from
persistence and their handlers never re-run; the first uncompleted step
runs fresh. With `DeltaEngine` the run log is additionally persisted to
SQL; the mirror alone already carries restarts.

**Re-invocation of a finished run.** A `completed` run returns its stored
output; a `denied` run returns the denial. Neither re-executes anything.

## Limits

- **Identity.** The Omnigent session runs as the session owner; the bridge
  adds no per-hop user delegation. Approver identity is whatever the
  platform's stored answer carries — if the platform's answer surface
  provides none, the decision record has none.
- **Single writer.** One pending approval at a time per run; the bridge
  read-modify-writes its keys and assumes one runner per Omnigent run.
- **Stopgap.** The bridge changes nothing in Omnigent itself and exists
  until the platform provides gates, checkpoints and audit natively; when
  it does, the bridge's state keys and this document retire.
