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

A step with `output_schema` must return bare JSON: the producer's final
answer is parsed and validated strictly before it is written to `output_key`.
Two wrapping mistakes are recovered instead of rejected — a valid JSON object
followed by one stray trailing `}`, and an answer wrapped in a Markdown code
fence — the single JSON object is extracted and validated as usual. Every
other malformed answer (trailing commas, prose around the object, two
objects) still raises `OutputValidationError`. There is no retry or
re-prompt; escalation is the explicit policy described below.

### Contract refs

A declaration can name another step's contract instead of repeating the
class. `agent:<id>` resolves to the sibling step's declared `output_schema`,
and `tool:<id>` resolves to the input schema of a Python tool declared on a
sibling step:

```python
pipeline = SequentialAgent([
    Agent(name="extract", output_schema=Finding, output_key="finding"),
    Agent(name="review", input_schema="agent:extract", input_key="finding"),
])
```

Refs resolve at construction against the sibling steps of the declaring
`SequentialAgent` or `HandoffAgent`, before the contract checks run, so a
resolved ref is checked like a direct declaration. A ref that names no
sibling agent or tool, or a chain of refs that loops, raises at construction
naming the ref:

```python
SequentialAgent([Agent(name="extract", output_schema="agent:ghost")])
# ValueError: unknown contract ref 'agent:ghost': ...
```

Refs are scoped to the composition that declares them. A leaf compiled on its
own — or under `ParallelAgent` / `RouterAgent`, which do not resolve refs —
fails at compile with an error naming the unresolved ref.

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
is checked either. That is deliberate, not a gap: adjacent typed steps with
different keys exchange no data across that edge, so comparing their schemas
would flag compositions where the consumer legitimately reads an earlier
step's slot or the caller's data part. The checked edges are the ones that
carry data.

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

### Own findings only

A step's output carries only its own findings. The framework forwards earlier
outputs — sequential steps see them in the shared conversation and keyed
state, and handoff receivers get earlier hop outputs explicitly — so a step
that copies an upstream output into its own duplicates data that can drift
from the source. `apx_agent._contracts.nested_upstream_outputs(output,
keyed_state)` returns the keyed slots whose output the step's output nests a
copy of, at any depth; call it from an output guardrail or a callback to flag
the copy.

### Grounded figures

Set `grounded=True` on a leaf to append one instruction to its system
message: quote only figures present in its input, and never invent or
estimate a figure. It is off by default and pairs well with typed contracts —
a producer that must forward the numbers it was given, unembellished.
Grounding text reaches leaves that run through the compiled runtime — an
`output_schema`, a `{key}` template, or a step policy (`timeout_s`,
escalation) routes a leaf there, and every member of a compiled composite
(typed sequences, `HandoffAgent`) is compiled. Leaves that declare no
contracts and run directly are unchanged.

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

Each step also announces when it ends, so a client can mark its row done and
show how long the step took. A matching `step_completed` event is emitted just
after the step finishes, with the same identity fields:

```json
{
  "type": "step_completed",
  "sequence": "pipeline",
  "step": "analyze",
  "index": 1,
  "path": ["pipeline", "analyze"],
  "status": "completed",
  "duration_s": 1.204
}
```

`status` is `completed` when the step finished normally, `halted` when its
declared status is one of the sequence's `halt_statuses` (the sequence ends
there), and `escalated` when the step failed and the sequence is escalating
(`on_failure="escalate"`). `duration_s` is wall-clock seconds from the step's
start event to its completion — it includes any approval wait if the step
paused mid-flight — and is omitted when unknown (a turn resumed from a
checkpoint written before this event existed). Completed events stream in
completion order: a nested sequence's internal steps complete before the
outer sequence's marker for that sequence step.

Where the events surface (both types, on every streaming path):

- **Responses streaming**: `response.apx_step_started` and
  `response.apx_step_completed` events with the payload under `step_started` /
  `step_completed`. Clients that ignore the unknown event types see exactly
  the text, items and ordering they saw before.
- **ChatAgent streaming** (`predict_stream`): a chunk with an empty delta and
  the payload under `custom_outputs["step_started"]` /
  `custom_outputs["step_completed"]` — the same convention as
  `approval_required`.
- **`run_graph_turn`**: pass `emit_event=<callback>` and each payload arrives
  as a dict; without it the events are dropped.
- **The compiled graph directly**: stream with `stream_mode` including
  `"custom"` and read the payloads from the `"custom"` items.
