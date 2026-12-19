# Agent registry table

The agent registry is a workspace-wide Unity Catalog Delta table
(`<catalog>.apx.agent_registry` by default; override with `registry_table` in
`[tool.apx.deploy]`). Every deploy and `apx-agent agents advertise` upserts one
row per agent, keyed on `agent_id` (name + workspace host). It is the routing
ledger orchestrators read to decide where an agent runs, which stage it is in,
who owns it and when it expires.

## Columns

Base columns (present since the first schema):

| Column | Type | Meaning |
| --- | --- | --- |
| `agent_id` | STRING | Stable key: slug of name + workspace host |
| `name` | STRING | Serving endpoint / app name |
| `display_name` | STRING | Human-readable label |
| `description` | STRING | What the agent does (routing description) |
| `endpoint_url` | STRING | Full URL of the deployed agent |
| `endpoint_type` | STRING | Legacy deployment type: `apps` or `model-serving` |
| `workspace_host` | STRING | Workspace the agent was published from |
| `supervisor_agent_id` | STRING | Supervisor Agent ID, when registered |
| `published_by` | STRING | Principal that last published the row |
| `published_at` | DOUBLE | Epoch seconds of first publish |
| `updated_at` | DOUBLE | Epoch seconds of last publish |

Routing-ledger columns (#1436, all nullable):

| Column | Type | Meaning |
| --- | --- | --- |
| `runtime_target` | STRING | Where the agent runs: `app`, `sandbox`, or `model-serving` |
| `stage` | STRING | Lifecycle stage: `preview`, `prod`, or `retired` |
| `owner` | STRING | Principal that owns the registration (first publisher; stable across re-publishes) |
| `run_as` | STRING | Identity the agent runs as |
| `version` | STRING | Deployed agent version |
| `git_sha` | STRING | Commit the deployment was built from |
| `sandbox_name` | STRING | Sandbox name, when `runtime_target` is `sandbox` |
| `expires_at` | DOUBLE | Epoch seconds after which the row expires (short-lived previews); NULL = never |
| `status` | STRING | Last reported runtime status |
| `last_seen` | DOUBLE | Epoch seconds the agent was last seen |
| `card_json` | STRING | A2A agent card, serialized JSON |

`runtime_target` and `stage` are closed vocabularies: writers validate against
`RUNTIME_TARGETS` / `STAGES` in `apx_agent._publish` (`validate_runtime_target`,
`validate_stage`) and reject any other value. The deploy / advertise writer
maps the legacy `endpoint_type` onto `runtime_target` (`apps` → `app`,
`model-serving` → `model-serving`) and records `stage='prod'`. The sandbox
writer (`register_sandbox_preview`, wired into `apx sandbox up|down|status`)
records `runtime_target='sandbox'`, `stage='preview'`, the sandbox name and an
`expires_at` TTL, and retires the row on `apx sandbox down`; see
[sandbox hosting](sandbox-host.md#registry-recording).

## Promotion: the deploy flips preview to prod

The promotion writer (`promote_agent_to_prod`, #1438) records an app deploy as
`runtime_target='app'`, `stage='prod'` with the calling principal as owner and
run-as / version where known. Unlike the publish writer, its MERGE forces
`stage='prod'` on an existing row, and a follow-up statement retires the
caller's same-named `preview` rows — the preview the deploy replaced, e.g. its
sandbox preview — without touching the promoted row or other principals' rows.
`apx-builder`'s `deploy_agent` tool calls it after a successful
`ws.apps.deploy`, passing the deployed app's URL as `endpoint_url` so the
`prod` row is routable by name (#1456); a URL that can't be read is recorded
as NULL and never erases a URL an earlier deploy recorded. A registry failure
is reported in the tool result without hiding the deploy, and a failed deploy
writes no `prod` row.

Promotion rides the deploy, not `apx preview promote`: that command promotes
Genie space definitions and pinned instructions, and preview apps are never
registered, so there is no agent row for it to flip. `agents deploy` records
prod rows directly through the publish writer.

## Expiry: readers retire expired rows

Short-lived previews carry `expires_at` (epoch seconds; NULL = never). A row
past its `expires_at` is reported by `list_registry_agents` with
`stage='retired'` even when no lifecycle command ran: an expired preview is a
dead host, so readers stop routing to it instead of waiting on a cleanup
sweep. The stored row is not rewritten on read — retiring it in the table is
the lifecycle commands' job (`apx sandbox down`) or, for rows whose host
vanished silently, name-based cleanup (#1439).

## Card storage: `card_json`, not a hash

The A2A card is stored inline as serialized JSON in `card_json`. A hash was
considered and rejected: routing and orchestration need the card's contents
(URL, skills, auth), and a hash would force a second store and a lookup per
read. Cards are small (kilobytes), so inline storage is cheap and keeps the
registry self-contained.

## Migration for existing tables

Tables created before #1436 gain the ledger columns through an idempotent
migration (`migrate_registry_schema` in `apx_agent._publish`), which runs
automatically on every deploy (`provision_registry`) and every
`publish_to_registry` call:

```sql
ALTER TABLE <table> ADD COLUMNS IF NOT EXISTS (runtime_target STRING, ...);
UPDATE <table> SET
  runtime_target = CASE endpoint_type
    WHEN 'apps' THEN 'app' WHEN 'model-serving' THEN 'model-serving'
    ELSE runtime_target END,
  owner = COALESCE(owner, published_by),
  stage = COALESCE(stage, 'prod')
WHERE runtime_target IS NULL OR owner IS NULL OR stage IS NULL;
```

- `ADD COLUMNS IF NOT EXISTS` makes re-runs no-ops.
- The backfill only fills NULLs: `runtime_target` maps from `endpoint_type`
  (existing rows were app or model-serving deploys), `owner` falls back to
  `published_by`, and `stage` defaults to `prod` (all pre-#1436 rows are
  production deployments). Values written by newer writers are preserved.

Readers tolerate both schemas: `list_registry_agents` selects the ledger
columns when present and falls back to the base column set when the table has
not been migrated yet, so existing rows and readers keep working before and
after the migration.
