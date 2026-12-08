# apx-eh3p: #1351 Agent Bricks–MLflow glue live acceptance

**Observed 2026-12-08, Pacific.** [Sanitized machine-readable evidence](evidence.json) ·
run record in [Bind a registered prompt](../../running/prompt-registry.md#1351-live-run-record-2026-12-08).

## Result and scope

The four deferred checks of #1351 ran against the operator's workspace
(profile `fevm-classic-oauth`, U2M OAuth) using only `apx-1351-scratch-`
resources created by the run and deleted afterward, each deletion read back.
Local packages: `apx-agent` 0.7.8.dev104+g5a470383f (commit `5a470383`, clean
tree), `databricks-agentbricks` 0.12.0, `databricks-sdk` 0.146.0, `mlflow`
3.14.0, Python 3.12.15. No model was called and no serving endpoint was
created anywhere in the run.

| Check | Outcome | Evidence |
|---|---|---|
| 1. UC Prompt Registry load of a version-pinned binding at startup | **VERIFIED** | Real `mlflow.genai.load_prompt` via `load_pinned_prompts` / `apply_pinned_prompts` (no injected loader); in-app packaged lifespan as the app SP on two scratch Apps; negative case `PromptLoadError` |
| 2. Trace backend stores `mlflow.linkedPrompts` | **VERIFIED** | Real trace through `safe_span` (no model); `mlflow.get_trace` and `search_traces` readbacks |
| 3. Prompt-schema grants on Apps API + App Space deploy paths, and doctor | **VERIFIED** | Direct-grant readbacks (exactly the four privileges) on both paths; doctor OK after grant, FAIL after revoke |
| 4. Optimizer registers the winner as a new version; pin-bump PR opened | **PARTIAL** | New UC version registered live and read back; pin bump, PR text and git steps real against a local bare remote; `gh pr create` and the model-driven candidate loop not exercised |

Check 4 stays PARTIAL by the issue's wording: `open_prompt_pin_pr`'s real
`gh pr create` was not run (a public side effect), and the optimizer's
candidate generation needs model serving (out of scope). #1351 stays open.

One defect found and filed: `apx-agent destroy` cannot tear down an app
deployed into an App Space ([#1356](https://github.com/stuagano/apx-agent/issues/1356)).

## Check 1 — pinned prompt load at startup: VERIFIED

Scratch schema `<catalog>.apx_1351_scratch_<random>` with two registered
prompts: `apx_1351_instructions` (plain text, no placeholders) and
`apx_1351_writer` (template with `{{tone}}` and `{{task}}`), each at version 1,
registered with the real `mlflow.genai.register_prompt` against `databricks-uc`
and read back from the registry.

With an `agent.toml` pinning both at `/1` (the plain one keyed `instructions`):

- `read_prompt_bindings` parsed both pins (URI + version, no errors).
- `load_pinned_prompts` (default loader — the real registry, operator
  identity) returned version 1 for both; the loaded templates match the
  registered text byte for byte; the writer's variables are `("tone", "task")`.
- The resolved versions stamp `apx.prompt.key = "instructions,writer"`,
  `apx.prompt.uri = "prompts:/…/1,prompts:/…/1"`, `apx.prompt.version = "1,1"`.
- `apply_pinned_prompts` on a real `LlmAgent` replaced its instructions with
  the registered plain text; `loaded_prompts(agent)` holds both;
  `instruction_pin(agent)` is the `/1` URI.
- Negative case, live: pinning the same prompt at version 999 raised
  `PromptLoadError` ("Cannot load pinned prompt instructions
  (prompts:/…/999): RestException: NOT_FOUND: Prompt with name … and version
  999 does not exist.") — no silent fallback.

In-app, as each app's service principal: a scratch entrypoint built the
packaged ASGI app (`create_app` → `compile_agent` → `apply_pinned_prompts`),
entered the lifespan, and printed the readback to the App logs before serving.
On both the dedicated App and the App Space App the logs show `readyz 200`,
`agent_instructions` equal to the registered plain text, both prompts loaded at
version 1 with the registered templates, `instruction_pin` at `/1`, and
`Application startup complete`.

## Check 2 — `mlflow.linkedPrompts` on the stored trace: VERIFIED

Scratch experiment `/Users/<user>/apx-1351-scratch-<random>` on the workspace
tracking backend. After `load_pinned_prompts` recorded the resolved versions,
one real trace ran through the repo's path (`safe_span("…predict",
span_type="AGENT")`, deterministic inputs/outputs, no LLM). Read back with
`mlflow.get_trace` and independently with `search_traces`:

- `mlflow.linkedPrompts` = `[{"name": "<catalog>.apx_1351_scratch_<random>.apx_1351_instructions", "version": "1"}, {"name": "…apx_1351_writer", "version": "1"}]`
- Trace tags `apx.prompt.key` = `instructions,writer`, `apx.prompt.uri` =
  both `/1` URIs, `apx.prompt.version` = `1,1`; the same three as attributes
  on the root span.
- A metadata-only `search_traces` filtered on the `apx.prompt.key` tag
  matched.

Traces were stored in the workspace MLflow tracking backend; UC-backed trace
storage was not required for this check. No model call: the span ran
deterministic code only.

## Check 3 — prompt-schema grants and doctor: VERIFIED

**Apps API dedicated path.** Scratch App `apx-1351-scratch-app-<random>`
deployed with the repo's Apps API path (`backend = "apps_api"`, dedicated,
`--no-readyz-gate --no-auto-experiment --no-register-uc --no-registry`,
`instances = 1`). Deploy logged `granted CREATE FUNCTION, EXECUTE, MANAGE,
USE SCHEMA on prompt schema <catalog>.apx_1351_scratch_<random> to the app
principal`. Independent readback: the app SP's **direct** grant assignment on
the scratch schema is exactly `{CREATE FUNCTION, EXECUTE, MANAGE, USE SCHEMA}`
— nothing beyond (the effective set also shows `READ_METADATA`, inherited
from a catalog-level grant, not granted by the deploy).

Doctor, run as the operator with the real workspace client:

- after the grant: `Prompt grants (<schema>)` = **OK** ("app SP `<app-sp>`
  holds the prompt privileges");
- negative case (EXECUTE revoked from the app SP on the scratch schema):
  **FAIL** — "app SP `<app-sp>` is missing EXECUTE on prompt schema `<schema>`"
  with the documented redeploy/`GRANT` fix; the grant was restored afterward.
- post-deploy `apx-agent doctor` CLI on the project reports all three rows
  OK: `Prompt registry (instructions)`, `Prompt registry (writer)`,
  `Prompt grants (<schema>)`.

**App Space path.** Scratch App Space `apx-1351-scratch-sp-<random>` created
for the run. The first deploy attempt of scratch App
`apx-1351-scratch-sa-<random>` created the app and applied the prompt-schema
grant (logged), then stopped at space validation: the fresh space had no
`ai-gateway` user API scope, which the declared chat model needs ("App Space
… is missing required scopes; ask the space admin to grant them"). The scope
was added to the scratch space (its own config, not a workspace setting) and
the redeploy completed: "App Space: inherited authorization checked; no app
grant update sent", `status: compute=ACTIVE app=RUNNING`. Readback: the space
app's SP holds exactly the same four direct privileges on the scratch schema.
The space app's logs show the same in-app pin-load probe passing as the app
SP.

**Found defect:** `apx-agent destroy` refuses a space-deployed app (routed to
the Bundle destroy path); filed as
[#1356](https://github.com/stuagano/apx-agent/issues/1356). Teardown of the
space app used the same primitives destroy wraps
(`cleanup_app_runtime`, `apps.delete`, `delete_deploy_state`).

## Check 4 — promotion and the pin-bump pull request: PARTIAL

With a scratch git repo (local bare remote, no GitHub) whose `agent.toml`
pins `instructions` at `/1`:

- **VERIFIED (live):** `promote_instruction_pin` with the real default
  register created **version 2** of the bound prompt in the UC registry with
  the supplied winner text; read back from the registry, version 1 untouched.
- **VERIFIED (local git):** the pin bump ran on a real branch
  `pin-instructions-v2` (`git checkout -b` / `add` / `commit`), `agent.toml`
  on the branch pins `/2` while `main` still pins `/1`, and the branch pushed
  to the local bare remote. The captured PR text is exactly what
  `pin_pull_request` produces: title "Pin instructions to
  prompts:/…/2" and the documented body (name stays the UC name; only the
  version moves; aliases never moved).
- **VERIFIED (failure path):** `open_prompt_pin_pr` with the real default
  runner ran the real `gh pr create`, which failed (no GitHub remote), and
  the documented restore held: back on `main`, `main`'s `agent.toml`
  unchanged, the bump commit preserved on `pin-instructions-v3`, the error
  naming `gh` and the branch.
- **NOT EXERCISED:** `gh pr create` against GitHub (a public side effect,
  out of scope for this run).
- **BLOCKED:** the optimizer's own candidate generation. The dev-UI route
  calls `optimize_prompts_and_models` with a `predict_fn` that compiles the
  agent and calls the model for every eval record (GEPA); model serving is
  out of scope.

## Teardown readbacks

Every resource was created by this run and deleted afterward:

- App `apx-1351-scratch-app-<random>`: `apx-agent destroy` → `apps.get`
  `NotFound`; platform SP gone.
- App `apx-1351-scratch-sa-<random>`: runtime cleanup + `apps.delete` →
  `NotFound`; platform SP gone.
- App Space `apx-1351-scratch-sp-<random>`: deleted → `get_space` gone.
- Session store `apx-1351-scratch-sessions-<random>`: deleted → `NOT_FOUND`
  after waited readback.
- Experiment `/Users/<user>/apx-1351-scratch-<random>`: deleted (lifecycle
  `deleted`, platform-purged from trash); its two traces hard-deleted —
  `search_traces` returns 0.
- Prompts `apx_1351_instructions` (v1, v2) and `apx_1351_writer` (v1):
  versions then prompts deleted → `get_prompt` raises; schema
  `<catalog>.apx_1351_scratch_<random>` deleted → `schemas.get` gone.
- Workspace upload dirs, deploy-state dirs: removed (`ResourceDoesNotExist`).
- Local scratch projects and git repos: removed.

No pre-existing app, schema, prompt, store, space, principal, or grant was
modified. The only grant changes were on the scratch schema created by this
run (grant, revoke-and-restore for the doctor negative case, both read back).
