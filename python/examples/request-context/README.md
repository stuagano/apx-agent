# Request Context

A caller attaches app-defined structured data to a turn — a region filter, a
display limit — through a **dedicated request field**, and tools read it
through **`Dependencies.RequestContext`**. It never goes through the user
message, never reaches the model, and it is available to every member of a
composite agent after handoffs.

## What it does

A two-member `HandoffAgent` (triage → orders specialist) answers order
questions. The calling app attaches display settings with the request:

```json
{
  "messages": [{"role": "user", "content": "show recent orders"}],
  "custom_inputs": {"request_context": {"region": "emea", "display_limit": 5}}
}
```

The specialist's tool reads them after the handoff, with no mention of them
in any message:

```python
def list_orders(query: str, context: Dependencies.RequestContext) -> list[dict]:
    """List orders matching the query."""
    region = context.get("region")          # "emea" — from the request, not the model
    limit = int(context.get("display_limit", 10))
    ...
```

Guarantees:

- The context rides the per-turn compile context, so **every member of a
  composite agent sees it after handoffs** — and concurrent requests each
  see only their own.
- It **never appears in model input, streamed output, or stored conversation
  history** — tools receive it as an injected parameter, excluded from the
  tool schema the model sees.
- It is **app data, not identity**: identity resolution never reads it, and
  the keys identity consumes (`user_token`, `workspace_host`, `user_id`,
  `user_email`, plus the agent's `query_identity` claim field) are refused
  before the turn runs.

## Where to attach it, per host

| Host | Field |
|------|-------|
| ChatAgent (`/invocations`, local `agents run`, Model Serving, Apps) | `custom_inputs["request_context"]` |
| ResponsesAgent | `custom_inputs["request_context"]` |
| Durable host (`app.py` here) | a `request_context` key inside `input`, alongside `input.messages` — resent on approval resumes |
| Direct `/tools/<name>` routes, MCP dispatch | none — tools resolve `{}` |

Turns that send no `request_context` behave exactly as before (tools see
`{}`). See [docs/tools/custom-tools.md](../../../docs/tools/custom-tools.md#per-request-context--dependenciesrequestcontext)
for the full contract.

## Run locally

Requires a model serving endpoint (any FMAPI chat endpoint):

```bash
cd python/examples/request-context
uv run uvicorn app:app --port 8000
```

Then invoke with the context attached. The durable host speaks the native
invocation envelope — an `id`, and `messages` with the context inside `input`.
The envelope `id` must be a UUID: `uuidgen` mints one, and each invocation
needs a fresh id (the same id again is treated as a retry):

```bash
curl -s http://localhost:8000/api/invocations \
  -H 'Content-Type: application/json' \
  -d '{"id": "'"$(uuidgen)"'",
       "input": {"messages": [{"role": "user", "content": "show recent orders"}],
                 "request_context": {"region": "emea", "display_limit": 5}}}'
```

## Offline test

`tests/test_request_context_demo.py` drives the example's real compile path
with a scripted model — no workspace, no endpoint:

```bash
cd python
uv run pytest examples/request-context/tests/ -q
```
