"""Tests for _resources.py — auto-derived MLflow resource declarations.

Covers:

  1. Platform tool factories attach ``_apx_resources`` correctly:
       * genie_tool       → ResourceSpec("genie_space", <space_id>)
       * uc_function_tool → ResourceSpec("uc_function", <function_name>)
  2. ResourceSpec rejects unknown kinds and empty identifiers.
  3. attach_resources / get_resources round-trip on a plain function.
  4. collect_resource_specs walks the agent tree:
       * LlmAgent direct tools
       * SequentialAgent / ParallelAgent / LoopAgent / RouterAgent / HandoffAgent
       * The chat model is not emitted as a serving_endpoint when ``model=...`` is given
       * Sub-agent URLs become serving_endpoint specs
       * Apps URLs are skipped (no MLflow resource for them)
       * Duplicates are deduped, order preserved
"""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from apx_agent import (
    Agent,
    LoopAgent,
    ParallelAgent,
    ResourceSpec,
    SequentialAgent,
    attach_resources,
    catalog_tool,
    collect_resource_specs,
    genie_tool,
    lineage_tool,
    schema_tool,
    uc_function_tool,
)
from apx_agent._resources import (
    _bounded_name,
    _resource_digest,
    _resource_slug,
    _slugify,
    _sub_agent_to_endpoint,
    get_resources,
)


# ---------------------------------------------------------------------------
# ResourceSpec validation
# ---------------------------------------------------------------------------


def test_resource_spec_rejects_unknown_kind() -> None:
    with pytest.raises(ValueError, match="Unknown resource kind"):
        ResourceSpec(kind="not_a_real_kind", identifier="x")


def test_resource_spec_rejects_empty_identifier() -> None:
    with pytest.raises(ValueError, match="non-empty identifier"):
        ResourceSpec(kind="uc_function", identifier="")


def test_resource_spec_is_hashable_for_dedup() -> None:
    a = ResourceSpec("uc_function", "main.tools.f")
    b = ResourceSpec("uc_function", "main.tools.f")
    assert a == b
    assert hash(a) == hash(b)


# ---------------------------------------------------------------------------
# Tool factory annotations
# ---------------------------------------------------------------------------


def test_genie_tool_declares_genie_space_resource() -> None:
    tool = genie_tool("space-abc-123")
    specs = get_resources(tool)
    assert specs == [ResourceSpec("genie_space", "space-abc-123")]


def test_uc_function_tool_declares_uc_function_resource() -> None:
    tool = uc_function_tool("main.tools.classify_intent")
    specs = get_resources(tool)
    assert specs == [ResourceSpec("uc_function", "main.tools.classify_intent")]


def test_metadata_tools_declare_no_resources() -> None:
    # lineage/schema/catalog use UC REST APIs gated by user grants only —
    # nothing to declare as a logged resource.
    assert get_resources(lineage_tool()) == []
    assert get_resources(schema_tool()) == []
    assert get_resources(catalog_tool("main", "sales")) == []


def test_attach_resources_round_trip_on_plain_fn() -> None:
    def my_tool(question: str) -> str:
        return question

    attach_resources(my_tool, [ResourceSpec("uc_table", "main.sales.orders")])
    assert get_resources(my_tool) == [ResourceSpec("uc_table", "main.sales.orders")]


def test_attach_resources_appends_rather_than_replaces() -> None:
    def my_tool(question: str) -> str:
        return question

    attach_resources(my_tool, [ResourceSpec("uc_table", "main.sales.orders")])
    attach_resources(my_tool, [ResourceSpec("uc_function", "main.tools.f")])
    assert get_resources(my_tool) == [
        ResourceSpec("uc_table", "main.sales.orders"),
        ResourceSpec("uc_function", "main.tools.f"),
    ]


