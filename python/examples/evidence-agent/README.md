# Evidence Agent

A governed analytics assistant that **shows its work or declines**: every answer is a typed contract — takeaways, findings, figures, sources, the executed SQL, and caveats — or a typed refusal. Built on **`LlmAgent(output_schema=...)` + `output_guardrails`**, with a parse-based SQL guard. Inspired by the [Player Insights Agent](https://github.com/smathews13/player-insights-agent)'s answer contract, recreated on apx-agent primitives.

## What it does

A chat agent answers questions about a synthetic players dataset (two tables: `players`, `game_stats`). It queries with `sql_tool` — and optionally `genie_tool` when a Genie space is configured — running everything as the calling user (OBO), so Unity Catalog grants decide what the answer may read. The final answer must satisfy the declared `Synthesis` schema: `answered` payloads carry findings that cite declared sources plus the exact SQL that produced them; `refused` payloads carry a typed refusal (`no_evidence`, `unsupported_claim`, `sql_refused`, `upstream_error`); `clarify` asks a question. Two guardrails back the contract:

- **`before_tool`** (`make_sql_guard` in `evidence.py`): sqlglot-parsed SQL policy — exactly one read-only `SELECT`/`UNION` over the fully-qualified declared relations, or a `PermissionError` the model can read and adapt to.
- **`output_guardrails`** (`evidence_gate`): the backstop. An `answered` payload without findings, without executed SQL, or citing an undeclared source is vetoed and never published. Graceful refusals come from the model choosing `status="refused"` itself; the gate exists for the day it doesn't.

```
question ──▶ LlmAgent ──before_tool──▶ sql_tool (OBO) ──▶ UC tables
                │                        │
                │                  genie_tool (optional)
                ▼
     output_schema=Synthesis  ──▶  evidence_gate (output_guardrails)
                │                        │
        answered w/ evidence        veto: unsupported answer
        or typed refusal            never ships
```

## Prerequisites

- Databricks workspace with a configured CLI profile (`databricks auth login`)
- A running SQL warehouse
- Permission to create a schema and two tables — or an admin to run `fixtures/setup.sql` for you
- Optional: a curated Genie space over the same tables
- Python 3.11+ and [uv](https://docs.astral.sh/uv/)

## Part 1: Workspace setup (one-time)

### Step 1: Create the schema and sample data

```bash
CATALOG=main SCHEMA=evidence_demo PROFILE=your-profile WAREHOUSE=your-warehouse-id \
  bash fixtures/run_setup.sh
```

This creates `main.evidence_demo.players` (6 synthetic players) and `main.evidence_demo.game_stats` (12 synthetic game rows). Grant `SELECT` on both tables to whoever may ask questions — the agent runs every query as the calling user.

### Step 2: Note your warehouse ID (and optional Genie space)

- Warehouse: **SQL Warehouses → your warehouse → ID**.
- Genie (optional): create a space over the two tables and copy the space ID from its URL. With no space configured the agent is SQL-only.

## Part 2: Local development

### Step 1: Install

```bash
uv sync
```

### Step 2: Run the tests

```bash
uv run pytest
```

The tests are offline: they exercise the contract, the evidence gate, and the SQL guard directly — no workspace needed.

### Step 3: Run locally

```bash
cp .env.example .env   # fill in your values
uv run uvicorn app:app --reload
```

## Part 3: Deploy to Databricks Apps

### Step 1: Review `databricks.yml`

Set the `evidence_warehouse_id` variable (and `evidence_genie_space_id` if you use Genie).

### Step 2: Deploy

```bash
apx-agent deploy --target apps
```

### Step 3: Verify

Open the App and ask: "Who leads the league in points per game?" An answer arrives with findings, the executed SQL, and caveats. Then ask something the tables can't support ("What's the weather at the arena?") — the answer comes back as a typed refusal, not prose.

## Configuration

| Variable | Default | What it controls |
|----------|---------|------------------|
| `EVIDENCE_WAREHOUSE_ID` | placeholder | SQL warehouse every query runs on (pinned) |
| `EVIDENCE_GENIE_SPACE_ID` | empty | Genie space ID; empty means SQL-only |
| `EVIDENCE_CATALOG` | `main` | UC catalog holding the fixture schema |
| `EVIDENCE_SCHEMA` | `evidence_demo` | UC schema with `players` and `game_stats` |

## Tools

- `run_sql` — read-only SELECT over the declared relations; the `before_tool` guard refuses writes, commands, multi-statements, and undeclared tables before execution.
- `ask_genie` — present only when `EVIDENCE_GENIE_SPACE_ID` is set; answers from the curated space count as sources of `kind="genie"`.

## Project structure

```
evidence-agent/
├── agent.py           # Agent declaration: tools, instructions, contract, guardrails
├── evidence.py        # Synthesis schema, refusal taxonomy, evidence_gate, make_sql_guard
├── app.py             # Local + Apps entrypoint (create_app)
├── databricks.yml     # Bundle config
├── fixtures/          # setup.sql + run_setup.sh (synthetic players dataset)
└── tests/             # Offline contract and gate tests
```

## Troubleshooting

- **"sql_refused: ... is not a declared relation"** — the guard only accepts fully-qualified names under `EVIDENCE_CATALOG.EVIDENCE_SCHEMA`; check the table name and your env.
- **Every answer is a validation error** — the model is answering `answered` without citing sources, and the gate is vetoing. Check the instructions made it into the prompt, or lower the model temperature.