- **The durable SSE stream** (durable host): the markers ride the invocation's
  event stream as `agent.step.started` / `agent.step.finished` — the same
  payload under the `agent.`-prefixed type — between the text deltas of the
  steps around them, alongside the `agent.handoff` events a `HandoffAgent`
  emits for its transfers ([handoffs on the stream](routing.md#handoffs-on-the-stream)).

Paths that do not carry them: the non-streaming `invoke`/`predict` paths (no
stream), the `LangGraphExecutor` (text-only surface), and runs whose root
agent is contract-protected with `subgraphs=False` streaming — there, only the
root sequence's own steps announce (nested sequences' internals do not stream,
as before #1450).

### Step output events (event sink)

A downstream multi-agent app often wants each validated step output as data it
can persist (to Postgres, a table, a queue) and dispatch subscribers on.
`event_sink=` receives one event per validated step output, for
`SequentialAgent` steps and `HandoffAgent` members, nested or not:

```python
from apx_agent import EventSink

class PostgresSink(EventSink):
    def emit(self, event):
        # {"agent": "extract", "type": "step.output",
        #  "payload": {"record_id": 42, "evidence": ["record 42"]},
        #  "request_id": "resp-<hex>", "ts": "2026-12-18T12:00:00+00:00"}
        db.execute("INSERT INTO step_events ...", event)

pipeline = SequentialAgent(
    [Agent(name="extract", output_schema=Finding, output_key="finding"),
     Agent(name="review", output_schema=Review, output_key="review")],
    event_sink=PostgresSink(),
)
```

The event shape is a plain JSON-ready dict with five keys: `agent` (the step
or member name), `type` (`"step.output"`), `payload` (the validated output,
deep-copied so the snapshot cannot be mutated by later steps), `request_id`
(the served turn's own id — the durable native invocation id, else the turn's
trace-derived `resp-<hex>` response id; `None` on untraced local runs), and
`ts` (ISO-8601 UTC). Store the whole dict and dispatch subscribers from it.

Rules:

- An event is emitted once, after the step's output passes its declared
  `output_schema` — a failed validation, guardrail rejection, or serialization
  failure emits nothing. An agent without an `output_schema` produces no
  validated step output and so no event.
- The default sink is a no-op: without `event_sink=` nothing is emitted and no
  behavior or output changes.
- A sink error is logged at warning level and swallowed — a broken sink never
  fails the turn. `emit` runs synchronously inside the step's node, so keep
  slow persistence off the hot path (queue internally if needed).
- Declare the sink on the root composed agent (or set the `EVENT_SINK`
  contextvar around the turn for serve-time injection — the served hosts
  compile per turn, so set it before the turn runs). It works on every host
  that compiles the agent: chat, responses, durable, and local runs.

This is app-facing and composable, unlike the durable runtime's
`agent.step.completed` SDK event (see
[runtime targets](../running/runtime-targets.md#exact-typed-native-workflow-artifacts)):
that event is emitted only for native-invocation steps, carries allowlisted
digests (`output_artifact={artifact_id, sha256}`) instead of the output
itself, and is not pluggable. It is unchanged by the sink; a durable native
step can emit both.

#### Dispatching subscribers (event dispatcher)

An app that persists events can also run subscribers on them.
`EventDispatcher` (`_event_dispatch.py`, kept separate from the sink and the
registry so an app can swap in its own dispatcher) wraps the persisting sink:
each event is forwarded to it first, then matching subscribers run.

```python
from apx_agent import EventDispatcher, registry_subscribers

dispatcher = EventDispatcher(
    PostgresSink(),
    registry_subscribers(spec, {"escalate": lambda payload, request: run_escalate(payload, request)}),
)
root.configure(event_sink=dispatcher)   # or the EVENT_SINK contextvar
```

`spec` is the parsed registry and `registry_subscribers` turns every leaf
that declares `subscriptions` (see [Subscriptions](#subscriptions)) into a
subscriber, pairing it with the app-provided invoker — only the app knows how
to run its agents. The invoker receives `(payload, request)`: the payload
validated against the subscriber's declared `input` contract, and a request
context of `request_id`, `source_agent`, `event_type`, `parent_event_id` and
`chain_depth`. The result is validated against the declared `output` contract
(a JSON object is required when no contract is declared) and emitted as a new
`step.output` event with `parent_event_id` set to the triggering event's id,
then dispatched like any other event — so subscriber chains form.

Events carry a generated `event_id` (`evt-<hex>`); the dispatcher adds it
when absent, and existing sinks that ignore unknown keys are unaffected.

Safety rules, all enforced by the dispatcher:

- **Dedupe** on a fingerprint of (subscriber, scope key, triggering payload);
  the scope key is the event's `request_id` unless `scope_key=` (a callable)
  or `scope_field=` (a possibly dotted path into the event, e.g.
  `"request.user_id"`) is passed. Payload keys named in
  `fingerprint_excludes=` (e.g. model-written free text) stay out of the
  fingerprint, and fingerprints live in a dedupe store — in-memory by
  default, or an app-provided `dedupe_store=` with `has(fingerprint)` /
  `add(fingerprint)` so they survive a restart. A duplicate emits a
  `subscription.skipped` event (reason `duplicate`) and is not invoked
  again; a subscription's optional `skipped_event_type` renames that event
  per subscriber (e.g. `<subscriber>.skipped`), keeping `reason`,
  `detail` and `parent_event_id`.
- **Depth cap and cycle blocking**: a chain stops after `max_depth` hops
  (default 8), and a subscriber that already produced an event in the current
  chain is not invoked again (reasons `max_depth` and `cycle`).
- **Async, bounded**: invocations run on a private background event loop, at
  most `max_concurrency` (default 4) at once, never inside the step that
  produced the event. `dispatcher.close()` stops that loop's thread
  (idempotent; a later `emit` starts a fresh one) — for tests and graceful
  shutdown.
- **Failure isolation**: an input/output contract rejection or an invocation
  error emits a `subscription.failed` event carrying an `error` message and
  never raises into the originating request; a wrapped-sink error is logged
  and swallowed, like any failing sink.
- Without subscriptions or a dispatcher nothing changes: the default sink is
  still a no-op, and a plain sink only persists.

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

## Declarative composition registry

The graph above is declared in Python. A composition registry declares the
same `LlmAgent` / `SequentialAgent` / `HandoffAgent` graph as JSON or YAML
data, so adding an agent is a registry entry plus a prompt — no Python agent
classes. One builder, `build_from_registry`, turns the registry into the
agents by calling the same constructors, with the same contract checks.

```json
{
  "version": 1,
  "agents": {
    "classify": {
      "prompt_file": "prompts/classify.md",
      "description": "Classifies an incoming support ticket.",
      "output": {"type": "object", "properties": {"category": {"type": "string"}}, "required": ["category"]},
      "output_key": "triage"
    },
    "draft": {
      "prompt": "You draft replies from the classification in {triage}.",
      "input": {"type": "object", "properties": {"category": {"type": "string"}}, "required": ["category"]},
      "input_key": "triage"
    },
    "pipeline": {"sequence": ["classify", "draft"]},
    "support_team": {"handoff": {"start": "classify", "members": ["classify", "draft"]}}
  }
}
```

```python
from apx_agent import build_from_registry, create_app

agents = build_from_registry("registry.json")  # prompt_file resolves beside the file
app = create_app(agents["pipeline"])
```

Each entry is one of three shapes:

- an **agent leaf**: `prompt` (inline text) or `prompt_file` (a UTF-8 file,
  resolved against the registry's directory), plus optional `description`,
  `tools`, `input`/`input_key` and `output`/`output_key`. `input` and
  `input_key` come as a pair; `output_key` also works alone (a plain-text
  output published to that state slot).
- a **sequence**: `{"sequence": [ids]}` — a `SequentialAgent` over the ids.
  A step may be an object `{"id": ..., "input"/"input_key"/"output"/
  "output_key": ...}` when that one use needs different contracts
  ([per-use leaf configuration](#per-use-leaf-configuration)).
- a **handoff**: `{"handoff": {"start": id, "members": [ids]}}` — a
  `HandoffAgent` whose members are agent entries (`HandoffAgent` takes
  `LlmAgent` members; sequences may nest other compositions, including a
  handoff, the way the Python classes allow). The handoff may also declare
  the `HandoffAgent` options
  ([handoff options](#handoff-options)).

Compositions may instead live in a top-level `compositions` map whose ids
may repeat an agent entry's id — a sequence named like one of its steps
([sharing an id](#sharing-an-id-between-a-composition-and-its-steps)).

Contracts are inline JSON Schema (`type`/`properties`/`required`/`items`/
`enum`/`description`) compiled to Pydantic models, so `input`/`output` reach
`input_schema`/`output_schema` and the construction-time contract checks
above apply unchanged: a sequence edge is checked when the producer's
`output_key` matches the consumer's `input_key`, and every handoff edge is
checked. Two entries declaring the same schema share one generated model.

Validation fails closed and every error names the entry and field: unknown
fields, unknown ids, duplicate ids (also at JSON/YAML parse), duplicate
members, cycles, a handoff `start` outside its members, a composition as a
handoff member, a composition id repeated across `agents` and
`compositions`, an invalid handoff option, and ids that don't match the
workflow spec's step-id pattern. A checked-in JSON Schema for the format
lives at `python/src/apx_agent/schemas/composition_registry_v1.schema.json`;
the one-of-three entry shape and the cross-entry checks are enforced by
`parse_composition_registry`, which the schema alone cannot express.

### Supplying prebuilt agents

An agent a declaration cannot express — its own callbacks, `model`, or a
prompt assembled in Python — is supplied to the builder instead:

```python
writer = Agent(
    name="writer",
    instructions="You draft replies.",
    before_model=log_draft_requests,
)

agents = build_from_registry("registry.json", agents={"writer": writer})
```

The supplied instance replaces the declared leaf for that id everywhere it
is referenced — as a handoff member and as a sequence step alike. The
entry's declaration still identifies the id in the graph; it may carry only
`prompt` or `prompt_file` (a placeholder — the supplied agent's instructions
are the ones that run), and declaring `description`, `tools` or contracts on
it fails with an error naming the id, because the supplied agent owns them.
An id that is not a declared agent entry, a composition id, or a value that
is not an `LlmAgent` also fails naming the id.

### Per-use leaf configuration

One leaf can serve several roles with different contracts without a second
id: a sequence step may be an object carrying `input`/`input_key`/
`output`/`output_key` overrides for that use. The same `writer` stays a
plain (untyped) handoff member while the sequence step gets a typed output:

```json
{
  "writer": {"prompt": "You draft replies."},
  "pipeline": {"sequence": [
    {"id": "writer", "output": {"type": "object", "properties": {"verdict": {"type": "string"}}, "required": ["verdict"]}, "output_key": "verdict"},
    "reviewer"
  ]},
  "support_team": {"handoff": {"start": "writer", "members": ["writer", "reviewer"]}}
}
```

A step with overrides builds a separate `LlmAgent` for that step, merged
over the leaf declaration (an override field replaces the leaf's value;
undeclared fields inherit it). Steps with identical overrides share one
instance, and a step object without any overrides is a plain reference to
the shared instance — nothing changes unless a contract is declared.
Overrides apply to agent entries only (a composition step refuses them), and
a step cannot override a [supplied agent](#supplying-prebuilt-agents),
whose instance is already built.

### Sharing an id between a composition and its steps

A composition can carry the same id as one of its steps or members — a
sequence `writer` whose first step is the leaf `writer`, the way
`SequentialAgent(name="writer", agents=[..., writer])` composes in Python.
Declare the composition in a top-level `compositions` map:

```json
{
  "version": 1,
  "agents": {
    "writer": {"prompt": "You draft replies."},
    "reviewer": {"prompt": "You review drafts."}
  },
  "compositions": {
    "writer": {"sequence": ["writer", "reviewer"]}
  }
}
```

References resolve to the `agents` entry first, so a composition whose id
matches a leaf composes that leaf, and the cycle check never confuses the
two. The built result keeps both findable: the agent entry owns the plain
id, and a composition sharing it builds under `id#composition`
(`built["writer"]` is the leaf, `built["writer#composition"]` the
sequence). A composition id that no agent entry uses is keyed plainly, and
registries that mix compositions into `agents` build exactly as before.
Composition ids must still be unique across the two maps, and a composition
entry may not be a leaf.

### Handoff options

A handoff entry declares the `HandoffAgent` options next to `start` and
`members`:

```json
{
  "support_team": {
    "handoff": {
      "start": "classify",
      "members": ["classify", "draft", "escalate"],
      "max_handoffs": 3,
      "transfer_ends_turn": false,
      "handoffs": {"classify": ["draft", "escalate"], "draft": ["escalate"]},
      "model": "databricks-claude-sonnet-4-5",
      "description": "Routes a ticket to drafting or escalation."
    }
  }
}
```

`max_handoffs` bounds transfers per conversation (at least 1),
`transfer_ends_turn` chooses whether a transfer ends the member's turn,
`handoffs` is the per-member allowlist (#1452), and `model`/`description`
reach the composite's settings. All are optional; undeclared options use the
`HandoffAgent` defaults. Values are validated at parse time with the entry
and field named — an unknown `handoffs` key or target, a member allowlisting
itself, or a `max_handoffs` below 1 all fail before anything is built.

### Tools in a registry

Entries name tool ids in `tools`. A caller-supplied mapping of id to callable
(`build_from_registry(registry, tools={...})`) wins, so local `@tool`
functions need no declaration. Otherwise the id must be declared in the
registry's `tools` map, which reuses the workflow spec's tool vocabulary
(`ToolSpec` from `_workflow_spec.py`, shared — not copied):

| `kind` | Locator | Built as |
|---|---|---|
| `python` | `entrypoint: "module:function"` | imported at build time |
| `uc_function` | `name: "catalog.schema.function"` | `uc_function_tool(name)` |
| `genie_space` | `space_id` | `genie_tool(space_id)` |
| `mcp_service` | `name: "catalog.schema.service"`, optional `tools` allowlist | `unity_gateway_mcp(name, tools=...)` |

All four build offline; the workspace client is injected per call, except an
`mcp_service` without a `tools` allowlist, which discovers the service's
tools with one live call. An unknown tool id fails the build with an error
naming the entry and the tool.

### Subscriptions

An agent leaf can declare `subscriptions` — pure JSON data, no code — naming
the events it reacts to:

```json
"escalate": {
  "prompt_file": "escalate.txt",
  "input": {"type": "object", "properties": {"urgency": {"type": "string"}}, "required": ["urgency"]},
  "input_key": "finding",
  "output": {"type": "object", "properties": {"ticket": {"type": "string"}}, "required": ["ticket"]},
  "output_key": "ticket",
  "subscriptions": [
    {
      "event_type": "step.output",
      "source_agent": "classify",
      "conditions": [
        {"field": "urgency", "equals": "high"},
        {"field": "needs_review", "is_true": true},
        {"field": "score", "greater_than": 0.8}
      ]
    }
  ]
}
```

- A subscription names an `event_type` (matched against the event's `type`)
  and/or a `source_agent` (matched against the event's `agent`); at least one
  is required, and an omitted field matches any value.
- A condition's `field` names a payload field; a dotted path (`a.b.c`)
  resolves through nested payload objects, and a missing segment never
  matches. A literal top-level key containing a dot still wins over the
  dotted interpretation.
- `conditions` are declarative, each with exactly one comparator:
  `equals`/`eq` (booleans only ever equal booleans), `ne` (its negation),
  `greater_than`/`gt`, `gte`, `lt` and `lte` (numbers only), `in` (any
  listed value), `exists` (the field is present; `exists: false`, absent)
  and `is_true`/`truthy` (the boolean exactly). All listed conditions must
  hold; a missing field never matches (except `exists: false`).
- A subscription may also set `skipped_event_type` to rename the
  `subscription.skipped` event its skips emit (e.g. `<subscriber>.skipped`);
  the default stays `subscription.skipped`.
- The registry holds data only. Unknown keys, a subscription with neither
  match field, and malformed conditions (none, two, or an alias pair of
  comparators) are rejected at parse time with an error naming the entry and
  the field.
- Declaring subscriptions makes the leaf a subscriber for the event
  dispatcher (see [Dispatching subscribers](#dispatching-subscribers-event-dispatcher)):
  it pairs each subscriber with an app-provided invoker, validates the
  triggering payload against the leaf's `input` contract and the result
  against its `output` contract, and emits the validated output as a new
  event.

#### Top-level subscriptions

As an alternative to per-leaf `subscriptions`, the registry's top-level
`subscriptions` list declares the same specs, each naming its `subscriber`
(an `agents` entry id) and dispatched the same way:

```json
"subscriptions": [
  {"subscriber": "escalate", "event_type": "step.output", "source_agent": "classify",
   "conditions": [{"field": "urgency", "equals": "high"}]}
]
```

A subscriber's top-level specs merge with its own leaf declarations; the
subscriber must name an agent entry (not a composition) and is rejected at
parse time otherwise.

### Relation to the workflow spec

The two declarations share the tool vocabulary and the JSON-Schema node
model, and solve different problems. The workflow spec
(`docs/design/workflow-spec.md`) describes a governed workflow — steps,
dependencies, gates, policies, identity — and its compiler lowers it to a
managed saved-workflow plan, reporting fields the platform cannot represent.
The composition registry declares the local runtime graph — prompts,
contracts, sequence and handoff composition — and `build_from_registry`
builds the actual agents this process serves. A workflow spec's step `agent`
names a registered agent to run; a registry is one way to declare and build
that agent's composition.

See `python/examples/composition-registry/` for a runnable two-agent app
whose only Python is the loader call above.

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
