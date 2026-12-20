# Hand off to a Databricks supervisor

A team that built its agent in its own framework — and calls Genie spaces
from it — can see what a Databricks supervisor built from the same Genie
spaces would look like, and measure it against the current agent on the
same evals, before changing anything. Three commands, one loop:

```bash
apx-agent handoff plan                              # dry run: what would be built
apx-agent handoff generate --create                 # create the supervisor + tools
apx-agent handoff compare main.evals.genie \
  --supervisor <id> --current-url https://<your-app-url>
```

apx stays the glue: there is no auto-cutover, no traffic shifting, and no
second deploy system. The current agent keeps serving exactly as it did.

> **Naming.** `HandoffAgent` ([routing](../agents/routing.md)) is apx's
> *local* peer-transfer pattern — the conversation moves between agents
> inside one application. This page is about handing *orchestration* to a
> Databricks supervisor that runs in the workspace and routes across Genie
> spaces and sub-agents. The two are unrelated mechanisms that happen to
> share a word.

## plan — see it before you build it

`handoff plan` starts from the same inventory `apx-agent doctor` checks:
every statically declared Genie space, from `agent.toml` `genie_agent`
bindings, the Python factories (`genie_tool`, `genie_query_tool`,
`genie_agent_tool`), `DataAgent(genie_space=...)`, and YAML `type: genie`
entries. For each space it reads the live title and description and prints
one `genie_space` tool per space — the supervisor routes on descriptions,
so a space with an empty description is flagged and given a proposed one,
marked `PROPOSED`. Genie One bindings are workspace-wide: they have no
single space and are listed as not hand-off-able as a space tool. Space IDs
that are not statically resolvable (an unset `$VAR`) are listed, not
guessed.

The plan also prints the supervisor `generate` would create — display
name, description, and routing instructions built from the spaces — and
runs the [Genie access checks](../evaluate/genie.md) for **the invoking
user**, so a space the supervisor's caller could not run is visible before
anything exists. The plan reads only; it creates nothing.

## generate — create the supervisor and its tools

`handoff generate` without `--create` is the same dry run. With `--create`
it:

1. Creates the supervisor (or reuses `supervisor_id` from
   `[tool.apx.deploy]` in `pyproject.toml` when set). A newly created ID is
   saved back to `pyproject.toml` the way `supervisor create` saves it.
2. Syncs one `genie_space` tool per space. Tool IDs are stable slugs, so
   re-running is idempotent: missing tools are created, changed
   descriptions are updated in place, and **nothing is ever deleted** — a
   tool ID that collides with a different space is reported as a conflict
   to resolve in the Databricks UI.

`--keep-agent` adds the current agent as one more sub-agent through the
existing `publish_to_supervisor` (it must be a deployed App), so
capabilities that are not Genie stay reachable while you compare.

Nothing is written to `agent.toml`, and no `agent.toml` keys are added. If
the installed `databricks-sdk` predates the supervisor `genie_space` tool
type, `generate` fails with an upgrade message instead of half-creating
anything.

## compare — measure both on the same evals

`handoff compare` scores one dataset against two targets and prints one
report. The dataset is a local eval file or a Unity Catalog eval dataset —
for example real Genie turns harvested with
[`eval dataset add --from-traces --genie`](../evaluate/genie.md). Both
targets answer the identical records with independent conversations, and
the report states which identity each target ran as.

- **The current agent, framework-agnostic.** `--current-url URL` drives a
  deployed App or endpoint with the same token resolution as
  `eval run --endpoint-url`. `--current-callable pkg.module:fn` calls any
  Python callable that takes the question and returns text or a mapping —
  no framework adapter. A mapping may carry the Genie fields (`sql`,
  `outcome`, `columns`, `row_count`, `space_id`, `answer`); that is how a
  non-apx agent makes its Genie turns assessable.
- **The supervisor.** `--supervisor ID` (or the saved `supervisor_id`).
  The serving endpoint is resolved from the supervisor record and verified
  before scoring; a supervisor that cannot be invoked fails the command
  with a clear message rather than scoring nothing.

