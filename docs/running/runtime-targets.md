# Build locally and deploy to Databricks Apps

Use Databricks Apps as the default destination for new APX agents. Declare the
agent's tools, instructions, composition and governance, run it locally, then
deploy the application. APX supplies the runtime launcher and compiles the
dependencies and deployment manifests for the selected runtime.

APX connects the agent to the rest of Databricks from one declaration: data,
tools, caller identity, memory, sessions, tracing and deployment. Its compiler
turns those requirements, composition and policies into native bindings and
executable behavior, checking whether the selected runtime can preserve them.
Databricks supplies the runtime, authorization services and managed infrastructure.
Agent Bricks owns native store provisioning, grants and deployment; generated
manifests are compiler output, not another configuration customers must maintain.

If a native Agent Bricks template already expresses the agent you need, use it
directly. APX adds value when declarations replace repeated Databricks integration,
composition or policy wiring, or when you need to move between supported serving contracts. The
compiler currently supports `responses_agent` and `durable_agent_server`;
the compatibility checks below define their limits.

> **Deprecated: `responses_agent`.** `durable_agent_server` is APX's only
> runtime going forward ([ADR 0001](../adr/0001-build-on-agent-bricks.md)).
> `responses_agent` still works unchanged, but compiling or deploying it emits a
> `FutureWarning`, and it will be removed after one release. Move to
> `target = "durable_agent_server"` with a `managed` session.
> The bundled coworker gallery templates use `durable_agent_server` with managed
> memory and session stores (#1141).

## Deploy custom agents through Agent Bricks

**Declare the agent in APX; let Agent Bricks manage its deployment.** APX
compiles your declaration to `DurableAgentServer`, emits the native manifests,
and hands deployment to the Agent Bricks CLI. You do not need to select or
understand an App Space to use this workflow. Infrastructure placement is a
Databricks product responsibility, not another APX runtime target.

`DurableAgentServer`, the invocation API, and the managed Runtime/Session/Memory
stores are the Agent Bricks product surface, documented canonically in
[`databricks/databricks-ai-bridge` › `integrations/agentbricks`](https://github.com/databricks/databricks-ai-bridge/tree/main/integrations/agentbricks)
(README + `cli.md`). This page tracks that contract and adds what APX layers on
top: the declarative agent settings (declared on the agent in `agent.py`), governance wiring, and
behavior observed on live deployments. Where the two could drift, upstream is
the source of truth for the API and stores; APX owns the declaration and policy.

For how the underlying product works — the durable-agent model (worker + Runtime
Store), the `agentbricks` CLI lifecycle, what `deploy` does, the two hosting
tiers (scale-to-zero vs dedicated-instance), and the per-tool identity model —
see **[How the Agent Bricks platform works](../deploy/agentbricks-platform.md)**.
That page is the product-first explainer; this page covers the APX compile
targets and their limits. The rest of this section is APX-specific.

<!-- moved to deploy/agentbricks-platform.md: the durable-agent model, CLI
lifecycle, deploy walkthrough, hosting tiers, and identity model. Keep that page
as the single home for product explanation; add APX-compile specifics here. -->

### Durable target: APX-specific notes

A durable agent is **a worker plus a database** (full explanation in the
platform page linked above): the worker runs your agent code; the managed
Runtime Store holds the record of every job, so the worker can be replaced
without losing work. The APX-specific point is only this: APX decides the
durable target and checks its compatibility (below), declares the stores and
scaling that the platform then provisions, and refuses unsafe combinations
(e.g. a scaled deployment with an in-memory session store) at compile and boot.

One honesty note for operators: deployment `--json-output` reports the real
`hosting.space` and `hosting.compute_size`, but the
`hosting.idle_scale_down_observed` / `hosting.wake_observed` fields stay `null` —
a `/readyz` check proves the app is ready, not that an idle-down and wake
actually happened. For a deployment where the full sleep → wake → crash → replay
cycle *was* observed directly, see "Observed deployed lifecycle" below.
Databricks documents the underlying hosting in
[Serverless Micro Apps](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/governed-agentic-app-building)
and the product interface in the
[Agent Bricks CLI guide](https://docs.databricks.com/aws/en/agents/custom-agents/agent-bricks-cli).

## Start with an Apps project

```sh
uv add apx-agent
uv run apx-agent doctor
uv run apx-agent agents scaffold my-agent --target apps
cd my-agent
uv sync
uv run apx-agent agents run
```

After testing locally, deploy from the generated project directory:

```sh
uv run apx-agent agents deploy --target apps --profile your-selected-profile
```

Replace the profile placeholder with your chosen Databricks profile. Edit the
generated agent declaration as you develop. New Apps scaffolds declare
`durable_agent_server` and use the packaged native launcher. They contain
`agent.py` and `pyproject.toml`, without a generated server package, Bundle,
Lakebase quickstart or Bundle CI pipeline. APX binds a managed Session Store
automatically; declare `session.store_name` only to override its derived name.
Managed memory remains an explicit opt-in. Local execution uses those remote
stores, so deploy once before the first local run if they do not exist yet.

Use the same declaration to inspect and remove a native deployment:

```sh
uv run apx-agent status --profile your-selected-profile --json-output
uv run apx-agent agents logs --profile your-selected-profile
uv run apx-agent destroy --profile your-selected-profile
```

Status includes the live App even when the optional APX deploy-state record is
missing. Logs use the native Databricks Apps command. Teardown uses the native
SDK to check the Runtime Store's App name and service-principal ownership before
deleting it, then deletes the App. It then clears the APX deploy-state record
and removes the per-app state folder under `/Shared/apx-agent` — only while the
folder lists empty once the state file is gone, never the `/Shared/apx-agent`
parent or another App's folder. An Apps API teardown also removes the App's
source-upload folder under `apx_deployments` in the deploying user's home
directory — only that one App's folder; a missing folder is not an error and a
removal failure is a warning, not a teardown failure. Shared Session Stores and
Memory Stores remain.
If ownership cannot be verified or cleanup fails, teardown stops with the App
and APX deploy-state record retained for a retry. An already-deleted Runtime
Store is safe to retry; a store left behind without its App identity requires
manual ownership investigation.

The same cleanup guard applies to `agents delete` and its `--purge` canaries.
Those commands stop before deleting model or registry records if App teardown
fails. Native projects do not need Bundle teardown; the same native teardown
removes an Apps API App deployed into an App Space, and the shared space
itself is left untouched. Bundle-managed App Space projects resolve the
selected Bundle target and clean its Runtime Store before running Bundle
destroy. For a deployment made with an explicit App-name override,
use `agents logs --app NAME` and `agents delete --app NAME --uc-name MODEL` to
select that deployment explicitly.

## Choose the server behavior when needed

Apps is the deployment destination. The server determines how requests execute.
New Apps projects default to `durable_agent_server`. To create a compatibility
project with MLflow AgentServer and Bundle deployment (deprecated), run
`apx-agent agents scaffold my-agent --runtime responses_agent`.

A `durable_agent_server` App with ordinary text agents serves two chat pages: `/` for
users and, with the dev UI, the builder console at `/_apx/agent`, whose Chat tab (with
its Tools and MCP panel) sits beside Discover, Topology, Edit, Eval, Probe and the rest,
in the dark Du Bois theme. The tab frames `/_apx/chat?shell=1`; opening `/_apx/chat` on
its own redirects to `/_apx/agent#chat`. Chat turns go to the
server's own `/api/invocations`. If a project mounts its own UI at `/`, that UI
keeps the root. Set `APX_DEV_UI=0` to drop the dev UI pages, including the console;
`/` still serves.

Reloading either chat page restores the session's earlier turns from the durable
checkpoint (`GET /api/session/history`), when the agent has a session store.

If any agent leaf declares `input_schema` or `output_schema`, the host instead
serves the native workflow chat. It validates declared request JSON and displays
SDK invocation replay and execution evidence. The root page remains available
(unless the project supplies its own). The developer surfaces are enabled locally
and opt-in on Apps with `APX_DEV_UI=1`: the `/_apx/agent` shell, Topology,
Discover and the other read-only pages mount, and the shell's Chat tab is the
native workflow chat. The free-text Eval actions (`/_apx/eval*`)
and the Eval tab stay off, because typed leaves reject plain chat messages; tool
replay (the Tools page's Run) still works. Input discovery and validation
remain available at `/api/input-schema` and `/api/input-validation`, including
for Python-only declarations without discovered project configuration.
When the declared input schema is flat, both chat pages also show a generated
form. A flat schema is an object whose fields are strings, integers, numbers,
booleans or string enums, including date and date-time formats and pydantic's
optional `anyOf [T, null]`. Other string formats get a plain text field. The
form writes the JSON the request box sends, and editing JSON in the box updates
the form. When the JSON holds something the form can't show exactly (an unknown
key, a wrong type, an integer beyond 2^53), the form greys out and the JSON is
sent as typed. The form never rewrites it.

Blank fields are omitted, so a missing required field gets the server's "Field
required" instead of a silent `""`. Number text is sent exactly as typed. An
optional boolean without a default is a blank/true/false choice. Date-time
fields use the browser's `datetime-local` picker, which sends a time without a
zone offset. Validation stays on the server. A schema with nested objects,
arrays or unions keeps the JSON box only.

Declarations that omit `target` mean `durable_agent_server`. A written
`target = "responses_agent"` stays on the compatibility contract. Re-scaffolding
with `--force` preserves the runtime already in the project and refuses a
runtime change.

This is a breaking change for existing projects that omit `target` and declare a
`lakebase` or `inmemory` session. They fail to load with an error that
names the fix: switch to `session.type = "managed"`, or add the deprecated
`target = "responses_agent"` to keep that session backend.
Re-scaffolding with `--force` preserves the existing runtime and refuses a
runtime change. Gallery declarations with an explicit target also retain it
unless `--runtime` is supplied. Unsupported state/runtime combinations fail
validation rather than silently switching runtimes.

The `--ci github|gitlab` Bundle templates require `--runtime responses_agent`.
Native projects omit these defaults; declare managed stores as shown below
when persistence is needed.

The native durable integration supports request-user clients, declared APX
memory and persisted message streaming. Service-identity LlmAgents can opt into
managed-checkpoint recovery. Remote-agent calls (sub-agents and bound remote
leaves) forward the request user's token per hop. Request-user recovery and raw
request/header dependencies remain unsupported. Check the
[compatibility table](#compatibility-checks) before choosing it.

In an agent specification, `target` selects the compiler output.
The CLI's `--target apps` selects the deployment destination. These are separate
choices despite sharing the word "target".

For the durable target, `apx-agent agents deploy --target apps` compiles the
existing operation authorization plan into `agent.toml` in the staged app
source directory. Its native `[auth.user]` declaration requires request-user
authentication for user tools or declared memory and includes their deduplicated
API scopes. Service-only agents keep `required = false`, preserving eligibility
for service-identity recovery. AgentKit reads this manifest at startup.
The staged manifest is generated; change the APX agent/tool declarations to
change it. APX refuses to overwrite an authored manifest there.

Generating the native manifest does not grant the calling user data permissions
or enable request-user recovery.

### Deploy through the Agent Bricks CLI

Native agents deploy through the installed `agentbricks` CLI by default.
Keep using `apx-agent agents deploy --target apps --profile <profile>`. A new
native project is a standard Agent Bricks project, so `agentbricks doctor .`
passes on it as generated (ADR 0001). Scaffolding writes `agent.toml`
(authentication and managed store bindings, yours to edit afterwards) and
`.agentbricks/project.toml`, plus two APX-generated files: `server.py`, which
constructs `DurableAgentServer` and takes its checkpointer from AgentKit, and
`app.yaml`, which runs it. The runtime logic stays in the installed APX package,
so fixes arrive with APX upgrades. Deploy never generates `agent.toml` or
`app.yaml`. It stages the project's copies into `.build/` and resolves
deploy-time environment into the staged `app.yaml`.
APX then invokes `agentbricks deploy` using the same Python environment and
explicit profile. This path does not generate, validate, deploy or run a Bundle.
Agent Bricks owns the runtime store, declared store grants, tracing
experiment, source upload, and rollout. APX retains prerequisite checks, native
readiness verification, and the deployment version record.

An existing `databricks.yml` keeps its compatibility path: APX honors its build
script and resolves its variables with `databricks bundle validate` before
handing native rollout to Agent Bricks. It never silently discards a Bundle's
custom configuration. Bundle-specific canary, hot-swap and destroy commands
remain Bundle workflows; native projects use the deployment product for lifecycle
operations. For native model changes, edit the declaration and redeploy.

Generated deployment names use `agent-bricks-<name>` (30 characters
maximum). Existing unprefixed Apps are never silently renamed: regenerate the
project or explicitly select a prefixed `--app-name`, which targets a different
App. A name the prefix would break, such as an `mcp-` name that Databricks
needs to discover the App as an MCP server, needs `[tool.apx.deploy]
backend = "apps_api"`. That path keeps the declared name and works with or
without an App Space. Existing managed stores must still pass APX's read-access checks. The CLI
binds tracing to `/Users/<deploying-user>/<app-name>-<bundle-target>` unless
`--no-auto-experiment` is selected. CLI-reported store/tracing failures fail APX
deployment even when the CLI exits zero.

Customers do not need to declare `deploy.space` for this path. The installed CLI
does not expose a named-space selector; that alone says nothing about the
platform's internal placement. Existing explicit `deploy.space` declarations
retain their compatibility path so APX does not silently drop a named governance
boundary. ResponsesAgent deployments retain their existing path.

The CLI path rejects unsupported configuration before rollout:
additional Bundle resources, service-resource grants, app-family group grants,
resource-backed environment references, arbitrary target configuration overrides,
and `--no-run`. An explicit instance count must be fixed at 1–5; omit it to leave
compute selection to the product. Declare user scopes on
tools; do not supply SDK-owned runtime-store or tracing environment overrides.
These checks prevent a migration from silently dropping an existing contract.
New native projects also reject Bundle `--var` flags; use the agent declaration
for model and store settings, and `--env KEY=VALUE` for additional runtime
environment values. `--env` values are removed from staged `app.yaml` after the
CLI returns, including on rollout failure. The dev/prod labels select tracing
and deployment records; use a distinct declared agent name for a distinct App.

### Check prerequisites before building the App

Run `apx-agent doctor` in the generated project with the intended workspace
profile selected. For durable agents and managed memory, doctor checks the local
AgentKit APIs, declared image dependencies, and read access to each declared
managed memory store, session store, and App Space. `doctor --offline` marks
workspace availability as unverified. An installed SDK alone does not prove that
the required workspace APIs are available.

Deployment runs the same prerequisite checks before building or provisioning,
then checks the staged image manifest and lock before uploading. Missing or
incompatible AgentKit dependencies fail the gate; an absent lock produces a
warning because the image must resolve its dependencies at build time.

Explicit disabled/unsupported API responses point to workspace preview and
regional availability. Permission errors, missing resources/API routes, and
connectivity errors are reported separately. On the Agent Bricks deployment
path, a missing managed store is a warning: the native CLI creates or reuses the
declared store and configures its grants. A missing API route can return the same
error, so APX keeps availability unverified until native provisioning succeeds.
Permission, authentication, explicit feature-disabled and connectivity errors
still stop deployment. Other deployment paths require existing stores; a named
App Space must also exist. Doctor remains read-only and reports missing stores
as failures for local execution. These checks do not enable previews, create
stores, or change permissions. The Agent Bricks
CLI itself [does not require a workspace enablement setting](https://docs.databricks.com/aws/en/agents/custom-agents/agent-bricks-cli).
Successful resource reads prove access for the checking identity, not runtime
write permissions. Durable Runtime Store provisioning and readiness remain
deployment-time checks.

## Deploy a durable agent

A native agent automatically gets a managed Session Store for conversation
checkpoints. Declare managed memory only when facts must also survive across
conversations. Placement is managed by Agent Bricks:

In a generated native project, keep the agent in `agent.py`:

```python
from apx_agent import LlmAgent

agent = LlmAgent(name="orders", tools=[])
```

Declare its runtime and managed stores on the agent in `agent.py`:

```python
from apx_agent import LlmAgent

agent = LlmAgent(
    name="orders",
    tools=[],
    target="durable_agent_server",
    model="system.ai.claude-sonnet-4-6",
    # Optional long-term memory. Sessions need no declaration.
    memory={"type": "managed"},
)
```

APX derives `apx-orders-sessions` automatically and `apx-orders-memory` when
memory is declared. It resolves these names when loading the configuration, so
doctor, local execution and native deployment use the same bindings.
`apx-agent doctor --offline` shows the resolved names without connecting to a
workspace. Online doctor and deployment prerequisite output also include them.

Set `store_name` explicitly to bind a shared or existing store; an explicit name
always wins. Names are workspace-scoped, so use distinct agent names such as
`orders-dev` and `orders-prod` for separate environments in one workspace. The
existing naming convention lowercases names, replaces non-alphanumeric characters
other than hyphens with hyphens, and truncates to fit the store-name limit. Use
explicit store names if two agent names normalize to the same resource name.

Renaming the agent changes an automatic session binding and any omitted memory
binding; pin the old `store_name` values on the agent to retain existing state, e.g.
`memory={"type": "managed", "store_name": "apx-orders-memory"}` and
`session={"type": "managed", "store_name": "apx-orders-sessions"}`. The resolved
names also appear in the build-time `agent.toml`. APX never migrates or deletes
stores as part of name resolution.

```sh
apx-agent agents deploy --target apps --profile your-selected-profile
# Once the declared stores are provisioned, local execution uses the same stores:
apx-agent agents run
```

YAML agent specifications remain an optional authoring input. They compile to
the same Python project and native deployment artifacts.

Use an APX installation with the `agentbricks` extra for native local execution
or deployment. The resolved Session Store and memory store names need not
already exist when deploying through Agent Bricks. APX compiles their bindings
into `agent.toml`; Agent Bricks creates or reuses the stores, provisions the
Runtime Store and tracing, and reconciles grants. Local execution connects to
those remote stores, so provision them through deployment before the first local
run if they do not exist yet.

### Compatibility: an explicitly named App Space

An existing project may declare a particular governance boundary:

```toml
[tool.apx.deploy]
space = "your-space"
```

This is an advanced placement constraint, not a prerequisite for using Agent
Bricks. APX preserves that explicit requirement through the existing Bundle
deployment path. The space must already exist, with the required
access and tracing configured. APX generates the native `space` field and omits
dedicated-app resources, scopes, scaling and the keepalive job. No manual bundle
cleanup is needed. The route reads inherited policy and refuses to move an
existing app between spaces or widen its grants.

An App Space app has no public internet egress, so preflight refuses, naming
each tool and host, any declared URL the app process would call outside the
workspace: `mcp_tool` / `mcp_toolkit` servers, `remote_agent_tool` and
`sub_agents` URLs, and the spec URL an `openapi_tool` fetches at startup. A
`*.databricksapps.com` URL passes only when `apps.get` resolves it to an App in
this workspace; a peer App in another workspace is public internet from the
space, and the forwarded user token is scoped to this workspace. `http_tool` and
`openapi_tool` calls stay allowed because the app process only calls the
workspace's own Unity Catalog connection proxy; Databricks makes the external
call. Preflight cannot see a plain `@tool` function that
opens its own HTTP client; such a tool deploys and then fails when it reaches
outside the workspace, so route external calls through `http_tool` instead.

Preflight also reads the workspace's partner-powered AI features setting
(`settings.llm_proxy_partner_powered_workspace`) and refuses when it is off; if
the deploying identity cannot read it, deploy warns and continues. It reads the
workspace cloud and region from `metastores.summary()` and refuses GovCloud,
GCP, Azure China, and any region outside the App Space Beta list. A GovCloud,
Azure China, or GCP host fails even when that read errors. An unreadable
commercial workspace warns and continues. `apx-agent doctor` reports the same
region check. The account-level setting and Cross-Geo processing cannot be read
with workspace credentials, so `apx-agent doctor` lists them as manual checks.
Spaces install packages only through Databricks-managed proxies. The space
build has no public egress, so deploy exports a hash-free `requirements.txt`
from the staged lock and starts the app with `python -m <entrypoint>`. The
upload still omits `uv.lock`: a public-PyPI lock makes the space build's
`uv sync --locked` reject the injected workspace index, and `uv run` at process
start resolves `pypi.org` and fails DNS. Preflight refuses staged install
inputs that bypass the proxies, listing each one: VCS (`git+`) or direct-URL
dependencies, `[tool.uv]` indexes or sources on hosts other than public PyPI,
and the same in `requirements.txt`. A wheel shipped inside the source passes. A default `apx-agent agents scaffold`
project outside the framework repo pins apx-agent with
`git+https://github.com/...`. An App Space deploy builds that pin into a wheel
and rewrites the staged manifest, and this check does not refuse that one pin;
any other `git+` dependency still fails
([#1069](https://github.com/stuagano/apx-agent/issues/1069)).

Deployment first applies the bundle, verifies the app's space and LIQUID compute,
then uses the Agent Bricks SDK to create or reuse its managed Runtime Store.
The SDK checks app and service-principal ownership. For generated projects APX
passes the derived connection coordinates as bundle variables, reapplies the
bundle and starts the app. Source configuration stays unchanged. Runtime Store
variables are SDK-owned, not user overrides. Older hand-authored bundles retain
their existing binding behavior and conflict checks.

The managed Runtime Store records native invocations. Native agents also bind a
managed Session Store for conversation checkpoints; `session.store_name`
overrides only its name. Long-term memory is a separate `memory` declaration; neither session binding
adds it or enables recovery; recovery requires an explicit `recovery: true`
declaration and compatible agent. `/readyz` checks Runtime
Store reachability and reports whether the SDK is durable; it does not execute a
model or tool. Local tests cover SDK ownership validation and the deployment
sequence with a fake workspace; they do not prove a new live deployment.

## Migrate from ResponsesAgent to DurableAgentServer

You can keep an APX agent's instructions, compatible tools and supported graph
composition while changing how it is served. This is a serving migration, not
an automatic conversion of an MLflow model artifact or its stored conversations.

### Readiness check

Before migrating, ask whether the project would work on the native runtime:

```sh
uv run apx-agent doctor --durable --offline [--json]
```

It runs the project, not just reads it, inside an isolated, offline context.
It uses a temp working directory, fake workspace clients, a scripted model,
and refuses all outbound network calls. It writes nothing under the project.
It reports five stages in order, and the first failure skips the rest:

1. **Config**: the declaration is valid for `durable_agent_server`, and `agent:agent` imports.
2. **Compile**: no unsatisfied runtime capabilities.
3. **Startup**: the lifespan starts, `/readyz` reports the runtime store, and a mounted `/mcp` goes live.
4. **Request**: a real `POST /api/invocations` succeeds. Sub-agents receive the caller's token from a deployed context, a local verdict inside an App forwards nothing (under `agentbricks dev` they get the developer's profile), and the token is never persisted.
5. **Deploy**: the native deploy preflight accepts `databricks.yml`. This stage is skipped if the project has no bundle.

Two advisories always run:

- **Re-mount**: lists FastAPI surface that the entrypoint adds by hand and that you must re-mount on the durable app.
- **History**: lists non-managed session or memory stores whose existing history will not move.

From the repository root, `make durable-readiness` runs the check over every `python/examples` project and prints a table. The table is a report and always exits 0.

### 1. Start from the agent source and check compatibility

If your ResponsesAgent was produced by APX, reuse the original APX declaration,
before it was compiled into a model. If you wrote a custom ResponsesAgent subclass,
APX cannot import its `predict` implementation as an agent declaration: first
express its instructions, tools and orchestration in APX, and verify equivalent
behavior. Custom preprocessing and postprocessing need explicit treatment too.

Check the [compatibility table](#compatibility-checks) against the behavior your
customers actually use. Keep the existing Responses deployment if it needs
raw request/header dependencies or request-user crash
recovery; the current APX durable target does not implement those capabilities.
UserClient, SQL and Principal dependencies use the SDK's request-user client.
Declared managed memory uses the AgentKit API and the authenticated principal;
legacy UC memory entries require explicit migration. Do not
replace user-scoped access with service credentials to make a migration pass.

For an existing APX `LlmAgent`, inspect the proposed session binding before
constructing a server:

```python
from apx_agent import RuntimeRequirements, inspect_target

# agent is your existing APX declaration, not a compiled ResponsesAgent model.
report = inspect_target(
    agent,
    target="durable_agent_server",
    session_store="orders-sessions",
    requirements=RuntimeRequirements(sessions=True),
)
report.require_compatible()
```

Include every required behavior in `RuntimeRequirements`; for example, add
`streaming=True` if clients require streamed tokens. Declared identity, session
and memory needs are also checked. Pass `config=config` when those declarations
live in an `AgentConfig`. This is an offline compatibility check, not verification
that the named store exists or is accessible. Managed session binding currently
requires `LlmAgent`.

### 2. Generate a separate Apps deployment

Copy your agent specification, retaining the tools, instructions and other
compatible declarations. Give the new deployment a distinct name and set
`target: durable_agent_server`. APX binds a managed Session Store automatically;
declare `session.store_name` only when reusing an existing store.
Install the
`agentbricks` extra in the APX environment used to run and deploy it.

Deploy it with `--target apps` and your selected profile to provision new stores.
With existing stores, you can test locally first. Local execution retains the declared remote session
binding. Keep the original endpoint available during validation; APX refuses
to move an existing app between spaces. For Python-authored agents, use the
[native server API](#python-api-construct-a-native-durable-server) with the
original APX declaration and an explicit service client.

### 3. Update callers for the native invocation contract

The durable target does not accept ResponsesAgent requests unchanged.

| Client concern | Responses path | Native durable path |
|---|---|---|
| Input | Responses `input` items | `/api/invocations` with `id`, top-level `session_id`, and `input.messages` containing user text |
| Conversation continuity | Existing Responses history/session handling | Stable top-level `session_id` with a configured checkpoint store |
| Retry | Existing client behavior | Reuse the same invocation `id` for the same request; use a new ID for a new turn |
| Result | Responses output items or streaming events | Native invocation envelope; handler `status` and serialized LangChain `messages` are inside `output` |
| Streaming | Responses SSE events | Set top-level `stream: true`; consume persisted `agent.message.delta` events containing serialized LangChain message chunks |
| Approval resume | Existing Responses approval handling | New invocation ID, same session, and `input: {"resume": "approve"}` |

Use the [native request example](#python-api-construct-a-native-durable-server)
to update your client. Do not forward Responses content items, tool-result
messages, `custom_inputs` or user tokens into the native input. Check the handler's
`output.status`: an invocation can finish while the agent is paused for approval.

### 4. Establish new sessions and validate before switching traffic

APX does not migrate existing Responses conversation history, checkpoints,
pending approvals or long-term memory into the managed Session Store. This is
a recorded decision, not a gap: the new-session cutover stays
([design/legacy-state-cutover.md](../design/legacy-state-cutover.md), #1352).
The managed session append accepts only new item data with no original
timestamps or ordering control; the durable runtime resumes a conversation
from the latest LangGraph checkpoint, not from session items; there is no
supported checkpoint import; and session keys are derived differently on the
two paths — so copied state would not resume old conversations anyway. An existing
declared APX memory backend can be retained separately; validate that the
authenticated principal IDs match its existing scopes. Plan a
new-session cutover; drain pending approvals and let existing conversations finish
on the original endpoint. Reusing a session ID alone does not transfer state.
Native session keys also include the agent name, so keep that name stable after
cutover. With request-user authentication, the SDK isolates invocation/session
IDs by caller and APX also scopes graph checkpoints by authenticated principal.
App-auth-only agents retain shared app-scoped sessions and approvals.

On the new deployment, verify a real tool call, a second turn in the same session,
same-request retry, and approval pause/resume if used. Verify checkpoint readback
after recreating the server against the same store. Confirm the intended service
identity and access controls. A successful `/readyz` check verifies Runtime Store
reachability, not these agent behaviors or automatic recovery.

Once those checks pass, direct new conversations to the new app. Keep the original
deployment available for rollback; switching back does not transfer conversations
created on the durable deployment. Retire the old endpoint only after its remaining
sessions and consumers have been accounted for.

## agent.toml and platform tools

Agent Bricks settings (framework, server, memory and session store bindings,
`[auth.user]`, tools) live in the project's `agent.toml`. apx reads it with the
SDK's `AgentProject.load`, checks it against the Python agent, and stages it
into `.build/` unchanged. Deploy refuses a durable project without one; an
older project writes it once with `apx-agent agents migrate-agent-toml`, which
writes the file through the SDK and refuses to overwrite an existing one.

Reference the tools `agent.toml` declares with `platform_tools(*ids)`. No ids
means every declared tool; ids select specific ones:

```python
from apx_agent import Agent, platform_tools

triage = Agent(name="triage", tools=[run_sql, *platform_tools()])
pricing = Agent(name="pricing", tools=[quote, *platform_tools("genie-pricing")])
```

`platform_tools()` requires the durable target and an `agent.toml` in the
project root; without either, compile fails with an error (it is not a
`/readyz` degradation). Materialized tools run under apx's per-call guards
(approvals, budget, watchdog, audit) like Python tools.

Identity rules:

- Genie tools are built once and resolve the request user on every call.
- User-auth MCP tools are fetched per request, inside the request.
- App-auth MCP tools are fetched once at startup with the service client.
- A user tool never falls back to the app identity.

Every mismatch between `agent.toml` and the Python agent fails deploy and
`apx-agent doctor`. The agent needs a request user when a tool needs request
context (for example `Dependencies.UserClient`), the plan has app dependencies,
memory is declared, or a referenced `agent.toml` tool has `auth = "user"`. Then
`[auth.user]` must set `required = true` and list every user API scope the
authorization plan derives in `additional_api_scopes`. Otherwise scopes are not
checked: the SDK accepts scopes only when `required = true`.

## Generated projects

Declare `target: durable_agent_server` in your agent specification. New native
projects contain `agent.py` and `pyproject.toml`, plus any declared skills or
custom sources, and the Agent Bricks files above. They depend on
`apx-agent[eval,agentbricks]` and `databricks-agentbricks[langgraph]`. Local
`agents run` and the deployed `server.py` compile the agent through the same
packaged factory (`apx_agent._serve.create_app`). Deployment starts it with
`uv run python server.py`; the runtime declaration selects DurableAgentServer
without `APX_APPS_HOST`.
Project discovery reads that declaration before legacy filename conventions.

Omitting `target` preserves the existing Responses-compatible Apps entrypoint.
Existing Bundle and named App Space projects retain their generated launchers.
The Python compatibility host remains available for ResponsesAgent projects.
The APX TypeScript runtime and generated AppKit host are retired. Move former
AppKit projects to `target = "durable_agent_server"`. APX adds the managed session
binding automatically. Browser clients call `POST /api/invocations` with an invocation UUID, `session_id`,
and `input.messages`; the SDK owns persisted invocation and session handling.
Use the [discovery example](../../python/examples/plg-discovery) for streaming
and the [contract example](../../python/examples/contract-parsing-agent) for
business API routes mounted directly on DurableAgentServer.

A durable `AgentConfig` with no session declaration receives a managed Session
Store named from `AgentConfig.name`. Declare `session.type: managed` with
`session.store_name` only to override that name. The resolved binding is passed
to `compile_agent(config=config, service_ws=ws)` and inspected by
`inspect_target(agent, config=config)`. Local native execution keeps that remote
store binding. At runtime, managed sessions bind the provisioned store and
normalize `auto_create` to false. Store creation belongs to native deployment;
requesting creation during agent execution is rejected.

The older `AGENT_SESSION_STORE` environment variable remains compatible with
hand-authored projects, but cannot disagree with a declared store. Explicit
checkpointers remain available through `compile_agent(..., checkpointer=...)`;
they cannot be combined with a declared managed store. Unsupported target/state
combinations fail validation instead of silently substituting local memory.

## Python API: construct a native durable server

Install `apx-agent[agentbricks]` in the host project's dependencies. The normal
package and `all` extra do not require the optional server SDK.

```python
from databricks.sdk import WorkspaceClient
from apx_agent import LlmAgent, compile_agent

agent = LlmAgent(name="orders", instruction="Help with order questions.")

# Configure this service identity explicitly for your deployment.
service_client = WorkspaceClient(profile="your-selected-profile")
app = compile_agent(
    agent,
    target="durable_agent_server",
    model="system.ai.claude-sonnet-4-6",
    service_ws=service_client,
    session_store="orders-sessions",  # An existing managed Session Store.
)
```

The result is a real `DurableAgentServer` FastAPI application. It registers the
native invocation handler. For example, send this body to `/api/invocations`:

```json
{
  "id": "588dc28c-c0b2-47ea-ac50-e09b99c5ba42",
  "session_id": "order-conversation-123",
  "input": {
    "messages": [{"role": "user", "content": "Check order 123"}]
  }
}
```

The native handler returns `status` and serialized LangChain `messages` inside
the server's `output` envelope. Inputs are user text messages, supplied either
as a list or under `messages`. Responses API content items, tool results,
credentials, `custom_inputs`, and caller-controlled model selection are not
accepted by this target.

The invocation body carries a client-generated UUID `id`, an optional top-level
`session_id` (which groups invocations into one application session and is
distinct from the invocation `id` and from the `X-Routing-Key` sticky-routing
header), the agent `input`, and optional `background` / `stream` flags. The
Agent Bricks endpoint behavior (upstream contract) is:

| Endpoint | Behavior |
|---|---|
| `POST /api/invocations` | Defaults to synchronous: `200` with the result under `output`. `stream: true` returns SSE events. `background: true` returns `202` with a status URL; adding `stream: true` also includes an events URL. |
| `GET /api/invocations/{id}` | Invocation status, and its `output` once completed. |
| `GET /api/invocations/{id}/events?after={cursor}` | Replays events after the given event ID, so a client can reconnect. |

The `id` is also an idempotency key: repeating the same request reuses the
existing invocation while its record is retained; reusing the `id` for a
*different* request returns `409`. APX adds only `GET /readyz` on top of this
contract.

## Run in a Databricks Sandbox (single-owner)

A [Databricks Sandbox](https://docs.databricks.com/aws/en/compute/serverless/sandbox)
can host the durable server for **single-owner** use — a personal agent, a dev
loop, or a CI/eval harness — without an Apps deployment. A sandbox is a *host*,
not a fourth serving contract: `apx sandbox up` stages the project into the
sandbox, installs `apx-agent` with `uv`, and starts the same packaged durable
entrypoint (`apx_agent._serve`) an Apps deployment runs. The invocation API and
`/readyz` above are unchanged.

The host's capabilities differ from Apps, and `apx sandbox` reports them
honestly rather than papering over them:

- **Identity:** the sandbox runs as one fixed identity (the creating user);
  there is no per-request on-behalf-of credential, so the `user_identity`
  capability collapses to "always the owner". Tools that take a user client act
  as the owner every time.
- **Ingress:** closed except the owner's loopback port forward (`apx sandbox
  forward`); multi-user serving is out of scope.
- **Lifetime:** 24h cap per start, one machine, no replicas. `apx sandbox
  status` tracks the cap; `restart` moves to a fresh sandbox near it.

How-to, including config/secrets handling and trace destinations:
[**Run an agent in a Databricks Sandbox**](sandbox-host.md) (#1418).

## Compile to managed Omnigent (spike)

[Omnigent](https://docs.databricks.com/aws/en/omnigent) (Beta) is Databricks'
managed agent meta-harness: server-side sessions, scheduled-task triggers,
session sharing, and managed Sandbox hosts. `target = "omnigent"` declares the
compilation contract; `apx agents deploy --target omnigent` compiles the agent
plus the project's `workflow.py` into an Omnigent **custom-agent bundle** —
a `config.yaml`, a stdio **MCP server** wrapping the runtime shim, the shim,
and a byte-identical copy of the workflow, tarred under `.build/omnigent/`.
Upload/registration on the workspace is a separate step
(`POST /api/2.0/omnigent/v1/agents`, multipart `bundle` part).

Shape constraints verified against managed Omnigent (2026-12-15, fevm-stable):

- **The config must be self-contained.** Uploaded bundles keep only
  `config.yaml` — sibling files are discarded and the session workspace
  starts empty — and server-side Python tool files (`tools/python/*.py`) are
  rejected from untrusted uploads (the runner would import them in-process).
  The tool path is a stdio MCP server: `tools.expense_workflow` spawns
  `uv run python -c <bootstrap>` where the bootstrap carries the shim and
  workflow sources as string literals and `--with` pulls the pip deps
  (`apx-agent` among them) from PyPI. `uv` and PyPI egress are present on
  the managed Sandbox image.
- **No explicit `executor.model`.** A declared model fails every turn with
  `claude_sdk_auth_failed` (403); omitting it uses the managed plane's
  default route, which authenticates.
- **No `os_env.sandbox` by default.** The managed host is already the
  Sandbox; requesting a nested one fails session start with
  `HarnessSandboxPreparationError`. Emit it only for the network-policy
  experiment (`allow_network=False`), where `write_paths` must be relative.
- **`--env KEY=VALUE` pairs are baked into the shim** (config.yaml has no
  env mechanism); use them for `APX_OMNIGENT_WAREHOUSE_ID` and
  `APX_OMNIGENT_TABLE_PREFIX` so the shim's engine is the DeltaEngine rather
  than in-memory.

The split of responsibilities:

| Concern | Owner on this target |
|---|---|
| Session, schedule, sharing, Sandbox host | Managed Omnigent |
| Durable step replay | apx `WorkflowEngine`, run by the bundle's runtime shim (`_runs`/`_steps` Delta tables) |
| Approval gates | apx `PolicyGate` + `ApprovalStore` in the shim; the ASK pause surfaces as an Omnigent elicitation |
| Cheap policy first line (tool allowlist, cost budget) | Omnigent CEL / built-in policies |

Capability losses against `durable_agent_server`, reported by
`inspect_target` and enforced at deploy:

- **Identity**: the session runs as its owner on every hop. Per-hop user OBO
  narrowing is unavailable, so an agent with `sub_agents` fails the deploy
  gate (`user_identity` unsatisfied). The 1-hour owner token inside the
  Sandbox is not refreshed; a run paused longer than that may resume with a
  dead token.
- **Approvals are partial**: the pause/resume works through the shim, but
  approver identity (`Approval.decided_by`) survives only if the elicitation
  response carries it — unverified on managed Omnigent.
- **Policies**: managed Omnigent custom policies are CEL-only. Python
  policies (`PromptPolicy`, fingerprint replay protection, per-hop trust
  checks) cannot be expressed there and stay authoritative in the shim.
- **Memory**: no managed memory binding; durable workflow state lives in the
  engine's Delta tables.

Example: [`python/examples/omnigent-expense-approval`](../../python/examples/omnigent-expense-approval/)
— a 3-step durable workflow (fetch → summarize → gated post) with the
pause/approve/resume replay asserted in `python/tests/test_omnigent_target.py`.

## Compatibility checks

`RuntimeRequirements` describes required behavior. `inspect_target` returns a
`TargetReport` with `capabilities` and `unsatisfied`. `compile_agent` applies the
same checks before constructing the optional host. Existing user/tool identity
and memory/session declarations are included; omitting an explicit requirement
does not erase those declarations.

| Requirement | ResponsesAgent handlers | Native durable target in this release |
|---|---|---|
| `user_identity` | Existing OBO handling | SDK request-user client for UserClient, SQL, Principal and per-hop remote-agent OBO; raw Request/Headers rejected |
| `sessions` | Declared session backend, explicit conversation store or LlmAgent checkpointer | Automatic managed session, or an explicit LlmAgent checkpointer / `session_store` |
| `approvals` | LlmAgent checkpointer | Automatic managed session, or an explicit LlmAgent checkpointer / `session_store`; user-scoped when request-user auth is required |
| `long_term_memory` | Supported with a reachable declared store; managed memory uses AgentKit | Supported with AgentKit managed memory or another declared backend; actor comes from trusted caller identity |
| `recovery` | Not implemented by this factory | Opt-in managed-checkpoint continuation for service-identity LlmAgents; request-user recovery remains unsupported |
| `streaming` | Existing streaming handler | Supported: persisted incremental deltas, or a persisted validated final message when output checks require buffering |

A configured checkpointer does not prove persistence across process restarts.
It can be an in-memory saver or a separately configured synchronous persistent
saver. A report is a compatibility check, not a live storage or deployment probe.
APX emits model message chunks through the SDK's ordered event store. A model
that does not support incremental output may emit a complete message in one
chunk. Event replay does not re-execute tools; it is distinct from crash recovery.

The installed `DurableAgentServer` contract is invoke, read-back, and event replay:
`POST /api/invocations`, `GET /api/invocations/{id}`, and
`GET /api/invocations/{id}/events`. APX adds only `GET /readyz`. There is no cancel,
disconnect, or reconnect route. Closing an SSE client stops that connection; the
SDK keeps the invocation running, and a later events request replays persisted
events from `after`. That is not cancellation and does not roll back a tool that
already ran. APX's `cancellable` tool wrapper and `CancellationRegistry` remain
the legacy in-process kill switch. Native handlers do not register them, so a
governance kill in that process does not stop a native invocation.

Native handlers also do not continue an inbound MLflow trace. The invocation
context passed by the SDK carries `invocation_id`, `session_id`, `attempt`,
`request_auth`, and `emit`. It has no trace headers. AgentKit may open its own
root span when its tracing destination and experiment are both configured.
No serving host continues the inbound trace any more: `/invocations` (#1388)
and A2A (#1391) record a sampled inbound `traceparent` on their own root
trace instead, and `continue_trace_from_headers` remains only in the
deprecated ResponsesAgent host.

Those routes are still live consumers, not leftovers. `create_app` mounts
`POST /invocations` through `chat_agent_for` and `POST /responses` through the
Responses compiler. Responses-target project generation still writes
`create_app(agent=agent, config=config)` into `agent_server/start_server.py`.
The discovery card, health check, and `/mcp` endpoints are mounted beside those
routes. Dev-UI chat and trace browsing remain on this host. Retire any of them
only after each remaining caller has moved to `/api/invocations`.

With a session binding, supply top-level `session_id` for continuity across
invocation IDs. Session IDs inside `input` are rejected: the SDK must see the
session before scheduling execution, so it can serialize turns in that session. The
keys are namespaced by agent name, and by authenticated principal for
request-user execution. App-auth-only sessions remain shared app state. Resume an interrupted approval with the same
top-level session and `{"resume": "approve"}` as input, using a **new invocation
ID** and fresh authentication as the same principal. The underlying SDK records
invocation completion separately from the handler's `interrupted` result.
This fresh continuation is not automatic request-user crash recovery, which
remains unsupported. Local principal-isolation and duplicate-resume coverage is
not deployed replacement proof; see the [blocked apx-ab7 verification record and
operator runbook](../design/durable-approval-continuation.md).

`session_store` creates the SDK's `DatabricksSessionStoreSaver` with the explicit
`service_ws` client. It binds an existing store; it does not provision one or
silently fall back to memory. Do not combine it with `checkpointer`. Store access
errors propagate. Persisted graph checkpoints and automatic runtime recovery are
separate capabilities; enable recovery explicitly for compatible agents below.

UserClient, SQL and Principal dependencies automatically require SDK request-user
authentication. An explicit `RuntimeRequirements(user_identity=True)` or an SDK
manifest requiring user auth also enables it. The SDK owns transient credentials;
APX resolves the principal from the authenticated client's current-user API and
never substitutes the service client. Remote-agent calls resolve the same
request-user token at call time and forward it per hop. Raw Request/Headers
dependencies remain rejected because their full trusted request context is not
wired.

Declare `memory` when long-term recall is required. The native session binding is automatic and separate. APX uses
[workspace-scoped managed memory](https://docs.databricks.com/aws/en/agents/agent-memory/managed-memory)
through the AgentKit SDK. This is separate from the managed Session Store and
works with either ResponsesAgent or the native server targets.

```yaml
memory:
  type: managed
  store_name: orders-memory
```

Install `apx-agent[agentbricks]`, then explicitly provision the store:

```bash
apx-agent memory provision --store orders-memory --profile <profile> \
  --grant-service-principal <app-sp-application-id>
```

`--grant-service-principal` grants WRITE through AgentKit; repeat it for each
agent that shares the store. The command also prints the
`agentbricks memory stores permissions grant` and `list` commands for later
changes. The compiler binds the existing
store with its explicit workspace client; it never creates one during a request.
Local execution uses the same remote store when given that workspace client.

Memory tools derive `actor_id` from trusted caller identity. Native servers
require request-user authentication for these tools. APX checks ownership before
returning, updating or deleting an entry by ID. Actor IDs partition data; access
control is at the store level. Use separate stores for strict security boundaries.
Missing or degraded memory fails native compilation.

Search ranks entries by relevance, combining full-text (BM25) and semantic
matching over each entry's `content` and `description`. It returns at most 100
results and has no search pagination.
Tags, importance and arbitrary metadata are not persisted or filtered by this
backend. List pagination is handled by the SDK.

**Migrating legacy UC memory:** `catalog.schema.name` is rejected with an explicit
migration message. Provision a workspace memory store, export the old entries
with authorized access, and import their contents with a reviewed mapping from
legacy scopes to verified actor IDs. Confirm per-user readback before changing
`store_name`. APX does not automatically move historical data or checkpoints.
Direct Python callers now pass `ws=workspace_client` to `ManagedMemoryStore`
instead of `api=workspace_client.api_client`.

Set top-level `stream: true` on an invocation to consume native SSE. Each
`agent.message.delta` event carries a `message` containing a serialized LangChain
message chunk, including content or tool-call fragments. The SDK persists these
events and assigns replay cursors; use its invocation events endpoint to replay
them. APX waits for event persistence before continuing generation, so write
failures propagate instead of dropping chunks. Complete results still use the
native output envelope. Approval pauses and session token budgets remain enforced.
Output guardrails, output schemas and post-model/agent hooks buffer generation
until validation finishes. Streaming remains supported: a successful turn emits
`agent.message.completed` with the final validated message. Intermediate model
and tool messages are not published on this path. Rejected output emits no
message event. Clients receive a validated final message instead of incremental
tokens, with the same native event persistence and replay mechanism.

### Opt into service-identity recovery

For a service-identity `LlmAgent`, use a managed Session Store and explicitly
enable recovery:

```yaml
name: background-agent
target: durable_agent_server
recovery: true
model: system.ai.claude-sonnet-4-6
```

The equivalent Python requirement is `RuntimeRequirements(recovery=True)` with
`session_store="background-sessions"` or an explicit
`DatabricksSessionStoreSaver`. A durable Runtime Store must also be bound on the
deployed server so the SDK can dispatch replacement attempts. In-memory
checkpointers do not qualify. Recovery currently requires an unwrapped
`LlmAgent`: compositions, agent-level guardrails and before/after-agent callbacks, templated
instructions, output schemas/keys and agent timeouts are rejected.

APX records the invocation ID, input digest, message boundary and starting token
budget in checkpoint metadata. A replacement worker continues the current
invocation's checkpoint; if no checkpoint exists for it, it submits the original
input. Already-completed checkpointed results are returned without re-executing
the graph. Changed input for the same invocation and recovery behind a newer
session checkpoint are rejected. Approval pauses remain paused, and recovered
turns recalculate their budget from the saved baseline rather than counting the
same tokens twice. Budget checkpoint failures propagate.

**Recovery is at-least-once for uncommitted work.** Tools and callbacks must be
safe to replay. An external write can succeed immediately before the worker
dies, leaving no committed tool result; that tool may run again. Use a stable
business/idempotency key or reconcile the write with the external system. APX
does not promise exactly-once external effects. Stream events from interrupted
attempts can remain in the event history; consumers must account for attempt
boundaries when displaying recovered generation.

A [2026-11-20 disposable deployed probe (apx-aub)](../evidence/apx-aub-2026-11-20/README.md)
exercised exactly that crash window: a successful create-only external write,
`os._exit` before the tool returned, then recovery of the same invocation after
an explicit replacement redeploy. Independent sink and managed-checkpoint
readbacks showed **two raw tool attempts and one effective mutation**, using a
stable business key. This service-identity synthetic harness proves the scoped
idempotency pattern, not exactly-once execution, automatic worker restoration,
request-user recovery or equivalence of every production consumer.

AgentKit 0.4.0 rejects
request-user execution after worker failure because credentials are transient.
Managed-memory tools require that request-user identity, so enabling memory,
streaming and automatic background recovery together requires SDK support for
re-establishing the caller's authorized execution context.

Waking from idle scale-to-zero and loading persisted sessions and memory is a
separate supported path; it does not require enabling crash recovery. Recovery of
an interrupted attempt is scheduled by a live worker's scan loop, so in a
single-worker deployment a hard process exit leaves the stale attempt waiting in
the Runtime Store until a worker exists again — see "How a durable agent
operates" and "Observed deployed lifecycle".

## Optional: package an MLflow model

Use this path when you need an MLflow model artifact for registration. It is not a prerequisite for Apps deployment, tracing or
evaluation. The same APX agent declaration can be compiled into a
`ResponsesAgent` model with `predict` and `predict_stream`.

```python
from apx_agent import LlmAgent, RuntimeRequirements, compile_agent, inspect_target

def shipping_status(order_id: str) -> str:
    """Return a status from the application's order service."""
    return "Processing"

agent = LlmAgent(name="orders", tools=[shipping_status])
needs = RuntimeRequirements(streaming=True)
report = inspect_target(agent, target="responses_agent", requirements=needs)
report.require_compatible()

model = compile_agent(
    agent,
    target="responses_agent",
    model="system.ai.claude-sonnet-4-6",
    requirements=needs,
)
```

`responses_agent` returns an actual `mlflow.pyfunc.ResponsesAgent` model with
`predict` and `predict_stream`. It uses the existing APX Responses execution path.
Save and load it through MLflow:

```python
import mlflow.pyfunc

mlflow.pyfunc.save_model("orders-model", python_model=model)
loaded = mlflow.pyfunc.load_model("orders-model")
result = loaded.predict({"input": [{"role": "user", "content": "Order 123?"}]})
```

Saving an artifact does not register or deploy it. Include APX and your tool
dependencies in the model environment. Cached runtime handlers are rebuilt after
loading. Explicit checkpointers, stores and tool closures must be serializable;
use MLflow models-from-code when constructing external runtime resources.

## Session state on durable composites (`session_keys`, `halt_statuses`)

A durable composite runs fresh on every request; it has no graph checkpointer. For an
intake that has to remember slots across turns (the ADK pattern: an untyped step turns
the conversation into a typed request and asks a follow-up when slots are missing),
declare which state keys persist and which statuses stop the sequence:

```python
SequentialAgent(
    [intake, lookup, score, report],
    session_keys=("intake",),        # persisted across turns of one session
    halt_statuses=("needs_input",),  # stop after a step whose status is one of these
)
```

- **Persisted keys.** Only the listed keys persist. They're loaded from the App's
  managed Session Store at the start of a turn and saved when the turn completes.
  The store is the declared or auto-attached managed session, or `AGENT_SESSION_STORE`.
  - State is per agent, user and session (`session_thread_config` plus an `apx-state`
    Session), so users never share it. `session_keys` therefore require request-user
    authentication: the App rejects calls without a forwarded user identity.
  - A typed `apx_data_parts` value wins over a persisted key of the same name.
  - A nested sequence's halt also stops its parent.
  - A failed or interrupted turn saves nothing.
  - Other state, such as earlier `output_key` payloads, never carries into the next turn.
  - Keys must be unprefixed: `user:` and `app:` scopes aren't stored here.
  - A composite with `session_keys` and no store fails at compile. A composite can't
    declare `session=`, so the App's `AGENT_SESSION_STORE` wins over the config's
    auto-derived store name, and deploy preflight and `doctor` take agent.toml's
    `[session_store]` the same way. An explicitly declared session must match it.
- **Halting.** After a step whose `output_status_path` value is in `halt_statuses`,
  the sequence ends. That step's message is the answer, and no later step runs.
  This is a normal completed turn, not an escalation.
- **Typed entry.** When the sequence's first step is untyped and a request carries
  `apx_data_parts`, the part is validated against the first typed step's
  `input_schema` and the sequence starts at that step. Typed callers keep working
  unchanged.
- **Still refused for composites:** a full checkpointer, recovery and approvals.

## Exact typed native workflow artifacts

On native invocations, object-valued `output_schema` results are validated as
strict JSON and bounded to the same limits as native inputs (64 KiB, depth 16,
256 fields/items per container). Their DataParts carry only `kind`, `data`, and
`metadata={artifact_id, sha256}`. New local artifacts receive an identity;
supplied identities are verified. Remote outputs must already carry their
identity: missing or invalid metadata fails before downstream execution.
The original JSON form is retained, including omitted defaults and field names;
Pydantic normalization never changes the content under an existing digest.
General A2A metadata outside native invocations keeps its existing behavior.

The existing payload-only `output_key` remains available. The framework also
retains full verified output DataParts in keyed state `apx_native_artifacts`,
indexed by `output_key`, otherwise the logical leaf name. An unnamed standalone
leaf uses its compiled node name `agent`; unnamed sequential leaves use their
compiled `step_N` names. Prefer explicit unique leaf names for workflows.
The map starts empty for each fresh native request. Domain `input_key` and
`output_key` cannot claim it; `Dependencies.State` rejects writes/deletes and
returns detached copies on reads. This is invocation state, not durable
composite recovery or cross-request artifact storage.

Three optional **Python declaration** arguments use the existing leaf lifecycle:

- `LlmAgent(input_preparation=prepare, input_schema=NextInput, input_key="next_input", ...)`:
  a bound native leaf calls `prepare(keyed_state)` before input validation.
  The callable receives a deep copy of keyed state, including the original
  request slot and verified artifact map, and returns the next JSON object.
  It may be synchronous or asynchronous. Mutations of the copy do not update
  graph state. Invalid/null output fails before remote POST. Use this to wrap
  the predecessor DataPart without introducing another logical step. This
  callable is trusted server code, not a TOML field or invocation-body field.
- `LlmAgent(output_tool="build_signal", tools=[build_signal], output_schema=MarketSignal, ...)`:
  publish the JSON result of that Python tool's actual execution through the
  normal typed output/guardrail path. The model must execute exactly one call
  to the named tool during this leaf invocation and return a final answer.
  Missing, failed, repeated, or stale execution fails. The model's rewritten
  final JSON cannot replace the tool result. A bound native parent leaf uses
  the verified child output; declare `output_tool` on the child host to require
  execution there.
- `LlmAgent(output_schema=Decision, output_status_path=("result", "status"), ...)`:
  read the native completion event's `domain_status` from that path in the exact
  validated output JSON. The path has 1-8 ASCII identifier field names, each at
  most 64 characters, and requires `output_schema`. Missing/non-object path
  segments and unsupported status values record null; no fallback or payload
  mutation occurs. Use emitted JSON keys, including schema aliases when present.
  This is trusted Python declaration metadata, not invocation input or a TOML
  field. All three options default to `None`; the status path default reads the
  top-level `status` field.

The existing SDK event stream now includes `agent.step.completed` only after
typed validation (and remote record/events readback). Its allowlisted payload
contains `step`, `location` (`local`/`remote`), `invocation_id`,
`transport_sender`, `logical_predecessor`, `transport_status="completed"`,
`schema_validated=true`, `output_schema`, `output_artifact={artifact_id,sha256}`,
and nullable `domain_status` from the declared path (top-level `status` by default). Declared input
adds `input_schema` and `input_artifact`. Remote completion also includes the
actual `child_invocation_id`, `parent_invocation_id`, and `readback_verified=true`.
Local steps have no child ID. Names/statuses are bounded to 128 safe characters;
missing or unsupported values are null, never inferred.

The native chat page draws one card per step event. It shows the step's input and
output payloads by matching each artifact sha against data the page already holds:
the request it sent and the run's recorded `apx_data_parts`. Events stay digest-only.
An input the page can't match (one rebuilt by `input_preparation`) shows as
"not on this page" with its sha.

Native application events carry persisted `recorded_at` (UTC) and
`timestamp_source="application_emit"`. The installed SDK does not expose event
or record timestamps; APX records the server emission time before persistence.
This is not child execution start/end timing. Replay retains the original
value. No trace/model/version or task IDs are fabricated. Timeout emits
`agent.child.unknown` with the actual submitted `id`, `correlation`, and
`transport_status="unknown"`; retrieve that same ID to resolve its outcome.
`agent.child.accepted` alone is never validation/completion evidence, and a
completed transport can still carry a domain status such as `not_ready`.

## Verification boundaries

The local tests exercise MLflow save/load with prediction and streaming, real graph/tool execution, an actual SDK HTTP invocation
and result readback, idempotent invocation IDs, checkpoint history, approval
pause/resume, and capability refusals. Managed session tests reconstruct the
server and saver against a local REST fake and read persisted checkpoints back.
They do not establish live workspace
permissions, managed-store durability, or production deployment readiness.

### Observed deployed lifecycle

The following was observed once on a live `DurableAgentServer` deployment that
was **deployed into an App Space** (hence `LIQUID` compute — see the LIQUID /
App Space tie-in in
[the platform page](../deploy/agentbricks-platform.md); a space-less deploy gets
`MEDIUM` and does *not* scale to zero), with the Agent Bricks Runtime Store on
Lakebase, `durable=true`, and recovery enabled. It is evidence from one
workspace, not a per-workspace guarantee — verify your own deployment. Each
observation maps onto the operating model in "How a durable agent operates"
above.

- **Idle scale-to-zero, then wake.** With no traffic, compute idled to
  `compute_status.state = STOPPED` ("App scaled to zero"), `app_status.state =
  UNAVAILABLE`; the deployment and all stores were untouched. An *authenticated*
  request then returned HTTP 202 and compute returned to `ACTIVE`/`RUNNING` in
  under 10s. An *unauthenticated* request only hit the OAuth edge redirect
  (HTTP 302) and did **not** wake compute — it never reached the app. (This is
  the "idle scale-to-zero" row of the model: compute parks, state persists, the
  next authenticated request cold-starts a worker that reloads from the stores.)
- **Durable replay survives a hard worker death.** An invocation killed
  mid-flight by `os._exit` (attempt 1, `recovery=false`) later completed as
  attempt 2 (**`recovery=true`**) with its original input intact, out of the
  Lakebase Runtime Store. But it did **not** replay immediately: `os._exit` was
  the only worker, so it killed the recovery scan loop along with the process,
  and with no live worker nothing was left to notice the stale heartbeat. The
  control plane kept reporting `ACTIVE`/`RUNNING` and the app returned HTTP 502;
  `databricks apps start` was a no-op. Only a **redeploy** started a new worker —
  whose scan loop then found the stale attempt in the Runtime Store and replayed
  it to completion. (This is the "worker failure" path of the model, in its
  single-worker form: durable state was never lost; what was gated was a live
  worker to act on it. A multi-replica deployment would instead have a surviving
  replica's scan loop pick it up without a redeploy.)
- **With two replicas, recovery needs no redeploy, but the dead replica stays
  dead.** Observed separately, on a 2-instance `DurableAgentServer` running a
  hand-written LangGraph graph
  ([`python/examples/langgraph-migration`](../../python/examples/langgraph-migration/)):
  an invocation killed by `os._exit` before its last node was picked up by the
  **surviving** replica's scan loop, with no redeploy. Because the graph
  checkpointed each node to the Session Store, attempt 2 resumed at the
  unfinished node instead of replaying the input (event log: `run.started →
  compute_kpis → detect → [killed] → run.started → analyze → run.completed`).
  The killed replica, however, **did not come back**: for 9+ minutes every
  request routed to it (by `X-Routing-Key`, or with no key) returned HTTP 502,
  while the app still reported `RUNNING`. Only a redeploy restored it. So the
  model holds for the *work* (no durable state lost, recovery automatic), not
  for the *capacity*. Run at least two replicas, send a stable `X-Routing-Key`
  per session, and treat a 502 from one routing key as a signal to redeploy,
  since the app status won't show it.

A [2026-11-20 APX `LlmAgent` run (apx-h0f)](../evidence/apx-h0f-2026-11-20/README.md)
on disposable App `agent-bricks-apx-dur-gen` repeats the single-worker shape and
does not replace the two-replica observation above. One MEDIUM instance,
`os._exit` before the tool returned, then an explicit new SNAPSHOT. While the
process was dead, `app_status` was `CRASHED` with `running_instances=0` even
though compute stayed `ACTIVE`. The same invocation and session completed only
after that redeploy. `apps start` was not used, and dead replica capacity was
not restored by itself. The older single-worker note on this page reported the
control plane still `RUNNING`; that was a different deployment, and this run
does not edit it into the 2026-11-20 result.

Operational note: `databricks apps deploy` build steps can fail transiently
with an opaque `[BUILD][ERROR] Unexpected error ... contact support`; a plain
retry succeeded and it was not a requirements problem.
