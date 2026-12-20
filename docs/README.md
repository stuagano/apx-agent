# apx-agent documentation

- [positioning.md](positioning.md) — **where apx-agent fits**: what it's for (governed data agents on Databricks), what it's not (a coding-agent orchestrator), and how the layers compose
- [design/agent-mesh-from-data-products.md](design/agent-mesh-from-data-products.md) — **the agent mesh**: extending the UC data-product blueprint (domains, contracts, publishing topology) into a governed agent mesh, with the full architecture diagram

## Get Started

- [get-started/quickstart.md](get-started/quickstart.md) — install, scaffold, run locally, first deploy
- [get-started/migration.md](get-started/migration.md) — **Coming from ADK or OpenAI Agents SDK?** concept-mapping table and translation guide
- [get-started/migrate-agent-bricks.md](get-started/migrate-agent-bricks.md) — **Coming from Agent Bricks Supervisor Agents or Knowledge Assistants?** the `apx-agent migrate` flow: preflight, export, plan, build, check, deploy with approval, parity, cutover or rollback
- [get-started/cli.md](get-started/cli.md) — full CLI reference (`apx-agent agents scaffold`, `apx-agent agents run`, `apx-agent agents deploy`, `apx-agent eval`, ...)
- [get-started/dev-ui.md](get-started/dev-ui.md) — built-in tooling at `/_apx/*` (chat, traces, topology, probe)
- [discovery-data-audit-2026-08-24.md](discovery-data-audit-2026-08-24.md) — Discover Data audit and delivered table/schema sampling contract

## Agents

- [agents/overview.md](agents/overview.md) — agent types, key concepts, how to choose
- [agents/llm-agent.md](agents/llm-agent.md) — `LlmAgent` / `Agent` constructor, `run()`, `stream()`, `max_iterations`
- [agents/data-agent.md](agents/data-agent.md) — `DataAgent`: one line over a Unity Catalog schema
- [agents/coworker.md](agents/coworker.md) — `CoworkerAgent`: join two source systems on a shared key
- [agents/coworker-use-cases.md](agents/coworker-use-cases.md) — two-system join patterns (payroll, revenue ops, warranty, ...)
- [agents/composition.md](agents/composition.md) — `SequentialAgent`, `ParallelAgent`, `LoopAgent`, `agent_tool`
- [agents/routing.md](agents/routing.md) — `RouterAgent`, `HandoffAgent`

## Running agents

- [running/prompt-registry.md](running/prompt-registry.md) — upstream prompt bindings, pinned versions loaded at startup, and preservation across project regeneration

