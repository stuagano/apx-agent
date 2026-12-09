# Preview environments

Every git branch or pull request can get its own throwaway copy of the agent
app: `apx-agent preview up` deploys it under a derived name, `apx-agent
preview down` removes it. The same commands run on your laptop and from CI —
the scaffolded `preview-env.yml` GitHub workflow calls them on PR open /
update / close.

```bash
apx-agent preview up --branch feature/catalog-fix --profile my-profile
# → deploys a preview app named e.g. my-agent-feature-catalog-fix

apx-agent preview down --branch feature/catalog-fix --profile my-profile
# → deletes it (idempotent; session and memory stores are preserved)
```

With a pull-request number the name is shorter and CI-friendly:

```bash
apx-agent preview up --pr 42 --profile my-profile     # app: pr-42
apx-agent preview down --pr 42 --profile my-profile
```

`--branch` defaults to `$GITHUB_HEAD_REF` (set by GitHub Actions for pull
requests), then to the current git branch. `preview up --dry-run` prints the
derived name, the deploy-state path, the upload path, and the planned steps
without touching the workspace; `--json-output` makes the same plan (and the
teardown result) machine-readable.

## Naming

Names stay inside the Databricks Apps limit: at most 30 characters, lowercase
letters, digits and hyphens.

- `pr-<n>` when `--pr` is given.
- Otherwise `<app[:12]>-<slug>`, where the slug is the branch lowercased with
  every run of non-alphanumerics collapsed to a single hyphen and hyphens
  trimmed.
- When the slug does not fit, it is truncated and a short stable hash of the
  full branch name is appended — two long branches that share a prefix get
  different names, and the same branch always gets the same name.

## Ownership: the preview marker

`preview up` stamps every app it creates with a description prefix:

```
[apx-preview branch=<slug>] <base description>
```

The marker is the ownership contract:

- `preview up` **refuses to overwrite** an existing app of the derived name
  when the app does not carry the marker — a production app that happens to
  collide is never touched. Re-running `up` over an app that does carry the
  marker is a normal redeploy.
- `preview down` **refuses to delete** an app without the marker, and is
  idempotent: when the app is already gone — or still being deleted from an
  earlier `down`, when the Apps API briefly keeps returning it — it clears
  any leftover deploy state and reports "nothing to do" with exit code 0.

`preview up` records the preview app in the shared workspace agent registry
(`<catalog>.apx.agent_registry` and `<catalog>.apx.agent_tools`), creating
the schema on first use. `preview down` removes the preview app's rows from
both tables again. The shared `<catalog>.apx` schema and its tables are
never dropped — other agents may be recorded there — and a second `down`
(rows or tables already gone) still exits 0; a registry cleanup failure
warns without failing the teardown. (Recording may warn and skip its
default table tags on a transient warehouse `RESOURCE_EXHAUSTED`; the rows
are still written.)

## Which deploy path runs

