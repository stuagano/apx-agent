# Bind a registered prompt

Use Agent Bricks' experimental Prompt Registry commands, not an APX binding
API ([ADR 0001](../adr/0001-build-on-agent-bricks.md)). They are available in
`databricks-agentbricks` 0.9.0 and later; the interface is experimental. APX's
`agentbricks` extra installs the CLI:

```bash
uv add 'apx-agent[agentbricks]'
```

## Declare the binding

Start with a durable APX project containing `agent.toml` and an existing
MLflow Prompt Registry prompt. Replace `main.prompts.writer` with the prompt's
three-part Unity Catalog name. From the project root, run:

```bash
uv run agentbricks experimental prompts bind main.prompts.writer --key writer
```

For another directory, append `--source /path/to/project`. Omitting `--key`
uses the last part of the prompt name (`writer` here). The command only edits
local `agent.toml`; it neither registers a prompt nor contacts the registry.
It adds this upstream-owned table:

```toml
[experimental.prompts]
writer = "main.prompts.writer"
```

Review and commit `agent.toml` with your agent code. To inspect the binding and
its live `@production` version, authenticate to the workspace and run:

```bash
uv run agentbricks --profile your-profile experimental prompts list
```

Unlike `bind`, `list` reads the registry when prompts are bound. To remove only
the local binding (not the registered prompt), run:

```bash
uv run agentbricks experimental prompts unbind writer
```

## A name-only binding is not loaded

The upstream value is the prompt's three-part name, not a version. APX does
not load that binding and does not replace `Agent(instructions=...)`. `doctor`
warns once per name that it is not pinned, including when the trailing comment
is an `@alias` (`prompts:/main.prompts.writer@production`). An alias can move
without a pull request, so APX does not follow it. Load an alias yourself with
`mlflow.genai.load_prompt` only when that is the behavior you want.

## Pin an exact version

Commit the upstream MLflow version URI in a trailing comment on the binding
line. The value stays `catalog.schema.name`:

```toml
[experimental.prompts]
writer = "main.prompts.writer" # prompts:/main.prompts.writer/7
```

That split is the upstream format. `AgentProject.load` accepts only a
three-part name, and `agentbricks deploy` grants with `schema_of` on that
name. Putting `prompts:/main.prompts.writer/7` in the value still has three
dot-separated pieces, so the manifest loads, but `schema_of` then grants on
`prompts:/main.prompts` instead of `main.prompts`. APX rejects a URI, an
`@alias`, or any other non-name in the value. The comment's URI name must be
the same prompt as the value. There is no new `agent.toml` key.

At startup (`compile_agent` when `project_root` is set, and `setup_agent`) APX
loads each pinned URI with `mlflow.genai.load_prompt` and checks that the
object's version is the pinned number. One plain pin, or the pin whose key is
`instructions`, replaces that agent's instructions. Several plain pins and no
`instructions` key stay available from `loaded_prompts` in
`apx_agent._prompt_pins`; APX does not guess which one is the system prompt.
A template (text with `{{ name }}` placeholders) is filled from the agent's
`prompt_variables` — see the next section.

## Fill a template's placeholders

MLflow's Prompt Registry templates use double braces: `{{ name }}` or
`{{name}}`. Supply the values in code, on the agent — the outer key is the
`[experimental.prompts]` binding key, the inner mapping the placeholder name
to a `str`, `int`, `float`, or `bool` value (numbers and booleans are
stringified; anything else is refused):

```python
from apx_agent import Agent

agent = Agent(
    instructions="You are a careful assistant.",
    prompt_variables={"writer": {"tone": "formal"}},
)
```

Only `{{ name }}` is filled. Single-brace `{name}` text is left exactly as
written, because it may be a JSON example or literal text — `doctor` warns
when a pinned template contains single-brace text that looks like a
placeholder, so the author knows it is not filled. Values substitute
literally, in one pass: a value that itself contains `{{ other }}` or
backslashes is inserted as-is and never re-expanded.

A template whose placeholders are all supplied is eligible as the
instructions pin under the unchanged selection rule (the pin keyed
`instructions`, else the single pin), and its filled text becomes the agent's
instructions. The recorded trace and eval tags (`apx.prompt.*`,
`mlflow.linkedPrompts`) still name the **unfilled** pinned URI and version,
and the loaded record keeps both texts: `template` is the raw registry text,
`filled` the interpolated one.

