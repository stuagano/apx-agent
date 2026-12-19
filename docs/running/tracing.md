# Tracing

apx-agent traces in two layers. **Unity Gateway tracing is the default baseline**: every model call apx-agent makes goes through Unity Gateway, and the gateway records each one — governed, admin-visible, no in-app setup. **MLflow in-app spans are the detail layer**: tools, chains, handoffs and the `apx.*` attributes the gateway cannot see. The two join on the W3C trace id (below).

## Unity Gateway: the governed baseline for model calls

Every model call apx-agent makes routes through Unity Gateway (`/ai-gateway/mlflow/v1`) — `get_llm` always sets `use_ai_gateway=True`, and `foundation_model_tool` posts to the gateway directly. The gateway records each request in the `system.ai_gateway.usage` system table (tokens, latency, status, requester, `request_id` / `invocation_id`). When a metastore admin also configures the **unified trace table** (Beta — enable Enhanced Unity Gateway in the account console Previews, then Unity Gateway → Observability → Traces → Configure tracing), the gateway writes one OpenTelemetry span per request to that Unity Catalog table, with `trace_id`, `span_id`, `service_name` and the request's OTel attributes.

### How gateway rows join to MLflow span trees

apx-agent sends the active turn's W3C `traceparent` header on **every gateway model call** — the chat model from `get_llm` (sync, async and streaming) and every `foundation_model_tool` call. With **gateway trace linking** (Beta, enabled per workspace — contact your Databricks account team), the gateway adopts the incoming trace context for Unity Catalog model services and MCP requests, so the gateway's span and usage row carry the same trace id as the turn's MLflow span tree. The gateway does not forward the trace context to the upstream model provider. Where trace linking is not enabled, the header is ignored and nothing breaks.

- **A call with no active trace sends no header** — there is no trace to link to.
- **Opt out with one setting**: set `APX_AGENT_TRACEPARENT=0` to stop sending the header entirely. Existing configs need no change; propagation is on by default.
- **Propagation never fails a model call**: a failure to build or attach the header is logged at debug level and the call goes out without it.

Joining is plain SQL on the shared trace id. MLflow records the id as `tr-<hex>` (same 32-hex value as the OTel `trace_id`), so:

```sql
-- Gateway request spans next to the application's MLflow spans for one trace.
-- The unified trace table is clustered by `time`; filter on it.
SELECT g.trace_id, g.span_id, g.service_name, g.name AS gateway_span,
       s.span_id AS mlflow_span, s.name AS mlflow_span_name
FROM <catalog>.<schema>.unity_gateway_otel_spans g
JOIN <mlflow_catalog>.<mlflow_schema>.<table_prefix>_otel_spans s
  ON s.trace_id = g.trace_id
WHERE g.time > now() - INTERVAL 1 DAY
  AND g.trace_id = '<32-hex-trace-id>';  -- MLflow's tr-<hex>, prefix stripped
```

The parts an admin must enable: the unified trace table (metastore admin, Beta) and gateway trace linking (per workspace, Beta). Everything else needs no setup. Usage rows do **not** carry a top-level trace id — the documented place one can appear is `invocation_metadata.trace_id`, populated when tracing context was available for the request and NULL otherwise. `apx-agent doctor` checks both layers: gateway routing and usage readability (denied → FAIL, unverifiable → WARN) and the MLflow detail layer's configuration.

## MLflow in-app spans: the detail layer

Every apx-agent run is traced automatically. No configuration required — when MLflow is installed, spans are emitted for every agent invocation, tool call, and model call. Traces flow into the dev UI during local development and into Databricks Managed MLflow when deployed.

> **Coming from OpenAI Agents SDK or ADK?**
> This is equivalent to OpenAI Agents SDK's tracing (OpenAI backend → MLflow) and ADK's built-in Cloud Trace integration. Same mental model: automatic, per-request, structured.

apx-agent emits MLflow spans at three levels for every request:

