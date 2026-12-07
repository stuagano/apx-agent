# Hosted Genie plus custom tools: project tickets

Status: proposed project backlog. No GitHub issues or beads have been created.

This is the hosted analytics workstream of the broader
[Databricks capabilities plan](databricks-platform-ticket-plan.md).

## Goal

Make APX the convenient way to use hosted Genie alongside custom tools and
Databricks managed services. Genie owns analytical reasoning, SQL generation,
query execution, and analytical reports. APX declares the connections, preserves
native results, and coordinates additional tools only when the workflow needs them.

The first milestone is a working example that asks hosted Genie an analytical
question, enriches the answer with a custom read-only tool, displays cited results,
and continues the same Genie conversation after an application restart.

## Boundaries

- Reuse hosted Genie, supported managed MCP tools, UC functions, Agent Bricks
  deployment, managed sessions, optional managed memory, and MLflow tracing.
- Keep business semantics and analytical instructions in the hosted Genie resource.
- Do not build another text-to-SQL engine, schema-grounding system, analytical
  planner, chart-generation engine, memory service, or deployment platform.
- Custom tools run in the outer coordinator unless the supported Genie platform
  explicitly allows attaching them to the hosted agent. Do not claim that outer
  tools are injected into Genie's execution loop.
- Capability and release-status claims need current public documentation and
  workspace evidence. An SDK method existing does not prove service availability.
- Existing direct-SQL DataAgent behavior remains supported. Introduce the hosted
  path explicitly rather than silently changing existing agents.

## Existing implementation to reuse

Source inspection of APX main at `898ab177dff4deee9126a1714839e1904acd94fe`
on 2026-12-07 found:

| Capability | Existing implementation |
| --- | --- |
| Hosted chat and structured query results | `python/src/apx_agent/genie.py`: `genie_tool`, `genie_query_tool` |
| Hosted Agent mode, SSE, structured reports, follow-ups, timeout cancellation | Same module: `genie_agent_tool` |
| Workspace-wide Genie through managed MCP | Same module: `genie_one_tool` |
| Genie bindings declared in native configuration | `python/src/apx_agent/_platform_tools.py` |
| Hosted Genie configuration lifecycle | `docs/deploy/genie-agents-as-code.md` |
| Genie tracing and evaluation | `docs/evaluate/genie.md`, `genie_trace.py`, `_genie_eval.py` |
| Native runtime and managed state bindings | `docs/running/runtime-targets.md`, `docs/running/sessions-and-memory.md` |

Confirmed integration gaps: DataAgent adds direct SQL and optionally the chat
Genie tool; Genie conversation bindings are process-local; the Agent mode adapter
extracts selected response fields; idle/LRU eviction deletes tracked conversations.
Rendering and recovery gaps below require tracing the full runtime path before
changing it. This inventory is source evidence, not a live deployment result.

## Ticket order

IDs below are local planning IDs, not GitHub issue numbers. All tickets start
as **proposed**, unassigned, and unimplemented. Sizes describe scope, not dates.

| ID | Ticket | Size | Depends on |
| --- | --- | --- | --- |
| HG-01 | Verify hosted capability contracts and select the integration path | S | None |
| HG-02 | Add the hosted Genie plus custom tools example and scaffold | M | HG-01 |
| HG-03 | Persist Genie conversation bindings with caller isolation | M | HG-01 |
| HG-04 | Separate conversation retention from local cache eviction | S | HG-03 |
| HG-05 | Preserve native Genie output and stream lifecycle | M | HG-01 |
| HG-06 | Render Genie artifacts without rewriting their evidence | M | HG-05 |
| HG-07 | Validate native deployment, identity, and managed service bindings | M | HG-02, HG-03, HG-04, HG-06 |
| HG-08 | Publish the supported workflow and close obsolete documentation | S | HG-07 |

HG-02, HG-03, and HG-05 can proceed independently after HG-01.
HG-07 is this workstream's milestone acceptance gate. HG-08 completes this workstream.

## HG-01 — Verify hosted capability contracts and select the integration path

**Problem:** APX exposes several Genie surfaces. A reliable example needs an
explicit choice and verified contracts rather than an additional adapter.

**Scope:** Compare `genie_agent_tool` with existing native `genie_agent` bindings.
Trace authentication, session identity, structured output, streaming, cancellation,
and managed-state support. Identify whether custom tools can be attached to hosted
Genie through a documented surface; otherwise use the existing outer coordinator.

**Acceptance criteria:**

