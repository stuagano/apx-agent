# Design: steering — new input for a running turn (#1404)

**Status:** implemented · **Date:** 2026-12-14

## Intent

A caller who wants to correct course, add a constraint, or redirect a
long-running turn should not have to wait for it to finish. Steering lets the
conversation's owner append a message while the turn is running; the turn picks
it up at the next safe point in the agent loop.

## Pieces

- **`_steering.py`** — a per-process `SteeringRegistry`: conversation owners,
  running-turn ref-counts, and one FIFO inbox per conversation.
  `steer(conversation_id, content, principal=...)` is the sender-facing API; it
  returns a `SteeringReceipt` whose `status` is `pending` (a turn is running —
  the message applies at its next loop boundary) or `queued` (no turn running —
  it applies at the next turn's first boundary). Nothing is silently dropped.
- **`_compile.py`** — `_steering_middleware` drains the inbox in `before_model`,
  the head of every `create_agent` loop iteration. That is the safe point: a
  tool batch has always fully returned, so the injected `HumanMessage` lands
  after complete tool results and never splits a tool call from its result.
- **`_chat_agent.py`** — `predict` / `predict_stream` register the turn
  (`begin_turn` / `end_turn` around the graph run) and pass a `SteeringDrain`
  into `compile_to_langgraph(steering=...)`.

## Ownership

Only the conversation's principal may steer it. The served turn registers its
OBO principal (tenant-scoped in tenant mode) as the owner at `begin_turn`. Two
verification paths, both fail closed:

1. the registry's recorded owner (any conversation that has run a turn in this
   process);
2. a stateless claim check for principal-namespaced session ids (#491): the id
   is `{hash(principal)}:{raw_id}`, so a claimant's principal can be hashed and
   compared even after a process restart.

A different principal gets `SteeringForbiddenError`; an unverifiable
conversation gets `ConversationNotFoundError`.

## Persistence and replay

Applied steering messages ride the graph state, so the existing turn
persistence (`_persist_conv_turn`) stores them as user messages in application
order — replay and traces show exactly what the model saw. Streaming turns
surface each applied message as a user-role chunk when it is applied.

## Limits

- The inbox is per-process: mid-turn steering reaches a turn running in the
  same process (the serving unit). A durable, cross-process inbox would restore
  store-level inbox methods on `ConversationStore` — future work.
- Steering applies on the `create_agent` (LlmAgent) loop. Author-built
  `GraphAgent` graphs manage their own loop and are not drained.
- A message submitted between the last model call and `end_turn` reports
  `pending` but applies at the next turn — the receipt's semantics are "where
  it will apply", never loss.
