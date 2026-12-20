---
name: apx-migrate-agent-bricks
description: Move a Databricks Supervisor Agent (and its Knowledge Assistants) into a code-defined apx-agent project, verified by `apx-agent migrate check` and a parity comparison against the source.
---

# Migrate a Supervisor Agent to an apx-agent project

Use the `apx-agent migrate` command group to turn a Databricks Agent Bricks
Supervisor Agent into an apx-agent project: the tools map to declared
platform bindings, the instructions are rewritten to the new tool ids, and the
result deploys as a Databricks App with per-request user identity.

**Done** = `apx-agent migrate check <project>` exits 0, the parity comparison
against the source Supervisor Agent shows no regressed cases, and the deploy
happened only with explicit human approval.

Run every command from the project's own environment (`uv run apx-agent ...`)
once the scaffold exists; the preflight and export steps can run with the CLI
already on PATH.

Treat the source Supervisor Agent, its tools and its Knowledge Assistants as
read-only at every step: only `migrate ka-to-genie --create` and the deploy
ever write to the workspace, and both wait for an explicit human decision.

## Steps

1. **Preflight.** Run `apx-agent migrate preflight <supervisor-id>`. Fix what
   it reports (access: CAN_QUERY from the supervisor's owner; workspace:
   Apps enabled, a SQL warehouse, the model service `--model` names). Done
   when every check prints ok or warn and the command writes
   `migrate-preflight-prompt.md`.
2. **Export (read-only).** Run `apx-agent migrate export-supervisor
   <supervisor-id> -o supervisor-<id>.export.json`. Every request is a GET.
   Done when the JSON exists, starts with `format_version`, and its
   `tools[]` and `examples[]` are populated; report what the export could not
   read (recorded as errors, never dropped).
3. **Plan (offline).** Run `apx-agent migrate plan supervisor-<id>.export.json
   --warehouse <warehouse-id>`. Done when `mapping.json`, `mapping.md` and
   `instructions.md` exist and the exit code is 0, or the exit code is 2 and
   every blocker in `mapping.json` has been resolved by the human (map the
   tool or delete its row, clear `blockers`, rerun). Edit only target
   coordinates and `new_tool_name` — the format is the contract with `apply`.
4. **Build (offline).** Scaffold the target with `apx-agent agents scaffold
   <name>`, then run `apx-agent migrate apply mapping.json --project <dir>`.
   Done when apply reports no pending steps; for each pending item (push the
   generated Genie Agent with `apx-agent resources genie-space push
   genie-spaces/<name>.json`, then rerun apply; a sub-agent needs its
   `target.url`), run the completing command and rerun. A plan with blockers
   is refused — go back to step 3.
5. **Check (offline).** Run `apx-agent migrate check <project> --plan
   mapping.json`. Done when it exits 0 and every WARN has been reported to
   the human. An unmapped tool that stays out of the migration needs an
   explicit `<project>/migrate-accepted.json` entry (`{"accepted":
   [{"source_tool_id": ..., "reason": ...}]}`), which the human approves.
6. **Deploy — with approval.** Run `apx-agent agents deploy` only after the
   human has approved the reviewed plan, the check report and the pending
   steps. Done when the App is deployed and its URL is reported.
7. **Parity.** Build a dataset from the export's `examples[]` plus real
   questions: each case is an eval record with `inputs.question` or
   `inputs.turns` (multi-turn stays one conversation), optionally `route`,
   `forbidden` substrings and `expected_tools` (checked deterministically, no
   judge). Run `apx-agent migrate parity <dataset> --supervisor <id>
   --current-url <app-url>`; `handoff compare --parity ... --format json`
   saves the report for the record. Done
   when no case is regressed; explain every both-fail and fixed case.
   `handoff compare --parity --current-callable pkg.module:fn` runs the same
   comparison in-process before anything is deployed.
8. **Cutover or rollback.** Give the human the client-migration note first:
   callers move from `POST /serving-endpoints/<endpoint>/invocations` with
   `{"input": [...]}` to the app's `POST /invocations` (same body shape — the
   near-drop-in) or, better, the native `POST /api/invocations` with a
   client-generated `id`, a top-level `session_id` and `input.messages`
   (`"background": true` returns `202` + a status URL — use it, because the
   Apps gateway cuts off long requests). Cutover is repointing those callers
   to the new URL; rollback is repointing them to the source endpoint, which
   is untouched and still serving. Done when the human has confirmed the
   cutover and the source stays live as the fallback.

Report the files written, the final `check` and parity outputs, and the
decisions below.

## Decisions for the human

Surface these; each needs a person, not a default.

- **Deploy approval.** Steps 6 and `ka-to-genie --create` are the only
  workspace writes. Name what will be created and wait for a yes.
- **Blocker resolutions.** Each plan blocker (external MCP connections, apps,
  tables, dashboards, `catalog`/`schema`/`skill` types) is a decision: map it
  by hand, drop it from the migration, or accept it unmapped in
  `migrate-accepted.json`.
- **Warehouse and model.** Which SQL warehouse the generated Genie Agent
  queries through (`--warehouse`), and which chat model the migrated agent
  declares (`--model`; preflight defaults to `databricks-claude-sonnet-4-6`).
- **Parity dataset and regressions.** Which cases prove behavioral parity and
  which regressions are acceptable before cutover.
- **Version pin.** The `databricks-agentbricks` range pinned in
  `pyproject.toml` — `check` fails an unpinned dependency; keep it a bounded
  range.

## Pitfalls (check for these before reporting done)

- **Turn limits:** keep `max_iterations = 20` that `apply` wrote — Genie
  agent-mode document tools poll (ask → poll → query_result) and the default
  cap of 10 is too low.
- **App request timeouts:** the Apps gateway cuts off long requests, so
  clients must use `"background": true` and poll `GET /api/invocations/{id}`
  instead of holding the connection open.
- **Grounding:** the `## Document grounding rules` section in the rewritten
  instructions is load-bearing; preserve it when editing `agent.py` by hand.
- **User auth:** the migrated agent runs tools with per-request user identity
  (OBO) and declares `[auth.user] required = true` plus the user API scopes
  the tools need — test with a representative end user, not only an admin.
