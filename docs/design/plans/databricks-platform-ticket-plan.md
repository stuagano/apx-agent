# Databricks capabilities for APX: project tickets

Status: proposed backlog, 2026-12-07. IDs are local planning IDs; no GitHub issues
or beads have been created. This is APX's proposed work, not a Databricks roadmap.

## Goal

Use hosted Databricks capabilities wherever they cover the task. APX provides a
small declaration and integration layer, useful defaults, and a coherent developer
experience. It does not implement competing analytics, retrieval, persistence,
governance, deployment, or evaluation services.

The [hosted Genie tickets](2026-12-07-hosted-genie-ticket-plan.md) are one workstream in this
plan. Hosted delegation should be preferred when a supported platform capability
can own the workflow; an APX coordinator is needed only for the remaining work.

## Evidence and scope

The APX source/docs inspected at `898ab177dff4deee9126a1714839e1904acd94fe`
already describe Genie adapters, native tool bindings, managed MCP, UC functions,
managed sessions and memory, native deployment, MLflow tracing, and evaluation.
Tickets below begin by checking those implementations and fill demonstrated gaps.
They are proposed product outcomes, not claims that every feature is missing.

Existing entry points to reuse:

| Area | APX source / documentation |
| --- | --- |
| Tools and bindings | `_platform_tools.py`, `catalog.py`, `mcp_consume.py` |
| Managed MCP and gateway | `_managed_mcp.py`, `_unity_gateway_mcp.py`, `docs/tools/mcp.md` |
| Native runtime / deployment | `_durable_agent.py`, `_agentbricks_deploy.py`, `docs/running/runtime-targets.md` |
| State and memory | `_session_state.py`, `_memory_managed.py`, `docs/running/sessions-and-memory.md` |
| Traces and evaluation | `_mlflow_tracing.py`, `_eval.py`, `docs/evaluate/overview.md` |

Source paths in this table are relative to `python/src/apx_agent/` unless they
begin with `docs/`. Public availability, identity modes, lifecycle operations,
limits, cost, and workspace readiness require separate verification.

## Tickets and dependencies

All tickets are proposed and unassigned. S/M/L describe scope rather than dates.

| ID | Ticket | Size | Depends on |
| --- | --- | --- | --- |
| DP-01 | Establish a capability and ownership matrix | S | None |
| DP-02 | Unify declarations and capability diagnostics | M | DP-01 |
| DP-03 | Add managed retrieval with source-preserving results | M | DP-02, DP-05 |
| DP-04 | Integrate custom tools, UC functions, and managed MCP | M | DP-02, DP-05 |
| DP-05 | Make identity and policy behavior explicit per capability | M | DP-01 |
| DP-06 | Complete managed session and artifact lifecycle integration | M | DP-02, DP-05 |
| DP-07 | Offer managed memory and platform extraction pipelines | M | DP-06 |
| DP-08 | Complete native deployment and environment promotion | M | DP-02, DP-05, DP-06 |
| DP-09 | Trace and evaluate composed workflows with native facilities | M | DP-03, DP-04, DP-06 |
| DP-10 | Publish verified end-to-end recipes and simplify docs | M | DP-03–DP-09, HG-07 |

Start DP-01 first. DP-02 and DP-05 then unblock retrieval, tools, and sessions.
Memory, deployment, and quality work build on those contracts. HG tickets remain
independently useful; shared work is linked, not implemented twice.

## DP-01 — Establish a capability and ownership matrix

**Problem:** A developer should know which native service solves a need and which
APX adapters already cover it before choosing an implementation.

**Scope:** Inventory analytics, hosted delegation, retrieval, tools, models,
identity, sessions, artifacts, memory, deployment, tracing, and evaluation.
Compare existing APX primitives with supported public platform surfaces.

**Acceptance criteria:**

- [ ] For each capability, identify its service owner, existing APX adapter,
  public contract, supported runtime, auth modes, and verified SDK version.
- [ ] Separate documented support, workspace enablement, and live verification.
- [ ] Record access prerequisites and any unknown limits, retention, or cost.
- [ ] Prefer direct hosted composition where supported; identify workflows that
  still require an APX coordinator and explain why.
- [ ] Exclude internal APIs and unreleased implementation details from public docs.

**Validation:** Read existing code and current public contracts; perform only
authorized capability probes. Record unresolved questions rather than guessing.

## DP-02 — Unify declarations and capability diagnostics

**Problem:** Developers need one comprehensible way to connect services rather
than overlapping Python, configuration, and generated-manifest instructions.

**Scope:** Reuse current declarations, native tool bindings, and doctor checks.
Make their effective configuration and supported combinations clear; add fields
only for requirements existing primitives cannot express.

**Acceptance criteria:**