- [running/eval-datasets.md](running/eval-datasets.md) — build Unity Catalog eval datasets from files and labeled traces, score them by name, and record the digest on the run
- [running/runtime-targets.md](running/runtime-targets.md) — compile targets, compatibility reports, and native durable host limits
- [design/legacy-surface-inventory.md](design/legacy-surface-inventory.md) — **legacy surface inventory** (#1376): consumers, contracts and dispositions for ChatAgent, the legacy `/invocations` route, dev-UI/production-host coupling, and the (retired) AppKit bridge
- [running/endpoint-loadtest.md](running/endpoint-loadtest.md) — `agentbricks endpoint loadtest` against a durable `/api/invocations` host
- [running/agentbricks-cli-changelog.md](running/agentbricks-cli-changelog.md) — changelog for every published `databricks-agentbricks` release
- [agents/llm-agent.md#running](agents/llm-agent.md#running) — `agent.run()`, `agent.stream()`, `max_iterations` safety cap
- [running/sessions-and-memory.md](running/sessions-and-memory.md) — session stores, memory stores, example stores
- [running/lakebase-recipe.md](running/lakebase-recipe.md) — Lakebase provisioning, pgvector, pool tuning
- [running/tracing.md](running/tracing.md) — automatic MLflow tracing, span schema, Delta export for analytics
- [running/omnigent-conformance.md](running/omnigent-conformance.md) — `apx omnigent check`: score managed Omnigent Workflows against the governed-workflow features

## Tools

- [tools/overview.md](tools/overview.md) — governed primitives: `sql_tool`, `genie_tool`, `vector_search_tool`, `uc_function_tool`
- [tools/custom-tools.md](tools/custom-tools.md) — `@tool`, `http_tool`, `openapi_tool`, `mcp_tool`, `mcp_toolkit`
- [tools/mcp.md](tools/mcp.md) — Managed MCP gateway

## Multi-agent

- [multi-agent/overview.md](multi-agent/overview.md) — local vs remote sub-agents, durable execution, deploy boundaries
- [multi-agent/a2a.md](multi-agent/a2a.md) — A2A discovery and app-to-app auth
- [running/agent-registry.md](running/agent-registry.md) — the UC agent registry table: routing-ledger columns, allowed values, and the idempotent schema migration

## Sessions and memory

- [running/sessions-and-memory.md](running/sessions-and-memory.md) — session stores, memory stores, `MemoryStore`, `ExampleStore`
- [running/lakebase-recipe.md](running/lakebase-recipe.md) — persistent pgvector memory on Lakebase
- [design/managed-state-contract-map.md](design/managed-state-contract-map.md) — **managed state map** (#854): AgentKit vs ConversationStore vs checkpointer vs MemoryStore, actor isolation, and what is still unknown without a live profile

## Guardrails and safety

- [safety/callbacks.md](safety/callbacks.md) — `before_tool`, `before_model`, `before_agent_callback`, `after_*` hooks
- [safety/policies.md](safety/policies.md) — ALLOW / ASK / DENY policies at the input, tool-call, tool-result and output phases, label policies, audit
- [safety/identity-passthrough.md](safety/identity-passthrough.md) — the identity page: OBO token propagation, the single `query_identity=` setting (per-request resolution, per-tool-kind decision table, custom-claim UC setup, grants, doctor), and the BYO-provider / per-tenant-SP escape hatches
- [safety/tenant-sql.md](safety/tenant-sql.md) / [safety/tenant-sql-how-it-works.md](safety/tenant-sql-how-it-works.md) — moved into the identity page; short pointers remain
- [safety/compliance.md](safety/compliance.md) — Governance integration, audit log, `GuardrailsConfig`, `GovernanceGuard`
- [safety/unity-gateway-external-guardrails.md](safety/unity-gateway-external-guardrails.md) — attach a Unity AI Gateway external guardrail in the UI; what `DENY` and `ASK` look like

## Observability

- [running/tracing.md](running/tracing.md) — automatic MLflow tracing, `/_apx/traces` dev UI, `apx.*` span schema, Delta export

## Deploy

- [deploy/agentbricks-platform.md](deploy/agentbricks-platform.md) — how the Agent Bricks product works (durable-agent model, CLI, deploy, hosting tiers, identity) and where APX fits
- [deploy/overview.md](deploy/overview.md) — deploying to Databricks Apps, compile flow, bundle structure
- [deploy/preview-environments.md](deploy/preview-environments.md) — per-branch preview apps: `apx-agent preview up/down`, naming, ownership marker, Lakebase data branches, CI template
- [deploy/genie-agents-as-code.md](deploy/genie-agents-as-code.md) — declare a Genie Agent in a file; validate, pull, plan and push it across workspaces
- [deploy/troubleshooting.md](deploy/troubleshooting.md) — common failure modes and fixes

## Evaluate

- [evaluate/overview.md](evaluate/overview.md) — MLflow evaluation, `apx-agent eval`, LLM-as-judge, `eval chain`
- [evaluate/genie.md](evaluate/genie.md) — Genie trace attributes, harvesting real Genie turns into eval datasets, Genie scorers, direct-space scoring

## Loops

- [loops/README.md](loops/README.md) — bounded, repeatable **development loops for apx-agent itself** (read-after-write change, simplicity guard, green-CI, reality-test backfill, swallowed-exception sweep, doc drift), built on the Ponytail + Ctk disciplines. See also [CLAUDE.md](../CLAUDE.md).

## Reference

- [reference/configuration.md](reference/configuration.md) — full agent settings reference
- [reference/service-policies.md](reference/service-policies.md) — portable local/native Service Policy declaration
- [reference/pyproject-toml.md](reference/pyproject-toml.md) — `pyproject.toml` shape
- [reference/cost-tracking.md](reference/cost-tracking.md) — token-usage cost estimates for the budget guard and dev UI
- [reference/bedrock-via-ai-gateway.md](reference/bedrock-via-ai-gateway.md) — bind chat to an AI Gateway model service and migrate provider-prefixed declarations
- [reference/ecosystem.md](reference/ecosystem.md) — ecosystem integrations
- [reference/hub.md](reference/hub.md) — apx Hub
- [reference/ci-smoke-test.md](reference/ci-smoke-test.md) — CI smoke test recipe

## Migration guide

Coming from Google ADK or OpenAI Agents SDK? See [get-started/migration.md](get-started/migration.md) for a concept-by-concept translation: `Agent`, `Runner`, `@function_tool`, guardrails, memory, sessions, handoffs, and Databricks-specific additions. Coming from a Databricks Agent Bricks Supervisor Agent or Knowledge Assistant? See [get-started/migrate-agent-bricks.md](get-started/migrate-agent-bricks.md) for the `apx-agent migrate` command-group flow.

## Proposed integration projects

- [Databricks capabilities ticket plan](design/plans/databricks-platform-ticket-plan.md) — managed retrieval, tools, identity, sessions, memory, deployment, tracing, and evaluation
- [Hosted Genie ticket plan](design/plans/2026-12-07-hosted-genie-ticket-plan.md) — hosted analytics plus custom tools