Scoring uses the Genie scorers (SQL executes, result matches, declared
tables only, outcome class) plus the default judge scorers, selectable
like `eval run` (`--no-genie-scorers`, `--no-default-scorers`,
`--judge-model`). A supervisor's Genie calls carry no `apx.genie.*` trace
tags, so the scorers can only read the evidence the response itself
carries — where it carries none, that scorer is **not assessed** for that
target, and the report counts it as not assessed, never as a pass or a
fail.

The report is side by side, as a table or `--format json`:

- per-scorer pass rate for each target, with not-assessed counts;
- latency p50 / p95, and outcome classes (answered / clarification /
  error);
- a plain verdict line per scorer (which target did better, or why they
  cannot be compared), with a small-sample flag when fewer than ten rows
  were assessed;
- the regressions: records the current agent passed and the supervisor
  failed, listed with the question and each side's SQL and result shape —
  never row values.

With `--experiment`, both runs are logged to one MLflow experiment, tagged
`apx.handoff.role=current|supervisor` and with the dataset version, so
they can be compared in the MLflow UI.

### Parity mode — compare a source supervisor with its migration

`--parity` retargets the same command at a migration: the *supervisor* is
the source Supervisor Agent and the *current agent* is the migrated
apx-agent app or local dev server (`--current-url`, or
`--current-callable` for in-process iteration). It is also reachable as
`apx-agent migrate parity DATASET --supervisor ID --current-url URL`, an
alias for `handoff compare --parity`. Comparing is read-only toward the
source — only its serving endpoint is invoked, with the same invocation
path the default mode uses.

In parity mode the cases carry expectations that are checked
deterministically, not with a judge, so scorer bundles and `--experiment`
do not apply:

- `question` — one turn, or `turns` — the case's turns in order. A
  multi-turn case runs as one conversation per target: every turn is sent
  with the answers so far.
- `route` — which route the case exercises (default `default`).
- `forbidden` — substrings that must not appear in the answer.
- `expected_tools` — tool names that must be called, read best-effort from
  each target's response payload (Responses-API `function_call` items,
  OpenAI-style `tool_calls`, or a name paired with `arguments`).

A case passes for a target when the target answered without error, no
forbidden substring appeared, and every expected tool was called. The
report is a per-route table — pass rate and p50/p95 latency per target —
with the counts of regressed (source passed, migrated failed), fixed
(source failed, migrated passed) and both-fail cases, followed by a
per-case diff naming each violated expectation and showing both answers.
`--format json` carries the same report as JSON.

## What carries over, and what does not

Carries over to the supervisor:

- the Genie spaces themselves — same data, same semantics, same UC grants;
- their descriptions, which become the routing signal (this is why empty
  descriptions are flagged);
- your eval datasets, the Genie harvest, and the Genie scorers — compare
  reuses them unchanged.

Does not carry over:

- custom Python tools, apx composition (`SequentialAgent`, `RouterAgent`,
  …), typed input/output contracts, and apx guards — they stay with the
  current agent. `--keep-agent` keeps them reachable as one more sub-agent
  during the comparison;
- the agent's instructions and orchestration logic — the supervisor gets
  routing instructions generated from the spaces, which you can override
  with `--instructions` at generate time.

## Identity

Each target runs as the identity you invoke it with: the URL target as the
resolved token's identity, a callable as the local process, and the
supervisor as the calling user of the workspace client — the report states
each. Per [the A2A trust model](../design/a2a-trust-model.md), identity is
per-hop user OBO: the supervisor's Genie calls run under the calling user's
Unity Catalog grants, not a service principal's — so **every caller needs
the access the plan prints**: `CAN RUN` on each space, `CAN USE` on its
warehouse, and read access to the space's tables and volumes. A space the
callers cannot run is not a routing problem; fix the grants first, the way
[`apx-agent doctor --online`](../evaluate/genie.md) reports them.