# ---------------------------------------------------------------------------
# sub_agent URL → endpoint translation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected_name",
    [
        ("endpoints/data-triage", "data-triage"),
        ("serving-endpoints/data-triage", "data-triage"),
        ("data-triage", "data-triage"),
        ("https://workspace.cloud.databricks.com/serving-endpoints/data-triage/invocations", "data-triage"),
        ("https://workspace.cloud.databricks.com/serving-endpoints/data-triage", "data-triage"),
    ],
)
def test_sub_agent_to_endpoint_translates_serving_forms(raw: str, expected_name: str) -> None:
    spec = _sub_agent_to_endpoint(raw)
    assert spec is not None
    assert spec.kind == "serving_endpoint"
    assert spec.identifier == expected_name


@pytest.mark.parametrize(
    "raw",
    [
        "https://data-triage-1234567890.cloud.databricksapps.com",
        "https://data-triage.workspace.databricksapps.com",
    ],
)
def test_sub_agent_to_endpoint_skips_apps_urls(raw: str) -> None:
    # Apps URLs are not MLflow resources — declared via app-to-app CAN_USE
    # permissions instead, so they should return None here.
    assert _sub_agent_to_endpoint(raw) is None


def test_sub_agent_to_endpoint_expands_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_AGENT_URL", "endpoints/some-agent")
    spec = _sub_agent_to_endpoint("$SOME_AGENT_URL")
    assert spec == ResourceSpec("serving_endpoint", "some-agent")