| Span type | What it covers |
|---|---|
| `AGENT` | One top-level `ChatAgent.predict` / `predict_stream` call |
| `TOOL` | Each tool dispatch — `@tool` functions, `sql_tool`, `genie_tool`, UC functions |
| `LLM` | Each model call, including token counts |
| `CHAIN` | Compiled graph and cross-agent request boundaries |

Tracing is **always on** when MLflow is installed. It never adds overhead that blocks a request — if the tracing backend is unreachable, the agent continues running and the span is silently dropped.

## Dev UI — `/_apx/traces`

During local development (`apx-agent agents run`), a trace browser is available at `/_apx/traces`:

```
http://localhost:8000/_apx/traces
```

It lists every trace from the current session, newest first. Click any row to see the full span tree: inputs, outputs, `apx.*` attributes, token counts, and latency per span. This is the fastest way to answer "what did my agent actually do?"

Deep-link to a specific trace: `/_apx/traces/{trace_id}`.

## Finding a trace from a response

Every served Responses turn returns a response id that **carries the turn's trace id** (#1406):

```
resp-<32 hex chars>
```

The hex suffix is the turn's OpenTelemetry trace id — the same id MLflow records as `tr-<hex>` (v3) or `trace:/<location>/<hex>` (v4). The mapping is deterministic in both directions, with no join table:

```python
from apx_agent import trace_id_for_response_id

trace_id = trace_id_for_response_id(response.id)  # "tr-<hex>"
```

Then deep-link into the dev UI (`/_apx/traces/{trace_id}`) or open the trace in the MLflow UI. In-process, the dev-UI capture store answers directly: `_trace_store.get_by_response_id(response.id)` returns the turn's serialized spans.

A turn that **continues an inbound trace** (distributed tracing, below) keeps the inbound trace id, so the response id still maps to the turn's trace; the response id is also stamped on the trace itself — the `apx.response.id` tag and root-span attribute — so `search_traces` can find it by tag equality.

Untraced turns (MLflow not installed, or the tracing backend failed) keep the legacy random format `resp-<12 hex chars>`. Those ids don't map to a trace — there is none. Tracing failures never break the request.

## MLflow experiments

When deployed to Databricks, traces flow into MLflow. Each agent writes to the experiment configured in `pyproject.toml`:

```toml
[tool.apx]
experiment = "/Shared/research-assistant"
```

View traces in the Databricks UI: open the experiment → **Traces** tab. Each row is one request. The span waterfall shows the full agent loop: tool calls, model calls, sub-agent dispatches.

If no experiment is set, MLflow uses its currently-active experiment. See [Evaluation](../evaluate/overview.md) for how experiments and eval results share the same workspace path.

## Distributed tracing across apps

When a logical leaf is bound to another application, APX sends trace
correlation headers on the outbound request: `traceparent` (W3C, derived from
the caller's active span), `x-apx-caller` (the calling app's name), and
`x-apx-conversation` (#1391 — the caller's conversation id: the inbound one if
this hop received a valid header, else its local session id).

