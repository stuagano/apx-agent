# Tool Registry source of truth: Unity Catalog objects via Unity Gateway

Issue #1430. The Tool Registry — the set of tools an apx-agent may call and
everything known about them — is anchored on Unity Catalog objects governed
through Unity Gateway, not on a parallel Delta table. `agent_tools`
(`<catalog>.apx.agent_tools` by default) is a legacy mirror of that registry:
its existing rows stay readable, but new standalone writes to it are
deprecated and frozen behind a deprecation warning.

## The registry: three governed object kinds

A tool is a Unity Catalog object reached through Unity Gateway. The supported
kinds, and the apx surfaces that bind and observe them:

| Kind | Object | Bind in an agent | Governed by |
| --- | --- | --- | --- |
| `function` | UC function (created by `apx-agent uc publish` or external DDL) | `uc_function_tool`, `uc_function_toolkit`, `uc_tool` | `EXECUTE` on the function |
| `mcp_service` | UC MCP service — built-in `system.ai.*` or a custom three-part `catalog.schema.service` | `gateway_mcp`, `uc_tool` | service grants in UC |
| `genie_space` | Genie space | `genie_tool`, `genie_query_tool`, `genie_agent_tool` | space permissions |

Grants, tags, comments and descriptions live on the UC object — one place,
where they are enforced. `apx-agent tools list` (#1431) is the read-only
discovery surface across all three kinds, reporting each object's name,
description, tags and the caller's effective grants; UC function tags (#1484)
carry tool metadata read straight from UC rather than from a mirror.

## How `agent_tools` relates to it

`agent_tools` is a Delta table that mirrors tools as rows (`tool_id`,
`agent_id`, `name`, `description`, `input_schema`, `uc_function_name`,
`tool_type`, `sub_agent_url`, `updated_at`). It has held two kinds of rows:

- **Standalone rows** (`agent_id IS NULL`) — written by
  `publish_standalone_tools_to_registry` (the `apx-agent uc publish`
  registry step), one per published UC function, so tools are discoverable
  org-wide without being tied to a deployment.
- **Agent-attached rows** (`agent_id` set) — written by
  `publish_tools_to_registry` at deploy/advertise time as the agent's tool
  manifest, including non-UC tool types (`genie`, `mcp`, `http`, `python`).

A standalone row with a `uc_function_name` mirrors a UC function: the UC
object is authoritative and the row is a copy of metadata UC already governs.
The copy drifts — a retitled comment or a changed tag in UC does not update
the row, and grants exist only in UC. That duplication is what this change
stops.

## The freeze (#1430)

- `publish_standalone_tools_to_registry` still writes this release, but emits
  a `DeprecationWarning` naming the Unity Catalog replacement, and
  `apx-agent uc publish` prints the same notice on its registry step.
- `APX_ALLOW_STANDALONE_TOOLS_REGISTRY=1` restores the previous silent
  behavior for one release. The default (warning on) is the documented
  behavior.
- Reads of `agent_tools` are unchanged: the dependents scan
  (`find_registry_dependents`, used by `agents remove`) and any external
  views or dashboards over the table keep working.
- Agent-attached rows written by deploys are the agent's manifest, not
  standalone registry entries, and are not affected by this change.

## Migration — for users who publish standalone tools today

1. Keep publishing UC functions with `apx-agent uc publish` — the UC publish
   itself is not deprecated, only its `agent_tools` write.
2. Treat `agent_tools` as read-only: point dashboards and scripts that list
   tools at `apx-agent tools list` (or the UC `information_schema` /
   `functions` listings it wraps) instead of the table.
3. Bind tools in agents by UC name (`uc_tool("catalog.schema.fn")`,
   `uc_function_toolkit("catalog.schema")`, `gateway_mcp(...)`) rather than by
   registry row.
4. If a pipeline still needs the standalone rows for one release, set
   `APX_ALLOW_STANDALONE_TOOLS_REGISTRY=1` and migrate off them before the
   next release, when the write path is removed.

## Out of scope

- Dropping or deleting the `agent_tools` table (reads must keep working).
- Discovery, binding and validation features — separate issues in this track
  (#1431, the `tools list` discovery surface, has landed).
- The agent-attached rows written at deploy time.
