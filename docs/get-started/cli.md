# CLI reference

`apx-agent` is the command-line wrapper. Every command maps to a single library primitive — the CLI is ergonomics, not logic.

For a first evaluation, start with [Evaluate your agent](../evaluate/overview.md).
Use `eval run` for scored cases, `eval run --fixtures` for typed step checks,
and `eval sweep` to compare models. `eval run` uses the configured project
model unless `--model` is supplied. The commands below are the full reference.

```bash
apx-agent generate "an agent that answers questions about X"  # natural language -> a real project
apx-agent agents scaffold my_agent          # flags/wizard -> a real, editable Apps project directory
cd my_agent && uv sync
apx-agent agents run               # uvicorn against an existing project directory
apx-agent uc publish --dry-run     # preview UC function registrations
apx-agent uc publish               # actually register
apx-agent tools list --format json  # discover governed tools (UC functions, UC MCP services, Genie spaces) + your grants
apx-agent agents deploy --target apps               # Databricks Apps; native projects use Agent Bricks; records it in the agent registry
apx-agent agents advertise --description "Handles X for users asking about Y"
apx-agent supervisor add --app my-agent-app --supervisor sa-12345
apx-agent uc mcp-config --host https://workspace.cloud.databricks.com
apx-agent eval run evalset.jsonl --model databricks-claude-sonnet-4-6
apx-agent eval run chain-cases.json --fixtures  # typed step checks using recorded tool results
apx-agent eval dataset add main.evals.support evalset.jsonl --from-traces --labeled  # build a UC eval dataset
apx-agent eval run main.evals.support  # score a UC eval dataset; the run records its digest
apx-agent eval sweep evalset.jsonl --model endpoint-a --model endpoint-b  # compare quality, latency, estimated LLM cost
apx-agent eval monitor start --sample-rate 0.1 --warehouse-id <id>  # Beta: score sampled production traces with the aligned judge
apx-agent eval monitor status               # registered scorers, sample rate, filter, monitoring warehouse
apx-agent eval monitor stop                 # sample rate 0; keeps the judge and existing assessments
apx-agent agents logs --app my-app --profile prod   # Databricks Apps logs (via the CLI)
apx-agent agents describe                   # introspect tools, sub-agents, declared resources
apx-agent eval lint                         # static checks: instructions, docstrings, env vars, model names
apx-agent eval test --prompt "what's the lineage?"  # local smoke test against a sample prompt
apx-agent traces list --agent customer_triage       # recent MLflow traces, filtered by apx.* attrs
apx-agent traces feedback tr-123 --name domain_quality --value 4 \
          --comment "Correct answer, weak rationale" --source review-app \
          --idempotency-key review-row-123 --evidence screenshot_uri=s3://bucket/review.png
apx-agent traces feedback-view tr-123 --format json  # trace tags + normalized assessments
apx-agent agents list                       # discover deployed apx-agents via UC tag scan
apx-agent traces export --table main.agents.traces --hours 24    # MLflow traces → Delta
apx-agent uc topology --format mermaid > topology.mmd            # multi-agent graph
apx-agent eval chain evalset.jsonl --model X --experiment /Users/me/...  # per-prompt sub-agent coverage
# hot-swap and canary work on Bundle (responses_agent) projects, which carry a databricks.yml
apx-agent agents hot-swap --target apps --llm-endpoint databricks-claude-opus-4-7 --profile prod  # change the LLM endpoint of a deployed App
apx-agent canary deploy --target apps --canary-version v42 --profile prod   # second App as a canary
apx-agent canary analyze --target apps --canary-version v42 --hours 24    # per-version requests / errors / latency
apx-agent releases history --app-name my-app --profile prod   # native App deployment history
apx-agent releases rollback --app-name my-app --deployment-id <exact-id> --profile prod
apx-agent canary status --target apps --profile prod   # recorded @prod + latest canary
apx-agent canary history --profile prod                # recorded UC Apps release ledger
apx-agent canary history --profile prod --json         # structured metadata for automation
apx-agent canary promote --target apps --canary-version v42 --profile prod
apx-agent canary rollback --target apps --to-version 41 --profile prod
# judge alignment loop — collect SME labels, then align the BYO LLM judge
# step 1: register a judge with make_judge().register() against the agent's experiment
# step 2: open the labeling session (experiment auto-resolved from the apx.mlflow.experiment_id UC tag set at deploy)
apx-agent label start --uc-name cat.sch.my_agent --judge domain_quality --scale 1-5 --assignee sme@co.com
                                        # prints Review App URL + run-id; SMEs label out-of-band
# step 3: align the judge once labeling is complete (requires: pip install 'apx-agent[align]')
apx-agent label align --uc-name cat.sch.my_agent --judge domain_quality --run <run-id>
# for cross-environment or multi-deploy setups where runtime traces land in a different experiment,
# override the auto-resolved experiment with --experiment <mlflow-experiment-id>
apx-agent label start --uc-name cat.sch.my_agent --judge domain_quality --scale 1-5 --experiment 123456789
apx-agent governance violations --hours 24       # recent reject/redact decisions from the UC table
apx-agent governance status --agent customer_triage  # session posture via Guardrails get_agent_compliance
apx-agent memory recall --principal-id user:alice --query "notification preferences"  # semantic recall
apx-agent memory remember --principal-id user:alice --content "..." --importance 0.8
apx-agent examples find --agent-id triage --query "why is my bill high?" -k 5
apx-agent examples save --agent-id triage --input "..." --output "..." --score 0.9
apx-agent migrate export-supervisor <supervisor-agent-id> --profile <profile>  # read-only, GET-only capture of a Supervisor Agent (#1514); see docs/design/migrate-export-format.md
apx-agent migrate export-ka --ka <ka-id> --output ka.json   # read-only export of a Knowledge Assistant: description, instructions, examples, knowledge sources (each classified as files/index/file_table)
apx-agent migrate export-ka --supervisor <supervisor-id> --output ka.json   # export the Knowledge Assistant tool attached to a Supervisor Agent
apx-agent migrate ka-to-genie --ka <ka-id> --warehouse <warehouse-id>   # dry run: plan the Genie Agent (Agent mode) over the KA's volumes, plus Vector Search tools for index sources, with grounding rules
apx-agent migrate ka-to-genie --from ka.json --create   # create the Genie Agent from a saved export (dry run by default; --create is the only step that writes)
apx-agent migrate plan supervisor.export.json --warehouse <warehouse-id>   # offline tool mapping from a saved export: mapping.json + mapping.md + instructions.md; exits 2 with a blocker list when a tool type needs a decision; see docs/design/migrate-plan-format.md
apx-agent migrate apply mapping.json --project my-agent   # offline: write a reviewed plan into an apx scaffold (instructions, [[tools]] bindings, generated document tools, user-auth scopes, turn limit); idempotent; refuses a plan with unresolved blockers; see docs/design/migrate-plan-format.md
apx-agent migrate check <project-dir> --plan mapping.json   # static acceptance checks on a migrated project: every planned tool bound, instructions use the new tool ids, auth scopes set, runtime pin present; exits 1 on failure, WARN for items needing a human look
```

