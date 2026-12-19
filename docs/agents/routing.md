# Routing agents

LLM-driven routing patterns where the model selects the branch or peer to invoke.

## Core ideas

- **`RouterAgent`** makes one routing decision per invocation: the LLM picks one branch from a closed set, that branch runs, and routing is done. The parent agent is not involved further.
- **`HandoffAgent`** is a peer-transfer pattern: the LLM picks a specialist from a closed set and transfers the whole conversation to it. The originating agent exits; the specialist takes over from that point forward.
- **`KeywordRouter`** routes without an LLM call — use it when the routing rule is a keyword match and you want deterministic, zero-latency routing.
- **`agent_tool`** (see [composition.md](composition.md)) is the right choice when the parent needs to stay in charge and may delegate multiple times.

| Agent | Purpose |
|-------|---------|
| `RouterAgent` | Conditional routing — pick one branch from a closed set |
| `HandoffAgent` | Peer handoff — transfer the conversation to a specialist mid-session |
| `KeywordRouter` | Keyword-based routing without an LLM call |

## RouterAgent — conditional routing

The LLM picks one branch based on the user's input. Use when the route is data-dependent but the branch agents are fixed.

Pass agents as a list — `RouterAgent` reads `name` and `description` from each agent and uses them as the routing table:

```python
from apx_agent import RouterAgent, Agent

billing_agent = Agent(
    name="billing",
    description="Handles billing inquiries, invoice lookups, and payment issues.",
    tools=[...],
)
tech_agent = Agent(
    name="technical",
    description="Handles technical support, error messages, and configuration issues.",
    tools=[...],
)

router = RouterAgent([billing_agent, tech_agent])
```

`description` is the routing signal the LLM sees — write it like tool documentation: what topics this agent handles, when to route here.

A blank or whitespace-only description falls back to `Routes to the <name> agent.` rather than reaching the LLM empty — that applies to the list form, the explicit tuple form below, and descriptions read from a remote agent's A2A card (#635). The fallback keeps the tool callable, but it tells the LLM nothing useful; write a real description.

### Explicit tuple form

Pass `(name, description, agent)` triples to set routing metadata separately from the agent definition. Use this when you want the router's view of each branch to differ from the agent's own `name`/`description`.

```python
router = RouterAgent([
    ("billing", "Handles billing inquiries, invoice lookups, and payment issues.", billing_agent),
    ("technical", "Handles technical support, error messages, and configuration issues.", tech_agent),
])
```

## HandoffAgent — peer handoff mid-conversation

An agent transfers the conversation to a peer. The new agent inherits the full conversation state. Use when a triage agent should hand off to a specialist and step aside.

> `HandoffAgent` is a *local* composition pattern inside one application.
> It is unrelated to `apx-agent handoff plan | generate | compare`, which
> hands *orchestration* to a Databricks supervisor in the workspace — see
> [Hand off to a Databricks supervisor](../multi-agent/handoff.md).

```python
from apx_agent import HandoffAgent, Agent

triage = HandoffAgent(
    agents={
        "billing_agent": billing_agent,
        "technical_agent": tech_agent,
    },
)
```

### List form

Pass agents as a list; `HandoffAgent` uses each agent's `name` attribute as the key and defaults `start` to the first agent.

```python
triage = HandoffAgent(
    agents=[triage_agent, billing_agent, tech_agent],
    # start defaults to "triage" (first agent's name)
)
```

