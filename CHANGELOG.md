# Changelog

All notable changes to apx-agent. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/); versions are git tags
(`v*`) and the wheel version is derived from the tag via hatch-vcs.

## [Unreleased]

### Added

- **PolicyGate approval rules from Unity Catalog tags (#1434).** `UCTagPolicy`
  reads the documented `apx_risk` / `apx_approval` tag convention off the UC
  object a tool is bound to and asks for approval when the tags require it —
  fail-closed: unreadable or unrecognized tags ask, never silently allow.
  `uc_tag_reader(ws)` reads tag assignments through a workspace client and
  `tool_uc_names(tools)` maps bound tools to their UC objects; ASK/DENY
  verdicts stamp `apx.policy.rule` and `apx.policy.uc_tags` on audit outputs
  alongside the existing policy attributes. There is no supported mapping
  from UC tags to Unity Gateway policies today — the gap is documented in
  `docs/safety/policies.md` and the local rule is the enforcement point.

- **Migration guide and coding-agent skill (#1521).** The documented path for
  moving a Supervisor Agent or Knowledge Assistant to an apx-agent project:
  `docs/get-started/migrate-agent-bricks.md` covers preflight, export, plan
  and blockers, build, deploy with approval, parity, and cutover or rollback,
  plus the known pitfalls (turn limits, app request timeouts, grounding, user
  auth, version pins), the request-shape change for callers, and the
  standalone Knowledge Assistant to Genie Agent path (`migrate ka-to-genie`).
  A coding-agent skill ships with the package at
  `apx_agent/_skills/migrate-agent-bricks/SKILL.md`, and the
  `migrate preflight` prompt points at it.

- **Event dispatcher adapter extensions (#1571).** Conditions take a dotted
  `field` path into nested payloads and the comparators `eq`, `ne`, `gt`,
  `gte`, `lt`, `lte`, `in`, `exists` and `truthy` (the existing `equals`,
  `is_true`, `greater_than` stay as aliases, one comparator per condition);
  `EventDispatcher` accepts a pluggable `dedupe_store=` (`has`/`add`) so
  fingerprints persist across restarts, `scope_field=` to take the dedupe
  scope from an event/request-context field, and `fingerprint_excludes=` to
  keep named payload keys out of the fingerprint. Subscriptions may rename
  their skip event per subscriber (`skipped_event_type`, e.g.
  `<subscriber>.skipped`), and the registry's top-level `subscriptions` list
  declares specs that name their subscriber — dispatched like per-leaf ones.
  All defaults unchanged.

- **`EventDispatcher.close()` (apx-wy7d).** Stops the dispatcher's private
  background loop thread (idempotent; a later `emit` starts a fresh loop),
  for tests and graceful shutdown. The dispatcher tests close their
  dispatchers, so the suite no longer leaks one asyncio loop thread per
  dispatcher test — the leftover-threads failure mode that has killed xdist
  workers on CI before.

- **Migration parity (`apx-agent handoff compare --parity`, #1520).** The
  migration-parity mode compares a source Supervisor Agent with the migrated
  apx-agent app or local dev server (`--current-url`, or `--current-callable`
  for in-process iteration) on one dataset, read-only toward the source.
  Cases may be multi-turn (`turns`) and may carry deterministic expectations
  — `forbidden` text and `expected_tools` — grouped by `route`. The report
  shows a per-route table with pass rate and p50/p95 latency, the regressed /
  fixed / both-fail counts, and a per-case diff naming each violated
  expectation (`--format json` carries the same report). Also reachable as
  `apx-agent migrate parity`, an alias of the same comparison.

- **Offline plan application (`apx-agent migrate apply`, #1518).** The new
  command writes a reviewed `migrate plan` mapping into an existing apx
  scaffold: the rewritten instructions, generated Knowledge Assistant document
  tools and turn limit go into `agent.py`'s agent declaration, the platform
  bindings into `agent.toml` `[[tools]]`, the user API scopes the tools need
  into `[auth.user]` (with `required = true`), and the generated Genie Agent
  into a pushable `genie-spaces/<name>.json`. It refuses a plan with
  unresolved blockers, validates every anchor before any write (a failed apply
  never leaves a half-migrated project), preserves TOML formatting outside the
  values being set, and is idempotent — a rerun with the same plan changes
  nothing. Offline: no API calls, and only the target project is written.

- **Migration acceptance checks (`apx-agent migrate check`, #1519).** The new
  command runs the static acceptance checks on a migrated apx-agent project,
  offline and read-only: every tool in the plan (`mapping.json` from
  `migrate plan`) is bound in the project, the instructions use the new tool
  ids instead of the old source names, the user API scopes the bindings need
  are declared in `agent.toml`, and the runtime version pin is present. It
  exits 1 on failure and reports items that need a human look as WARN —
  including a missing optional parity comparison. Unmapped tools fail the
  check unless they were explicitly accepted in
  `<project>/migrate-accepted.json`.

- **Event subscriptions and dispatcher (#1541).** A declarative composition
  registry's agent leaves can declare `subscriptions` — pure JSON naming an
  `event_type` and/or `source_agent` plus declarative payload conditions
  (`equals`, `is_true`, `greater_than`), rejected at parse time with the
  entry and field named. The new `EventDispatcher` (`_event_dispatch.py`)
  wraps an app's persisting event sink: each event is forwarded to it first,
  then matching subscribers run asynchronously with bounded concurrency, the
  triggering payload validated against the subscriber's declared `input`
  contract and the result against its `output` contract, and the validated
  output is emitted as a new `step.output` event carrying `parent_event_id`.
  Dedupe on (subscriber, scope, payload), a chain depth cap, cycle blocking
  and failure isolation into `subscription.failed` events keep dispatch safe;
  without subscriptions or a dispatcher nothing changes.
- **Offline migration planning (`apx-agent migrate plan`, #1516).** The new
  command reads a saved `migrate export-supervisor` or `migrate export-ka`
  JSON file and maps every source tool to an apx-agent or Agent Bricks
  binding — Genie spaces, Knowledge Assistant document tools (generated with
  `plan_document_tools`, with their grounding rules, #1517), volumes, UC
  functions, governed MCP services, web search, serving endpoints, nested
  legacy agents — rewriting the instructions to the new tool ids. It writes
  `mapping.json`, a readable `mapping.md` and `instructions.md`, and exits 2
  with a blocker list naming each tool that needs a human decision (external
  MCP connections, apps, tables, dashboards). Planning is offline: no API
  calls, safe to rerun anywhere. The plan format is versioned and documented
  in `docs/design/migrate-plan-format.md`.

- **Read-only migration preflight (`apx-agent migrate preflight`, #1522).**
  Before exporting a deprecated Supervisor Agent, the new command checks
  auth, access to the supervisor and each of its tools, and the Apps, SQL
  warehouse and model-service prerequisites, printing a status and a fix for
  each check. Only when every check passes does it write a filled-in
  coding-agent prompt for the rest of the migration. Every probe is a read,
  so checking a production supervisor never modifies it.

### Removed

- **Dead `_run_probe` connectivity helper (apx-wkdx).** Nothing called it;
  the dev probe route uses the separate `_run_probe_checks`, which stays
  unchanged along with its callers.

### Fixed

- **Flaky skip-event test identified the duplicate by sink position (#1748).**
  `test_skipped_event_type_renames_the_skip_event_per_subscriber` compared the
  skip's `parent_event_id` to `sink.events[1]`, but the dispatcher forwards
  subscriber outputs from its background loop, so the duplicate source event's
  position in the sink depends on scheduling under load. The test now matches
  on the duplicate's event id, which `emit` assigns in place. Dispatcher
  behavior is unchanged.

### Changed

- **One OKF live-comments preamble for pull-comments, push-comments and drift-pr (#1796).**
  `_okf_live_context(profile)` in `cli.py` owns the `_require_okf_project` /
  `_make_ws_for_scaffold` / no-workspace `ClickException` /
  `_read_live_uc_comments` setup the three commands duplicated, and
  `_okf_uc_comment_plan` owns the `okf_comments_for_uc` →
  `diff_okf_uc_comments` → `format_comment_diff` step shared by
  `push-comments` and `drift-pr --direction push`. Command output and error
  text are unchanged.

- **One export-row builder for both `_normalise_trace` input shapes (#1794).**
  `_export_row` in `_trace_export.py` assembles the flat Delta row that the
  DataFrame-row and Trace-object branches of `_normalise_trace` used to build
  separately, so a column added to the export table cannot land in one branch
  and be missed in the other. Identity fields still come from each shape
  (`trace_id` / `experiment_id` / `status` / timestamps); apx.* attrs, skip
  cases, and root-span/tag precedence are unchanged.

- **One column-spec builder for the three registry MERGEs (#1792).**
  `_merge_from_spec` in `_publish.py` derives the SELECT, UPDATE SET, INSERT
  and VALUES clauses of `_REGISTRY_MERGE`, `_SANDBOX_PREVIEW_MERGE` and
  `_PROMOTE_MERGE` from one ordered `_MergeCol` spec each, so a column can no
  longer reach one clause and miss the other three. Per-column update rules
  (overwrite, gap-fill, keep-existing, insert-only), the `.format()`
  placeholders and the generated SQL are unchanged, pinned to the
  pre-refactor statements after whitespace normalization by a new test.

- **One load-or-None config preamble for the seven config-backed doctor checks (#1790).**
  `_project_config(cwd)` in `_doctor.py` owns the not-an-apx-project /
  isolated-load-failure / no-config abstention that `check_sub_agents`,
  `_declared_app_peer_urls`, `check_memory_backend`, `check_memory_retention`,
  `check_memory_pipeline`, `check_lakebase_deprecated` and
  `check_abac_compute_floor` each duplicated; each keeps only its own field
  guard (`cfg.sub_agents`, `cfg.memory`, `cfg.session`, `cfg.data`). Behavior
  is unchanged, and `_declared_settings` still turns a load failure into a
  FAIL check.

- **One cwd-aware MODULE:ATTR importer for the four loaders (#1788).**
  `_module_spec.py` owns the parse (`parse_module_spec`) and the sys.path +
  import + getattr mechanics (`import_module_attr`) that `cli._load_agent`,
  `cli._load_store`, `_wiring.resolve_agent` and `_eval_monitor.load_scorer`
  each duplicated; `cli._parse_module_spec` maps the shared `ModuleSpecError`
  back to its `click.BadParameter` messages. Every caller keeps its exception
  type and user-facing wording, and behavior is unchanged.

- **Shared ChatAgent turn epilogue (#1786).** `predict` and `predict_stream`
  in `_chat_agent.py` reuse `_turn_span_kwargs` (AGENT span inputs/audit
  attributes), `_accrue_paused_turn` (charge the partial turn to the session
  budget on an approval pause, #768), and `_finish_turn` (budget enforcement
  plus the conversation persist with the #375 resume guard) instead of three
  duplicated blocks; the pause persist shares `_persist_turn`. Behavior is
  unchanged: approval responses/chunks, message slicing, the compile span and
  the order of yields and persistence stay as they were.

- **One line-preserving TOML key upsert (#1782).** `_set_toml_key_text` in
  `_project_gen.py` — next to `_toml_value` — owns the find-the-section,
  replace-or-insert-the-key, validate-as-TOML edit that `union_agent_toml_scopes`
  in `_agent_toml.py` and the CLI's `_set_toml_key` in `cli.py` both duplicated.
  It takes an already-formatted TOML value (so lists work) and a
  `add_section=` flag for the two missing-section behaviors. Each caller keeps
  its behavior and wording: the scope fix-up still raises its "no [auth.user]
  section" `ClickException` and the CLI still creates the section, and the
  CLI's string escaping now goes through `_toml_value` (bead apx-powh).

- **Re-embedded records rebuilt with `dataclasses.replace` (#1783).** The four
  update paths that swap the embedding after a patch —
  `InMemoryExampleStore.update`, `LakebaseExampleStore.update`,
  `InMemoryMemoryStore.update`, `LakebaseMemoryStore.update` — rebuild the
  frozen `Example`/`Memory` via `replace(updated, embedding=...)` instead of a
  field-by-field copy, so a field added to the dataclass later survives the
  update. Behavior is unchanged; tests pin that a non-embedding field survives
  a re-embedding update in all four stores.

- **One wrapper-to-StructuredTool builder for plain and stateful tools
  (#1780).** `_make_structured_tool` in `_state_tool.py` owns the tail both
  `_compile._make_langchain_tool` and `_make_stateful_langchain_tool`
  duplicated: copying the author fn's `__name__` / `__doc__` onto the wrappers
  and calling `StructuredTool.from_function` with the fn name, the
  `(doc or name).strip()` description fallback and the args schema. Each
  caller keeps its own wrappers and sync bridge (`_run_coroutine_sync` vs
  `run_or_offload`); the zero-argument `_EmptyToolInput` schema and the
  stateful `Command` finish path are unchanged.

- **Durable Re-mount detail order restored (#1778).** The entrypoint surface
  scan walks the AST once again, listing hand-added surface calls and route
  decorators in the entry order the single walk produces, as before #1777.
  The callee resolution is shared as `named_callee` in `_inspection.py`
  (used by `iter_named_calls` and the surface scan, which cannot reuse the
  full named-call walk without splitting it in two) (bead apx-i0ey).

- **One named-call AST scan for agent.py (#1776).** `iter_named_calls` in
  `_inspection.py` — next to `static_agent_setting` — walks `Call` nodes,
  resolves the callee from a `Name` or an `Attribute` and yields the calls
  whose name is in the set; `parse_python_source` is the shared parse that
  tolerates a missing, unreadable or unparseable file. The doctor data-source,
  UI knowledge-grounding, preview resource-spec and durable entrypoint-surface
  scans all use them. Each caller keeps its current outcome for a bad or
  missing file (grounding still catches only `SyntaxError`; the durable scan
  still lets parse errors propagate) — behavior is unchanged (bead apx-2vky).

- **One vendored claude-test-kit (#1774).** The duplicate `python/.ctk/ctk`
  copy is gone: the repo-root `ctk/` package — the source `caps init` vendors
  into other projects — is the single kit and now carries `pytest_plugin.py`.
  Python tests and pyright resolve `ctk` via `pythonpath` / `extraPaths`
  `[".."]` in `python/pyproject.toml`; behavior is unchanged.

- **pgvector-store constructor shared by the Lakebase memory and example
  stores (#1772).** `_init_pgvector_store` in `_memory_lakebase.py` now owns
  the `embedding_fn` / `embedding_dim` checks, the SQLAlchemy import and the
  common field assignments both `LakebaseMemoryStore` and
  `LakebaseExampleStore` constructors duplicated, and it validates
  `table_name` with the existing `validate_table_name` allowlist — closing
  the drift where `LakebaseExampleStore` interpolated an unchecked name into
  its DDL. Error messages keep each store's own wording (bead apx-3psw).

- **ResponsesAgent per-turn steps shared by the invoke and stream handlers
  (#1770).** Three nested helpers in `compile_to_responses_agent` now own what
  `non_streaming` and `streaming` each duplicated: `_run_sdk_turn` (the
  `use_sdk` branch — the `LlmAgent` assertion, the `OpenAICompatExecutor`
  build, `_run_executor_sync` and `_executor_events_to_items`),
  `_compile_turn_graph` (the `compile_to_langgraph` call with its conditional
  `request_context`, `tenant` and `checkpointer` arguments) and
  `_persist_turn` (the conversation append on the approval-pause and final
  paths, with the fresh response id, model and `is_new`). Each handler keeps
  its own differences — only `non_streaming` still wraps the compile in the
  `compile_to_langgraph` tracing span, and streaming events, session-budget
  checks and persistence keep their current order. No behavior change
  (bead apx-p8g1).

- **Databricks Apps bundle pieces shared by the project generator and
  `agents scaffold` (#1768).** `_project_yml.py` now defines the
  `artifacts.default.build` copy commands, the `apps.<name>` resource fields
  (`source_code_path: ./.build`, `user_api_scopes`) and the shared
  `config.command` / env prefix (`APX_MODEL`, MLflow variables) once, and
  both `_build_databricks_yml` and the `_SCAFFOLD_APPS_DATABRICKS_YML`
  scaffold template splice them in. Each emitter keeps its own comments and
  extra fields, so rendered output is byte-identical (bead apx-9yye).

- **History-replay walk shared by ChatAgent and ResponsesAgent (#1762).**
  `_history_replay_steps` in `_conversation.py` now owns the ConversationItem
  walk both `_conv_items_to_chat_msgs` and `_conv_items_to_lc_messages`
  duplicated: drop orphaned tool outputs, join message text blocks, coalesce
  consecutive `function_call` items that share a `response_id`, emit
  `function_call_output` and compaction steps, and skip `reasoning` and
  `native_tool`. Each agent still builds its own message types — chat keeps
  `ChatAgentMessage` ids, stored `arguments` and `name="tool"`; responses
  keeps the `HumanMessage`/`AIMessage` role mapping, `_coerce_args`,
  `ToolMessage` and `SystemMessage`. No behavior or public API change
  (bead apx-z8aa).

- **Lakebase vector-store construction defined once for the memory and
  example builders (#1755).** A shared `_build_lakebase_vector_store` in
  `_memory_wiring.py` now carries the pipeline `_build_memory_store` and
  `_build_example_store` each duplicated — `build_lakebase_engine`,
  `make_embedding_fn` and the store constructor with `embedding_dim`,
  `table_name or <default>`, `auto_create` and `ensure_extension`. Each
  caller passes its own store class and default table (`apx_memories` /
  `apx_examples`) and keeps its own validation, deprecation warning and
  unset-`$ENV_VAR` fail-open behavior. No behavior or public API change.

- **Eval MLflow bootstrap shared by `evaluate` and `eval_against_endpoint`
  (#1753).** A private `_mlflow_eval_bootstrap` in `_eval.py` now carries the
  pipeline both entry points duplicated — the lazy `import mlflow` with the
  `apx-agent[eval]` install hint naming the caller, and the
  `mlflow.set_experiment(experiment)` call wrapped in `RuntimeError` (only
  `evaluate` appends the Databricks workspace-path hint) — and a shared
  `_eval_with_recorded_versions` resolves default scorers and dispatches
  through `_evaluate_versioned` so both runs record the same resolved +
  pinned-judge versions. Each entry point keeps its own predict and
  pinned-prompt setup, so behavior and the public API are unchanged
  (bead apx-hp89).

- **agent.py edit pipeline defined once for the five dev-UI mutation routes
  (#1747).** A shared `_edit_agent_source` in `_dev_routes/_agent_edit.py` now
  carries the find, read, transform, compile, write and upload flow that
  `setup_save_agents`, `setup_set_agent_pattern` and `setup_compose` in
  `setup.py` and `create_new_tool` and `delete_tool` in `tools.py` each
  repeated — with the `compile(..., "exec")` check always running before any
  write. The helper reports outcomes (`_AgentEditResult`, plus the
  `_AgentEditSkip` a route's transform raises to keep its own early returns)
  instead of choosing responses: the setup routes keep their 404, their
  syntax/transform replies and the skip-when-unchanged write condition, the
  tools routes keep their default-status not-found and syntax replies and
  always write, and `delete_tool` still compiles as `agent_router.py`. No
  behavior or public API change.


- **File-or-UC eval dataset resolution defined once for `eval genie-space` and
  `handoff compare` (#1746).** A shared `_load_eval_dataset` in `cli.py` now
  carries the DATASET resolution both commands repeated line for line — a
  local file read with `eval_rows_from_file`, a `catalog.schema.table` name
  fetched with `get_eval_dataset` (`EvalDatasetError` surfaced as a
  `click.ClickException`), and the `click.BadParameter` fallthrough with
  `param_hint="DATASET"` — and hands back the managed dataset (`None` for a
  file) each command records afterwards. The commands keep their names,
  options, exit codes and messages, and `eval run` keeps its own EVALSET
  resolution (bead apx-i5b1). No behavior or public API change.

- **MCP mount lifecycle startup defined once for the two mounts (bead
  apx-9i9n).** A shared `_start_mcp_lifecycle` in `_wiring.py` (next to
  `_close_mcp_lifecycle`) now carries the lifespan startup both
  `mount_mcp_endpoints` and `mount_durable_protocol` duplicated —
  `setup_agent`, the no-agent-config early return, `_setup_mcp` with
  `app.state.mcp_mount_error` recording, entering the MCP lifecycle with the
  same failure handling and state cleanup, and the ready log. Each mount keeps
  its own log prefix and `app.state` key, and `mount_mcp_endpoints`'s MLflow
  autolog and trace-capture preamble stays in its own startup handler before
  the shared call. No behavior or public API change.

- **GitHub Actions job bootstrap and staging profile step defined once across
  the CI workflow templates (#1744).** Shared `_GH_JOB_BOOTSTRAP` and
  `_GH_CI_PROFILE_STEP` step-block constants in `_ci_templates.py` now carry
  the checkout / setup-uv / Python 3.11 / optional `FRAMEWORK_REPO_TOKEN`
  private-pin rewrites / `uv sync --group dev` preamble that all five GitHub
  jobs (`unit-tests`, `validate-and-deploy-staging`, `deploy-prod`, and the
  preview `up` and `down`) repeated, and the `~/.databrickscfg` `[ci]`-profile
  writer both preview jobs repeated. The workflow templates are composed from
  the blocks by plain string concatenation, each job's remaining steps stay
  explicit at the template, and the rendered files are byte-identical —
  pinned by digest in `test_ci_and_pinning.py` (bead apx-tkcm). No behavior
  or public API change.


- **ChatAgent per-turn setup defined once for `predict` and `predict_stream`
  (bead apx-mn5n).** A shared `_prepare_turn` + `_turn_graph` pair on the
  served ChatAgent now carries the setup both entry points repeated —
  capture-processor install, principal/tenant session scoping, request-context
  validation, conversation load-or-create, thread/checkpointer wiring and
  effective-message selection, auth resolution and user-hash span stamping,
  steering registration, the `compile_to_langgraph` call, the pre-turn session
  budget check, and input conversion with the resume-or-messages graph input.
  The per-entry-point differences stay explicit at each call site: `predict`
  keeps its `compile_to_langgraph` CHAIN span (`compile_span=`), each method
  keeps its own AGENT span name and `MODEL_STREAMING` attribute, and invoke
  vs. stream stays the caller's. No behavior or public API change.

- **ResponsesAgent per-turn setup defined once for the invoke and stream
  handlers (#1741).** A shared `_prepare_turn` context manager in
  `_responses_agent.py` now carries the setup `non_streaming` and `streaming`
  each repeated before their turn — dict-request coercion, the capture-
  processor install, tenant resolution and principal-scoped session keys,
  request-context validation, conversation load/create, AGENT span entry,
  OBO workspace/headers resolution and `user_hash`, tenant opening, trace
  session + response-id stamping, compaction, `graph_input` build, and the
  openai-compat fallback decision (non-`LlmAgent` and governance-guard
  refusals with their warnings). The handlers keep their own span identity —
  name, `OPERATION`, `MODEL_STREAMING` — their execution path and their
  response/event assembly, all unchanged.

- **UC Delta tools-table setup defined once for the two tools writers (#1743).**
  A shared `_ensure_tools_table` in `_publish.py` now carries the preamble
  `publish_tools_to_registry` and `publish_standalone_tools_to_registry` each
  repeated before their row writes — table-name validation, workspace-client
  resolution, the 3-part `CREATE SCHEMA IF NOT EXISTS`, `_TOOLS_DDL` with its
  warn-and-reraise, and the default governance tags with `kind="tools"`. The
  per-writer differences stay explicit at each call site: the standalone
  writer's deprecation warning (#1430) before the bootstrap, and each writer's
  own delete-then-insert logic after it. No behavior or public API change.

- **In-memory store batch insert and similarity ranking defined once for the
  memory and example stores (bead apx-ld9d).** Shared `_batch_embed_insert`
  and `_rank_candidates` in `_memory.py` now carry the pipelines
  `InMemoryMemoryStore.add_batch`/`recall` and
  `InMemoryExampleStore.add_batch`/`find_similar` each duplicated — the
  empty-input early return, the one batched embed of the discriminating
  field (`content` / `input`) or `None` embeddings, materialize and
  lock-guarded insert in input order, and the recency-normalized fallback
  (`1 - idx / n`, `0.0` when empty), single query embed, missing/empty
  embedding skip, cosine scoring, descending sort and top-k. Each store
  keeps its own filtering, text field, materializer and result type. No
  behavior or public API change.

- **Per-table OKF markdown enrichment loop defined once for
  `apply_table_enrichment` and `apply_uc_comments` (#1734).** A shared
  `_apply_per_table` in `_okf.py` now carries the pipeline both functions
  duplicated — resolve `tables/<table>.md`, parse the `OKFDocument`, run the
  function's own section updates through a callback, write back only on
  change, and the per-table `skipped` counting with its warning logs. A
  `_set_section_escaped` helper carries the escape-then-replace step for
  Overview/Joins/table comments; Examples stays unescaped so `###` headings
  and golden-query fences survive. No behavior or public API change.

- **Fleet action orchestration defined once for tag, repoint and backfill
  (#1736).** A shared `_run_fleet_action` in `cli.py` now carries the pipeline
  `fleet tag` and `fleet repoint` (and the hidden `fleet redeploy` alias) each
  duplicated — the `--schema`/`--catalog` validation, `_require_sdk` plus
  `_fleet_resolve`, the empty-selection text/JSON handling, the per-agent
  `try/except` `AgentOutcome` loop (repoint's `--fail-fast` stop included) and
  the summary rendering with its non-zero `SystemExit`. Each command passes its
  own per-agent action, and `fleet backfill` reuses the shared rendering tail
  (with its dry-run note) instead of repeating it. Dry-run, `--fail-fast`,
  text/JSON output and exit codes are unchanged. No public API change.

- **UC registry scan shared across the Apps canary/release/prod readers
  (#1735).** A private `_scan_full_versions` in `_apps_registry.py` now
  carries the pipeline `find_latest_canary_version`, `list_apps_releases`
  and `get_latest_prod_version` each duplicated — enter
  `_uc_registry_context(profile)`, resolve the `MlflowClient` (or the
  injected one), page every version summary with `_all_version_summaries`,
  and hydrate each full `ModelVersion`. Each reader keeps its own tag
  filtering, ordering and result shaping, so signatures, return types,
  error propagation and paging are unchanged (bead apx-9b98). No behavior
  or public API change.


- **Remote transport selection and SDK-to-HTTP fallback defined once for the
  text and control-aware run paths (#1732).** A shared `_dispatch` in
  `_remote.py` now carries the pipeline both `_run_with_incoming_headers` and
  `run_with_control` duplicated — header setup, the long-task `_stream_via_sdk`
  branch with no HTTP fallback, the Apps SDK attempt gated on no durable peer
  and no request-user token (`_sdk_drops_user_token`, #903), and the
  direct-HTTP fallback — and returns the raw outcome (streamed text, SDK
  response or HTTP reply) so each caller keeps its own parsing outside the
  transport fallback: a malformed payload is never replayed over HTTP. Each
  path keeps its result shape — text for the former, `_RemoteReply` for the
  latter (bead apx-b3l9). No behavior or public API change.

- **Timed chat-completion invocation shared by the dev-UI judge and replay
  routes (#1730).** `_timed_completion` in `_model_call.py` now carries the
  pipeline both `eval_judge` and `replay_llm` duplicated — the
  `time.monotonic()` timer, the client construction and
  `chat.completions.create` call, the defensive reply-text extraction (empty
  when `choices` are empty or the message is missing), and the `200`
  `ok: false` error response with `duration_ms`. Each route keeps its own
  request validation, messages, text post-processing (the judge strips and
  parses a verdict, replay returns the text as-is) and success response
  shape (bead apx-eghu). No behavior or public API change.

- **UC Delta agent-registry table setup and ownership gate defined once for
  the three registry writers (#1731).** A shared `_prepare_registry_write` in
  `_publish.py` now carries the preamble `publish_to_registry`,
  `register_sandbox_preview` and `promote_agent_to_prod` each repeated before
  their MERGE — table-name validation, the workspace host and calling
  principal, the 3-part `CREATE SCHEMA IF NOT EXISTS`, `_REGISTRY_DDL` +
  `migrate_registry_schema`, and the `_assert_registry_owner` gate (#464).
  The per-writer differences stay explicit at each call site: the registry vs
  sandbox agent-id key, `publish_to_registry`'s endpoint-type validation
  before any SQL, its warn-and-reraise around the DDL/migration
  (`warn_ddl_errors=`), its default-tag application, and its post-setup
  `now` resolution (bead apx-miiw). No behavior or public API change.

- **Workflow step execution defined once for the Delta and in-memory engines
  (bead apx-xm5j).** A shared `_execute_uncached_step` in
  `workflow/engine.py` now carries the cache-miss flow both `DeltaEngine.step`
  and `InMemoryEngine.step` duplicated — monotonic timing around the handler,
  `StepRecord` construction for the failed and completed outcomes, and
  persistence on both paths before the result is returned or the handler's
  exception re-raised. Each engine keeps its own cache lookup and persist
  callback, and the in-memory engine's deep-copied record output and
  `run.updated_at` refresh stay explicit parameters of the helper. No behavior
  or public API change.

- **Conversation load-or-create pipeline defined once for ChatAgent and
  ResponsesAgent (#1726).** A shared `_load_or_create_conv` in
  `_conversation.py` (next to `_save_conv_turn`) now carries the two-stage
  pipeline both `_load_or_create_conversation` copies duplicated — resolve
  `conv_id` from `custom_inputs`, `get_conversation` and, when missing,
  `create_conversation(..., agent_id=...)` degrading to `None`, then a
  separate history `try` (the #488 guarantee: a `list_items` failure degrades
  to empty history while keeping `conv_id` and `is_new` so the turn still
  persists) with the newest-first `order="desc"` window reversed to
  chronological order. The per-runtime `custom_inputs` key order stays an
  explicit `keys=` parameter — ChatAgent `("session_id",)`, ResponsesAgent
  `("thread_id", "session_id")` — and ChatAgent's compaction stage and
  message conversion run through a `convert=` callback inside the history
  `try`. Both runtime loaders keep their names, result types and logging. No
  behavior or public API change.

- **Lakebase pgvector similarity query defined once for the memory and
  example stores (#1727).** A shared `_query_similar_rows` in
  `_memory_lakebase.py` now carries the retrieval pipeline both
  `LakebaseMemoryStore.recall` and `LakebaseExampleStore.find_similar`
  duplicated — ensure schema, embed the query, bind `_vector_literal` as
  `query_vec`, assemble `WHERE` from the owner clause, the optional filters
  and the tags overlap clause plus `embedding IS NOT NULL`, run the
  cosine-distance `SELECT ... ORDER BY embedding <=> ... ASC LIMIT :k` with
  the error-propagating execute, then pop the score column and map the rows.
  Each store keeps its own owner clause, optional filters, columns, score
  alias, result type and row mapper, and the recall-only embedding-dimension
  check (M30) stays in `recall`, so scores, ordering and error propagation
  (H21, #380) are unchanged (bead apx-j89o). No behavior or public API
  change.

- **Lakebase pgvector `add_batch` and filtered `list` defined once for the
  memory and example stores (#1721).** `_add_batch_rows`, `_query_list_rows`
  and `_tags_overlap_clause` in `_memory_lakebase.py` now carry the pipelines
  both `LakebaseMemoryStore` and `LakebaseExampleStore` duplicated — the
  empty-batch short-circuit, one embedding call over every item's text,
  materialize and insert, and the owner clause plus optional filters, `ORDER
  BY updated_at DESC LIMIT :limit`, and the error-propagating connect and
  execute. Each store keeps its own text field, optional filters, column list
  and row mapper, so an empty batch still returns `[]` without touching the
  database and `list` still lets infrastructure errors propagate (H21, #380)
  (bead apx-wffh). No behavior or public API change.

- **Per-request OBO workspace-client and identity-header resolution defined
  once for ChatAgent and ResponsesAgent (#1722).** A shared
  `resolve_ws_and_headers` in `_obo.py` now carries the pipeline both
  `_resolve_ws_and_headers` and `_resolve_ws_and_headers_for_request`
  duplicated — `extract_obo_headers`, the per-request user client from the
  OBO `user_token`, the ambient service client, and the
  `DatabricksAppsHeaders` built whenever a `user_token` or `user_id` is
  present (`None` with no identity, #467). The two per-runtime differences
  stay explicit parameters: the ResponsesAgent runtime passes the inbound
  Apps request headers, and only the ChatAgent runtime builds an ambient user
  client outside an App. The result is one shared dataclass and `_WsAndHeaders`
  / `_WsAuth` keep working as its names (bead apx-7pj4). No behavior or public
  API change.

- **One shared UTC timestamp helper for event dispatch and policy (#1570).**
  The identical `_now` / `_utc_now_iso` copies in `_event_dispatch.py` and
  `_policy.py` now reuse the shared `_clock._now`; both keep their old private
  names importable. No behavior or public API change.

- **Migrate loader by-ref lookup defined once for the Knowledge Assistant and
  Supervisor Agent loaders (#1717).** A shared `_load_by_ref` in
  `migrate/ka.py` now carries the sequence both `_load_ka` and
  `_load_supervisor` duplicated — prefix the ref with the resource prefix
  unless already prefixed, get by resource name, ignore `NotFound`, scan the
  list for a matching `display_name` and re-fetch that match by its `.name`,
  else raise `LookupError` — with the prefix, the accessor method names and
  the object name for the error message passed in per loader. Both loaders keep
  their names, signatures, lookup order and exact error messages
  (bead apx-lpex). No behavior or public API change.
- **Dev-UI warehouse fallback defined once for the tools schema and suggest
  routes (#1718).** `_query_first_accessible_warehouse` in `_schema.py` now
  carries the loop both routes duplicated — try the configured warehouse, then
  every warehouse with an id from `warehouses.list()` in listing order, raising
  `RuntimeError` naming the configured id when none succeed. Each route keeps
  its own per-warehouse query and terminal-failure policy (`RuntimeError`
  propagating into the schema-context degrade, `{}` in suggest), so try order
  and end behavior are unchanged (bead apx-jlkw). No behavior or public API
  change.

- **Conversation-turn persistence defined once for ChatAgent and ResponsesAgent
  (#1713).** A shared `_save_conv_turn` in `_conversation.py` now carries the
  steps both `_persist_conv_turn` helpers duplicated — the store/id no-op guard,
  the append, the new-conversation title synthesized from the first user
  message, and the warning (turn not saved) on failure. The helpers hand over
  their item conversion as a callable so it still runs only after the guard;
  each agent keeps its own conversion and the names tests patch are unchanged
  (bead apx-kkxr). No behavior or public API change.

- **Lakebase pgvector schema setup defined once for the memory and example
  stores (#1710).** `_run_schema_ddl` in `_memory_lakebase.py` now carries the
  latch check, the optional `CREATE EXTENSION`, DDL execution and the failure
  warning that `LakebaseMemoryStore._ensure_schema` and
  `LakebaseExampleStore._ensure_schema` used to duplicate; each store keeps
  its own table and index DDL, and `_created` latches only after the DDL
  succeeds — the example store used to set it before running the DDL, so a
  transient or permission failure was never retried (bead apx-pm09). No
  public API change.

- **Project-plan loading defined once for doctor and the Genie grant commands
  (#1711).** `load_project_config` (legacy-TOML rejection plus the agent config
  load) and `build_project_plan` (resolve, finalize and compile the
  authorization plan) in `_genie_access.py` now carry the sequence that
  `_doctor.check_declared_tools` and `_genie_access.load_project_plan` used to
  duplicate; doctor keeps its gate ordering, error handling and FAIL/SKIP
  mapping unchanged (bead apx-4oqo). No behavior or public API change.

- **Agent Bricks extra now installs 0.14.x (#1707).** The `agentbricks` extra
  and every place that named the range — the durable-doctor fix hint, the
  readiness sweep, the langgraph migration skill, its example, the migrate
  check pin hint, and the matching test fixtures — moved to
  `>=0.9.0,<0.15`, and the lock resolves 0.14.0. 0.14.0 changes no CLI,
  agent.toml, or Requires-Dist; it keys LangGraph pending writes in
  `DatabricksSessionStoreSaver` by `(task_id, WRITES_IDX_MAP.get(channel, idx))`
  so a node with several interrupts resumes, which apx picks up by
  instantiating that saver. `_durable_agent.py` needs no change.
  `docs/running/agentbricks-cli-changelog.md` has the full 0.14.0 entry.

- **Gates verified for the shared trace-search-result normalization (#1564).**
  On current main, `uv run pyright src/apx_agent/` (0 errors), the full
  pytest suite and `pre-commit run --all-files` all pass for the
  `_trace_records` helper shared by chain eval and trace export
  (bead apx-0tpl). No behavior or public API change.

- **Bead-line PRs join the bead-close merge gate.** On merge, the beads
  close gate now also grades an issue-less bead named on a `Bead: <id>` line
  of the pull-request body, with the same rule as a closing-keyword issue's
  bead: the graded acceptance-criteria checklist must be fully checked with at
  least as many items as the bead's criteria, and the bead closes, is ticked
  and graded, or is held with a comment. A `Bead:`-named bead that has a
  linked GitHub issue still follows that issue; a bead reachable by both paths
  is graded at most once; a `Bead:` id that is not on the hive is logged and
  skipped; re-running the merge job posts nothing new and leaves closed beads
  closed. The `bead-ref` check applies the same graded-checklist requirement
  to a PR whose only bead reference is such a `Bead:` line, so the check and
  the merge gate agree.

- **One last-message content fallback in the LangGraph final-text helper
  (#1640).** The identical last-message read written out twice in
  `_final_text_from_messages` (`_langgraph_executor.py`) — once on the
  `langchain_core` ImportError path and once after the reverse loop finds no
  AI message without tool calls — now lives once in a private
  `_last_message_text` helper; both paths call it. No behavior or public API
  change.


- **One shared 503 response for the conversations dev routes (#1635).** The
  identical `JSONResponse({"error": "conversation store unavailable"}, 503)`
  returned by `list_conversations_api` and `list_conversation_items_api`
  (`_dev_routes/conversations.py`) now lives once in a private
  `_store_unavailable_response` helper in the same module; each route keeps
  its own log line. No behavior or public API change.

- **One violation message for the handoff non-fully-qualified table check
  (#1645).** The identical
  `"{location} references non-fully-qualified table {ref!r} (want catalog.schema.table)"`
  f-string written out in `check_tables_fqn` (`_handoff_lint.py`) for a string
  under a table key and for a string inside a `tables` list now lives once in
  a private `_fqn_violation` helper; both call sites use it, keeping their own
  locations (`here` vs `here[i]`). No behavior or public API change.

- **One failed-tool-call record for the OpenAI-compatible executor (#1642).**
  The error `ToolCallComplete` yield and the `{"error": ...}` tool message
  append written out twice in `OpenAICompatExecutor.run_turn`
  (`_claude_sdk_executor.py`) — once for an unknown tool, once for a tool
  that raises — now live once in a `_record_tool_failure` helper; both paths
  call it and keep their own warning line. No behavior or public API change.

- **One fail-closed guard for native policy apply and verify (#1639).** The
  identical `_require_profile(profile)` call plus the
  `ServicePolicyCapabilityError` on unsupported operations written out at the
  top of `apply_native_policy_plan` and `verify_native_policy_plan`
  (`_service_policies_native.py`) now lives once in a private
  `_require_executable_plan` helper in the same module; both entry points call
  it and the profile check still runs first, before any transport call. No
  behavior or public API change.


- **One before_model hook check for `on_llm_start` and `on_chat_model_start`
  (#1637).** The duplicated None check, `_run_hook` call and log-and-reraise
  in `_callbacks.py` now live once in a private `_fire_before_model` helper;
  both callbacks call it with their own hook argument (prompts vs messages).
  No behavior or public API change.


- **One HTTP POST + status check for the plain and durable remote paths
  (#1636).** The identical `AsyncClient(timeout=...)` open, JSON POST with the
  content-type header and `_reply_error` raise for status `>= 300` written out
  in `_post_via_http` and `_post_durable` (`_remote.py`) now lives once in a
  private `_post_json` helper; both methods call it and keep their own response
  parsing and `_last_http_url` bookkeeping. No behavior or public API change.

- **One install-location suffix for the missing-SHA explanations (#1632).** The
  identical `location = f" from {url_str!r}" if url_str else ""` suffix built
  by both branches of `_explain_missing_vcs` (`_meta.py`) — editable install
  and local-path install — is now computed once above the branches; each keeps
  its own message. No behavior or public API change.

- **One invalid-config check for Genie space plan and promote (#1629).** The
  identical `validate_config` call and `GenieSpaceConfigError` raise copied
  into `plan` and `push_to_recorded` (`_genie_space_as_code.py`) now lives
  once in a private `_require_valid` helper; both call it first, still before
  any workspace call. No behavior or public API change.

- **One capability-pattern check for `StepUnavailableError` and
  `check_unavailable` (#1627).** The identical
  `[A-Za-z_][A-Za-z0-9_.-]{0,127}` fullmatch copied into
  `StepUnavailableError.__init__` and `check_unavailable`
  (`_step_contract.py`) now lives once in a module-level compiled
  `_CAPABILITY`; both call it and keep the same behavior (the `"agent"`
  fallback, the `TypeError` for a non-string capability, and non-string
  declared capabilities being ignored). No behavior or public API change.

- **One missing-principal check for the session and memory store grants
  (#1625).** The identical "the app has no service principal"
  `ClickException` copied into `_ensure_session_store` and
  `_grant_memory_store` (`_app_space.py`) now lives once in a private
  `_require_grant_principal` helper; each helper keeps its own store kind in
  the message and its later create, grant and error handling. No behavior or
  public API change.

- **One app-candidate URL dedupe for the workspace and environment discovery
  sources (#1623).** The identical normalize-and-dedupe step copied into the
  workspace-apps loop and the `APX_DISCOVER_APP_URLS` loop in
  `discover_app_agents` (`_apps_discovery.py`) — stripping the trailing `/`,
  skipping URLs already seen and appending the candidate — now lives once in a
  private `_collect_candidates` helper; both sources feed it. Workspace apps
  still win over environment candidates and the candidate order is unchanged.
  No behavior or public API change.


- **One explicit-service_ws check for both session-store branches of the
  durable agent server builder (#1621).** The identical `service_ws is None`
  check and error copied into the `session_keys` branch and the plain
  `session_store` branch of `compile_to_durable_agent_server`
  (`_durable_agent.py`) now lives once in a private `_require_service_ws`
  helper; both branches call it. No behavior or public API change.

- **One reserved-state-key guard for the state proxy write and delete
  (#1619).** The identical check copied into `StateProxy.__setitem__` and
  `__delitem__` (`_state_proxy.py`) — the reserved native artifact key raises
  `ValueError`, then `reject_app_write` rejects `app:` keys — now lives once
  in a private `_reject_reserved_or_app_write` helper; both methods call it.
  No behavior or public API change.


- **One unknown-platform-operation error in the platform client resolver
  (#1618).** The identical `ValueError(f"{operation.operation} is not a
  WorkspaceClient operation")` raised five times in `_resolve`
  (`_platform_client.py`) — unknown service, service not a property with a
  getter, getter return annotation not a type, unknown method, method not a
  function — now comes from one private `_unknown_operation` helper; each
  site keeps its own chaining (the two `AttributeError` cases still raise
  `from None`). No behavior or public API change.

- **One checkpoint-and-notify step for pending and running durable SQL
  statements (#1617).** The identical step copied into `run_sql_durable`
  (`_sql_durable.py`) before polling starts and inside the polling loop —
  reading the statement's state name, writing the `{state, statement_id,
  updated_at}` checkpoint, and notifying progress — now lives once in a
  private `_checkpoint_in_flight` helper; both call sites use it. No behavior
  or public API change.

- **One optional trace-search argument builder for Genie harvesting and eval
  dataset loading (#1616).** The identical truthy-only step copied into
  `genie_turns_for_dataset` (`_genie_harvest.py`) and `traces_for_dataset`
  (`_eval_datasets.py`) — adding `filter_string` and `max_results` to the
  trace search only when they are truthy — now lives once in a
  `search_traces_kwargs` helper in `_mlflow_tracing.py`; each caller keeps its
  own base arguments (`include_spans` only for the harvest). No behavior or
  public API change.


- **One catalog/schema leaf render for the data and coworker graph agents
  (#1615).** The identical rendering copied into `_render_leaf` for the
  `{"data", "data_agent"}` and `{"coworker", "coworker_agent"}` kinds — adding
  the class name to `imports`, popping and requiring `catalog`/`schema`,
  joining the two reprs with the remaining constructor kwargs, and emitting the
  assignment — now lives in one branch keyed off the shared `_LEAF_CLASSES`
  mapping, with the error label derived from the class name. No behavior or
  generated-output change.

- **One JSON-object body check for the optimize and promote instruction routes
  (#1614).** The identical `await request.json()` plus "must be a JSON object"
  422 check copied into `optimize_instructions` and `promote_instructions`
  (`_dev_routes/edit.py`) now lives once in a private `_json_object_body`
  helper; both handlers call it and keep their later field validation. No
  behavior or public API change.


- **One trusted-principal gate and namespace-prefix rule for managed memory
  list and recall (#1613).** The identical check and prefix shaping copied
  into `ManagedMemoryStore.list` and `ManagedMemoryStore.recall`
  (`_memory_managed.py`) — a blank `principal_id` raises the trusted-principal
  `ValueError`, and the namespace becomes `/memories/<namespace>/` or `None` —
  now live once in private `_require_trusted_principal` and
  `_namespace_prefix` helpers; both methods call them. No behavior or public
  API change.

- **One enforced-deny loop for the local input and model Service Policy checks
  (#1612).** The identical `_check` body copied into
  `LocalServicePolicyAdapter.for_input` and `for_model`
  (`_service_policies_local.py`) — the disabled check, the
  `json.dumps(..., default=str)` content serialization, and the per-attachment
  `ON_CALL` evaluation that stops at the first enforced deny — now lives once
  in a private `_call_deny_message` method; `for_input` returns the message
  and `for_model` raises it as `PermissionError`, each keeping its own default
  message. No behavior or public API change.

- **One owner check for the A2A task store's `get` and `get_inflight` lookups
  (#1611).** The identical lookup-and-owner-check copied into `TaskStore.get`
  and `TaskStore.get_inflight` (`_a2a.py`) — a missing id and a mismatched
  owner both return `None` so callers cannot probe other users' task ids, and
  a `None` owner matches only a `None` caller — now lives once in a private
  `TaskStore._owner_matched` helper; both lookups call it, still under the
  same lock. No behavior or public API change.

- **One stripped-text check for the gateway refusal text helpers (#1610).** The
  identical string check, strip and empty check copied into `_short_text` and
  `_reason_text` (`_gateway_refusal.py`) now lives once in `_reason_text`;
  `_short_text` calls it and keeps its own limit and newline checks on the
  stripped text. No behavior or public API change.

- **One candidate-key string lookup for assessment names and rationales
  (#1609).** The identical key walk and first-match return copied into
  `_assessment_name` and `_assessment_rationale` (`_labeling.py`) now lives
  once in a private `_first_usable_string` helper; each caller keeps its own
  candidate keys and emptiness test (a whitespace-only name is still
  returned, a whitespace-only rationale is skipped, and a returned rationale
  keeps its surrounding whitespace). No behavior or public API change.

- **One blank-string check for the three service policy validators (#1608).**
  The identical blank rejection copied into `ServicePolicy._non_empty`,
  `ServicePolicyTarget._target_must_be_non_empty` and
  `ServicePolicyAttachment._non_empty` now lives once in a private
  `_require_non_blank` helper in `_service_policies.py`; each validator keeps

- **One durable-target compatibility check for the Apps API deploy and doctor
  preflight (#1607).** The identical `inspect_target(..., target="durable_agent_server")`,
  declared-memory test and conditional `require_compatible()` copied into
  `deploy_apps_api` and `preflight_apps_api` (`_apps_api_deploy.py`) now lives
  once in a private `_require_durable_target_compatible` helper; both call it,
  and the declared-memory `long_term_memory` exception is unchanged. No
  behavior or public API change.


- **One pass-rate formatter for the handoff comparison verdict and the
  migration parity report (#1606).** The identical `_pct` copied into
  `_handoff_compare.py` and `migrate/parity.py` — `"n/a"` for a missing rate,
  otherwise `f"{rate * 100:.0f}%"` — now lives once as a private helper in
  `_percentile.py`; both modules import it. No behavior or public API change.

- **One `Annotated` marker scan for the FastAPI and state dependency checks
  (#1605).** The identical `get_origin(annotation) is Annotated` gate and
  `get_args` scan copied into `_is_fastapi_dependency` and
  `_is_state_dependency` (`_inspection.py`) now lives once in a private
  `_annotated_args` helper; each checker keeps its own metadata test
  (`isinstance` vs identity). No behavior or public API change.

- **One per-request executor setup for the compile run and stream entry
  points (#1604).** The identical setup copied into `run_via_compile` and
  `stream_via_compile` (`_compile_run.py`) — resolving the model, the OBO
  user client and the service client, then building the `LangGraphExecutor`
  — now lives once in a private `_request_executor` helper; both entry points
  call it and keep their own event loops. No behavior or public API change.

- **One cancellation-token lifecycle for the sync and async `cancellable`
  wrappers (#1603).** The identical setup and cleanup copied into `_wrapper`
  and `_async_wrapper` (`_cancellation.py`) — creating the `CancelToken`,
  registering it when a registry is given, injecting it as `cancel_token` for
  cooperative targets via `setdefault`, and unregistering it in `finally` —
  now lives once in a private `_token_lifecycle` context manager; both
  wrappers run their supervised call inside it. No behavior or public API
  change.


- **One recall and remember body for the dep-injected and resolver memory
  tools (#1602).** The identical post-principal bodies copied into
  `_recall_dep` / `_recall_resolver` and `_remember_dep` /
  `_remember_resolver` in `_memory_tools.py` — the `NO_PRINCIPAL` guard,
  the `RecallOptions` call with the namespace and tag defaults and the
  markdown formatting, and the `store.add` + saved-id message — now live
  once in private `_recall_shared` / `_remember_shared` helpers; each tool
  version passes its own principal provider (a zero-arg callable, so
  `remember` still validates `importance` before any resolver runs). The
  `forget` tools are unchanged. No behavior or public API change.

- **One Genie binding-call tagging rule for the sync and async wrappers
  (#1601).** The identical time-and-tag body copied into `tagged_func` and
  `tagged_coroutine` in `_tag_genie_bindings` (`_platform_tools.py`) — timing
  the call from `time.monotonic()`, tagging the error with the binding mode,
  space id and latency then re-raising, or tagging the result with the tool
  name and latency and returning it — now lives once in a private
  `_tagged_binding` context manager; both wrappers run their call inside it.
  No behavior or public API change.


- **One `_session_budget` cap lookup for `cap_for` and `usd_cap_for` (#1600).**
  The identical lookup copied into both readers in `_budget.py` — read
  `getattr(agent, "_session_budget", None)`, return `None` when there is no
  budget or the key is missing — now lives once in a private `_budget_value`
  helper; both readers call it and keep their own conversions (`cap_for`
  returns the stored token value unchanged, `usd_cap_for` still wraps in
  `float`). No behavior or public API change.

- **One suggest-then-create tool flow for the setup and wizard dev UI routes
  (#1599).** The identical description-to-tool chain copied into
  `setup_create_tool` and `wizard_generate_tools` (`_dev_routes/setup.py`) —
  stripping the description, the 400 on a blank one, and the
  `/_apx/tools/suggest` then `/_apx/tools/new` calls over the ASGI transport —
  now lives once in a private `_suggest_then_create_tool` helper; both routes
  call it. No behavior or public API change.

- **One explicit-value-or-env default lookup for the bootstrap target and
  tracking URI (#1598).** The identical defaulting copied into
  `_resolve_target` and `_resolve_tracking_uri` (`bootstrap.py`) — return the
  explicit value when truthy, otherwise read the env var at call time, else
  the module default — now lives once in a private `_resolve_with_env_default`
  helper; both resolvers call it. No behavior or public API change.

- **One best-effort attribute cleanup for the checkpointer-pool and store-engine
  shutdown helpers (#1597).** The identical best-effort shape copied into
  `close_checkpointer` and `dispose_store_engine` (`_memory_wiring.py`) —
  read a pool-owning attribute, call its `close`/`dispose`, swallow and
  debug-log any failure — now lives once in a private
  `_best_effort_attr_cleanup` helper; both helpers keep their names,
  signatures, docstrings, attribute, method and exact debug message. No
  behavior or public API change.


- **One attachment-field lookup for the two Genie message extractors (#1596).**
  The identical loop copied into `_extract_text` and `_extract_generated_sql`
  (`genie.py`) — returning `str(...)` of the first attachment whose field and
  nested value are both truthy, `""` otherwise — now lives once in a private
  `_first_attachment_value` helper; both extractors call it with their own
  field accessors. No behavior or public API change.

- **One regular-expression compile check for the tenant and identity pattern
  fields (#1595).** The identical `_compiles` field validator copied into
  `TenantSqlConfig` (on `tenant_pattern`) and `QueryIdentityConfig` (on
  `claim_pattern`) — try `re.compile(value)`, raise a `ValueError` naming the
  field on `re.error` — now lives once in a private `_compiling_pattern`
  helper in `_models.py` that takes the field name; both validators call it.
  No behavior or public API change.


- **One accessor for an agent's tool functions and sub-agent URLs (#1594).**
  The identical "if it's an `LlmAgent`, copy the attribute, else `[]`" logic in
  `_agent_tools` and `_agent_sub_agent_urls` (`_topology.py`) now lives once in
  a private `_agent_list_attr` helper taking the attribute name; both helpers
  keep their names and signatures. No behavior or public API change.

- **One MCP-lifecycle shutdown for the two MCP mount functions (#1593).** The
  identical shutdown handler copied into `mount_mcp_endpoints` and
  `mount_durable_protocol` (`_wiring.py`) — reading the mount's lifecycle off
  `app.state`, a no-op when absent, awaiting `__aexit__(None, None, None)`,
  and logging the mount-prefixed warning on failure — now lives once in a
  private `_close_mcp_lifecycle` helper; both mounts call it with their own
  state key and mount name. No behavior or public API change.

- **One caller-principal check for the six hub routes (#1592).** The identical
  `extract_obo_headers` lookup, `user_id`-or-`user_email` fallback and 401
  written out in each of the register/list/get/deregister/refresh/invoke hub
  routes (`_dev_routes/hub.py`) now lives once in a private
  `_hub_caller_principal` helper; all six routes call it, and the invoke route
  still runs `_ws_prefer_obo` first. No behavior or public API change.

- **One identifier slug and digest for the two resource name helpers (#1591).**
  The identical slug construction copied into `_slugify` and `_bounded_name`
  (`_resources.py`) — catalog/schema prefix drop, `_YML_NAME_SAFE` filter,
  `./: ` → `-`, `-_` strip, `--` collapse — now lives once in a private
  `_resource_slug` helper, and the 8-character `sha256(f"{kind}:{identifier}")`
  digest in a private `_resource_digest` helper; both callers keep their own
  fallback, kind suffix and truncation. No behavior or public API change.

- **One `apx.apps.app_name` tag key for the Apps registry and the fleet
  resolver (#1552).** The `APP_NAME_TAG` constant defined twice, in
  `_apps_registry.py` and `_fleet.py`, now lives once in `_apps_registry`;
  `_fleet` imports it and keeps `_fleet.APP_NAME_TAG` importable. No behavior
  or public API change.


- **One status-entry content-field lookup in the Omnigent conformance kit
  (#1589).** The identical lookup copied into `_step_state` and `_content_text`
  (`_omnigent_conformance.py`) — reading `entry.get("content")` and returning
  `_text(content.get(key))` when it is a `Mapping`, else `None` — now lives
  once in a private `_content_field` helper that takes the key; both helpers
  call it with `"status"` and `"text"`. No behavior or public API change.

- **One decision path for the approve and deny approval routes (#1588).** The
  two dev-UI routes `POST /_apx/approvals/{id}/approve` and `…/deny` —
  identical apart from the store method they call: store lookup, the
  no-store and unknown-id 404s, and the `{id, status, decided_by, decided_at}`
  body — now share one private `_decide_approval` helper in
  `_dev_routes/approvals.py`; each route keeps its own decorator, docstring
  and store method. No behavior or public API change.

- **One request-header reading for the two request tenant resolvers
  (#1587).** The identical header reading copied into
  `resolve_request_tenant_id` and `resolve_optional_request_tenant_id`
  (`_tenant_sql.py`) — coercing the request headers, reading the upstream
  caller from `X-Forwarded-User` / `X-Forwarded-Email`, and the tenant from
  `cfg.tenant_header` — now lives once in a private `_resolve_request_tenant`
  helper that receives the strict or optional resolver as an argument. No
  behavior or public API change.


- **One dict-or-instance options coercion for recall and find-similar prompt
  assembly (#1585).** The identical coercion copied into
  `_coerce_recall_options` and `_coerce_find_options` (`_prompt_assembly.py`)
  — instance passthrough, mapping copy, `tags` list-to-tuple normalization,
  dataclass construction — now lives once in a private `_coerce_options`
  helper; both call sites call it with their options class. No behavior or
  public API change.

- **One bundle-deploy failure check for Apps hot-swap and canary promote
  (#1583).** The identical `returncode` check and `RuntimeError` copied into
  `hot_swap_apps` (`_hot_swap_apps.py`) and `promote_canary_app`
  (`_canary_apps.py`) now lives once in a private `_raise_if_deploy_failed`
  helper in `_canary_apps.py`; each caller keeps its own command description
  (hot-swap's includes the `--var` override). No behavior or public API change.

- **One HTML-escape `esc` helper for the Hub and Probe dev UI pages (#1581).**
  The identical `const esc = (s) => String(...)` arrow function copied into the
  Hub (`_ui_hub.py`) and Probe (`_ui_probe.py`) page scripts now lives once as
  `_ESC_JS` in `_ui_nav.py`; both templates interpolate it, keeping each page's
  own comment and indentation. No behavior or public API change.

- **One inline `escHtml` helper for the dev UI Setup and Edit pages (#1579).**
  The identical HTML-escape function embedded in the Setup page template
  (`_ui_setup.py`) and the Edit page template (`_ui_edit.py`) now lives once
  in `_ESC_HTML_JS` in `_ui_edit.py`; both templates interpolate it, each page
  keeping its own comment line above the helper. No behavior or public API
  change; the rendered pages are byte-for-byte unchanged.

- **One human-source conversion for the trace feedback MLflow wrappers
  (#1577).** The identical string-source-to-`AssessmentSource` conversion in
  `_DefaultMlflowApi.log_feedback` (`_trace_feedback.py`) and
  `_OBOTraceFeedbackApi.log_feedback` (`_trace_feedback_api.py`) now lives
  once in a private `_human_source` helper in `_trace_feedback.py`; both
  wrappers import it and keep their own call paths. No behavior or public API
  change.


- **One caller-OBO-token lookup for the sync delegation path and the sub-agent
  task snapshot (#1576).** The identical `headers.token` → durable-host
  `auth_headers()` fallback written out in `_agent_tool.py` and
  `_sub_agent_tasks.py` now lives once in `_obo.resolve_caller_token`; both
  call sites use it, each keeping its own no-token / no-headers handling. No
  behavior or public API change.

- **One Lakebase OAuth token lookup for the checkpointer pool and the SQLAlchemy
  engine (#1568).** The identical
  `ws.config.authenticate()["Authorization"].split(" ", 1)[1]` written out in
  the checkpoint pool's `_mint_token` and the engine's `do_connect` listener now
  lives once in a private `_lakebase_oauth_token` helper in
  `_lakebase_engine.py`; both hooks call it and still mint fresh per connection.
  No behavior or public API change.

- **One tool-name slugifier for publish, HTTP tools and MCP consumption
  (#1566).** The slug rule duplicated into `_publish.py` now delegates to the
  shared `_tool_slug._slug` with the same `"tool"` fallback; `_publish._slug`
  stays importable and callable with one argument. No behavior or public API
  change.


- **One built-page server for the Topology and Discover dev UI routes
  (#1565).** The identical exists-check / 503 "not built" response /
  `FileResponse` serving copied into `topology_index` and `discover_ui` now
  lives once in a private `_built_page.py`; both routes call it with their own
  page file and UI name. No behavior or public API change.

- **One run-or-offload coroutine runner for the MCP consumer and stateful
  tools (#1563).** The identical run-in-a-worker-thread-when-a-loop-is-running
  bridge copied into `_run_sync` (`mcp_consume.py`) and the async-stateful
  `_sync_bridge` (`_state_tool.py`) now lives once in a private
  `_coro_runner.py`; both call it and keep the same behavior (current thread
  with no running loop, one worker thread with its own loop otherwise, and no
  contextvars copy into the worker). No behavior or public API change.

- **One model-choice and model-client start for the dev UI judge and replay
  routes (#1562).** The identical model pick, "No model configured" 400 and
  lazy `databricks_openai` import with its 500 copied into the judge route
  (`_dev_routes/eval_ui.py`) and the replay route (`_dev_routes/replay.py`)
  now live once in a private `_model_call.py`; both routes import it. The
  import still resolves `databricks_openai.AsyncDatabricksOpenAI` at request
  time. No behavior or public API change.

- **One `[tool.apx.preview]` list-of-strings check for the Genie and UC
  providers (#1560).** The identical missing-setting and non-blank-string-list
  validation in `resolve_genie_space_files` (`_preview_genie.py`) and
  `_uc_include_list` (`_preview_uc.py`) now lives once in a private
  `_preview_string_list` helper in `_preview_lakebase.py`; each provider keeps
  its own error message. No behavior or public API change.

- **One cached-step replay rule for the Delta and in-memory workflow engines
  (#1559).** The identical replay branch copied into `DeltaEngine.step` and
  `InMemoryEngine.step` — a completed step returns a deep copy of its stored
  output, any other status raises `StepFailedError` — now lives once in a
  private `_replay_cached_step` helper in `workflow/engine.py`; both engines
  call it after their own store lookup. No behavior or public API change.

- **One `information_schema.columns` query for schema introspection and the
  dev UI tools route (#1556).** The identical statement execution and
  `{table: ["column(type)", ...]}` shaping copied into `introspect_schema`
  (`_schema.py`) and the tools route's `_fetch_schemas` (`_dev_routes/tools.py`)
  now lives once in a private `_query_information_schema_columns` helper; each
  caller keeps its own error handling (swallow vs retry on other warehouses).
  No behavior or public API change.

- **One OKF bundle folder-and-index setup for the OKF and industry-model
  writers (#1557).** The identical bundle setup copied into `write_okf_bundle`
  (`_okf.py`) and `write_industry_model_okf_bundle` (`_industry_models.py`) —
  creating `datasets/` and `tables/` and writing `tables/index.md` and the
  bundle `index.md` — now lives once in a private `_init_okf_bundle` helper in
  `_okf.py`; both writers call it. No behavior or public API change.

- **One `app:` state-key prefix for the session-state scopes and the declared
  app state (#1555).** The identical `_APP_PREFIX = "app:"` in
  `_session_state.py` and `_app_state.py` now lives once in
  `_session_state.py`; `_app_state.py` imports it. No behavior or public API
  change.

- **One agent-card URL suffix helper for app authorization and doctor
  (#1553).** The identical `_AGENT_CARD_SUFFIX` constant and trailing-suffix
  strip copied into `_apps_authorization.py` and `_doctor.py` now lives once
  in a private `_agent_card.py` helper; both callers import it. No behavior
  or public API change.

- **One runtime model-override lookup for the ChatAgent and Responses hosts
  (#1551).** The identical `_resolve_model` lookup copied into `_chat_agent.py`
  and `_responses_agent.py` now lives once in a private `_model_override.py`;
  `_responses_agent._resolve_model` stays importable with the same signature
  and the `_chat_agent` method delegates to the shared helper. No behavior or
  public API change.

- **One chat-completion reply-text reader for the dev UI setup route and
  grounding (#1548).** The identical first-choice message extraction and
  code-fence stripping written out in the setup route and
  `generate_column_descriptions` now lives once in a private `_model_reply.py`
  helper; both call sites use it. No behavior or public API change.

- **One trace-search-result normalization for chain eval and trace export
  (#1547).** The identical DataFrame-or-list normalization copied into
  `_collect_chain_cases` and `export_traces` now lives once in a private
  `_trace_records.py`; both import it. No behavior or public API change.

- **One Lakebase row tags/metadata/embedding parser for the example and
  memory stores (#1546).** The identical column parsing in `_row_to_example`
  (`_example_lakebase.py`) and `_row_to_memory` (`_memory_lakebase.py`) now
  lives once in a private `_lakebase_row.py`; both converters use it and keep
  their old private names importable. No behavior or public API change.

- **One attribute-or-dict-key lookup for the tool list and the Genie trace
  reader (#1545).** The identical `_attr` / `_field` helper copied into
  `_tools_list.py` and `genie_trace.py` now lives once in a private
  `_attr_lookup.py`; both import it and keep their old private names
  importable. No behavior or public API change.

- **One Databricks Apps URL to app-name parser for remote resolution and
  LoopAgent dispatch (#1538).** The identical `_url_to_app_name` helper copied
  into `_remote.py` and `workflow/loop_agent.py` now lives once in a private
  `_app_url.py`; both import it and keep their old private names importable.
  No behavior or public API change.

- **One resolver-then-default id lookup for the example and memory tools
  (#1539).** The identical `_resolve_agent` / `_resolve_principal` nested
  lookup copied into `make_example_tools` and `make_memory_tools` now lives
  once in a private `_scoped_id.py` helper that takes the resolver and the
  default; both factories call it at each tool-call site. No behavior or
  public API change.

- **One static `ResourceSpec` identifier reader for the preview providers
  (#1532).** The identical `_uc_table_identifiers` /
  `_lakebase_instance_identifiers` reader copied into `_preview_uc.py` and
  `_preview_lakebase.py` now lives once in a private `_resource_spec.py`,
  parameterized by resource kind; both providers import it and keep their old
  private names importable. No behavior or public API change.

- **One tool-call arguments coercion helper for the ChatAgent and Responses
  hosts (#1526).** The identical `_coerce_tool_args` / `_coerce_args` helper
  copied into `_chat_agent.py` and `_responses_agent.py` now lives once in a
  private `_tool_args.py`; both hosts import it, and each keeps its old
  private name (`_chat_agent._coerce_tool_args`,
  `_responses_agent._coerce_args`) importable. No behavior or public API
  change.

- **One preview override lookup for the Genie and catalog factories
  (#1533).** The identical lookup copied into `genie.apply_space_override`
  and `catalog.apply_table_override` now lives once in a private
  `_preview_override.py` helper that takes the environment variable name;
  both factories delegate to it. Names, signatures, docstrings and behavior
  are unchanged.

### Removed

- **Five unused private symbols (#1702).** `_outer_call_name`
  (`_ui_edit.py`), `_sql_literal` (`workflow/engine_delta.py` — not
  `catalog._to_sql_literal`, which is used and stays), `_APX_TAG_KEYS`
  (`_trace_export.py`), `_ENV_MCP_TOOL` (`cli.py` — its neighbours
  `_ENV_VIOLATIONS_TABLE`, `_ENV_MCP_URL` and `_ENV_STATUS_TOOL` stay) and
  `_KNOWLEDGE_TOML` (`_ui_grounding.py`) were each defined but never
  referenced anywhere in the repo. No public API, CLI output or runtime
  behavior change; the helpers they called, such as `_call_func_name` and
  `_esc`, stay because other code uses them.
- **Dead first-run-wizard renderer (apx-fnh0, #1700).** The unused ~505-line
  first-run-wizard HTML page in `_ui_setup.py` is gone — `GET /_apx/wizard`
  has redirected to `/_apx/setup` (which renders `_render_setup_ui`) since
  the wizard was replaced, and nothing called the old renderer. The
  `/_apx/wizard/tables` and `/_apx/wizard/generate-tools` routes stay; the
  setup page still uses them.

### Fixed

- **Async streaming through the gateway chat client works with traceparent
  propagation on (#1572).** The per-request wrapper `get_llm` attaches wrapped
  `_astream` as a plain coroutine, so any `async for` over a streamed async
  call raised `TypeError`. `_astream` is now wrapped as an async generator
  that yields through to the original — same chunks as without the wrapper —
  and the `traceparent` header is still built per request from the active
  span, at first iteration when the request goes out.

### Migration / behavior changes

Recent releases changed how a compiled `HandoffAgent` works, in ways that
affect code that wraps handoff transfer tools or handoff member graph nodes.
Each entry names the PR that made the change and, where one exists, the option
that restores the earlier behavior. `docs/agents/routing.md` (The compiled
handoff graph) describes the current graph and how wrappers should adapt.

- **Standalone writes to `agent_tools` are deprecated (#1430).** The Tool
  Registry source of truth is the Unity Catalog objects themselves (UC
  functions, UC MCP services and Genie spaces through Unity Gateway), so
  `publish_standalone_tools_to_registry` — the registry step of
  `apx-agent uc publish` — now emits a `DeprecationWarning` (and the command
  prints a notice) while still writing this release. Reads of `agent_tools`
  are unchanged. Set `APX_ALLOW_STANDALONE_TOOLS_REGISTRY=1` to restore the
  previous silent behavior for one release; see
  `docs/design/tool-registry-source-of-truth.md` for the migration.
- **`APX_ALLOW_STANDALONE_TOOLS_REGISTRY=1` also silences the CLI notice
  (#1492).** With the flag set, the registry step of `apx-agent uc publish`
  no longer prints the standalone-write deprecation notice — matching the
  library warning the flag already suppresses — while the standalone write
  still happens this release. Without the flag the notice still prints.
- **Every handoff member runs through a member-node wrapper (#1460).** In the
  compiled graph, the start member's node used to be its compiled ReAct
  runnable directly; now every member, the start member included, is a private
  wrapper node that invokes that runnable and returns only the member's new
  messages plus hop bookkeeping. Code that inspects or replaces the start
  node, or relies on it being the raw runnable, sees a different node. No
  option restores the old node shape — observe or steer a member with
  callbacks or middleware instead of replacing the node.
- **A transfer ends the member's turn by default (#1459).** The compiled
  `transfer_to_<name>` tools are built with `return_direct=True`
  (`transfer_ends_turn=True`, the new default), so a member stops right after
  it transfers and makes no further model or tool calls. A wrapper around a
  transfer tool that expected the member to continue after the transfer, or
  that scripted a reply after it, no longer sees that continuation. Pass
  `transfer_ends_turn=False` to restore the previous behavior.
- **Handoff routing state changed (#1469).** The handoff state schema gained
  `next_hop` — each member records its own routing decision, and the private
  routing check reads it instead of scanning the message history for a
  transfer call — and `inbox_len`, the length of the conversation the turn's
  first member saw, which is replayed to a member that receives a transfer so
  earlier sequence steps' outputs reach it. The private input builder for a
  receiving member gained an `inbox` keyword; a wrapper of that builder must
  accept or forward it. Compiling a `HandoffAgent` whose member is not an
  `LlmAgent` now raises `ValueError` naming the member. No option restores
  the old history scan — a wrapper that inferred routing from the message
  history no longer matches what routing reads.
- **The turn's first member is decided per turn (#1471).** With `route=` set,
  a private `__entry__` node picks the first member from the hook each turn
  (an unknown name or `None` falls back to `start`), so the `start` member no
  longer always opens the turn and the hop-path reset and conversation prefix
  follow that pick. Remove `route=` to restore `start`-first unconditionally.

- **Per-step start events in a `SequentialAgent` stream (#1468).** Each step
  now announces itself when it begins — `{"type": "step_started", "sequence",
  "step", "index", "path"}` — so a client can show every step as its own agent
  row, including steps after the first and steps with an `output_schema`,
  whose output is otherwise buffered until completion. The event surfaces as a
  `response.apx_step_started` event on the Responses streaming path, as an
  empty-delta chunk with `custom_outputs["step_started"]` on the ChatAgent
  path, and through the new `emit_event` callback on `run_graph_turn`; the
  compiled graph also emits it on LangGraph's `"custom"` stream mode. Text,
  ordering, approvals and budget accounting are unchanged — clients that
  ignore the event see exactly what they saw before. Framework nodes
  (`_continue_<i>`, the internal start markers) announce nothing.
  `docs/agents/composition.md` documents the shape and the paths that carry
  it.

- **Per-step completed events in a `SequentialAgent` stream (#1480).** Each
  step now also announces when it ends — `{"type": "step_completed",
  "sequence", "step", "index", "path", "status", "duration_s"}` — just after
  it finishes, so a client can mark a step done and show how long it took.
  `status` is `completed`, `halted` (the step's declared status is one of the
  sequence's `halt_statuses`) or `escalated` (the step failed in an
  escalating sequence); `duration_s` is wall-clock seconds from the step's
  start event, omitted when unknown (a turn resumed from an older
  checkpoint). The event surfaces on the same paths as `step_started`:
  `response.apx_step_completed` on the Responses streaming path, an
  empty-delta chunk with `custom_outputs["step_completed"]` on the ChatAgent
  path, the `emit_event` callback on `run_graph_turn`, and LangGraph's
  `"custom"` stream mode on the compiled graph. Text, ordering, start events,
  approvals and budget accounting are unchanged — clients that ignore the
  event see exactly what they saw before. Framework nodes announce nothing.

- **Handoff transfers surface on the stream as `agent.handoff` events
  (#1488).** A `HandoffAgent`'s routing was invisible to streaming clients:
  the control-flow filter that keeps `transfer_to_*` calls and `HANDOFF:`
  sentinels out of client text also hid every transfer. Now the executed
  transfer's sentinel emits one typed event — `{"type": "agent.handoff",
  "from", "to", "index", "path"}` (`from` the member that handed off, `to`
  the member named, 0-based `index` within the turn, `path` the members the
  transfers visited) — between the two members' text. The event surfaces
  through the `emit_event` callback on `run_graph_turn` and, on the durable
  host, on the SSE stream as `agent.handoff`, where the #1468/#1480 step
  markers ride along as `agent.step.started` / `agent.step.finished`. The
  transfer call, the sentinel and `finish_loop` bookkeeping still never
  appear as text, and clients that ignore the new event types see exactly
  what they saw before. `docs/agents/routing.md` documents the event.

- **Composition registry follow-ups: prebuilt leaves, per-use leaf
  configuration, shared ids, handoff options (#1473).**
  `build_from_registry` takes `agents={id: agent}` to supply prebuilt
  `LlmAgent` leaves — an instance with its own tools, callbacks or `model`
  replaces the declared leaf everywhere its id is referenced, and the entry
  may declare only `prompt`/`prompt_file`. A sequence step may be an object
  `{"id": ..., "output"/"output_key"/"input"/"input_key": ...}` declaring
  per-use contracts, so one leaf can be an untyped handoff member and a
  typed sequence step without a second id (identical overrides share one
  instance; plain references are unchanged). Composition entries may live in
  a top-level `compositions` map whose ids may repeat an agent entry's id —
  a sequence named like one of its steps; references resolve to the
  `agents` entry first and a shared-id composition builds under
  `<id>#composition`, so callers find both. Handoff entries declare
  `max_handoffs`, `transfer_ends_turn`, the per-member `handoffs`
  allowlist (#1452) and the `model`/`description` settings, validated at
  parse time with the entry and field named. Registries using none of the
  new options build exactly as before; the JSON Schema artifact is
  regenerated in step.

- **Event sink: each validated step output as a typed event (#1467).** A
  composed agent can declare `event_sink=` — an object with
  `emit(event)` — and after every `SequentialAgent` step's or
  `HandoffAgent` member's output passes its declared `output_schema`
  (nested compositions included), the compiled graph emits
  `{"agent", "type": "step.output", "payload", "request_id", "ts"}` to it,
  so a downstream multi-agent app can persist each validated output and
  dispatch subscribers. `payload` is the deep-copied validated output,
  `request_id` reuses the served turn's own id (durable native invocation
  id, else the trace-derived `resp-<hex>` response id, `None` on untraced
  local runs), and `ts` is ISO-8601 UTC. A failing sink is logged and never
  fails the turn; an output that fails validation, a guardrail, or
  serialization emits nothing; without a sink nothing changes. Declare the
  sink on the root agent or set the `EVENT_SINK` contextvar around the turn
  (serve-time); it works on every host that compiles the agent. The durable
  runtime's digest-only `agent.step.completed` event is unchanged.
  `docs/agents/composition.md` documents the event shape and the
  relationship between the two.
- **Agent contract gaps closed: refs, tolerant parsing, own findings,
  grounding (#1466).** `output_schema` / `input_schema` accept contract refs:
  `agent:<id>` resolves to a sibling step's published output contract and
  `tool:<id>` to a sibling step's tool input schema, at construction against
  the declaring `SequentialAgent` / `HandoffAgent` and before the contract
  checks run. Unknown and circular refs raise `ValueError` naming the ref,
  and a ref declared outside a resolving composite fails at compile. A typed
  step output that is a valid JSON object followed by one stray trailing `}`,
  or wrapped in a Markdown code fence, is recovered to the single JSON object
  and validated as usual; every other malformed answer still raises
  `OutputValidationError` (steps with `output_schema` must return bare JSON).
  The own-findings rule is documented — a step's output carries only its own
  findings because the framework forwards earlier outputs — with
  `nested_upstream_outputs` to flag outputs that nest copies of upstream
  outputs. `grounded=True` on an `Agent` appends quote-only-figures-from-input
  to the system message of compiled leaves, off by default. The sequential
  contract check still compares an adjacent pair only when the producer
  publishes the consumer's `input_key` (different keys exchange no data
  across that edge); `docs/agents/composition.md` documents the decision and
  the new behavior.
- **`HandoffAgent` per-member handoff allowlists and a direct-routing hook
  (#1452).** `handoffs={"analyst": ["reviewer"], "reviewer": ["writer"],
  "writer": []}` restricts which peers each member may transfer to: a member
  is offered `transfer_to_<name>` tools only for its allowed targets, on the
  in-process path and the compiled runtime alike, and a transfer naming a
  member that is not allowed does not route there. Keys and targets are
  validated at construction, member contracts are checked only along allowed
  edges, and a remote-bound member's transferable siblings follow the same
  allowlist. `route=...` picks the first member of a turn without a model
  call — returning a member name starts the turn there (the `start` member's
  model call never happens), `None` or an unknown name starts at `start` as
  before; the hook receives the turn's messages and request and also applies
  inside a `SequentialAgent` step. With neither option set, behavior is
  unchanged. `docs/agents/routing.md` documents both options.
- **Declarative composition registry: build `LlmAgent`, `SequentialAgent` and
  `HandoffAgent` from JSON or YAML (#1465).** A registry names agents and
  composes them by id — agent entries (`prompt` or `prompt_file`, `tools`,
  `input`/`output` contracts with their state keys), `{"sequence": [ids]}`
  entries and `{"handoff": {"start": id, "members": [ids]}}` entries — and
  one builder, `build_from_registry`, turns it into the agents by calling the
  existing constructors, so the construction-time contract checks (#1451)
  apply unchanged and adding an agent is a registry entry plus a prompt, with
  no Python agent classes. Tool declarations reuse the workflow spec's
  `ToolSpec` vocabulary (`python` entrypoints, `uc_function`, `genie_space`
  and `mcp_service` with its allowlist, all built offline) and a
  caller-supplied tool mapping takes precedence; an unknown tool id fails
  with an error naming the entry and the tool. Validation fails closed on
  unknown fields, unknown ids, duplicate ids, cycles and a handoff `start`
  outside its members, with every error naming the entry and field. Contract
  schemas are inline JSON Schema compiled to Pydantic models (shared per
  schema text, so identical declarations check as the same type). The format
  ships a checked-in JSON Schema
  (`schemas/composition_registry_v1.schema.json`), docs in
  `docs/agents/composition.md` and a runnable
  `python/examples/composition-registry/` app whose only Python is the
  loader call.
- **A `HandoffAgent` step inside a `SequentialAgent` is reliable (#1453).**
  Fixed pipelines can mix fixed and model-routed stages — `SequentialAgent`
  owns the order and a nested `HandoffAgent` routes between its members. A
  member that receives a transfer now also receives the earlier sequence
  steps' outputs (the conversation the handoff stage started with, previously
  dropped to just the original user query), a consumed transfer no longer
  re-runs the receiving member up to `max_handoffs` (routing reads the hop the
  member that just ran recorded, not the stale transfer in the message
  history), and the next sequence step receives the handoff's final answer
  once instead of repeated member outputs. The reverse nesting — a
  `SequentialAgent` as a `HandoffAgent` member — now fails at compile with a
  clear `ValueError` naming the member instead of an `AttributeError` deep in
  the compiler. `docs/agents/composition.md` documents the pattern and when to
  prefer it over a top-level `HandoffAgent`.
- **Structured per-request context that tools can read (#1454).** A caller
  attaches app-defined data to a turn as `custom_inputs["request_context"]`
  (a top-level `request_context` key in the durable host's native input,
  resent on approval resumes) — a dedicated request field, never the user
  message. Tools read it through `Dependencies.RequestContext`: a read-only
  mapping injected at call time and excluded from the tool schema. It rides
  the per-turn compile context, so every member of a composite agent sees it
  after handoffs, concurrent requests stay isolated, and it never appears in
  model input, streamed output, or stored conversation history. It is app
  data, not identity: identity resolution never reads it, and the keys
  identity consumes (`user_token`, `workspace_host`, `user_id`, `user_email`,
  plus the agent's `query_identity` claim field) are refused with
  `ValueError` before the turn runs. Direct `/tools/<name>` routes and turns
  that send no context resolve an empty mapping. Documented in
  `docs/tools/custom-tools.md` with a runnable `examples/request-context/`.
- **Name-based agent resolution and stale-row cleanup for the agent registry
  (#1439).** `remote_agent_tool(agent="name")` and `spawn_sub_agent` resolve a
  registered agent name to its current endpoint from the `agent_registry`
  routing ledger — the live `prod` row by default, `stage="preview"` to target
  the preview — re-resolving on every call so callers follow the agent across
  redeploys and sandbox-to-app moves; an unreachable or unknown agent returns
  a clear error naming it, and existing URL-based calls are unchanged. The
  reusable lookup (`resolve_agent_endpoint`) is the one a runtime binder for
  workflow `steps[i].agent` can call. Expired and retired rows are now hidden
  from `apx agents list` (and `list_registry_agents`) by default and shown
  with `--include-stale`, and the new `apx agents cleanup` retires expired
  rows — dry-run by default, writing `stage='retired'` only with `--apply`,
  never deleting rows.
- **Workflow specs declare UC MCP services and registered agents (#1435).**
  The declarative workflow spec v1 gains a `mcp_service` tool kind — a
  three-part Unity Catalog MCP service name plus an optional `tools`
  allowlist of the service's tools — and a per-step `agent` field that
  references a registered agent by name instead of a URL or an inline
  definition. Validation rejects malformed service names and unknown kinds
  with errors that name the field and the offending value; existing v1 specs
  validate unchanged. Resolution stays declarative: the compiler reports both
  as platform gaps, and `docs/design/workflow-spec.md` documents how the Tool
  Registry (Unity Catalog through Unity Gateway) and the Agent Registry would
  resolve them at runtime. The expense-approval example declares one of each.
- **Composite agents stream member tokens and tool events live (#1450).**
  All four streaming paths — `run_graph_turn`, the ResponsesAgent handler, the
  ChatAgent handler, and `LangGraphExecutor` — now stream with
  `subgraphs=True`, so a `HandoffAgent` (or any nested composite) delivers
  each member's tokens and tool events while the member is still running
  instead of buffering them until the member finishes. Framework control-flow
  messages (`transfer_to_*` / `finish_loop` calls and their `HANDOFF:` /
  `LOOP_FINISHED` sentinel results) never surface as client-visible text, and
  the outer graph's per-member completion replay is emitted once, not twice.
  A single non-composite agent's streamed output is unchanged, as are approval
  interrupts, budget accounting, final state, and `values` handling.
  Contract-protected agents (typed output, step policy) keep the previous
  streaming shape: their outer validating node rewrites the final message, so
  raw unvalidated text must never stream.
- **Input/output contracts between composed agents (#1451).** Agents in a
  `SequentialAgent` or `HandoffAgent` — handoff members included — can declare
  an input contract (`input_schema`/`input_key`) and an output contract
  (`output_schema`/`output_key`). Construction checks that each step's output
  contract satisfies the next step's input contract (adjacent pairs in a
  sequence, every transfer edge in a handoff) and fails with an error naming
  both ends. A handoff member's output is validated against its output
  contract before the transfer completes — an invalid output is never
  delivered — and a receiving member now sees the real sending member's name
  (the generic "upstream agent" label is gone), the transfer's `context`
  argument, the visited member path, and the validated outputs of earlier hops
  in order, including typed outputs published by earlier sequence steps when
  the handoff is nested as a sequence step. A sequence step may also be a
  `{ContractType: agent}` mapping that resolves at construction against the
  previous step's output contract, so routing can select the next agent by
  output contract type. Agents that declare no contracts behave exactly as
  before.
- **HandoffAgent transfers end the member's turn (#1449).** New
  `transfer_ends_turn=True` (the default) builds the compiled
  `transfer_to_<name>` tools with `return_direct`, so a member's tool loop
  stops as soon as it calls a transfer — no further model or tool calls, and
  a later self-tool call can no longer hide the transfer from routing, losing
  the handoff. `transfer_ends_turn=False` keeps the previous behavior.
  `LoopAgent`'s `finish_loop` sentinel is unchanged.
- **`apx-agent tools list` discovers governed tools in one place (#1431).**
  The read-only command extends `uc tools` (Unity Catalog functions only) to
  every kind the Tool Registry governs through Unity Gateway: Unity Catalog
  functions, Unity Catalog MCP services and Genie spaces. Each row shows the
  full three-part name (space identifier and title for Genie spaces), kind,
  description, tags and the *caller's* grants — effective UC privileges for
  functions and MCP services, the workspace object ACL for Genie spaces — so
  "is the tool missing or just not granted?" has one answer. Filters by
  `--catalog`, `--schema` (UC-backed kinds; Genie spaces are workspace-level)
  and `--kind`; `--format json` (or `--json`) emits stable `tools`/`statuses`
  fields. A kind whose listing is refused or unavailable is reported with a
  distinct status while the other kinds still list. `uc tools` is unchanged.
- **Builder deploys record the app URL in the agent registry (#1456).**
  `promote_agent_to_prod` gains `endpoint_url`, written to the promoted
  `prod` row so name-based resolution (#1439) has a URL to route to. On a
  re-promote it fills gaps only (COALESCE), so a deploy that could not read
  the URL never erases a recorded one. `apx-builder`'s `deploy_agent` reads
  the URL from `ws.apps.get(app_name)` after a successful deploy; a failed
  read still promotes the row (without the URL) and never fails the deploy.
  The apx-builder test suite is repaired with it: the dead `mcp_loader`
  module (claude-agent-sdk, unused since the scripted-discovery prototype
  was replaced) is removed, and the endpoint test exercises the mounted
  `/invocations` route.
- **One identity setting replaces user mode and tenant mode (#1448).**
  `query_identity=QueryIdentityConfig(...)` on the agent resolves the query
  identity from the caller, per request: a trusted caller naming an external
  user or tenant (`claim_field`, default `tenant_id`, or `claim_header`) runs
  SQL as the app service principal with that value as the OAuth custom
  identity claim (#1446); a Databricks user with an OBO token runs as
  themselves; anything else runs as the app service principal. A named claim
  is honored only from `trusted_callers` — an anonymous or untrusted one is
  refused before any SQL runs, never demoted. Tools that cannot honor a claim
  (plain `sql_tool()`, UC function, MCP, and Genie tools, `UserClient` and
  friends, remote sub-agents) are refused at compile time, startup, and in
  `apx-agent doctor`, whose new `Identity` row reports the resolution order
  and fails a claim path declared with no trusted callers. `tenant_sql=` is
  deprecated (it warns and points here) and keeps its strict behavior as the
  bring-your-own provider escape hatch. The three safety pages merge into
  `docs/safety/identity-passthrough.md` with a per-tool-kind decision table;
  `tenant-sql.md` and `tenant-sql-how-it-works.md` remain as pointers, and
  the `tenant-sql-agent` example declares the single setting.
- **Tenant SQL gains a built-in OAuth custom identity claim provider (#1446).**
  `provider="apx:custom_claim"` mints the app service principal's OAuth token
  with `custom_claim=<tenant_id>` at the workspace OIDC token endpoint — the
  client credentials grant by default, token exchange via
  `claim_grant="token_exchange"` — so one service principal plus a dynamic
  view or ABAC policy on `current_oauth_custom_identity_claim()` filters rows
  per tenant, with no per-tenant principals and no app-written token code.
  Claim values are validated against the documented rules (printable ASCII,
  non-blank, ≤ 1,000 chars) before any token request; the minted token's claim
  is read back and a mismatch — as happens when an exchange keeps an existing
  claim — is refused rather than run as the wrong tenant. Tokens ride the
  existing per-tenant cache (`refresh_before_s`, `max_tenants`), and client
  secrets and tokens are never logged. The app-supplied `module:function`
  provider contract is unchanged. The `tenant-sql-agent` example now runs on
  the built-in provider; `docs/safety/tenant-sql.md` shows the NULL-safe view
  and policy SQL, the supported surfaces (Statement Execution API, JDBC,
  Genie Agents API; DBR 19+), and why Genie tools stay refused in tenant mode.
- **`apx-agent doctor` validates every declared Unity Catalog tool (#1433).**
  Bindings from `uc_tool` (now `ServiceBinding(..., kind="function")`),
  `gateway_mcp`/`unity_gateway_mcp`, and the `system.ai.*` helpers are checked
  read-only against Unity Catalog and reported with one of four statuses:
  pass, fail (missing object, a kind mismatch between the declaration and UC,
  or input-schema drift from the baked signature — each report names the tool
  and shows the difference), refused (the runtime identity lacks `EXECUTE` on a
  function or is denied an MCP service — told apart from errors, with the
  `GRANT` as the fix; doctor never grants), or unavailable (the caller cannot
  inspect the object or its grants). For `auth="user"` bindings the identity
  running doctor stands in for the OBO callers; for `auth="app"` the App
  service principal is resolved when the app exists.
- **`apx sandbox up|down|status` now record sandbox-hosted previews in the
  `agent_registry` (#1437).** `up` upserts a row with `runtime_target='sandbox'`,
  `stage='preview'`, the sandbox name, the installed apx version, the calling
  principal as owner, and `expires_at` 24h out (the sandbox cap); re-running
  `up` extends the TTL and re-activates a retired row. `down` marks the row
  `retired`; `status` refreshes `last_seen` while the sandbox runs. Readers
  treat a row past `expires_at` as retired, so expired previews stop being
  routed to even before cleanup sweeps them. Registry writes are advisory —
  a failure warns and never breaks the sandbox lifecycle — with
  `--strict-registry` to make one fail the command and `--no-registry` to
  skip the write entirely. See `docs/running/sandbox-host.md`.
- **`apx-builder` deploys register and promote agents in the `agent_registry`
  (#1438).** After a successful `ws.apps.deploy`, the builder's `deploy_agent`
  tool calls the new `promote_agent_to_prod` writer: the app's row is upserted
  with `runtime_target='app'` and `stage='prod'` — forced on update, so a
  lingering preview row under the same key flips to prod — with owner, run-as
  and version where known, and the caller's same-named `preview` rows (the
  preview the deploy replaced, e.g. its sandbox preview) are retired in the
  same step. A failed deploy writes nothing; a registry failure after a
  successful deploy is reported in the tool result without hiding the deploy.
  Promotion rides the deploy: `apx preview promote` stays
  Genie-definitions-only because preview apps are never registered. See
  `docs/running/agent-registry.md`.
- **`ServiceBinding` accepts any three-part Unity Catalog name, with new
  `uc_tool` and `gateway_mcp` binding helpers (#1432).** `ServiceBinding`
  validation widened from `system.ai.*` to any valid `catalog.schema.service`
  name, so custom Unity Catalog MCP services and UC tool objects can be
  declared and collected like built-in services; malformed names are still
  rejected. `uc_tool(name)` binds a UC function or a tool published to UC by
  its three-part name — resolving and executing through `uc_function_tool` —
  and declares the matching `ServiceBinding`. `gateway_mcp(name)` wraps any
  Unity Catalog MCP service's tools, built-in or custom, through the same
  path as `unity_gateway_mcp`. Both default to on-behalf-of (caller) auth and
  never fall back to the App identity silently: `uc_tool` and
  `uc_function_tool` run as the App service principal only with an explicit
  `auth="app"`, and the declared binding auth always matches the runtime
  identity. Existing `system.ai.*` bindings, including `sandbox_tool()` and
  `unity_gateway_mcp`, behave as before. See `docs/tools/overview.md` and
  `docs/tools/mcp.md`.
- **The `agent_registry` table is now a runtime routing ledger (#1436).** New
  nullable columns record where an agent runs (`runtime_target`:
  `app`/`sandbox`/`model-serving`), its lifecycle `stage`
  (`preview`/`prod`/`retired`), `owner`, `run_as`, `version`, `git_sha`,
  `sandbox_name`, `expires_at`, `status`, `last_seen` and the A2A card as
  `card_json` (stored inline, not as a hash — routing needs the card's
  contents; see `docs/running/agent-registry.md`). Tables created before this
  change gain the columns through an idempotent migration that runs on every
  deploy and publish: `ALTER TABLE ... ADD COLUMNS IF NOT EXISTS` plus a
  backfill that maps `endpoint_type` onto `runtime_target`, defaults `owner`
  to `published_by` and `stage` to `prod`, and only touches NULL values.
  `runtime_target` and `stage` are validated closed vocabularies
  (`validate_runtime_target` / `validate_stage`); the deploy/advertise writer
  rejects an unmappable `endpoint_type` before any SQL runs. Readers tolerate
  pre-migration tables: `list_registry_agents` falls back to the base column
  set when the ledger columns are missing.
- **`apx omnigent check`: an automated conformance suite that scores managed
  Omnigent Workflows against the seven governed-workflow features (#1422).**
  One check per acceptance criterion across approvals, checkpointed steps,
  run-as-user, declared Unity Catalog / Genie tools, platform policies,
  audit and evaluations, and the declarative language — 35 checks, each
  reporting met / partial / not met / skipped with evidence, written as JSON
  and markdown. Read-only by default; write-mode checks (which create, start
  or modify runs and definitions) run only with `--write-mode` and otherwise
  report skipped, and criteria that need runner or host control are listed
  as manual with reasons. Configuration comes from `APX_OMNIGENT_*`
  environment variables or flags; nothing is hard-coded, and no endpoint,
  token or identifier is written into the output. Tests fake the thin client,
  so CI needs no live endpoint. The read surface matches the managed
  Omnigent API as probed live: runs list from
  `GET /v1/workflows/{id}/runs` (a `{"data": [...]}` envelope), run detail
  through the run's session (`GET /v1/sessions/{id}` plus `/journal` and
  `/items`), approvals as session items, and policies via `GET /v1/policies`,
  `GET /v1/policy-registry` and `GET /v1/sessions/{id}/policies`. Checks
  that need a surface the managed API does not have (run traces, workflow
  versions, workflow export, a policy-decision log, evaluations) report
  not met with a "no such surface" evidence line instead of skipped.
  See `docs/running/omnigent-conformance.md`.
- **`apx omnigent check` reads every page of the paged list endpoints, so a
  read-only run grades the workflow's whole history (#1422).** The runs
  list pages backwards with `before=<next_cursor>` (limit 50) and session
  items and the journal page forward with `after=<last_id>` while
  `has_more` is true — previously only the first page of each was read, so
  `--run-id` could not resolve a run past the first page and f6c4 missed a
  denied run (and a denial answer) sitting deeper in the history. f6c4 now
  scans every run of the workflow for a denied one unless `--run-id` names
  one. Denial text such as "decision=denied" is recognized as a denial in
  journal status text and approval answers, and f1c2 grades not met (was
  partial) when recorded decisions carry no approver identity.
- **Declarative workflow spec and Omnigent plan compiler (#1423).** A
  workflow is now a reviewable YAML/JSON declaration — steps and
  dependencies, typed inputs and outputs, approval gates (allowed decisions
  and approvers), tools (UC functions, Genie spaces, Python entrypoints),
  policies, identity mode and a spec version — validated with errors that
  name the field, with a checked-in JSON Schema
  (`schemas/workflow_spec_v1.schema.json`). `compile_workflow` lowers a valid
  spec to an Omnigent saved-workflow payload (`POST /v1/workflows`: name,
  description and the `{"id", "name", "goal", "depends_on"}` step graph) and
  reports every declared field the platform format cannot represent yet
  instead of dropping it silently; `parse_saved_workflow` re-implements the
  platform's normalization for round-trip read-back. Offline dry-run:
  `apx-agent workflow validate|compile <spec>`; example in
  `python/examples/omnigent-workflow-spec/`; format and gap list in
  `docs/design/workflow-spec.md`.
- **Policies now enforce ALLOW / ASK / DENY at all four phases — input,
  tool call, tool result and output — with label policies carrying state
  across phases (#1405).** One `PolicyGate` wires onto the existing hook
  surfaces: `before_tool=gate` (tool call, ASK approval flow unchanged),
  `after_tool=gate.check_tool_result` (a DENY replaces the tool output
  with the policy reason as an error tool result),
  `input_guardrails=[gate.check_input]` (a DENY short-circuits the turn
  with the reason as the reply) and
  `output_guardrails=[gate.check_output]` (a DENY replaces the reply).
  ASK degrades to a block off the tool-call phase (fail-closed), and
  prompt policies stay fail-closed everywhere. Policies can set labels
  on the conversation (`set_labels`); with a declared `LabelSchema` the
  labels are monotonic (declared labels only escalate, undeclared ones
  are set-once) and visible to policies in later phases via
  `PolicyEvent.labels`, so a tool-result policy can mark a conversation
  as having read sensitive data and an output policy can then refuse to
  leak it. Every evaluation is recorded on `gate.decisions` as a
  `PolicyDecision` (phase, policy, verdict, reason, label changes), and
  non-ALLOW verdicts are stamped on the active trace span as
  `apx.policy.phase` / `apx.policy.action` / `apx.policy.reason`. On
  `GraphAgent`, an `after_tool` `PermissionError` is now contained as an
  error tool result, matching the `LlmAgent` path. See
  `docs/safety/policies.md`.
- **Durable async sub-agents: `spawn_sub_agent`, `check_sub_agents` and
  `cancel_sub_agent` tools, and A2A `tasks/cancel` that really cancels
  (#1407).** Every declared sub-agent (`sub_agents=[url]`) can now run in the
  background: `spawn_sub_agent` returns a task handle immediately so a parent
  can start several sub-agents, keep working and collect results later;
  `check_sub_agents` reports `running` / `completed` / `failed` / `cancelled`
  plus a bounded activity tail without blocking; `cancel_sub_agent` stops a
  running task for real (its in-flight HTTP call aborts) and refuses finished
  ones with a clear not-cancelable result. Task state is persisted
  (JSON-per-task, `~/.apx/sub-agent-tasks/` by default), so a handle survives
  a restart and a task that was running when the process died reads back
  truthfully as failed. Spawned sub-agents run with the caller's identity —
  the OBO token is snapshotted at spawn time and a caller without one fails
  closed in the Apps runtime rather than falling back to the app service
  principal; tokens never touch the persisted record. Concurrent tasks per
  caller are bounded and finished records are evicted oldest-first. On the A2A
  surface, `tasks/get` now shows an in-flight task as `working` and
  `tasks/cancel` flips its `CancelToken` (`_cancellation.py`, now with
  caller-owned-token supervisors `run_supervised` / `await_supervised`): both
  the cancelling client and the still-waiting `message/send` client receive a
  `canceled` task, while terminal tasks still return `-32002`. See
  `docs/design/a2a-tasks-surface.md` (addendum).
- docs: findings on running an apx `LlmAgent` inside a Databricks Sandbox —
  one-shot runs work with a plain `pip install`, identity is the sandbox's
  fixed identity, and MLflow traces reach both standard and Unity Catalog trace
  destinations; decision is to add a sandbox runtime target scoped to
  single-owner, dev, CI and eval use — multi-user serving stays out of scope
  until per-request identity exists — tracked as #1418 (#1408). See
  `docs/design/sandbox-agent-host.md`.
- **`apx sandbox up|status|restart|forward|down`: run an agent project in a
  Databricks Sandbox for single-owner dev/eval loops (#1418).** The launcher
  treats a sandbox as a *host*, not a new serving contract: it creates or
  reuses a sandbox (tracked in `~/.apx-agent/sandboxes/`), stages the project
  with the SDK's `upload_file`, installs the locally released `apx-agent` plus
  the project with `uv` (the sandbox image ships `uv`, no `pip`), starts the
  packaged `durable_agent_server` entrypoint bound to `0.0.0.0`, and waits on
  `/readyz`. `forward` opens the sandbox's owner-only loopback tunnel — the
  only ingress; `status` reports age against the 24h cap; `restart` relaunches
  in place or moves to a fresh sandbox near the cap; `down` deletes only the
  sandbox the local state records as launcher-created. Secrets reach the
  server as start-command env vars only (never staged files), and `--experiment`
  / `--trace-uc` + `--warehouse-id` point traces at an MLflow experiment or a
  Unity Catalog destination. Requires `databricks-sdk>=0.166` on the launching
  machine; the whole SDK surface sits behind a fake-able `SandboxClient`, so
  the suite makes no live calls. Docs: `docs/running/sandbox-host.md`;
  findings: `docs/design/sandbox-agent-host.md` (#1408).
- **Response ids now carry the turn's MLflow trace id, so a trace is findable
  from a response (#1406).** The Responses adapter returns
  `resp-<32 hex chars>` where the hex is the turn's OpenTelemetry trace id —
  the same id MLflow records as `tr-<hex>` (v3) or
  `trace:/<location>/<hex>` (v4) — replacing the independent random
  `resp-<12 hex>` ids. The mapping is deterministic with no join table:
  `apx_agent.trace_id_for_response_id(response.id)` returns the trace id, and
  `_trace_store.get_by_response_id(response.id)` serves the turn from the
  in-process capture store. Turns that continue an inbound trace keep the
  inbound trace id and stamp the response id as the `apx.response.id` trace
  tag and root-span attribute. Untraced turns (MLflow absent or failed) fall
  back to the legacy random format; tracing failures still never break a
  request. See `docs/running/tracing.md` → "Finding a trace from a response".
- docs: changelog databricks-agentbricks 0.13.0 (#1401).
- **Reasoning blocks from an upstream step are no longer replayed into a
  downstream agent node's model call (#1399).** `_wrap_agent_node` strips
  reasoning-only content blocks (`reasoning` / `thinking` /
  `redacted_thinking`) from assistant messages — both list-of-blocks content
  and its JSON-stringified form — before the node's runnable sees the replayed
  history, while graph state keeps the original messages. Non-reasoning text,
  `tool_calls` and message ids are preserved, and a reasoning-only message
  replays as empty content. Reasoning-enabled gateways could previously answer
  such a replay with `content_filter`, zero completion tokens and no tool
  calls, failing a required-output-tool node with `OutputValidationError`
  (`required_tool_execution`).
- **The beads PR check requires a graded acceptance-criteria checklist on PRs that close an issue.**
  A PR with `Fixes/Closes/Resolves #N` fails `beads / bead-ref` unless its body has
  an "Acceptance criteria" section (or the `ticket-discipline` marker block) with
  every item checked. `Refs #N` PRs and `beads:exempt` are unchanged. Beads made
  from a GitHub issue now take the issue's "Acceptance criteria" or
  "Verification" section as the bead's acceptance criteria. AGENTS.md says to
  create beads with `--acceptance`.
- **One conversation id travels across agent hops so MLflow groups a whole
  multi-agent conversation (#1391).** Outbound agent-to-agent calls — both
  remote host types in `_remote.py` (SDK, direct HTTP, the durable contract
  and the streaming paths) and native child invocations in
  `_native_remote.py` — now send `x-apx-conversation`: the inbound
  conversation id when the calling hop received a valid one, else the calling
  hop's own local session id, so the first hop of a conversation originates
  the id. Inbound hosts (the native DurableAgentServer host,
  `POST /invocations`, and A2A) accept only a short opaque token (ASCII
  letters, digits and `-_.:`, 1–128 characters; anything else is ignored,
  never an error, never truncated) and stamp it as the `mlflow.trace.session`
  metadata on their own root trace — on the native host after the graph run,
  so it survives LangGraph autolog overwriting the value with the checkpoint
  thread id mid-turn. With no valid header each host falls back to its local
  session id, unchanged. The id is trace metadata only: never a thread id,
  checkpoint key, store key, or auth input. **A2A turns are now local root
  traces** like every other host: A2A no longer continues the inbound trace
  (#443) — the hosting proxy injects/rewrites `traceparent` and full-trace
  export drops any span with a remote parent, so a continued A2A hop never
  exported at all. A valid, sampled inbound `traceparent` is recorded on the
  A2A turn's root trace (`apx.outbound.trace_id` tag, `apx.traceparent`
  attribute, gated by `sampled_traceparent` from #1386) exactly as on
  `/invocations`; correlation across hops is by trace id and the shared
  conversation session, never shared parentage. The deprecated ResponsesAgent
  host is unchanged.

- **The legacy `POST /invocations` route exports one root trace per turn and
  records a sampled inbound `traceparent` on it (#1388).** The route no longer
  continues the inbound trace: the hosting proxy injects a `traceparent` on
  header-less requests and rewrites the parent span id on requests that carry
  one, and full-trace export drops any span with a remote parent — so a
  continued turn exported nothing at all, the same regression #1384 fixed on
  the native host. Every turn is now a local root trace — sampled header,
  unsampled header, malformed header, or no header alike. A valid, sampled
  `traceparent` is recorded on that root trace exactly as on the native host —
  the `apx.outbound.trace_id` trace tag (the caller's trace id) and the
  `apx.traceparent` span attribute (the raw header), via the same
  `stamp_caller_correlation` gated by `sampled_traceparent` (#1386) — so
  correlation is by trace id plus the recorded attributes, never shared
  parentage. An unsampled, malformed or missing header records nothing. A2A
  keeps its documented shared-trace continuation (#443); it has the same
  export exposure behind the proxy. The deprecated ResponsesAgent host is
  unchanged.

- **The native DurableAgentServer host exports one root trace per turn and
  records inbound trace context on it (#1380, #1384, #1386).** A caller that
  sends a sampled W3C `traceparent` to `POST /api/invocations` gets it stamped
  on the turn's own root trace — the `apx.outbound.trace_id` trace tag (the
  caller's trace id) and the `apx.traceparent` span attribute (the raw header,
  which carries the parent span id) — via the same `stamp_caller_correlation`
  the legacy route uses. The turn never joins the caller's trace: Databricks'
  full-trace export drops any span with a remote parent, so a continued turn
  exports nothing at all, and behind the hosting proxy (which injects a
  `traceparent` on header-less requests and rewrites the parent span id on
  requests that carry one) the caller's span id is not preserved anyway —
  correlation is by trace id plus the recorded attributes. An unsampled or
  malformed header is treated like no header — nothing is stamped — and, like
  no header, gives a normal exported root trace. The
  SDK passes handlers no request headers, so the durable app middleware
  stashes the request's trace headers (never credentials) per invocation id —
  single-use, swept after five minutes. An attempt that starts in another
  process (recovery after a worker replacement, another replica) finds no
  stashed headers and starts a new root trace, as before. Governance and
  semantic spans are unchanged.

- **Generated agent prompts drop prescriptive rituals and boosters (#1373).**
  The ungrounded data-agent prompt no longer prescribes a discovery call at
  the start of every session or coaches SELECT/GROUP BY syntax; it states what
  is unknown (the schema) and the goal (answer the data question from the
  data, using the SQL tool). The grounded branch drops the "Do NOT run SHOW
  TABLES or DESCRIBE" ban, and both branches drop the scripted
  empty-result/error retry recipe. The coworker "Always cite the join key"
  instruction is rephrased as a goal ("surface discrepancies together with the
  join key so the reader can trace them") in the scaffold instructions, the
  generate prompt, and the coworker gallery, and the dev-UI tool scaffolder
  keeps its exact-table/column-names constraint — with the reason — minus the
  "IMPORTANT" booster. The no-fabrication rule and every output-format
  contract are unchanged.

- **`agents run` leaves no committable strays, keeps the project lock on
  public PyPI, and names itself in the port-in-use error (#1371).** The
  scaffold `.gitignore` now covers the dev-run artifacts `agentbricks dev`
  writes into the project (`app.agentbricksdev.yaml`, and the local trace
  files `.agentbricks/mlflow.db` / `.agentbricks/mlflow-server.log` found
  during verification); `uv.lock` stays tracked — most projects should commit
  a lock — and `agents run` now re-points a recognized non-public proxy host
  in the project lock at public PyPI on exit, reusing the deploy-time
  `_sanitize_uv_lock` (the lock is written by the dev tool, not apx, so the
  rewrite runs when the server stops; a clean lock is a no-op). A busy port
  no longer surfaces the dev tool's `agentbricks dev --app-port` advice:
  `agents run` checks the port first and the error names `apx-agent agents
  run --port <free port>` plus `apx-agent agents stop --port <port>`. `agents
  stop` recognizes the dev-tool process tree (`databricks apps run-local` /
  `databricks_agentbricks`) as apx-launched, and its empty-scan message now
  points at `--port` for runs started on a non-default port — verified live:
  `agents stop --port <port>` stops the whole `agents run` tree. The dev
  server is launched via `python -m databricks_agentbricks.cli` (the
  package's documented entry point), which removes the runpy `RuntimeWarning`
  that `-m databricks_agentbricks.cli.app` printed at every start.

- **Quickstart, llms.txt and doctor hints match the CLI that ships (#1369).**
  `docs/get-started/quickstart.md` now describes the native scaffold output
  (`agent.py`, `pyproject.toml`, `agent.toml`, `app.yaml`, `server.py`,
  `.gitignore`, `README.md`, `.agentbricks/`, plus `.apx/sql/` for the data
  and coworker templates — no `databricks.yml`/`agent_server/`), the real
  deploy shape (native projects hand off to Agent Bricks; `agents deploy
  --dry-run` prints `deployment: Agent Bricks`; `--profile` required), a
  current Databricks CLI prerequisite without the wrong "v2" version claim,
  an LLM-endpoint prerequisite that is about the model the agent calls (not a
  hosting dependency), a redeploy-based update flow, and a new teardown step
  (`apx-agent destroy --profile <profile>` — what it removes, what it keeps).
  `llms.txt` uses the real dev loop (`apx-agent agents scaffold` / `agents
  run` / `agents deploy`), drops Model Serving as a deploy target and the
  retired TypeScript surface, and fixes the stale pinned-version install
  example. Doctor hints, the `DataAgent` ungrounded warning, dev-UI
  "restart" hints, the pin-mismatch message, the generated Bundle-scaffold
  README/CI templates, and the `/_apx/deploy/stream` route (which looked up
  an `apx` binary that does not exist) now name `apx-agent agents …` — the
  commands that actually resolve — and a guard test
  (`test_doctor_hint_commands.py`) asserts every backticked `apx-agent …`
  command in the message-emitting modules resolves in the real Click tree,
  with the moved-command map treated as must-not-be-used.

- **Scaffold governance receipt: warnings instead of a misleading "blocked",
  and no SDK config dump (#1367).** `agents scaffold` no longer ends a
  successful run with `status: blocked (1)` when the receipt's table-listing
  smoke check fails: an inaccessible or missing catalog/schema and "no
  workspace connection" are now warnings, and the receipt closes with
  `Project created; receipt has N warning(s)` (each warning listed above it)
  or the unchanged `status: green` when there are none. Only missing project
  files (`agent.py` / `pyproject.toml`) remain blockers, now worded as
  `status: blocked (N) — project incomplete`. Exception text reaching the
  receipt's identity line, the receipt warnings, and the "could not connect
  to the workspace" / "could not list …" warnings is reduced by a shared
  sanitizer to its first line with everything from the SDK's `Config:`/`Env:`
  dump onward cut (plus email/host scrubbing and a length bound), so no
  workspace host, account/workspace id, token audience, discovery URL, or
  user email can leak into scaffold output. The connect warning also prints
  once per scaffold run instead of once per probe (catalog detection,
  grounding bake, receipt) via a per-run guard. `--deploy` is unchanged on a
  green receipt and still fails closed when the identity check could not
  confirm access — now with a sanitized one-line reason per warning, no
  "blocked" wording, and an explicit note that the project was created and
  can be deployed later with `uv run apx-agent agents deploy`.

- **Pinned Prompt Registry templates are filled from `Agent(prompt_variables=...)`
  (#1350).** A version-pinned `[experimental.prompts]` binding that points at a
  template now interpolates its `{{ name }}` placeholders from the new
  `prompt_variables` constructor argument: the outer key is the binding key,
  the inner mapping the placeholder name to a `str`/`int`/`float`/`bool` value.
  Only double braces fill — single-brace `{name}` text is left exactly as
  written, and `doctor` warns when it looks like a placeholder — and values
  substitute literally in one pass, so a value containing `{{ other }}` or
  backslashes is never re-expanded. A fully supplied template is eligible as
  the instructions pin under the unchanged selection rule (the `instructions`
  key, else the single pin) and its filled text becomes the agent's
  instructions; the trace and eval tags still record the unfilled pinned URI
  and version, and the loaded record exposes both the raw `template` and the
  `filled` text. Startup fails with a `PromptPinError` naming the placeholder
  when a value is missing, naming the key and variable when a supplied name is
  not a placeholder, and naming the key when `prompt_variables` has no matching
  pin; a template pin that is not the instructions source keeps loading
  unfilled. Online `doctor` runs the same missing/extra validation (offline
  still SKIPs without registry contact; when the agent cannot be loaded the
  values warn as unverified). Template pins are never promoted: the dev UI
  offers no **Promote** for them and `promote_instruction_pin` refuses before
  any registry call or git branch. No new `agent.toml` key, no env override,
  no per-request filling.

- **Scaffold aux files follow the native shape for every Apps API project
  (#1363).** The `_materialize_agent` aux-file selection now uses the shared
  `is_native_durable_project()` predicate instead of keying off `deploy.space`
  alone, so an Apps API project that declares an App Space gets the native
  `README.md`/`.gitignore` set (no Bundle-flavored `.env.example`/quickstart),
  matching the project `generate_project` writes for it. The native README's
  generated-files sentence is now accurate per shape: only the dedicated Agent
  Bricks project claims `server.py`/`app.yaml` and `agentbricks doctor`; the
  Apps API variant states that APX stages the generated `app.yaml` entrypoint
  at deploy time. Bundle-managed space deploys (the Agent Bricks backend) and
  non-durable targets keep their Bundle-flavored aux files.

- **`apx-agent destroy` removes the emptied per-app state folder (#1364).**
  After the deploy-state file is cleared, the native teardown (dedicated and
  App Space Apps API) now also removes the `_state` subfolder and then
  `/Shared/apx-agent/<app>` — only while each lists empty, with list-before-
  delete, non-recursive deletes, and a guard that validates the exact
  `/Shared/apx-agent/<app>` shape first. A folder that still holds any file or
  subfolder (for example another target's state file) is kept, a missing
  folder is not an error, and a removal failure is a warning that does not
  change the teardown result. The `/Shared/apx-agent` parent and sibling app
  folders are never touched, a failed App delete still stops teardown before
  any folder is removed, and the Bundle path is unchanged.

- **`apx-agent destroy` removes the Apps API upload folder (#1360).** After
  the App delete succeeds, the native teardown now also deletes the app's
  source-upload folder — `/Workspace/Users/<user>/apx_deployments/<app>` — on
  both the dedicated and App Space Apps API paths. Only that one app's folder
  is removed (never the `apx_deployments` parent or a sibling), a missing
  folder is not an error, and a removal failure is a warning that does not
  change the teardown result. A failed App delete still stops teardown before
  the folder is touched. The Bundle path is unchanged.

- **Apps API App Space projects generate the native shape (#1361).**
  `generate_project` no longer writes `databricks.yml`, `app.yml` and
  `agent_server/` for a `backend = "apps_api"` project that declares an App
  Space — an Apps API deploy never reads them. Generation and `destroy` now
  share one native-vs-Bundle predicate (`is_native_durable_project`), and
  Bundle-managed space deploys (the Agent Bricks backend) keep their
  generated Bundle files.

- **`apx-agent destroy` tears down Apps API apps deployed into an App Space
  (#1356).** A `backend = "apps_api"` project with `deploy.space` declared no
  longer routes to `databricks bundle destroy` (which does not exist for Apps
  API deployments and failed preflight demanding `databricks.yml`); destroy
  now cleans the app-owned Runtime Store, deletes the App, and clears the
  deploy state — the same native teardown as a dedicated app. The shared App
  Space itself is never touched, and Bundle-managed App Space projects keep
  the Bundle destroy path.

- **Agent Bricks extra now installs 0.12.x.** The `agentbricks` extra and every
  place that named the range — the durable-doctor fix hint, the readiness
  sweep, the langgraph migration skill, its example, and its test fixture —
  moved to `>=0.9.0,<0.13`, and the lock resolves 0.12.0. 0.12.0 names the
  offending tool in agent.toml validation errors, honors a pinned
  `checkpoint_id` and the metadata `filter` in
  `DatabricksSessionStoreSaver.list`, retries committing a finished invocation
  to the Runtime Store (3 attempts, linear backoff), and prints a dash for an
  out-of-range timestamp instead of raising. The agent.toml top-level schema
  is unchanged, so generated manifests are unaffected.
  `docs/running/agentbricks-cli-changelog.md` has the full 0.12.0 entry.

- `apx-agent agents scaffold` gains `--genie` / `--vector-search` flags that
  pre-declare the matching user API scopes in the generated `agent.toml`, and
  `apx-agent agents deploy` gains `--fix-scopes`, which unions the scopes the
  agent implies into `[auth.user] additional_api_scopes` before the deploy
  preflight instead of only failing the check (#1330).

- **`apx-agent doctor`: a managed store that deployment will create no longer warns "feature enablement is unverified" (#1332).** The provision-deferred NotFound branch now reads "store not provisioned yet; deployment will create it"; the strict check (no `provision_stores`) keeps the unverified wording and stays a FAIL.


- **The deploy authorization summary no longer labels a resource-less
  user-identity tool as `App credentials` (#1331).** A custom tool that runs
  OBO as the calling user (for example a scaffolded `Dependencies.Workspace`
  SQL tool with no declared resource or scope) now shows `calling user (OBO;
  no scopes declared)`; `App credentials` remains only for service-identity
  operations.


- **Preview environments, stage 4: declared Unity Catalog tables are cloned
  into a marked per-preview schema, the Genie copies are rewritten to read
  the clones, and the preview app is bound to them (#1320).** `apx-agent
  preview up --clone-tables` (or `[tool.apx.preview] clone_tables = true`)
  creates one `<schema>__<slug>` schema per source schema in the same
  catalog — letters, digits and underscores, capped at 128 characters with
  the app name's stable-hash truncation rule — stamped at creation with the
  `[apx-preview branch=<slug>]` comment marker, and clones each declared
  table (`uc_table` specs read statically from `agent.py`, plus the
  `[tool.apx.preview] uc_tables` include list) into it: `SHALLOW CLONE` by
  default, `DEEP CLONE` with `--clone-mode deep`, and a deep clone over
  `[tool.apx.preview] deep_clone_confirm_bytes` (default 10 GiB, estimated
  from main's `DESCRIBE DETAIL`) requires `--yes`. The clone SQL runs on
  `[tool.apx.preview] warehouse_id` (a declared Genie file's warehouse is
  the fallback) and main's tables are only ever read. Re-running `preview
  up` reuses a marked schema, refuses an unmarked one, and keeps tables
  already cloned; views, functions, volumes and models are skipped with a
  reason, and a table that fails to clone keeps main's identifier and is
  reported — `--strict` fails instead. The preview app starts bound to the
  clones: `APX_UC_TABLE_OVERRIDES` (a JSON main→clone map) plus
  `APX_CATALOG` / `APX_SCHEMA` when every declared table shares one
  catalog.schema, and tools that hard-code an identifier honor the map
  through `apx_agent.catalog.apply_table_override`. Each Genie copy's data
  sources (tables and metric views) are rewritten through the same map —
  handed from the UC provider to the Genie provider per run through
  `PreviewContext.handoff`, never a global — and a reused copy is updated in
  place when its sources differ; the committed file and its `deployments`
  are untouched. After the deploy, `preview up` prints the exact `GRANT USE
  CATALOG` / `USE SCHEMA` / `SELECT` statements the preview principal needs
  on the clones (never on main) and applies them only with `--apply-grants`,
  as the invoking user, one outcome per statement — never automatically,
  never a prompt. `preview down` deletes the Genie copies before dropping
  each clone schema (providers now tear down in reverse order): only a
  schema carrying this slug's marker is dropped, already-gone is tolerated,
  an unmarked schema is refused, and it works when the app is already gone.
  Both `--dry-run` plans print the schema, tables, mode, rewrite, bind env,
  grants and drop with no workspace or SQL calls, and `preview promote`
  never moves or references cloned data.
  Docs: `docs/deploy/preview-environments.md`,
  `docs/deploy/genie-agents-as-code.md`.

- **Preview environments, stage 3: declared Genie spaces get one
  preview-titled copy per branch, and `preview promote` pushes them to main
  on merge (#1319).** Declare space-as-code files under `[tool.apx.preview]
  genie_spaces` and `apx-agent preview up` creates a `<title> [preview
  <slug>]` copy of each before the app rolls out — same `serialized_space`
  (main's tables until stage 4), the committed file and its `deployments`
  untouched, and a re-run reuses the copy found by that exact title. The
  preview app is bound to the copies, never to main: the `genie_tool` /
  `genie_query_tool` / `genie_agent_tool` factories read
  `APX_GENIE_SPACE_OVERRIDES` (a JSON main→copy map) at import time inside
  the preview app, and `agent.toml` `genie_agent` bindings are repointed by
  staging the rewrite for the deploy only — `agent.toml` is restored
  byte-for-byte afterwards. After the preview app exists, its service
  principal gets any missing `CAN RUN` on each copy and `CAN USE` on its
  warehouse for `auth = "app"` bindings only (the same helper deploy uses,
  re-granting only what is missing); table and volume GRANTs are printed,
  never granted. When the branch changes pinned instructions, `preview up`
  registers the branch text as a new numbered version of the bound prompt
  and pins only the preview deploy to it (`APX_PROMPT_PINS`; never an alias,
  the committed pin stands). `preview down` deletes the copies through the
  new `apx-agent resources genie-space delete` — by id, refusing any title
  without the `[preview]` marker (main's space is never deleted), tolerating
  already-gone, still running when the app is gone. New `apx-agent preview
  promote` runs on merge: each file is pushed to main's recorded space in
  place (a missing recorded id fails clearly; never a title match, create,
  or delete) and changed pinned instructions are registered as a new
  numbered version with a pin-bump pull request opened through
  `promote_instruction_pin` — opened, never merged, and a closed-unmerged PR
  is a no-op. All three commands' `--dry-run` print the copies, bind env,
  grants, diff, pin bump, and deletes with no workspace or git/gh calls, and
  no path copies or promotes preview data. The scaffolded `preview-env.yml`
  now runs promote-then-down for merged PRs and down-only otherwise.
  Docs: `docs/deploy/preview-environments.md`,
  `docs/deploy/genie-agents-as-code.md`.

- **Hand off to a Databricks supervisor: plan one from the declared Genie
  spaces, generate it, and compare it against the current agent on the same
  evals (#1325).** `apx-agent handoff plan` inventories every statically
  declared Genie space — `agent.toml` `genie_agent` bindings, the
  `genie_tool` / `genie_query_tool` / `genie_agent_tool` factories,
  `DataAgent(genie_space=...)`, and YAML `type: genie` entries — reads each
  space's title and description, flags empty descriptions with a proposed
  one (marked as proposed, since the supervisor routes on descriptions),
  lists Genie One bindings as not hand-off-able as a space tool and
  unresolved space IDs, and prints the invoking user's Genie access
  findings; it creates nothing. `apx-agent handoff generate` is the same
  dry run without `--create`; with it, the supervisor is created through
  the existing supervisor code (or the saved `[tool.apx.deploy]
  supervisor_id` is reused, and a new one is saved the way `supervisor
  create` saves it) and one `genie_space` tool per space is synced through
  the new `publish_genie_space_to_supervisor`: stable tool-ID slugs,
  created when missing, updated when the description changed, never
  deleted, with the same friendly upgrade message when the installed SDK
  lacks the type. `--keep-agent` adds the current agent as one more
  sub-agent through `publish_to_supervisor`. Nothing is written to
  `agent.toml`. `apx-agent handoff compare DATASET --supervisor ID` scores
  one dataset (a local file or a Unity Catalog eval dataset) against two
  targets — the current agent as a deployed App/endpoint URL (same token
  resolution as `eval run --endpoint-url`) or as any Python callable
  (`pkg.module:fn`, any framework, no adapter), and the supervisor invoked
  through the serving endpoint resolved and verified from its record —
  with the Genie scorers plus the default scorers, on identical records
  with independent conversations. The report is side by side (table or
  JSON): per-scorer pass rates, latency p50/p95, outcome classes,
  not-assessed counts (evidence a target does not carry is never read as a
  pass or a fail), a plain verdict per scorer, a small-sample flag, and
  the regressions — records the current agent passed and the supervisor
  failed, with the question and each side's SQL and result shape, never
  row values. `--experiment` logs both runs to one MLflow experiment
  tagged `apx.handoff.role=current|supervisor` with the dataset version
  recorded. Docs: `docs/multi-agent/handoff.md`.
- **Genie calls are tagged in traces, and real Genie turns can be harvested
  into eval datasets and scored with Genie scorers (#1323).** Every Genie
  Conversation API call — the `genie_tool` / `genie_query_tool` /
  `genie_agent_tool` factories, `genie_one_tool`, and `agent.toml`
  `genie_agent` bindings — now stamps the documented `apx.genie.*` attributes
  on the calling span (space, conversation and message IDs, mode, status,
  outcome class, generated SQL, statement ID, result shape, latency, error)
  and the `apx.genie.space_ids` / `apx.genie.turns` tags on the trace, so a
  metadata-only `search_traces` finds Genie turns. Row values are never
  recorded; string literals in generated SQL are masked by default
  (`APX_GENIE_SQL_TRACE=full|redacted|off`); tagging never raises into a
  request and is a no-op without MLflow. The public `apx_agent.genie_trace`
  module (`genie_span` + `tag_genie_message`) tags direct Genie calls in any
  framework — LangGraph, an OpenAI-style function tool, plain Python —
  without wrapping any client. `apx-agent eval dataset add NAME --from-traces
  --genie` harvests real turns (selected by the trace tags, or by Genie span
  names for older traces, narrowed with `--space-id` / `--filter`) into an
  eval dataset: one record per turn with the question, masked SQL, result
  shape, outcome class, and mapped human feedback; records dedupe on the
  normalized question plus space ID so re-runs are idempotent; questions are
  scrubbed of obvious personal data (`--no-scrub` opts out) and the command
  prints a seen/deduped/scrubbed/skipped summary. A `genie_scorers()` bundle
  adds four plain `mlflow.genai` scorers — SQL executes (with an opt-in
  EXPLAIN re-check), result matches, declared tables only (via the space
  reader), and outcome class — run against an agent with `apx-agent eval run
  --genie-scorers`, or against a space directly with `apx-agent eval
  genie-space SPACE_ID DATASET`, which asks each question as the invoking
  user and surfaces the Genie access findings when the caller cannot run the
  space. Docs: `docs/evaluate/genie.md`.
- **Doctor proves Genie access for the runtime identity, and Apps API deploy
  grants the space-run and warehouse-use permissions (#1315).** Online
  `apx-agent doctor` now checks every statically declared Genie space —
  `agent.toml` `genie_agent` bindings (referenced or not), the `genie_tool` /
  `genie_query_tool` / `genie_agent_tool` factories, `DataAgent(genie_space=...)`,
  and YAML `type: genie` entries — for the identity that will call it:
  `CAN RUN` on the space, `CAN USE` on its warehouse, `USE CATALOG` /
  `USE SCHEMA` / `SELECT` on every table in the space definition, and
  `USE CATALOG` / `USE SCHEMA` / `READ VOLUME` on every Unity Catalog volume
  attached to the space, including volumes the running tool does not declare
  yet. A missing privilege FAILs, grants the checking identity cannot list
  WARN, and offline or unauthenticated runs SKIP. `auth = "app"` bindings are
  checked against the app service principal; `auth = "user"` bindings and the
  Python factories are checked against the identity running doctor, with a
  warning that every end user needs the same access. Apps API deploy
  (dedicated app and App Space) grants the app principal any missing
  `CAN RUN` and `CAN USE` for `auth = "app"` bindings after the app exists,
  re-granting only what is missing on re-deploys; the `agentbricks` path is
  unchanged. Tables and volumes are never granted automatically: doctor and
  deploy preflight print the exact `GRANT` statements, an interactive doctor
  offers `Apply these grants now? [y/N]`, and
  `apx-agent resources genie-grants --apply` runs the same statements as the
  invoking user, reporting each statement's outcome.
- **Preview environments, stage 2: declared Lakebase data gets one
  copy-on-write branch per preview, with a TTL (#1318).** When the project
  declares Lakebase data — a `lakebase_instance` resource on a tool (read
  statically from `agent.py`, never imported), `memory=` / `session=` stores
  of `type = "lakebase"`, or an explicit `[tool.apx.preview]
  lakebase_projects` list — `apx-agent preview up` creates a
  `preview-<slug>` branch of each declared project's default branch *before*
  the app rolls out, so the preview app starts already bound to it. The
  branch id follows the app-name rules (at most 63 characters, lowercase
  letters, digits and hyphens, stable hash suffix when truncated). Branches
  expire: the TTL defaults to 24h, `[tool.apx.preview] branch_ttl` sets the
  project default, `--branch-ttl` wins per run, and anything over the 30-day
  platform maximum is rejected with the limit named. Re-running `preview up`
  reuses the existing branch — never a second one — and refreshes its TTL.
  Stores whose host is an env reference (`host = "${LAKEBASE_HOST}"`) are
  rebound to the branch's read-write endpoint host through the preview env
  injection; literal hosts are called out and keep pointing at the base
  Lakebase. `preview down` deletes the branch, tolerates an already-deleted
  one, still runs when the preview app is already gone (the stage-1 early
  return no longer skips providers), and refuses a default or protected
  branch; both `--dry-run` plans list the branch create/delete steps with no
  postgres or other workspace calls. Projects with no declared Lakebase data
  are untouched — no postgres API calls at all. `apx-agent doctor` gains a
  check that warns when the installed SDK has no `postgres` API and, online,
  probes that the identity can read each declared project. Docs:
  `docs/deploy/preview-environments.md`, `docs/running/lakebase-recipe.md`.

- **Per-branch preview environments, stage 1: `apx-agent preview up/down`
  deploy and remove a throwaway copy of the app per branch or pull request
  (#1317).** The preview app is named `pr-<n>` with `--pr`, otherwise
  `<app[:12]>-<branch-slug>` — lowercase, at most 30 characters, with a
  stable hash suffix when the slug is truncated so long branches that share
  a prefix never collide. On the Apps API path (dedicated and App Space)
  everything keyed off the app name follows the preview name — upload path,
  deploy state, Runtime Store, tracing experiment — while a plain
  `agents deploy` still cannot rename an app; on the Bundle path a throwaway
  `preview-<slug>` target overrides the app name and `databricks.yml` is
  restored byte-for-byte after the deploy. The Agent Bricks (native) path
  cannot rename apps and fails before any workspace call with a clear
  message. Every preview app carries an `[apx-preview branch=<slug>]`
  description marker: `up` refuses to overwrite and `down` refuses to delete
  an app without it, and `down` is idempotent. Previews inject
  `APX_PREVIEW=1` and `APX_PREVIEW_BRANCH=<slug>` plus caller `--env` pairs,
  and they bind the base project's managed memory/session stores — no
  per-preview store is created (stage 1 does not isolate data inside the
  shared stores; the `PREVIEW_RESOURCE_PROVIDERS` seam is where later stages
  plug in per-branch Lakebase, Genie, and UC copies). `--dry-run` prints the
  derived name and plan with no workspace calls; `--json-output` covers plan
  and teardown. Scaffolded projects get a `preview-env.yml` GitHub workflow
  (up on opened/synchronize/reopened, down on closed, per-PR concurrency,
  staging service-principal secrets, PR comment with the preview URL), and
  `preview up` warns when the name was truncated or the workspace is near
  the managed-memory-store cap. Docs: `docs/deploy/preview-environments.md`.

- **An accepted optimizer winner becomes a pin-bump pull request for pinned
  instructions (#1312).** When **Improve instructions** runs on an agent whose
  instructions come from a version-pinned `[experimental.prompts]` binding
  (the single plain pin, or the pin whose key is `instructions`), the
  candidate response names that pin and the editor shows a **Promote**
  button. Promote is a separate, explicit click after the candidate review:
  it registers the winning text as a new version of the bound prompt name and
  opens a pull request that bumps the pin comment — nothing auto-saves,
  auto-merges, or silently edits the served agent. With no pin, the candidate
  goes to the editor exactly as before and no registration or pull request
  happens. A failed registration or `git`/`gh` step reports the error and
  leaves `agent.toml` and the working tree unchanged: `open_prompt_pin_pr`
  now restores the original branch, and when the bump was already committed
  the branch remains and the error names it. Aliases are still never followed
  or moved, and the transient optimizer bridge prompt is still registered and
  deleted as before.

- **Apps API deploy grants the app service principal on every bound prompt
  schema; doctor and deploy preflight check it (#1311).** After `apps.create`
  produces the app's service principal, deploy grants it `USE SCHEMA`,
  `EXECUTE`, `CREATE FUNCTION`, and `MANAGE` on the Unity Catalog schema of
  every `[experimental.prompts]` binding, on the dedicated app and the App
  Space placement alike. Re-deploys read effective privileges first and
  re-grant only what is missing, nothing is recreated, an app with no
  service principal fails the deploy with a clear error instead of skipping
  the grant, and a permission error on the grant surfaces. The `agentbricks`
  deploy path is unchanged — upstream grants there. Online `apx-agent
  doctor` checks the app principal's effective privileges on each bound
  schema: a missing privilege FAILs, a grants listing the checking identity
  cannot read WARNs, and offline or unauthenticated runs skip the check.
  Deploy preflight on every backend (agentbricks, `apps_api` dedicated,
  `apps_api` App Space) now runs the prompt-pin check and the grant check,
  so a bad or unreachable pin fails the deploy the way it fails doctor;
  projects with no `[experimental.prompts]` bindings are unchanged.

- **Apps API deploy grants the app service principal WRITE on the declared
  managed memory store (#1309).** The store is still created or reused before
  the app exists; once `apps.create` has produced the app's service principal,
  deploy grants it WRITE through the same
  `provision_managed_memory(..., grant_service_principals=[...])` helper that
  `apx-agent memory provision --grant-service-principal` uses, mirroring the
  session-store grant. Re-deploys re-grant without recreating the store, a
  permission error is never retried as a create, and an app with no service
  principal fails the deploy with a clear error instead of skipping the grant.
  Agents with no declared managed memory store are unchanged.

- **`apx-agent doctor` lists memory pipelines through the AgentBricks client
  (#1307).** The `Memory pipeline` check no longer pages a hand-written
  `GET /api/2.0/agents/memory-pipelines`; it lists through
  `_AgentBricksApiClient.list_memory_pipelines` from `databricks_agentkit`,
  built from the doctor workspace client the same way deploy builds it.
  Pagination and the OK / WARN / SKIP outcomes are unchanged, a missing
  AgentKit install degrades to the same skip as other AgentKit-backed checks,
  and the unused `ApiCaller` protocol is removed from the package exports.

- **`apx-agent doctor` reports the workspace session-store count (#1293).** For
  an agent with a declared session store, online doctor lists the workspace's
  session stores (every page) and adds a `Session stores` check that reports
  the visible count as OK. No service-level session-store limit is published,
  so the row is informational only and never warns or fails on the count; its
  detail points at the Lakebase limits that govern sessions per store and
  items per session. A failed list (authentication, permissions, or API
  availability) stays a WARN with the count unverified. Offline doctor, and
  agents with no declared session store, skip the row.

- **Pin Prompt Registry versions in `[experimental.prompts]`; APX loads them
  at startup and stamps traces and eval runs (#1245).** The upstream
  `agentbricks experimental prompts bind` value stays `catalog.schema.name`
  so `agentbricks deploy` grants keep working; the pin is the MLflow version
  URI in a trailing comment (`writer = "main.prompts.writer" #
  prompts:/main.prompts.writer/7`). Startup (`compile_agent` with
  `project_root`, and `setup_agent`) loads each pin with
  `mlflow.genai.load_prompt` and fails clearly when the prompt is missing or
  the loading identity lacks grants; a single plain pin, or the
  `instructions` key, replaces the agent's instructions, while templates stay
  available from `loaded_prompts` uninterpolated. Traces carry
  `apx.prompt.key`, `apx.prompt.uri`, and `apx.prompt.version` plus the
  native `mlflow.linkedPrompts` tag. `evaluate` and `eval_against_endpoint`
  record the same tags on the eval run and link each version with
  `MlflowClient.link_prompt_version_to_run`; `pinned_judge` builds a judge
  from an exact prompt version and records it as `apx.judge_prompt.*`.
  `apx-agent doctor` reports each binding: a missing or unauthorized pin
  FAILs online, and offline or unauthenticated runs record the pin without
  contacting the registry. Name-only and `@alias` bindings keep their
  previous behavior — APX does not load them — and doctor WARNs that they
  are not pinned. Promotion is a pull request that bumps the pinned version;
  `open_prompt_pin_pr` in `apx_agent._prompt_pins` rewrites the comment and
  runs the `gh pr create` flow. See `docs/running/prompt-registry.md`.

- **Doctor flags base-table grants that bypass tenant row-level filtering
  (#1299).** Part of bring-your-own per-tenant SQL credentials for row-level
  filtering. `TenantSqlConfig` gains optional `views`, `base_tables`, and
  `tenant_principal` fields. With them declared, `apx-agent doctor --online`
  adds a `Tenant SQL grants` row. It FAILs when the app service principal or
  `tenant_principal` holds `SELECT` or `ALL PRIVILEGES` on a base table,
  granted directly or on its schema or catalog. It WARNs when
  `tenant_principal` lacks `SELECT` on a view or `CAN USE` on the pinned
  warehouse. The grant reads are read-only. If the identity running doctor
  cannot list grants, the row WARNs that grants are unverified instead of
  failing. With no views or base tables declared, or offline, the row is
  skipped. Deploy does not emit warehouse or view grants, because the tenant
  credentials, not the app service principal, need them.

- **Per-tenant SQL credentials on ChatAgent and direct `/tools/<name>` routes
  (#1297).** Extends bring-your-own per-tenant SQL credentials for row-level
  filtering to two more routes. On ChatAgent (`/invocations`, streaming and
  non-streaming), the tenant id comes from `custom_inputs` or `tenant_header`.
  The upstream caller comes only from the Apps proxy headers on that route,
  never from `custom_inputs`. On a direct `/tools/<name>` call, and on MCP
  `call_tool`, which dispatches through it, the tenant id comes only from
  `tenant_header`. A tool-call body never names the tenant, so these routes
  need `tenant_header` set. `Dependencies.TenantSql` and
  `sql_tool(tenant=True)` run as the provider's token on the pinned
  warehouse. A missing tenant, an untrusted caller, a pattern mismatch, or a
  provider failure returns 403 before any SQL runs, with no fallback to the
  app service principal or `user_ws`. Session keys, checkpoint threads, and
  the memory principal (`Dependencies.Principal` on `/tools/<name>`) include
  the tenant. An app in tenant mode now refuses unsupported tools at startup,
  because direct tool routes skip compilation. The A2A route stays fail
  closed: it refuses tenant-mode turns.

- **Bring-your-own per-tenant SQL credentials for row-level filtering
  (#1295).** A new `tenant_sql=` agent setting registers an app-supplied
  provider that turns a tenant id into a token. apx-agent never mints these tokens. `sql_tool(tenant=True)` and
  `Dependencies.TenantSql` run as that token on the pinned `warehouse_id`.
  The token is kept off the per-user client, and the mode requires a pinned
  warehouse. apx-agent reads the tenant id from the request only when the
  authenticated upstream caller is in `trusted_callers`, and never from the
  model. A missing tenant, an untrusted caller, a pattern mismatch, or a
  provider failure refuses the request before any SQL runs. There is no
  fallback to the app service principal or `user_ws`, even with
  `APX_ALLOW_SERVICE_PRINCIPAL_FALLBACK`. Tools that cannot use per-tenant
  credentials fail at compile time and in `apx-agent doctor`, unless they are
  marked `tenant_safe`. Session keys, durable checkpoint threads, and the
  memory principal include the tenant id. Tokens are cached per tenant with
  refresh before expiry and an LRU bound, and they are never logged. The mode
  is wired on the durable agent server and the Responses agent. Grant checks
  and deploy grants come later. See `docs/safety/tenant-sql.md`.

- **`apx-agent doctor`: the memory-store list-failure hint no longer says to
  rerun as a workspace admin (#1292).** Databricks documents that any workspace
  user can list memory stores, so when the `Memory store capacity` count cannot
  list them the fix now points at authentication, Agent Memory Sessions preview
  enablement, and API availability. The check stays a WARN with capacity
  unverified.

- **`apx-agent doctor` counts workspace memory stores against the 50-store cap
  (#1289).** For a managed-memory agent, online doctor lists the workspace's
  memory stores (every page) and adds a `Memory store capacity` check: OK below
  45, WARN at 45 or more (5 or fewer slots left), and FAIL at 50 only when the
  declared store does not exist yet and so cannot be created. The fix points at
  the Databricks docs and says that raising the limit means contacting a
  Databricks representative. The count covers the stores the checking identity
  can list. Offline doctor
  still skips workspace probes. A native Agent Bricks deploy that fails with
  `Workspace has reached the maximum of … managed memory stores` now gets the
  same hint instead of the generic failure. Neither check blocks provisioning.

- **CI: after-auto-merge dispatches even when the merge beats `workflow_run`
  (#1288).** GitHub empties `workflow_run.pull_requests` once a pull request
  has merged, so when auto-merge landed seconds before the event was delivered
  (#1283, #1287) the job skipped and `beads-merge.yml` / `post-merge-ci.yml`
  were never dispatched. The job no longer gates on that array; it resolves the
  pull request from the CI run's `head_branch` and `head_sha` instead, and still
  runs only after a successful `pull_request` CI.

- **Docs: a workspace can have at most 50 managed memory stores (#1286).** The
  managed-memory docs and the managed-state contract map now record the
  workspace-wide store cap from the Databricks docs of 23 Nov 2026; raising it
  means contacting a Databricks representative. Behavior and API are unchanged.

- **Docs: managed memory search is hybrid BM25 + semantic (#1272).** The
  managed-memory docs, the managed-state contract map and the
  `ManagedMemoryStore.recall` docstring now describe search the way the
  Databricks docs of 23 Nov 2026 do: entries are ranked by relevance, combining
  full-text (BM25) and semantic matching over `content` and `description`, with
  at most 100 results and no search pagination. Behavior and API are unchanged.

- **`apx-agent eval monitor start|stop|status` (#1271).** Wraps MLflow
  production monitoring (Beta) for one registered scorer on the project's
  experiment (`--experiment`, then `[tool.apx] experiment`, then
  `MLFLOW_EXPERIMENT_ID`). `start` takes `--sample-rate` (required, in
  `(0, 1]`) and `--filter`, defaults `--scorer` to the judge from the newest
  `label align` run, and can register a code-defined scorer with
  `--from module:attr`. For experiments with Unity Catalog traces, it sets the
  monitoring SQL warehouse with `--warehouse-id`, or fails with the `CAN USE` /
  `CAN EDIT` guidance when no warehouse is set. `stop` calls the native
  `Scorer.stop()` (sample rate 0) and keeps the judge and its assessments.
  `status` lists scorers with their sampling config. There is no APX
  scheduler or job. `Scorer.start()` is experimental in MLflow `3.14`, so
  revalidate before bumping MLflow.

- **Breaking: `http_tool` routes through the Unity Catalog HTTP connection
  proxy (#1270).** `http_tool(connection, ...)` and the tools `openapi_tool`
  builds now send each request to
  `https://<workspace>/api/2.0/unity-catalog/connections/<connection>/proxy/<path>`
  with the calling user's Databricks token, instead of running the legacy
  `http_request()` SQL function on a SQL warehouse. Databricks checks
  `USE CONNECTION` and injects the connection's stored credential, so the app
  never holds the third-party token. `query` becomes URL query parameters,
  `body` is sent as JSON, and non-2xx responses pass through as
  `{"status_code", "text"}`. The connection still compiles to a `uc_securable`
  `CONNECTION` / `USE_CONNECTION` App resource, and the tool now also requests
  the `catalog.connections` user scope. **Migrate:** drop `warehouse_id=` from
  `http_tool` and `openapi_tool`. It is ignored with a `DeprecationWarning` and
  no `sql_warehouse` resource is declared for it. Make sure each calling user
  has `USE CONNECTION`. Docs cover schema-level (GA) vs metastore-level (Public
  Preview) connections, and point to `unity_gateway_mcp` when a `system.ai.*`
  connector covers the system.

- **Genie volume citations use the live Agent mode shapes (#1281).** A live
  Agent mode answer from a UC volume sent no annotations, so #1269's mapping
  returned `files: []` and no Sources line. `genie_agent_tool` now also reads
  markdown volume-explorer links in the report
  (`/explore/data/volumes/<catalog>/<schema>/<volume>?…&filePreviewPath=<file>`,
  mapped to `/Volumes/<catalog>/<schema>/<volume>/<file>`) and the
  `<chunk source="<file> (p.N)">` blocks in `search_context_files` output for
  page and snippet. Pages are best-effort and never fail the tool. Annotation
  mapping is unchanged. A `volume_index_not_ready` (or
  `volume_content_search_failed`) response is now a `ToolError` that says
  content search is still indexing and to retry in a few minutes. Genie as
  code validates `data_sources.volumes[]` (`path`, `description[]`, at most
  10), and `push` sends it, which attaches the volumes. Doctor and docs note
  that indexing takes several minutes after a volume is attached.

- **Genie Agents can cite files in UC volumes (#1269).**
  `genie_agent_tool(space_id, volumes=["catalog.schema.volume", ...])` declares
  the volumes attached to a Genie Agent as `uc_volume` resources. Each one is a
  `uc_securable` `VOLUME` / `READ_VOLUME` entry in the Apps manifest, with at
  most 10 volumes per tool. `structured=True` results gain `files`, with the
  `path`, `page`, `snippet` and `title` of each cited volume file. The default
  text lists each file citation as its path, page and snippet.
  `apx-agent doctor --online` probes each declared volume and names the
  **Analyze Files in Volumes with Genie Agents** preview. Doctor cannot detect
  whether that preview is on.

- **Breaking: `foundation_model_tool` has no Model Serving mode (#1275).**
  Every `foundation_model_tool` call now goes through Unity Gateway, as the
  chat model already does.
  - **Transport.** A plain `foundation_model_tool("databricks-<id>")` no longer
    queries Model Serving. It is rewritten to `system.ai.<id>`, the same rewrite
    `get_llm` applies, and posted to `/ai-gateway/mlflow/v1`.
  - **Identity.** Those calls run as the App service principal, not as the
    calling user (OBO). The tool no longer takes `UserClientDependency`.
  - **Grants.** Deploy emits `MODEL_SERVICE` / `EXECUTE` for the tool instead of
    `serving_endpoint` / `CAN_QUERY`. A leftover `CAN_QUERY` grant does not
    grant Unity Gateway access.
  - **Custom endpoints.** Any other plain name (not `databricks-*`, not
    `catalog.schema.service`) now raises `ValueError` when the tool is built.
    Put that model behind a Unity Gateway model service and pass its
    three-part name.
  - `RouterAgent`'s routing call, the dev-UI tool scaffolder, and the
    `onboard` / `generate` / `enrich` CLI helpers also call
    `/ai-gateway/mlflow/v1`; the CLI uses `system.ai.claude-sonnet-4-6`.
  The `serving_endpoint` resource kind, `CAN_QUERY` emission, the doctor
  serving-endpoint probe, Knowledge Assistant tools, embeddings and sub-agent
  endpoints are unchanged.

- **Unity Gateway MCP services (#1268).** `unity_gateway_mcp("system.ai.web_search")`
  (also `system.ai.dbsql`, `system.ai.sandbox`, `system.ai.genie_one_mcp`, and
  the GA connectors such as `system.ai.github` / `system.ai.slack`) wraps a
  `system.ai.*` MCP service at `/ai-gateway/mcp-services/<name>`, run as the
  calling user. Each tool declares the `ai-gateway` user scope and a
  `ServiceBinding(service, "user")`, the shape `sandbox_tool` uses (#1266).
  `doctor` looks each service up and names the Enhanced Unity Gateway preview
  for the Beta services, per-user sign-in for connectors, and Managed MCP
  Servers for tools that call workspace `/api/2.0/mcp/...` endpoints. The
  Managed MCP AI Search URL is now `/api/2.0/mcp/ai-search/...` with the
  `ai-search` scope (was `/mcp/vector-search/...`). See
  [docs/tools/mcp.md](docs/tools/mcp.md).

- **Unity Gateway model services as Apps resources (#1267).** The chat model
  and `foundation_model_tool("catalog.schema.service")` now declare a
  `model_service` resource, emitted as an Apps `uc_securable` /
  `MODEL_SERVICE` / `EXECUTE` resource (Public Preview) for the App service
  principal. On the Agent Bricks CLI path it is bound in the staged
  `agent.toml` `[experimental.model_services]`. A dotted
  `foundation_model_tool` name queries `/ai-gateway/mlflow/v1` with the
  three-part name. Plain names follow the same path since #1275 (above).
  `doctor` names a missing service, a missing `EXECUTE`, or unavailable Unity
  Gateway. See
  [docs/deploy/unity-gateway-model-services.md](docs/deploy/unity-gateway-model-services.md).

- **Agent Bricks CLI changelog, and install hints match the pin.**
  [docs/running/agentbricks-cli-changelog.md](docs/running/agentbricks-cli-changelog.md)
  records every PyPI release of `databricks-agentbricks` (0.2.0 through 0.11.0),
  written from the sdist diff. Live install hints that still said
  `>=0.9.0,<0.10` now say `>=0.9.0,<0.11`, the extra in `python/pyproject.toml`.
  That pin is unchanged, so 0.11.0 is documented and not what the extra installs.

- **Unity AI Gateway external guardrails stay a UI step (#911).** Rechecked
  2026-11-23: the external-policies page (updated 2026-11-18), the Model Service
  API object, `databricks-sdk` 0.170.0, and Terraform
  `databricks_ai_gateway_model_service` (registry page published 2026-11-23)
  still cannot read or attach an external service policy. `doctor` keeps the
  WARN and now names the UI attach step, plus that a runtime `ASK` is not
  something the check can see. The author walkthrough is
  [docs/safety/unity-gateway-external-guardrails.md](docs/safety/unity-gateway-external-guardrails.md).
  Deploy does not declare a policy it cannot read back.

- **`user:` state is managed memory; `app:` is deploy-time config (#947, #1233).**
  Cross-session preferences go through the Agent Bricks memory pipeline (about
  every 24h, or a manual run) and the memory tools (`remember` / `recall`).
  They are search, not a key get. `app:` values are `app_state` on the root
  agent (or `app_state:` in a coworker YAML spec, written onto `agent.py`).
  `agent.toml` and `[tool.apx]` do not hold them. Every ChatAgent, durable,
  Responses, and composite invoke seeds `app:<key>`, and `{app:key}` renders
  for every principal and session. A runtime write raises `ValueError` and
  does not replace the declared value. `apx-agent doctor` and
  `apx-agent agents describe` list the key names and not the values. A `user:`
  or `app:` key is still left out of conversation and composite session
  persistence, and the process logs that once per key. See
  [keyed-state-scopes.md](docs/design/keyed-state-scopes.md).

- **The financial-reporting coworker example uses managed stores.** The spec in `docs/agents/financial-reporting-coworker.md` matches `docs/coworkers/financial-reporting.yaml`: `memory` and `session` are `type: managed`.

- **Chat calls send a `databricks-*` foundation endpoint as its Unity Catalog
  model service.** `get_llm` maps `databricks-<id>` to `system.ai.<id>` on the
  AI Gateway request. A `catalog.schema.service` name is unchanged. The default
  declaration stays `databricks-meta-llama-3-3-70b-instruct`; the call uses
  `system.ai.meta-llama-3-3-70b-instruct`.

- **App Space deploys install through the workspace package proxy.** A space has
  no public egress. The deploy exports a hash-free `requirements.txt` from the
  staged lock, omits `uv.lock`, and starts with `python -m <entrypoint>`.
  Dedicated apps still omit the lock and start with `uv run`.

- **Breaking: `[tool.apx.agent]` migration was removed.** A leftover
  `[tool.apx.agent]` table in `pyproject.toml` or `.apx.local` still fails to
  load. `apx-agent agents migrate-config` was removed after 0.7.7, the last
  release that included it. Move runtime settings onto the agent in `agent.py`,
  deploy and registration keys to `[tool.apx.deploy]`, and `profile` /
  `experiment` to `[tool.apx]`.
- **Durable load tests use `agentbricks endpoint loadtest` (#1132).** No apx
  wrapper. One short sandbox run is recorded in
  [docs/running/endpoint-loadtest.md](docs/running/endpoint-loadtest.md): the
  warm-up `POST /api/invocations` returned HTTP 502, the CLI sent no measured
  requests, and the app stayed `RUNNING`.

- **Coworker gallery templates scaffold durable agents with managed stores (#1141).**
  The six gallery coworkers and the `docs/coworkers/` copies (plus
  `financial-reporting`) no longer declare `target: responses_agent` or Lakebase
  memory and sessions. They use `type: managed` for both, so a scaffolded coworker
  runs on `durable_agent_server`. Memory retrieval changes from pgvector search to
  managed full-text search; the per-template tables and embedding settings are gone.
  An Agent Bricks memory pipeline can distill sessions into that memory.
  The gallery scaffolds stay `tools: []`. The docs copies are the worked examples
  and each declare one governed `sql` tool. `financial-reporting.yaml` is docs-only.
  [`docs/coworkers/README.md`](docs/coworkers/README.md) records that split.

- **Breaking: apx no longer extracts or consolidates memory; use an Agent Bricks
  memory pipeline (#858, ADR 0001).** `apx-agent memory extract`,
  `apx-agent memory consolidate`, `consolidate_memories`, `extract_declared_session`,
  `extract_agent_session` and `extract_strategy_memories` are removed, along with
  `memory.extraction`, `memory.strategies`, `memory.strategy_prompts` and
  `memory.extract_every_n_turns`. A config that still sets one fails to load and
  names the replacement:
  `agentbricks memory pipeline create --session-store <s> --memory-store <m>`.
  Write strategy prompts into the pipeline's `--instructions`. A scheduled pipeline
  runs about every 24 hours, not every N turns. `apx-agent doctor` adds a
  `Memory pipeline` row that warns when the agent's managed stores have no
  pipeline. See [docs/running/managed-stores.md](docs/running/managed-stores.md#memory-pipeline).

- **`NativeBinding` is public API, and native deploys catch two runtime failures early
  (#1182, #1183).** `from apx_agent import NativeBinding` replaces the private
  `apx_agent._models` import, and the multi-agent docs cover it: sequential leaves, an
  App base URL, and both schemas on the bound leaf. The native durable deploy now
  refuses a string binding to a leaf that declares `input_schema` (a native peer
  answered 422), and refuses a root whose `[auth.user] additional_api_scopes` leave
  out a scope a bound peer declares (the peer answered 401 `MCP_USER_AUTH_REQUIRED`).
- **A root with named `bindings=` deploys on the native Agent Bricks path.** A root
  that binds other apps was refused with "cannot yet represent this agent's
  service-resource grants". It now deploys when `[auth.user] required = true`, since
  every bound hop runs as the request user; without it, the refusal says to set it.
  `--env` values also resolve `$VAR` bindings during the deploy's local load, so the
  binding gets the URL the App receives instead of failing as blank. Native staging
  now copies `[tool.apx.deploy] include` paths too; before, a project importing its
  own package outside the standard files deployed without it and crashed on import.
- **Two chat pages, not three.** `/` is the user chat and `/_apx/agent` the builder
  console. Opening `/_apx/chat` on its own now redirects to `/_apx/agent#chat`, keeping
  its query string. The console's Chat tab frames `/_apx/chat?shell=1`, and the topology
  dock keeps `?embed=1`.
- **Generated durable projects pass the real `agentbricks doctor` (#1133, ADR 0001).**
  `generate_project` and `agents scaffold` now write a standard Agent Bricks
  project: `agent.toml`, `.agentbricks/project.toml`, an APX-generated
  `server.py` that constructs `DurableAgentServer` and takes its LangGraph
  checkpointer from AgentKit, and an `app.yaml` that runs it. The project also
  declares `databricks-agentbricks[langgraph]`. A conformance test runs the real
  doctor on every template (base, data, coworker). **Breaking:** deploy no
  longer generates `agent.toml` or `app.yaml`. Run
  `apx-agent agents migrate-agent-toml` once in an older durable project, and
  copy `server.py` and `app.yaml` from a fresh scaffold into an older native
  project. Generation now imports the agent to compile `agent.toml`, so an
  invalid declaration fails at generate time, and `$ENV` bindings must resolve
  then, as they already must for `agents run` and deploy. The 16 durable
  examples now ship an authored `agent.toml` (written with
  `migrate-agent-toml`), and the conformance test runs the real doctor's
  manifest checks on each.
  For the `agentbricks` backend, deploy now requires the root `app.yaml`
  (#1145's tolerance below still applies to `apps_api`).

- **`agents run` serves a declared managed session in-process (#1145).** Under
  `agentbricks dev` (`DATABRICKS_AGENTBRICKS_RUNTIME_STORE_LOCAL=true`) the
  launcher replaces a declared managed session with an in-process checkpointer,
  as `agentbricks dev` does for its own bindings. A store that isn't provisioned
  yet no longer turns every local turn into a 502 `session store not found`.
  Local history is lost on restart, and recovery is off locally. Deployed runs
  still bind the declared store. `agents deploy` now also tolerates the
  APX-marker root `app.yaml` that a killed `agents run` leaves behind; an
  authored root manifest is still refused.

- **`responses_agent` runtime target is deprecated (#1134).** Per ADR 0001,
  `durable_agent_server` is APX's only runtime. Compiling (`compile_agent`) or
  deploying (`agents deploy --target apps`) an agent whose target resolves to
  `responses_agent` now emits a `FutureWarning` pointing to
  `durable_agent_server`. Behaviour is otherwise unchanged. The target will be
  removed after one release.

- **apx's Lakebase stores are deprecated (#1135, ADR 0001).** Memory, session
  and checkpointer stores of `type="lakebase"` keep working but log a
  deprecation warning once per process, and `apx-agent doctor` reports a
  `Lakebase stores` WARN. Scaffolds no longer emit a Lakebase session or the
  `lakebase` extra; `agents scaffold --lakebase` is rejected and
  `--no-lakebase` does nothing. apx's own memory extraction and consolidation
  are deprecated in favour of `agentbricks memory pipeline`. Move to managed
  stores with [docs/running/managed-stores.md](docs/running/managed-stores.md);
  history is not migrated.

- **`apx-agent agents run` serves durable projects on `agentbricks dev` (#1137).**
  A project whose declared runtime is `durable_agent_server` now runs through the
  real `agentbricks dev`, with the same command and environment the deployed App
  uses: local MLflow tracing, local Runtime Store, and the project's own `.venv`.
  `/api/invocations` and the `/_apx` dev pages come from one `DurableAgentServer`
  process. apx writes an APX-owned `app.yaml` at the project root for the run and
  removes it on exit. The command refuses an authored `app.yaml`, and it rejects
  `--reload` and `--host` because the Agent Bricks dev runtime has neither. Other
  projects and `--module` still run on uvicorn as before.

- **`databricks-agentbricks` bumped to 0.9.0.** The `agentbricks` extra now
  pins `>=0.9.0,<0.10`. Durable agents adopt AgentKit 0.9's error contract: a
  failed invocation returns `{"id", "status": "failed", "error": {"code",
  "type", "message"}}` in place of `{"detail": "agent invocation failed"}`. The
  message is the exception text with credentials and tracebacks redacted. A
  failed remote sub-agent hop now returns 502 `UPSTREAM_ERROR` rather than 500.

- **Generated form for flat typed-input schemas (#1124).** A typed entry agent
  whose input schema is flat (strings, numbers, booleans, string enums, dates)
  now gets a labelled form above the chat's JSON box. The form uses number
  inputs, checkboxes, dropdowns and native date pickers, and marks required
  fields. It fills in the JSON the box sends, and typing JSON updates the form,
  so validation is unchanged and stays on the server. Nested, array and union
  schemas keep the JSON box.

- **Native step cards show each step's input (#1123).** Above the output, a card
  now has a collapsible **Input** section with the payload the step received. The
  page resolves it by sha from the request it sent or an earlier step's output, so
  remote sub-agent hand-offs are readable without opening the child App. An input
  rebuilt by `input_preparation` shows "not on this page" with its sha. No
  server or wire change.

- **App Space deploys refuse user-identity tools in a role-required space
  (#1070).** A space that requires a role (`assume_group_id`) runs its apps with
  that role's permissions, not the calling user's. Deploy now fails, naming each
  tool and sub-agent hop that would run as the user (OBO). A role space with only
  service-principal tools deploys, and the authorization summary names the role.
  `apx-agent doctor` adds an `App Space role` row, which warns when the space
  can't be read. See `docs/design/a2a-trust-model.md`.

- **Test-only: the step-start-event tests no longer fail the
  `no-getattr-literal` hook (#1481).** The `run_graph_turn` assertion read
  emitted message contents via `getattr(m, "content", ...)`, which the
  pre-commit hook bans; it now uses `m.content` with `isinstance` narrowing
  and keeps the truthiness filter that drops the empty-string chunks the
  streamed path emits. No source or behavior change.

### Changed

- **One `_find_pyproject_upward` helper (#1529).** The identical nearest
  `pyproject.toml` walk copied into `_tool_config.py` and (nested) into
  `_inspection.py`'s `_resolve_agent_pyproject` now lives once in a private
  `_pyproject_finder.py`; both import it, and `_tool_config._find_pyproject_upward`
  stays importable. The search order in `_resolve_agent_pyproject` (cwd with
  agent config, then `__main__`, then cwd) and the cwd-only tools lookup are
  unchanged. No behavior or public API change.
- **One `_trace_attrs` helper for eval chain and canary apps (#1527).** The
  identical trace-attributes helper copied into `_eval_chain.py` and
  `_canary_apps.py` now lives once in a private `_trace_attrs.py`; both
  import it. Dict traces still prefer `tags` over `attributes`, and object
  traces still return a copy of `info.tags`. No behavior or public API change.
- **One tool-name `_slug` helper for HTTP and MCP tools (#1511).** The
  identical tool-name slugifier copied into `http_tools.py` and
  `mcp_consume.py` now lives once in a private `_tool_slug.py` that takes the
  empty-slug fallback as a parameter; each caller keeps its own
  (`http_request` / `mcp_tool`), and `mcp_consume._slug` stays importable
  with one argument for `_unity_gateway_mcp`. No behavior or public API
  change.
- **One `_brief` node helper for the workspace graph (#1510).** The identical
  `_brief(n)` node-summary helper copied into `workspace_graph/builder.py` and
  `workspace_graph/tools.py` now lives once in `builder.py`; `tools.py`
  imports it beside `Graph` and `get_graph`. No behavior or public API change.
- **One `_percentile` helper (#1506).** The identical nearest-rank latency
  percentile helper copied into `_canary_apps.py` and `_eval_sweep.py` now
  lives once in a private `_percentile.py`; both import it, as do the
  `_dev.py` and `_handoff_compare.py` callers that reached it through
  `_eval_sweep`, which stays importable. No behavior or public API change.
- **One `_now`/`_new_id` pair for A2A, sub-agent tasks and the workflow
  engines (#1507).** The verbatim UTC-ISO `_now()` copied into `_a2a.py`,
  `_sub_agent_tasks.py`, `workflow/engine_delta.py` and
  `workflow/engine_memory.py` now lives once in `_clock.py`, beside the
  verbatim hex-UUID `_new_id()` copied into `_a2a.py` and
  `_sub_agent_tasks.py`. No behavior or public API change.
- **One SQLAlchemy import helper for the Lakebase modules (#1503).** The
  import-and-raise `_require_sqlalchemy` copied into `_conversation_lakebase.py`,
  `_lakebase_engine.py` and `_memory_lakebase.py` now shares
  `_import_sqlalchemy_or_raise(missing_message)` in `_lakebase_engine.py`, with
  each module keeping its own missing-extra message. No behavior or public API
  change.
- **The dev UI's `.env` helpers are defined once (#1496).** `_find_env_path`,
  `_read_env_file` and `_write_env_file` were verbatim copies in
  `_ui_edit.py` and `_ui_setup.py`; `_ui_setup` now imports them from
  `_ui_edit`, beside the `_find_deploy_root` they build on. No behavior
  change.
- **One `_coerce_int` helper (#1497).** The identical integer-coercion helper
  copied into `_eval_chain.py`, `_topology.py` and `_trace_export.py` now lives
  once in a private `_coerce.py` that all three import. No behavior or public
  API change.
- **The nested-timeout escalation test is event-ordered (#1502).**
  `test_timeout_and_nested_failure_stop_outer_siblings` parked the slow step on
  a fixed 10s sleep inside a 1s wall-clock guard, so a loaded `pytest -n auto`
  runner could starve the loop past the guard and fail a healthy run. The step
  now parks on an event only the step deadline can end, and the guard widens to
  10s. Test-only; no production behavior change.

### Added

- **`apx-agent migrate ka-to-genie` (#1517).** Turns a Knowledge Assistant
  export into the document tools that replace it: for a files-based (volume)
  Knowledge Assistant, one Genie Agent as code over the same volumes, called
  in Agent mode; for each index-backed source, a Vector Search tool. Every
  generated tool carries grounding rules — answer only from the documents,
  cite the file or passage — so answers stay tied to the documents. The
  command is a dry run by default and creates the Genie Agent only with
  `--create` (a space already titled this is updated, never deleted); the
  source agent is only read. Plan from the live workspace (`--ka` /
  `--supervisor`, GET calls only) or from a saved `migrate export-ka` file
  (`--from`). Managed-volume limits are checked and reported — more than 10
  volumes on one agent, malformed volume paths, duplicates — and
  `file_table` sources are reported as blockers needing a decision. The
  same generation is a library function,
  `apx_agent.migrate.plan_document_tools(export, warehouse_id=...)`, ready
  for `migrate plan` (#1516) to emit.
- **`apx-agent migrate export-supervisor` (#1514).** The first step of the
  Agent Bricks migration (epic #1513): capture a Supervisor Agent — its
  instructions, every tool with its type and verbatim spec (including volume
  types and serving-endpoint tasks), its routing examples, and the knowledge
  sources of any Knowledge Assistant it uses — as one normalized, versioned
  JSON export that later `migrate` steps consume offline. The command is
  read-only (GET calls only, proven in tests by a fake client that fails on
  any other method). Library logic lives in the new `apx_agent.migrate`
  package; the export format is documented in
  `docs/design/migrate-export-format.md`.
- **`apx-agent migrate export-ka` (#1515).** New `migrate` command group, first
  command: a read-only export of an Agent Bricks Knowledge Assistant — its
  description, instructions, examples and knowledge sources as normalized
  JSON, either standalone (`--ka <id-or-display-name>`) or as the Knowledge
  Assistant tool attached to a Supervisor Agent (`--supervisor`, with
  `--tool` when several are attached). Every knowledge source is classified
  as `files` (a UC volume path), `index`, or `file_table` so later migrate
  steps can map each source without re-reading the API. Only GET calls are
  made; the source agent is never modified. The same export is a library
  function, `apx_agent.migrate.export_knowledge_assistant(ws, ...)`, so the
  Supervisor Agent export can reuse it.
- **Unity Gateway-first tracing, linked to MLflow span trees (#1483).**
  Every gateway model call now sends the active turn's W3C `traceparent` —
  the chat client from `get_llm` (sync, async and streaming) and
  `foundation_model_tool` — so with gateway trace linking enabled (Beta, per
  workspace) the gateway's span and usage rows carry the same trace id as the
  MLflow span tree and the governed gateway record joins the in-app detail in
  plain SQL. A call with no active trace sends no header; a failure to build
  or attach the header is debug-logged and never fails the model call; set
  `APX_AGENT_TRACEPARENT=0` to turn propagation off. `apx-agent doctor` gains
  two checks: `Unity Gateway tracing` (chat calls route through the gateway
  and `system.ai_gateway.usage` is readable — denied is FAIL, unverifiable is
  WARN) and `MLflow tracing` (MLflow installed and an experiment bound — WARN
  when not).
  [docs/running/tracing.md](docs/running/tracing.md) now leads with Unity
  Gateway tracing as the default baseline and MLflow spans as the detail
  layer, including the admin-enabled pieces (unified trace table, gateway
  trace linking) and a SQL join example.
- **`tools list` reads UC function tags, and marks them unavailable when it
  can't (#1484).** Function rows now carry the function's real UC tags as
  `key=value` strings, read from the UC entity tag-assignment API (one
  read-only call per listed function — the functions list/get responses have
  no `tags` field, so function rows always showed an empty list). An empty
  `tags` list now means the function genuinely has no tags; when the tag read
  is refused or fails — including if the API rejects `functions` as an entity
  type, which the API reference does not document — the row's `tags` is
  `null` in JSON, distinct from `[]`, and the listing gains one
  `function_tags` status carrying the reason. Tools still list and the exit
  code stays zero. MCP service and Genie space rows keep their tags as
  before. `docs/tools/overview.md` documents the source and the limitation.

- **The durable host accepts `request_context` over HTTP (#1486).** HTTP
  admission on `POST /api/invocations` ran the native-input check before the
  handler had removed the request context, so `input.request_context` was
  refused as an unknown key with 422 and tools on the durable host could never
  receive per-request context (#1454). Admission now skips the
  `request_context` key exactly as the handler does; the handler still
  validates it — identity fields inside it fail the invocation before the turn
  runs — and every other unknown `input` key is still refused with 422, a
  rejected id never reserved. The ChatAgent and ResponsesAgent hosts are
  unchanged. The `examples/request-context` README curl now shows the real
  native envelope (`id`, `input.messages`, `request_context` inside `input`).

- **The request-context README curl mints a real invocation id (#1495).**
  That curl sent the literal placeholder `<uuid>` as the envelope `id`, so a
  reader who copied it unchanged sent the text `<uuid>` and the SDK's UUID
  envelope validation refused the request. The curl now generates the id with
  `$(uuidgen)` — the envelope model requires a UUID, and a fresh one per
  invocation, since resubmitting the same id is treated as a retry. Docs only.

### Removed

- **The strands-migration example README (#1501).** Its invoke examples sent
  the literal placeholder `"<uuid>"` as the envelope `id` and `session_id`, so
  a reader copying them unchanged sent the text `<uuid>` where a UUID is
  required. The walkthrough is removed rather than fixed; the example itself —
  `before/`, `after/` and `MIGRATION.patch` — is unchanged.

### Fixed

- **CI test (3.13) teardown freezes now fail fast with stacks (#1695).** The
  intermittent freeze left an xdist worker's main thread inside `gc.collect()`
  during the session-cleanup phase — after the last test, where pytest-timeout
  is already cancelled and a signal cannot interrupt C-level gc — so the job
  sat silently until its 20-minute timeout. Two CI-only faulthandler
  watchdogs in `tests/conftest.py` (via `tests/_ci_teardown_watchdog.py`)
  cover the window: the existing in-run dump-every-240s watchdog stays (it
  produced the stack that located the freeze), and a teardown watchdog armed
  at `pytest_unconfigure` with `exit=True` hard-exits any teardown that
  outlives 90s after dumping every thread's stack to stderr, so xdist fails
  the job in minutes with the stack visible instead of blocking the merge
  queue. The timeout is overridable via `APX_TEARDOWN_DUMP_TIMEOUT`; local
  runs are unaffected. `tests/test_teardown_watchdog.py` proves the fail-fast
  against a deliberately blocked teardown.

- **A frozen pytest teardown now SIGKILLs the whole process group (#1695).**
  The #1698 watchdog armed at `pytest_unconfigure` with `exit=True` could not
  end the job: the controller can freeze before reaching unconfigure (the
  #1694 run stalled at 89% with every thread idle in execnet/MLflow/OTel
  background waits), and a one-process exit leaves the rest of the tree
  holding the step's output pipes, so the job sat until the 20-minute
  timeout anyway. The watchdog is now re-armed from the controller on every
  `pytest_runtest_logreport` (`tests/_ci_teardown_watchdog.py`): pytest-timeout
  bounds a single test at 90s, so over 120s with no report dumps every
  thread's stack and SIGKILLs the whole process group, ending the job in
  ~2 minutes with the stack. The 240s in-run repeat dump is gone (superseded);
  workers never arm it, and local runs are unaffected. The root cause of the
  stall itself remains unpinned; this guarantees it cannot hold the merge
  queue. `tests/test_teardown_watchdog.py` also pins the group kill — a
  sibling process must die with the watchdog's process.

## [0.7.3] — 2026-11-08

Headline: declared agent memory does real work (context-window trim,
auto-recall, typed extraction strategies, per-namespace retention), and App
Space deploys are preflighted against the Beta's egress, partner-powered AI and
package-proxy limits.

**Upgrading from 0.7.2: no public API is removed, but these change behaviour.**

- **Auto-recall is on whenever `memory=` is declared.** Each turn now appends
  the caller's top 5 memories to the system prompt. Set `auto_recall=False` on
  the memory config to keep the 0.7.2 behaviour (see Added).
- **`LlmAgent(context_window_tokens=N)` is now enforced.** It was stored and
  never read; the oldest whole turns are now dropped from the model request to
  fit N (see Added).
- **App Space deploys refuse more projects.** Preflight fails on a tool,
  sub-agent or OpenAPI spec that calls outside the workspace, on
  partner-powered AI turned off, and on install inputs that bypass the managed
  package proxy (`git+` or direct-URL deps, non-PyPI `[tool.uv]` indexes, URL
  lines in requirements.txt, VCS entries in `uv.lock`). Scaffolded projects
  that pin apx-agent by `git+https` would hit this, but App Space deploys now
  build and ship the pinned apx-agent as a wheel automatically (#1110), so
  those projects pass without any change (see Changed).
- **UC function calls reject unknown parameter names and non-boolean BOOLEAN
  values** before any SQL runs; before, they were ignored or coerced by
  truthiness (see Fixed).
- **Native `/api/invocations` returns 422 for invalid input** and does not
  persist the invocation (see Fixed).
- **Bundle canary promotion promotes the requested label**, not a newer
  canary (see Added).

### Added

- **Context-window trim (#1086).** `LlmAgent(context_window_tokens=N)` drops the oldest whole turns before each model call so the system prompt plus the remaining turns fit N tokens (approximate count). Turns are cut only at user messages, so a tool call is never sent without its result; system messages and the latest turn are always kept. Only the model request is trimmed; graph state and checkpointed history keep every message.
- **Auto-recall (#1087).** With `memory=` declared, the caller's top-k memories for the latest user message are appended to the system message each turn, under the same principal scoping as the recall tool. The block is never written to state or history; a failing store logs a warning and the turn continues. Options: `auto_recall` (default on), `recall_k` (5), `recall_min_score` (0.0).
- **Typed memory strategies (#1088).** `memory.strategies` declares `facts`, `preferences` and `summary` (each writes to the namespace of that name), and `strategy_prompts` overrides a strategy's instructions while its output contract stays fixed. Auto-recall covers the default namespace plus `facts` and `preferences`; `recall_namespaces` adds more (including `summary`) to that set rather than replacing it.
- **`memory.extract_every_n_turns` (#1089).** Runs the declared strategies after every N user turns, off the request path, on a one-worker background executor as the app service principal. Records are written under the session's user and replace that session's earlier ones, so re-delivery never duplicates. Lakebase and in-memory only.
- **Per-namespace memory retention (#1090, #1101).** `memory.retention = {default_days, namespaces: {ns: days}}`. Lakebase runs one delete pass at app start, durable servers included; `apx doctor` reports the declared retention. In-memory and managed stores reject the setting. `apx-agent memory purge` runs the pass on demand, so retention can run on a schedule.
- **App release history and rollback.** `apx-agent releases history` lists an App's platform deployments and the active one; `releases rollback` restores an exact same-App packaged-source snapshot. Bundle canary promotion now selects the requested label.
- **View result on native chat.** A View result button beside the run status opens the recorded answer and its evidence inline; exact JSON stays collapsed. Approval status is shown only when it was recorded.

- **Discover shows this agent; the agent page links to the App and its MLflow experiment.** Discover (`/_apx/discover`) draws the agent in the workspace graph: the App node when deployed, otherwise an `Agent` node, with `uses` edges to every declared resource it finds, and an "Only this agent's assets" filter. A "This agent" panel shows the Databricks App and MLflow experiment links, the model, the bound session and memory stores, and the declared resources not in the loaded graph. `graph.json` gains an `agent` overlay (`id`, `footprint`, `unplaced`); `/_apx/workspace-context` gains `app_url`, `experiment_url`, `model`, `session_store`, `memory_store` and a `node_id` per resource. The `/_apx/agent` sidebar adds the two links.
- **Chat reload keeps earlier turns on durable hosts (#978).** Reloading `/` or `/_apx/chat` now renders the session's earlier user and assistant turns above the restored run. They are read from `GET /api/session/history`, which reads the checkpoint the durable handler writes, under the same SDK-namespaced session and user principal, so one user never reads another's thread. Agents with no graph checkpointer (no bound session store, or keyed composites, which persist state instead) return no earlier turns. Under app-auth, sessions are keyed by session id alone, as `/api/invocations` already is.
- **Events timeline on durable hosts.** The Events tab is back on native `/_apx/chat`, fed from the durable event stream. It lists the user turn, each tool call and response (by tool name), each step and the assistant reply, filterable by All / Messages / Tools / Steps. Rows are built with `textContent`, so tool output is never parsed as markup (on every host, not only durable ones). History, Trace and Eval stay hidden on durable hosts.

### Changed

- **App Space deploy refuses tools that call outside the workspace (#1068, #1080).** App Space Beta has no public internet egress. Remote MCP tools, `remote_agent_tool`, `sub_agents` URLs and URL-loaded `openapi_tool` specs are checked; a host passes only if it is the workspace or a Databricks App that `apps.get` resolves in this workspace. Plain `@tool` HTTP clients cannot be checked.
- **App Space preflight checks partner-powered AI and the package proxy (#1069).** Deploy refuses when the workspace partner-powered AI setting is off (an unreadable setting warns), and lists each install input that bypasses the Databricks-managed package proxies. `apx doctor` reports both, plus manual rows for the account-level setting and Cross-Geo processing.
- **`agents scaffold` ships the apx wheel for App Space deploys** instead of a `git+https` dependency, so a scaffolded project passes the package-proxy check (#1110).
- **One remote-hop OBO header rule (#1050).** `remote_agent_tool`, bound remote leaves and the dev-UI hub invoke route build their headers with one internal helper, `_obo.remote_hop_headers` (forwarded user token, `Authorization: Bearer`, `X-Forwarded-Host`). No public API change.
- **An Apps API deploy prints the fix for a warning prerequisite**, as the other deploy paths already did. The six copies of deploy's check-and-stop loop are now one helper (#1051).
- **A project's OKF bundle grounds a live-introspected DataAgent.** With `ws=` (e.g. `DataTemplate.build`), introspection still supplies the tables. The project's `.apx/okf` bundle for the same catalog.schema now also adds its descriptions, glossary and golden queries; previously they were dropped on this path. An explicit `tables=` override still skips the bundle. Without `ws=`, the bundle was already the default.

### Fixed

- **`doctor` no longer flags the scaffold's apx-agent git dependency for App Space projects; staged wheels are always refreshed (#1111).**
- **UC function inputs are validated.** Unknown parameter names and non-boolean BOOLEAN values are rejected before SQL. Dev UI diagnostics show only an explicit allow-list of settings and never invoke `_demo_mode` callbacks.
- **Invalid native input is rejected before persistence.** `/api/invocations` answers 422 and does not reserve the invocation id.
- **Apps slash-redirects no longer point at localhost.** Same-host `Location` headers are now path-only.
- **Discover stays scoped to the project across reloads.**
- **`lineage_tool` calls the documented table-lineage endpoint (#983).**
- **`describe-cli` lists the `--no-` form of boolean flag pairs.**
- **Trace filters quote values for MLflow.** `traces list --agent/--operation` and `align_judge` no longer break on a quote in the value.
- **Events timeline.** A restored run keeps its user row, a sequence's answer closes the timeline, rows read left-aligned, and the filter is styled.
- **Examples.** The shortage `compile_demo` SQL binds `component_id`, and the afr-enrollment-api fallback escapes ILIKE terms.
- **Deploy smoke no longer fails keyed composites.** A composite with `session_keys` and a bound session store saves state, not a graph checkpoint, so its turn returns no checkpoint coordinate. The execution smoke now reads a checkpoint back only for an `LlmAgent`; before, a working keyed-composite deploy was reported as failed (both the bundle and `apps_api` paths).
- **`apx doctor` checks the settings the imported agent declares (#1049).** Doctor built its prerequisite, image and agent.toml rows from the pyproject plus the literal values it reads from `agent.py`. A setting given as a variable, such as `memory=MEM`, never reached those rows, so a managed memory store that deploy checks went unchecked. Doctor now merges the imported agent's settings the same way deploy does.
- **`apx doctor --durable` checks the App that deploy deploys (#1048).** With a `databricks.yml`, the Deploy stage took the App name from `[tool.apx.deploy] app_name`, which names only an Apps API App, instead of the bundle's `name`. A valid bundle failed the `agent-bricks-` name check. A bundle that left out `name:` failed with `KeyError: 'name'`, and one with two Apps gave a misleading reason. The Deploy stage now uses deploy's own resolver.
- **A composite serves on the session store agent.toml binds (#1047).** An `apps_api` deploy of a composite with `session_keys` set `AGENT_SESSION_STORE` to the auto-derived `apx-<name>-sessions`, so the App served on that store rather than agent.toml's `[session_store]`. `apx doctor` checked the auto-derived name for every durable agent, including composites that bind no store. Deploy re-checked the store only for an `LlmAgent`. All three now use one rule, `project_session_store`.
- **Eval cases at the project root.** `evals.json` is read and saved beside the agent module, or at the project root when a host started by its own launcher has no importable `agent` module. Before, such hosts showed no cases and could not save them.
- **Eval works on durable hosts.**
  - The page's script no longer fails to parse: an extra `}` stopped every case from rendering on every host, and the Run / Run All / Reset buttons are labelled again.
  - On a durable host, a case runs over `/api/invocations` in a fresh session and is judged on the run's declared answer.
  - Only a typed entry step, which a free-text question can't reach, hides Eval. Previously any typed step hid it, while the nav still linked to it (a 404).
- **A readable Knowledge page.** The glossary comes first, and tables are listed under "Tables" (they were labelled "Views"). Each table is one collapsed row (name, overview, column count) that opens to its columns. A filter box narrows tables, columns and terms, and `backtick` spans render as code.
- **Knowledge page with a bare bundle.** A bundle that has tables but no descriptions, glossary or functions yet (e.g. one just generated) no longer shows "No OKF knowledge bundle found". The page names the bundle and points to Grounding.
- **Readable Discover warnings.** A partial workspace graph lists one line per cause, e.g. `functions, models, volumes in 33 schemas (…): <reason>`. It no longer prints one line per schema, and drops the SDK's request id and `Config:` dump. Note that a Databricks Apps user token cannot list functions, registered models or volumes, because no Apps user scope covers them.

### Docs

- Which of the three deploy paths `agents deploy` runs; the Apps URL inbound U2M/M2M client path (#969); the OBO consent lifecycle (#970).
- Memory: a design note for typed strategies, the managed-scoping docstring, and sessions/memory drift (#1091); the customer_triage README names the `apx-agent` CLI and its real session store.

### Tests

- Flaky fixes: MLflow trace exports drain before the eval-sweep integration test; the data-triage entrypoint asserts `/mcp` after durable startup, not before.
- New coverage: doctor's OBO workspace-scope row (#968), the ai-functions `user_api_scope` round-trip (#965), eligibility-agent's not-found `ToolError`. `pre-commit run --all-files` passes again.

## [0.7.2] — 2026-10-29

Headline: apx declarations compile to the native Databricks durable agent
runtime, which is now the only Apps host. Composite and A2A agents run on it,
and managed sessions and memory replace app-owned state on that path.

**Upgrading from 0.7.1: this release contains breaking changes.** Pin
`apx-agent==0.7.1` if you are not ready for them.

- **`[tool.apx.agent]` is an error.** Declare settings on the Python agent
  and run `apx-agent agents migrate-config` (see Removed).
- **Apps host is `DurableAgentServer` only.** The responses/ChatAgent Apps
  host is gone (see Changed).
- **Model Serving is removed.** Its deploy target and hosting API are gone,
  and agents deploy to Databricks Apps (see Removed).
- **The TypeScript agent runtime is retired** (see Changed).

### Added

- **Calmer step cards.** A typed output opens one level at a time: plain values show, nested objects and lists are closed rows with a count (`decision 11 fields`, `scenarios 3 items`), a list of flat records opens as a small table, and nested parts are built only when opened. Details is compact: only recorded facts, short ids and hashes (full on hover), and one `not recorded: …` line. A step that ran in its own App no longer says `local`; a remote step names its App (`→ pricing-app-prod`).
- **Typed step outputs on the native chat card.** Each step card shows its own typed output (the exact recorded artifact, matched by sha256) as a collapsed `Output · <Contract>` key/value tree: objects indent, lists show as rows, bounded to depth 6, 50 items per level and 300 characters per value, text only.
- **Readable native chat.** A step's `output_message_path` is also the answer when that step is a `SequentialAgent`'s last step, not only when it halts. The native chat page shows just that text (marked `apx_answer`, formerly `apx_halt_message`), and every step's exact JSON stays in the recorded output. Each step card is one line (`✓ calibrate · recommended · remote`), with its provenance one click away under Details. A message path that can never be shown is refused at compile time, replacing the declaration-time `output_status_path` requirement.
- **Quick-reply buttons on an answer.** `LlmAgent(output_replies_path=(...))`, beside `output_message_path`, names a list of 1-4 short strings; the native chat page shows them as buttons under the answer, and a click sends that text as the next message. Anything unusable in the field is ignored.
- **A halting step's question is the answer.** `LlmAgent(output_message_path=(...))` names the output field a person reads when the step halts a `SequentialAgent`. The sequence ends with that text as a plain assistant message, and the native chat page shows it instead of the step's JSON. See [composite-session-keys](docs/design/composite-session-keys.md).
- **Session state and intake on durable composites.** `SequentialAgent(session_keys=(...), halt_statuses=(...))`: the listed state keys persist across turns of a durable session in the App's managed Session Store (per agent, user and session; only completed turns save; nothing else carries over), a step whose declared status is a halt status ends the sequence with its message, and typed `apx_data_parts` start an intake-first sequence at its first typed step. A full checkpointer, recovery and approvals stay refused for composites. See [composite-session-keys](docs/design/composite-session-keys.md).
- **Dev UI on typed native hosts.** A `durable_agent_server` App whose leaves declare `input_schema`/`output_schema` now mounts the developer surfaces (`/_apx/agent`, Topology, Discover and the other read-only pages) when `APX_DEV_UI=1`, with the native workflow chat as its Chat tab. The free-text Eval actions and tab stay off there; tool replay still works. On Apps it remains opt-in, as before.
- **Scaffolds declare settings in Python.** The model-serving and Apps `responses_agent` scaffolds write their settings as keyword arguments on the agent in `agent.py` (the default Lakebase session included), and registration keys in `[tool.apx.deploy]`. No scaffold writes `[tool.apx.agent]` any more.
- **Generated projects declare settings in Python.** `generate_project` (YAML specs) and the native scaffold write every runtime setting as keyword arguments on the root agent in `agent.py`, and only `[tool.apx.deploy]` (with `bindings` and `resources`) in `pyproject.toml`. Every agent class accepts `description`, and `workflows`, `data`, `executor` and `example` are app-wide settings. Settings passed as dicts validate into their models. The config loader reads literal `target=`, `memory=` and `session=` from `agent.py` when the TOML omits them, so deploy routes, checks and provisions before importing the agent.
- **Memory and session backends on the agent.** `memory=` also accepts a `MemoryBackendConfig` (or a dict), and `session=` accepts a `SessionBackendConfig` (or a dict), so explicit Lakebase backends no longer need `[tool.apx.agent.memory]`/`[tool.apx.agent.session]`. A durable target's auto-attached managed session no longer counts as a declaration, so it can't override an agent's own `session=`.
- **Agent settings from Python everywhere.** `eval`, `lint`, `test`, deploy registration, `agents register`, `advertise` and `supervisor add` read `model`, `name`, `description` and `data` from the Python agent as well as the TOML. Doctor imports agent.py under isolation. Target detection, project scans and `status` read agent.py statically, without importing it. Durable discovery uses the compiled config instead of re-reading the working directory, and the dev-UI grounding action no longer edits pyproject.toml.
- **CLI metadata homes.** `profile` and `experiment` live in `[tool.apx]` (`profile` in `.apx.local`). Registration keys (`registered_model`, `catalog`, `schema`, `supervisor_id`, `registry_table`, `tools_table`) live in `[tool.apx.deploy]`. `migrate-config` moves them, and CLI writers now edit only their own TOML section.
- **`[tool.apx.deploy]` and `migrate-config`.** Deploy settings (`name`, `host`, `space`, instances/autoscale, `backend`) have their own table next to #986's `app_name`. Dev-UI `examples=` is an agent setting. `apx-agent agents migrate-config` moves a project off `[tool.apx.agent]`, keeping the table until Python declares every field.
- **apx settings on any agent.** Every agent class takes apx runtime settings; `resolve_settings` merges them with `[tool.apx.agent]` and fails on conflicting values. Leaves compile with their own `model` and stamp their own `identity`.
- **Discover workspace graph.** `workspace_graph_tools()` gives agents six OBO-scoped tools over the caller's Unity Catalog, Genie, Vector Search, Model Serving and Apps graph, and the Discover canvas renders the same graph from `/_apx/discover/graph.json` and `/_apx/discover/impact/{id}`.
- **Session dollar cap (#836).** `LlmAgent(session_budget={"usd": D})` (alone or
  with `tokens`) refuses a served turn when cumulative usage, priced from the
  same token metadata, reaches `D`. Rates come from published FMAPI list
  prices; a model without a rate fails closed instead of running uncapped.
- **`{user:}` / `{app:}` instruction templating (#947).** `{user:pref}` and `{app:flag}` substitute from the keyed `state` dict. ConversationStore persistence stores only unprefixed session keys; managed session/memory stores are not a user/app KV, so cross-session scoped writes stay open. [keyed-state-scopes](docs/design/keyed-state-scopes.md).
- **Existing-agent registration from its card (#834).** Hub registration keeps the crawled card's `instructions` and `tools` (skills stay the fallback), and copies the response `traceparent` onto the card as `trace_header`. `RemoteDatabricksAgent` uses those card fields the same way.
- **Native durable runtime.** Agent declarations compile to a native MLflow
  `ResponsesAgent` or `DurableAgentServer`. One declaration selects the runtime,
  App Space and managed session binding. Deploys hand store reconciliation to
  the Agent Bricks CLI. New Apps scaffolds default to `durable_agent_server`;
  `--runtime responses_agent` keeps the compatibility layout (#865–#867, #877).
- **Composite and A2A agents on the durable runtime.** `KeywordRouter`,
  `SequentialAgent` and A2A peers compile to `durable_agent_server` (#900).
  Durable recovery traces join on the invocation id (#920).
- **`apx-agent doctor --durable`.** A readiness check that runs the native
  runtime rather than reading config. It follows the same deploy routing as
  App Space projects (#907, #908).
- **Apps API deploy path.** `[tool.apx.agent.deploy] backend = "apps_api"`,
  with `entrypoint`, `include` and `env`, deploys with get-or-create steps and
  keeps the declared app name. Use it for `mcp-` names that the Agent Bricks CLI
  would rename (#913, #915).
- **Agent identity (#816).** `[tool.apx.agent] identity` declares the agent's own
  principal: `"sp"`, `"obo"` or `"named-sp:<name>"`. Tools that declare no
  identity inherit it; a per-tool `identity` still wins. `apx-agent deploy`
  reports the agent principal and names each operation's principal in the
  authorization summary. A tool call's span carries `apx.principal` (the
  principal it ran as) and `apx.user.hash` (the user whose request triggered
  it). A declared name is the App's own service principal. A Databricks App
  holds one such credential, and the declaration does not create a second
  one (#925).
- **Per-caller MCP tool allowlist.** `callers = [emails]` on a tool hides it
  from other MCP callers, and `/api/tools/<name>` returns 403 `caller_denied`.
  A request without a caller email is denied (#929).
- **Declared session-to-memory extraction.** `[tool.apx.agent.memory.extraction]`
  stays off until `enabled = true` on a managed memory store with a managed
  session store. `apx-agent memory extract --session-id` distills that one completed
  session through AgentKit. `--dry-run` returns the entries without writing,
  and a real write is read back before it is reported. The session is not
  rewritten, and existing-memory consolidation is unchanged (#928).
- **Lakebase → managed memory import.** `inventory_memory_table` and
  `import_memories` copy a Lakebase memory table into a managed memory store.
  Source rows are left in place, and an interrupted import can be re-run
  (#927).
- **Managed state contract map.** [docs/design/managed-state-contract-map.md](docs/design/managed-state-contract-map.md) records the AgentKit 0.4.0 / SDK 0.146.0 methods this checkout can call and maps MemoryStore, ConversationStore, session state and checkpoints onto them. A `fevm` probe on 2026-10-13 found managed memory and session stores enabled (Beta, Lakebase-backed) and completed a disposable `add`/`get`/`recall`/`update`/`delete` plus an actor isolation check. Retention and measured cost remain unknown (#854, #924).
- **Doctor names services that need a guardrail-policy check.** It lists the
  bound model service and every `service_policies` target to confirm in the
  Unity Gateway UI. No API can read these attachments back yet (#917).
- **Instruction optimization for named child agents** (#852).

### Changed

- **Du Bois dev UI is back.** Every `/_apx/*` page and the Topology/Discover canvas use the dark Du Bois theme again (the AgentKit palette from #979 is reverted; the token plumbing stays). Durable hosts serve apx's own chat at `/` and `/_apx/chat` on the `/api/invocations` transport instead of the vendored AgentKit chat (whose turns the durable handler rejected). Its right panel shows the Tools tab and MCP bar there; History, Trace, Events and Eval stay hidden on durable hosts until they read from the durable transport. A project UI mounted at `/` no longer hides `/_apx/chat`.
- **The example graph spec is a YAML spec.** `examples/graph_spec/pyproject.toml`, a graph declared under `[tool.apx.agent]`, moves to `python/examples/graph_spec.yaml`, where `apx-agent agents run`/`deploy` materialize it into a sibling project. It loads to the same `AgentConfig`, and the top-level `examples/` directory is gone.
- **In-repo projects declare settings in Python.** The examples, `hello-world`, the `samples-*` apps and `payroll-coworker` no longer use `[tool.apx.agent]`; they were migrated with `apx-agent agents migrate-config`, and a test pins what each one serves. The `samples-*` apps declare `target="responses_agent"`, which makes their Lakebase session config valid again, and `payroll-coworker` drops its removed Delta stores (its `memory="persistent"` knob already uses Lakebase). `migrate-config` now counts an `agent.overlay_instructions(...)` line as declaring `instructions` and checks settings against a target declared on the agent, and `overlay_instructions` works on router, sequential and parallel roots.
- **Native CLI vocabulary (#862).** `--target` is the hosting destination; `[tool.apx.agent].target` is the runtime. Native deploy/destroy accept `--environment` as an alias of `--bundle-target`. Doctor reports destination and declared runtime separately. Generated native dependencies stay `apx-agent[eval,agentbricks]`; `apx-agent[apps]` was never an extra, so run/doctor now tell you to install `uvicorn[standard]`. Example projects that still asked for the nonexistent `apx-agent[langgraph]` extra now use published extras (`eval`, plus `agentbricks` where the durable runtime is declared).
- **Managed store live acceptance (#855/#856).** A disposable provision/CRUD/isolation probe on profile `DEFAULT` (`fevm-serverless-stable-7def3z`) succeeded and deleted its stores. Opt-in re-run: `APX_MANAGED_STATE_LIVE=1`. Retention, grants, and App-process startup remain open.
- **Durable host consumer inventory (#864).** [docs/design/durable-host-consumers.md](docs/design/durable-host-consumers.md) records which ChatAgent / `/invocations` / A2A callers still exist. `test_durable_host_consumers.py` freezes that set so `_chat_agent.py` is not retired while Model Serving, eval, `run_once`, the Responses compatibility host, or A2A still import it. Disposable app `agent-bricks-864probe` `apps stop`/`start` rolled a new SNAPSHOT; PAT cannot invoke the Apps URL (SSO). Cursor Arca hijacked `localhost:8020` U2M OAuth, so session read-back stayed open. The probe app and `apx-864probe-sessions` were destroyed on 2026-10-21.
- **Breaking: the Apps host is `DurableAgentServer` only** (#898, #926, #930).
- **Breaking: the TypeScript agent runtime is retired.** The internal AppKit
  host and Python tool bridge are removed. Examples run on the native server.
  The browser TypeScript clients and the Python `ResponsesAgent` target
  remain (#873, #879).
- **The chat LLM goes through AI Gateway only.** `get_llm` always uses the
  gateway, and Apps no longer grant `CAN_QUERY` on the chat model. Legacy
  external-model chat endpoint provisioning is removed (#861, #872, #874).
- `databricks-agentbricks` bumped to 0.5.0 (#922).

### Fixed

- **Composite session store name on Apps.** A composite with `session_keys` compiled on the serve path failed with "session_store conflicts with the declared session.store_name" whenever the App's `AGENT_SESSION_STORE` differed from the config's auto-derived default. Composites can't declare `session=`, so the App's store now wins over that default; an explicitly declared session still has to match.
- **Store and halt-message checks are stricter.** A composite *without* `session_keys` whose agent.toml binds a `[session_store]` is now refused at deploy preflight; serving it with `AGENT_SESSION_STORE` already failed at startup. Only a real store-name conflict falls back to the mismatch finding. `output_message_path` without `output_status_path` is refused at declaration instead of doing nothing.
- **Deploy preflight and `doctor` agree with serving on a composite's store.** The agent.toml check compared a composite's `[session_store]` against the auto-derived name and blocked the deploy, and the Apps API doctor preflight refused any `[session_store]` on a composite. agent.toml's store now wins over the derived name, and a composite with `session_keys` may bind one. An explicitly declared session still has to match.
- **Native chat page script error.** The script that opens the right panel's Tools tab was inserted at the first `</body>`, which on native pages sits inside the inlined DOMPurify; the page threw `Unexpected identifier 'button'`. It now goes before the page's own `</body>`.
- **Discover lineage on Apps.** On a deployed App, table lineage in the workspace graph now comes from one query over `system.access.table_lineage` (as the caller, on the App's `MLFLOW_TRACING_SQL_WAREHOUSE_ID` warehouse; the last year, edges between tables in the graph). The workspace-graph tools now declare the `sql` scope it needs. On Apps the lineage REST API rejects user tokens, so every lineage edge was missing; it is now only the fallback, with a warning naming the reason.
- **Doctor and settings cleanup.** `apx-agent doctor` reuses one import of a cleanly loading `agent.py` across its isolated checks instead of importing it per check. A conflict with a `model=` read statically from `agent.py` names agent.py, not pyproject.toml, in both `doctor` and `doctor --durable`. The doctor's tools row no longer suggests removing `[[tool.apx.tools]]` for a `[tool.apx.agent]` table. `deploy --yes` help no longer mentions a secret scan, which deploy doesn't run. Dead template and secret-scan helpers are deleted, and 11 broken links in the user docs are fixed and guarded.
- **Doctor and deploy read settings declared on the agent.** `apx-agent doctor`'s sub-agent reachability, A2A trust, memory-backend and ABAC compute checks used to skip settings declared in `agent.py`; `sub_agents=` on the agent now reaches the resolved config; and a provider-prefixed `model=` on the agent fails deploy preflight (including `--dry-run`) before any side effect, as a TOML one did.
- **Settings declared on the agent apply on the Apps `responses_agent` launcher.** `finalize_agent` now merges the agent's own settings, so `guardrails=`, `service_policies=`, `bindings=` and `vector_search_index=` on the agent in `agent.py` take effect in scaffolded `agent_server/start_server.py` apps; before, only the TOML's applied there.
- **Databricks Apps auth gaps (#965–#973).** `ai-functions` is a known OBO scope; Lakebase and app resources derive `postgres` / `apps`. Doctor and deploy read workspace `allowedAppsUserApiScopes`. Host-bound resource misses say the OBO token cannot leave the app workspace. Scope-denial re-authorize hints cover SQL, Genie, and model-serving. Doctor prints the dedicated app SP application id, warns when the App ACL is all CAN MANAGE, and warns that M2M federation without a client secret is unsupported. `apps_inbound_oauth_headers` is the inbound U2M/M2M path; PAT is rejected.
- **Apx settings on the agent (sub-project 2).** `LlmAgent` takes `model`, `target`, `identity`, `recovery`, `gateway`, and `service_policies`. Native deploy, doctor `--durable`, and the packaged launcher synthesize `AgentConfig` from that object when `[tool.apx.agent]` is absent, so a Python-only project stays on the native durable path.
- **agent.toml checks run without `[tool.apx.agent]` (#954).** Deploy preflight, doctor, and the native launcher read Python `memory=` / `platform_tools()` when there is no `AgentConfig`. A mismatched authored `agent.toml` still fails deploy before staging.
- **A2A Apps peers keep the request-user token (#903).** A Databricks Apps
  peer (`apps/<name>`) with a request-user token no longer takes the Apps SDK
  transport, whose auth hook signs the call as the calling app's service
  principal. The call goes over direct HTTP with `X-Forwarded-Access-Token`
  and `Authorization: Bearer`. Supervisor long-task continuation still uses
  the SDK, because the HTTP path cannot resume a paused task.
- App Space deploys create a missing declared managed session store and grant
  the app WRITE. Composite agents no longer require a session in preflight or
  the manifest (#905, #910, #912, #916).
- Every Apps resource kind emits the required resource-level `name` (#813, #923).
- The App Space scope check names the tool and the admin (#815, #918).
- Native runtime stores are cleaned up before App teardown (#871). Deploy dry
  runs report model validation errors (#875). Gateway status is named when
  `/readyz` is not JSON (#878).

### Docs

- **Databricks Apps is the one deploy target in the docs.** `docs/deploy/apps-vs-model-serving.md` is removed; deploy guides, the get-started pages, example READMEs and the `samples-*` docstrings describe Apps only; code samples that used the removed `log_agent` / `cost_for_agent` APIs are gone; `docs/reference/cost-tracking.md` covers `usd_for_token_usage`; `docs/get-started/migration.md` has a "Model Serving was removed" note. Guard tests keep hosting instructions and the removed API names out of user docs.
- **Messages and docs name each setting's new home.** CLI help, error messages and the user docs stop telling you to write `[tool.apx.agent]`: runtime settings are keyword arguments on the agent in `agent.py`, deploy and registration keys go in `[tool.apx.deploy]`, `profile`/`experiment` in `[tool.apx]`, graphs and templates in YAML specs. `docs/reference/pyproject-toml.md` lists every home and points existing projects at `apx-agent agents migrate-config`. The `memory_store`/`example_store`/`summarize_fn` CLI defaults are still read from the old table for now.
- How a durable agent operates, App Space vs serverless runtime vs horizontal
  scaling, where managed stores live, and the native execution boundary
  (#880–#897).

### Removed

- **Vendored AgentKit chat.** `_ui_agentkit_chat.py` (`mount_agentkit_chat` and its `/_apx/api/demo/*` routes) and the `_static/agentkit_chat` assets are removed. Durable hosts have served apx's own chat since #1011, and nothing mounted this router.
- **Model Serving hosting API.** With the deploy target gone (#1003), its library code is removed: `log_agent`, `mlflow_resources_for`, `hot_swap_model`, `HotSwapResult`, `get_active_override`, `APX_MODEL_OVERRIDE_ENV`, `deploy_canary`, `promote_canary`, `rollback_canary`, `analyze_canary`, `get_canary_config`, `CanaryConfig`, `CanaryReport`, `VersionMetrics`, `cost_for_endpoint`, `cost_for_agent` and `CostBreakdown` are no longer exported. `AgentConfig.host` accepts only `"apps"`. The Apps hot-swap and canary helpers and the `APX_AGENT_MODEL_OVERRIDE` runtime override are unchanged.
- **Model Serving deploy target.** apx-agent deploys agents to Databricks Apps only. `--target model-serving` on `agents deploy`, `agents scaffold`, `agents hot-swap` and the `canary` commands now fails with a message naming `--target apps`, and `hot-swap` / `canary` default to Apps. Removed: `agents cost`, the `endpoints` group, `agents logs --endpoint/--served-model/--build`, `agents delete --endpoint` (delete no longer tears down a serving endpoint from the `apx.agent.model` tag), and the serving-only `agents deploy` options `--model`, `--name`, `--experiment`, `--no-deploy`, `--publish-tools/--no-publish-tools`, `--set-uc-tags/--no-set-uc-tags`, `--agent-name`, `--capture-env-vars`, `--allow-env-var`, `--scale-to-zero/--no-scale-to-zero`, `--workload-size`, `--env-suffix`, `--version` and `--hot-swap`; `agents hot-swap --endpoint/--no-wait`; and the canary `--endpoint`, `--model`, `--version`, `--workload-size` and `--no-scale-to-zero` options. The interactive `agents scaffold` wizard no longer asks where the agent runs. LLM and embedding endpoints the agent calls are unaffected.
- **`[tool.apx.agent]` is an error.** A `[tool.apx.agent]` table in `pyproject.toml` or `.apx.local` now fails, at load, at boot and in every CLI command, with a message naming `apx-agent agents migrate-config`, which still migrates it: runtime settings move onto the agent in `agent.py`, deploy and registration keys to `[tool.apx.deploy]`, `profile`/`experiment` and the `memory_store`/`example_store`/`summarize_fn` CLI defaults to `[tool.apx]`. A pyproject `template = {...}` no longer builds an agent (a YAML spec's `template:` still generates `agent.py`), and `module =` is gone: the agent is `agent` in `agent.py`. A legacy `.apx.local` `[tool.apx.agent]` keeps its `profile`/`experiment`/store keys (moved to `[tool.apx]`); its other keys, such as a per-developer `model` override, are no longer read there, and `migrate-config` names what it dropped (pass `--model` instead).
- The old Discover list/wire UI and its routes: `/_apx/workspace-agents`,
  `/_apx/workspace-functions`, `/_apx/workspace-apis`, and
  `/_apx/discover/{tables,sample,targets,wire-agent,unwire-agent,wire-tool,unwire-tool}`.

## [0.7.1] — 2026-10-01

Headline: per-hop user OBO as the A2A trust boundary, typed sequential
chains, model comparison in evaluation, and declared UC ABAC governance.

### Added

- **Typed sequential chains.** Agent output is validated before a sequential
  handoff. Structured payloads survive remote steps, and failure escalation
  is opt-in (#843, #844, #846).
- **Evaluation.** Evaluate typed chains with recorded tool results, compare
  quality, latency and cost across models, and a simpler customer evaluation
  path (#848, #849, #851).
- **Declared UC ABAC via `[tool.apx.agent.data]`.** Default `apx.agent.*` tags
  go on auto-created agent tables, with UC-legal tag keys.
- **Dev UI.** The hub folds into the `/_apx` dev UI under one caller-OBO auth
  model (#825). The dev UI and Agent Hub are reskinned to Du Bois.
- **Tracing.** Root spans carry `mlflow.trace.session` for per-session grouping.
  Harness and version stamps are folded into `safe_span`.
- **Ontos governance adapter** under `adapters/ontos` (#811, #812).

### Changed

- Per-hop user OBO is the documented and asserted A2A trust boundary (#814,
  #829).
- CI runs the suite on Python 3.13 and drops the 3.11 leg (#828).

### Fixed

- Apps deploy-state write failures are reported instead of swallowed (#823,
  #824). Canary reports unmatched app-name traces as unknown (#822).
- Remote HTTP fallback is kept for SDK setup errors (#845). Step deadlines
  work on Python 3.10 (#847).
- Scaffold no longer emits the unsupported `experiment` app resource, and
  emits a valid `serving_endpoint` bundle shape.

### Docs

- Day-2 upgrades, versioning and rollback (#820). Agent governance for Unity
  Catalog data architectures (#819). Agent mesh design.

## [0.7.0] — 2026-09-23

Headline: compiled Apps authorization and per-tool identity, declarative A2A
agent graphs, session budgets, horizontal-scaling readiness, and a much
richer evaluation loop in the dev UI.

### Added

- **Apps authorization compiler.** Infers each tool's execution identity (user
  OBO vs App service principal) and compiles an identity-partitioned
  `AuthorizationPlan` checked at deploy (#712).
- **Tool-scoped auth.** Per-tool identity and a UC/secret permission ceiling,
  enforced at compile time and runtime (#758).
- **Declarative A2A agent graphs + control-result protocol.** Declared leaves
  bind to remote Apps over A2A. Remote `LoopAgent` bodies and `HandoffAgent`
  peers route control the same way the in-process path does (#777).
- **`session_budget`.** A cumulative per-session token cap on served paths
  (#780).
- **Horizontal-scaling readiness.** A guardrail refuses scaled deploys that
  use in-memory sessions. `[tool.apx.agent.deploy]` declares scaling, and
  `compute_min_instances` / `compute_max_instances` are emitted into
  `databricks.yml`. `APX_DECLARED_INSTANCES` is kept for the runtime guard's
  read-back. These fields need a Databricks CLI/bundle schema new enough to
  accept them (#779, #804).
- **Distributed tracing across A2A hops.** `inject_tracing_headers` (client)
  and `continue_trace_from_headers` (server) carry MLflow tracing context
  across inter-agent HTTP calls. A supervisor and its remote specialists then
  share one trace, with the specialists' spans nested in the caller's trace.
  OpenTelemetry `traceparent` alone does not do this with MLflow 3.x. Both
  helpers do nothing when MLflow is absent (#754).
- **Declared external-model endpoints** (`model = "bedrock:…"`) (#773, #774).
- **Runtime.** A deferred `tool_search` router on the compiled path (#789),
  and context isolation for `ParallelAgent` (#782).
- **`document_extract` tool factory.** Compiles parse → extract (#796).
- **Governance.** `dqx_quality_score` on decision spans (#807), and an opt-in
  live proof for the runtime quality gate (#809). The ABAC contract covers
  remote hops (#755).
- **Observability.** A harness-version trace attribute and `apx-agent status`
  (#766).
- **Tool inspector at `/_apx/tools`.** `/_apx/tools` is a working inspector
  again, not a 302 to Edit. It shows live source from `inspect.getsourcefile`,
  saves in place, and runs tools via `/_apx/replay/tool`. It is also a nav tab,
  the Chat shell's Tools tab, and an Edit-page Schemas/Tools sub-tab. Tools,
  Chat and Trace share one table renderer. New routes: `GET /_apx/tools/list`,
  `GET /_apx/tools/file`, `POST /_apx/tools/save` (#806).
- **Dev UI evaluation loop.** Thumbs feedback with rationale on traces, judge
  alignment on the Eval page and in the Chat shell, and MemAlign run history.
  Also a side-by-side trace diff, per-trace token cost, per-tool fail rate, a
  p50/p95 latency sparkline, auto-eval of chat responses, and an "Improve
  instructions" (GEPA) button (#713–#753, #765, #790–#794).
- **Examples.** PE55 Brickfood support agent, and a SequentialAgent 10-K demo
  (#797–#799).

### Changed

- **`executor="claude-sdk"` renamed to `executor="openai-compat"`** (#833).
  It never was Anthropic's Agent SDK — it is an OpenAI-compatible tool loop on
  Databricks Model Serving. `ClaudeSDKExecutor` is now `OpenAICompatExecutor`.
  The old value and class name still work; the value emits a `FutureWarning`.

- **Breaking: the watchdog governance surface is now `governance`.** Runtime
  names dropped the companion repo: `_watchdog.py` → `_governance.py`,
  `WatchdogClient` / `WatchdogGuard` / `WatchdogDecision` → `Governance*`,
  `make_watchdog_transport` → `make_governance_transport`, CLI group
  `apx-agent watchdog` → `apx-agent governance`, env vars `APX_WATCHDOG_*` →
  `APX_GOVERNANCE_*`. Trace/audit attributes `apx.watchdog.*` became
  `apx.governance.*`, and the trace-export columns `watchdog_action` /
  `watchdog_policy_id` became `governance_action` / `governance_policy_id`.
  Migrate existing dashboards and `WHERE watchdog_action IN (...)` queries.
  The external companion repo is now
  [stuagano/databricks-agent-governance-monitoring](https://github.com/stuagano/databricks-agent-governance-monitoring)
  (#803, #805).
- New scaffolded agents default to the AppKit host (#710).
- PR CI runs only the runtime core plus tests mapped to changed paths (#783).

### Fixed

- Eval scores the final assistant message (#801). Labeling reports traces that
  `get_trace` dropped instead of skipping them silently (#764).
- `ScopeGuard` refreshes after late wiring (#784). GEPA candidates no longer
  have `$` mangled (#785).
- Agent queries in the CLI are secured and rendered (#775). Trace feedback
  diagnostics are safe to expose (#776). Genie gives a clear error on an empty
  `space_id` (#739).

## [0.6.0] — 2026-08-31

Headline: Apps deploy through the AppKit host by default, trace-linked
feedback, and UC-backed trace observability as the Apps default.

### Added

- **AppKit host for Apps deployments** (internal). It is the default, with
  governance adapter, tool bridge, dev toolbar and APX limits projected into
  agent options. `APX_APPS_HOST=python` remains as a fallback (#688, #689,
  #691, #692).
- **Trace-linked feedback.** An MLflow feedback helper, CLI commands and a
  per-app API, with idempotency metadata, plus a feedback adapter example
  (#697–#702).
- **Runtime tool mutation** (#686).
- **UC-backed trace observability as the Apps default.** Experiments bind to
  UC traces, and the declared trace warehouse drives grants (#684).
- AppKit PLG discovery example app (#693).

### Fixed

- Unity Catalog function signatures are baked at build time (#695). Empty
  Claude tool arguments are normalized (#694). The per-app runtime agent name is
  honored (#703).
- PyPI proxy support is safe for the public repo (#708).

### Docs

- Judge calibration, sampled production scoring, trace-linked feedback, and a
  human issue triage loop (#700, #704–#706).

## [0.5.0] — 2026-08-26

Headline: service policies, YAML-compiled agent projects, Agent Bricks OBO
interop, and a discovery workflow.

### Added

- **Service Policies.** Declarative built-in, LLM-as-a-judge and SQL policy
  attachments. Includes local enforce/dry-run evaluation, deterministic rank
  ordering, MCP-only ASK handling, audit metadata and YAML/project generation.
  The CLI has plan/apply/verify boundaries. Native apply/verify stay explicit
  plan-only operations until a verified Databricks attachment API exists
  (#680).
- **Agent projects from YAML specs.** Graph specs for agents and the root
  compile to `agent.py`, and the generated projects are retained (#663, #664,
  #666).
- **Agent Bricks OBO interop.** Knowledge Assistant and Genie subagents, with
  Responses-API Knowledge Assistants declared as config tools (#667, #669).
- **Discovery.** A generic tech-to-business PoV discovery workflow (#675).
- **Dev UI.** An OKF Knowledge tab, a reusable semantic overlay for topology,
  runnable example workflows, and agent flow graph tooling (#679, #681, #683).
  The compact trace shows sub-agents (#671).
- OKF bundles for the bakehouse and HubSpot DataAgent examples.

### Fixed

- OBO identity is kept across the A2A fallback (#682).
- Served responses take visible text from thinking-model content, not raw JSON.
  Contextvars propagate into the stream worker thread.
- Trace views show only real sub-agents and hide per-token events (#672, #673).
- Deploy strips every Databricks PyPI-proxy variant from `uv.lock` (#668).

## [0.4.8] — 2026-08-10

Headline: safer multi-agent discovery and identity handling, more reliable
scaffolding and chat responses, and clearer state-sharing and grounding docs.

### Fixed

- **Multi-agent security and routing.** Apps discovery now requires caller
  identity, rejects unsafe peer URLs and binding names, fails closed when
  gateway identity is unavailable, and binds A2A task state to the OBO
  principal (#610–#614, #617, #628–#631, #636).
- **Composition and guardrails.** Handoff descriptions, routing descriptions,
  guardrail config propagation, and explicit `max_iterations=0` behavior now
  compile consistently (#616, #624, #632–#635).
- **Scaffold and chat reliability.** Scaffold catalog/schema selection can be
  entered manually when the picker is insufficient, and the Hub extracts
  assistant text instead of rendering raw response payloads (#657, #660).

### Added

- **Dev UI and topology workflows.** Workspace discovery, topology wire/chat,
  OKF pack generation, and sample DataAgent fleet support (#594–#595).
- **Evaluation and diagnostics.** CLEARS-aligned scorers and an AI Gateway
  guardrail warning in `apx-agent doctor` (#596).

### Docs / examples

- Documented grounding asset lifecycle, `Dependencies.State` and
  `output_key` state sharing, and the identity boundaries for remote agents.
- Hardened the example agents and added ADK-pattern skills and audit notes
  (#597–#608).

## [0.4.7] — 2026-08-04

Headline: workspace discovery + topology wire/chat in the Apps Dev UI, remote
long-task continuation, CLEARS-aligned eval scorers, and an ADK-pattern pass
across the example agents (safety posture, tool design, SQL identifiers).

### Added

- **Dev UI workspace discovery (#594).** Discover workspace agents, tools, and
  APIs from Apps; new discover surfaces + models for browsing live inventory.
- **Topology wire/chat + OKF generate-pack (#595).** Wire/chat flows in the
  topology UI, OKF pack generation, and samples DataAgent fleet support.
- **Remote long-task continuation (#604).** Remote agents can continue across
  long-running turns instead of timing out mid-task.
- **CLEARS-aligned eval scorers (#596).** Safety default + `clears_scorers()`
  helper for CLEARS-style evaluation.
- **Doctor AI Gateway guardrail warning.** `apx-agent doctor` warns when an
  Apps-target model endpoint lacks AI Gateway guardrails.
- **ADK-pattern agent skills (#597).** Three skills covering multi-agent
  composition, tool design, and safety/callbacks.

### Fixed

- **ADK example audit (#598–#608).** SQL identifier validation before unquoted
  interpolation (#599); `customer_triage` `HandoffAgent` → `RouterAgent`
  (#600); tool-shape cleanups + `attach_resources` (#601); per-request memory
  principals, slack OAuth nonce TTL, apx-builder codegen validation +
  `PolicyGate` ASK on scaffold/deploy (#602).
- **uv.lock heal.** Idempotent lock regenerate + frozen session-hook path so
  pypi-proxy churn doesn't poison the tree.

### Docs / chore

- README leads with `LlmAgent` as the product hero (#607).
- ADK audit report (`docs/adk-audit-2026-08-03.md`); ctk-verify agent + loop
  commands for claim-vs-reality checks.

## [0.4.6] — 2026-07-28

- Apps scaffold CI, pin checks, deploy state, destroy/status (#593).

## [0.4.5] — 2026-07-28

Large mid-cycle drop after 0.4.4: OKF↔UC comment sync / enrich / drift-PR CLI,
OBO scope derivation at deploy time, ToolError containment in the runtime and
metadata factories, declarative `vector_search_index` wiring, SQL helper
consolidation onto databricks-tools-core, and the zero-ops-diagnostics +
customer_triage_fleet examples. See the
[v0.4.5 GitHub release](https://github.com/stuagano/apx-agent/releases/tag/v0.4.5)
for the full PR list.

## [0.4.4] — 2026-07-19

Headline: natural-language agent authoring (`apx-agent generate`), a
multi-environment deploy story, and consolidation of the persistent stores
onto Lakebase. Plus a broad CLI-correctness pass — `--format json` /
`--json` across more commands, honest exit codes, corrected command hints,
and swallowed-exception fixes — and the example-apps and scaffold fixes.

**BREAKING:** the Delta-backed memory / conversation / example stores are
removed (#332). `memory="persistent"` now maps to Lakebase; projects that
relied on the Delta backend must move to Lakebase (or `managed`).

### Added

- **`apx-agent generate` (#516).** Natural-language agent authoring — describe
  an agent and get a scaffolded project, with scaffold output standardized
  across templates and the coworker gallery.
- **Multi-environment deploy (#510).** Per-env UC catalog/schema with a
  staging DAB target, so one project deploys cleanly across environments.
- **`apx-agent onboard` (#318).** Guided non-profit onboarding interview.
- **`apx-agent agents redeploy` (#538).** Redeploy from the remembered local
  checkout.
- **hubspot-complaints-agent example (#513).** Summarizes HubSpot complaints
  by month.
- **Wider machine-readable output.** `--format json` for `agents apps` (#547)
  and `fleet tag/backfill/repoint/redeploy` (#544); `--json` for `agents
  delete` (#546); `--json-output` for `uc publish` (#545).

### Changed

- **Persistent stores consolidated on Lakebase (#332, #512).** Delta memory /
  conversation / example stores deleted; `persistent` remaps to Lakebase.
- **Backlog moved back to GitHub issues (#518).** `docs/BACKLOG.md` removed.
- `uc publish` now fails with a non-zero exit code on a registry-write
  failure (#545).
- `run_sql` polls to real completion instead of treating a still-running
  statement as a failure (#537).

### Fixed

- **Scaffold / deploy correctness.** Scaffold builds one `WorkspaceClient`
  across branches (#554/#522); honors an explicit non-TTY `--target`, mounts
  `/readyz`, makes tools optional (#459); aligns the guardrail default and
  standardizes `uc --profile` position (#534); clarifies
  refresh-schema/migrate-to-okf/pull-comments scope (#535).
- **`deploy` no longer destroys `databricks.yml` comments** with
  `--env`/`--secret-env`/`--auto-update-yml` (#536); reuses its own
  `_json_cli_errors` helper (#548); drops a duplicate
  framework-source-injection block (#541).
- **Example Apps deploys resolve cleanly** for memory_demo / customer_triage /
  data-* (#555).
- Swallowed exceptions surfaced in `_ws_list_*` / `_make_ws_for_scaffold`
  (#542); `--coworker NAME` gallery lookup deduped and a stray f-string fixed
  (#540).
- Corrected stale pre-migration command hints and self-references —
  run/deploy/scaffold (#550), agents stop/apps/deploy (#543), moved-command
  references (#551).
- `agents describe` no longer requires resolved `$CATALOG`/`$SCHEMA` (#515).
- `drop_orphaned_tool_outputs` also drops orphaned tool calls (#519).
- Managed memory `get()` distinguishes not-found from real infra errors
  (#506); approval decisions stamped on the served resume path (#469/#509).
- `uc publish`/`topology` leaf-level `--profile` forwarding pinned by tests
  (#553/#529).

### Docs / chore

- README by-hand-vs-declared comparison and positioning (#552).
- `make check` auto-sanitizes uv.lock pypi-proxy poisoning (#514); dropped a
  redundant mcp-server sync-tool async patch (#507).

## [0.4.3] — 2026-07-05

A large release. The headline themes: durable mid-turn human approvals and
short-term memory, a fully-managed memory backend, the OKF grounding
substrate maturing (golden queries, glossary), a much deeper CLI (shell,
self-discovery, deploy hardening), cross-agent (A2A) reliability, and two
focused audits — governance/security and memory/conversation-store
correctness — that closed 22 confirmed issues.

**BREAKING:** conversation and checkpoint keys are now namespaced by the
caller's OBO principal, closing a cross-user session-collision hole on
shared-table Apps. Existing in-flight conversations/checkpoints keyed by a
raw `session_id` are unreachable after upgrading — a one-time reset of
in-progress multi-turn sessions.

### Added

- **Durable mid-turn human approval + short-term memory (#329).** A
  LangGraph checkpointer (Lakebase-backed for durability) is wired into the
  served path — ChatAgent, ResponsesAgent, and A2A all surface an
  `approval_required` pause and resume it, and a pending approval survives a
  process restart or lands on another replica. Short-term memory is on by
  default for served `LlmAgent`s.
- **Managed Agent Memory backend (#322).** `memory="managed"` wires
  Databricks' fully-managed memory store end-to-end (add/get/update/delete/
  list/recall), verified against a live store.
- **OKF grounding matures.** Golden queries parse from the Examples section
  and render as labelled Q→SQL few-shot pairs; a `verified_query` tool runs
  them by question match; a glossary/synonyms layer parses from the dataset
  doc and reaches the prompt.
- **CLI: shell + self-discovery.** `apx-agent shell` is an interactive REPL
  (bare `apx-agent` drops into it in a terminal); `describe`/`status` gain
  `--json` and interactive picklists for deployed apps; `agents register`
  backfills a single-agent UC manifest; `agents delete --purge` cascades
  experiments, canary apps, and bundle files.
- **Deploy hardening.** Git/lock provenance is stamped on every deploy and
  checked for drift by `doctor`; `--dry-run`, `--env`/`--secret-env`,
  `--timeout`/`--readyz-retries`; model-serving deploy gates on endpoint
  READY + a smoke invocation; `agents status` reports post-deploy health and
  provenance in one command.
- **Dev-UI un-hidden.** Setup-discovery, trace/approval, and codegen routes
  are typed and validated instead of hidden JSON blobs; field-description
  curation gets an LLM-suggestion panel.
- **A2A / multi-agent.** Trace correlation (traceparent + caller identity)
  crosses the agent boundary; Apps-hosted agents register as app-type
  supervisor tools; sub-agent reachability surfaces in `doctor`, `agents
  status`, and `/readyz`; remote tool schemas propagate from the discovery
  card instead of collapsing to `{message}`.

### Fixed — governance & security audit (#463–481)

- The raw `/tools/<name>` + MCP path no longer silently falls back to the app
  service principal on a missing OBO token (confused deputy) — it now fails
  closed like the compiled serving path, and drops the App's own hostname
  from the OBO client instead of hanging.
- Agent/tool registry writes now require ownership — closes a spoofing hole
  where any writer could repoint or unregister another user's published
  agent.
- `executor="claude-sdk"` no longer bypasses configured approval, watchdog,
  and rate-limit guards; it now falls back to the governed LangGraph path
  when any are configured.
- A2A no longer launders privilege when a request carries a `user_token` but
  no `user_id` (a normal Model Serving shape) — the sub-agent hop now
  forwards the token it should.
- `forget` no longer deletes another principal's memory by id.
- Dev-UI per-principal reads (approvals, conversations, memories, traces)
  now require the operator token on a deployed App, same as writes.
- Approval decisions record who decided and when; traces record a
  `user_hash` so an action is attributable to a user, not just "a token was
  present."

### Fixed — memory & conversation-store audit (#482–493)

- A composite agent (`SequentialAgent`/`LoopAgent`/...) with a Lakebase
  session no longer crashes every turn with a 500.
- `InMemoryMemoryStore`/`InMemoryExampleStore` are now thread-safe — a
  concurrent write no longer crashes an in-flight `list`/`recall` scan.
- Chat streaming no longer double-writes the user prompt on an approval
  resume (a gap in the earlier #375 fix).
- Lakebase `update()` no longer resurrects a concurrently-deleted memory;
  `get`/`delete` now propagate real infra errors instead of reporting a
  false "not found."
- The managed memory store's `list`/`recall` now page through the full
  result set instead of silently truncating at one REST page.
- Conversation history replay now reads the most recent turns, not the
  oldest 10k — a long conversation no longer freezes on ancient history or
  bricks on a boundary-split tool call/result pair.
- A transient history-load failure no longer drops the whole turn from the
  conversation.
- `/readyz` now reports a degraded durable checkpointer instead of silently
  running in-process memory.
- An assistant turn's prose is preserved alongside its tool calls on the
  chat path (it used to be dropped from the stored transcript).

### Fixed — everything else (selected)

- SQL string-literal escaping consolidated onto one canonical, correctly
  backslash-escaping implementation (closed an injection path).
- Watchdog governance fails **closed** by default when the gate is
  unreachable.
- Lakebase conversation appends are serialized (no more duplicate
  positions); sibling Lakebase engines and the checkpointer pool are
  disposed on shutdown; ILIKE search escapes wildcard metacharacters.
- A2A resume errors stay inside the JSON-RPC contract instead of surfacing
  as a raw HTTP 500.
- `uv.lock` proxy-URL sanitization restores state on a failed deploy instead
  of leaving it mutated.
- `/invocations` accepts both ChatAgent message shapes; the remote client
  parses both reply shapes.

## [0.4.2] — 2026-06-23

`agents list` sees Databricks Apps; root chat matches the dev UI.

### Added

- **`agents list` discovers Apps-deployed agents.** It used to show only
  UC-registered models, so agents deployed to the Apps target without UC
  registration were invisible. It now also probes each Databricks App's
  `/.well-known/agent.json` (A2A card) using the SDK's own credentials, and
  merges the results into one table with a **SERVING** column
  (`model-serving` / `apps`). An apps-deploy that also has a UC manifest is
  deduped into one row carrying both the UC name and the live URL.
- **`agents list --apps-only`** — skip the UC scan and show just the
  Apps-deployed agents.

### Changed

- The root chat at `/` now uses the apx-agent dev-UI dark palette (same
  background, panels, and accent) for a consistent look between the end-user
  chat and the dev console.

## [0.4.1] — 2026-06-23

End-user chat at the agent's root URL.

### Added

- **Chat UI at `/`.** A deployed agent now serves a self-contained end-user
  chat at its root URL, separate from the developer console under `/_apx/*`
  (which stays off in Apps). The page talks to the live `/responses` contract,
  inlines its markdown renderer (no CDN, private-link-safe), and titles itself
  from the served agent's `name` + `description`.

### Fixed

- The root chat targets `/responses` (the ResponsesAgent `{input}`→`{output}`
  contract served identically on every path), not `/invocations` — which is
  ChatAgent `{messages}` under `create_app` but ResponsesAgent under Apps, so it
  400'd on real Apps deploys.
- `hello-world` and `payroll-coworker` shipped a stale `start_server.py` that
  imported the renamed `resolve_session_store` — crashing on startup when
  deployed from `main`. Renamed to `resolve_conversation_store`.

## [0.4.0] — 2026-06-23

A large release. The headline themes: one canonical Python definition per
agent, governance that's actually enforced on the served path, keyed shared
state between sub-agents, the OKF grounding substrate, and a judge-alignment
labeling loop.

### Added

- **One Python definition per agent.** `apx-agent deploy` on a YAML spec now
  codegens `agent.py`, and the Edit page renders that same definition — the
  Python file is the single source of truth, no hidden divergence between
  declared and served behavior.
- **Governance enforced on the served path (G1/G2).** Guardrails and agent
  callbacks now run on the served request, not just locally. The Apps runtime
  fails closed when OBO identity is missing, and warns when a request would
  fall open to the app service principal or when guardrails/callbacks can't be
  enforced.
- **Keyed shared state (G3).** `output_key` + `{key}` templating pass values
  between sub-agents; `Dependencies.State` exposes tool-level keyed state; and
  state persists across a session (session-scoped persistence, optional durable
  Lakebase session store enabled by default in new scaffolds).
- **OKF grounding substrate.** Open-format `.apx/okf/` bundle is the grounding
  source of truth (schema.json becomes a derived cache): enrichment reaches the
  prompt, bundle lifecycle (scaffold / refresh / cache hook), a `knowledge=`
  envelope declaration, and read-only `pull-comments` (UC → OKF). UC writes go
  through a governed `uc_comment_writer` tool (grants + OBO + audit), never a
  raw CLI `--apply`.
- **Judge-alignment labeling.** `apx-agent label` runs an MLflow
  judge-alignment loop (start/align), works end-to-end on Databricks, and is
  usable against Apps-deployed agents.
- **Fleet operations.** `apx-agent fleet` runs workspace-scoped bulk operations
  (list / tag / backfill / redeploy) across many agents from a shared selector.
- **Onboarding & CLI.** `describe` reads a YAML spec (closes the
  scaffold→describe loop); `status` + run-from-spec; `doctor` resolves an
  ambiguous Databricks profile interactively; scaffold guides Lakebase session
  setup.
- **Pre-grounded DataAgent.** Deploy/run bakes `.apx/schema.json` so a DataAgent
  knows its tables and columns without a `SHOW TABLES` round-trip.

### Fixed

- Deploy no longer breaks on the hatch-vcs dynamic version (`--target apps`).
- Compiled `SequentialAgent` inserts a continuation user turn between steps;
  `LoopAgent` forwards its timeout.
- Proxy package-download URLs are sanitized out of `uv.lock` (not just the
  index) on deploy, keeping releases on public PyPI.
- Five confirmed correctness bugs from the ADK gap audit.
- Trace reads migrated off the deprecated `mlflow.search_traces` arguments
  (`experiment_names` / `experiment_ids`) for MLflow 3.x.
- MCP and dev-UI mount failures surface via `/readyz` instead of being
  swallowed; MCP setup import failures are distinguished.
- Dev UI: eval and read-only GET routes are typed, validated, and un-hidden.

### Changed

- Pyright type-debt registry paid down module-by-module (cli, catalog,
  topology, and others) — the exclude list masked real bugs; several were fixed
  in the process.
- CI runs tests in parallel (`pytest-xdist -n auto`), cancels superseded PR
  runs, caches uv deps, and lets docs-only PRs satisfy required checks.
- Shared SQL/memory helpers deduplicated (`_sql.sql_str_literal`,
  `_sql.sql_escape`); voynich examples removed.

[0.4.3]: https://github.com/stuagano/apx-agent/releases/tag/v0.4.3
[0.4.2]: https://github.com/stuagano/apx-agent/releases/tag/v0.4.2
[0.4.1]: https://github.com/stuagano/apx-agent/releases/tag/v0.4.1
[0.4.0]: https://github.com/stuagano/apx-agent/releases/tag/v0.4.0