## Native App release snapshots

`releases history --app-name NAME --profile PROFILE [--json]` reads native
Databricks Apps deployment history, independently of the Bundle UC manifest
ledger. It shows exact deployment IDs, the active ID reported by the App,
deployment state/mode, and packaged-source snapshot paths. Latest does not imply
active. Metadata omits command/environment values; history and active-ID reads
are not atomic and do not prove runtime health.

`releases rollback --app-name NAME --deployment-id EXACT --profile PROFILE
[--json]` authorizes a same-App deployment from that exact successful `SNAPSHOT`
release's packaged-source path, then verifies the new deployment is active. It
never falls back to the original mutable source directory. The existing App's
current governance remains in effect; this is not a historical permissions
restore. The selected release's command/environment overrides are replayed only
within that same App and are not printed.

This restores an **exact packaged-source snapshot**, not an immutable installed
runtime or dependencies: dependencies may be reinstalled. **Cross-App promotion
is unsupported** because packaged source/configuration may embed stage identity
or environment settings. Use the same-App rollback command only for the named
App; it does not copy identity, resources, or permissions to another App.

## Bundle Apps release lifecycle

Hot-swap and canary commands apply to **Bundle (`responses_agent`) projects**
with a `databricks.yml`, not native Agent Bricks deployments. Configure
`registered_model` in `[tool.apx.deploy]` (or a non-placeholder catalog and
schema) for the UC Apps manifest ledger.

`canary history` lists recorded Apps releases newest first: UC version, App name,
role, aliases, git SHA, Bundle target, dirty-tree flag, and lockfile SHA-256.
`--profile` selects registry credentials; `--json` emits one object with
`ok`, `target`, `uc_name`, `releases`, and a `caveat` (or `ok:false` and `error`
on read failure). Missing historical tags are `null`, not inferred values.

`canary promote --canary-version v42` selects the latest recorded canary manifest
for the exact App derived from that deploy label. A missing label fails before
prod deploy or canary teardown. Promote and `rollback --to-version <UC-version>`
require a clean checkout at the recorded commit, then **rebuild and redeploy**
prod; they do not restore an immutable executable. The recorded git SHA does
not pin external resources or prove runtime equivalence.

History and status describe recorded UC metadata, **not actual live runtime or
health**. UC tags and aliases can change, and manifest registration can fail
independently of an App deployment. Check the App's status, logs, and readiness
separately. Apps canaries are separate App URLs; `--traffic` is a recorded hint,
not platform traffic routing.

Trace feedback commands require the `eval` extra and use the active MLflow tracking configuration. See [Trace-linked human feedback](../evaluate/overview.md#trace-linked-human-feedback) for the external-review workflow, authentication expectations, and idempotency behavior.

Commands that load the agent accept `--module module:variable` to point at the agent (defaults to `agent:agent`): the `agents run`, `agents deploy`, `agents describe`, `agents publish`, and `agents advertise` commands; the `uc publish` / `uc mcp-config` commands; and the `eval run` / `eval sweep` / `eval lint` / `eval test` / `eval chain` commands. (Commands like `agents scaffold` and the `agents pull-comments` / `agents migrate-to-okf` / `agents refresh-schema` OKF commands don't take `--module`.)

A worked example exercising the full surface — `@tool(uc=...)`, `genie_tool`, `vector_search_tool`, `sql`-style tools, and `HandoffAgent` routing — lives in [`python/examples/customer_triage/`](../../python/examples/customer_triage/). Read its README for the end-to-end flow from scaffold to deploy to publish.