- [ ] Declare native resources once; generated manifests are derived output.
- [ ] Explain which resources already exist versus which native deployment provisions.
- [ ] Report missing access, unavailable features, invalid config, and unverified
  runtime access as different conditions with actionable next steps.
- [ ] Reject unsupported required capabilities instead of silently substituting
  a local implementation or a different authorization path.
- [ ] Existing declarations remain valid or have an explicit migration path.

**Validation:** Compile representative supported/unsupported declarations and
read back their effective bindings. Test diagnostics without provisioning resources.

## DP-03 — Add managed retrieval with source-preserving results

**Problem:** A composed agent needs grounded answers from documents as well as
structured analytics, without APX building an indexing or ranking service.

**Scope:** Evaluate existing AI Search/Vector Search, knowledge-assistant, and
managed MCP integration paths; select supported surfaces for concrete recipes.
Use existing provisioned resources for the first delivery.

**Acceptance criteria:**

- [ ] A recipe retrieves relevant documents through a verified native service.
- [ ] Preserve source identifiers, citations, available relevance metadata, and
  original access restrictions through the answer and UI.
- [ ] Separate an empty result, access denial, and backend failure.
- [ ] Support analytics plus document enrichment without copying a corpus into
  APX or adding an APX-owned ingestion pipeline.
- [ ] Document when retrieval belongs inside hosted Genie versus an outer tool.

**Validation:** Retrieval and citation fixtures, two-principal access checks,
and an approved live question whose evidence can be inspected in its source.

## DP-04 — Integrate custom tools, UC functions, and managed MCP

**Problem:** Adding a business capability should not require reimplementing tool
discovery, authentication, async job handling, and failure semantics per agent.

**Scope:** Reuse current function and MCP adapters, including Unity Gateway and
workspace-managed endpoints. Keep their distinct governance contracts explicit.

**Acceptance criteria:**

- [ ] Demonstrate a declared read-only UC function and a managed MCP tool with
  preserved argument schemas, results, errors, and resource bindings.
- [ ] Support explicit tool allowlists without discovering an entire catalog.
- [ ] Explain app/user identity restrictions for each chosen adapter; do not
  assume direct function tools and native UC-function bindings are equivalent.
- [ ] Handle supported asynchronous operations in the adapter, not by making
  the model spend its reasoning budget repeatedly polling.
- [ ] For tools that mutate state, document native approval/replay semantics and
  require a supported safe execution path; a prompt alone is not enforcement.
- [ ] Workspace MCP endpoints are not represented as having gateway policies or
  tracing when they bypass that gateway.

**Validation:** Schema/error/async fixtures and native binding read-back. Begin
live acceptance with read-only tools; mutable recipes need separate approval.

## DP-05 — Make identity and policy behavior explicit per capability

**Problem:** A convenient API must not hide which principal accesses a resource
or imply that declaring a resource grants its caller permission.

**Scope:** Trace existing runtime identity, native tool declarations, platform
grants, connector sign-in, gateway policies, and application authorization.

**Acceptance criteria:**

- [ ] Effective configuration identifies the execution principal for every tool.
- [ ] User authorization is derived from trusted runtime context, never model input.
- [ ] Denied user access does not fall back to a more privileged app identity.
- [ ] Connector sign-in and grant failures preserve supported reauthorization flows.
- [ ] Distinguish workspace/application access, tool authorization, underlying
  data grants, and store partitioning; document transitive-resource requirements.
- [ ] Any model or gateway guardrails retain their native DENY/approval semantics;
  unsupported policies are reported rather than described as enforced.

**Validation:** Tests for each identity mode plus approved live allowed/denied
principal checks. Do not infer runtime authorization from an administrator's probe.

## DP-06 — Complete managed session and artifact lifecycle integration

**Problem:** A durable transcript, hosted conversation state, pending work, and
artifact references are related but have different owners and lifetimes.

**Scope:** Reuse the native Session Store/checkpointer and supported artifact
APIs. Share the identifier-binding work with HG-03 and lifecycle work with HG-04.

**Acceptance criteria:**

- [ ] Document the owner of the transcript, hosted service IDs, artifacts,
  pending approvals, and in-flight invocation state.
- [ ] Reload and post-restart follow-ups use persisted state without replaying tools.
- [ ] Distinguish continuation after restart from mid-invocation recovery,
  especially when a request user's credentials are no longer available.
- [ ] Preserve supported fork/delete behavior and artifact access checks.
- [ ] Document concurrency, retention, deletion, and unsupported state operations;
  do not add a parallel APX database just to mask a platform contract gap.

**Validation:** Fresh-process state reload, concurrent turns, authorization, and
expiration fixtures; approved restart and artifact retrieval evidence.

## DP-07 — Offer managed memory and platform extraction pipelines

**Problem:** Cross-session preferences should use managed memory without APX
operating a separate extraction, embedding, or consolidation service.