Each agent's `description` becomes the transfer tool's description visible to the LLM — same rule as `RouterAgent`: write it like documentation. This holds on both paths: in-process `run()` and the compiled LangGraph used when the agent is served (#634). Agents with no `description` fall back to `Hand off to the <name> agent.`

### Transfers end the member's turn

By default (`transfer_ends_turn=True`) a member that calls `transfer_to_<name>` stops immediately: the compiled transfer tool returns directly, so the member makes no further model or tool calls and control passes to the named peer. Without this the transfer is an ordinary tool call — the member can keep calling its own tools or writing text afterwards, and a later tool call hides the transfer from routing, so the turn can end without the handoff happening. Pass `transfer_ends_turn=False` to keep that legacy behavior.

### Per-member handoff allowlist

By default every member can transfer to every other member. Pass `handoffs` to restrict, per member, which peers it may transfer to — for example a fixed flow where the analyst hands to the reviewer and the reviewer to the writer, with no jumping ahead and no handing back:

```python
flow = HandoffAgent(
    agents={"analyst": analyst, "reviewer": reviewer, "writer": writer},
    start="analyst",
    handoffs={
        "analyst": ["reviewer"],
        "reviewer": ["writer"],
        "writer": [],  # the writer never hands off
    },
)
```

- A member is offered `transfer_to_<name>` tools only for its allowed targets, on the in-process `run()` path and the compiled runtime used when the agent is served.
- A transfer to a member that is not allowed does not route there: the model never sees the tool, and a transfer call naming a disallowed member is ignored rather than followed.
- Names are validated at construction: a key or a target that is not a member raises `ValueError`, and a member cannot allow a transfer to itself. A member missing from the dict gets no transfer tools.
- Member contracts (below) are checked only along the allowed edges — construction no longer rejects a pair that could never transfer.
- The `route` hook (next section) is the caller's explicit choice of first member and is not limited by the allowlist.

### Direct-routing hook

Pass `route` to choose the first member of each turn without a model call — for example when the caller already knows which member should handle the request from a UI selection or a request field:

```python
def route(messages, request):
    # messages: the conversation so far (LangChain messages)
    # request: the request this turn runs under
    return "reviewer"  # or None to start at `start`

flow = HandoffAgent(
    agents={"analyst": analyst, "reviewer": reviewer, "writer": writer},
    start="analyst",
    route=route,
)
```

- The hook runs before any member. Returning a member name starts the turn there — the configured `start` member's model call never happens. Returning `None` (or a name that is not a member) starts at `start` as before.
- `request` is the request the turn runs under: the caller's request on the direct `run()`/`stream()` path, the served request payload on the Responses endpoint, and `None` when the graph is compiled without one.
- Works the same when the `HandoffAgent` is a `SequentialAgent` step.

### Contracts between members

Members of a `HandoffAgent` may declare the same typed contracts as
`SequentialAgent` steps: `output_schema` for what a member produces and
`input_schema`/`input_key` for what it accepts.

```python
from pydantic import BaseModel, ConfigDict
from apx_agent import Agent, HandoffAgent


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    record_id: int
    evidence: list[str]


triage = HandoffAgent(
    agents={
        "analyst": Agent(name="analyst", output_schema=Finding),
        "reviewer": Agent(name="reviewer", input_schema=Finding, input_key="finding"),
    },
    start="analyst",
)
```

- **Construction check.** Every member can transfer to every other member, so
  construction checks each transfer edge: the source's output contract must
  satisfy the target's input contract. A mismatch raises a `ValueError` naming
  both members. Members that declare no contracts are unchecked and keep the
  previous behavior.
- **Validation before handoff.** A member's output — its last content-bearing
  answer — is validated against its `output_schema` before control moves on.
  An invalid output raises `OutputValidationError` and is never delivered.
  When the target declares an `input_schema`, the sender's validated output is
  validated against it as well.
- **What the receiving member sees.** The transfer input names the real
  sending member (never the generic "upstream agent" label) and, once any
  member declares a contract, also carries the transfer's `context` argument,
  the visited member path, and the validated outputs of earlier hops in order.
  The input still ends with a plain user message, and none of the synthetic
  handoff text leaks into the final output.
- **Nesting.** A `HandoffAgent` used as a `SequentialAgent` step receives the
  conversation the handoff stage started with, so a receiving member also sees
  the earlier sequence steps' outputs — including the typed outputs published
  to their `output_key`s as keyed state. A consumed transfer never re-runs the
  receiving member, and the next sequence step gets the handoff's final answer
  once. The reverse nesting (a `SequentialAgent` as a member) is rejected with
  a clear `ValueError` at compile. See
  [a HandoffAgent stage in a fixed pipeline](composition.md#a-handoffagent-stage-in-a-fixed-pipeline).

## KeywordRouter — keyword-based routing

Routes without an LLM call. Use when the routing rule is a keyword match and you want deterministic, zero-latency routing.

Pass `(name, agent, [keywords])` triples and a required `default` agent. The first branch whose keywords appear in the latest user message wins; if none match, the `default` agent handles it.

```python
from apx_agent import KeywordRouter, Agent

router = KeywordRouter(
    branches=[
        ("billing", billing_agent, ["invoice", "payment", "bill"]),
        ("technical", tech_agent, ["error", "config", "setup"]),
    ],
    default=general_agent,
)
```

## Decision guide

| | Decision shape | Control after |
|---|---|---|
| `RouterAgent` | One — LLM picks a branch from a closed set | Branch returns; routing is done |
| `HandoffAgent` | One — LLM picks a peer, transfer | Conversation moves to peer; original agent exits |
| `KeywordRouter` | One — keyword match, no LLM call | Branch returns; routing is done |
| `agent_tool` | Many — LLM calls sub-agents like tools | Parent stays in charge; can call again |

See [composition.md](composition.md) for `agent_tool` and composition patterns.
