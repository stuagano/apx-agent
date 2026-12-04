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
shares memory and session scope with the base deployment. Treat previews as
trusted test copies of the same agent, not as data-isolated sandboxes.
Per-branch data isolation arrives with the later preview stages (Lakebase
branches, Genie space copies, UC clones), which plug into the ordered
`PREVIEW_RESOURCE_PROVIDERS` seam in `apx_agent._preview`.

`preview up` warns during preflight when the derived name was truncated and —
best-effort — when the workspace is near the managed-memory-store cap
(doctor's existing capacity check covers the same ground for normal deploys).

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

- Lakebase copy-on-write data branches, Genie space copies and promotion on
  merge, and Unity Catalog schema clones.
- Promoting anything on merge.
- Automatic cleanup of stale previews beyond `preview down` (a sweep command
  can follow).