Startup fails with a clear error when:

- a `{{ }}` placeholder of a filled pin has no value (the error names the
  placeholder);
- a supplied variable is not a placeholder of that template (the error names
  the key and the variable);
- `prompt_variables` has a key with no pinned prompt, or values for a pin
  whose prompt has no `{{ }}` placeholders (the error names the key);
- a template pin selected as the instructions source has no values at all.

A template pin that is *not* the instructions source — say a second named
template the agent code reads from `loaded_prompts` — needs no values and
keeps loading unfilled, exactly as before.

`doctor` runs the same validation: online with workspace auth it loads the
pinned template and fails the row on a missing or extra variable, naming it;
offline or without auth it reports the pin as SKIP and never contacts the
registry. When doctor cannot load the agent (deploy preflight, or an agent
that does not import) it cannot see the `prompt_variables`, so a template row
warns that the values are unverified instead of failing — startup remains the
enforcement point.

A template pin is never promoted: the dev UI's optimize flow offers no
**Promote** for it, and `promote_instruction_pin` refuses before any registry
call or git branch, because promotion would register the filled text and
strip the placeholders. Plain pins promote as before.

Every agent trace is tagged `apx.prompt.key`, `apx.prompt.uri`, and
`apx.prompt.version` (comma-joined, key order, when more than one prompt is
pinned). The root span also carries MLflow's native `mlflow.linkedPrompts`
trace tag, so the MLflow UI links the trace to the prompt version. See
[Resolved artifact versions](tracing.md#resolved-artifact-versions).

## Evals record the versions they scored

`evaluate` and `eval_against_endpoint` record the pinned versions on the MLflow
eval run. Each run gets the `apx.prompt.*` tags. Each prompt version is also
linked to the run with MLflow's `MlflowClient.link_prompt_version_to_run`,
which writes the run's `mlflow.linkedPrompts` tag. On Unity Catalog it also
records the registry's prompt-to-run link. If an MLflow run is already active,
the tags and links go on that run and it stays open. Otherwise APX opens a run,
`mlflow.genai.evaluate` reuses it, and APX closes it. When nothing is pinned,
APX opens no run. A failed link fails the eval before any row is scored.

`evaluate` compiles the agent in-process, so the run records what that agent
loaded. `eval_against_endpoint` scores a deployed App. It loads the pins in
`./agent.toml` with the same checks: a missing or unauthorized pin fails before
any request is sent. The run records those pins, so run it from the checkout
the App was deployed from. The App's own traces carry the versions it loaded
at startup.

For a judge whose instructions live in the Prompt Registry, build it with
`pinned_judge`:

```python
from apx_agent import evaluate, pinned_judge

tone = pinned_judge("tone", "prompts:/main.judges.tone/3", model="databricks")
evaluate(agent, model="databricks-claude-sonnet-4-6", evalset=rows, scorers=[tone])
```

`pinned_judge` loads that exact version and checks the version number. It
passes the text to `mlflow.genai.judges.make_judge`, and passes any other
keyword arguments through. An `@alias` or a URI with no version raises. The
eval run records the judge as `apx.judge_prompt.key` (the judge name),
`apx.judge_prompt.uri`, and `apx.judge_prompt.version`, and links the version
like an agent prompt. Judge prompts go on eval runs only, never on agent
traces. A judge you build yourself from `make_judge(instructions=...)` has no
registry version, so nothing records it.

Startup fails when the pin cannot be loaded. The error names the key, the
URI, and the exception. The loading identity needs `USE SCHEMA`, `EXECUTE`,
`CREATE FUNCTION`, and `MANAGE` on the prompt schema. Every deploy path
grants those to the app's service principal: `agentbricks deploy` grants
them upstream, and the Apps API paths (dedicated app and App Space) grant
them after the app exists and its service principal is known. Re-deploys
re-grant only missing privileges and recreate nothing; an app with no
service principal fails the deploy with a clear error instead of skipping
the grant.

`apx-agent doctor` reports each binding. A missing or unauthorized pin fails
the check when the workspace is configured. `--offline`, or doctor without
Databricks auth, records the pin and does not contact the registry. Online
doctor also checks the app principal's effective privileges on each bound
prompt schema: a missing privilege fails the check, and a grants listing the
checking identity cannot read warns instead. Deploy preflight runs the same
pin and grant checks on every backend, so a bad or unreachable pin fails the
deploy the way it fails doctor.

## Promotion is a pull request

Change the comment's version and review that diff. Nothing at runtime edits
the registry or the file. `open_prompt_pin_pr` in `apx_agent._prompt_pins`
rewrites an existing pin (it does not create a binding) and runs
`git checkout -b`, `git add agent.toml`, `git commit`, and `gh pr create`.
Re-running `agentbricks experimental prompts bind` rewrites the value and
drops the comment, so put the pin comment back after a rebind.

The dev UI's **Improve instructions** flow lands here too. When the optimized
agent's instructions come from a version pin (the single plain pin, or the
plain pin whose key is `instructions` — never a template pin), the candidate
response names that pin and the editor shows a **Promote** button. Promote is a separate, explicit click
after you review the candidate: it registers the winning text as a new
version of the *bound* prompt name (`mlflow.genai.register_prompt` with that
three-part name and the winner text only), then opens the pin-bump pull
request with `open_prompt_pin_pr`. Nothing auto-saves or auto-merges; the
served agent changes only when the pull request lands and the app redeploys.
With no pin there is no Promote button and nothing is registered — the
candidate goes to the editor exactly as before. A failed registration or
`git`/`gh` step reports the error and leaves `agent.toml` and the working
tree unchanged: the original branch is restored, and when the bump was
already committed the branch remains and the error names it. Aliases are
never followed or moved.