- [ ] Record the selected existing integration and why it fits the milestone.
- [ ] Record package versions, public API references, prerequisites, permission
  requirements, and workspace availability separately from source-level support.
- [ ] Identify where opaque Genie conversation bindings can be persisted using
  supported managed session/checkpoint APIs; do not invent a store capability.
- [ ] Record ownership of the APX transcript, Genie history, artifacts, and memory.
- [ ] Distinguish post-restart follow-ups from recovery of an interrupted user-token
  invocation; unsupported recovery remains explicit.

**Validation:** Source/contract inspection and authorized read-only capability
checks. Unavailable workspace access is recorded as unverified, not successful.

## HG-02 — Add the hosted Genie plus custom tools example and scaffold

**Problem:** The current DataAgent entry point creates a separate SQL-capable
agent; it does not directly express the requested hosted-Genie workflow.

**Scope:** Add an example using the HG-01 integration, an outer coordinator, one
explicitly declared read-only custom tool, and the existing native durable target.
Reuse configuration and tool primitives; add a scaffold option only where needed.

**Acceptance criteria:**

- [ ] Configure an existing Genie ID and custom tool through supported declarations.
- [ ] Analytics goes to hosted Genie; enrichment goes to the custom tool.
- [ ] No APX SQL tool, local schema snapshot, or separate warehouse configuration
  is required merely to call Genie. Hosted Genie keeps its own prerequisites.
- [ ] Generated manifests contain the required resource and authentication bindings.
- [ ] Native managed sessions are used; managed memory is an explicit optional
  extension rather than a prerequisite for conversation continuity.
- [ ] Existing DataAgent and existing project configurations keep their behavior.

**Validation:** Offline compile/read-back tests for the generated project and
tool declarations; HG-07 supplies the real end-to-end evidence.

## HG-03 — Persist Genie conversation bindings with caller isolation

**Problem:** `GenieConversations` currently stores bindings in process-local
dictionaries. A durable APX transcript alone does not preserve those bindings.

**Scope:** Persist opaque conversation identifiers through the supported state
mechanism selected in HG-01. Local caching may accelerate reads but is not authoritative.

**Acceptance criteria:**

- [ ] A fresh process continues the same hosted Genie conversation for an existing
  APX session, workspace, Genie resource, execution mode, and trusted caller.
- [ ] Caller identity comes from the runtime authentication context, never model
  arguments. Store partition keys are not described as authorization enforcement.
- [ ] Different users, sessions, workspaces, and chat/Agent modes cannot share a
  binding accidentally; reads and writes verify access to the owning session.
- [ ] Concurrent initial turns cannot silently create competing authoritative bindings.
- [ ] A confirmed missing conversation has an explicit reset path; access denial
  and transient failure are not treated as permission to create a replacement.
- [ ] Persist identifiers and supported state only; never persist request credentials.

**Validation:** Meaningful state-reload, isolation, concurrent initialization, and
error-classification tests; restart evidence is collected in HG-07.

## HG-04 — Separate conversation retention from local cache eviction

**Problem:** Local idle/LRU eviction currently deletes tracked hosted conversations,
which conflicts with durable continuation independent of a worker's lifetime.

**Scope:** Decouple cache eviction from hosted deletion. Define explicit session
termination and cleanup behavior with ownership checks and documented retention.

**Acceptance criteria:**

- [ ] Evicting a cache entry or restarting a worker does not delete a conversation
  needed by a retained APX session.
- [ ] Explicit deletion acts only on conversations APX can establish it owns.
- [ ] An age-based sweep does not imply that all old user conversations are APX-owned.
- [ ] Failed cleanup remains retryable without losing its durable ownership record.
- [ ] Document what ending a UI session, deleting a session, and deleting hosted
  Genie history each mean; do not infer a platform retention guarantee.

**Validation:** Exercise eviction followed by continuation, authorized explicit
cleanup, deletion failure, and exclusion of unrelated conversations.

## HG-05 — Preserve native Genie output and stream lifecycle

**Problem:** The current Agent mode adapter extracts report/citation/query fields
and summarizes progress; consumers also need native artifacts and stable identifiers.

**Scope:** Preserve native output items and metadata alongside the existing
convenience result. Reuse the runtime's persisted streaming mechanism.

**Acceptance criteria:**

- [ ] Preserve item IDs, tool-call correlations, citation annotations, table and
  visualization metadata, conversation ID, response ID, and terminal status.
- [ ] Preserve unknown output types safely for forward compatibility.
- [ ] Correlate tool results through documented identifiers rather than inferred
  string suffixes; non-SQL tool calls are not mislabeled as SQL.
