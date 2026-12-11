# Legacy surface inventory (#1376)

**Status:** read-only inventory of `main` at `afb7a155`; no code changed · **Date:** 2026-12-09 ·
**Issue:** [#1376](https://github.com/stuagano/apx-agent/issues/1376) ·
**Parent:** [#864](https://github.com/stuagano/apx-agent/issues/864) · **Bead:** apx-yfst

This page inventories who consumes four legacy surfaces and what external
contract each one exposes, so retirement work in #864 can be sized and ordered
before code is deleted. It builds on the
[#862 file-level disposition map](https://github.com/stuagano/apx-agent/issues/862)
and adds what that map lacks: per-consumer citations, wire contracts, and
explicit negative searches. It does not repeat the map's per-file rationale.

The four surfaces:

1. ChatAgent (`_chat_agent.py`)
2. Legacy invocation routes (`_invocations.py`, `POST /invocations` on the
   compatibility FastAPI host)
3. Dev-UI / production-host coupling (`_dev.py`, `_dev_routes/`, `_ui_*.py`,
   `_static/`, and their mounts on deployed Apps)
4. The AppKit bridge (`_appkit_host_generator.py`, `_appkit_tool_bridge.py`,
   `_apps_host_manifest.py`, `typescript/`)

Related pages: [durable-host-consumers.md](durable-host-consumers.md) (the #864
consumer freeze and live acceptance ledger),
[apx-internal-appkit-host.md](apx-internal-appkit-host.md) (AppKit retirement
record), [managed-state-contract-map.md](managed-state-contract-map.md) (#854
state contracts), [remove-model-serving.md](remove-model-serving.md) (serving
deploy removal), [runtime-targets.md](../running/runtime-targets.md) (native
target and the `responses_agent` deprecation).

## How to repeat the searches

All commands run from the repo root on `main` (`afb7a155`). No `rg` on this
machine; `grep` only.

```sh
# Surface 1 — ChatAgent
grep -rn "chat_agent_for\|compile_to_chat_agent" python/src --include='*.py'
grep -rln "chat_agent_for\|compile_to_chat_agent\|ChatAgent" python/tests
grep -rln "ChatAgent\|chat_agent_for\|compile_to_chat_agent" docs python/examples

# Surface 2 — legacy /invocations
grep -rn "mount_invocations_route" python/src --include='*.py'
grep -rn "/invocations" python/src --include='*.py'
grep -rn "/invocations" python/src/apx_agent/_static python/src/apx_agent/_ui_*.py

# Surface 3 — dev UI on the production host
grep -rn "build_dev_ui_router\|build_root_chat_router" python/src --include='*.py'
grep -rhn "@router.get(\"\|@router.post(\"\|@router.delete(\"" \
  python/src/apx_agent/_dev_routes python/src/apx_agent/_dev.py python/src/apx_agent/_ui_*.py

# Surface 4 — AppKit bridge
git ls-files | grep -i appkit
ls typescript

# Frozen consumer set (the existing guard)
cat python/tests/test_durable_host_consumers.py
```

## Summary

| Surface | Consumers (code / tests / examples+docs / CLI / UI assets) | Blocker | Disposition |
|---|---|---|---|
| ChatAgent | 7 production modules / ~40 test files / 1 example script + ~6 docs / `eval test` / none | Every frozen consumer migrated; `responses_agent` deprecation plays out | **Keep; retire after consumer migration** (#862: deprecate then retire conditionally, #864) |
| Legacy `/invocations` route | 2 mount modules / 6+ test files / 6 flat-app examples + ~10 docs / `agents run`, `eval --endpoint-url` / 3 JS clients + `_remote.py`, `_eval.py` | Client callers (`_remote.py`, `_eval.py`, root/legacy chat JS, flat examples) migrated; inbound trace context **recorded on the native host (#1380, #1384)** | **Keep; retire after consumer migration** (#862: keep required legacy routes until consumers migrate) |
| Dev-UI / production-host coupling | 2 mount points / several test files / `docs/get-started/dev-ui.md` / `agents run` (local) / ~92 `/_apx/*` routes + root chat | User-flow parity for a dev-only host (#862 KEEP / SEPARATE) | **Keep; separate after user-flow parity** — `APX_DEV_UI=0` is the existing kill switch |
| AppKit bridge | none / 4 guard assertions / 2 historical docs / none / none | none — already removed | **Retired on main**; keep the guard tests |

Surprising findings:

- The AppKit bridge row in the #862 disposition map ("RETAIN UNTIL PARITY /
  CONSUMER MIGRATION", reconciled 2026-10-06) is **stale**: all three Python
  modules and the whole `typescript/` tree are already deleted on main, with a
  freeze test keeping them deleted.
- [durable-host-consumers.md](durable-host-consumers.md) still lists "Model
  Serving deploy (`log_agent`)" as a ChatAgent consumer. `log_agent` was
  deleted with the Model Serving deploy target (#1003/#1004;
  `grep -rn "log_agent" python/src` finds nothing). That row is stale.
- No serving host continues the caller's trace any more: the native host
  deliberately does **not** continue it (#1380, #1384), the legacy
  `/invocations` route follows the same pattern (#1388), and A2A followed in
  #1391 (the deprecated ResponsesAgent host still calls
  `continue_trace_from_headers`; it is out of scope). Databricks' full-trace
  export drops any span with a remote parent, so a continued turn exports
  nothing, and the hosting proxy injects and rewrites `traceparent` anyway.
  Instead each turn's own root trace records a sampled inbound header
  (`apx.outbound.trace_id` tag, `apx.traceparent` attribute, gated by
  `sampled_traceparent` from #1386), so every turn exports and correlation is
  by trace id plus those stamps
  ([apx-pzd record](../evidence/apx-pzd-2026-11-21/README.md)). Since #1391 a
  validated `x-apx-conversation` header is also stamped as the trace's
  `mlflow.trace.session` (falling back to the turn's local session id), so
  MLflow groups a whole multi-agent conversation.
- The dev UI is mounted on **deployed** Apps deliberately ("so peers can
  discover each other from a live App URL", `_wiring.py:1463`), not only
  locally. Separating it is a product decision with an auth model
  (`_dev.py:1286`–`1342`), not dead code removal.

---

## 1. ChatAgent

The MLflow ChatAgent compile surface: `chat_agent_for` and
`compile_to_chat_agent` in `python/src/apx_agent/_chat_agent.py`
(`chat_agent_for` at `_chat_agent.py:566`, `compile_to_chat_agent` at
`_chat_agent.py:1216`), re-exported as public API in
`python/src/apx_agent/__init__.py:172` (`__all__` entries at
`__init__.py:586-587`).

### Consumers

**Code paths** — the production import set is frozen by
`python/tests/test_durable_host_consumers.py`
(`test_chat_agent_production_callers_are_inventoried`); any new importer fails
CI:

| Module | Use |
|---|---|
| `_invocations.py:251,263` | Builds the ChatAgent that serves legacy `POST /invocations` |
| `_a2a.py:179,188` | One `chat_agent_for(...)` serves every A2A `message/send` on the compatibility host |
| `_eval.py:511` | Scored eval runs compile to ChatAgent (imports at `_eval.py:37-39`) |
| `_run_once.py:96` | One-shot local / Jobs invoke |
| `_dev.py:1635` | Dev-UI prompt-optimization predict function (`optimize_prompts_and_models` candidate compile) |
| `cli.py:14634-14642` | `eval test` smoke command |
| `__init__.py:172` | Public re-export |

`grep` also matches comments in `_responses_agent.py:7,1111`,
`_memory_wiring.py:548`, `_compile_run.py:17` and `_obo.py:5` — comments only,
no imports (the freeze test confirms the import set).

**Tests** — `grep -rln "chat_agent_for\|compile_to_chat_agent\|ChatAgent"
python/tests` matches ~40 files. Direct consumers include `test_chat_agent.py`,
`test_invocations_route.py`, `test_serving_conformance.py`,
`test_serving_concurrency_reality_ctk.py`, `test_run_once.py`, `test_a2a.py`,
`test_wiring.py`, `test_root_chat.py`,
`test_short_term_memory_served_reality_ctk.py`,
`test_approval_served_reality_ctk.py`, and the freeze test
`test_durable_host_consumers.py` itself.

**Examples / gallery / docs** —
`python/examples/shortage-intelligence-agent/scripts/compile_demo.py:26-27,295-297`
builds a ChatAgent directly. Docs mentioning ChatAgent:
`docs/running/runtime-targets.md`, `docs/running/sessions-and-memory.md`,
`docs/running/tracing.md`, `docs/get-started/migration.md`,
`docs/multi-agent/{overview,a2a}.md`, `docs/agents/composition.md`,
`docs/safety/tenant-sql*.md`, plus design history. These are descriptive; none
blocks retirement, but user-facing pages must be updated when the surface goes.

**CLI commands** — `eval test` (above). `agents deploy --target model-serving`
no longer consumes ChatAgent: the serving deploy branch and `log_agent` were
removed (#1003/#1004; verified absent on main).

**TS/AppKit side** — none. The `typescript/` tree does not exist on main.

### External contract

- MLflow ChatAgent protocol: `predict(messages) -> ChatAgentResponse`,
  `predict_stream(...) -> Iterator[ChatAgentChunk]` (`_chat_agent.py`). Served
  over HTTP it is the `POST /invocations` wire shape documented in
  `_invocations.py:1-54` (see surface 2).
- Requires the `eval` extra (mlflow); `_eval.py:37-39` and `_run_once.py:30-32`
  degrade gracefully when it is missing.
- Env / config: `APX_AGENT_MODEL_OVERRIDE` overrides the served model
  (`_chat_agent.py:677`). When mounted behind `/invocations`, OBO arrives as
  `custom_inputs["user_token"]` from `X-Forwarded-Access-Token`
  (`_invocations.py:41-49`).
- Entry points: `from apx_agent import chat_agent_for, compile_to_chat_agent`.

### What would break if removed

`eval test`, scored eval runs, `run_once` (Jobs one-shot invoke), dev-UI
prompt optimization, the legacy `/invocations` route, and A2A `message/send`
on the compatibility host; the public API exports; ~40 test files. Model
Serving deploy is **not** on this list — it is already gone.

### Native / managed equivalent

`compile_to_responses_agent` (`_responses_agent.py:1048`) for the
ResponsesAgent Apps runtime (itself deprecated,
[runtime-targets.md](../running/runtime-targets.md): "removed after one
release"), and the native `compile_agent(target="durable_agent_server")`
(`_serve.py`, `_durable_agent.py`) which never touches ChatAgent
(guarded by `test_native_launcher_does_not_import_chat_agent`).

### Disposition

**Keep; retire after consumer migration.** #862 says "deprecate then retire
conditionally — inventory actual callers and preserve state/protocol contracts
before removal; #864 and #859". Six production modules still import it, and
the freeze test blocks silent growth. The named prerequisite: every consumer
in the frozen set either moves to the Responses/native compile path or is
deleted with its own surface (surfaces 2 and the compat A2A host ride the
deprecated `responses_agent` runtime).

---

## 2. Legacy invocation routes

`mount_invocations_route` in `python/src/apx_agent/_invocations.py` mounts
`POST /invocations` (decorator at `_invocations.py:271`) — the MLflow
ChatAgent serving protocol — onto the compatibility FastAPI host built by
`_wiring.create_app`. This is APX's own route, distinct from the
`/invocations` that `mlflow.genai.agent_server.AgentServer` serves on the
ResponsesAgent Apps scaffold (`cli.py:1524-1591`,
`_SCAFFOLD_APPS_START_SERVER`); retiring `_invocations.py` does not touch
mlflow's route.

### Consumers

**Mount sites** — frozen by `test_legacy_invocations_mount_is_inventoried`:
`_invocations.py` (definition), `_wiring.py:1301` (mounted inside
`create_app`, best-effort with a warning at `_wiring.py:1306`), `__init__.py`
(re-export). `_wiring.create_app` (`_wiring.py:1134`) is reached by:

- `agents run` for flat `app.py` projects — `_run_module_for_layout`
  (`cli.py:502-507`) serves `app:app`;
- the public API (`from apx_agent import create_app`, `__init__.py:82,529`)
  for hand-authored services;
- in-repo flat examples whose `app.py` calls `create_app`:
  `entity-resolution-agent`, `explain-my-bill-agent`, `customer_triage`,
  `shortage-intelligence-agent`, `eligibility-agent`, `sec-10k-agent`
  (`grep -rn "from apx_agent import.*create_app" python/examples`).

**Client-side callers of the wire contract** —

| Caller | Where |
|---|---|
| Root chat page (compat hosts) | `_static/vendor/root-chat.js:40` posts `/invocations`; `_ui_root_chat.py:9` selects native vs legacy transport |
| Legacy dev-UI chat tab | `_static/vendor/legacy-chat-app.js:271,1318` |
| Remote peers | `_remote.py` `RemoteDatabricksAgent` direct-POST fallback: `_remote.py:950,966,1054,1068,1087`; base URL `_remote.py:412`; a durable peer is detected instead via `invocationsEndpoint` (`_remote.py:567-571`, emitted at `_wiring.py:989`) |
| Eval against a deployed App | `_eval.py` `app_predict_fn` posts `{base}/invocations` (`_eval.py:129`) and `endpoint_predict_fn` (`_eval.py:651`); HTTP 404 falls back to `/api/invocations` (`_eval.py:67-81,135,667`) |
| A2A `message/send` | `_a2a.py:300` (`@app.post("/")` on the compat host) shares the same ChatAgent |
| Eval landing page | `_static/vendor/eval-landing.js:73` (also posts `/api/invocations` at lines 12,19 for native hosts) |

**Tests** — `test_invocations_route.py`, `test_serving_conformance.py`,
`test_serving_concurrency_reality_ctk.py`, `test_wiring.py`, `test_a2a.py`,
`test_root_chat.py`, `test_in_repo_projects.py`, plus the freeze test.

**Docs** — `docs/running/runtime-targets.md`, `docs/running/tracing.md`,
`docs/multi-agent/a2a.md`, `docs/agents/composition.md`, `docs/README.md`,
`docs/design/served-path-guards-and-identity.md`, `docs/design/a2a-tasks-surface.md`,
and the `docs/evidence/apx-*` run records (historical, not blocking).

### External contract

Quoted from `_invocations.py:8-39`:

- Request: `POST /invocations` with ChatAgent shape `{"messages": [...],
  "custom_inputs": {}, "context": {"conversation_id", "user_id"}, "stream":
  bool}` **or** the ResponsesAgent shape `{"input": [...]}` — the latter is
  answered in the Responses reply shape (`#438`). A body with neither key is
  `422`.
- Response: ChatAgent JSON (`messages`, `finish_reason`, `custom_outputs`,
  `usage`) or `text/event-stream` of `ChatAgentChunk` when `stream: true`.
- OBO: `X-Forwarded-Access-Token` → `custom_inputs["user_token"]`,
  `DATABRICKS_HOST` → `workspace_host` (`_invocations.py:41-49`).
- Tracing: `_inbound_request_span` (`_invocations.py:85`) no longer continues
  the inbound trace for `/invocations` (#1388): each turn is a local root
  trace that always exports, and a valid, sampled inbound `traceparent` is
  recorded on it (`apx.outbound.trace_id` tag, `apx.traceparent` attribute,
  gated by `sampled_traceparent`, #1386) — correlation by trace id plus the
  recorded attributes, not shared parentage, because the hosting proxy
  injects/rewrites `traceparent` and full-trace export drops remote-parented
  spans. The native host does the same (#1380, #1384, `_durable_agent.py`),
  and A2A followed in #1391 — no serving host continues the inbound trace any
  more (the deprecated ResponsesAgent host excepted). Since #1391 every
  inbound host also stamps a validated `x-apx-conversation` header as the
  trace's `mlflow.trace.session` (fallback: the turn's local session id), so
  one conversation id groups a whole multi-agent conversation. The SDK's
  `DurableAgentServer._invoke_request` itself does not call it
  ([apx-pzd-2026-11-21](../evidence/apx-pzd-2026-11-21/README.md)).
- Env: `APX_AGENT_MLFLOW_AUTOLOG` (autolog in `create_app` lifespan,
  `_wiring.py:1167-1171`); `APX_DECLARED_INSTANCES` (scaled in-memory boot
  guard, `_wiring.py:1225`); requires the `eval` extra.

### What would break if removed

Local `agents run` of flat `app.py` projects (6 in-repo examples) and
hand-authored `create_app` services lose their invocation endpoint; root chat
and the legacy dev-UI chat tab on compat hosts lose their transport; remote
peers that fall back to direct `POST /invocations` lose the fallback; eval
predict functions against compat Apps lose their route (they would fall into
the 404 → `/api/invocations` durable path and fail there too on a compat
host); A2A on the compat host loses its shared ChatAgent. The deployed
ResponsesAgent Apps scaffold is unaffected (mlflow AgentServer owns its
`/invocations`).

### Native / managed equivalent

The native DurableAgentServer contract: `POST /api/invocations`, read-back
`GET /api/invocations/{id}`, event replay `GET
/api/invocations/{id}/events?after=`; **no cancel route** (`POST .../cancel`
404, `DELETE` 405 — [apx-4ag-2026-11-21](../evidence/apx-4ag-2026-11-21/README.md)).
For the compat Apps runtime, mlflow AgentServer's own `/invocations`.

### Disposition

**Keep; retire after consumer migration** (#862: "keep required legacy routes
until consumers migrate"; #864). Named prerequisites:

1. Migrate the client callers: `_remote.py` fallback, `_eval.py`
   `app_predict_fn` / `endpoint_predict_fn`, root-chat and legacy-chat JS,
   and the flat-app examples — or retire them with the compat host.
2. Inbound trace context: **resolved** in #1380/#1384 — the native host
   records the inbound W3C trace headers on the invocation's own root trace
   (correlation by trace id plus the recorded attributes), rather than
   continuing the caller's trace, which full-trace export drops;
   recovery and cross-process attempts start a new root trace, as before.
3. The compat host's own runtime (`responses_agent`) is deprecated and
   scheduled for removal after one release
   ([runtime-targets.md](../running/runtime-targets.md)) — the route's
   retirement naturally rides that.

---

## 3. Dev-UI / production-host coupling

The authoring/discovery/eval console: `python/src/apx_agent/_dev.py` +
`python/src/apx_agent/_dev_routes/` (17 modules: approvals, chat, context,
conversations, deploy, discover, edit, eval_ui, grounding, hub, probe,
replay, setup, tools, topology, traces + `__init__`) + the `_ui_*.py` pages +
`python/src/apx_agent/_static/`. The "coupling" is that this console — plus
the end-user root chat at `/` — is mounted on the **same FastAPI app that
serves the agent in production**.

### Consumers

**Mount points** (all in `_wiring.py`):

| Mount | Reach |
|---|---|
| `setup_agent` (`_wiring.py:846-864`) | Root chat (`build_root_chat_router`) + dev UI (`build_dev_ui_router`) under `APX_DEV_UI != "0"`. Runs inside `create_app` — local `agents run` and every flat/hand-authored service |
| `mount_mcp_endpoints` (`_wiring.py:1458-1477`) | Same mounts, for the ResponsesAgent Apps scaffold — so **deployed** Apps serve `/_apx/*` and `/`. Comment at `_wiring.py:1463-1467`: "Mounted in local apx run AND deployed Databricks Apps so peers can discover each other from a live App URL" |
| Scaffold template | `cli.py:1514-1515,1583` — `_SCAFFOLD_APPS_START_SERVER` mounts the dev UI on the deployed App via `mount_mcp_endpoints` |
| Native host | `agents run` on a durable project delegates to `agentbricks dev` and mounts `/_apx` on that app (`cli.py:6020`, comment "ADR 0001: the durable runtime runs on `agentbricks dev`; /_apx mounts on that app") |

**Production-host-only coupling behaviors**: hub/deploy mutation routes live
on the served app (`POST /_apx/hub/agents`, `POST
/_apx/hub/agents/{id}/invoke`, `GET /_apx/deploy/stream`); the `create_app`
lifespan pre-warms dev-UI eval/trace caches (`_wiring.py:1332-1354`); the
dev-UI compile path imports `compile_to_chat_agent` in-process
(`_dev.py:1635`).

**Tests** — `test_app_state.py`, `test_probe_checks.py`, `test_root_chat.py`,
`test_in_repo_projects.py`, plus hardening coverage referenced by
[apx-devui-hardening.md](apx-devui-hardening.md) and
[apx-devui-hardening-fanout.md](apx-devui-hardening-fanout.md).

**Docs** — `docs/get-started/dev-ui.md` (user-facing contract: `/_apx/*`
routes, OBO-gated discovery), [hub-into-dev-ui-auth-model.md](hub-into-dev-ui-auth-model.md).

**CLI** — no `agents dev` command exists; the console is reached through
`agents run` locally or the deployed App URL.

### External contract

- ~92 routes (`grep -rhn "@router\.(get|post|delete)" _dev_routes _dev.py
  _ui_*.py`): HTML pages and JSON APIs under `/_apx/*` (chat, conversations,
  memories, approvals, traces, eval, discover, topology, edit, setup,
  grounding, wizard, probe, hub, deploy, replay, tools, vendor assets), plus
  root chat `GET /`, `GET /assets/chat/{filename}`, `GET /api/input-schema`,
  `POST /api/input-validation`.
- Env / headers: `APX_DEV_UI=0` disables the mount (`_wiring.py:856,1469`);
  `APX_DEV_UI_TOKEN` + `X-APX-Dev-Token` (or `?token=`) authorize automation
  writes on a deployed App (`_dev.py:1293-1358`); `X-Forwarded-Access-Token`
  (Apps SSO) authorizes browser writes; `DATABRICKS_APP_PORT` marks "deployed"
  (`_dev.py:1324-1332`).
- Auth posture (`_dev.py:1286-1342`, `_enforce_dev_write_auth`): writes and
  per-principal data reads (`/approvals`, `/conversations`, `/memories`,
  `/traces`) are gated on deployed Apps; Discover/Setup inventory GETs are
  intentionally ungated beyond OBO (#629); handlers use caller-scoped
  workspace clients and fail closed without OBO (#612).

### What would break if removed (from the production host)

Deployed-App peer discovery and browse, the dev-UI History/Traces/Approvals
panels against live Apps, hub fleet management and invoke-from-UI, dev-UI
prompt optimization on live Apps, and the root chat page at `/` if the
separation is done bluntly. Local `agents run` is unaffected if the dev host
stays there. Note `APX_DEV_UI=0` already removes the mount operationally
without a code change — that is the reversible form of "separation".

### Native / managed equivalent

None managed. The recorded direction is #862's **KEEP / SEPARATE**: "keep
authoring, discovery and evaluation UI; separate production hosting only with
user-flow parity".

### Disposition

**Keep; separate after user-flow parity.** The coupling is deliberate and
already carries an auth model and a kill switch. The named prerequisite is a
parity list for moving `/_apx/*` (or a subset) off deployed Apps without
losing the live-App discovery and history flows that justified mounting it
there; until that list exists, removal risks breaking consumers
`docs/get-started/dev-ui.md` documents as features.

---

## 4. AppKit bridge

The generated AppKit host (`_appkit_host_generator.py`), the Python tool
bridge (`_appkit_tool_bridge.py`), the host manifest (`_apps_host_manifest.py`)
and the entire TypeScript runtime (`typescript/`, including
`src/internal/appkit-host.ts`).

### Consumers

**None.** Verified on main:

- `git ls-files | grep -i appkit` → only
  `docs/design/apx-internal-appkit-host.md`,
  `docs/superpowers/plans/2026-09-01-appkit-runtime-cutover.md`, and
  `docs/superpowers/specs/2026-09-01-appkit-runtime-parity-design.md`
  (historical).
- `ls typescript` → "No such file or directory"; `git ls-files | grep -c
  typescript` → 0.
- `grep -rn "appkit" python/src --include='*.py'` → no matches.

**Guard tests (residual references, all asserting absence):**

- `python/tests/test_durable_host_consumers.py:36-40,80-82`
  (`test_appkit_host_files_stay_retired`) asserts the three Python modules
  stay deleted;
- `python/tests/test_scaffold_apps.py:148,443` asserts `.build/apx_appkit_host`
  is not generated;
- `python/tests/test_project_gen.py:601` same assertion for generated
  `databricks.yml` artifacts;
- `python/tests/test_runtime_targets.py:1309` asserts no `apx_appkit_host` in
  staged output.

### External contract

None live. Historically the bridge generated a `.build/apx_appkit_host` build
artifact and a TypeScript host process; both are gone.

### What would break if "removed"

Nothing — it is already removed. Re-adding any of the three module paths
fails `test_appkit_host_files_stay_retired`.

### Native / managed equivalent

The native DurableAgentServer Apps host (`_serve.py`, `_project_gen.py`
`_SERVER_PY` / `_START_HOST_CONTENT` templates), shipped as the only Apps
host. Recorded in [apx-internal-appkit-host.md](apx-internal-appkit-host.md).

### Disposition

**Retired (already done).** Keep the four guard assertions. The #862
disposition-map row for these files ("RETAIN UNTIL PARITY / CONSUMER
MIGRATION") is stale as of its 2026-10-06 reconciliation and should be read
against this section. Any future standalone TypeScript transport decision is
[#869](https://github.com/stuagano/apx-agent/issues/869), not a revival of
this bridge.

---

## Negative searches (searched, found nothing)

| Search | Result |
|---|---|
| `grep -rn "log_agent" python/src --include='*.py'` | no matches — Model Serving deploy + `log_agent` fully removed |
| `ls typescript` / `git ls-files \| grep -c typescript` | absent / 0 — no TS/AppKit side exists to inventory |
| `grep -rn "appkit" python/src --include='*.py'` | no matches |
| `grep -n "agents dev\|def dev\b" python/src/apx_agent/cli.py` | no `agents dev` command; dev UI only via `agents run` or the deployed App |
| `grep -rn "chat_agent_for\|compile_to_chat_agent" python/src` outside the frozen set | only comments (`_responses_agent.py`, `_memory_wiring.py`, `_compile_run.py`, `_obo.py`) |
| TS/AppKit consumers of `/invocations` | none — the only JS clients are `_static/vendor/{root-chat,legacy-chat-app,native-chat,eval-landing}.js`. root-chat and legacy-chat target legacy `/invocations`; native-chat and eval-landing primarily target native `/api/invocations` (`_ui_native_chat.py` is also mounted by `_durable_agent.py:581`) |

## Guard coverage (no new test added)

`python/tests/test_durable_host_consumers.py` already freezes the ChatAgent
import set, the `/invocations` mount set, the AppKit retirement, and the
native launcher's independence from ChatAgent. A new guard duplicating that
would be contrived; the inventory instead names that test as the enforcement
point for surfaces 1, 2 and 4.
