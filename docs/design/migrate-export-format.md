# Migrate export format

`apx-agent migrate export-supervisor` (#1514, part of the migration epic
#1513) captures a Supervisor Agent definition as one normalized JSON file.
Later steps (`migrate plan` and beyond) consume the file offline, so the
format is stable and versioned: read `format_version` before anything else.

The command is read-only — every request it makes is a GET — so exporting a
production agent is always safe.

## Invocation

```bash
apx-agent migrate export-supervisor <supervisor-agent-id> \
    --profile <profile> [--output supervisor-<id>.export.json]
```

The id may be the bare id, the `supervisor-agents/{id}` resource name, or a
workspace URL that contains it. `--profile` selects the Databricks CLI
profile; `--output` is the file path (the default is
`supervisor-{id}.export.json` in the current directory).

## Format version 1

One JSON object with stable top-level keys:

| Key | Contents |
| --- | --- |
| `format_version` | Schema version of the export (`1`). |
| `export_kind` | Always `"supervisor_agent"`. |
| `exported_at` | UTC timestamp of the export. |
| `source` | The Supervisor Agent object as the API returned it, lossless — display name, description, instructions, serving endpoint, creator, timestamps — with `supervisor_agent_id` guaranteed to be the exported id. |
| `tools[]` | One entry per tool: `{tool_id, name, tool_type, description, spec}`. `spec` is the API's type-specific object for the tool, preserved verbatim, including fields the typed SDK models do not carry (volume types, serving-endpoint tasks, and anything the API adds later). |
| `examples[]` | The supervisor's routing examples, verbatim: `question` plus `guidelines`. |
| `knowledge_assistant_sources` | For every `knowledge_assistant` tool, keyed by the Knowledge Assistant id: `{"sources": [...]}` with each knowledge source as the API returned it (`source_type` `files` / `index` / `file_table` plus its spec). A source list the caller cannot read is recorded as `{"error": "..."}` instead of being dropped, so the export states what it could not see. |

### Example (synthetic values)

```json
{
  "format_version": 1,
  "export_kind": "supervisor_agent",
  "exported_at": "2026-01-01T00:00:00+00:00",
  "source": {
    "supervisor_agent_id": "<supervisor-agent-id>",
    "display_name": "Support supervisor",
    "instructions": "Route billing questions to the billing agent."
  },
  "tools": [
    {
      "tool_id": "<tool-id>",
      "name": "supervisor-agents/<supervisor-agent-id>/tools/<tool-id>",
      "tool_type": "volume",
      "description": "Read release notes.",
      "spec": {"volume": {"name": "main.volumes.docs", "volume_type": "MANAGED"}}
    }
  ],
  "examples": [
    {
      "question": "Where is my refund?",
      "guidelines": ["Check the order first."]
    }
  ],
  "knowledge_assistant_sources": {
    "<ka-id>": {
      "sources": [
        {"id": "<source-id>", "source_type": "files", "files": {"workspace_dir": "/synthetic/docs"}}
      ]
    }
  }
}
```

## Versioning rules

- New fields may be added at any level; consumers must ignore unknown keys.
- A change that breaks an existing key's meaning bumps `format_version`.
- The Knowledge Assistant export (#1515) reuses `format_version` and
  `export_kind` with its own kind value, so `migrate plan` can dispatch on
  one pair of fields.