def test_sub_agent_to_endpoint_returns_none_for_unset_env_var(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEFINITELY_UNSET_VAR_XYZ", raising=False)
    assert _sub_agent_to_endpoint("$DEFINITELY_UNSET_VAR_XYZ") is None


# ---------------------------------------------------------------------------
# Agent tree walking
# ---------------------------------------------------------------------------


def _plain_tool(question: str) -> str:
    """A plain tool with no resources."""
    return question


def test_collect_does_not_emit_chat_model_as_serving_endpoint() -> None:
    """The chat model is UC AI Gateway, not a serving_endpoint grant."""
    agent = Agent(tools=[_plain_tool])
    specs = collect_resource_specs(agent, model="databricks-claude-sonnet-4-6")
    assert specs == []
    assert ResourceSpec("serving_endpoint", "databricks-claude-sonnet-4-6") not in specs


def test_collect_includes_tool_resources_from_llm_agent() -> None:
    agent = Agent(
        tools=[
            genie_tool("space-abc"),
            uc_function_tool("main.tools.classify"),
            _plain_tool,
        ]
    )
    specs = collect_resource_specs(agent, model="m")
    assert ResourceSpec("genie_space", "space-abc") in specs
    assert ResourceSpec("uc_function", "main.tools.classify") in specs
    assert ResourceSpec("serving_endpoint", "m") not in specs


def test_collect_walks_sequential_agent() -> None:
    a = Agent(tools=[genie_tool("space-1")])
    b = Agent(tools=[uc_function_tool("main.tools.x")])
    seq = SequentialAgent([a, b])
    specs = collect_resource_specs(seq, model="m")
    assert ResourceSpec("genie_space", "space-1") in specs
    assert ResourceSpec("uc_function", "main.tools.x") in specs


def test_collect_walks_parallel_agent() -> None:
    a = Agent(tools=[genie_tool("space-1")])
    b = Agent(tools=[uc_function_tool("main.tools.x")])
    par = ParallelAgent([a, b])
    specs = collect_resource_specs(par, model="m")
    assert ResourceSpec("genie_space", "space-1") in specs
    assert ResourceSpec("uc_function", "main.tools.x") in specs


def test_collect_walks_loop_agent() -> None:
    inner = Agent(tools=[genie_tool("space-loop")])
    loop = LoopAgent(inner, max_iterations=3)
    specs = collect_resource_specs(loop, model="m")
    assert ResourceSpec("genie_space", "space-loop") in specs


def test_collect_walks_keyword_router_leaves() -> None:
    # Issue #561: a KeywordRouter's branch + default leaves must be walked, so
    # tool resources declared on them reach the collected spec list.
    from apx_agent import KeywordRouter

    branch = Agent(tools=[genie_tool("space-branch")])
    default = Agent(tools=[uc_function_tool("main.tools.default")])
    router = KeywordRouter(branches=[("inv", branch, ["investigate"])], default=default)
    specs = collect_resource_specs(router, model="m")
    assert ResourceSpec("genie_space", "space-branch") in specs
    assert ResourceSpec("uc_function", "main.tools.default") in specs


def test_collect_walks_router_agent_routes() -> None:
    # Issue #561: RouterAgent keeps (name, description, agent) triples; the walk
    # must descend into the agent, not choke on the triple.
    from apx_agent import RouterAgent

    a = Agent(name="a", description="d", tools=[genie_tool("space-route")])
    router = RouterAgent(agents=[a])
    specs = collect_resource_specs(router, model="m")
    assert ResourceSpec("genie_space", "space-route") in specs


def test_iter_sub_agents_reaches_keyword_router_leaf() -> None:
    # Issue #561: sub_agents declared on a leaf under a KeywordRouter root are
    # surfaced by the leaf-walk (previously returned nothing).
    from apx_agent import KeywordRouter
    from apx_agent._resources import _iter_sub_agents

    leaf = Agent(tools=[_plain_tool], sub_agents=["endpoints/peer"])
    router = KeywordRouter(branches=[("inv", leaf, ["go"])], default=Agent(tools=[_plain_tool]))
    assert list(_iter_sub_agents(router)) == ["endpoints/peer"]


def test_collect_dedupes_repeated_resources() -> None:
    # Same UC function registered twice — only one resource entry.
    agent = Agent(
        tools=[
            uc_function_tool("main.tools.same", name="first"),
            uc_function_tool("main.tools.same", name="second"),
        ]
    )
    specs = collect_resource_specs(agent, model="m")
    uc_specs = [s for s in specs if s.kind == "uc_function"]
    assert uc_specs == [ResourceSpec("uc_function", "main.tools.same")]


def test_collect_preserves_first_occurrence_order() -> None:
    agent = Agent(
        tools=[
            genie_tool("space-1"),
            uc_function_tool("main.tools.a"),
        ]
    )
    specs = collect_resource_specs(agent, model="m")
    kinds = [s.kind for s in specs]
    # Chat model is not a resource. Tool resources stay in registration order.
    assert kinds == ["genie_space", "uc_function"]


def test_collect_includes_sub_agent_endpoints() -> None:
    agent = Agent(
        tools=[_plain_tool],
        sub_agents=["endpoints/data-triage", "serving-endpoints/billing"],
    )
    specs = collect_resource_specs(agent, model="m")
    assert ResourceSpec("serving_endpoint", "data-triage") in specs
    assert ResourceSpec("serving_endpoint", "billing") in specs


def test_collect_skips_apps_sub_agents() -> None:
    agent = Agent(
        tools=[_plain_tool],
        sub_agents=["https://data-triage-12345678.cloud.databricksapps.com"],
    )
    specs = collect_resource_specs(agent, model="m")
    # Apps sub-agents and the chat model both contribute no serving_endpoint.
    endpoint_idents = [s.identifier for s in specs if s.kind == "serving_endpoint"]
    assert endpoint_idents == []


def test_collect_accepts_extra_resources() -> None:
    agent = Agent(tools=[_plain_tool])
    extra = [ResourceSpec("sql_warehouse", "wh-12345")]
    specs = collect_resource_specs(agent, model="m", extra=extra)
    assert ResourceSpec("sql_warehouse", "wh-12345") in specs


def test_collect_with_no_model_omits_endpoint() -> None:
    agent = Agent(tools=[uc_function_tool("main.tools.a")])
    specs = collect_resource_specs(agent)
    endpoints = [s for s in specs if s.kind == "serving_endpoint"]
    assert endpoints == []


# ---------------------------------------------------------------------------
# MLflow materialisation — skipped without mlflow installed
# ---------------------------------------------------------------------------






# ---------------------------------------------------------------------------
# Databricks Apps bundle YAML projection — resources_to_databricks_yml
# ---------------------------------------------------------------------------


from apx_agent import resources_to_databricks_yml  # noqa: E402


def _block_key(entry: dict) -> str:
    """The typed resource key of an entry — e.g. ``serving_endpoint``.

    Entries may also carry a resource-level ``name``/``description`` handle;
    ignore those and return the single typed block key.
    """
    keys = [k for k in entry.keys() if k not in {"name", "description"}]
    assert len(keys) == 1, f"expected single typed block, got {keys}"
    return keys[0]


def _block(entry: dict) -> dict:
    return entry[_block_key(entry)]


def test_yml_serving_endpoint_shape() -> None:
    specs = [ResourceSpec("serving_endpoint", "databricks-claude-sonnet-4-6")]
    [entry] = resources_to_databricks_yml(specs)
    assert _block_key(entry) == "serving_endpoint"
    # Matches the live Apps API shape: a resource-level ``name`` handle plus an
    # inner ``name`` carrying the endpoint identifier. No ``endpoint_name`` key.
    assert isinstance(entry.get("name"), str) and entry["name"]
    assert len(entry["name"]) <= 30
    body = _block(entry)
    assert body["name"] == "databricks-claude-sonnet-4-6"
    assert body["permission"] == "CAN_QUERY"
    assert "endpoint_name" not in body


def test_yml_serving_endpoint_name_bounded_for_long_identifier() -> None:
    long_id = "databricks-claude-sonnet-4-6-with-a-very-long-suffix-exceeding-thirty"
    [entry] = resources_to_databricks_yml([ResourceSpec("serving_endpoint", long_id)])
    assert len(entry["name"]) <= 30
    # Inner name still carries the full endpoint identifier.
    assert _block(entry)["name"] == long_id


# ---------------------------------------------------------------------------
# shared slug + digest construction (_resource_slug / _resource_digest)
# ---------------------------------------------------------------------------


def test_resource_slug_drops_uc_prefix() -> None:
    assert _resource_slug("main.tools.classify_intent") == "classify_intent"
    assert _slugify("main.tools.classify_intent", "uc_function") == (
        f"classify_intent-function-{_resource_digest('uc_function', 'main.tools.classify_intent')}"
    )


def test_resource_slug_replaces_and_drops_characters() -> None:
    # "./: " become hyphens; anything else outside _YML_NAME_SAFE is dropped.
    assert _resource_slug("a b:c") == "a-b-c"
    assert _resource_slug("ab!@#$%^&*()cd") == "abcd"
    assert _bounded_name("a b:c", "sql_warehouse").endswith(_resource_digest("sql_warehouse", "a b:c"))


def test_resource_slug_collapses_repeated_separators() -> None:
    assert _resource_slug("a  -- b") == "a-b"
    # Edge separators are stripped; a run of underscores mid-slug stays.
    assert _resource_slug("--weird__name--") == "weird__name"


def test_resource_slug_empty_falls_back_to_resource() -> None:
    assert _resource_slug("!!!") == ""
    assert _slugify("!!!", "job") == f"resource-job-{_resource_digest('job', '!!!')}"
    assert _bounded_name("!!!", "job") == f"resource-{_resource_digest('job', '!!!')}"


def test_resource_digest_uses_original_identifier() -> None:
    assert _resource_digest("job", "my job!") == hashlib.sha256(b"job:my job!").hexdigest()[:8]
    # Same slug, different original identifiers → different digest.
    assert _resource_slug("a.b") == _resource_slug("a.b!") == "b"
    assert _resource_digest("job", "a.b") != _resource_digest("job", "a.b!")


def test_yml_uc_function_shape() -> None:
    specs = [ResourceSpec("uc_function", "main.tools.classify_intent")]
    [entry] = resources_to_databricks_yml(specs)
    assert _block_key(entry) == "uc_securable"
    body = _block(entry)
    assert body["securable_full_name"] == "main.tools.classify_intent"
    assert body["securable_type"] == "FUNCTION"
    assert body["permission"] == "EXECUTE"


def test_yml_genie_space_shape() -> None:
    specs = [ResourceSpec("genie_space", "space-abc-123")]
    [entry] = resources_to_databricks_yml(specs)
    assert _block_key(entry) == "genie_space"
    body = _block(entry)
    assert body["space_id"] == "space-abc-123"
    assert body["permission"] == "CAN_RUN"


def test_yml_vector_search_index_shape() -> None:
    specs = [ResourceSpec("vector_search_index", "main.vs.products_index")]
    [entry] = resources_to_databricks_yml(specs)
    assert _block_key(entry) == "uc_securable"
    body = _block(entry)
    assert body["securable_full_name"] == "main.vs.products_index"
    assert body["securable_type"] == "TABLE"
    assert body["permission"] == "SELECT"


def test_yml_sql_warehouse_shape() -> None:
    specs = [ResourceSpec("sql_warehouse", "wh-prod-123")]
    [entry] = resources_to_databricks_yml(specs)
    assert _block_key(entry) == "sql_warehouse"
    body = _block(entry)
    assert body["id"] == "wh-prod-123"
    assert body["permission"] == "CAN_USE"


def test_yml_job_shape() -> None:
    [entry] = resources_to_databricks_yml([ResourceSpec("job", "telemetry-job")])
    assert _block_key(entry) == "job"
    body = _block(entry)
    assert body["id"] == "telemetry-job"
    assert body["permission"] == "CAN_MANAGE_RUN"


def test_yml_app_shape_matches_cli_schema() -> None:
    [entry] = resources_to_databricks_yml([ResourceSpec("app", "resolved-app-name")])
    assert entry == {
        "name": entry["name"],
        "app": {"name": "resolved-app-name", "permission": "CAN_USE"},
    }
    assert entry["name"].startswith("resolved-app-name-")


def test_yml_uc_connection_shape() -> None:
    specs = [ResourceSpec("uc_connection", "main.connections.snowflake_prod")]
    [entry] = resources_to_databricks_yml(specs)
    assert _block_key(entry) == "uc_securable"
    body = _block(entry)
    assert body["securable_full_name"] == "main.connections.snowflake_prod"
    assert body["securable_type"] == "CONNECTION"
    assert body["permission"] == "USE_CONNECTION"


def test_yml_lakebase_instance_shape() -> None:
    specs = [ResourceSpec("lakebase_instance", "prod-lakebase")]
    [entry] = resources_to_databricks_yml(specs)
    assert _block_key(entry) == "database"
    body = _block(entry)
    assert body["instance_name"] == "prod-lakebase"
    assert body["database_name"] == "databricks_postgres"
    assert body["permission"] == "CAN_CONNECT_AND_CREATE"


def test_yml_every_kind_has_bounded_resource_name() -> None:
    """Every kind carries the Apps API's required resource-level ``name`` (2-30
    chars), and no typed block carries a ``name`` field the API doesn't define."""
    specs = [
        ResourceSpec("serving_endpoint", "claude-3-5"),
        ResourceSpec("uc_function", "main.tools.foo"),
        ResourceSpec("genie_space", "space-xyz"),
        ResourceSpec("vector_search_index", "main.docs.idx"),
        ResourceSpec("sql_warehouse", "wh-prod"),
        ResourceSpec("job", "123"),
        ResourceSpec("app", "other-app"),
        ResourceSpec("uc_connection", "conn"),
        ResourceSpec("lakebase_instance", "prod-lakebase"),
        ResourceSpec("uc_table", "main.sales.orders_with_a_very_long_table_name"),
    ]
    yml = resources_to_databricks_yml(specs)
    assert len(yml) == len(specs)
    for entry in yml:
        assert 2 <= len(entry["name"]) <= 30
        if _block_key(entry) in {"uc_securable", "sql_warehouse", "job", "database"}:
            assert "name" not in _block(entry)


def test_yml_handles_include_stable_full_identity_hash() -> None:
    first = resources_to_databricks_yml([
        ResourceSpec("uc_table", "main.sales.orders"),
        ResourceSpec("uc_table", "other.sales.orders"),
    ])
    repeated = resources_to_databricks_yml([
        ResourceSpec("uc_table", "main.sales.orders"),
    ])

    first_names = [entry["name"] for entry in first]
    assert first_names[0] != first_names[1]
    assert first_names[0] == repeated[0]["name"]


def test_yml_full_agent_round_trip() -> None:
    """End-to-end: collect_resource_specs → resources_to_databricks_yml."""
    agent = Agent(
        tools=[
            genie_tool("space-abc"),
            uc_function_tool("main.tools.classify"),
        ],
        sub_agents=["endpoints/billing"],
    )
    specs = collect_resource_specs(agent, model="claude-3-5")
    yml = resources_to_databricks_yml(specs)
    # Find the entries by block key
    block_keys = [_block_key(e) for e in yml]
    assert "serving_endpoint" in block_keys
    assert "uc_securable" in block_keys
    assert "genie_space" in block_keys


# --- user_api_scopes_for (OBO scope derivation for Apps deploy) ---------------

def test_user_api_scopes_sql_family_dedups_to_sql() -> None:
    from apx_agent._resources import ResourceSpec, user_api_scopes_for

    specs = [
        ResourceSpec("sql_warehouse", "wh"),
        ResourceSpec("uc_table", "main.s.t"),
        ResourceSpec("uc_function", "main.s.f"),
        ResourceSpec("uc_connection", "conn"),
    ]
    assert user_api_scopes_for(specs) == ["sql"]


def test_user_api_scopes_per_kind() -> None:
    from apx_agent._resources import ResourceSpec, user_api_scopes_for

    assert user_api_scopes_for([ResourceSpec("serving_endpoint", "m")]) == [
        "model-serving"
    ]
    # A tool/sub-agent serving endpoint stays model-serving. The chat model is
    # a separate ai-gateway scope and does not remap that kind.
    assert user_api_scopes_for(
        [ResourceSpec("serving_endpoint", "m")], model="databricks-claude-sonnet-4-6"
    ) == ["ai-gateway", "model-serving"]
    assert user_api_scopes_for([], model="databricks-claude-sonnet-4-6") == [
        "ai-gateway"
    ]
    assert user_api_scopes_for([ResourceSpec("genie_space", "sp")]) == [
        "genie"
    ]
    assert user_api_scopes_for([ResourceSpec("vector_search_index", "i")]) == [
        "vector-search"
    ]
    assert user_api_scopes_for([ResourceSpec("lakebase_instance", "lb")]) == [
        "postgres"
    ]
    assert user_api_scopes_for([ResourceSpec("app", "peer")]) == ["apps"]


def test_user_api_scopes_mixed_sorted_union() -> None:
    from apx_agent._resources import ResourceSpec, user_api_scopes_for

    specs = [
        ResourceSpec("serving_endpoint", "m"),
        ResourceSpec("uc_function", "main.s.f"),
        ResourceSpec("genie_space", "sp"),
    ]
    assert user_api_scopes_for(specs) == [
        "genie",
        "model-serving",
        "sql",
    ]


def test_user_api_scopes_empty() -> None:
    from apx_agent._resources import user_api_scopes_for

    assert user_api_scopes_for([]) == []


# --- require_user_api_scopes (tool-declared scopes with no securable) #563 ----

def test_require_user_api_scopes_round_trip() -> None:
    from apx_agent import require_user_api_scopes
    from apx_agent._resources import get_user_api_scopes

    def uc_tool(ws: Any) -> None: ...

    returned = require_user_api_scopes(uc_tool, ["catalog.tables:read"])
    assert returned is uc_tool  # returns fn for chaining
    assert get_user_api_scopes(uc_tool) == ["catalog.tables:read"]


def test_require_user_api_scopes_dedups_and_accumulates() -> None:
    from apx_agent import require_user_api_scopes
    from apx_agent._resources import get_user_api_scopes

    def uc_tool(ws: Any) -> None: ...

    require_user_api_scopes(uc_tool, ["catalog.tables:read", "catalog.tables:read"])
    require_user_api_scopes(uc_tool, ["sql", "catalog.tables:read"])
    assert get_user_api_scopes(uc_tool) == ["catalog.tables:read", "sql"]


def test_require_user_api_scopes_accepts_complete_current_apps_vocabulary() -> None:
    from apx_agent import require_user_api_scopes
    from apx_agent._resources import _KNOWN_USER_API_SCOPES

    current_scopes = {
        "ai-functions",
        "ai-gateway",
        "apps",
        "files",
        "genie",
        "model-serving",
        "postgres",
        "sql",
        "sql:restricted-query",
        "vector-search",
        "catalog.catalogs",
        "catalog.catalogs:read",
        "catalog.connections",
        "catalog.connections:read",
        "catalog.schemas",
        "catalog.schemas:read",
        "catalog.tables",
        "catalog.tables:read",
        "workspace.workspace",
        "workspace.workspace:read",
    }
    assert _KNOWN_USER_API_SCOPES == current_scopes

    def current_scope_tool() -> None: ...

    assert (
        require_user_api_scopes(current_scope_tool, current_scopes)
        is current_scope_tool
    )


def test_require_user_api_scopes_round_trips_ai_functions() -> None:
    from apx_agent import require_user_api_scopes
    from apx_agent._resources import get_user_api_scopes

    def ai_tool() -> None: ...

    require_user_api_scopes(ai_tool, ["ai-functions"])
    assert get_user_api_scopes(ai_tool) == ["ai-functions"]


@pytest.mark.parametrize(
    "scope",
    [
        "dashboards.genie",
        "files.files",
        "serving.serving-endpoints",
        "serving.serving-endpoints-data-plane",
        "sql.alerts",
        "sql.alerts-legacy",
        "sql.dashboards",
        "sql.data-sources",
        "sql.dbsql-permissions",
        "sql.queries",
        "sql.queries-legacy",
        "sql.query-history",
        "sql.statement-execution",
        "sql.warehouses",
        "vectorsearch.vector-search-endpoints",
        "vectorsearch.vector-search-indexes",
    ],
)
def test_require_user_api_scopes_rejects_deprecated_aliases(scope: str) -> None:
    from apx_agent import require_user_api_scopes

    def deprecated_scope_tool() -> None: ...

    with pytest.raises(ValueError, match="Unknown user_api_scope"):
        require_user_api_scopes(deprecated_scope_tool, [scope])


@pytest.mark.parametrize(
    "scope",
    ["iam.access-control:read", "iam.current-user:read"],
)
def test_require_user_api_scopes_rejects_implicit_iam_defaults(scope: str) -> None:
    from apx_agent import require_user_api_scopes

    def tool_with_implicit_scope() -> None: ...

    with pytest.raises(ValueError, match="Unknown user_api_scope"):
        require_user_api_scopes(tool_with_implicit_scope, [scope])


def test_require_user_api_scopes_rejects_unknown() -> None:
    from apx_agent import require_user_api_scopes

    def uc_tool(ws: Any) -> None: ...

    with pytest.raises(ValueError, match="Unknown user_api_scope"):
        require_user_api_scopes(uc_tool, ["unity-catlog"])  # typo


def test_get_user_api_scopes_unset_is_empty() -> None:
    from apx_agent._resources import get_user_api_scopes

    assert get_user_api_scopes(_plain_tool) == []


def test_collect_user_api_scopes_walks_router_leaves() -> None:
    # #563: a scope declared on a tool that lives on a KeywordRouter leaf must
    # be surfaced by the tree walk, so deploy can union unity-catalog in.
    from apx_agent import KeywordRouter, require_user_api_scopes
    from apx_agent._resources import collect_user_api_scopes

    def uc_tool(ws: Any) -> None: ...

    require_user_api_scopes(uc_tool, ["catalog.tables:read"])
    leaf = Agent(tools=[uc_tool])
    router = KeywordRouter(branches=[("inv", leaf, ["go"])], default=Agent(tools=[_plain_tool]))
    assert collect_user_api_scopes(router) == ["catalog.tables:read"]


def test_collect_user_api_scopes_none_declared() -> None:
    from apx_agent._resources import collect_user_api_scopes

    assert collect_user_api_scopes(Agent(tools=[_plain_tool])) == []
