# Declarative workflow spec and the Omnigent plan compiler

apx-agent's workflow definition as a declarative, reviewable spec — in the
style of an agent development kit — plus a compiler that lowers a spec to a
managed Omnigent **saved workflow** (plan template). The spec is the contract
the governed-workflow features hang off: steps and dependencies, typed inputs
and outputs, approval gates, tools, agent references, policies, identity mode
and a spec version, each with a place to be declared and validated.

Everything here is offline. The compiler is a pure function from spec to
payload; nothing calls a workspace, an endpoint or a model.

- Spec loader / validator / compiler / read-back:
  `python/src/apx_agent/_workflow_spec.py`
- JSON Schema (generated from the models, checked in):
  `python/src/apx_agent/schemas/workflow_spec_v1.schema.json`
- CLI dry-run: `apx-agent workflow validate|compile <spec>`
- Example: `python/examples/omnigent-workflow-spec/` (expense approval)

## The platform format the compiler targets

Modelled on Omnigent's public sources (`omnigent-ai/omnigent`:
`omnigent/entities/workflow.py`, `omnigent/entities/session_journal.py`,
`omnigent/server/schemas.py`). A saved workflow is:

```json
{
  "name": "expense-approval",
  "description": "What the workflow is for.",
  "steps": [
    {"id": "fetch_expenses", "name": "Fetch expenses",
     "goal": "Markdown: what the step reads, does and produces.",
     "depends_on": []}
  ]
}
```

- `name`: one line, whitespace-collapsed, at most 80 characters.
- `description`: non-empty, at most 2,000 characters.
- `steps`: at most 100; each step exactly `{"id", "name", "goal",
  "depends_on"}` — unknown fields are rejected. `id` matches
  `[a-z0-9][a-z0-9_-]{0,63}`; `name` is one non-empty line; `goal` is
  Markdown or null; `depends_on` lists IDs of steps in the same workflow.
  IDs are unique, dependencies must exist, and the graph is acyclic. The
  normalized plan is capped at 32 KiB of JSON.

That is the whole format. There is no place on a saved workflow to declare
tools, typed inputs or outputs, policies, approval gates or identity — the
gaps below.

## Spec format (v1)

A spec is YAML or JSON. The JSON Schema is the artifact above; the reference
here is the same content in prose. Unknown fields anywhere are rejected, and
every validation error names the field (`steps[1].depends_on: unknown step
id(s): fetch`).

| Field | Type | Meaning |
| --- | --- | --- |
| `spec_version` | int, must be `1` | Spec format version. |
| `name` | string, 1–80 chars | Workflow name; becomes the platform `name`. |
| `description` | string, 1–2,000 chars | What the workflow is for; becomes the platform `description`. |
| `identity.mode` | `session_owner` \| `per_hop_obo` | Who the steps act as. `session_owner` is the platform behaviour today; `per_hop_obo` is declared and reported as a gap. |
| `inputs` | object JSON Schema | Typed workflow inputs (`type: object` with `properties` / `required`). |
| `outputs` | object JSON Schema | Typed workflow outputs, same form. |
| `tools` | map of name → tool | Declared tools; steps reference them by map key. |
| `policies` | map of name → policy | Declarative policies over steps. |
| `steps` | list of 1–100 steps | The workflow graph. |

