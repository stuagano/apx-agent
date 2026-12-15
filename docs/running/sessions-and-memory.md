# Sessions, memory, and example banks

> **Coming from ADK?** Sessions ≈ ADK `Session` + `SessionService`. MemoryStore ≈ ADK `MemoryService` (cross-session). ExampleBank has no direct ADK equivalent — it's few-shot retrieval from real session history.
>
> **Coming from OpenAI Agents SDK?** Sessions ≈ `session` strategy (persistent store) or `conversation_id` (server-managed). MemoryStore is the cross-session equivalent of `to_input_list()` with a vector index on top.

> **Managed stores — upstream contract.** The managed Session Store and Memory
> Store (the `managed` backends below) are the Agent Bricks product surface,
> documented canonically in [`databricks/databricks-ai-bridge` ›
> `integrations/agentbricks`](https://github.com/databricks/databricks-ai-bridge/tree/main/integrations/agentbricks).
> This page tracks that contract (store semantics, `actor_id` scoping, hybrid
> BM25 + semantic retrieval, forking) and adds the APX agent declaration (`memory=` / `session=` on the agent), the
> `ConversationStore` / `MemoryStore` seams, and the local/Lakebase backends.
> The operation-by-operation map — including what the managed Session Store
> does **not** cover (transcript search, `session_state`, approval resume) —
> is [design/managed-state-contract-map.md](../design/managed-state-contract-map.md).

---

## Sessions — multi-turn conversation state

A **session** is a named conversation container. Give a turn a `session_id` string and the framework loads history before calling the LLM, appends the new exchange, and persists it. Without a session ID, every call starts fresh — same compiled agent, two different modes.

```
Session lifecycle
┌──────────────────────────────────────┐
│  predict(messages, session_id="s1")  │
│    ↓                                 │
│  Load history from store             │
│    ↓                                 │
│  Prepend history → call LLM          │
│    ↓                                 │
│  Append exchange → persist           │
└──────────────────────────────────────┘
```

### Session stores

Two stores cover the main workloads:

| Store | Best for | Latency |
|-------|----------|---------|
| `InMemoryConversationStore` | Tests, dev, single-process Apps | in-process |
| `LakebaseConversationStore` | Durable, UC-governed history for chat UIs and high-frequency turns (Lakebase managed Postgres) | ~1–10 ms/turn |

Custom stores satisfy the `ConversationStore` protocol (the abstract `create_conversation` / `get_conversation` / `append` / `list_items` / `update_conversation` / `set_session_state` / `delete_conversation` / `list_conversations` / `search` methods) — bring your own Redis, Memcached, etc.

### Wiring a session store

Pass the store to `compile_to_chat_agent` and include `session_id` in `custom_inputs`:

```python
from apx_agent import Agent, compile_to_chat_agent, LakebaseConversationStore
from apx_agent._lakebase_engine import build_lakebase_engine
from databricks.sdk import WorkspaceClient

ws = WorkspaceClient()
engine = build_lakebase_engine(ws=ws, database="agentdb", host="my-lakebase.db.databricks.com")

conversation_store = LakebaseConversationStore(
    engine=engine,
    conversations_table="apx_conversations",
    items_table="apx_conversation_items",
)

agent = Agent(instructions="You help debug data pipelines.", tools=[...])
chat = compile_to_chat_agent(agent, model="databricks-claude-sonnet-4-6", conversation_store=conversation_store)

# Turn 1
chat.predict(
    messages=[ChatAgentMessage(role="user", content="why is finance.gold.revenue empty?")],
    custom_inputs={"session_id": "user:alice:thread-42"},
)

# Turn 2 — history from turn 1 is automatically prepended
chat.predict(
    messages=[ChatAgentMessage(role="user", content="what about yesterday?")],
    custom_inputs={"session_id": "user:alice:thread-42"},
)
```

When `custom_inputs["session_id"]` is absent the framework silently runs single-turn — the same compiled agent works in both modes.

### Lakebase session store

`LakebaseConversationStore` takes a SQLAlchemy `Engine`. Always use the OBO token pattern — never a static password in the connection URL:

```python
from sqlalchemy import create_engine, event
from databricks.sdk import WorkspaceClient
from apx_agent import LakebaseConversationStore

ws = WorkspaceClient()
instance = ws.database.get_database_instance(name="my-lakebase-instance")

engine = create_engine(
    f"postgresql+psycopg://{ws.current_user.me().user_name}@{instance.read_write_dns}:5432/agentdb",
    pool_pre_ping=True,
    pool_recycle=1800,   # well under the ~1h Lakebase token TTL
)

@event.listens_for(engine, "do_connect")
def _refresh_token(_dialect, _record, _args, kwargs):
    cred = ws.database.generate_database_credential(
        instance_names=["my-lakebase-instance"],
        request_id="apx-sessions",
    )
    kwargs["password"] = cred.token

conversation_store = LakebaseConversationStore(engine=engine)
```

`do_connect` fires before every new connection is opened from the pool, so the password is always a fresh token. `pool_recycle=1800` ensures connections are dropped and re-opened before the token expires — never keep a connection alive across the full TTL.

See [`docs/running/lakebase-recipe.md`](lakebase-recipe.md) for provisioning, pgvector, pool tuning, and token rotation gotchas.

Install the lakebase extra: `pip install 'apx-agent[lakebase]'`.

### Scaling — durable session state is required for >1 replica

Running more than one instance means the **dedicated-instance** hosting tier
(1–5 instances behind one URL) — which is a different tier from the default
scale-to-zero one and does **not** idle to zero (see "What the Agent Bricks CLI
gives you out of the box" in the [runtime guide](runtime-targets.md)). You pick
one: idle-to-zero single-worker, or always-on multi-worker. The router's
`__Host-databricks-app-router` affinity cookie is **best-effort only** — a turn
can land on a different replica, so **you must not rely on instance-local
state**. In-memory session/checkpointer state (the default) lives in one
process: a turn on another replica silently loses history and any mid-turn
approval.

Declare the replica count once:

```toml
[tool.apx.deploy]
instances = 3            # fixed 1–5
# or, instead of instances:
# [tool.apx.deploy.autoscale]
# min = 2
# max = 5
```

When you declare more than one replica, apx **refuses** to compile the bundle or
boot in production unless session state is durable — the error names the fix,
`session={"type": "lakebase", ...}` on the agent (see the Lakebase session store
above). Local single-process dev only warns. Scaled + Lakebase boots clean.

apx emits native Apps horizontal-scaling bounds into `databricks.yml` as
`compute_min_instances` / `compute_max_instances`, alongside the declared
`APX_DECLARED_INSTANCES` env var used by the runtime guard. For fixed
`instances = N`, apx emits `min = max = N`; for autoscale it emits the declared
bounds. This requires a Databricks CLI/bundle schema new enough to accept those
private-preview fields.

### Managed sessions: actor scoping and forking

With the `managed` session backend (Agent Bricks), a session is grouped under an
`actor_id` — who the session belongs to — and identified by a caller-chosen
`session_id` (the service generates one if omitted). Each appended item is an
opaque, ordered, JSON-compatible value that the store returns verbatim and never
mutates once written.

> **`actor_id` partitions data; it is not access control.** Managed stores are
> workspace-scoped and authorized at the store level: any principal that can
> reach a store can read and write *every* actor's entries. For strict isolation
> between tenants or users, use a separate store per boundary. APX derives
> `actor_id` from trusted caller identity — never a model- or user-supplied
> value — but that is partitioning, not a security boundary.

A managed session can be **forked** into an independent branch: a new session
seeded with the original's history (whole, or up to a chosen item), linked back
by `parent_session_id`. Use it to explore an alternate continuation without
disturbing the original thread. Deleting a session that has such descendants
requires a forced cascade (`force=True`). Forking is a managed-store capability;
the local and Lakebase `ConversationStore` backends do not implement it.

### Steering — new input while a turn is running

`apx_agent.steer(session_id, content, principal=...)` appends a message for a
conversation whose turn is still running. The turn drains it at the next safe
loop boundary — between model calls, after a tool batch has fully returned,
never mid tool call — and the model sees it as a user message; applied messages
are persisted in history in application order. Only the conversation's owner
can steer it. The returned receipt's `status` is `pending` (applies this turn)
or `queued` (no turn running — applies at the next turn's first boundary), so a
late message is never silently dropped. The inbox is per-process; see
`docs/design/steering.md`.

---

## Memory bank — long-lived recall across conversations

Sessions hold a single conversation. **MemoryStore** holds durable facts per principal (user, customer, agent) with semantic recall — it persists across sessions and is searched by meaning, not by recency.

```
Memory access patterns
┌─────────────────────────────────────────────┐
│  store.add({principal_id, content, ...})    │  ← write a fact
│  store.recall(RecallOptions(...))           │  ← semantic retrieval
│  store.list(MemoryFilter(...))              │  ← enumerate entries
│  store.update(memory_id, patch)             │  ← revise a fact
│  store.delete(memory_id)                    │  ← remove a fact
└─────────────────────────────────────────────┘
```

Long-term memory uses Lakebase pgvector or AgentKit managed memory, with `principal_id` + `namespace` scoping. Lakebase offers vector retrieval; managed memory ranks entries by relevance, combining full-text (BM25) and semantic matching over each entry's `content` and `description`.

```python
from apx_agent import LakebaseMemoryStore, RecallOptions

# Caller wires the embedding source — no SDK import inside the package.
def embed(texts):
    return ws.serving_endpoints.query(
        name="databricks-bge-large-en", inputs={"input": list(texts)}
    ).predictions

store = LakebaseMemoryStore(
    engine=engine,
    embedding_fn=embed,
    embedding_dim=1024,
)

# Write a fact — add() takes one mapping
store.add({
    "principal_id": "user:alice",
    "content": "Prefers email summaries on Mondays, not Slack pings.",
    "namespace": "profile",
    "tags": ["preference", "notification"],
    "importance": 0.8,
})

# Semantic recall — recall() takes a RecallOptions
hits = store.recall(RecallOptions(
    principal_id="user:alice",
    query="how should I notify alice?",
    namespace="profile",
    k=3,
))
```

### Three ways to use MemoryStore

**1. As tools the LLM calls**

`make_memory_tools(store=store, principal_id_resolver=...)` returns `recall` / `remember` / `forget` callables bound to the store. Add them to your agent's `tools` list and the LLM decides when to read or write memory.

```python
from apx_agent import Agent, make_memory_tools

def current_principal() -> str | None:
    """Zero-arg resolver, called on every tool call; None falls back to default_principal_id."""
    ...  # e.g. "user:<name>" from the caller's request identity

agent = Agent(
    instructions="...",
    tools=[*make_memory_tools(store=store, principal_id_resolver=current_principal)],
)
```

This is the closest equivalent to ADK's `PreloadMemory` (always-on retrieval) and `LoadMemory` (agent-initiated) built-in tools.

**2. As prompt-assembly**

`assemble_memory_context(store, opts={"principal_id": ..., "query": ...})` returns a markdown block to prepend to `instructions`. Use this when you want deterministic recall every turn without giving the LLM control over when to load memory.

```python
from apx_agent import assemble_memory_context

def build_instructions(user_id: str, query: str) -> str:
    memory_block = assemble_memory_context(store, opts={"principal_id": user_id, "query": query})
    return f"You are a helpful assistant.\n\n{memory_block}"
```

**3. As raw CRUD**

`store.add` / `recall` / `list` / `update` / `delete` for offline batch flows — seeding memories from external systems, cleaning up stale facts, etc.

### Automatic recall each turn

When an `LlmAgent` on the default LangGraph executor declares `memory=`, every model call recalls the caller's
top memories for the latest user message and appends them to the system prompt
as a `### Relevant memories` block (via `assemble_memory_context`). You don't
wire anything by hand.

- **Principal scoping** is the same as the declared `recall` tool: the
  per-request OBO user (`X-Forwarded-User`) wins, else the local CLI-profile
  identity. With no principal, nothing is recalled.
- **Not persisted.** The block is added to the model request only. It never
  enters graph state, the checkpointed thread, or saved conversation history.
- **Fails soft.** If the store raises, the turn continues without memories and
  a `memory auto-recall failed` warning is logged.

```python
agent = Agent(
    instructions="...",
    memory={
        "type": "managed",
        "store_name": "agent-memory",
        "recall_k": 3,            # top-k per turn (default 5)
        "recall_min_score": 0.6,  # drop memories scoring below this (default 0.0)
        "auto_recall": False,     # off switch (default True); the recall tool still works
    },
)
```

### Memory stores

| Store | Best for |
|-------|----------|
| `InMemoryMemoryStore` | Tests, dev |
| `LakebaseMemoryStore` | pgvector, low-latency chat-style recall |
| `ManagedMemoryStore` | Workspace-scoped AgentKit memory store (Beta; store access required) |

[Managed memory](https://docs.databricks.com/aws/en/agents/agent-memory/managed-memory)
uses the AgentKit SDK and Databricks-managed Lakebase storage. Declare
`memory: {type: managed, store_name: agent-memory}` and install
`apx-agent[agentbricks]`. Apps API deploy creates or reuses the declared store
before the app exists and, once the app's service principal exists, grants it
WRITE on the store — re-deploys re-grant without recreating (#1309). Outside
deploy, provision explicitly with
`apx-agent memory provision --store agent-memory --profile <profile>`, then grant
the serving principal store access. Local execution can bind the same remote store.

The store name is a workspace display name, not a UC three-part name. Legacy
names are rejected; historical entries require an explicit export/import with a
reviewed scope-to-actor mapping. Direct Python construction takes
`ManagedMemoryStore(ws=workspace_client, store_name="agent-memory", scope_resolver=...)`.

#### Managed memory failures

APX preserves AgentKit's `databricks_agentbricks.errors.AgentCliError`, including
`error_code` and the chained service exception; it does not invent a separate
APX exception hierarchy. `add` / `add_batch` / `list` / `recall` propagate service
failures, as do `get` / `update` / `delete` except for missing entries:

| Service code | APX behavior |
|---|---|
| `NOT_FOUND`, `RESOURCE_DOES_NOT_EXIST` | ID-based operations return `None` / `False`; explicit provisioning may create a missing store. |
| `PERMISSION_DENIED` | Raise `AgentCliError`; doctor reports access denied, not a missing store. |
| `FEATURE_DISABLED`, `NOT_IMPLEMENTED`, `UNIMPLEMENTED` | Raise `AgentCliError`; doctor reports disabled/unavailable service. |
| Other errors, including exhausted transient failures | Propagate the AgentKit error; never treat it as absence or permission to create. |

Missing trusted identity or a different actor also hides ID-based reads and
mutations; this is an ownership check, not service-failure handling.
The boot-only `store_exists()` probe intentionally returns `False` on failure
and logs the service code (or exception type). Wiring marks declared memory
**degraded** and omits its tools. It does not report memory healthy or create a
store in response to a denied/unsupported backend.

Live failure verification is **separate from mocked regression coverage**. Run
these read-only probes using an existing store denied to the first profile and
a workspace without managed-memory support for the second:

```bash
uv run --project python --frozen python scripts/managed_memory_failure_probe.py \
  --scenario denied --profile <restricted-profile> --store <existing-store>
uv run --project python --frozen python scripts/managed_memory_failure_probe.py \
  --scenario unsupported --profile <unsupported-workspace-profile> --store <store-name>
```

The probe prints JSON with SDK versions, workspace, timestamp, observed error,
and `verified`. It exits nonzero for successful/absent reads, an unexpected code,
or the wrong failure scenario. `UNAUTHENTICATED` is not proof of store permission
denial; a missing store or route is not proof of unsupported service. No stores,
entries, or permissions are changed, and no memory content is printed. The
[2026-11-20 evidence](../design/managed-state-contract-map.md#failure-path-probe-2026-11-20)
records a live `PERMISSION_DENIED` from `ManagedMemoryStore.get`. Unsupported
service remains unverified and stays on #856, not #859.

### Memory retention

Declare how long memories are kept, in days per namespace, plus an optional
default for namespaces you don't list. Age is measured from a row's
`updated_at`. With no `default_days`, unlisted namespaces are kept.

```python
memory={
    "type": "lakebase", "host": "${LAKEBASE_HOST}", "database": "agentdb",
    "embedding_model": "databricks-gte-large-en", "embedding_dim": 1024,
    "retention": {"default_days": 90, "namespaces": {"scratch": 7}},
}
```

- **Lakebase** runs one delete pass each time the app starts, on both the
  `create_app` host and a `durable_agent_server` app. A failed pass is logged
  and the app still boots. An app that never restarts never purges on its own;
  run `apx-agent memory purge` on a schedule (for example a Databricks job)
  for tighter enforcement.
- **Managed** rejects `retention`: the platform states no retention, and apx
  does not invent one.
- **In-memory** rejects `retention`: rows end with the process.

`apx-agent memory purge`, run in the project directory, loads the agent's
declared `memory=`, runs the same delete pass, and prints
`{"deleted": <rows>, "table": "<memory table>"}`. It exits non-zero when no
retention is declared or the delete fails. `--profile` picks the Databricks
CLI profile.

`apx-agent doctor` (including `doctor --durable`, which starts the app offline)
never runs the delete pass.

`apx-agent doctor` shows the declared retention as a `Memory retention` row
(e.g. `scratch=7d, default=90d`). For a managed store it reports that the
platform states no retention.

### Memory pipeline

apx does not distill sessions into memory itself. An Agent Bricks memory
pipeline does: it reads a managed session store and writes facts, preferences
and workflows into a managed memory store, under each session's actor. Each run
distills new sessions, merges the results by topic, then merges overlapping
entries and splits oversized ones. Command history for that CLI, including
`--trigger always-on` (0.10.0) and `memory changes` (0.11.0), is in
[agentbricks-cli-changelog.md](agentbricks-cli-changelog.md).

```bash
agentbricks memory pipeline create \
  --session-store apx-my-agent-sessions --memory-store apx-my-agent-memory \
  --instructions @memory-instructions.md --trigger scheduled
```

- Both stores must be managed: declare `memory={"type": "managed"}` and
  `session={"type": "managed"}` on the agent.
- `--instructions` steers what to keep and skip, as free text. Describe the
  kinds of memory you want there; there are no typed strategies.
- `--trigger scheduled` runs about every 24 hours; the default `manual` runs
  only on `agentbricks memory pipeline run <name>`. For something the agent must
  remember at once, let it save it with the memory tools.
- `apx-agent doctor` shows a `Memory pipeline` row and warns when the agent's
  managed stores have no pipeline.

`memory.extraction`, `memory.strategies`, `memory.strategy_prompts` and
`memory.extract_every_n_turns` were removed (ADR 0001). A config that still
sets one fails to load with the command above.

### Cross-session per-user preferences

A preference that should follow one person across sessions is managed memory
under that person's actor. Declare both stores on the agent
(`memory={"type": "managed"}` and `session={"type": "managed"}`), then:

1. Describe the preferences in the pipeline `--instructions` file (language,
   notification channel, standing constraints) and what to skip.
   `--trigger scheduled` distills about every 24 hours. Leave the trigger at
   `manual` and run `agentbricks memory pipeline run <name>` for a pass now.
2. When the agent must keep something on this turn, give it the memory tools
   (`remember`, `recall`, `forget` from `make_memory_tools`, or the tools a
   declared `memory=` wires). `remember` writes immediately. A later turn
   reads with `recall`, or auto-recall adds a `### Relevant memories` block.
   Both are search over text, not a get by key.

`state["user:…"]` does not save a preference. Conversation persistence drops
that prefix, and a checkpoint on one thread is not the next session.

### App constants

`app:` is one value for every user of this agent, set when the agent is
deployed. Declare it on the root agent. A coworker YAML spec uses the same
field; `generate_project` writes it onto that agent. `agent.toml` and
`[tool.apx]` do not hold it.

```python
agent = Agent(app_state={"flag": "on"}, instructions="Flag is {app:flag}.")
```

`flag` and `app:flag` are the same key. The graph state is `app:flag`. Every
invoke seeds it, including a second principal or session, and a runtime write
raises `ValueError` instead of replacing the declared value. `apx-agent doctor`
and `apx-agent agents describe` list the key names and not the values. See
[keyed-state-scopes.md](../design/keyed-state-scopes.md).

### Migrating Lakebase memory

`inventory_memory_table` and `import_memories` in `apx_agent._state_migration`
cover one table at a time. Inventory is a `COUNT` plus the distinct
`principal_id` and `namespace` values; it does not write. Import copies rows
through `ManagedMemoryStore.add` and never deletes or updates the source table.

Managed memory keeps content and an actor id. It drops tags, importance,
embeddings, and metadata, so each copy appends `[source-id:<lakebase id>]` to
the content. A second run lists the destination, recognizes that marker, and
skips the row. A source `principal_id` with a blank mapped actor is counted as
unmapped and not written; a principal absent from the map is unmapped only
when the call scans every principal. There is no cutover and no
rollback of source data: keep the Lakebase table until a separate decision
authorizes deletion.

Example stores, conversation history, and LangGraph checkpoints are not
imported by this helper. A managed session can receive ordered items through
the AgentKit session store, but a checkpoint thread is not a conversation
transcript, and copying one into the other is a different migration.

A managed memory entry is a free-form `content` string plus a short
`description` used for retrieval, keyed by `actor_id` (whose memory it is),
`path` (a filesystem-like key within an actor, e.g. `/preferences/style.md`),
and an optional `session_id` for provenance; those three identify an entry
uniquely. Browse with `list(actor_id=..., path_prefix=...)` rather than search
when you want entries directly.

APX derives `actor_id` from trusted caller identity and checks entry ownership for
ID-based reads and mutations. Actor IDs partition data but are not access-control
boundaries: any principal with store access can reach every actor. Use separate
stores for strict isolation. Search ranks entries by relevance, combining
full-text (BM25) and semantic matching over each entry's `content` and
`description`. It returns at most 100 entries and has no search pagination; tags,
importance and metadata are not persisted or filtered. A workspace can have at
most 50 managed memory stores; to raise that limit, contact your Databricks
representative (see [Agent memory](https://docs.databricks.com/aws/en/agents/agent-memory/managed-memory),
Limitations). Online `apx-agent doctor` counts the workspace's memory stores and
warns when 5 or fewer slots remain. For an agent with a declared session store,
online doctor also lists the workspace's session stores (every page) and reports
the count in a `Session stores` row — information only: no service-level
session-store cap is published, and sessions per store and items per session
follow [Lakebase limits](https://docs.databricks.com/aws/en/oltp/projects/manage-projects).
Managed sessions are a
separate declaration; see the [runtime guide](runtime-targets.md).

---

## Example bank — few-shot retrieval

Same shape as MemoryStore, different scope key: `agent_id` + `intent`. Stores per-agent input/output exemplars for in-context learning. `find_similar` ranks by similarity of the *input* field — "examples whose inputs look like this query" — not by recency.

```python
from apx_agent import LakebaseExampleStore, make_example_tools

store = LakebaseExampleStore(engine=engine, embedding_fn=embed, embedding_dim=1024)

# Seed exemplars — one mapping each, or add_batch for many.
store.add_batch([
    {"agent_id": "triage", "input": "why is my bill so high?",
     "output": "Checked usage vs. plan — the overage was roaming data.", "score": 0.9},
    {"agent_id": "triage", "input": "I think I was double charged",
     "output": "Found the duplicate authorization and reversed it.", "score": 0.9},
])

# Wire recall as an agent tool (ranks by similarity of the input field).
tools = make_example_tools(store=store, agent_id_resolver=lambda: "triage")
```

You can also seed from the CLI (`apx-agent examples save ...`, below) or let the
agent capture its own exemplars at runtime via the `save_example` tool.

---

## CLI

```bash
apx-agent memory recall   --principal-id user:alice --query "notification preferences" -k 3
apx-agent memory remember --principal-id user:alice --content "..." --importance 0.8
apx-agent examples find   --agent-id triage --query "why is my bill high?" -k 5
apx-agent examples save   --agent-id triage --input "..." --output "..." --score 0.9
```

Store loaded via `--store-module MODULE:VAR`, or a `memory_store` / `example_store` default
(`"module:variable"`) in `[tool.apx]` of `pyproject.toml`.

A worked example lives in [`python/examples/memory_demo/`](../../python/examples/memory_demo/) — seeded memories, recall/remember tools wired in, prompt assembly building the system prompt at every turn.

---

## Decision guide

| Need | Use |
|------|-----|
| Within-conversation history | Conversation store — pass `session_id` |
| Cross-session facts (user preferences, past decisions) | MemoryStore — `make_memory_tools` or `assemble_memory_context` |
| Few-shot examples for a specific agent | `ExampleStore` — seed with `store.add`/`add_batch` (or `examples save`), recall via `make_example_tools` |
| Fast dev/test, single process | `InMemoryConversationStore` / `InMemoryMemoryStore` |
| Managed long-term storage and hybrid (BM25 + semantic) retrieval | `ManagedMemoryStore`; managed Session Store is declared separately |
| Low-latency chat (high turns/sec), full session+memory parity | `LakebaseConversationStore` / `LakebaseMemoryStore` |
