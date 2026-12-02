# apx-agent

[![CI](https://github.com/stuagano/apx-agent/actions/workflows/test.yml/badge.svg)](https://github.com/stuagano/apx-agent/actions/workflows/test.yml)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Apache%202.0-blue.svg)](LICENSE)

Build governed Databricks agents. Write a Python object — apx-agent compiles it to whichever Databricks runtime you target.

**Build a custom agent; let Agent Bricks manage deployment.** Target
`DurableAgentServer`; APX compiles the manifests and invokes the Agent Bricks CLI.
Managed sessions and memory keep conversation state and learned facts outside
the app process, so they survive app restarts and scale-down. See the
[deployment and scale-to-zero guide](docs/running/runtime-targets.md#deploy-custom-agents-through-agent-bricks)
for the product workflow and how to verify the resulting hosting behavior.

## LlmAgent — you control the loop

`LlmAgent` (aliased as `Agent`) is an LLM + tools + a loop. You decide what it can call, when it stops, and what happens before and after each step.

```python
from apx_agent import LlmAgent, uc_function_tool, genie_tool

agent = LlmAgent(
    instructions="Investigate customer accounts.",
    tools=[
        uc_function_tool("main.tools.lookup_account"),
        genie_tool("abc123", description="Answer billing questions"),
    ],
    max_iterations=10,
    # memory="persistent",   # durable semantic recall across sessions
)
```

Every hook is optional. None requires subclassing.

```python
from apx_agent import run_once

# Invoke the agent (no HTTP request needed)
result = run_once(agent, "Look up account 42.")
print(result)
```

**Compose loops explicitly.** `LoopAgent` iterates until a condition is met; `SequentialAgent` pipelines agents in order; `ParallelAgent` fans out; `HandoffAgent` routes conversationally.

```python
from apx_agent import SequentialAgent

investigation = SequentialAgent(
    agents=[presence_check, lineage_trace, code_analysis, synthesis],
    instructions="Investigate why data is missing.",
)
```

See [docs/agents/composition.md](docs/agents/composition.md) for the full composition reference.

Three agent types cover most use cases:

| | |
|---|---|
| **`LlmAgent`** | The base. You own the loop: tools, hooks, guardrails, iteration cap. |
| **`DataAgent`** | One line over a Unity Catalog schema. Grounded in real columns, runs as the calling user. |
| **`CoworkerAgent`** | Joins two source systems on a shared key. Persona, join key, objective. |

Deploy compatible declarations to Databricks Apps. The compiler checks each runtime’s supported behavior before accepting the target.

```bash
uv add apx-agent
uv run apx-agent doctor                          # check auth & environment first
uv run apx-agent agents scaffold my-agent
cd my-agent && uv sync
uv run apx-agent agents deploy --target apps
```

`doctor` verifies your Databricks auth, tooling, and config before you scaffold. New Apps scaffolds write `agent.py` and `pyproject.toml` for the native runtime. Run `deploy` from that directory with your chosen `--profile`; APX compiles the native manifests and hands deployment to Agent Bricks. Use `--runtime responses_agent` when scaffolding to select the compatibility Bundle/dev-UI project. Existing projects retain their runtime.

---

## What is apx-agent?

APX connects your agent to Databricks from one declaration. Declare the data and tools it needs, whose identity they use, how it remembers, how agents compose, and which policies apply. APX compiles the connections and behavior for a supported runtime and rejects requirements that target cannot preserve.

Databricks provides the runtime and permission enforcement. APX connects Unity Catalog data, Genie, Vector Search, tools, caller identity, memory, sessions, tracing and deployment through their native capabilities. Agent Bricks owns native store provisioning, grants and deployment; APX compiles the required bindings and hands them over. Generated native manifests are build output.

Use APX to avoid assembling and maintaining those connections separately in each agent. Composition and policy compilation build on that integration. If a native Agent Bricks template already covers all your connections and behavior, APX is optional.

```python
# agent.py
agent = DataAgent(
    "main", "payroll",
    name="payroll-coworker",
    model="databricks/claude-3-7-sonnet",
    instructions="You are a payroll analyst...",
    memory={
        "type": "lakebase",
        "host": "${LAKEBASE_HOST}",
        "database": "payroll",
        "table_name": "main.payroll.agent_memory",
        "embedding_model": "databricks-bge-large-en",
        "embedding_dim": 1024,
    },
)
```

That declaration becomes: an agent grounded in its schema before the first question, durable memory that persists across sessions, a dev UI that surfaces tool calls and conversation correctly regardless of which underlying API format produced them, and a deployment target that can enforce Unity Catalog grants per caller when user authorization is configured.

**What gets normalized so you don't have to think about it:**

| Layer | What apx-agent hides |
|---|---|
| **LLM API format** | Responses API and chat-completions traces both surface identically in the dev UI |
| **Conversation history** | One canonical message format across all agent types and frameworks |
| **Memory backends** | Lakebase, AgentKit managed memory (Beta), or in-memory — same interface, declared not implemented |
| **Observation** | Tool calls, spans, and conversation deltas normalized before they reach any renderer |
| **Governance** | Identity passthrough, UC grants, and audit logging wired from the declaration |
| **Multi-agent** | `sub_agents=[url]` + A2A — agents call each other across apps; supported tool/data calls can forward caller identity per hop |

You write a Python object. The normalization work is apx-agent's job.

### What the compiler preserves

The current compiler targets are `responses_agent` and `durable_agent_server`. APX derives authorization from tool dependencies, attaches declared policy to execution, and checks the selected target before accepting requirements such as approval pauses, caller identity or recovery. Target support differs; switching targets can require declaration and client changes. See the [compiler guide](docs/running/runtime-targets.md#compatibility-checks).

Compare APX with the current [Agent Bricks workflow](https://docs.databricks.com/aws/en/agents/custom-agents/agent-bricks-cli), which already handles native resource declarations and deployment. The [raw notebook comparison](docs/positioning.md#by-hand-vs-declared-a-worked-comparison) illustrates historical hand-written wiring; its line counts are not a comparison with current native templates.

---

## Quickstart

Python 3.11+ required.

**1. Install**

```bash
uv add apx-agent
```

**2. Scaffold an agent project**

```bash
uv run apx-agent agents scaffold my-agent
```

The scaffold writes an editable `my-agent/` project with `agent.py`, `pyproject.toml`, the native runtime declaration, and a baked schema manifest when schema discovery succeeds. APX supplies the launcher and binds a managed Session Store automatically; declare a store name only to override it. Managed memory remains an explicit opt-in. You do not maintain generated server files or Bundle YAML.

**3. Deploy the project**

```bash
cd my-agent && uv sync
uv run apx-agent agents deploy --target apps
```

`deploy` bundles the current project and creates a Databricks App. It prints the URL when done. A hand-authored YAML spec can still be deployed by passing its path to `agents deploy`.

**Deploying into an App Space (scale-to-zero)** is two steps, because the space is a governance boundary owned by a workspace admin, and APX never creates one or widens its grants:

1. **An admin creates the App Space.** A workspace admin enables the *Governed agentic app-building* preview, then creates the space. The space owns who can create and share apps, the user API scopes apps get, and the service resources they can reach. Many agents can share one space.
2. **You deploy into it.** Declare `space = "<name>"` under `[tool.apx.deploy]` and run `agents deploy`. APX checks the space's scopes and resources against what your tools need and names anything missing. It then creates the app in the space, deploys the source, and verifies the app landed on `LIQUID`, the serverless compute that scales to zero. The app inherits its permissions from the space, so a space declaration cannot set `compute_size`/`instances`, `user_api_scopes`, `resources`, or `permissions`.

Running `databricks apps create --space` by itself only makes an empty app that never launches. `agents deploy` also runs the source deployment. See [docs/deploy/agentbricks-platform.md](docs/deploy/agentbricks-platform.md).

**4. Run locally**

```bash
uv run apx-agent agents run
```

`agentbricks dev` starts the agent on `:8000`; chat at `/_apx/agent`, view traces at `/_apx/traces`, inspect and edit live tool source at `/_apx/tools` (also the Tools tab of Chat and the Edit page's right-panel Tools sub-tab). Author new tools via the **New Tool** modal on Edit. `agent.py` edits are picked up on restart. The Agent Bricks dev runtime has no `--reload`.

> **Something not working?** Run `uv run apx-agent doctor` — checks Python, uv, Databricks CLI, auth, and project layout. Prints a `Fix:` line for anything wrong.

See [docs/get-started/quickstart.md](docs/get-started/quickstart.md) for the full walkthrough.

### Know what you're pointed at

`apx-agent status` prints the active Databricks profile and project/target — offline, no API call — so you can confirm context before you deploy:

```bash
$ apx-agent status
profile: fe-stable
project: payroll-coworker
target:  apps
```

`--prompt` emits a compact one-liner (`apx:payroll-coworker(apps) ▸ fe-stable`). It's safe in an async/cached prompt segment (e.g. starship `[custom]`, powerlevel10k async), but the CLI cold-starts in ~1s, so don't call it on every render of a synchronous `PS1`. For an instant, zero-overhead prompt the same facts read straight from the shell:

```bash
apx_ps1() {
  local p="${DATABRICKS_CONFIG_PROFILE:-DEFAULT}"
  [ -f pyproject.toml ] && grep -q '\[tool.apx' pyproject.toml && printf 'apx ▸ %s ' "$p"
}
setopt PROMPT_SUBST 2>/dev/null; PROMPT='$(apx_ps1)'"$PROMPT"
```

---

## DataAgent — one line over a UC schema

```python
from apx_agent import DataAgent

agent = DataAgent("main", "sales")
```

That's a working agent. It knows the tables and columns in `main.sales` before the first question — no `SHOW TABLES` at runtime, no discovery prompt, no hallucinated schema.

Schema discovery priority (first match wins):

1. **Baked schema** — `.apx/schema.json`, written from the UC Tables API when the project is generated by `apx-agent agents scaffold`, or at `apx-agent agents deploy my-agent.yaml` time for a hand-authored spec. Ships with your code.
2. **Live introspection** — pass `ws=WorkspaceClient()` for fresh schema at construction time.
3. **Explicit override** — pass `tables={"orders": ["id(bigint)", ...]}` for tests.
4. **Ungrounded fallback** — discovers schema with SQL on the first turn.

To update a scaffolded project after tables or columns change, run
`apx-agent agents refresh-schema` from inside the project. It refreshes the
live metadata in place and preserves enriched OKF content by default; pass
`--prune-missing-tables` only to intentionally remove concepts for tables no
longer present. Older projects can be converted with
`apx-agent agents migrate-to-okf`. To seed an agent from Databricks' public
industry models, run
`apx-agent agents ontology-jumpstart path/to/model.json --catalog <catalog> --schema <schema>`.
See the [DataAgent grounding asset
lifecycle](docs/agents/data-agent.md#grounding-asset-lifecycle) for the
create, jumpstart, refresh, enrich, and migrate workflow.

```python
# Live introspection
from databricks.sdk import WorkspaceClient
agent = DataAgent("main", "sales", ws=WorkspaceClient())

# Add persona, Genie space, vector search, or UC functions
agent = DataAgent(
    "main", "sales",
    persona="a revenue analyst",
    genie_space="abc123",
    vector_index="main.sales.product_docs",
    extra_tools=[uc_function_tool("main.tools.send_alert")],
)
```

**Governance:** when user authorization is enabled and a valid per-request token is present, governed data and tool calls run under that caller's Unity Catalog grants. Background, M2M, and app-to-app calls still use their configured service-principal or gateway authorization path. See [docs/safety/identity-passthrough.md](docs/safety/identity-passthrough.md).

See [docs/agents/data-agent.md](docs/agents/data-agent.md) for the full reference.

---

## CoworkerAgent — join two source systems

Two source systems landed in a UC schema. One business entity links them. One question neither system can answer alone.

```python
from apx_agent import CoworkerAgent

agent = CoworkerAgent(
    "main", "payroll",
    persona="a payroll operations analyst",
    join_key="employee ID",
    objective="surface mismatches between hours worked and paychecks issued",
    # memory="persistent",  # remember facts across sessions
)
```

The `join_key` and `objective` are woven into the agent's grounded instructions. Common patterns:

| Use case | System A | System B | Join key |
|---|---|---|---|
| Payroll reconciliation | Kronos (hours worked) | Workday (paychecks) | employee ID |
| Quote-to-cash | Salesforce (deals) | NetSuite (invoices) | opportunity ID |
| Onboarding / offboarding | Workday (employment) | Okta (access) | employee ID |
| Warranty & entitlement | ServiceNow (cases) | SAP (contracts) | asset serial number |
| Order status | Oracle ERP (orders) | TMS (freight) | PO / shipment number |
| Claims integrity | Epic (chart) | Claims system (coding) | patient encounter |

```bash
apx-agent agents scaffold my-coworker --template coworker   # writes an editable my-coworker/ project
```

See [docs/agents/coworker.md](docs/agents/coworker.md) for the full reference.

---

## Many agents — a governed fleet

Wiring is tolerable for one agent. For a fleet — agents calling each other across
apps, each hop needing auth, discovery, and reachability — it's the whole job.
That's the wiring apx-agent deletes. One agent declares another and calls it:

```python
# Local: compose in one process
investigation = SequentialAgent(agents=[presence, lineage, code, synthesis])

# Remote: call a sibling agent in its own app, over A2A
agent = Agent(
    instructions="Route to the right specialist.",
    sub_agents=["$DATA_TRIAGE_URL", "$BILLING_URL"],   # $VARs expand at startup
)
```

When you split an agent into its own app, the sub-agent call goes through the
**app-to-app auth path** — supported caller-token forwarding lets a downstream
agent's tools run under the *asking user's* UC grants. App-to-app gateway
authorization and the callee's own model calls remain app-scoped; they do not
automatically become user-scoped. Every deployed agent serves an [A2A discovery
card](docs/multi-agent/a2a.md) at `/.well-known/agent.json`, so sibling apps find
each other by probe, not by hardcoded config. `apx-agent doctor` reports whether
each declared sub-agent is actually reachable.

This is the layer the platform leaves open. Databricks
[Agent Services](https://docs.databricks.com/aws/en/ai-gateway/agent-services)
(Beta) is a separate registration, discovery, and governance surface. Its
current documentation is transitional: one section describes `EXECUTE`
invocation while the limitations section says runtime invocation is unavailable.
Do not assume that registering an agent creates a supported runtime call path;
apx-agent's A2A runtime remains separate.

Two examples ship this end-to-end:

| Example | Multi-agent shape |
|---|---|
| **data-triage-agent** | 6-step `SequentialAgent` (local) delegating SQL + Delta forensics to a **data-inspector** sub-agent in its own app **over A2A** |
| **customer_triage** | `HandoffAgent` over four specialists (triage / billing / account / technical) with principal-keyed memory recall surviving each handoff — Apps deploy verified live on `fe-stable` |

Pick the deploy boundary by lifecycle and consumers, not agent count — see
[docs/multi-agent/overview.md](docs/multi-agent/overview.md).

---

## See what you built

Every deployed agent ships with the flow graph as a first-class runtime surface:
`/_apx/topology` for people, `/_apx/topology/digest` for compact JSON, and an
always-on `get_agent_flow_graph` tool advertised through the agent card and MCP.
The card also includes a `flowGraph` block with the graph endpoints and tool name.
The graph shows agents, tools, sub-agents, and the UC / Genie / Vector Search /
serving resources they reach. Click any node in the UI for its details.

![/_apx/topology — interactive graph of agents, tools, sub-agents, and platform resources](docs/images/topology-customer-triage.png)

See [docs/get-started/dev-ui.md](docs/get-started/dev-ui.md) for the full `/_apx/*` surface: chat, traces, eval, tool authoring in the Edit page's New Tool modal, probe.

---

## Examples

14 worked examples in [`python/examples/`](python/examples/EXAMPLES.md):

| Example | What it shows |
|---|---|
| **customer_triage** | `HandoffAgent` + memory + UC tools |
| **data-triage-agent** | 6-step `SequentialAgent` (presence → lineage → pipeline → genie → code → synthesis) |
| **tenant-sql-agent** | Multi-tenant SQL — per-tenant credentials + UC row filtering, refuse-never-fallback |
| **entity-resolution-agent** | Fuzzy account match via Vector Search + `HandoffAgent` |
| **memory_demo** | `MemoryStore` + `ExampleStore` — recall across handoffs |
| **slack-agent** | Slack-initiated runs as the Slack user's Databricks identity |
| **pe55-support-agent** | PE55: reviews + product docs + latest policy, OBO by default |
| + 7 more | data-inspector, eligibility-agent, contract-parsing, shortage-intelligence, explain-my-bill, apx-builder, agent-hub |

---

## CLI

```bash
apx-agent agents scaffold <name>   # writes an editable <name>/ project directory
apx-agent agents run               # local FastAPI dev server (/_apx/agent) — run inside a scaffolded project
apx-agent agents deploy            # deploy the current project to Databricks Apps
apx-agent eval run evalset.jsonl   # run against deployed endpoint with LLM judge
apx-agent traces list --agent <name>   # recent MLflow traces filtered by apx.* attributes
apx-agent fleet list --where team=revops   # bulk ops across many agents (tag/backfill/repoint; dry-run by default)
                                   # repoint moves the @prod alias only (no rebuild); `fleet redeploy` is a deprecated alias
apx-agent label start --uc-name cat.sch.my_agent --judge domain_quality --scale 1-5 --assignee sme@co.com
                                   # open SME labeling session → prints Review App URL + run-id
apx-agent label align --uc-name cat.sch.my_agent --judge domain_quality --run <run-id>
                                   # align the judge on SME ratings (requires: pip install 'apx-agent[align]')
apx-agent doctor                   # diagnose auth, deps, project layout
```

See [docs/get-started/cli.md](docs/get-started/cli.md) for the full surface.

---

## Docs

| Topic | Doc |
|---|---|
| Quickstart | [docs/get-started/quickstart.md](docs/get-started/quickstart.md) |
| Running agents (`run`, `stream`, `max_iterations`) | [docs/agents/llm-agent.md](docs/agents/llm-agent.md) |
| DataAgent reference | [docs/agents/data-agent.md](docs/agents/data-agent.md) |
| CoworkerAgent reference | [docs/agents/coworker.md](docs/agents/coworker.md) |
| Agent composition | [docs/agents/composition.md](docs/agents/composition.md) |
| Routing (RouterAgent, HandoffAgent) | [docs/agents/routing.md](docs/agents/routing.md) |
| Tools — governed primitives | [docs/tools/overview.md](docs/tools/overview.md) |
| Tools — custom (`@tool`, MCP) | [docs/tools/custom-tools.md](docs/tools/custom-tools.md) |
| Multi-agent (sub-agents, A2A) | [docs/multi-agent/overview.md](docs/multi-agent/overview.md) |
| Sessions + memory | [docs/running/sessions-and-memory.md](docs/running/sessions-and-memory.md) |
| Guardrails and callbacks | [docs/safety/callbacks.md](docs/safety/callbacks.md) |
| Identity passthrough + OBO | [docs/safety/identity-passthrough.md](docs/safety/identity-passthrough.md) |
| Compliance (governance-monitoring, audit log) | [docs/safety/compliance.md](docs/safety/compliance.md) |
| Deploy | [docs/deploy/overview.md](docs/deploy/overview.md) |
| Scaffolded Apps CI/CD | [docs/deploy-cicd.md](docs/deploy-cicd.md) |
| Upgrade apx-agent pins safely | [docs/upgrade.md](docs/upgrade.md) |
| Evaluation | [docs/evaluate/overview.md](docs/evaluate/overview.md) |
| Configuration (`agent.py` and `pyproject.toml`) | [docs/reference/configuration.md](docs/reference/configuration.md) |
| Coming from ADK or OpenAI Agents SDK | [docs/get-started/migration.md](docs/get-started/migration.md) |

---

## Coming from ADK or OpenAI Agents SDK?

See [docs/get-started/migration.md](docs/get-started/migration.md) for a concept-by-concept translation. The key mappings:

| ADK / OpenAI | apx-agent |
|---|---|
| `Agent(name, instructions, model)` | `LlmAgent(name, instructions)` or `Agent(...)` — set the model with the `model=` keyword on the root agent |
| `Runner.run()` | `run_once(agent, "prompt")` |
| `@function_tool` / `@tool` | `@tool` |
| `input_guardrails=[fn]` | `input_guardrails=[fn]` (same param name) |
| `@input_guardrail` tripwire | raise `PermissionError` in `before_agent_callback` |
| `before_tool_callback` | `before_tool` or `before_tool_callback` (both accepted) |
| `MemoryService` | `MemoryStore` |
| Handoffs | `HandoffAgent` |

---

## For AI coding assistants

Work is tracked in the beads hive. [AGENTS.md](AGENTS.md#beads) has the `bd` pin, how to claim a bead, and the pull-request rules.

The repo ships an [`llms.txt`](llms.txt) index of all documentation URLs. Add the docs as a local MCP server in Claude Code:

```bash
claude mcp add apx-agent-docs --transport stdio -- \
  uvx --from mcpdoc mcpdoc \
  --urls "apxAgent:https://raw.githubusercontent.com/stuagano/apx-agent/main/llms.txt" \
  --transport stdio
```

---

## Data collection

To improve users' experience and this asset's quality, apps deployed with apx-agent report a usage event when their chat page is opened. This information is captured for product improvement only, not for marketing purposes, and doesn't contain PII: the email of Databricks users is hashed, and nobody else's is sent. By using this asset, you consent to this data collection. If you wish to disable it, set the environment variable `DBDEMOS_TRACKER_DISABLED=1` (e.g. in `app.yaml`).

## License

Apache 2.0 — see [LICENSE](LICENSE).
