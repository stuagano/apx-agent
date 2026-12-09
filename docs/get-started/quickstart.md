# Quickstart

In this guide you'll install apx-agent, scaffold a real agent project grounded in a Unity Catalog schema, and deploy it to Databricks Apps.

**What you'll build:** a governed data agent that queries your Unity Catalog schema, runs every query as the calling user's identity, and streams answers through a built-in chat UI. You'll deploy it to Databricks Apps in the final step.

**Time:** 10–15 minutes for a first-time setup.

---

> **Coming from Google ADK or OpenAI Agents SDK?**
> `LlmAgent` (aliased as `Agent`) is your `Agent`. `DataAgent` is a specialized `Agent` grounded in a real UC schema. The scaffold below writes that intent directly into a real `agent.py`. See [migration.md](migration.md) for a full concept-mapping table.

---

## Prerequisites

**Python 3.11 or higher is required.** Check before continuing:

```bash
python --version   # or python3 --version
```

### Step 1 — Install tools

```bash
# uv — Python package and project manager
curl -LsSf https://astral.sh/uv/install.sh | sh

# A current Databricks CLI (not the legacy pip-installable databricks-cli)
brew tap databricks/tap && brew install databricks
# or: curl -fsSL https://raw.githubusercontent.com/databricks/setup-cli/main/install.sh | sh
```

### Step 2 — Authenticate

```bash
databricks auth login --host https://<workspace>.cloud.databricks.com --profile <name>
databricks current-user me --profile <name>   # must succeed before apx-agent agents run
```

If you have multiple profiles:

```bash
export DATABRICKS_CONFIG_PROFILE=<name>
```

### Step 3 — Check workspace requirements

Before continuing, confirm your workspace has:

- Access to the LLM the agent calls — the scaffold defaults to `system.ai.claude-sonnet-4-6` on Foundation Model API. Check under **Serving** that it's available to your user.
- A SQL warehouse (Classic, Pro, or Serverless) — needed for `DataAgent` queries.
- Databricks Apps enabled — check under **Workspace Settings → Apps**. Without this, `apx-agent agents deploy` will fail.

### Step 4 — Install apx-agent

**As a global CLI tool** (recommended — makes `apx-agent` available from any terminal):

```bash
uv tool install apx-agent
```

This adds `apx-agent` to your PATH so you can run `apx-agent agents list`, `apx-agent doctor`, etc. from anywhere without activating a venv.

> **Already have a project?** Also add it as a project dependency so your `uv.lock` pins the exact version:
> ```bash
> uv add apx-agent
> ```

To pin a specific version: `uv tool install "apx-agent==<version>"`. To track `main`: `uv tool install "apx-agent @ git+https://github.com/stuagano/apx-agent.git@main#subdirectory=python"`.

> **Using `uv run` instead?** All commands in this guide also work as `uv run apx-agent <cmd>` from inside your project directory — `uv run` picks up the project's venv automatically.

### Verify your setup

```bash
uv run apx-agent doctor            # checks Python, uv, Databricks CLI, auth, project layout
uv run apx-agent doctor --offline  # skip the live workspace round-trip (CI / offline)
```

`apx-agent doctor` prints a `Fix:` line for anything wrong. Auth errors caught here are cleaner than errors mid-run.

---

## Scaffold and deploy

### Step 5 — Scaffold a real project

Two ways to tell apx-agent what to build — both produce the same durable,
editable project, never just a spec file:

```bash
# Flags/wizard:
uv run apx-agent agents scaffold my-agent

# Or describe it in plain English instead:
uv run apx-agent generate "an agent that answers questions about my sales data"
```

`scaffold` writes `my-agent/` in the native Apps shape: `agent.py` (the agent
declaration), `pyproject.toml`, `agent.toml` and `app.yaml` (compiled from the
declaration), `server.py` (the Agent Bricks entrypoint), `.gitignore`,
`README.md`, and a `.agentbricks/` project file. The `data` and `coworker`
templates also write `.apx/sql/apx_agent_timeline.sql` (trace-timeline SQL) —
grounded against your catalog/schema (auto-detected, or pass
`--catalog`/`--schema` explicitly). There is no `databricks.yml`: native
projects deploy through Agent Bricks, not a Bundle.
`generate` does the same, but an LLM infers the template kind, persona, and
data source from your description and only asks follow-up questions for
whatever it couldn't confidently fill in.

> **Skip interactive prompts:** `uv run apx-agent agents scaffold my-agent --no-interactive` uses defaults. You can reconfigure later by editing `agent.py` or re-running scaffold with `--force`.

> **Project location:** scaffold writes into the current directory by default; pass `--dir` to choose another.

