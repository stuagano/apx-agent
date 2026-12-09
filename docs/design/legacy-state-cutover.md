# Legacy state cutover: new sessions, no state migration (#1352)

- **Status:** Decided
- **Date:** 2026-12-08
- **Issue:** [#1352](https://github.com/stuagano/apx-agent/issues/1352)

## Decision

APX keeps the documented new-session cutover. It does **not** migrate legacy
conversation history, session state, or LangGraph checkpoints (including
pending approvals) from apx's deprecated Lakebase stores into the managed
stores.

## Why migration is not built

- **Session items are append-only data.** The managed session append
  (`Session.append_items` / `items:append`) accepts only item data: there is
  no way to set the original timestamps or control ordering, so imported
  transcripts would carry import-time times instead of when each turn
  happened.
- **Items are not what resumes a conversation.** The durable runtime reads a
  session's history from the latest LangGraph checkpoint (the `messages`
  channel), not from session items. Copying transcript items into a managed
  session would not make an old conversation continue.
- **There is no supported checkpoint import.** The managed saver writes its
  own encoded checkpoint, channel and writes items; there is no API to import
  checkpoint ids, parent lineage or pending writes from another store.
- **Session keys are derived differently.** The legacy path scopes the client
  thread id by a hash of the principal; the durable path uses the SDK's
  namespace plus a sha256 of agent, user and session. The same logical session
  lands under a different key on each path.
- **Managed approval resume is still open** ([#864](https://github.com/stuagano/apx-agent/issues/864)),
  so pending approvals could not be faithfully re-created even if checkpoints
  could be imported.

## Cutover guidance

- Drain pending approvals and let existing conversations finish on the old
  endpoint before switching traffic; validate the new deployment first
  ([runtime-targets.md](../running/runtime-targets.md#4-establish-new-sessions-and-validate-before-switching-traffic),
  step 4).
- The old Lakebase stores stay readable and untouched. Do not delete or
  reinterpret them.
- Long-term memory is the exception with a supported migration: the
  restartable `import_memories` helper (#927) copies Lakebase memory rows into
  a managed memory store; see
  [sessions-and-memory.md](../running/sessions-and-memory.md#migrating-lakebase-memory).

Related: [managed-stores.md](../running/managed-stores.md),
[ADR 0001](../adr/0001-build-on-agent-bricks.md) (decision 7: no automatic
history migration).
