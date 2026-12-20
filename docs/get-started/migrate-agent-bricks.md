# Migrate a Supervisor Agent or Knowledge Assistant to apx-agent

Coming from Databricks Agent Bricks? The `apx-agent migrate` command group
moves a Supervisor Agent — and the Knowledge Assistants behind it — into a
code-defined apx-agent project: declared in `agent.py` and `agent.toml`,
reviewable in git, deployable with `agents deploy`, and observable like any
other apx agent.

The flow is read-only toward the source until late in the sequence: preflight,
export, plan, apply and check never modify the source agent, and the deploy
itself waits for explicit approval. A migration is also re-runnable — every
step is offline after the export, and a rerun with the same inputs changes
nothing.

For the mechanics of a coding agent driving this flow, use the skill bundled
with apx-agent (`apx_agent/_skills/migrate-agent-bricks/SKILL.md` inside the
installed package); this page is the human-readable map of the same steps.

## The flow at a glance

| Step | Command | Reads / writes | Changes the workspace? |
| --- | --- | --- | --- |
| 1. Preflight | `migrate preflight` | checks auth, access, prerequisites; writes a coding-agent prompt | never |
| 2. Export | `migrate export-supervisor` / `migrate export-ka` | normalized JSON export | never (GET only) |
| 3. Plan | `migrate plan` | `mapping.json`, `mapping.md`, `instructions.md` | never (offline) |
| 4. Build | `agents scaffold` + `migrate apply` | writes the new project only | only the new project |
| 5. Check | `migrate check` | acceptance report | never (offline) |
| 6. Deploy | `agents deploy` | the deployed App | with approval |
| 7. Parity | `migrate parity` | per-case comparison report | never toward the source |
| 8. Cutover / rollback | — | repoint callers | routing change only |

## 1. Preflight

```bash
apx-agent migrate preflight <supervisor-id> [--profile <profile>] [--model <model>]
```

Read-only. Checks Databricks auth, access to the Supervisor Agent and each of
its tools, and the prerequisites of the target workspace: Databricks Apps
enabled, a SQL warehouse available, and the chat model routed through Unity
Gateway (`--model` defaults to `databricks-claude-sonnet-4-6`). Each check
prints its status and, on a failure, how to fix it — for example, ask the
supervisor's owner for CAN_QUERY, or have a workspace admin enable Apps.

When every check passes, the command writes a filled-in coding-agent prompt
(`migrate-preflight-prompt.md` by default) naming the supervisor, its
instructions and its tools, and telling the agent which steps to run next.
Hand that prompt to your coding agent with the bundled skill.

## 2. Export the source definition (read-only)

```bash
apx-agent migrate export-supervisor <supervisor-id> --profile <profile> \
    [-o supervisor-<id>.export.json]
apx-agent migrate export-ka --ka <ka-id> [--output ka.json] [--profile <profile>]
```

Both commands capture a normalized, versioned JSON export (`format_version`
first; see [../design/migrate-export-format.md](../design/migrate-export-format.md)).
`export-supervisor` reads the supervisor record, its tools, its routing
examples and the knowledge sources of any Knowledge Assistant it uses;
`export-ka` captures a standalone Knowledge Assistant (`--ka`) or one attached
to a supervisor (`--supervisor`, with `--tool` when several exist). Every
request is a GET, so exporting a production agent is always safe; a knowledge
source the caller cannot read is recorded in the export as an error rather
than dropped, so the file states what it could not see.

## 3. Plan the tool mapping and resolve blockers

```bash
apx-agent migrate plan <export.json> [--warehouse <warehouse-id>] [--output-dir DIR]
```

Offline: planning makes no API calls and can run anywhere. It maps every
source tool to an apx-agent or Agent Bricks binding, rewrites the
instructions to the new tool ids, and writes three files:

- `mapping.json` — the plan (the contract with `apply` and `check`).
- `mapping.md` — the same plan as a readable review document.
- `instructions.md` — the rewritten instructions, with the generated document
  tools' grounding rules in a `## Document grounding rules` section.

The exit code says whether a human decision is needed: `0` when every tool
mapped, `2` when any tool is a blocker. The artifacts are written either way,
so a reviewer can resolve blockers in `mapping.json` and rerun. Blockers
include external MCP connections (`uc_connection`), Databricks apps, tables
and dashboards, and coarse-grained types with no automatic binding
(`catalog`, `schema`, `skill`); on the Knowledge Assistant side, unreadable
sources, `file_table` sources, managed-volume limits and a missing
`--warehouse` when a Genie Agent is generated over files sources. The plan
format and the per-type target table are documented in
[../design/migrate-plan-format.md](../design/migrate-plan-format.md).