### What scaffold gave you

```python
import os

from apx_agent import DataAgent

_CATALOG = "samples"
_SCHEMA = "nyctaxi"

agent = DataAgent(
    os.environ.get("APX_CATALOG", _CATALOG),
    os.environ.get("APX_SCHEMA", _SCHEMA),
    name="my-agent", model='system.ai.claude-sonnet-4-6', target='durable_agent_server',
)
```

That's `my-agent/agent.py` — a real, editable Python file, not a spec you have
to fill in later. When the workspace can't be reached (or you don't pass
`--catalog`/`--schema`), scaffold grounds the agent against `samples.nyctaxi`
so a fresh `apx-agent agents run` can answer a real question immediately.

### Step 6 — Deploy to Databricks Apps

```bash
cd my-agent && uv sync
uv run apx-agent agents deploy --profile <name>
```

Native projects deploy through Agent Bricks: `agents deploy` validates the
declaration, stages the image inputs, hands the rollout to
`agentbricks deploy` (which builds and starts the app together), then polls
readiness and runs a `/readyz` gate. It prints the app URL when it finishes.
The app is named `agent-bricks-my-agent` (native deploys add the
`agent-bricks-` prefix). `--profile` is required for the native path — the
same profile you authenticated in Step 2.

Preview the plan without touching the workspace:

```bash
uv run apx-agent agents deploy --dry-run   # prints target, names, step list — "deployment: Agent Bricks"
```

(Only legacy `responses_agent` Bundle projects and App Space projects deploy
through a `databricks.yml` Bundle; see
[../deploy/overview.md](../deploy/overview.md) for how the path is chosen.)

---

## Run locally first

```bash
cd my-agent && uv sync
uv run apx-agent agents run
```

The scaffolded `durable_agent_server` project serves locally on `agentbricks
dev` (other layouts via uvicorn) on `:8000` — leave it running in one terminal
and edit `agent.py` in your IDE in the other.

### Walk through the dev UI

The scaffolded agent is grounded against `samples.nyctaxi` by default. Walk through this before deploying:

1. **Open `http://localhost:8000`.** It redirects to `/_apx/agent` — a tabbed shell with **Chat · Edit · Eval · Probe** tabs and **Topology** / **Traces** header buttons.

2. **On the Chat tab**, ask "what tables can you query?" then "how many taxi trips are in the data?". The agent picks the SQL tool, runs the query as you (your OAuth token, your UC grants), and streams the answer with the tool call shown inline.

3. **Click Traces** to open `/_apx/traces`. Click a row to drill into the span tree — LLM call, tool call, SQL execution, response. Production traces look identical, stored in your workspace's MLflow experiment.

4. **Open `agent.py` in your IDE.** Change `instructions=` to something specific to your data, save, and restart the server (or run it with `--reload` to pick up edits automatically). Ask another question and watch the new behavior.

> **Connect your own data:** Click **Open Setup** in the chat panel (or go to `/_apx/setup`) — pick a catalog, schema, and SQL warehouse. Setup writes values to `.env` and can rewrite `agent.py` grounded in the real columns.

> **SQL query returns nothing?** The SQL warehouse is probably stopped. Open the **Probe** tab at `/_apx/probe/checks` to confirm and start it.

From inside `my-agent/`, deploy with:

```bash
uv run apx-agent agents deploy --profile <name>
```

`agents deploy` hands the native project to Agent Bricks, which builds and
starts the Databricks App, and prints the URL when the readiness gate passes.

---

## Confirm the deploy is live

1. **Check `/readyz`** — `curl <app-url>/readyz` returns `{"status":"ok"}` when the agent is running and all capabilities (memory, warehouse) are healthy.
2. **Ask a question** — open `<app-url>` in a browser and ask what you tested locally.
3. **Check traces** — go to **Machine Learning → Experiments** in your workspace and find your agent's experiment. A trace with a successful tool call confirms the full stack is working.

If the app shows a 502 or `/readyz` returns an error, run `uv run apx-agent doctor` and see [../deploy/troubleshooting.md](../deploy/troubleshooting.md).

---

## Updating your agent

Edit `agent.py` locally and redeploy from the project directory:

```bash
uv run apx-agent agents deploy --profile <name>
```

The redeploy goes out under the same App name, so the URL does not change.
(From the machine that first deployed the agent, `apx-agent agents redeploy
<catalog.schema.name>` reruns the deploy from the remembered project
directory.)

---

## Teardown

Remove the deployed App and everything apx-agent owns for it:

```bash
uv run apx-agent destroy --profile <name>
```

