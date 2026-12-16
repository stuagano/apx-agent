# omnigent-expense-approval

## What it does

A 3-step **durable workflow** with a **human approval gate**, compiled to a
managed-[Omnigent](https://docs.databricks.com/aws/en/omnigent) custom-agent
bundle (spike target):

1. `fetch_expenses` — runs the fetch program inside the Sandbox host.
2. `summarize` — deterministic totals.
3. `post_reimbursement` — **gated**: an ASK `PolicyGate` raises
   `ApprovalRequired` before the side effect; the run pauses (`paused`),
   a human approves in the Omnigent UI, and the resume **replays steps 1-2
   from the engine** (no duplicate side effects) and runs step 3 exactly once.

Omnigent owns the session, schedule (`/v1/scheduled-tasks`) and Sandbox host;
apx owns the workflow layer (engine replay + `PolicyGate`/`ApprovalStore`),
which rides inside the bundle's runtime shim. What you give up versus
`durable_agent_server`: per-hop user OBO (every hop acts as the session
owner) and Python custom policies on the Omnigent control plane (CEL-only
there — the gate stays authoritative in the shim). See
[docs/running/runtime-targets.md](../../../docs/running/runtime-targets.md).

## Part 1: Workspace setup

A workspace with the **Omnigent** and **Databricks Sandbox** previews on
(both Beta), a SQL warehouse, and a scratch schema for the engine's
`_runs`/`_steps` tables. Set:

```bash
export APX_OMNIGENT_WAREHOUSE_ID=<warehouse-id>
export APX_OMNIGENT_TABLE_PREFIX=<catalog>.<schema>.expense   # engine tables
```

## Part 2: Local development

No workspace needed — `InMemoryEngine` plus the subprocess fetch run anywhere:

```python
import asyncio
from apx_agent._policy import ApprovalRequired, ApprovalStore
from apx_agent.workflow import InMemoryEngine
from workflow import build_gate, build_workflow

async def main():
    store = ApprovalStore()
    wf = build_workflow(InMemoryEngine(), build_gate(store))
    try:
        await wf.run("alice", run_id="demo")
    except ApprovalRequired as paused:
        print(paused.approval.id, paused.approval.arguments)   # run is paused
        store.approve(paused.approval.id, decided_by="you@example.com")
        await wf.run("alice", run_id="demo")                   # resumes; steps 1-2 replay

asyncio.run(main())
```

Deny instead of approve and the resume raises `PermissionError` with the run
`cancelled` and no reimbursement posted. The same flow is asserted in
`python/tests/test_omnigent_target.py`.

## Part 3: Deploy to Omnigent

```bash
uv run apx-agent agents deploy --target omnigent \
  --env APX_OMNIGENT_WAREHOUSE_ID=<warehouse-id> \
  --env APX_OMNIGENT_TABLE_PREFIX=<catalog>.<schema>.expense   # from this directory
```

This emits the custom-agent bundle under `.build/omnigent/` (`config.yaml`
plus review copies of `runtime_shim.py` and `workflow.py`) and a tarball.
The config is self-contained: its stdio MCP entry embeds the shim and
workflow sources in the `uv run python -c` bootstrap — managed uploads keep
only `config.yaml`, server-side Python tool files are rejected from
untrusted uploads, and an explicit `executor.model` fails gateway auth, so
the deploy omits it (all verified 2026-12-15). Then, on the workspace:

1. Upload/register: `POST /api/2.0/omnigent/v1/agents` with the tarball as
   multipart part `bundle` (repeat uploads bump the agent `version`).
2. Create a session with `host_type: "managed"` and post the kickoff
   message (`submit expenses for alice`) to `/v1/sessions/{id}/events`.
3. The run pauses at the gate; approve in the Omnigent UI
   (`pending_elicitations`) and reply `approve <id>` to resume.
4. Optional: schedule unattended runs with `/v1/scheduled-tasks` (not
   mounted on every managed build — 404 means unavailable).

Verify replay in the engine tables
(`<APX_OMNIGENT_TABLE_PREFIX>_steps`): one `completed` record per step key.
