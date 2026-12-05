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
  idempotent: when the app is already gone it clears any leftover deploy
  state and reports "nothing to do" with exit code 0.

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
Lakebase *is* isolated per preview — see the next section. Further isolation
(Genie space copies, UC clones) arrives with the later preview stages, which
plug into the ordered `PREVIEW_RESOURCE_PROVIDERS` seam in
`apx_agent._preview`.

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

## CI: the preview-env.yml workflow

`apx-agent agents scaffold --target apps` writes
`.github/workflows/preview-env.yml` alongside the other CI templates:

- on `pull_request` **opened / synchronize / reopened** it runs
  `apx-agent preview up --pr <n> --profile ci --yes` and comments the preview
  URL on the PR;
- on `pull_request` **closed** — merged or not — it runs
  `apx-agent preview down --pr <n> --profile ci --yes`;
- a per-PR concurrency group (`preview-<number>`) serializes updates.

The workflow writes a `[ci]` CLI profile from the same service-principal
secret contract as the other templates — the staging set:

- `DATABRICKS_HOST_STAGING`
- `DATABRICKS_CLIENT_ID_STAGING`
- `DATABRICKS_CLIENT_SECRET_STAGING`

plus the automatic `GITHUB_TOKEN` for the PR comment. See
[deploy-cicd.md](../deploy-cicd.md) for how to create the service principal
and set the secrets.

## Out of scope (later stages)

- Genie space copies and promotion on merge, and Unity Catalog schema clones.
- Promoting anything on merge — preview data is never promoted.
- Migrating data between Lakebase branches; a preview branch starts as a
  copy-on-write fork of the default branch and is deleted, never merged back.
- Automatic cleanup of stale previews beyond `preview down` and the branch
  TTL (a sweep command can follow).