Native teardown requires the explicit `--profile` (without it, `destroy`
exits with `Native teardown requires an explicit --profile.`). It verifies
ownership, deletes the App and its owned Runtime Store, clears the apx
deploy-state record, and removes the per-app state folder under
`/Shared/apx-agent`. Shared session and memory stores are kept, so other
agents that use them are unaffected. Details:
[../running/runtime-targets.md](../running/runtime-targets.md#start-with-an-apps-project).

---

## Agent types

The scaffolded agent is a `DataAgent`. If you need something different:

| You want | Use |
|---|---|
| Full control over tools and the agent loop | `LlmAgent` / `Agent` |
| A governed agent over one UC schema | `DataAgent` |
| Two source systems joined on a shared key | `CoworkerAgent` |
| A pipeline of agents in sequence | `SequentialAgent` |
| Conversational routing to specialists | `HandoffAgent` |

### LlmAgent — direct construction

If you know the tools you want and don't need schema auto-discovery:

```python
from apx_agent import Agent, uc_function_tool, genie_tool

agent = Agent(
    name="support_agent",
    instructions="Help users understand their account.",
    tools=[
        uc_function_tool("main.tools.lookup_account"),
        genie_tool("abc123", description="Answer billing questions"),
    ],
    max_iterations=10,
)
```

Run it the same way: `uv run apx-agent agents run`.

> **If you know ADK or OpenAI Agents SDK:** `Agent(name, instructions, tools)` maps directly — same shape, same idea. `run_once(agent, "prompt")` is the no-HTTP runner. See [migration.md](migration.md) for the full mapping.

### CoworkerAgent — join two source systems

```python
from apx_agent import CoworkerAgent

agent = CoworkerAgent(
    "main", "payroll",
    persona="a payroll operations analyst",
    join_key="employee ID",
    objective="surface mismatches between hours worked and paychecks issued",
)
```

Scaffold one with:

```bash
apx-agent agents scaffold my-coworker --template coworker
```

See [../agents/coworker.md](../agents/coworker.md) for the full reference.

---

## Add tools

Every tool is a Python function decorated with `@tool`, or a built-in governed primitive:

| Tool | What it wraps |
|---|---|
| `uc_function_tool("catalog.schema.fn")` | A Unity Catalog SQL function |
| `genie_tool("space_id")` | A Genie space — natural-language SQL over any data |
| `vector_search_tool("index_name")` | A Databricks Vector Search index |
| `@tool def fn(...) -> str` | Any Python function |

```python
from apx_agent import Agent, uc_function_tool, tool

@tool
def lookup_account(account_id: str) -> str:
    """Look up an account by ID."""
    return f"Account {account_id}: active"

agent = Agent(
    instructions="Help users understand their accounts.",
    tools=[
        lookup_account,
        uc_function_tool("main.tools.get_balance"),
    ],
)
```

See [../tools/custom-tools.md](../tools/custom-tools.md) for governed HTTP
connections, [`openapi_tool`](../tools/custom-tools.md#openapi_tool--openapi-spec--many-tools),
and MCP tools. Prefer `openapi_tool` when the external service publishes an
OpenAPI document; it generates one accurately described tool per operation.

---

## Troubleshooting

`apx-agent doctor` is the first stop when something isn't working:

```bash
uv run apx-agent doctor            # full check including a live workspace round-trip
uv run apx-agent doctor --offline  # skip the network check (CI / offline)
uv run apx-agent doctor --json     # machine-readable output
```

**Auth errors** (`Could not resolve Databricks authentication`) — re-run `databricks auth login --profile <name>` and confirm with `databricks current-user me --profile <name>`, then restart `apx-agent agents run`.

**Warehouse stopped** — open the Probe tab at `/_apx/probe/checks`. It shows warehouse status and a link to start it.

**`apx-agent agents deploy` fails with Apps error** — confirm Apps is enabled under **Workspace Settings → Apps**.

For deploy failures, see [../deploy/troubleshooting.md](../deploy/troubleshooting.md).

---

## What's next

| Goal | Doc |
|---|---|
| Agent types, constructor params, `run()` / `stream()` | [../agents/llm-agent.md](../agents/llm-agent.md) |
| Join two source systems | [../agents/coworker.md](../agents/coworker.md) |
| Build a multi-step pipeline | [../agents/composition.md](../agents/composition.md) |
| Add multi-turn memory | [../running/sessions-and-memory.md](../running/sessions-and-memory.md) |
| Write and publish UC function tools | [../tools/overview.md](../tools/overview.md) |
| Guardrails and callbacks | [../safety/callbacks.md](../safety/callbacks.md) |
| Full CLI reference | [cli.md](cli.md) |
| Coming from ADK or OpenAI Agents SDK | [migration.md](migration.md) |