On the upstream `agentbricks deploy` path, Agent Bricks uses bound prompts to
grant the app's service principal registry access. The upstream command documents
`USE SCHEMA`, `EXECUTE`, `CREATE FUNCTION`, and `MANAGE` on the prompt's schema;
review those grants with your administrator. APX's `apps_api` deployment paths —
dedicated app and App Space — grant the same four privileges to the app's
service principal once the app exists, re-granting only what is missing on a
re-deploy. Online `apx-agent doctor` verifies the app principal holds them on
each bound schema and fails when one is missing.

## Regeneration and deploy preserve bindings

`agent.toml` is authored project configuration. APX scaffolding creates it only
when missing; re-materializing the project leaves an existing file unchanged.
Deploy staging copies the authored file byte for byte, including prompt
bindings and comments. The one-time `apx-agent agents migrate-agent-toml`
command refuses to overwrite an existing manifest.

`build_native_manifest` is a fresh-manifest compiler, not a merge API for an
existing file. Its generated text alone contains no hand-added bindings. Do
not replace your authored manifest with that output or delete `agent.toml` to
refresh it: a newly created manifest cannot recover deleted bindings. Use the
upstream CLI to edit bindings in place.

## #1351 live run record: 2026-12-08

The four checks deferred from #1247 ran live against the operator's workspace
(profile `fevm-classic-oauth`, U2M OAuth) with only `apx-1351-scratch-`
resources, each deleted afterward with a readback. Sanitized evidence:
[`docs/evidence/apx-eh3p-2026-12-08/`](../evidence/apx-eh3p-2026-12-08/README.md).
Packages: `apx-agent` 0.7.8.dev104+g5a470383f (commit `5a470383`),
`databricks-agentbricks` 0.12.0, `databricks-sdk` 0.146.0, `mlflow` 3.14.0.
No model was called anywhere.

- **Pinned load at startup — VERIFIED.** Two scratch prompts (one plain, one
  a `{{placeholder}}` template) registered in a scratch UC schema and pinned
  at `/1`. `load_pinned_prompts` and `apply_pinned_prompts` (default loader,
  the real registry) returned version 1 with the registered text; the plain
  pin replaced the agent's instructions; `apx.prompt.*` recorded. Inside two
  deployed scratch Apps (dedicated and App Space), the packaged lifespan
  loaded the same pins as each app's service principal (probe read back from
  the App logs, `readyz` 200). A pin on a nonexistent version raised
  `PromptLoadError` — no silent fallback.
- **`mlflow.linkedPrompts` stored — VERIFIED.** One real trace through
  `safe_span` (no LLM) in a scratch experiment: `mlflow.get_trace` and
  `search_traces` read back the `mlflow.linkedPrompts` tag naming both
  prompts at version 1, plus the `apx.prompt.*` tags and root-span
  attributes.
