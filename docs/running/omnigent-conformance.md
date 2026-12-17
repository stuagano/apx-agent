# Omnigent conformance suite

`apx omnigent check` scores a managed Omnigent Workflows endpoint against the
acceptance criteria of the seven governed-workflow features apx-agent
demonstrates today, and writes a met / partial / not met / skipped scorecard
as JSON and markdown. It is the repeatable, automated replacement for the
manual verdicts in the feature-requirements notes.

The seven features:

| ID | Feature |
|---|---|
| f1 | Enforced, recorded approvals |
| f2 | Checkpointed steps with durable outputs |
| f3 | Run as the requesting user |
| f4 | Unity Catalog functions and Genie spaces as first-class tools |
| f5 | Platform-enforced policies with decision logging |
| f6 | Unity Catalog audit trail and evaluations |
| f7 | Declarative workflow language |

## Running it

```bash
export APX_OMNIGENT_BASE_URL=<endpoint-url>
export APX_OMNIGENT_TOKEN=<token>
export APX_OMNIGENT_WORKFLOW_ID=<test-workflow-id>
apx omnigent check
```

The command exits non-zero with a message naming each missing required
setting. A zero exit only means the suite ran; read the scorecard for the
verdicts (`summary` in the JSON has per-verdict counts).

## Configuration

Everything comes from the environment or a flag; nothing is hard-coded, and
no endpoint, token or identifier is written into the output.

| Setting | Flag | Required | Used for |
|---|---|---|---|
| `APX_OMNIGENT_BASE_URL` | `--base-url` | yes | Managed Omnigent endpoint |
| `APX_OMNIGENT_TOKEN` | `--token` | yes | Bearer credentials |
| `APX_OMNIGENT_WORKFLOW_ID` | `--workflow-id` | yes | The test workflow (a multi-step workflow with steps, a gate and declared tools) |
| `APX_OMNIGENT_RUN_ID` | `--run-id` | no | A completed run to inspect; read checks otherwise use the latest run (f6c4 instead scans every run for a denied one) |
| `APX_OMNIGENT_CATALOG` | `--catalog` | no | Allowed catalog for f5c2 and realistic definitions |
| `APX_OMNIGENT_SCHEMA` | `--schema` | no | Allowed schema for f5c2 and realistic definitions |
| `APX_OMNIGENT_WRITE_MODE` | `--write-mode` | no | `1`/`true`/`yes` enables write-mode checks |
| `APX_OMNIGENT_ECHO_WORKFLOW_ID` | — | no | Workflow whose step calls an echo app (f3c3) |
| `APX_OMNIGENT_SCOPED_WORKFLOW_ID` | — | no | Workflow declaring only the scopes under test (f3c4) |
| `APX_OMNIGENT_OTHER_TABLE` | — | no | A table outside the allowed schema (f5c2) |
| `APX_OMNIGENT_RUN_BUDGET_USD` | — | no | Per-run budget for f5c3 (default 0.05) |

Checks whose optional setting is unset report skipped with a reason naming
the setting.

## Read-only vs write mode

By default the suite makes only read-only (GET) calls. Checks that create,
start or modify runs or definitions — the write-mode checks — run only when
`--write-mode` (or `APX_OMNIGENT_WRITE_MODE=1`) is set, and otherwise report
skipped. Write-mode checks clean up what they create (probe workflows,
attached policies) on a best-effort basis. The read-only surface below has
been probed live; the write-mode surface (run control, scheduled tasks, gate
decisions) has not, so write-mode verdicts are provisional.

