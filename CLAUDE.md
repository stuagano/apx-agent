# apx-agent — working in this repo

apx-agent is infrastructure for building governed data agents on Databricks: you
declare an agent (a Python object or a `[tool.apx.agent]` block) and apx-agent
compiles it to a Databricks runtime, grounds it in Unity Catalog, runs its tools
under UC governance, and makes it observable. The same declaration scales from
one agent to a fleet: `sub_agents=[url]` and A2A let agents call each other
across apps, with identity passed through per hop — declared, never hand-wired.
Thesis: **declared, not wired** — for one agent and for many.

The Python package lives in `python/` (`src/apx_agent`). The TypeScript surface
has been retired, and the hub is folded into the `_apx` dev UI (#825).

## Two disciplines (apply to every change)

**Ponytail — don't over-engineer.** Pick the smallest approach that works.
Reuse an existing primitive, helper, or declared option before adding code.
Remove any abstraction, flag, or branch the tests don't exercise. Several of
these smells are enforced by the lint suite (no `.get(k, "")`, no `x or ""`, no
invented env defaults, no `object` annotations, no `tuple[...]` returns, no
skipped tests).

**Ctk — claim-vs-reality, read after write.** A change is not done because a
command exited 0. After producing or modifying anything, read it back and prove
it is real before you say it works:

- run the gate (`make check`) — it includes the `*_reality_ctk.py` tests;
- for an artifact a change writes, assert it is non-empty AND carries the wiring
  that makes it work, via `ctk.verify(Artifact(path, min_bytes=…, must_contain=…))`
  — not just `.exists()`;
- never report a green exit code as success without the read-back.

The `ctk` kit (`python/.ctk`, on the path via `pythonpath = [".ctk"]`) provides
`run`, `expect`, `Artifact`, `verify`, and `find_swallowed_exceptions`. It is
test-only and never ships in the wheel.

## The development loop

Looping is the connective tissue between the two disciplines and continuous
improvement. Each pass:

1. **Choose** the smallest in-scope change (Ponytail).
2. **Act** — make one bounded, reversible change.
3. **Verify** — `make check` and `pre-commit run --all-files`; read artifacts
   back with `ctk` (Ctk). Keep the change only if both stay green.
4. **Record** what changed and what's left; **repeat or stop** when the gate is
   green and there's no further measurable improvement.

Stop and ask before deleting code outside the change's scope, weakening or
skipping a test to get green, or any deploy / production / external action.

Worked loop scaffolds: [`docs/loops/README.md`](docs/loops/README.md) and the
global `loop-library` skill.

## Commands

```bash
make check                          # verify gate — runs the full pytest suite
cd python && uv run pytest          # same suite directly (2600+ tests)
cd python && uv run pytest -k NAME  # a subset while iterating
pre-commit run --all-files          # lint suite (.pre-commit-config.yaml)
```

`make check` is the read-after-write gate; run it before claiming a change works.

## Task Map

`python/src/apx_agent/cli.py` is ~18.9k lines. Never read it whole: grep
`def <name>` / `@main.command` / `@<group>.command`, then Read with
offset/limit around the hit. Click groups and command functions live in
cli.py; the heavy lifting lives in helper modules under
`python/src/apx_agent/`. Tests are flat in `python/tests/test_<area>.py`.

| Task | Open first |
| --- | --- |
| Find a CLI command | `cli.py` — grep `def <name>`; groups: `agents`, `traces`, `eval`, `uc`, `preview`, `supervisor`, `handoff`, `fleet`, `label`, `releases`, `canary`, `governance`, `memory`, `examples`, `mcp`, `resources`, `workflow` |
| Agent construction / wiring | `_agents.py`, `_wiring.py` (`setup_agent`), `_runtime_targets.py` (`compile_agent`), `_models.py`; tests `test_agents*.py`, `test_wiring.py` |
| Declared resources | `_resources.py`, `_agent_toml.py`; tests `test_resources.py`, `test_agent_toml.py` |
| Workflow spec / Omnigent plan compiler | `_workflow_spec.py`, `schemas/workflow_spec_v1.schema.json`; `workflow` group in cli.py; `docs/design/workflow-spec.md`; tests `test_workflow_spec.py`; example `python/examples/omnigent-workflow-spec/` |
| Omnigent approval/checkpoint bridge | `_omnigent_bridge.py`; `ApprovalStore.restore` in `_policy.py`; `docs/design/omnigent-bridge.md`; tests `test_omnigent_bridge.py`; example `python/examples/omnigent-expense-approval/` |
| Runtime targets | `docs/running/runtime-targets.md`, `_runtime_targets.py` |
| Deploy / releases | `agents deploy`, `_deploy_from_yaml` in cli.py; `_agentbricks_deploy.py`, `_apps_api_deploy.py`, `_deploy_state.py`; tests `test_*deploy*.py` |
| Doctor / diagnostics | `doctor`, `agents doctor`, `mcp doctor` in cli.py; `_doctor.py`, `_doctor_durable.py`; tests `test_doctor*.py` |
| Preview apps | `preview up/down/promote` in cli.py; `_preview.py`, `_preview_genie.py`, `_preview_lakebase.py`, `_preview_uc.py`; tests `test_preview*.py` |
| Genie | `genie.py`, `genie_trace.py`, `_genie_access.py`, `_genie_eval.py`, `_genie_harvest.py`, `_genie_scorers.py`, `_genie_space_as_code.py`; `resources genie*` and `eval genie-space` in cli.py; tests `test_genie*.py` |
| Eval | `eval` group in cli.py (`run`, `monitor`, `dataset`, `sweep`, `lint`, `test`, `chain`, `report`); tests `test_eval*.py` |
| Prompt pins / optimization | `_prompt_pins.py`, `_prompt_assembly.py`; tests `test_optimize_prompts*.py` |
| Memory / session store | `memory` group in cli.py; `_memory.py`, `_memory_lakebase.py`, `_memory_managed.py`, `_memory_tools.py`, `_memory_wiring.py`, `_composite_session.py`, `_session_state.py`, `_conversation_lakebase.py`, `_checkpoint_lakebase.py`; tests `test_memory*.py` |
| Tenant SQL tools | `_tenant_sql.py` (consumed by `sql_tools.py`, `_wiring.py`, `_doctor.py`, `_durable_agent.py`) |
| Traces | `traces` group in cli.py; `_trace_store.py` |
| MLflow tracing | `_mlflow_tracing.py`, `_inspection.py`; tests `test_mlflow_tracing.py`, `test_inspection.py` |
| Beads (work tracker) | `scripts/beads/beads.py`, `.github/workflows/beads-*.yml`; test `python/tests/test_beads_pr_ref.py` |
| Databricks SDK signatures | grep the installed SDK, never Read whole files: `grep -n "class .*Api\|def <name>" python/.venv/lib/python3.12/site-packages/databricks/sdk/service/{iam,catalog,sql,dashboards}.py`, then Read with offset/limit |
| Changelog entry | `CHANGELOG.md` `## [Unreleased]`: Read only the top ~40 lines |

## Searching and testing efficiently

- One scoped search, then open the hit:
  `grep -rn PATTERN python/src/apx_agent --include='*.py'`. Find paths with
  `git ls-files | grep NAME` instead of guessing them.
- Iterate on the narrowest test:
  `cd python && uv run pytest -q tests/test_<area>.py -x`.
- `make check` (full suite, ~10 min) is the final gate: run it once, in the
  background, and read the log. The mlflow "Flushing the async trace logging
  queue" lines at exit are noise.
- Check CI once with `gh pr checks <n>` (no `--watch`), or run the watch in
  the background.

Managed-state live probes are opt-in and require operator-owned disposable
resources/identities; see `docs/design/managed-state-contract-map.md` for the
#855 residual runbook. Unconfigured/skipped probes and local SDK-transport
checks are **not** live evidence. Never deploy or enable recovery/retention
merely to satisfy a probe's acceptance record.

## Platform alignment (local only)

Before building auth / identity / deploy surfaces, check
`docs/platform-alignment.internal.md` — a gitignored, local-only map of which
layers to build toward the platform vs. own in apx. Not in the repo; create it
if missing.

For the A2A trust boundary across agent hops, see
[`docs/design/a2a-trust-model.md`](docs/design/a2a-trust-model.md): trust is
per-hop user OBO; SP-to-SP CAN_USE is infra reachability, not access control.

## Agent skills

### Issue tracker

GitHub Issues on `stuagano/apx-agent` (public). See `docs/agent-skills/issue-tracker.md`.

### Triage labels

The five default roles: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agent-skills/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` + `docs/adr/` at the repo root, created lazily. See `docs/agent-skills/domain.md`.
