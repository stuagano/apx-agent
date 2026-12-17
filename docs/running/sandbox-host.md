# Run an agent in a Databricks Sandbox (single-owner)

`apx sandbox up` puts an agent project into a
[Databricks Sandbox](https://docs.databricks.com/aws/en/compute/serverless/sandbox)
with one command: it creates (or reuses) a sandbox, installs `apx-agent` with
`uv`, starts the same packaged durable server an Apps deployment runs, and
tells you how to reach it from your own machine through the sandbox's
owner-only port forwarding. `status`, `restart`, `forward` and `down` complete
the lifecycle.

Use it for a personal agent, a dev loop, or a CI/eval harness that should run
the real agent loop in an isolated serverless environment without an Apps
deployment.

A sandbox is a **host**, not a new serving contract: the launcher stages your
project and runs the packaged `durable_agent_server` entrypoint inside it. The
wire format, invocation API and `/readyz` are the same ones the runtime targets
page documents.

## When not to use it

- **Multi-user serving.** A sandbox runs as one fixed identity — the user who
  created it — and only that owner can forward ports to it. There is no
  per-request on-behalf-of credential. Multi-user serving is out of scope for
  this target; deploy to Databricks Apps instead.
- **Running past 24 hours.** A sandbox is capped at 24 hours per start, and
  commands inside it are killed at the cap. `apx sandbox status` warns as the
  cap approaches and `apx sandbox restart` moves the agent to a fresh sandbox,
  but for always-on serving use Apps.
- **One sandbox per user orchestration.** apx does not manage a pool of
  sandboxes across users.

## Prerequisites

- A Databricks workspace with Sandbox enabled (Beta).
- `databricks-sdk>=0.166` on the machine running the launcher (the SDK's
  `forward` and `upload_file` sandbox methods were added in 0.166). The
  launcher checks and tells you if the installed SDK is too old.
- An agent project that declares (or defaults to)
  `target = "durable_agent_server"` with an `agent.py` and `pyproject.toml` —
  what `apx agents scaffold` produces.
- The sandbox runs as **your** identity via its provisioned credential, so no
  token is copied anywhere; tools inside the sandbox act as you.

## Quickstart

```sh
cd my-agent
apx sandbox up                 # create or reuse, install, start, wait for ready
apx sandbox forward            # owner-only tunnel to 127.0.0.1, Ctrl-C to stop
curl http://127.0.0.1:<port>/readyz
apx sandbox status             # state, age against the 24h cap, readiness
apx sandbox restart            # relaunch in place, or move to a fresh sandbox
apx sandbox down               # delete the sandbox and local state
```

`up` prints the exact `forward` command and `forward` prints the local URL it
opened. The server binds `0.0.0.0` inside the sandbox on a port in the
documented forwarding range (10000–65535, excluding the reserved 10101, 18767
and 19090; default 14800, change with `--port`). Inbound traffic to a sandbox
is otherwise closed: the loopback tunnel is the only way in, and only the
sandbox owner can open it.

## Config and secrets

Non-secret config travels as staged project files (`agent.py`, `pyproject.toml`
and the standard source list, uploaded per file) or as start-command
environment variables:

```sh
apx sandbox up --env LOG_LEVEL=DEBUG --env OPENAI_API_KEY
```

`--env KEY=VALUE` sets a value explicitly; bare `--env KEY` passes your local
environment's value through. Either way the value reaches the sandbox **only**
as the server process's environment — it is never written into the repo, the
staged project, or the local state file. `.env` files inside staged directories
are skipped by name, and anything outside the staging allowlist (including a
top-level `.env`) is never uploaded. Databricks auth inside the sandbox is the
sandbox's own provisioned credential (your identity), so no Databricks token is
ever staged.

## Traces

apx emits spans and does not choose a destination, so the launcher configures
one for the server process:

```sh
# Standard experiment:
apx sandbox up --experiment /Users/user@example.com/apx-sandbox

# Unity Catalog trace destination (bound to the experiment at creation):
apx sandbox up --experiment /Users/user@example.com/apx-sandbox \
  --trace-uc catalog.schema.table_prefix --warehouse-id <warehouse-id>
```

The experiment bind (including the UC location) happens from your machine —
the sandbox's identity is yours, so one bind covers both. The server gets only
`MLFLOW_TRACKING_URI=databricks`, `MLFLOW_EXPERIMENT_NAME` and, for UC,
`MLFLOW_TRACING_SQL_WAREHOUSE_ID`. UC trace storage requires
`mlflow[databricks]>=3.14` (installed by the launcher) and `CAN USE` on the
warehouse; see
[Store OpenTelemetry traces in Unity Catalog](https://docs.databricks.com/aws/en/mlflow3/genai/tracing/trace-unity-catalog).
With no `--experiment`, the server uses the default experiment behavior
(your identity's default destination) and `status` shows no experiment.

## Lifecycle within the 24-hour cap

- `up` refuses to reuse a sandbox that is within 2 hours of the cap and points
  you at `restart`.
- `restart` re-launches the server in the same sandbox while it is younger
  than that; past it (or when the sandbox is gone) it deletes the old one —
  the local state file proves the launcher created it — and creates, installs
  and starts a fresh one.
- `status` shows the sandbox's age and remaining time before the cap, and
  warns in the last 2 hours.
- `--inactivity-timeout MINUTES` sets the idle auto-stop on a newly created
  sandbox. A stopped sandbox is started again by `up`.
- Persistent home storage is **not** requested; the project and venv are
  rebuilt by `up`/`restart`. Nothing valuable should live only in the sandbox.

`restart`, `down` and the teardown guard all key off a small local state file
under `~/.apx-agent/sandboxes/` (one per project directory). `down` stops the
server, deletes exactly the recorded sandbox, and removes the state file. It
refuses to delete a sandbox the state file does not record as
launcher-created, and it never touches any other sandbox.

## Registry recording

Sandbox-hosted agents are recorded in the workspace
[agent registry](agent-registry.md) so orchestrators can discover them and
cleanup can spot leftovers:

- `up` upserts a row with `runtime_target='sandbox'`, `stage='preview'`, the
  sandbox name, the installed apx version, the calling principal as `owner`,
  and `expires_at` set 24h out (the sandbox cap — the row outlives its host
  only briefly when `down` never runs). Re-running `up` extends the TTL and
  re-activates a retired row.
- `down` marks the row `retired`.
- `status` refreshes `last_seen` on the row while the sandbox is running.
- Readers treat a row past `expires_at` as `retired`, so an expired preview
  stops being routed to even before anything sweeps it.

The registry is advisory: a failed write prints a warning and never breaks the
sandbox lifecycle. Pass `--strict-registry` to make a write failure fail the
command, or `--no-registry` to skip the write entirely (both flags exist on
`up`, `status` and `down`). The registry table resolves the same way deploys
resolve it: `registry_table` in `[tool.apx.deploy]`, else the workspace
default catalog.

## Command reference

| Command | What it does |
|---|---|
| `apx sandbox up [PROJECT]` | Create or reuse the sandbox, stage the project, `uv pip install apx-agent==<local release>` plus the project, start the server, wait for `/readyz`, upsert the registry preview row. Options: `--port`, `--env`, `--experiment`, `--trace-uc`, `--warehouse-id`, `--inactivity-timeout`, `--apx-version`, `--profile`, `--no-registry`, `--strict-registry`. |
| `apx sandbox status [PROJECT]` | Sandbox state, age vs the 24h cap, server readiness, trace destination. Refreshes `last_seen` in the registry while the sandbox runs (`--no-registry`, `--strict-registry`). |
| `apx sandbox restart [PROJECT]` | Relaunch in place, or replace a sandbox approaching the cap (same options as `up`). |
| `apx sandbox forward [PROJECT]` | Owner-only tunnel `127.0.0.1:<port>` → sandbox port (`--local-port` to pin it). Blocks until Ctrl-C. |
| `apx sandbox down [PROJECT]` | Delete the launcher-created sandbox and local state, and mark the registry row `retired` (`--no-registry`, `--strict-registry`). Never deletes anything else. |

## Limits (from the public docs)

- Single fixed identity: the sandbox runs as its creating user; there is no
  per-request user. apx tools that take a user client act as the sandbox owner.
- Owner-only ingress: port forwarding is available only to the sandbox owner,
  carries HTTP/1.1 and WebSocket, and closes WebSockets after at most 1 hour.
- One machine (no replicas), 500 active sandboxes per user, 24h cap per start.
- A declared managed session runs on the in-process dev store (the same
  semantics as `agentbricks dev`); durable session state is an Apps
  deployment's job.
- Egress follows the workspace serverless egress control where enabled.

See the
[usage guide](https://docs.databricks.com/aws/en/compute/serverless/sandbox-usage-guide)
for the platform contract, and
[`docs/design/sandbox-agent-host.md`](../design/sandbox-agent-host.md) for the
spike findings (#1408) this launcher builds on (#1418).