`preview` follows the same routing as `agents deploy` (see
[overview.md](overview.md#which-deploy-path-runs)):

| Project shape | Preview support |
|---|---|
| `[tool.apx.deploy] backend = "apps_api"` (dedicated or App Space) | ✅ deploys under the derived name; upload path, deploy state, Runtime Store and tracing experiment all follow it |
| Bundle project (`databricks.yml`) | ✅ writes a throwaway `preview-<slug>` target that overrides the app name, deploys it, and restores `databricks.yml` byte-for-byte afterwards — committed files never change |
| Agent Bricks (native) — durable project without `backend = "apps_api"` and without a Bundle App Space | ❌ fails before any workspace call: the app name cannot be overridden there |

Everything keyed off the app name follows the preview name on the Apps API
path: the workspace upload path
(`/Workspace/Users/<you>/apx_deployments/<preview>`), deploy state at
`/Shared/apx-agent/<preview>/_state/<target>.json`, the Runtime Store, and
the tracing experiment. A plain `agents deploy` is unchanged — there is still
no way to rename an app outside `preview`.

## Env injection

The preview app always receives:

- `APX_PREVIEW=1`
- `APX_PREVIEW_BRANCH=<slug>`

plus any caller pairs from repeatable `--env KEY=VALUE` (for example catalog
or schema overrides that later stages will use). `--env` can never override
the generated names: `APX_PREVIEW` / `APX_PREVIEW_BRANCH` are rejected up
front, and collisions with deploy-generated names (`APX_MODEL`,
`AGENT_MEMORY_STORE`, …) fail the deploy as they do for `agents deploy`.

## Managed stores are shared, not copied

A preview **never creates a new managed memory store or session store**.
Store names derive from the agent declaration, and provisioning is
get-or-create, so every preview of a project binds the same base stores; the
deploy grants each preview app's service principal access to them. This keeps
previews free against the documented workspace cap of 50 managed memory
stores.

Stage 1 does not isolate preview data inside those stores: managed memory
namespaces are a config-level setting (not injectable per deploy), and the
session store keys by conversation id with no prefix seam, so a preview
shares memory and session scope with the base deployment. Data declared in
Lakebase *is* isolated per preview — see the next section — declared Genie
spaces get a per-preview copy, and declared UC tables get per-preview schema
clones (both below).

`preview up` warns during preflight when the derived name was truncated and —
best-effort — when the workspace is near the managed-memory-store cap
(doctor's existing capacity check covers the same ground for normal deploys).

## Lakebase data branches

A project that declares Lakebase data gets one **copy-on-write data branch**
per preview, so the preview can write freely without touching the base
deployment's data. The declaration forms are:

- `lakebase_instance` resource specs on tools in `agent.py`
  (`ResourceSpec("lakebase_instance", "<project>")`) — read statically, never
  imported;
- `memory=` / `session=` stores of `type = "lakebase"` on the agent (the
  conversation store derives from `session=`);
- an explicit `[tool.apx.preview] lakebase_projects = ["<project>", ...]`
  list, which also names the project when the store declarations can't.

With none of these present, `preview up` skips Lakebase silently (an
informational plan/log line) and makes no postgres API calls. With Lakebase
stores declared but no project named, the plan says so and points at
`lakebase_projects` — apx never guesses a project.

**Lifecycle.** `preview up` creates the branch *before* the app rolls out, so
the app starts already bound to it. The branch id derives from the preview
slug (`preview-<slug>`, at most 63 characters, lowercase letters, digits and
hyphens, with the same stable-hash truncation rule as the app name), and the
source is the project's default branch. Re-running `preview up` for the same
branch reuses the existing data branch — never a second one — and refreshes
its TTL. `preview down` deletes the branch: it tolerates an already-deleted
branch, still runs when the preview app is already gone, and refuses to touch
a default or protected branch. The TTL is only a backstop for forgotten
previews.

**TTL.** Branches expire. The default is **24h** (suited to CI); override per
run with `--branch-ttl 36h` or per project:

```toml
[tool.apx.preview]
branch_ttl = "36h"                # --branch-ttl wins when both are set
lakebase_projects = ["orders-db"]
```

The Lakebase platform caps a branch TTL at **30 days**; anything longer
(`--branch-ttl 31d`) is rejected up front with the limit named.

**Binding.** Declared stores that read their host from an env reference
(`host = "${LAKEBASE_HOST}"`) are re-pointed at the branch: `preview up`
injects the branch's read-write endpoint host into that env var through the
same env path as `APX_PREVIEW` (ahead of caller `--env` pairs). A store with a
literal host string cannot be rebound — the plan and the run log call it out,
and it keeps pointing at the base Lakebase.

**Dry run.** `preview up --dry-run` prints the planned branch id, the source
(the project's default branch), the TTL, and the env vars it will bind —
still with no postgres or other workspace calls. `preview down --dry-run`
lists the branch delete step.

**Permissions.** The identity running `preview up` / `preview down` (your CLI
profile locally, the CI service principal in the workflow) must be able to
read the Lakebase project and to create and delete branches in it, and the
preview app's service principal keeps its usual Lakebase access. `apx-agent
doctor` reports this: it warns when the installed SDK has no `postgres` API
and, when online, probes that the identity can read each declared project.

## Genie space copies

A project that declares Genie spaces as code gets **one copy per declared
file** for each preview, so a branch that changes a space definition can be
tested without touching main's space:

```toml
[tool.apx.preview]
genie_spaces = ["genie/sales.yml"]
```

Each entry is a [Genie as code](genie-agents-as-code.md) file. `preview up`
creates the copy *before* the app rolls out, titled `<title> [preview
<slug>]`, carrying the file's `serialized_space` — with its data sources
(tables and metric views) rewritten to the preview's clones when
`--clone-tables` is on, main's tables otherwise. The committed file and its
`deployments` are never touched, and re-running `preview up` reuses the copy
found by that exact title, updating its data sources in place when the clone
map changed. With no `genie_spaces` entries the provider skips silently and
makes no Genie calls.

**Binding.** The preview app is bound to the copies, never to main:

- The genie factories (`genie_tool`, `genie_query_tool`, `genie_agent_tool`)
  read `APX_GENIE_SPACE_OVERRIDES` — a JSON map of main's space id to the
  copy id — at import time inside the preview app. A factory called with a
  literal id, or one that reads a `GENIE_SPACE_ID`-style env var, calls the
  copy.
- `agent.toml` `[[tools]]` `genie_agent` bindings take their `space_id` from
  the file, so the same map is staged into `agent.toml` for the deploy only
  and the file is restored byte-for-byte afterwards (the same contract as
  the throwaway bundle target).

**Grants.** After the preview app exists, its service principal gets any
missing `CAN RUN` on each copy and `CAN USE` on the copy's warehouse, for
`auth = "app"` bindings only — the same helper Apps API deploy uses,
re-granting only what is missing. Tables and volumes are never granted; the
exact `GRANT` statements are printed. `auth = "user"` bindings and the
factory tools get no app-principal grant (every caller needs their own
access, as for the base deployment).

**Teardown.** `preview down` deletes the copies by id through
`resources genie-space delete`: it refuses any space whose title lacks the
`[preview <slug>]` marker (main's space is never deleted), tolerates an
already-deleted copy, and still runs when the preview app is already gone.

## Unity Catalog schema clones

Even with an isolated app, a data branch and Genie copies, a preview that
reads declared UC tables reads **main's** tables. Opt in to per-preview
clones with `--clone-tables` (or make it the project default):

```toml
[tool.apx.preview]
clone_tables = true
warehouse_id = "0123456789abcdef"  # runs the clone SQL; a declared Genie file's warehouse_id is the fallback
uc_tables = ["main.sales.orders"]  # optional include list
```

The tables cloned are the `uc_table` resource specs read statically from
`agent.py` (never imported) plus the `uc_tables` include list. For each
source schema, `preview up` creates a clone schema in the same catalog —
`<schema>__<slug>`, letters, digits and underscores, capped at 128
characters with the same stable-hash truncation rule as the app name —
stamped at creation with the `[apx-preview branch=<slug>]` comment marker,
and clones each declared table into it:

- **shallow** by default (`CREATE TABLE ... SHALLOW CLONE`);
- **deep** with `--clone-mode deep`. A deep clone whose estimated size (the
  summed `DESCRIBE DETAIL` bytes of main's tables) exceeds
  `[tool.apx.preview] deep_clone_confirm_bytes` (default **10 GiB**) stops
  and asks for `--yes`.

**Lifecycle.** The schema and clones are created before the app rolls out,
so the preview app starts already bound. Re-running `preview up` reuses a
schema that carries the marker, **refuses** an unmarked one (someone else's
schema is never adopted), and keeps tables that are already cloned — an
existing clone is never re-cloned; `preview down` + `up` refreshes it.
Views, and anything that is not a table in the source schema (functions,
volumes, models), are skipped with a reason; a table that fails to clone
keeps main's identifier and is reported — `--strict` fails the run instead.
Main's tables are only ever read.

**Binding.** The preview app gets `APX_UC_TABLE_OVERRIDES` — a JSON map of
main's table to its clone — and, when every declared table shares one
catalog.schema, `APX_CATALOG` / `APX_SCHEMA` pointing at the clone schema
(the scaffold convention). Tools that build SQL from a hard-coded
three-level name honor the map through
`apx_agent.catalog.apply_table_override`; code that reads neither the map
nor the env pair keeps reading main. Declared Genie space copies are
rewritten to the clones (tables and metric views; a reused copy is updated
in place), so the preview's Genie answers come from cloned data too.

**Grants.** After the preview app exists, `preview up` prints the exact
`GRANT USE CATALOG` / `USE SCHEMA` / `SELECT` statements its service
principal needs on the clones — never on main — and applies them only with
`--apply-grants`, as the invoking user, one outcome per statement. Nothing
is granted automatically and there is no prompt, so CI and `--json-output`
are safe.

**Teardown.** `preview down` drops each clone schema (`DROP SCHEMA ...
CASCADE`) after the Genie copies are deleted — providers tear down in
reverse order. Only a schema carrying this slug's marker is dropped; an
already-dropped schema is tolerated (a second `down`, or `down` with the app
gone, succeeds); an unmarked schema is refused. Cloned data is never
promoted — `preview promote` moves no data.

**Dry run.** `preview up --dry-run` prints the planned schema names, tables,
clone mode, the Genie rewrite, the bind env and the grants; `preview down
--dry-run` lists the drops. Neither makes workspace or SQL calls.

## Pinned prompts on a branch

When the branch changes the instructions of a prompt-pinned agent
(`[experimental.prompts]` with an exact `prompts:/name/<version>` pin),
`preview up` loads the pinned template, and when it differs from the branch's
literal `instructions=` in `agent.py`, registers the branch text as a **new
numbered version** of the same prompt and pins only the preview deploy to it
(`APX_PROMPT_PINS`, read at app startup). The committed pin stands, an alias
is never created or followed, and a registration or load failure fails the
preview loudly — a silently unpinned preview would test the wrong prompt.
Non-literal instructions and template pins (`{{ }}` placeholders) keep the
committed pin. A pin whose only placeholder-looking text is single-brace
`{name}` is plain text to APX and overrides like any other plain pin.

## Promote on merge

```bash
apx-agent preview promote --pr 42 --profile ci
apx-agent preview promote --pr 42 --profile ci --dry-run   # plan only; no workspace, git, or gh calls
```

`preview promote` is the merge-time half of the loop — the workflow runs it
for merged PRs, before `preview down`:

- Each declared space-as-code file is pushed to **main's recorded space**,
  updated in place using the id recorded under `deployments` for the target
  host — never a title match, never a create, never a delete. A missing (or
  stale) recorded id fails clearly.
- Changed pinned instructions are registered as a new numbered version of
  the bound prompt and a **pin-bump pull request** is opened (or updated)
  through the prompt-pin flow — opened, never merged.
- A PR closed without merging is a no-op (`gh pr view` verifies the merge
  state first; unverifiable refuses to promote).
- Preview data is never promoted: no rows, conversations, memories, Lakebase
  branches, or UC clones move anywhere.

## CI: the preview-env.yml workflow

`apx-agent agents scaffold --target apps` writes
`.github/workflows/preview-env.yml` alongside the other CI templates:

- on `pull_request` **opened / synchronize / reopened** it runs
  `apx-agent preview up --pr <n> --profile ci --yes` and comments the preview
  URL on the PR;
- on `pull_request` **closed** + **merged** it runs
  `apx-agent preview promote --pr <n> --profile ci`, then
  `apx-agent preview down --pr <n> --profile ci --yes` (teardown runs even
  when promote fails, so a failed promote never leaks a preview);
- on `pull_request` **closed** without a merge it runs only `preview down`;
- a per-PR concurrency group (`preview-<number>`) serializes updates.

The workflow writes a `[ci]` CLI profile from the same service-principal
secret contract as the other templates — the staging set:

- `DATABRICKS_HOST_STAGING`
- `DATABRICKS_CLIENT_ID_STAGING`
- `DATABRICKS_CLIENT_SECRET_STAGING`

plus the automatic `GITHUB_TOKEN` for the PR comment and the pin-bump PR (the
workflow requests `contents: write` so promote can push the pin-bump branch).
See [deploy-cicd.md](../deploy-cicd.md) for how to create the service
principal and set the secrets.

## Out of scope

- Cloning anything but tables: views, functions, volumes, models and other
  securables are reported as skipped, never cloned. Cross-catalog and
  cross-workspace clones are out of scope.
- Promoting preview data — rows, conversations, memories, UC clones — which
  is never promoted.
- Migrating data between Lakebase branches; a preview branch starts as a
  copy-on-write fork of the default branch and is deleted, never merged back.
- Automatic cleanup of stale previews beyond `preview down` and the branch
  TTL (a sweep command can follow).