- [ ] Handle stream completion, service failure, disconnect, timeout, and user
  cancellation distinctly using supported platform operations.
- [ ] Existing text and structured tool consumers remain compatible, or receive
  an explicit versioned migration path.
- [ ] Native artifacts travel through authorized response/session channels;
  preserving them does not automatically add raw data to trace logs.

**Validation:** Representative sanitized API fixtures covering charts, tables,
citations, non-SQL calls, unknown items, stream termination, and cancellation.

## HG-06 — Render Genie artifacts without rewriting their evidence

**Problem:** A final prose answer alone loses the hosted analytical experience.

**Scope:** Trace existing UI support first, then fill gaps for the output contract
from HG-05. Use the platform's returned artifacts and supported rendering formats.

**Acceptance criteria:**

- [ ] Render cited reports, tables, and supported charts with their original
  provenance and a hosted deep link where the API supplies one.
- [ ] Unsupported artifacts have a readable fallback without fabricated results.
- [ ] Custom-tool enrichment is visibly distinguishable from Genie's findings;
  the outer model cannot silently replace cited analytical evidence.
- [ ] Reload restores persisted results without rerunning Genie or custom tools.
- [ ] Sanitize rendered content and validate links; preserve the existing caller
  authorization boundary when fetching artifacts.

**Validation:** Existing UI/browser test conventions with sanitized fixtures,
followed by real rendering evidence in HG-07.

## HG-07 — Validate native deployment, identity, and managed service bindings

**Problem:** Compilation and mocked adapters do not establish a working hosted workflow.

**Scope:** Deploy only after explicit approval to a designated disposable
workspace/application. Use native Agent Bricks provisioning and existing doctor,
tracing, and Genie evaluation facilities. Do not build a new deployment or eval service.

**Acceptance criteria:**

- [ ] Run a real analytical question, inspect returned artifacts, call the read-only
  custom tool, and verify that the final answer preserves both sources.
- [ ] Restart the application, reload prior results, and send a follow-up that
  demonstrably uses the original Genie conversation ID.
- [ ] With designated test principals, prove allowed access and denied access;
  no fallback to the application's broader service identity is accepted.
- [ ] Verify native session and optional memory bindings without representing
  actor partitioning as an authorization boundary.
- [ ] Verify cancellation and a failed hosted request without fabricated success.
- [ ] Record deployed revision, SDK versions, prerequisites, observed limitations,
  test results, and sanitized trace references. Separate offline from live evidence.
- [ ] Clean up only approved disposable resources using the native lifecycle tools.

**Validation:** Run the repository's required `make check` and lint gates on a
suitable worker, inspect results, then execute the approved live acceptance run.
If credentials, capabilities, or test identities are absent, mark this gate blocked.

## HG-08 — Publish the supported workflow and close obsolete documentation

**Problem:** Users need one supported entry point and a clear boundary between
APX coordination and hosted Genie capabilities.

**Scope:** Update the README, docs index, quickstart, tool selection guide, and
example instructions based on HG-07 evidence. Consolidate superseded project
planning documents after identifying their exact paths.

**Acceptance criteria:**

- [ ] Document setup, supported capabilities, prerequisites, configuration,
  identity, follow-ups, artifact display, failure handling, and cleanup.
- [ ] Explain when to use hosted Genie directly, APX plus custom tools, Genie One,
  or an existing direct-SQL DataAgent.
- [ ] Link to native platform instructions instead of duplicating provisioning,
  deployment, sessions, memory, and tracing product documentation.
- [ ] Identify obsolete files individually, preserve still-relevant historical
  decisions, remove approved superseded docs, and repair incoming links.
- [ ] Publish no unverified release dates, availability promises, or claims that
  arbitrary outer-coordinator tools run inside hosted Genie.

**Validation:** Check relative links and run the repository's documentation/lint
checks. Read every command and capability claim against the verified example.

## Definition of done

The first milestone passes HG-07's analytical question, custom enrichment,
artifact rendering, isolation, and post-restart follow-up checks. The project is
complete when HG-08 documents that verified workflow. A source review or green
offline suite alone is not a completed milestone.

## Tracking and documentation cleanup

This document is the ticketing source until GitHub/beads access is available.
On publication, create one umbrella issue and map each HG ID to its child issue
and bead; preserve the dependency graph above. Check existing issues for overlap
before creating new ones. Claim the implementation bead before changing code.

No old documents have been deleted in this planning change: the exact removal
set is awaiting selection. The existing open-issues plan covers unrelated work
and is not wholly superseded by this project.
