# Policies at four phases

ALLOW / ASK / DENY policies (`FunctionPolicy`, `PromptPolicy`) compose with
max-action semantics — DENY beats ASK beats ALLOW — and one `PolicyGate`
enforces them at the four lifecycle points of a turn, wired onto the hook
surfaces the agent already has:

```python
from apx_agent import Agent, FunctionPolicy, LabelSchema, PolicyAction, PolicyGate, PolicyResult

gate = PolicyGate(
    [no_external_email, no_sensitive_output],
    label_schema=LabelSchema({"sensitivity": ("public", "internal", "pii")}),
)
agent = Agent(
    tools=[...],
    before_tool=gate,                        # tool_call phase
    after_tool=gate.check_tool_result,       # tool_result phase
    input_guardrails=[gate.check_input],     # request (input) phase
    output_guardrails=[gate.check_output],   # response (output) phase
)
```

Each policy declares the phases it fires at; the default is `("tool_call",)`:

```python
FunctionPolicy(fn, phases=("request",))            # input only
PromptPolicy("Deny PII in tool output.", model=EP, phases=("tool_result",))
```

## The four phases

| Phase | Hook surface | DENY behavior |
|---|---|---|
| `request` (input) | `input_guardrails=[gate.check_input]` | The turn short-circuits: the policy reason becomes the agent's reply and the model is never called. |
| `tool_call` | `before_tool=gate` | The tool call aborts with the reason as an error tool result. ASK pauses for human approval (see below). |
| `tool_result` | `after_tool=gate.check_tool_result` | The tool's output is replaced: the model reads the policy reason as an error tool result instead of the raw output. |
| `response` (output) | `output_guardrails=[gate.check_output]` | The reply is replaced by the policy reason. |

**ASK degrades to a block off the tool-call phase.** Approval is keyed on
tool name + arguments and only exists at `tool_call`. At the input,
tool-result and output phases an ASK verdict blocks the content — fail-closed,
never a silent pass — and no pending approval is recorded.

Prompt policies are fail-closed at every phase: a classifier error or an
unparseable verdict is a DENY, so a broken classifier can never become a
silent ALLOW.

## Label policies — state across phases

A policy result may set labels on the conversation (`PolicyResult(..., set_labels={...})`).
Labels accumulate on the gate and are visible to policies in later phases of
the same conversation via `PolicyEvent.labels`, so cross-phase rules are
expressible: a tool-result policy marks what the conversation touched, and an
output policy refuses to leak it.

```python
def mark_sensitive(ev):
    if ev.tool_name == "read_table":
        return PolicyResult(PolicyAction.ALLOW, set_labels={"sensitivity": "pii"})
    return PolicyResult(PolicyAction.ALLOW)

def no_leak(ev):
    content = ev.content if ev.content is not None else ""
    if ev.labels.get("sensitivity") == "pii" and "secret" in content:
        return PolicyResult(PolicyAction.DENY, reason="conversation read sensitive data")
    return PolicyResult(PolicyAction.ALLOW)

gate = PolicyGate(
    [
        FunctionPolicy(mark_sensitive, phases=("tool_result",)),
        FunctionPolicy(no_leak, phases=("response",)),
    ],
    label_schema=LabelSchema({"sensitivity": ("public", "internal", "pii")}),
)
```

With a `LabelSchema`, labels are **monotonic**: a declared label only moves
forward along its declared order (`low → high`, never back), and an
undeclared label is set-once. A value outside the declared order raises
`ValueError` — a policy/schema mismatch is a misconfiguration, not something
to silently clamp. Labels still accumulate on DENY: "this conversation
attempted X" is exactly the signal later phases restrict on. Without a
schema, label accumulation keeps the legacy last-write-wins behavior.

## Tag-driven rules from Unity Catalog (#1434)

Approval requirements can be governed with the tool instead of copied into
each agent's configuration. Owners tag the UC object a tool is bound to (the
`catalog.schema.function` that `@tool(uc=...)`, `uc_function_tool` or
`uc_tool` names) with two lowercase tags:

| Tag | Values | Rule |
|---|---|---|
| `apx_risk` | `low` < `medium` < `high` | A call asks for approval when the risk is at or above the policy's `ask_at` (default `high`). |
| `apx_approval` | `required` | Every call asks for approval. This is the only valid value — to exempt a tool, remove the tag. |

```python
from apx_agent import Agent, PolicyGate, UCTagPolicy, tool_uc_names, uc_tag_reader
from databricks.sdk import WorkspaceClient

ws = WorkspaceClient()
agent_tools = [...]
gate = PolicyGate([
    UCTagPolicy(uc_tag_reader(ws), tool_uc_names=tool_uc_names(agent_tools)),
])
agent = Agent(tools=agent_tools, before_tool=gate)
```

`tool_uc_names(tools)` reads each tool's declared UC object (the `uc_tool`
binding or the `uc_function` resource), and `uc_tag_reader(ws)` reads the
object's tag assignments through the workspace client (`entity_type=
"function"` by default; pass the enclosing entity's type if a workspace
rejects tag assignments on functions).

**Fail closed.** When the tags cannot be read, or carry a value outside the
convention, the verdict is ASK — the call requires a human decision, never a
silent allow. A readable object with no governing tag abstains, and other
policies decide. Tools absent from `tool_uc_names` are not tag-governed.

**Unity Gateway.** Unity Gateway policies govern model and MCP-service
traffic (budgets, rate limits, guardrails); there is no supported mapping
from UC object tags to a Gateway policy that enforces per-tool approval.
The local `UCTagPolicy` rule is the enforcement point, and the tag values
above are the intended source if such a mapping arrives. Creating or
changing Gateway policies automatically stays out of scope (#1434).

## Audit

Every non-abstaining policy evaluation is recorded on `gate.decisions` as a
`PolicyDecision` (phase, policy name, verdict, reason, requested label
changes, audit attributes, UTC timestamp), and logged. Non-ALLOW verdicts
are also stamped on the active trace span as `apx.policy.phase` /
`apx.policy.action` / `apx.policy.reason`, so a trace shows which phase
gated the turn. A policy may attach extra audit attributes
(`PolicyResult(..., attrs={...})`); the tag-driven rules record the fired
condition in `apx.policy.rule` (e.g. `uc_tag:apx_approval=required`, or
`uc_tag:unreadable` on the fail-closed path) and the tag values that were
read in `apx.policy.uc_tags`.

The ASK approval flow at the tool-call phase is unchanged — see the
`PolicyGate` docstring and `safety/callbacks.md` for the approve/retry
contract.
