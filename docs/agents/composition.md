# Agent composition

APX is a declarative agent-graph platform. You declare capability leaves, the
control graph that connects them, and the governance and state attached to that
graph. APX compiles the declaration to the served runtime; there is no separate
pipeline product or runner to wire by hand.

## The graph model

Capability leaves do work:

| Leaf | Purpose |
|---|---|
| `Agent` / `LlmAgent` | Model reasoning with typed tools and callbacks. `Agent` is the short public alias for `LlmAgent`. |
| `DataAgent` | An `LlmAgent` grounded in governed Unity Catalog data, with SQL and optional data-service tools. |
| `CoworkerAgent` | A `DataAgent` configured to join two landed source systems around a business key and objective. |

Graph-control primitives decide when leaves run:

| Primitive | Control contract |
|---|---|
| `SequentialAgent` | Run children in a fixed order; each step receives prior context. |
| `ParallelAgent` | Run independent children concurrently and gather their results. |
| `RouterAgent` | Let a model choose one branch from a closed set. |
| `KeywordRouter` | Choose one branch by deterministic, case-insensitive keyword matching. |
| `LoopAgent` | Repeat a local leaf until it calls `finish_loop()` or reaches its cap. |
| `HandoffAgent` | Let one local peer transfer conversational control to another. |

The graph does not replace the declarations attached to it. Tools and their
governed resources, service policies and guardrails, memory and session
backends, model and tool callbacks, and template-built leaves remain part of
the same agent declaration. See [Tools](../tools/overview.md), [Service
policies](../reference/service-policies.md), [Sessions and
memory](../running/sessions-and-memory.md), [Callbacks](../safety/callbacks.md),
and [Configuration](../reference/configuration.md).

## One logical graph across app boundaries

A named binding, declared with `bindings=` on the root agent, changes where one logical leaf executes without changing the
Python graph:

```toml
[tool.apx]
experiment = "/Shared/research-assistant"
```

```python
from apx_agent import Agent, RouterAgent, SequentialAgent

data = Agent(name="data", description="Looks up governed account facts.")
pricing = Agent(name="pricing", description="Produces an approved price.")
review = SequentialAgent([data, pricing], name="review")
root = RouterAgent(
    agents=[data, review],
    bindings={"pricing": "$PRICING_APP_URL"},
)
```

`pricing` is still a normal named leaf in source and in the visible topology.
At startup, APX resolves the environment reference and binds that one leaf to
the peer's A2A transport internally. Generated customer code remains the
logical graph: it does not import a transport implementation or embed the
environment reference or card URL.

Binding validation fails closed. A binding must name exactly one logical leaf,
the reference must resolve to a valid HTTP(S) A2A card location, and invalid or
ambiguous declarations stop startup rather than silently choosing a target.

The same declared `root` serves all supported ingress protocols:

- `POST /invocations`
- `POST /responses`
- A2A `message/send` on `POST /`

The router's direct `data` answer is an ordinary terminal graph branch: it does
not make an A2A call. If the router selects `review`, the local `data` step runs
before the bound `pricing` leaf. This is one graph with different terminal
paths, not a local graph plus a second transport workflow.

Named remote bindings are supported in `SequentialAgent`, `ParallelAgent`,
`RouterAgent`, and `KeywordRouter` positions. They are not supported in
`LoopAgent` or `HandoffAgent` control positions: remote loop completion and
remote handoff need control semantics that the current A2A surface does not
provide, so APX rejects those declarations.

## SequentialAgent

Each step receives the accumulated conversation, including the previous
step's result. Use it when order is part of the contract.

```python
from apx_agent import Agent, SequentialAgent

research = Agent(
    name="research",
    instructions="Collect the governed facts needed for the request.",
)
review = Agent(
    name="review",
    instructions="Review the facts and produce the final response.",
)
root = SequentialAgent([research, review], name="research_review")
```