The receiving `/invocations` or A2A `message/send` handler — like the native
host (#1384) — does not continue that context: the hosting proxy injects and
rewrites `traceparent`, and full-trace export drops any span with a remote
parent, so a continued turn would never export. Each turn is its own local
root trace (#1388, and A2A since #1391). When the inbound `traceparent` is
valid and sampled, the receiver records it on that root trace — the
`apx.outbound.trace_id` tag (the caller's trace id; the caller stamps the same
tag with the same value) and the `apx.traceparent` span attribute — so the two
traces join on one tag equality. A validated `x-apx-conversation` header is
stamped as the trace's `mlflow.trace.session` metadata, falling back to the
turn's local session id, so MLflow's session grouping shows a whole
multi-agent conversation in one place.

Streaming handlers keep the local request span open for the body iterator's
lifetime, so spans created during later events remain descendants of it.

Propagation and storage are separate concerns. Independently deployed
applications must all write to the same governed MLflow experiment or trace
location for both sides' traces to be inspectable together (and joinable by
the tag above). If the applications write to different destinations, the
recorded trace id does not move or merge the stored records afterward.

Configure the shared destination on every participating application, for
example:

```toml
[tool.apx]
experiment = "/Shared/research-assistant"
```

The caller controls trace context, not trace storage. APX does not accept a
caller-provided experiment-selection header and does not add an experiment
field to the A2A card. Existing MLflow HTTP propagation headers are sufficient;
there is no APX-specific tracing protocol to configure.

## MLflow autolog tracing

apx-agent enables `mlflow.langchain.autolog()` by default when MLflow is installed. LangChain/LangGraph calls, graph nodes, tool calls, and model calls are captured as MLflow traces alongside APX's request-level spans.

For production lakehouse traces, bind the MLflow experiment to a Unity Catalog trace location so MLflow writes the standard OTEL trace tables there. Data-agent scaffolds do this in `uv run quickstart` with `trace_location=UnityCatalog(catalog_name=..., schema_name=..., table_prefix=...)`. When `MLFLOW_TRACING_SQL_WAREHOUSE_ID` is set, quickstart also applies the generated `.apx/sql/apx_agent_timeline.sql` read model. APX's `apx.*` attributes then become queryable dimensions on standard MLflow trace data instead of a separate trace transport.

The deployed app's service principal writes those tables, so it needs `USE CATALOG`, `USE SCHEMA`, and `SELECT, MODIFY` on each `<table_prefix>_otel_*` table. Deploy grants them when `MLFLOW_TRACING_SQL_WAREHOUSE_ID` is set; `ALL_PRIVILEGES` is not enough. `apx-agent doctor` checks the table grants and prints the `GRANT` statement for any gap.

Langfuse and other OTEL-native trace sources should use the same standard shape: emit OTEL spans, land them in Databricks/Delta through the supported ingestion path, and surface/query them through MLflow and UC tables. ZeroBus fits APX-native lifecycle events that are not already MLflow spans.

To force autologging off:

```bash
APX_AGENT_MLFLOW_AUTOLOG=0 apx-agent agents run
```

Use that only when the model artifact logging overhead matters more than complete auto-instrumentation.

To remove tracing entirely, don't install the `eval` extra — tracing is a no-op when MLflow isn't installed:

```bash
pip install 'apx-agent'       # no tracing
pip install 'apx-agent[eval]' # with tracing
```

## The `apx.*` span attribute schema

Every framework-emitted span carries a stable set of `apx.*` attributes. These are set by the framework — you don't need to add them manually. They're defined in `AuditAttrs`:

### Agent & session
| Attribute | Value |
|---|---|
| `apx.agent.name` | The agent's name |
| `apx.agent.version` | Deployed version |
| `apx.session.id` | Session identifier for multi-turn conversations |
| `apx.response.id` | The turn's response id (`resp-<trace-id-hex>`) — also a trace tag; see [Finding a trace from a response](#finding-a-trace-from-a-response) |
| `apx.operation` | `predict` \| `predict_stream` \| `tool_call` \| `model_call` \| `sub_agent_call` |

### User identity (no PII)
| Attribute | Value |
|---|---|
| `apx.user.token_provided` | `true` if an OBO token was passed |
| `apx.user.hash` | SHA-256(user_id) — for correlation without logging raw IDs |

### Tool calls
| Attribute | Value |
|---|---|
| `apx.tool.name` | Tool function name |
| `apx.tool.uc_function` | Three-part UC name when the tool wraps a UC function |
| `apx.tool.input_keys` | Comma-separated argument names (shape, not values) |
| `apx.tool.input_hash` | SHA-256 fingerprint of the input (not the input itself) |
| `apx.tool.output_type` | Python type name of the return value |
| `apx.tool.output_size` | `len()` of the return value |
| `apx.tool.duration_ms` | Wall-clock time for the tool call |

### Genie calls

Every Genie Conversation API call — the `genie_tool` / `genie_query_tool` /
`genie_agent_tool` factories, `genie_one_tool`, `agent.toml` `genie_agent`
bindings, and calls tagged with the BYO helper
([Genie traces and evals](../evaluate/genie.md)) — carries these attributes
on the calling span. Row values are never recorded: the result shape is
column names and a row count, and generated SQL has string literals masked by
default (`APX_GENIE_SQL_TRACE`: `redacted` default, `full`, `off`; truncated
to 4000 characters). Tagging never raises into a request and is a no-op
without MLflow or an active span.

| Attribute | Value |
|---|---|
| `apx.genie.space_id` | The Genie space ID (absent for Genie One) |
| `apx.genie.conversation_id` | Conversation ID |
| `apx.genie.message_id` | Message ID (chat and binding modes) |
| `apx.genie.mode` | `chat` \| `agent` \| `binding` (the call surface; Genie One is `binding` with no space ID) |
| `apx.genie.status` | Final message status (`COMPLETED`, `FAILED`, …) or the `TIMED_OUT` marker |
| `apx.genie.outcome` | `answered` \| `clarification` \| `error`, derived from the attachments and status |
| `apx.genie.sql` | Generated SQL, literals masked by default, truncated |
| `apx.genie.statement_id` | Statement execution ID of the query result, when there is one |
| `apx.genie.row_count` | Rows returned (recorded where the call surface reads the result or its metadata) |
| `apx.genie.columns` | Comma-joined column names, never values (recorded where the result is read) |
| `apx.genie.latency_ms` | Wall-clock time of the call |
| `apx.genie.error` | Error class and short message, when the call failed |

Two trace tags make Genie traces findable with a metadata-only
`search_traces(include_spans=False)` — this is what the
[eval harvest](../evaluate/genie.md#harvest-real-turns-into-a-dataset)
selects on:

| Trace tag | Value |
|---|---|
| `apx.genie.space_ids` | Comma-joined space IDs the trace's Genie calls used |
| `apx.genie.turns` | Number of Genie turns tagged on the trace (per serving process) |

`agent.toml` `genie_agent` bindings tag the fields AgentKit's
`<id>_ask` / `<id>_poll` / `<id>_query_result` results actually return:
`ask`/`poll` carry the message (status, attachments, IDs — SQL from the query
attachment, row count from its metadata when present), `query_result` carries
columns, a total row count and the statement status — never its rows. Fields
AgentKit does not return (for example latency inside the message) are simply
not set.

### Model calls
| Attribute | Value |
|---|---|
| `apx.model.endpoint` | Model serving endpoint used |
| `apx.model.input_tokens` | Prompt token count |
| `apx.model.output_tokens` | Completion token count |
| `apx.model.streaming` | `true` for streaming requests |

### Sub-agents
| Attribute | Value |
|---|---|
| `apx.subagent.endpoint` | Remote `/invocations` URL |
| `apx.subagent.name` | Display name of the sub-agent |

### Governance decisions
| Attribute | Value |
|---|---|
| `apx.governance.action` | `allow` \| `reject` \| `redact` |
| `apx.governance.policy_id` | Which guard fired |
| `apx.governance.reason` | Human-readable reason |

### Resolved artifact versions

When startup resolves an exact artifact version, every AGENT span carries it as
span attributes and trace tags. Prompt Registry pins
([prompt-registry.md](prompt-registry.md)) are the only kind today.

| Attribute / trace tag | Value |
|---|---|
| `apx.prompt.key` | `[experimental.prompts]` keys, comma-joined in key order |
| `apx.prompt.uri` | The pinned URIs, for example `prompts:/main.prompts.writer/7` |
| `apx.prompt.version` | The pinned versions, in the same order |
| `mlflow.linkedPrompts` | MLflow's own prompt link, trace tag only (root span) |

`mlflow.linkedPrompts` is the tag `mlflow.genai.load_prompt` writes when it runs
inside a trace. APX loads pins at startup, outside any trace, so it writes that
tag on each root span itself, built with MLflow's `update_linked_prompts_tag`.
The MLflow UI then links the trace to the prompt version. If agent code also
loads a prompt during the turn, MLflow merges it into the same tag.

A version is recorded once per process, so a request served on another task or
thread sees what startup loaded. Only exact versions are recorded, never a live
alias. A model or endpoint version would be one more kind with its own three
`apx.<kind>.*` keys in `apx_agent._resolved_versions`; none is resolved yet.

Eval runs carry the same `apx.<kind>.*` tags. Their prompt versions are linked
to the run with MLflow's `link_prompt_version_to_run`. Judges built with
`pinned_judge` add `apx.judge_prompt.*` on the run only. See
[Evals record the versions they scored](prompt-registry.md#evals-record-the-versions-they-scored).

These attributes flow into `system.access.audit_logs` and workspace-level trace tables on Databricks, so compliance queries don't need agent-specific schemas.

## Exporting traces to Delta

For analytics — cost rollups, tool-call frequency, latency P95, prompt heatmaps — export traces to a Delta table:

```bash
apx-agent traces export \
  --experiment "/Shared/research-assistant" \
  --table main.analytics.agent_traces \
  --hours 24
```

Or from Python:

```python
from databricks.sdk import WorkspaceClient
from apx_agent import export_traces

result = export_traces(
    experiment_name="/Shared/research-assistant",
    target_table="main.analytics.agent_traces",
    ws=WorkspaceClient(),
    lookback_hours=24,
)
print(f"Wrote {result.rows_written} traces to {result.target_table}")
```

The exporter auto-creates the table on first run and uses a MERGE upsert, so it's safe to run on a schedule.

### Delta table schema

```sql
CREATE TABLE agent_traces (
    trace_id             STRING NOT NULL,
    experiment_id        STRING,
    agent_name           STRING,
    operation            STRING,    -- predict | tool_call | model_call | ...
    status               STRING,
    start_time_ms        BIGINT,
    execution_time_ms    BIGINT,
    session_id           STRING,
    user_token_provided  BOOLEAN,
    model_endpoint       STRING,
    tool_count           INT,
    governance_action      STRING,    -- allow | reject | redact | NULL
    governance_policy_id   STRING,
    tags                 STRING,    -- JSON of remaining apx.* attrs
    exported_at          TIMESTAMP
) USING DELTA
```

### Example queries

**Cost by agent per day** (join to `system.billing.usage`):

```sql
SELECT
  t.agent_name,
  date_trunc('day', from_unixtime(t.start_time_ms / 1000)) AS day,
  count(*) AS requests,
  avg(t.execution_time_ms) AS avg_latency_ms
FROM main.analytics.agent_traces t
GROUP BY 1, 2
ORDER BY day DESC, requests DESC
```

**Tool call frequency**:

```sql
SELECT
  get_json_object(tags, '$.apx\\.tool\\.name') AS tool_name,
  count(*) AS calls,
  avg(execution_time_ms) AS avg_ms
FROM main.analytics.agent_traces
WHERE operation = 'tool_call'
GROUP BY 1
ORDER BY calls DESC
```

**Governance rejections**:

```sql
SELECT
  governance_policy_id,
  governance_action,
  count(*) AS events
FROM main.analytics.agent_traces
WHERE governance_action IN ('reject', 'redact')
GROUP BY 1, 2
ORDER BY events DESC
```

## Adding custom span attributes

For application-level attributes beyond the built-in `apx.*` schema, use `safe_span` and `set_span_attribute` from the internal tracing module. These are not part of the public API surface but are available for advanced use:

```python
from apx_agent._mlflow_tracing import safe_span, set_span_attribute

@tool
def classify_intent(query: str) -> str:
    """Classify the intent of a user query."""
    with safe_span("classify_intent", span_type="TOOL") as span:
        result = _run_classifier(query)
        set_span_attribute(span, "app.intent.category", result.category)
        set_span_attribute(span, "app.intent.confidence", result.confidence)
        return result.label
```

For audit-relevant attributes that need to appear consistently across agents, open a PR to add them to `AuditAttrs` in `_audit.py` — the constants enforce naming discipline across the codebase.

## Related

- [Dev UI](../get-started/dev-ui.md) — `/_apx/traces` and other dev surfaces
- [Evaluate](../evaluate/overview.md) — MLflow experiments and eval results
- [Guardrails & Safety](../safety/callbacks.md) — governance decisions in traces
