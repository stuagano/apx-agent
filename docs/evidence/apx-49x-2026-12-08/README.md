# apx-49x: #855 residual live acceptance — denied, unsupported, App-process startup

**Observed 2026-12-08, UTC.** [Sanitized machine-readable evidence](evidence.json).
Probe: [`test_managed_state_live_reality_ctk.py`](../../../python/tests/test_managed_state_live_reality_ctk.py)
(opt-in; skips without operator env vars) ·
[contracts](../../../python/tests/test_managed_state_probe_contracts.py) ·
run record in the [contract map](../../design/managed-state-contract-map.md#855-residual-run-record-2026-12-08).

## Result and scope

Three opt-in residual cases for #855 ran against the operator's workspace
(profile `fevm-classic-oauth`, U2M OAuth) using only `apx-855-scratch-`
resources created by the run and deleted afterward, each deletion read back.

| Case | Outcome | Evidence |
|---|---|---|
| Permission denied | **VERIFIED** | `AgentCliError` / `PERMISSION_DENIED` on both `test_live_typed_store_failure[DENIED]` and `test_live_memory_adapter_failure[denied]`; no entry returned |
| Unsupported service | **BLOCKED** | Every available workspace returns `NOT_FOUND` for missing memory and session stores; none lacks the service |
| App-process startup | **VERIFIED** | Probe passed (exit 0) inside disposable App `apx-855-scratch-app-2fa6924c`; properties read back from the App logs |

The live run exposed one probe defect, fixed in this change: store **metadata**
GET is not ACL-gated (a no-grant workspace principal can read it), so the
DENIED case must read a sentinel **entry**, which is the gated surface. A
contract test pins that behavior.

This closes the permission-denied and App-process startup items of the #855
residual runbook. It does not cover unsupported service (BLOCKED), retention,
measured cost, idle/wake, request-user recovery, or the external App listener.
No model call was made: the deploy used `--no-readyz-gate` (which skips the
execution smoke) and the declared model is never invoked.

## Permission denied

Store `apx-855-scratch-57b9a7e9` was created as the operator and read as fresh
scratch service principal `apx-855-scratch-sp-57b9a7e9` — a workspace member
with only the `workspace-access` entitlement, not an admin, holding no grant
on the store — authenticated with an on-behalf-of token minted by the
workspace admin and revoked afterward. The token was never written to the
repository.

Recorded junit properties (hosts withheld):

| Test | error_type | error_code | verified |
|---|---|---|---|
| `test_live_typed_store_failure[DENIED]` | `AgentCliError` | `PERMISSION_DENIED` | (asserted) |
| `test_live_memory_adapter_failure[denied]` | `AgentCliError` | `PERMISSION_DENIED` | `true` |

Independent inspection confirmed the ACL model: as the no-grant principal,
store metadata GET **returned** while entry list and entry GET raised
`AgentCliError` / `PERMISSION_DENIED`. A missing store or an authentication
failure would not have been accepted.

Teardown: store deleted (`NOT_FOUND` after the waited readback), both
on-behalf-of tokens revoked (token list empty), scratch SP deleted
(`NotFound`), its `authorization/tokens` `CAN_USE` entry removed with it
(admins `CAN_MANAGE` untouched), temporary config file removed.

## Unsupported service

Read-only GET of one missing memory store and one missing session store per
profile. All returned `AgentCliError` / `NOT_FOUND`:

| Profile | Memory store GET | Session store GET |
|---|---|---|
| `fevm-classic-oauth` | `NOT_FOUND` | `NOT_FOUND` |
| `fevm-stable` | `NOT_FOUND` | `NOT_FOUND` |
| `ug-oauth` (workspace `<workspace>`) | `NOT_FOUND` | `NOT_FOUND` |

The remaining configured profiles are MCP endpoint profiles, not workspaces.
No workspace setting was toggled, and the probe's accepted-code set
(`FEATURE_DISABLED`, `NOT_IMPLEMENTED`, `UNIMPLEMENTED`) was not widened.
The case stays open until an operator supplies a workspace without the
managed store service.

## App-process startup

Disposable App `apx-855-scratch-app-2fa6924c`, deployed with the repo's Apps
API path (`[tool.apx.deploy] backend = "apps_api"`, dedicated MEDIUM, one
instance, flags `--no-readyz-gate --no-auto-experiment --no-register-uc
--no-registry`). Deployment `01f1f349c26013b8850912ce5d7a9620`. APX wheel
`0.7.8.dev102+g9aaff002b.d20261208` built from base commit `9aaff002` plus
this probe fix.

The generated `agent.toml` declared memory store
`apx-855-scratch-app-2fa6924c-memory` and session store
`apx-855-scratch-app-2fa6924c-sessions` (both pre-created as the operator);
deploy granted the App service principal WRITE on each and set
`AGENT_SESSION_STORE` to the declared session store. `recovery=false`, no
memory retention. A scratch-only entrypoint (not product code) ran
`pytest test_managed_state_live_reality_ctk.py -k app_process` inside the App
process at startup with `APX_MANAGED_STATE_LIVE=1` and
`APX_MANAGED_STATE_APP_NAME=$DATABRICKS_APP_NAME`, printed the junit record
to the App logs, then served the unchanged packaged ASGI app.

In-app run: Python 3.11.18, `databricks-agentbricks` 0.12.0,
`databricks-sdk` 0.173.0, langgraph 1.2.25, pytest 9.2.0; identity the App
service principal. The probe passed (exit 0) with properties:

| Property | Value |
|---|---|
| `app` | `apx-855-scratch-app-2fa6924c` |
| `memory_store` | `apx-855-scratch-app-2fa6924c-memory` |
| `session_store` | `apx-855-scratch-app-2fa6924c-sessions` |
| `startup` | `lifespan entered; readyz 200; managed memory and saver bound` |

The real server then started (`Application startup complete`) and the
deployment reported successful, after which the App was destroyed.

Teardown readbacks: `apx-agent destroy` removed the App and its owned Runtime
Store (`apps.get` → `NotFound`; runtime-store GET → `AgentCliError` /
`NOT_FOUND`); memory and session stores deleted (`NOT_FOUND` after waited
readbacks); the platform App principal `NotFound`; the uploaded source dir
and deploy-state dir removed (`ResourceDoesNotExist`).

## Repository validation

- `make check`: **7140 passed, 19 skipped** (exit 0), including the
  probe-contract tests that pin the entry-path fix; uv.lock registry check OK.
- Focused: `test_managed_state_probe_contracts.py` 9 passed;
  `test_memory_managed.py` 68 passed; the opt-in live tests skip cleanly
  (7 skipped) without operator env vars.
- `uvx pre-commit run --files <changed files>`: all hooks passed.