- **Grants and doctor — VERIFIED.** On the Apps API dedicated path the
  deploy granted the app SP exactly `USE SCHEMA`, `EXECUTE`,
  `CREATE FUNCTION`, `MANAGE` on the scratch schema (direct-assignment
  readback; the extra `READ_METADATA` in the effective set is inherited from
  the catalog, not granted by the deploy). Doctor: OK after the grant, FAIL
  naming the missing privilege after a revoke (restored afterward). On the
  App Space path a scratch space + app deployed and granted the same four;
  the first attempt stopped at space validation until the scratch space's own
  `ai-gateway` scope was set. Found defect: `apx-agent destroy` cannot tear
  down a space-deployed app — filed as #1356.
- **Promotion — PARTIAL.** `promote_instruction_pin` registered the winner
  as version 2 of the bound prompt in the real registry (read back; v1
  untouched); the pin bump, PR text, and git steps ran for real against a
  local bare remote; `open_prompt_pin_pr`'s failure path restored state as
  documented. Not exercised: the real `gh pr create` (a public side effect)
  and the optimizer's model-driven candidate generation (needs model
  serving). #1351 stays open for those two.

## #1350 live run record: 2026-12-09

The template-filling checks ran live against the operator's workspace
(profile `fevm-classic-oauth`, U2M OAuth) with only `apx_1350_scratch_`
resources, each deleted afterward with a readback. Packages: `apx-agent`
0.7.8.dev109+g687908495 (commit `68790849`), `databricks-agentbricks` 0.12.0,
`databricks-sdk` 0.146.0, `mlflow` 3.14.0. No model was called anywhere and
no app was deployed: the in-app lifespan probe from the #1351 run was not
repeated (the startup path exercised here is the same `apply_pinned_prompts`
the lifespan calls); local real-registry readbacks as the operator identity
stood in for it.

A scratch UC schema `<catalog>.apx_1350_scratch_<random>` held two prompts
registered with the real `mlflow.genai.register_prompt` against
`databricks-uc`: `apx_1350_writer` (template with `{{tone}}`, `{{task}}`,
and a single-brace `{json_example}` lookalike) and `apx_1350_plain`, each at
version 1, pinned in a scratch `agent.toml` (`instructions` → the template,
`note` → the plain prompt). The loader was the repo's default — the real
registry, no injected loader.

- **(a) Filled template becomes instructions — VERIFIED.** With
  `prompt_variables={"instructions": {"tone": "formal", "task": "..."}}`,
  `apply_pinned_prompts` set the agent's instructions to the filled text;
  `{json_example}` stayed byte-for-byte untouched; the loaded record kept the
  raw `template` and the `filled` text with `template_variables`
  `("tone", "task")` and `lookalikes` `("json_example",)`; `instruction_pin`
  reported the **unfilled** `/1` URI and version 1; the resolved-version
  trace tags recorded both pins at `/1`.
- **(b) Missing value — VERIFIED.** Omitting `task` failed startup with
  `PromptPinError: instructions: no value for placeholder(s) task of
  prompts:/…/1`.
- **(c) Extra and orphan variables — VERIFIED.** A `mood` value failed
  naming it ("are not placeholders of …"); a `ghost` key failed with
  "prompt_variables names ghost but no pinned prompt has that key".
- **(d) Doctor — VERIFIED.** Online with auth, the good case reported the
  template filled and applied as instructions (WARN only because the
  `{json_example}` lookalike warning fired, as designed); the missing case
  FAILed naming `task`; the extra case FAILed naming `mood`. Offline, the
  row reported SKIP ("registry not contacted") without contacting the
  registry.
- **(e) Promotion refused — VERIFIED.** `promote_instruction_pin` on the
  template pin raised before any side effect ("promotion would register
  filled text and strip its placeholder(s): tone, task"); the registry held
  no version 2 and the scratch git repo gained no branch.

Teardown: both prompts deleted (`delete_prompt_version` + `delete_prompt`,
`load_prompt` read back raising), the scratch schema deleted (`schemas.get`
raises), the scratch project dir removed, and a final sweep listed no
schema, prompt, or app with the scratch prefixes.