Resolving a blocker is an edit to `mapping.json`: map the tool yourself (set
the target and `new_tool_name`), or delete its row if the migrated agent
should not carry it, then clear the `blockers` list and rerun. A tool you
decide to leave unmapped is accepted explicitly at check time instead (see
step 5).

## 4. Build the apx-agent project

```bash
apx-agent agents scaffold my-agent        # see get-started/quickstart.md
apx-agent migrate apply <mapping.json> --project <project-dir>
```

`apply` is offline and writes only the target project: the rewritten
instructions, the generated Knowledge Assistant document tools and the turn
limit go into `agent.py`'s agent declaration, the platform bindings into
`agent.toml` `[[tools]]` (with `[auth.user] required = true` and the user API
scopes the tools need), and the generated Genie Agent into
`genie-spaces/<name>.json`, ready for
[genie-space push](../deploy/genie-agents-as-code.md). It refuses a plan with
unresolved blockers, validates every anchor before any write (a failed apply
never leaves a half-migrated project), and is idempotent: a rerun with the
same plan changes nothing, and TOML formatting outside the values being set is
preserved.

Some bindings complete on a second pass:

- A `document_tools` Genie Agent has no space until one is created: run
  `apx-agent resources genie-space push genie-spaces/<name>.json`, then fill
  in the plan's `target.genie_agent.space_id` (or let push record the
  deployment in that file) and rerun `apply` to wire the `[[tools]]` binding.
- A nested `sub_agent` target is wired from `target.url` the same way.
- `serving_endpoint` and `volume` targets are reported as pending steps with
  the command or plan field that completes them.

## 5. Check the result

```bash
apx-agent migrate check <project-dir> [--plan mapping.json] [--parity report.json]
```

Offline and read-only. Verifies against the plan: every planned tool is bound
(an `[[tools]]` id in `agent.toml` or a tool definition in `agent.py`), the
instructions use the new tool ids and not the old source names, the user API
scopes are declared in `agent.toml`, and the runtime dependency is
version-pinned. Exits `1` on failure; items that need a human look are `WARN`.

A tool the planner could not map fails the check unless it was explicitly
accepted in `<project>/migrate-accepted.json`:

```json
{"accepted": [{"source_tool_id": "<tool-id>", "reason": "kept on the source only"}]}
```

## 6. Deploy, with approval

```bash
apx-agent agents deploy
```

Deploy is the first step that changes anything in the workspace beyond your
project, so run it when a person has reviewed the plan, the check report and
the pending-step list. For a per-branch preview before the real deploy, use
[preview environments](../deploy/preview-environments.md); deployment
mechanics are covered in [deploy/overview.md](../deploy/overview.md).

## 7. Parity against the source

Build a parity dataset from the export's routing examples plus real questions,
then compare:

```bash
apx-agent migrate parity <dataset> --supervisor <supervisor-id> --current-url <app-url>
```

Each case is an eval record with `inputs.question` (one turn) or
`inputs.turns` (multi-turn, run as one conversation), plus optional
deterministic expectations: `route` (a grouping label), `forbidden`
(substrings that must not appear in the answer) and `expected_tools` (tool
names that must be called). Expectations are checked deterministically — no
LLM judge — so a pass means the target answered without error, said nothing
forbidden, and called every expected tool. The source supervisor answers
through its serving endpoint only; nothing on the source is modified. Each
case gets up to 300 seconds per target.

The report shows a per-route table with pass rate and p50/p95 latency, the
regressed / fixed / both-fail counts, and a per-case diff naming each violated
expectation. `handoff compare --parity --current-url <url>` runs the same
comparison with the full handoff options, including `--current-callable
pkg.module:fn` for in-process iteration before anything is deployed and
`--format json` to save the report — pass that file to
`migrate check --parity` so the acceptance record notes a comparison ran.

## 8. Cut over, or roll back

- Update downstream clients first — the request shape changes (next section).
- Cut over by repointing callers to the migrated app. Keep the source
  supervisor untouched until parity is clean and a soak period is over; the
  source was never modified, so it stays a live fallback the whole time.
- Roll back by repointing callers to the source serving endpoint. No restore
  is needed — cutover is a routing change in both directions.
- After cutover, re-run the parity comparison with the dataset as a
  regression harness; `handoff compare` reads `supervisor_id` from
  `[tool.apx.deploy]` so the source stays pinned in the project.

## Known pitfalls

- **Turn limits.** Genie agent-mode document tools poll (ask → poll →
  query_result), and a multi-tool turn can exceed the default cap of 10
  iterations. `apply` sets `max_iterations = 20` on the migrated agent for
  exactly this reason. If you edit `agent.py` afterwards, keep the cap.