Checks that need a surface the managed API does not have — run traces,
workflow versions, workflow export, a policy-decision log, evaluations —
report **not met** with a "no such surface" evidence line (every probed
variant returns HTTP 404 and the endpoint's openapi lists none of them).
That is a verdict about the endpoint, not a suite failure.

Nine criteria are not automatable through the API — they need runner or host
control (stop a runner mid-gate, force scale-to-zero, wait over an hour) or a
second principal. Those checks always report skipped with a `manual:` reason
and are listed in the scorecard's *Manual checks* section so a human can run
them by hand.

## Output

The scorecard is written to `--output-dir` (default `./omnigent-conformance/`):

- `omnigent-conformance.json` — `suite`, `suite_version`, `write_mode`,
  `summary` (verdict counts) and `checks`, where each check carries
  `check_id`, `feature`, `feature_name`, `criterion` (the acceptance-criterion
  number), `title`, `mode`, `verdict`, `evidence` and `reason`.
- `omnigent-conformance.md` — the same scorecard as tables, one section per
  feature, plus the manual-check list.

Every check also prints one line (`f1c2 met`, …) to stdout, followed by the
summary and the output paths.

## Check mapping

One check per acceptance criterion. Modes: **read** (runs by default),
**write** (only with write mode), **manual** (not automatable; reason given).

| Check | Feature | AC | Mode | What it verifies |
|---|---|---|---|---|
| f1c1 | f1 | 1 | write | A denial ends the run denied and dependents never start |
| f1c2 | f1 | 2 | read | Approval decisions (session request/answer items) carry approver identity and timestamp |
| f1c3 | f1 | 3 | manual | Answers survive a runner restart, exactly once, ten times |
| f1c4 | f1 | 4 | manual | A pending gate survives host scale-to-zero |
| f1c5 | f1 | 5 | manual | A non-approver's answer is refused and logged |
| f1c6 | f1 | 6 | write | A forged decision written directly over the API is refused |
| f1c7 | f1 | 7 | write | A scheduled run pauses at the gate (notification verified manually) |
| f2c1 | f2 | 1 | write | Interrupt + resume reuses stored outputs; dependents receive them |
| f2c2 | f2 | 2 | manual | No duplicate work after a runner disconnect |
| f2c3 | f2 | 3 | write | A schema-violating output is rejected and the error names the field |
| f2c4 | f2 | 4 | manual | Stored outputs survive host scale-to-zero |
| f2c5 | f2 | 5 | manual | Dependents read platform-stored outputs, not workspace files |
| f3c1 | f3 | 1 | write | A scheduled task fires within tolerance and keeps owner entitlements |
| f3c2 | f3 | 2 | manual | A second user runs a shared workflow as themselves |
| f3c3 | f3 | 3 | write | A step calls an app with the requesting user's identity |
| f3c4 | f3 | 4 | write | The sandbox credential is narrowed to declared scopes |
| f3c5 | f3 | 5 | manual | Credentials survive a pause longer than one hour |
| f4c1 | f4 | 1 | write | Declared UC function and Genie tools are called as tools, no CLI fallback |
| f4c2 | f4 | 2 | read | Declared function tools carry typed parameter schemas |
| f4c3 | f4 | 3 | manual | A call without EXECUTE is reported as refused |
| f4c4 | f4 | 4 | read | Tool calls appear in the trace with UC names, linked to steps (query-history attribution verified manually); the managed API has no trace surface, so this grades not met |
| f5c1 | f5 | 1 | write | A deny-Genie policy blocks the tool and the denial is logged |
| f5c2 | f5 | 2 | write | A data-access policy denies a cross-schema read and logs it |
| f5c3 | f5 | 3 | write | A per-run budget stops the run and records the reason |
| f5c4 | f5 | 4 | read | The decision log lists allows and denies with policy and principal; the managed API has no decision-log surface, so this grades not met |
| f5c5 | f5 | 5 | write | An administrator policy cannot be removed by the caller |
| f6c1 | f6 | 1 | read | A trace exists for the run with a span per executed step; the managed API has no trace surface, so this grades not met |
| f6c2 | f6 | 2 | read | Run records are complete (revision, requester via session owner, timed step records, approvals, decisions) and show Unity Catalog residency |
| f6c3 | f6 | 3 | read | An evaluation records per-case and aggregate scores; the managed API has no evaluation surface, so this grades not met |
| f6c4 | f6 | 4 | read | A denied run's audit record shows the denied state and approver; without `--run-id` every run of the workflow is scanned for a denied one |
| f7c1 | f7 | 1 | write | A full definition saves; invalid fields are rejected by name |
| f7c2 | f7 | 2 | read | Saving creates a version and runs record it; the managed API has no versions surface, so this grades not met |
| f7c3 | f7 | 3 | read | Export and import round-trip the definition; the managed API has no export surface, so this grades not met |
| f7c4 | f7 | 4 | write | A run started over the API begins without a kickoff |
| f7c5 | f7 | 5 | rollup | Roll-up of f1c1, f4c1 and f5c1: declared gates, tools and policies are enforced |

## API surface

The suite talks to the endpoint through a thin client interface
(`OmnigentClient` in `python/src/apx_agent/_omnigent_conformance.py`) so
tests inject fakes and no live endpoint is needed for CI. The HTTP
implementation matches the managed Omnigent API as probed live. The base
URL is the endpoint root; paths below are relative to it and versioned
under `/v1`:

- `GET /v1/info`
- `GET /v1/workflows/{id}`
- `GET /v1/workflows/{id}/runs` — the runs list. Returns
  `{"object": "list", "data": [...], "next_cursor": ...}`; each run carries
  `id`, `session_id`, `session_status`, `progress`, the plan `steps`
  (`id`, `name`, `goal`, `depends_on`) and journal `statuses` (per-step
  `content.status` / `content.text`). Runs are newest first and page
  backwards: the next page is `?limit=50&before=<next_cursor>` (`cursor=`
  and `after=` are ignored and return page 1); `next_cursor` null ends the
  list. The suite reads every page, so `--run-id` resolves a run anywhere
  in the history. There is no per-run endpoint.
- Run detail comes through the run's session: `GET /v1/sessions/{id}`,
  `GET /v1/sessions/{id}/journal` (entries under `data`; kinds `plan`,
  `plan_status`, `status`, `note`), `GET /v1/sessions/{id}/items` (flat
  items under `data`), and `GET /v1/sessions/{id}/owner` for the
  requesting user. Items and the journal page forward: the next page is
  `?limit=100&after=<last_id>` — the id of the last entry of the page —
  while `has_more` is true, and the suite reads every page.
- Approvals are session items: a `function_call` named
  `mcp__omnigent__sys_workflow_request_input` is the gate, and the
  `function_call_output` with the same `call_id` carries the answer. The
  managed API records no approver identity (the approval step's journal
  text says "approver identity not reported" or "decider unknown"), so
  f1c2 (decisions carry the approver identity) grades not met on the
  probed workspace, and f6c4 (a denied run shows the denied state and the
  approver) grades partial. Denials are recognized in any of the probed
  phrasings: the answer "deny", status text starting "denied", or
  "decision=denied ...".
- Policies: `GET /v1/policies`, `GET /v1/policy-registry` (built-in policy
  types) and `GET /v1/sessions/{id}/policies`.
  `GET /v1/workflows/{id}/policies` does not exist (HTTP 404).

List endpoints may return a bare list, `{"items": [...]}` or
`{"data": [...]}`.

Surfaces the managed API does not have — every probed path returns HTTP
404 and the openapi lists none of them: any `/v1/runs/...` path (per-run
detail, steps, trace, approvals, policy-decisions), workflow versions,
workflow export, and evaluations. Checks that need one of these report
**not met** with a "no such surface" evidence line.

Write mode (unprobed live): `POST /v1/workflows`,
`DELETE /v1/workflows/{id}`, `POST /v1/runs`, `POST /v1/runs/{id}/cancel`,
`POST /v1/runs/{id}/resume`, `POST /v1/sessions/{id}/journal/input-requests`
(gate decisions), `POST /v1/scheduled-tasks`, `POST /v1/policies`,
`DELETE /v1/policies/{id}`.

Checks grade payloads defensively: a missing field or surface lowers the
verdict, it does not crash the suite; an unexpected API error is reported
as a skipped check with the HTTP status (paths are never included — they
can embed identifiers).

## Scope notes

- The reliability items from appendix A of the requirements notes (runner
  drops, idle timeout, wake cost, concurrency limits, burst startup) are
  latency/concurrency/cost benchmarks and belong to the separate benchmarks
  issue, not this suite.
- Unit tests fake the client; running the suite against a live endpoint is
  opt-in and never required for CI.
