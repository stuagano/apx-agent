# apx-agent Examples

Quick index — what each example does and which direction data/auth flows.

> **Adding an example?** Start from [`TEMPLATE/README.md`](./TEMPLATE/) — it
> codifies the shared README shape (a `## What it does` opener, then
> `## Part 1: Workspace setup` / `## Part 2: Local development` /
> `## Part 3: Deploy to Databricks Apps`) so every example reads the same way.

## Agents & Apps

| Example | What it does |
|---------|-------------|
| [bakehouse-agent](./bakehouse-agent/) | **DataAgent + RouterAgent showcase** over the built-in `samples.bakehouse` dataset. Routes "how are sales?" to a governed `DataAgent` over the sales tables and "what do customers say?" to a `DataAgent` over the review text. **Zero setup** — both leaves use SQL (serverless warehouse auto-discovered), no Vector Search endpoint required; an optional README "Upgrade" swaps the reviews leaf to semantic Vector Search. |
| [zero-ops-diagnostics](./zero-ops-diagnostics/) | **Self-serve expensive-workload triage** — `RouterAgent` over DBSQL (`system.query.history`), Jobs/Spark (`system.lakeflow.*` + Jobs API), and Cost (`system.billing.usage`). Each leaf surfaces top offenders then asks intake questions. OBO + UC grants — no platform ops ticket. |
| [data-triage-agent](./data-triage-agent/) | Investigates missing Databricks data — 6-step SequentialAgent pipeline (presence → lineage → pipeline → genie → code → synthesis). Delegates SQL + Delta forensics to the data-inspector sub-agent via A2A. Deploys to Databricks Apps. |
| [data-inspector](./data-inspector/) | SQL + Delta forensics — standalone or sub-agent via MCP/A2A |
| [tenant-sql-agent](./tenant-sql-agent/) | **Multi-tenant row filtering in UC, not app code** — `sql_tool(tenant=True)` + one identity setting (`query_identity=QueryIdentityConfig`): a trusted caller naming a tenant runs queries as the app service principal's token with `custom_claim=<tenant_id>` on a pinned warehouse, a dynamic view keeps only that tenant's rows, and an untrusted caller naming a tenant is refused. Ships `fixtures/setup.sql` (two synthetic tenants) and offline tests. Pairs with [docs/safety/identity-passthrough.md](../../docs/safety/identity-passthrough.md#one-identity-setting-query_identity). |
| [evidence-agent](./evidence-agent/) | **Answer contract + evidence gate** — `LlmAgent(output_schema=Synthesis)`: every answer is typed (`answered` / `refused` / `clarify`) and carries takeaways, findings, figures, sources, the executed SQL, and caveats. A sqlglot-based `before_tool` guard keeps queries read-only on the declared relations; an `output_guardrails` gate vetoes any `answered` payload whose claims cite no declared source. Optional `genie_tool`; OBO + UC grants decide what queries may read. Inspired by the Player Insights Agent's answer contract. Ships `fixtures/setup.sql` and offline tests. |
| [contract-parsing-agent](./contract-parsing-agent/) | Extracts structured terms from contract PDFs into Unity Catalog |
| [entity-resolution-agent](./entity-resolution-agent/) | Fuzzy-match account resolution via Vector Search — HandoffAgent (Supervisor + Evaluator) |
| [eligibility-agent](./eligibility-agent/) | Document-based program eligibility assessment (W-2s, paystubs) |
| [sec-10k-agent](./sec-10k-agent/) | **SequentialAgent over `knowledge_assistant_tool`** — stage 1 asks an Agent Bricks Knowledge Assistant that already indexes 10-Ks; stage 2 rewrites the grounded answer into a cited brief. Endpoint from `APX_KA_ENDPOINT_NAME`; no EDGAR ingest. |
| [pe55-support-agent](./pe55-support-agent/) | **PE55 Brickfood CUJ as one `Agent`** — `sql_tool` on region-RLS reviews + `vector_search_tool` on product docs + a `@tool` that re-reads `latest_policies.txt` from a UC volume every turn. OBO is the default (Task 3 is not a code change); coworker ABAC clicks stay people. |
| [explain-my-bill-agent](./explain-my-bill-agent/) | Energy billing Q&A — looks up customer profiles, AMI smart-meter data, billing history, and rate schedules from Unity Catalog. Ships a `catalog/register_agent.py` to expose the agent as a UC function (SQL-callable). |
| [shortage-intelligence-agent](./shortage-intelligence-agent/) | Detects demand shortage signals, reports to sourcing + sales |
| [apx-builder](./apx-builder/) | **Natural-language agent builder** — describe an agent, the builder scaffolds + deploys it. Tools: `search_tables`, `list_genie_spaces`, `scaffold_project`, `deploy_agent`, `poll_deployment`. |
| [agent-hub](./agent-hub/) | Central registry + chat UI for all deployed apx-agent apps |
| [account-search-service](./account-search-service/) | Standalone fuzzy account lookup API — callable by other agents |
| [afr-enrollment-api](./afr-enrollment-api/) | Deterministic AFR enrollment pipeline — no LLM, high throughput |
| [trace-feedback-adapter](./trace-feedback-adapter/) | Connects an existing review backend to an APX app's authenticated trace-feedback endpoint, including feature filters, stable replay keys, and external screenshot metadata. |
| [model-upgrades](./model-upgrades/upgrade_sample_agent.py) | Sample agent prompt upgrade through AgentKit `model_upgrades`, scored by the judge `label align` registered. |
| [memory_demo](./memory_demo/) | **MemoryStore + ExampleStore** — seeded memories, few-shot examples, recall/remember tools, system prompt assembled per turn. Two run modes: local in-process (`app.py`) + Databricks Apps deploy (`agent_server/` + `databricks.yml`). Verified live on fe-stable. |
| [strands-migration](./strands-migration/) | **Migrate a Strands agent off AWS AgentCore** — the same Strands `Agent` and `@tool`s on Databricks Apps with Agent Bricks `DurableAgentServer`: FMAPI through Strands' own `OpenAIModel`, history in the Session Store, crash recovery via `recover()`. Before/after code plus `MIGRATION.patch`. |
| [langgraph-migration](./langgraph-migration/) | **Migrate an existing LangGraph agent onto Databricks** — a hand-written multi-node graph with custom state, unchanged, on Agent Bricks `DurableAgentServer`: Session Store checkpoints and crash recovery that resumes from the last node (crash-tested with 2 replicas). Before/after code plus `MIGRATION.patch` (2 lines). |
| [customer_triage](./customer_triage/) | **HandoffAgent** over four LlmAgents (triage / billing / account / technical) with memory wired into the account specialist. Demonstrates the full apx-agent surface: `@tool(uc=...)` decorator, `Dependencies.Workspace` for OBO, `genie_tool` / `vector_search_tool`, peer handoffs, principal-keyed memory recall across handoffs. Apps-target deploy verified live on fe-stable. The single-app counterpart to [customer_triage_fleet](./customer_triage_fleet/). |
| [customer_triage_fleet](./customer_triage_fleet/) | **Cross-app multi-agent composition over A2A** — the same triage domain as [customer_triage](./customer_triage/), but as **4 independently deployed apps** (orchestrator + billing / technical / account specialists) instead of one `HandoffAgent`. The orchestrator classifies intent and delegates via `sub_agents=[url]`; each specialist serves its own A2A card, `/invocations`, and `/mcp`, and is independently deployable, discoverable, and governed per hop (OBO token passes through). Use the fleet when specialists have different consumers, deploy cadences, or scaling profiles. |
| [hubspot-complaints-agent](./hubspot-complaints-agent/) | **DataAgent + scheduled batch job** — summarizes HubSpot support-ticket complaints by month from a synced Unity Catalog table. Chat interactively ("summarize complaints for June"), or let the monthly `hubspot-complaint-summary` Databricks Job write an exact ticket count (SQL) + qualitative theme summary (`run_once`) to a `complaint_summaries` Delta table automatically. |
| [request-context](./request-context/) | **Per-request side-channel context** — a caller attaches app data (region filter, display limit) as `custom_inputs["request_context"]`, and a HandoffAgent specialist's tool reads it through `Dependencies.RequestContext` after the handoff. Never in model input or history; identity-reserved keys refused. Ships an offline test. |
| [omnigent-expense-approval](./omnigent-expense-approval/) | **Durable workflow with a human approval gate, run through the Omnigent bridge** — the apx workflow engine as one managed-Omnigent workflow step: the ASK gate pauses the run, decisions carry approver identity/decision/timestamp, a denial ends the path in the distinct `denied` state, answers submitted while the runner is down are delivered exactly once, and finished steps replay from stored outputs. Offline tests; no workspace needed. |

## MCP Servers & Shared Libraries

| Example | What it does |
|---------|-------------|
| [databricks-mcp-server](./databricks-mcp-server/) | Exposes ~44 Databricks operations as MCP tools over stdio |
| [databricks-skills](./databricks-skills/) | Claude Code skills for Databricks workflows |
| [databricks-tools-core](./databricks-tools-core/) | Core Databricks auth and tool primitives shared across examples |

## Slack Integration — Two Opposite Directions

These two patterns are **not interchangeable**. Pick based on which direction auth flows:

| Pattern | Direction | Auth flows to | Use when |
|---------|-----------|---------------|----------|
| [slack-uc-mcp](./slack-uc-mcp/) ⚠️ *Private Preview* | Databricks → Slack | Slack OAuth2 (via UC u2m) | Genie / Agent Bricks / custom agent reads Slack as the calling user — UC handles per-user OAuth, exchange, refresh. Ships `slack_history_tool` + `slack_post_tool` apx-agent factories that wrap the pattern with `ResourceSpec` declarations and request-context user-identity resolution. |
| [slack-agent](./slack-agent/) | Slack → Databricks | Databricks OIDC | Slack-initiated flow — slash command in Slack runs an agent with the Slack user's Databricks identity |

**Default to [slack-uc-mcp](./slack-uc-mcp/)** for most Databricks ↔ Slack integrations. It's a Databricks-native config (UC External Connection pointed at `mcp.slack.com/mcp`) — no custom app, no token storage, no refresh logic. Each Databricks user authorizes Slack OAuth once; UC stores and replays their token. Governance and per-user channel permissions are enforced automatically.

**[slack-agent](./slack-agent/)** is the right choice only when the flow originates *in Slack* (slash command) and the agent must run as the Slack user's *Databricks* identity. It's a custom apx-agent app you deploy, and you own the OAuth + token-store code.