- **App request timeouts.** A deployed agent runs in a Databricks App whose
  gateway cuts off requests that take too long (observed around 60 s). A turn
  that grounds over documents can run longer, so a synchronous caller sees a
  dropped connection even though the invocation completes. Callers should use
  the durable invocation API instead of waiting on the connection:
  `POST /api/invocations` with `"background": true` returns `202` with a
  status URL, and `GET /api/invocations/{id}` returns the result once
  completed. During parity, a case cut off at the gateway shows as a failure
  for the migrated target — check the gateway before blaming the agent.

- **Grounding.** The document tools generated from Knowledge Assistant
  sources carry grounding rules, written into the `## Document grounding
  rules` section of `instructions.md` and applied into `agent.py`. They keep
  answers tied to the source documents; preserve them when you edit the
  instructions by hand.

- **User auth.** `apply` declares `[auth.user] required = true` and the user
  API scopes the wired tools need, so the migrated agent runs its tools with
  per-request user identity (on-behalf-of) rather than a shared system
  identity — see
  [safety/identity-passthrough.md](../safety/identity-passthrough.md). A
  caller who could query the source supervisor may lack one of the tool
  scopes: test with a representative end user, not only an admin.

- **Version pins.** `check` requires the project to pin the Agent Bricks
  runtime it was migrated against (a `databricks-agentbricks` dependency with
  an exact range in `pyproject.toml`). An unpinned dependency drifts when the
  serving image is rebuilt; keep the pin a bounded range, not a floating one.

## The request shape changes for callers

A source Supervisor Agent is invoked at its serving endpoint:

```
POST /serving-endpoints/<endpoint-name>/invocations
{"input": [{"role": "user", "content": "..."}, ...]}
```

The migrated apx-agent app serves two routes (both documented in
[../running/runtime-targets.md](../running/runtime-targets.md)):

- `POST /invocations` — the legacy ChatAgent route. The body is the same
  `{"input": [...]}` shape, so it is the near-drop-in for existing callers;
  the parity comparison drives exactly this route.
- `POST /api/invocations` — the native durable invocation API, recommended
  for new integrations. The body carries a client-generated UUID `id`
  (an idempotency key: repeating the same request reuses the invocation;
  reusing the id for a different request returns `409`), an optional
  top-level `session_id` grouping a conversation, and
  `input.messages`. `"stream": true` returns SSE events, and
  `"background": true` returns `202` with a status URL (see the app request
  timeout pitfall above). Results come back under `output`, and
  `GET /api/invocations/{id}` reports status.

Update downstream clients to one of these two routes before cutover, and
mention the change to anyone who calls the source endpoint directly.

## Standalone Knowledge Assistant → Genie Agent

A Knowledge Assistant that is not behind a Supervisor Agent moves to a Genie
Agent:

```bash
apx-agent migrate ka-to-genie --ka <ka-id> --warehouse <warehouse-id>
apx-agent migrate ka-to-genie --ka <ka-id> --warehouse <warehouse-id> --create
```

Without `--create` the command is a dry run: it reads the Knowledge Assistant,
plans a Genie Agent over the same volume sources (called in Agent mode) or a
Vector Search tool per index source, and reports grounding rules per tool,
managed-volume limits, and any source nothing can be generated for. With
`--create` it creates the Genie Agent — a space already titled the same is
updated, never deleted. `--warehouse` is required when files sources exist.
`--from <export-ka.json>` plans from a saved `migrate export-ka` JSON instead
of reading the workspace. The source Knowledge Assistant is only read, never
modified — `--create` is the one explicit create step in the whole migration.

For a Knowledge Assistant attached to a Supervisor Agent, use the supervisor
flow above: the export carries the knowledge sources, and `plan` maps the
tool to generated document tools (the same Genie Agent over volumes plus
Vector Search tools per index) rather than you running `ka-to-genie` by hand.

## Command reference

| Command | What it does |
| --- | --- |
| `migrate preflight <supervisor>` | Read-only readiness check; writes a coding-agent prompt when all checks pass. |
| `migrate export-supervisor <id>` | Normalized JSON export of a Supervisor Agent (GET only). |
| `migrate export-ka` | Normalized JSON export of a standalone or attached Knowledge Assistant (GET only). |
| `migrate plan <export>` | Offline tool mapping; writes `mapping.json`, `mapping.md`, `instructions.md`; exit 2 on blockers. |
| `migrate apply <mapping.json>` | Writes a reviewed plan into an apx scaffold; offline, idempotent, refuses blockers. |
| `migrate check [project]` | Offline acceptance checks; exit 1 on failure, WARN needs a human. |
| `migrate parity <dataset>` | Read-only comparison of source and migrated agent (alias of `handoff compare --parity`). |
| `migrate ka-to-genie` | Dry run (or `--create`) of the Genie Agent replacing a standalone Knowledge Assistant. |