**Scope:** Reuse the managed-memory adapter and native memory pipeline lifecycle.
Keep memory optional and separate from authoritative business knowledge in Genie.

**Acceptance criteria:**

- [ ] Declare an existing or natively provisioned memory binding with explicit scope.
- [ ] Recall, remember, and forget use supported native operations and trusted identity.
- [ ] Configure extraction through the platform's supported pipeline instructions
  and triggers; document asynchronous versus immediate writes.
- [ ] Preferences survive sessions without turning unreviewed inferred facts
  into authoritative analytical definitions.
- [ ] Explain store-level authorization, actor partitioning, and actual deletion
  guarantees; do not promise unverified retention controls.
- [ ] A required unavailable memory backend fails visibly; optional degradation
  is disclosed and preserves service error classification.

**Validation:** Isolation and failure fixtures, then an approved two-session
preference/forget test with an existing managed store and pipeline.

## DP-08 — Complete native deployment and environment promotion

**Problem:** APX should express intent and invoke native deployment rather than
maintaining a competing provisioner or silently changing an environment's grants.

**Scope:** Reuse Agent Bricks CLI, the native durable target, Databricks Apps,
supported App Space configuration, and existing preview/resource-as-code features.

**Acceptance criteria:**

- [ ] Local development and deployment compile the same declared capability set.
- [ ] Show effective auth and resource bindings before deployment; preserve the
  distinction between app hosting and state durability.
- [ ] Promote configuration using environment-specific native resource IDs;
  secrets and user tokens are not serialized into generated projects.
- [ ] Document which operations provision resources or grants and require them
  to remain within the user's authorized deployment scope.
- [ ] Verify hosting behavior, rollback, and teardown using supported native
  commands; do not promise scale-to-zero from configuration alone.
- [ ] Reuse existing diagnostics for unsupported runtime/recovery combinations.

**Validation:** Generated-manifest and promotion-diff checks; approved disposable
deployment, rollback, and teardown with read-back of native service state.

## DP-09 — Trace and evaluate composed workflows with native facilities

**Problem:** Users need evidence that delegation and enrichment work, and must
distinguish a successful evaluation run from acceptable agent quality.

**Scope:** Extend existing MLflow instrumentation, Genie trace tags, evaluation
datasets/scorers, and feedback surfaces only where coverage is missing.

**Acceptance criteria:**

- [ ] Trace the coordinator, native service calls, custom tools, and returned
  artifacts with stable correlations where the service exposes them.
- [ ] Do not fabricate visibility into hosted internal model/tool steps or costs.
- [ ] Preserve existing trace redaction; native result preservation does not
  automatically record full rows, documents, credentials, or memory in telemetry.
- [ ] Build cases for correct delegation, cited retrieval, tool enrichment,
  clarification, refusal, denied access, restart continuity, and service failure.
- [ ] Establish explicit quality and latency thresholds; compare against a
  hosted-only baseline to show the added value and overhead of APX.
- [ ] Human feedback links to a specific answer/trace and can feed reviewed
  datasets; production behavior is not changed automatically from feedback.

**Validation:** Existing trace/eval contract tests and an approved scored live
dataset. Record thresholds and failures, not just the evaluator's exit status.

## DP-10 — Publish verified end-to-end recipes and simplify docs

**Problem:** Users need clear starting points rather than a broad catalog that
suggests every agent needs every managed capability.

**Scope:** Publish small, independently usable recipes and a selection guide.
Coordinate existing HG-08 documentation work rather than repeating it.

**Acceptance criteria:**

- [ ] Recipe A: hosted Genie plus a custom read-only business tool.
- [ ] Recipe B: hosted document retrieval plus cited analytical enrichment.
- [ ] Recipe C: managed session continuity with optional cross-session preferences.
- [ ] Recipe D: supported hosted delegation; publish only once its access and
  API contract are verified. Internal prototype details remain separate.
- [ ] Each recipe identifies declarations, required permissions, native resource
  owners, known limits, deployment commands, traces/evals, and cleanup behavior.
- [ ] Run required code/lint gates on an appropriate worker and collect approved
  live evidence. Mark unavailable services as blocked rather than pretending pass.
- [ ] Remove only individually identified superseded docs and repair their links;
  preserve useful reference material and historical decisions.

**Validation:** Execute each published recipe, inspect generated artifacts and
service state, and check doc links and claims against that evidence.

## Definition of done and tracking

A capability is complete when its existing integration is verified or its
demonstrated gap is fixed, acceptance checks pass, and its supported workflow is
documented. Service availability blockers remain visible; they do not justify
building a substitute service inside APX.

Publish one umbrella issue linking these DP tickets and the HG workstream after
GitHub/beads access is restored. Check existing tickets before creating duplicates.
Map local IDs to issue URLs and beads and preserve dependencies. No implementation,
deployment, resource mutation, or issue publication is performed by this document.
