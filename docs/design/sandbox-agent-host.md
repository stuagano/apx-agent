# Design: Databricks Sandbox as an apx agent host — findings

**Status:** exploration complete · **Date:** 2026-12-14 · **Source:** #1408 (bead apx-mf20)

Can the apx agent loop itself — an `LlmAgent` plus its tools — run *inside* a
Databricks Sandbox, instead of only using a sandbox as a tool (#1266)? This note
answers the issue's five questions from public docs plus a live test on a
Databricks workspace (Sandbox is Beta), and records a decision.

**Live evidence (one session, all resources torn down afterward):** a sandbox
was created over the Sandbox API, `apx-agent` 0.7.7 (latest PyPI release) plus
`mlflow[databricks]` 3.18 were pip-installed into a venv inside it, and
[`sandbox-agent-host-poc.py`](sandbox-agent-host-poc.py) ran an `LlmAgent` with
one tool through a full model → tool → model turn — twice, once untraced and
once under `mlflow.langchain.autolog()` bound to a Unity Catalog trace
destination. Host names, profile names, emails, and resource ids are
deliberately omitted here.

---

## Q1 — Can an apx `LlmAgent` with tools be installed and run inside a sandbox?

**Yes, for one-shot / in-process runs — proven live.** The managed sandbox image
(Ubuntu 24.04, Python 3.12) ships `uv` and the Databricks CLI but **no `pip`**,
so the working recipe is:

```sh
uv venv ~/venv
uv pip install --python ~/venv/bin/python apx-agent 'mlflow[databricks]>=3.14'
```

PyPI egress worked from the sandbox in the test workspace (public docs: outbound
traffic is governed by serverless egress control where that applies — see Q4).
`apx-agent` 0.7.7 and its dependency tree (langgraph, langchain, fastapi,
databricks-sdk, …) installed cleanly. The PoC then ran a real agent turn:

```
databricks identity (DEFAULT profile): <the sandbox's identity>
agent output: The sum is 42.
```

The turn ran a scripted fake model (the same `GenericFakeChatModel` seam the
apx test suite uses — no model-serving endpoint required), the model requested
the `add` tool, apx's LangGraph executor dispatched it, and the model produced
the final answer. Compiled graphs, tool dispatch, and the `LlmAgent.run()`
wrapper all behave exactly as they do on a laptop; nothing in the agent loop is
Apps-specific. Governance hooks (`before_tool` gates, guardrails) run in-process
in `LlmAgent.run()` / the compiled graph, so they carry over unchanged — the
known gap is the opposite direction (served-path parity is tracked in
[served-path-guards-and-identity.md](served-path-guards-and-identity.md)) and is
identical inside or outside a sandbox.

**Served (HTTP) runs are possible but constrained.** A server can run in the
sandbox and bind `0.0.0.0`, but inbound traffic is closed by default; reaching
it requires port forwarding, which only the sandbox owner can set up, carries
HTTP/1.1 + WebSocket only, and closes WebSockets after at most 1 hour
([sandbox-usage-guide]). So a sandbox can host a dev server for its owner, not a
multi-user serving endpoint — see Q4.

## Q2 — Identity and auth: what identity does the agent run as?

**The sandbox's identity, which for SDK/CLI-created sandboxes is the user who
created the sandbox** ([sandbox], "Databricks credentials"). Observed live:
inside the sandbox, a `WorkspaceClient()` with no arguments resolves through the
provisioned `DEFAULT` profile (`~/.databrickscfg`, symlinked to a
sandbox-managed file) to the creating user's identity. Tokens are valid 1 hour
and refresh automatically for up to 24 hours; calls keep working even if the
creator signs out.

How that maps to apx's caller-identity model:

- apx's served paths derive the per-request user from the
  `X-Forwarded-Access-Token` header (OBO) and fall back to the app's service
  principal. In a sandbox there is no request ingress and no forwarded token, so
  apx's "caller identity = requesting user" model collapses to one fixed
  identity: the sandbox's. Tools that take a user client would run as the
  sandbox owner every time.
- **Per-user on-behalf-of is not possible inside one sandbox.** There is no
  mechanism to inject a per-request user credential; the provisioned credential
  is fixed at create time. The only OBO shape the platform offers is one sandbox
  per user (each user's sandbox authenticates as that user) — the same model
  the Agent Bricks sandbox tool uses (`--auth user`, the requesting user) —
  which is orchestration apx does not have today and the 500-active-sandboxes-
  per-user limit ([sandbox], "Limitations") bounds.

Net: a sandbox-hosted agent acts as a single, fixed, well-governed UC identity.
That is exactly right for dev loops, CI, eval harnesses, and untrusted-code
isolation; it is the wrong shape for a multi-user production serving path.

## Q3 — Do MLflow traces from a sandbox reach Unity Catalog, and how would evals read them?

**Yes — proven live for both destinations.**

1. **Standard experiment destination.** From inside the sandbox,
   `mlflow.set_tracking_uri("databricks")` uses the provisioned `DEFAULT`
   profile; the traced agent turn (LangGraph spans) was readable afterwards with
   `mlflow.search_traces` from outside the sandbox (1 trace, name `LangGraph`,
   tagged with the sandbox's identity).
2. **Unity Catalog-backed destination** ([trace-unity-catalog]): create a UC
   schema first, then bind the experiment at creation time:

   ```python
   import mlflow
   from mlflow.entities.trace_location import UnityCatalog

   mlflow.set_tracking_uri("databricks")                      # sandbox DEFAULT profile
   mlflow.set_experiment(
       experiment_name="...",
       trace_location=UnityCatalog(catalog_name=..., schema_name=..., table_prefix=...),
   )                                                          # needs MLFLOW_TRACING_SQL_WAREHOUSE_ID
   ```

   The sandbox run wrote **7 rows** into the destination's
   `<table_prefix>_otel_spans` Delta table (verified by SQL over a serverless
   warehouse), matching the agent turn's spans. Requires `mlflow[databricks]`
   ≥ 3.14, `CAN USE` on a SQL warehouse, and explicit `MODIFY`/`SELECT` on the
   trace tables ([trace-unity-catalog], "Requirements"/"Permissions").

apx itself never sets a tracking URI ([`_mlflow_tracing.py`](../../python/src/apx_agent/_mlflow_tracing.py):
"the user (or Databricks env) configures the destination; we just emit"), so
nothing in apx needs to change: the sandbox's ambient credential is the whole
story. Evals read traces exactly as they do from Apps: `mlflow.search_traces`
against the experiment (what `apx eval` helpers wrap), the experiment's Traces
tab, or SQL directly against the `*_otel_spans` table for the UC destination.

## Q4 — Lifecycle: sandbox vs Databricks Apps hosting

From the public docs ([sandbox], [sandbox-usage-guide]):

| Axis | Sandbox | Databricks Apps |
|---|---|---|
| Startup | Seconds-to-provision observed; `inactivity_timeout` auto-stop, restart on demand | Managed; scale-to-zero wakes on request |
| Runtime cap | **24 h max per start**, not extendable; commands are killed | No per-run cap |
| Persistence | Ephemeral by default; opt-in persistent `/home/sandbox-agent` (up to 100 GB) survives stop/start, not delete | App data lives in attached resources (Lakebase, UC, …) |
| Ingress | **Closed.** Owner-only port forwarding, HTTP/1.1 + WebSocket, WS ≤ 1 h, ports 10000–65535 | HTTPS URL with platform authn/z for all entitled users |
| Egress | Workspace serverless egress control governs where enabled (us-east-1/-2, ap-southeast-2); otherwise unrestricted — PyPI and the workspace APIs were both reachable in the test | Egress per app config |
| Scaling | One machine (1–8 vCPU); no replicas | Managed scaling |
| Identity | Fixed: the sandbox's identity (Q2) | Per-request user OBO or app SP |
| Limits | 500 active sandboxes/user, 1,000/workspace | — |

A sandbox is a **single-identity, single-machine, time-boxed** environment with
no multi-user ingress. It complements Apps; it does not substitute for them.

## Q5 — What would apx-agent need? Decision

**Decision: yes — add a sandbox runtime target scoped to single-owner use
(personal agents, dev loops, CI and eval harnesses). Multi-user serving
remains out of scope until per-request identity exists in sandboxes.**

The findings in Q1–Q4 do not change; what they rule out is multi-user
serving, not single-owner use:

- Fixed creating-user identity with no per-request on-behalf-of (Q2),
  owner-only ingress and the 24 h cap (Q4) disqualify a sandbox as a
  multi-user serving host. They do not disqualify it as a host for the
  owner's own agent — one fixed, well-governed UC identity is exactly what a
  personal agent, a dev loop, or a CI/eval harness wants, and traces already
  reach both MLflow destinations (Q3).
- The agent loop needs nothing new: `pip install apx-agent` works and
  `LlmAgent.run()` / the compiled graph execute unmodified (Q1). The existing
  `compile_agent` targets (`durable_agent_server`, `responses_agent`) are
  about *serving contracts*; the sandbox target is a single-owner host, not a
  serving host, so it does not compete with them.
- The sandbox-as-*tool* gaps are already covered elsewhere: running
  model-written code safely is `sandbox_tool` (#1266); limiting what such a
  tool may touch is #1146. This decision is about the sandbox as a *host*.
- What the target adds over the raw recipe above is the declared part:
  packaging the owner's agent and its dependencies into a sandbox, starting
  it, and wiring MLflow to the right destination — thin automation over the
  Sandbox SDK, but worth declaring once instead of hand-wiring per project.
  Sandboxes can also be created from custom container images stored in
  Artifact Registry ([sandbox]) for a team that wants `apx-agent` pre-baked.
- Revisit multi-user serving if the platform adds per-request user identity
  into sandboxes or multi-user ingress; either would change Q2/Q4 materially.

Follow-up issue: [#1418 — Sandbox runtime target for single-owner
agents](https://github.com/stuagano/apx-agent/issues/1418). The launcher shipped as `apx sandbox up|status|restart|forward|down` —
see [../running/sandbox-host.md](../running/sandbox-host.md).

## Reproduce

1. Create a sandbox (Sandbox SDK: `w.sandbox.create_sandbox(...)`, wait for
   `SANDBOX_STATE_RUNNING`).
2. Inside it: `uv venv ~/venv && uv pip install --python ~/venv/bin/python
   apx-agent 'mlflow[databricks]>=3.14'`.
3. Copy [`sandbox-agent-host-poc.py`](sandbox-agent-host-poc.py) in and run
   `~/venv/bin/python sandbox-agent-host-poc.py [--with-mlflow EXPERIMENT]`.
4. Delete the sandbox (`w.sandbox.delete_sandbox(...)`); delete the experiment
   and drop the UC schema if you bound one.

## References

- [sandbox]: Databricks Sandbox — <https://docs.databricks.com/aws/en/compute/serverless/sandbox>
- [sandbox-quickstart]: Sandbox quickstart — <https://docs.databricks.com/aws/en/compute/serverless/sandbox-quickstart>
- [sandbox-usage-guide]: Sandbox usage guide — <https://docs.databricks.com/aws/en/compute/serverless/sandbox-usage-guide>
- [trace-unity-catalog]: Store OpenTelemetry traces in Unity Catalog — <https://docs.databricks.com/aws/en/mlflow3/genai/tracing/trace-unity-catalog>
- MLflow Tracing on Databricks (UC trace storage overview) — <https://docs.databricks.com/aws/en/mlflow3/genai/tracing/>