Tool: `kind: uc_function` (with `name`, a three-part UC name), `kind:
mcp_service` (with `name`, a three-part Unity Catalog MCP service name —
rejected unless it is exactly `catalog.schema.service` — plus an optional
`tools` allowlist naming which of the service's tools the workflow may call),
`kind: genie_space` (with `space_id`) or `kind: python` (with `entrypoint`,
`module:function`), plus an optional `description`. Each kind takes exactly
its one locator field; only `mcp_service` may set `tools`.

Policy: `effect: allow | ask | deny`, `steps: [<step ids>]`, `reason` — the
apx `PolicyGate` vocabulary, declared rather than wired.

Step:

| Field | Type | Meaning |
| --- | --- | --- |
| `id` | string, `[a-z0-9][a-z0-9_-]{0,63}` | Stable step ID. |
| `name` | string, 1–80 chars | One-line title. |
| `goal` | string (Markdown) or null | What the step reads, does and produces. |
| `depends_on` | list of step IDs | Steps that must be done first. |
| `tools` | list of tool names | Tools the step may call (keys of `tools`). |
| `gate` | gate object | Approval gate before the step's side effect. |
| `output` | JSON Schema | The step's typed output. |
| `agent` | string or null | Registered agent name (Agent Registry) that runs the step; resolved at runtime, not by the compiler. |

Gate: `decisions` (non-empty subset of `approve`, `deny`), `approvers`
(non-empty list of `role:<name>` or `user:<email>` — generic principals, never
baked-in identities), and `reason`.

The typed-schema subset (`inputs`, `outputs`, step `output`): `type` (one of
`string`, `number`, `integer`, `boolean`, `array`, `object`, `null`),
`description`, `properties`, `items`, `required`, `enum`. `required` names
must exist in `properties`.

## Validation

`parse_workflow_spec` (or `load_workflow_spec` for a file) rejects, naming
the field and the offending value:

- unknown fields at any level (top level, step, gate, tool, schema node);
- bad types: wrong scalar types, an unknown JSON-Schema `type`, a bad
  `spec_version`, a malformed step `id`, a gate decision outside
  `approve`/`deny`, an approver that is not `role:`/`user:`-prefixed, an
  unknown tool `kind`, a `mcp_service` tool `name` that is not exactly
  `catalog.schema.service`, an empty step `agent`;
- graph errors: duplicate step IDs, a dependency on a step not in the spec,
  a dependency listed twice, and cycles (`steps: dependencies form a cycle
  among: a, b`);
- cross-reference errors: a step naming an undeclared tool, a policy naming
  an unknown step;
- size limits: name/description lengths, 1–100 steps.

## The compiler

`compile_workflow(spec)` returns the platform payload and a gap report:

```python
WorkflowCompile(
    payload={"name": ..., "description": ..., "steps": [...]},
    unsupported=[UnsupportedField(path="steps[2].gate", reason="..."), ...],
)
```

The payload maps what the platform supports — `name`, `description`, and each
step's `id`/`name`/`goal`/`depends_on`, normalized the way the platform
normalizes (whitespace-collapsed names, trimmed goals). Compilation fails if
the payload would exceed the platform's 32 KiB plan limit.

Every other declared field is listed in `unsupported` with its spec path and
what the platform lacks — nothing is dropped silently:

| Spec field | Gap |
| --- | --- |
| `identity.mode` (when `per_hop_obo`) | The platform runs every step as the session owner; per-hop identity has no representation. (`session_owner` matches the platform, so it is not reported.) |
| `inputs`, `outputs` | A saved workflow declares no typed inputs or outputs; a run starts from the description and step goals. |
| `tools.<name>` | A saved workflow declares no tools; the executing agent picks tools itself. |
| `policies.<name>` | The platform has no policy declarations on saved workflows. |
| `steps[i].tools` | A platform step is a prose goal; it cannot declare the tools it may call. |
| `steps[i].gate` | A platform step has no structured approval gate; approval is the session's elicitation flow, not part of the plan. |
| `steps[i].output` | A platform step has no typed output declaration. |
| `steps[i].agent` | A platform step has no agent binding; the named agent is resolved from the Agent Registry when the workflow runs. |

## Resolving the registry references (plan)

Two declarations point into the registries and are deliberately *not*
resolved by this compiler — they validate, and the compiler reports them as
gaps:

- **`mcp_service` tools** name a Unity Catalog MCP service. Resolution is the
  Tool Registry path: Unity Catalog objects reached through Unity Gateway are
  the source of truth (#1430), and `apx-agent tools list --kind mcp_service`
  already discovers the same services by their three-part name, read-only. A
  runtime binder would look the service up in Unity Catalog, check the
  caller's grants, expose only the declared `tools` allowlist, and fail
  closed when the service is missing or not granted.
- **`steps[i].agent`** names an agent registered in the Agent Registry
  (`<catalog>.apx.agent_registry`; `docs/running/agent-registry.md`). A
  runtime binder resolves the name through `resolve_agent_endpoint` in
  `apx_agent._publish` (#1439) — the name-plus-stage lookup behind
  `remote_agent_tool(agent=...)` — and hands the step to that endpoint with
  per-hop identity (`docs/design/a2a-trust-model.md`). Wiring the binder is
  out of scope here — the spec only declares the reference so specs stay
  portable and governance can see which agents a workflow uses.

## Round-trip

`parse_saved_workflow` re-implements the platform's normalization and checks
(the same field set, step-ID form, uniqueness, dependency and cycle rules,
size caps) for read-back: it accepts a create body or the server's workflow
object (`GET /v1/workflows/{id}`) and returns the platform-supported view.
`platform_view(spec)` projects a spec onto that same view, and the round-trip
tests assert

```python
parse_saved_workflow(compile_workflow(spec).payload) == platform_view(spec)
```

— compiling and reading back preserves exactly the platform-supported parts
of the spec. The same check runs against a recorded server workflow object
(placeholder IDs; `python/tests/fixtures/workflow_spec/`).

## Dry-run

```bash
apx-agent workflow validate python/examples/omnigent-workflow-spec/expense-approval.yaml
apx-agent workflow compile  python/examples/omnigent-workflow-spec/expense-approval.yaml [--output payload.json]
```

`compile` prints `{"payload": ..., "unsupported": ...}` and sends nothing
anywhere. The expense-approval example's expected output is checked in next
to the spec (`expense-approval.compiled.json`) and pinned by a test.
