# Composition registry example

A two-agent support-ticket app built entirely from a JSON declaration — no
Python agent classes. `registry.json` names the agents and composes them by
id; the prompts live in `prompts/`; `app.py` only loads the registry and
serves the built composition.

- `classify` — an agent entry with an inline `output` contract (the ticket's
  category, urgency and summary, published to the `triage` state slot).
- `draft` — an agent entry whose `input` contract reads the same `triage`
  slot. The construction-time contract check (#1451) proves at build time
  that `classify`'s output satisfies `draft`'s input.
- `pipeline` — a `{"sequence": ["classify", "draft"]}` entry, built as a
  `SequentialAgent`.
- `support_team` — a handoff entry over the same two leaves, declaring
  `max_handoffs` and a `description`, built as a `HandoffAgent` with options.

Adding an agent is a new registry entry and a new prompt file: add
`"escalate"` under `agents` with a `prompt_file`, then list it in `pipeline`
or in `support_team`'s members. No Python changes.

## Run it

```bash
cd python/examples/composition-registry
DATABRICKS_APP_PORT=8000 uvicorn app:app
```

The format reference is `docs/agents/composition.md#declarative-composition-registry`;
the JSON Schema artifact is
`python/src/apx_agent/schemas/composition_registry_v1.schema.json`.
