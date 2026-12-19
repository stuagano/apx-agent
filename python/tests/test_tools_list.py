"""``apx-agent tools list`` (#1431): read-only discovery over UC functions,
UC MCP services and Genie spaces, with the caller's grants, per-kind
refused/unavailable statuses, catalog/schema/kind filters and text/JSON
output. All fakes; no live workspace calls. ``uc tools`` is unchanged.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from click.testing import CliRunner
from databricks.sdk.errors import PermissionDenied

from apx_agent._tools_list import list_tools
from apx_agent.cli import main

PRINCIPAL = "analyst@example.com"
FUNC = "main.tools.classify_intent"
MCP = "main.agent_tools.lookup"


def _ws() -> MagicMock:
    """A workspace with one UC function, one UC MCP service and one Genie space."""
    ws = MagicMock()
    ws.current_user.me.return_value = SimpleNamespace(user_name=PRINCIPAL)
    ws.catalogs.list.return_value = [SimpleNamespace(name="main")]
    ws.schemas.list.return_value = [
        SimpleNamespace(name="tools"),
        SimpleNamespace(name="information_schema"),
    ]
    ws.functions.list.return_value = [
        # Real FunctionInfo carries no tags field — tags come from the
        # entity tag-assignment API below.
        SimpleNamespace(
            name="classify_intent",
            full_name=FUNC,
            comment="Classify a query",
        )
    ]
    # Mirrors EntityTagAssignment (tag_key/tag_value) from
    # ws.entity_tag_assignments.list("functions", <full_name>).
    ws.entity_tag_assignments.list.return_value = [
        SimpleNamespace(tag_key="team", tag_value="support")
    ]
    ws.api_client.do.return_value = {
        "mcp_services": [{"name": f"mcp-services/{MCP}", "comment": "Lookup service"}]
    }
    ws.genie.list_spaces.return_value = [
        SimpleNamespace(
            space_id="space-1",
            title="Sales analytics",
            description="Ask sales questions",
        )
    ]
    ws.grants.get_effective.return_value = SimpleNamespace(
        privilege_assignments=[
            SimpleNamespace(
                privileges=[SimpleNamespace(privilege=SimpleNamespace(value="EXECUTE"))]
            )
        ]
    )
    ws.permissions.get.return_value = SimpleNamespace(
        access_control_list=[
            SimpleNamespace(
                user_name=PRINCIPAL,
                group_name=None,
                service_principal_name=None,
                all_permissions=[
                    SimpleNamespace(permission_level=SimpleNamespace(value="CAN_RUN"))
                ],
            )
        ]
    )
    return ws


def _invoke(args: list[str], ws: MagicMock):
    with patch("apx_agent.cli._require_sdk", return_value=ws):
        return CliRunner().invoke(main, args)


# ---------------------------------------------------------------------------
# Listing all three kinds with name, kind, description, tags and grants
# ---------------------------------------------------------------------------


def test_lists_all_three_kinds_with_grants():
    ws = _ws()
    listing = list_tools(ws)

    by_kind = {entry.kind: entry for entry in listing.tools}
    assert set(by_kind) == {"function", "mcp_service", "genie_space"}

    function = by_kind["function"]
    assert function.name == FUNC
    assert function.description == "Classify a query"
    assert function.tags == ["team=support"]  # rendered from tag_key/tag_value
    assert function.grants == ["EXECUTE"]
    assert function.space_id is None
    ws.entity_tag_assignments.list.assert_called_once_with("functions", FUNC)

    mcp = by_kind["mcp_service"]
    assert mcp.name == MCP  # the mcp-services/ prefix is stripped
    assert mcp.description == "Lookup service"
    assert mcp.tags == []
    assert mcp.grants == ["EXECUTE"]

    genie = by_kind["genie_space"]
    assert genie.name == "Sales analytics"
    assert genie.space_id == "space-1"
    assert genie.description == "Ask sales questions"
    assert genie.tags == []
    assert genie.grants == ["CAN_RUN"]

    # A successful tag read adds no status — the tags themselves say so.
    assert [s.status for s in listing.statuses] == ["ok", "ok", "ok"]


def test_genie_grants_via_the_users_group_count():
    ws = _ws()
    ws.permissions.get.return_value = SimpleNamespace(
        access_control_list=[
            SimpleNamespace(
                user_name=None,
                group_name="users",
                service_principal_name=None,
                all_permissions=[
                    SimpleNamespace(permission_level=SimpleNamespace(value="CAN_VIEW"))
                ],
            ),
            SimpleNamespace(  # somebody else's grant does not count
                user_name="someone-else@example.com",
                group_name=None,
                service_principal_name=None,
                all_permissions=[
                    SimpleNamespace(permission_level=SimpleNamespace(value="CAN_MANAGE"))
                ],
            ),
        ]
    )

    listing = list_tools(ws, kinds=("genie_space",))

    assert listing.tools[0].grants == ["CAN_VIEW"]


def test_no_principal_skips_grant_reads():
    ws = _ws()
    ws.current_user.me.side_effect = RuntimeError("who am I")

    listing = list_tools(ws)

    assert [entry.grants for entry in listing.tools] == [[], [], []]
    ws.grants.get_effective.assert_not_called()
    ws.permissions.get.assert_not_called()


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


def test_catalog_and_schema_filters_scope_the_uc_listings():
    ws = _ws()

    listing = list_tools(ws, catalog="main", schema="tools")

    ws.catalogs.list.assert_not_called()
    ws.functions.list.assert_called_once_with(catalog_name="main", schema_name="tools")
    _, _, kwargs = ws.api_client.do.mock_calls[0]
    assert kwargs["query"] == {"parent": "schemas/main.tools"}
    # Genie spaces are workspace-level: listed regardless of UC filters.
    assert {entry.kind for entry in listing.tools} == {"function", "mcp_service", "genie_space"}


def test_catalog_only_scans_that_catalogs_schemas():
    ws = _ws()

    list_tools(ws, catalog="main")

    ws.catalogs.list.assert_not_called()
    ws.schemas.list.assert_called_once_with(catalog_name="main")
    # information_schema is skipped.
    called_schemas = {
        call.kwargs["schema_name"] for call in ws.functions.list.call_args_list
    }
    assert called_schemas == {"tools"}


def test_kind_filter_skips_the_other_kinds():
    ws = _ws()

    listing = list_tools(ws, kinds=("genie_space",))

    assert [entry.kind for entry in listing.tools] == ["genie_space"]
    assert [(s.kind, s.status) for s in listing.statuses] == [("genie_space", "ok")]
    ws.functions.list.assert_not_called()
    ws.api_client.do.assert_not_called()


# ---------------------------------------------------------------------------
# Refused / unavailable kinds are distinct, and the others still list
# ---------------------------------------------------------------------------


def test_refused_kind_reports_distinct_status_and_others_still_list():
    ws = _ws()
    ws.functions.list.side_effect = PermissionDenied("no access")

    listing = list_tools(ws)

    status = {s.kind: s for s in listing.statuses}
    assert status["function"].status == "refused"
    assert status["function"].detail is not None
    assert "main.tools" in status["function"].detail
    assert status["mcp_service"].status == "ok"
    assert status["genie_space"].status == "ok"
    assert {entry.kind for entry in listing.tools} == {"mcp_service", "genie_space"}


def test_unavailable_kind_reports_distinct_status_and_others_still_list():
    ws = _ws()
    ws.api_client.do.side_effect = RuntimeError("tls handshake failed")

    listing = list_tools(ws)

    status = {s.kind: s for s in listing.statuses}
    assert status["mcp_service"].status == "unavailable"
    assert status["mcp_service"].detail is not None
    assert status["function"].status == "ok"
    assert {entry.kind for entry in listing.tools} == {"function", "genie_space"}


def test_failed_catalog_scan_marks_both_uc_kinds():
    ws = _ws()
    ws.catalogs.list.side_effect = PermissionDenied("no access")

    listing = list_tools(ws)

    assert [(s.kind, s.status) for s in listing.statuses] == [
        ("function", "refused"),
        ("mcp_service", "refused"),
        ("genie_space", "ok"),
    ]
    assert [entry.kind for entry in listing.tools] == ["genie_space"]


# ---------------------------------------------------------------------------
# Function tags (#1484): real when readable, unavailable otherwise
# ---------------------------------------------------------------------------


def test_function_with_no_tags_reads_as_empty_not_unavailable():
    ws = _ws()
    ws.entity_tag_assignments.list.return_value = []

    listing = list_tools(ws)

    function = next(e for e in listing.tools if e.kind == "function")
    assert function.tags == []
    assert [s.kind for s in listing.statuses] == ["function", "mcp_service", "genie_space"]


def test_refused_function_tag_read_is_unavailable_not_empty():
    ws = _ws()
    ws.entity_tag_assignments.list.side_effect = PermissionDenied("no APPLY TAG grant")

    listing = list_tools(ws)

    function = next(e for e in listing.tools if e.kind == "function")
    assert function.tags is None  # unavailable, not "no tags"
    assert function.name == FUNC  # the tool still lists
    assert function.grants == ["EXECUTE"]  # the grant read is unaffected
    status = {s.kind: s for s in listing.statuses}["function_tags"]
    assert status.status == "refused"
    assert status.detail is not None and FUNC in status.detail
    assert [s.status for s in listing.statuses if s.kind != "function_tags"] == [
        "ok",
        "ok",
        "ok",
    ]


def test_failed_function_tag_read_is_unavailable_not_empty():
    ws = _ws()
    ws.entity_tag_assignments.list.side_effect = RuntimeError(
        "entity type 'functions' is not supported"
    )

    listing = list_tools(ws)

    function = next(e for e in listing.tools if e.kind == "function")
    assert function.tags is None
    status = {s.kind: s for s in listing.statuses}["function_tags"]
    assert status.status == "unavailable"
    assert status.detail is not None and "not supported" in status.detail


# ---------------------------------------------------------------------------
# Read-only
# ---------------------------------------------------------------------------


def test_listing_is_read_only():
    ws = _ws()

    list_tools(ws)

    methods = [call.args[0] for call in ws.api_client.do.call_args_list]
    assert set(methods) <= {"GET"}
    ws.functions.create.assert_not_called()
    ws.grants.update.assert_not_called()
    ws.permissions.set.assert_not_called()
    ws.genie.create_space.assert_not_called()
    ws.entity_tag_assignments.create.assert_not_called()
    ws.entity_tag_assignments.delete.assert_not_called()


# ---------------------------------------------------------------------------
# CLI: text and JSON output
# ---------------------------------------------------------------------------


def test_cli_text_output_shows_all_kinds_with_grants():
    result = _invoke(["tools", "list"], _ws())

    assert result.exit_code == 0, result.output
    assert "KIND" in result.output and "GRANTS" in result.output
    assert FUNC in result.output
    assert MCP in result.output
    assert "Sales analytics (space-1)" in result.output
    assert "EXECUTE" in result.output and "CAN_RUN" in result.output


def test_cli_json_output_has_stable_documented_fields():
    result = _invoke(["tools", "list", "--format", "json"], _ws())

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert set(payload) == {"tools", "statuses"}
    for tool in payload["tools"]:
        assert set(tool) == {"name", "kind", "description", "tags", "grants", "space_id"}
    for status in payload["statuses"]:
        assert set(status) == {"kind", "status", "detail"}
    assert {tool["kind"] for tool in payload["tools"]} == {
        "function",
        "mcp_service",
        "genie_space",
    }
    genie = next(t for t in payload["tools"] if t["kind"] == "genie_space")
    assert genie["name"] == "Sales analytics" and genie["space_id"] == "space-1"
    assert [s["status"] for s in payload["statuses"]] == ["ok", "ok", "ok"]


def test_cli_refused_kind_is_reported_and_exit_stays_zero():
    ws = _ws()
    ws.genie.list_spaces.side_effect = PermissionDenied("no access")

    result = _invoke(["tools", "list"], ws)

    assert result.exit_code == 0, result.output
    assert "refused: genie_space" in result.output
    assert FUNC in result.output  # the other kinds still list


def test_cli_json_marks_unavailable_function_tags_as_null():
    ws = _ws()
    ws.entity_tag_assignments.list.side_effect = PermissionDenied("no APPLY TAG grant")

    result = _invoke(["tools", "list", "--format", "json"], ws)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    by_kind = {t["kind"]: t for t in payload["tools"]}
    assert by_kind["function"]["tags"] is None  # unavailable, not []
    assert by_kind["mcp_service"]["tags"] == []
    status = {s["kind"]: s for s in payload["statuses"]}["function_tags"]
    assert status["status"] == "refused"
    assert status["detail"] is not None and FUNC in status["detail"]


def test_cli_text_reports_unavailable_function_tags_and_exit_stays_zero():
    ws = _ws()
    ws.entity_tag_assignments.list.side_effect = RuntimeError("unsupported entity type")

    result = _invoke(["tools", "list"], ws)

    assert result.exit_code == 0, result.output
    assert "unavailable: function_tags" in result.output
    assert FUNC in result.output  # the tools still list


def test_cli_schema_requires_catalog():
    result = _invoke(["tools", "list", "--schema", "tools"], _ws())

    assert result.exit_code != 0
    assert "--schema requires --catalog" in result.output


def test_cli_kind_filter_json():
    result = _invoke(["tools", "list", "--kind", "genie_space", "--format", "json"], _ws())

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [tool["kind"] for tool in payload["tools"]] == ["genie_space"]
    assert payload["statuses"] == [{"kind": "genie_space", "status": "ok", "detail": None}]


# ---------------------------------------------------------------------------
# uc tools is unchanged
# ---------------------------------------------------------------------------


def test_uc_tools_text_is_unchanged():
    result = _invoke(["uc", "tools", "main", "tools"], _ws())

    assert result.exit_code == 0, result.output
    assert result.output.startswith(f"{'FUNCTION':<50}  COMMENT")
    assert "classify_intent" in result.output
    assert "Classify a query" in result.output


def test_uc_tools_json_is_unchanged():
    result = _invoke(["uc", "tools", "main", "tools", "--format", "json"], _ws())

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [
        {"name": "classify_intent", "full_name": FUNC, "comment": "Classify a query"}
    ]
