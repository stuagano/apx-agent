# omnigent-workflow-spec — expense approval

An [Omnigent](https://omnigent.ai/docs)-targeted declarative workflow spec:
an expense-approval workflow whose reimbursement step sits behind a human
approval gate, declared in the apx workflow-spec format (steps and
dependencies, typed inputs and outputs, an approval gate, tools — a UC
function, a UC MCP service with a tool allowlist and a Genie space — an agent
reference, a policy, identity mode and a spec version).

- `expense-approval.yaml` — the spec.
- `expense-approval.compiled.json` — the checked-in compiler output: the
  Omnigent saved-workflow payload (`POST /v1/workflows` body) plus the report
  of every declared field the platform format cannot represent yet. A test
  keeps it in sync with the compiler.

## Dry-run (offline — no workspace, no endpoint, no model calls)

```bash
apx-agent workflow validate python/examples/omnigent-workflow-spec/expense-approval.yaml
apx-agent workflow compile  python/examples/omnigent-workflow-spec/expense-approval.yaml
```

`validate` checks the spec against the format (unknown fields, missing
dependencies, cycles, bad types — every error names the field). `compile`
prints the payload and the unsupported-field report; add `--output payload.json`
to write just the payload. Nothing is sent anywhere — the compiler is a pure
function from spec to payload.

## What the compile output shows

The platform saved-workflow format carries the name, description and the step
graph (`id`, `name`, `goal`, `depends_on`) — that is the whole `payload`. The
`unsupported` list is the gap report for the Omnigent Workflows team: typed
inputs and outputs, tool declarations (the UC function, the UC MCP service
with its tool allowlist, and the Genie space), the `agent` reference on
`fetch_expenses` (a registered agent name, resolved from the Agent Registry
at runtime), the policy, the approval gate on `post_reimbursement`, and
per-step output schemas have no representation in the platform format today.
The spec's `identity.mode: session_owner` matches the platform's behaviour,
so it is not reported; `per_hop_obo` would be.

See `docs/design/workflow-spec.md` for the format reference and the gap list.
