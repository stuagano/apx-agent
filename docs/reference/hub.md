# Hub + publish

## Hub

A lightweight registry for Apps-deployed agents. Agents self-register on startup. Provides a browseable index and powers cross-agent discovery in Apps deployments.

```python
# python/agent.py
agent = Agent(
    name="data_triage_agent",
    description="Investigate missing data",
    model="databricks-claude-sonnet-4-6",
    registry="$AGENT_HUB_URL",
)
```

A worked example lives at [`python/examples/agent-hub/`](../../python/examples/agent-hub/).

## Publish — register as a Supervisor sub-agent

`publish_to_supervisor` registers a deployed Databricks App as a sub-agent on an existing Mosaic AI Supervisor Agent. The supervisor's LLM routes among declared sub-agents — yours sits alongside Knowledge Assistants, Genie spaces, and other agents in the supervisor's tool list.

```python
from apx_agent import create_supervisor_agent, publish_to_supervisor
from databricks.sdk import WorkspaceClient

ws = WorkspaceClient()

# One-time: create the supervisor (or use the ID of an existing one)
supervisor = create_supervisor_agent(
    display_name="Data Ops Supervisor",
    description="Routes data-team queries to specialists.",
    instructions="Pick the right specialist for the user's question.",
    ws=ws,
)

# Per agent: register the deployed App as a sub-agent
publish_to_supervisor(
    supervisor_agent_id=supervisor.id,
    app_name="data-triage",
    description="Triages questions about missing data in Databricks tables.",
    ws=ws,
)
```

User identity threads from the supervisor down through your sub-agent — when the supervisor is called from AI Playground, the user's identity flows to the data-triage agent, and the hop runs under that user's Unity Catalog grants rather than a service principal's. No SP secrets are exchanged.

Two caveats, both from [the A2A trust model](../design/a2a-trust-model.md): an app-to-app `CAN_USE` grant may still be required as *infrastructure reachability* (one app's SP opening a connection to its peer) even though it is not the access-control boundary, and long-running or disconnected work can exceed the lifetime of a forwarded user token — see that document for which patterns stay inside per-hop OBO.

`extra_tool_kwargs={...}` is the escape hatch for additional `Tool` fields if the preview SDK surface evolves before this helper is updated.

The Supervisor SDK (`databricks.sdk.service.supervisoragents`) is preview and may not be in older SDK versions. The helper raises a friendly `ImportError` pointing at the upgrade path when it's missing.

## Publish a Genie space as a supervisor tool

`publish_genie_space_to_supervisor` is the sibling for Genie spaces: it registers one space as a `genie_space` tool, so the supervisor routes matching questions straight to the space with no agent in between. The `apx-agent handoff plan | generate | compare` loop builds a whole supervisor from the Genie spaces an agent declares and measures it against the current agent on the same evals — see [Hand off to a Databricks supervisor](../multi-agent/handoff.md).

```python
from apx_agent import publish_genie_space_to_supervisor

publish_genie_space_to_supervisor(
    supervisor_agent_id=supervisor.id,
    space_id="<genie-space-id>",
    description="Answers questions about sales orders and revenue.",
    tool_id="genie_sales",  # stable slug — re-runs stay idempotent
)
```

## Migrate a Supervisor Agent to apx-agent

The other direction — moving a deprecated Agent Bricks Supervisor Agent into
an apx-agent project — starts with a read-only readiness check:

```bash
apx-agent migrate preflight <supervisor-id>
```

It checks auth, access to the supervisor and each of its tools, and the Apps,
SQL warehouse and model-service prerequisites, printing a status and a fix for
each check. Only when every check passes does it write a filled-in
coding-agent prompt for the rest of the migration. The preflight only ever
reads, so pointing it at a production supervisor is safe.