Set `output_key` on a producing `Agent` and reference `{key}` in downstream
instructions when a named state value is clearer than conversation context.
Tools that read or write several values can use `Dependencies.State`; see
[custom-tool state sharing](../tools/custom-tools.md#share-state-within-an-invocation).

### Typed step contracts

Add `output_schema` to a producing leaf when the next step needs validated data:

```python
from pydantic import BaseModel, ConfigDict, Field
from apx_agent import Agent, SequentialAgent


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: int
    evidence: list[str] = Field(min_length=1)


pipeline = SequentialAgent([
    Agent(
        name="extract",
        instructions="Extract a finding from the supplied records.",
        output_schema=Finding,
        output_key="finding",
    ),
    Agent(name="summarize", instructions="Summarize this finding: {finding}"),
])
```

The producer strictly validates its final JSON before writing `finding`.
The consumer receives the validated dict rendered as JSON in its instructions.
If validation or a guardrail rejects the result, `OutputValidationError` stops
the sequence before the consumer runs. There is no automatic retry; escalation
requires the explicit policy described below.

Direct `run()` and `stream()` on a sequence with typed leaves use the compiled
shared-state runtime. Nested sequence instructions remain scoped to their own
children. Typed answers are buffered until accepted; typed sequences emit
compiled step outputs instead of the untyped direct runner's Markdown step
headers. These sequences require compiler-supported agent types. Parallel
branches and loop bodies reject typed declarations; `HandoffAgent` members
may declare them — see [Routing](routing.md#contracts-between-members).
See [LlmAgent typed output](llm-agent.md#typed-output) for errors and schema options.

### Contract checks at construction

When two adjacent steps both declare contracts and the producer publishes the
slot the consumer reads (`output_key` equals `input_key`), the sequence checks
at construction that the producer's output contract satisfies the consumer's
input contract: every required input field must exist in the output schema
with a compatible type. A mismatch raises at construction naming both steps:

```python
SequentialAgent([
    Agent(name="extract", output_schema=Finding, output_key="finding"),
    Agent(name="review", input_schema=ReviewInput, input_key="finding"),
])
# ValueError: Contract mismatch: 'extract' output does not satisfy 'review'
# input: missing required field 'verdict'
```

A step that declares no contract is unchecked, so existing untyped chains
behave exactly as before. When the slots differ, the consumer's typed input
arrives from the caller's data part or an earlier step, so no direct contract
is checked either.

A step may instead be a `{ContractType: agent}` mapping, which routes by
output contract type instead of agent name: the mapping resolves at
construction against the previous step's declared `output_schema` (base
classes included), so the selected branch is fixed before any run and its own
input contract is checked like any other step. A mapping with no matching
route, or one whose previous step declares no `output_schema`, raises at
construction:

```python
pipeline = SequentialAgent([
    Agent(name="extract", output_schema=Finding, output_key="finding"),
    {Finding: Agent(name="review", input_schema=Finding, input_key="finding"),
     Report: Agent(name="summarize")},
])
```

The same contract can be declared on a named remote leaf: an attached data part
is validated directly before `output_key` is written. See
[structured step payloads](../multi-agent/a2a.md#structured-step-payloads) for
the A2A and Responses transport formats.

### Timeouts and opt-in escalation

Give a leaf a positive finite `timeout_s` to limit its invocation. Set
`on_failure="escalate"` on a sequence to turn a deadline, explicit typed
unavailability, or output-schema failure into a terminal structured result:

```python
pipeline = SequentialAgent([
    Agent(name="research", tools=[query_genie_space], timeout_s=30,
          output_schema=Finding, output_key="finding"),
    Agent(name="review", instructions="Review {finding}", timeout_s=30),
], name="review_pipeline", on_failure="escalate")
```

`Finding` is the application's output model; `query_genie_space` is its tool.
Omitting `timeout_s` leaves the step unbounded. `on_failure="raise"` is the
default and preserves existing exception/tool-result behavior. A configured
deadline still raises a `TimeoutError` when escalation is disabled.

An opted-in chain recognizes a tool's top-level JSON
`{"availability": "unavailable", "capability": "genie", "error": "..."}`
before another model turn. It does not inspect arbitrary prose for failure
words. A failed step publishes neither its success `output_key` nor partial
keyed-state changes, and no downstream step runs. Completed typed outputs are
included as evidence; rejected output and raw upstream errors are excluded.

For example, a deadline after a completed research step produces:

```json
{
  "status": "escalated",
  "availability": "unavailable",
  "capability": "agent",
  "error": "Step exceeded its declared time budget.",
  "reason": "timeout",
  "failed_step": ["review_pipeline", "review"],
  "evidence": [
    {"step": ["review_pipeline", "research"], "output_key": "finding",
     "data": {"record_id": 42, "evidence": ["record 42"]}}
  ]
}
```

Other reasons are `unavailable` and `schema_miss`. The final answer carries
this JSON plus an A2A DataPart. Direct `run()` and `stream()` remain string
APIs; served Responses and non-streaming ChatAgent calls expose the part in
`custom_outputs.apx_data_parts`. Remote bindings validate the fixed escalation
schema and propagate the failure without trying to accept it as the leaf's
success schema. Text-only peers cannot propagate typed unavailability reliably.

Nested sequence failures stop outer downstream steps as well. An outer
escalation policy applies through its nested sequences; an inner opted-in
sequence's terminal packet also stops an outer default sequence. Routing to
sequences is supported. Parallel, loop, and handoff compositions containing
step policies are rejected in this increment.

The budget covers a leaf invocation, including its model/tool loop, guards,
validation, and lifecycle hooks. Async cancellation is cooperative. For
synchronous tools, the existing cancellable worker lets the chain stop waiting
and discard a late result. Work already dispatched remotely or running in a
worker may continue: timeout does not imply hard termination or rollback.
Input/output guardrail rejections, approvals, external cancellation, and
unexpected exceptions retain their existing behavior rather than becoming
schema-failure packets. No automatic retry or repair is added.

See the [implementation contract](../design/sequential-escalation.md).

### A HandoffAgent stage in a fixed pipeline

Mix fixed and model-routed stages by nesting a `HandoffAgent` as one step of a
`SequentialAgent`. The sequence owns the order; inside the handoff stage the
members' models choose the routing, as in a standalone
[HandoffAgent](routing.md#handoffagent--peer-handoff-mid-conversation).

```python
from apx_agent import Agent, HandoffAgent, SequentialAgent

pipeline = SequentialAgent([
    Agent(name="intake", instructions="Summarize the incoming request."),
    HandoffAgent(
        agents={
            "analyst": Agent(name="analyst", instructions="Analyze the request."),
            "reviewer": Agent(name="reviewer", instructions="Review the analysis."),
        },
        start="analyst",
    ),
    Agent(name="writer", instructions="Write the final response."),
])
```

The composition is dependable on both the direct `run()` path and the compiled
runtime:

- A member that receives a transfer also receives the outputs of the earlier
  sequence steps — the conversation the handoff stage started with — not just
  the original user query. Typed step outputs published to an `output_key`
  arrive as keyed state as well (see
  [contracts between members](routing.md#contracts-between-members)).
- A transfer is consumed once: after control moves, the receiving member runs
  once and its answer ends the handoff stage unless it transfers again. The
  earlier transfer's tool call never re-runs a member up to `max_handoffs`.
- The next sequence step receives the handoff stage's final answer once, with
  no repeated member outputs mixed in.

The reverse nesting is not supported: a `SequentialAgent` cannot be a
`HandoffAgent` member, and compiling one fails with a `ValueError` naming the
member (construction stays permissive because remote-leaf binding resolution
builds such trees before compile). Choose the nesting by who owns the order: a
plain `SequentialAgent` of `LlmAgent` steps when the whole path is fixed, a
sequence with handoff stages when one stage routes between specialists, and a
top-level `HandoffAgent` when the model owns the entire route.

### Step start events in the stream

Each step of a `SequentialAgent` announces itself when it begins, so a client
can show every step as its own agent row — including steps after the first and
steps with an `output_schema`, whose output is buffered until it finishes. The
event is emitted just before the step runs; framework nodes (`_continue_<i>`
and the internal start markers) announce nothing.

The payload is the same dict on every path:

```json
{
  "type": "step_started",
  "sequence": "pipeline",
  "step": "analyze",
  "index": 1,
  "path": ["pipeline", "analyze"]
}
```

`sequence` is the name of the sequence the step belongs to, `index` its
0-based position in that sequence, and `path` the step's path from that
sequence's root (`["<sequence>", "<step>", …]` for nested sequences). On
nested runs streamed with `subgraphs=True` (the default for sequences without
step contracts), the stream namespace carries the outer ancestry on top of
`path`.

Where the event surfaces:

- **Responses streaming**: a `response.apx_step_started` event with the
  payload under `step_started`. Clients that ignore the unknown event type see
  exactly the text, items and ordering they saw before.
- **ChatAgent streaming** (`predict_stream`): a chunk with an empty delta and
  the payload under `custom_outputs["step_started"]` — the same convention as
  `approval_required`.
- **`run_graph_turn`**: pass `emit_event=<callback>` and the payload arrives
  as a dict; without it the events are dropped.
- **The compiled graph directly**: stream with `stream_mode` including
  `"custom"` and read the payload from the `"custom"` items.

Paths that do not carry it: the non-streaming `invoke`/`predict` paths (no
stream), the `LangGraphExecutor` (text-only surface), and runs whose root
agent is contract-protected with `subgraphs=False` streaming — there, only the
root sequence's own steps announce (nested sequences' internals do not stream,
as before #1450).

## ParallelAgent

Use parallel composition for independent work that can run concurrently.

```python
from apx_agent import Agent, ParallelAgent

root = ParallelAgent([
    Agent(name="research", instructions="Collect governed source facts."),
    Agent(name="review", instructions="Check the request against policy."),
])
```

## RouterAgent and KeywordRouter

`RouterAgent` makes one model-directed branch choice. `KeywordRouter` makes a
zero-model-cost substring match and falls back to its declared default. Both
return after the selected branch finishes.

Use `RouterAgent` when the distinction is semantic. Use `KeywordRouter` when
the route is an explicit lexical rule. See [Routing](routing.md).

## LoopAgent and HandoffAgent

`LoopAgent` repeats its local body until `finish_loop()` or `max_iterations`.
Nested iteration budgets multiply, so set every cap deliberately;
`max_iterations=0` is a hard stop, not an unlimited mode.

`HandoffAgent` gives local named peers model-visible transfer tools and moves
control to the selected peer. Use it when the original agent should leave the
conversation rather than receive a sub-agent result.

These are local control protocols. Do not place a remotely bound leaf in their
control positions.

## `agent_tool`: model-directed delegation

`agent_tool` exposes an agent as a typed tool. The parent model decides whether
to call it, what input to pass, and whether to call it again; the parent remains
in control after the result returns.

```python
from apx_agent import Agent, agent_tool

research = Agent(
    name="research",
    description="Collects governed evidence for a question.",
)

router = Agent(
    name="router",
    instructions="Answer directly when possible; delegate evidence gathering when needed.",
    tools=[
        agent_tool(
            research,
            name="ask_research",
            description="Collect governed evidence before answering.",
        )
    ],
)
```

The tool `name` and `description` are the model's delegation contract. Use
`agent_tool` for discretionary or repeated delegation; use a graph-control
primitive when the edge itself is part of the declared contract.

Existing URL-based sub-agent declarations remain supported for compatibility.
For new deterministic cross-app graph edges, prefer a named logical binding so
source, generated code, and topology describe the role rather than its
transport.

Identity propagation is scoped per hop: the calling user's OBO identity is for
the peer's tool and governed data access. The peer's model calls use the peer
application's service principal, not the caller's OBO token (#633). See [A2A
authentication](../multi-agent/a2a.md#app-to-app-authentication).

## Choosing a control edge

| Need | Use |
|---|---|
| Fixed order | `SequentialAgent` |
| Concurrent fan-out and gather | `ParallelAgent` |
| One semantic branch choice | `RouterAgent` |
| One lexical branch choice | `KeywordRouter` |
| Bounded local refinement | `LoopAgent` |
| Local conversational transfer | `HandoffAgent` |
| Parent-controlled discretionary delegation | `agent_tool` |
