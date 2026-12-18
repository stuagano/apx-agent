"""Doctor validates bound UC tools (#1433): existence, kind, input schema, grants.

Every declared ``ServiceBinding`` — from ``uc_tool`` (kind ``function``),
``gateway_mcp``/``unity_gateway_mcp`` (kind ``mcp_service``) and the
``system.ai.*`` helpers — is checked against Unity Catalog with one of four
statuses: pass (OK), fail (a broken binding), refused (a missing grant, told
apart from errors) and unavailable (WARN, the caller cannot inspect). All
fakes; no live workspace calls. The checks are read-only.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

from databricks.sdk.errors import NotFound, PermissionDenied
from databricks.sdk.errors.base import DatabricksError

from apx_agent import ServiceBinding
from apx_agent._doctor import Status, check_service_binding

FUNC = "main.tools.classify_intent"
MCP = "main.agent_tools.lookup"
PRINCIPAL = "analyst@example.com"


def _function_info(*params: tuple[str, str]) -> SimpleNamespace:
    return SimpleNamespace(
        name=FUNC.rsplit(".", 1)[-1],
        full_name=FUNC,
        input_params=SimpleNamespace(
            parameters=[
                SimpleNamespace(name=name, position=i, type_name=type_name)
                for i, (name, type_name) in enumerate(params)
            ]
        ),
    )


def _baked(*params: tuple[str, str]) -> dict:
    return {
        "functions": {
            FUNC: {
                "parameters": [
                    {"name": name, "position": i, "type_name": type_name}
                    for i, (name, type_name) in enumerate(params)
                ]
            }
        }
    }


def _grants(ws: MagicMock, *privileges: str) -> None:
    ws.grants.get_effective.return_value = SimpleNamespace(
        privilege_assignments=[
            SimpleNamespace(
                privileges=[SimpleNamespace(privilege=SimpleNamespace(value=p)) for p in privileges]
            )
        ]
    )


def _uc_function_binding() -> ServiceBinding:
    return ServiceBinding(FUNC, "user", kind="function")


# ---------------------------------------------------------------------------
# Missing tool → fail, naming the tool
# ---------------------------------------------------------------------------


def test_missing_uc_function_fails_and_names_the_tool():
    ws = MagicMock()
    ws.functions.get.side_effect = NotFound("no such function")
    ws.api_client.do.side_effect = NotFound("no such service")  # kind cross-probe

    check = check_service_binding(_uc_function_binding(), ws)

    assert check.status is Status.FAIL
    assert FUNC in check.detail
    assert "does not exist" in check.detail
    assert check.fix is not None and FUNC in check.fix


def test_missing_mcp_service_fails_and_names_the_tool():
    ws = MagicMock()
    ws.api_client.do.side_effect = NotFound("no such service")
    ws.functions.get.side_effect = NotFound("no such function")  # kind cross-probe

    check = check_service_binding(ServiceBinding(MCP), ws)

    assert check.status is Status.FAIL
    assert MCP in check.detail
    assert "does not exist" in check.detail


# ---------------------------------------------------------------------------
# Kind mismatch → fail with the difference
# ---------------------------------------------------------------------------


def test_function_declaration_but_mcp_service_found_is_a_kind_mismatch():
    ws = MagicMock()
    ws.functions.get.side_effect = NotFound("no such function")
    ws.api_client.do.return_value = {"name": FUNC}  # the name lives as an MCP service

    check = check_service_binding(_uc_function_binding(), ws)

    assert check.status is Status.FAIL
    assert "kind mismatch" in check.detail
    assert "MCP service" in check.detail
    assert check.fix is not None and "gateway_mcp" in check.fix


def test_mcp_declaration_but_function_found_is_a_kind_mismatch():
    ws = MagicMock()
    ws.api_client.do.side_effect = NotFound("no such service")
    ws.functions.get.return_value = _function_info(("query", "STRING"))

    check = check_service_binding(ServiceBinding(MCP), ws)

    assert check.status is Status.FAIL
    assert "kind mismatch" in check.detail
    assert "UC function" in check.detail
    assert check.fix is not None and "uc_tool" in check.fix


# ---------------------------------------------------------------------------
# Input schema mismatch → fail with the difference
# ---------------------------------------------------------------------------


def test_input_schema_mismatch_fails_with_the_difference():
    ws = MagicMock()
    ws.functions.get.return_value = _function_info(("query", "STRING"), ("limit", "INT"))
    declared = _baked(("query", "INT"))  # declaration drifted from Unity Catalog

    check = check_service_binding(_uc_function_binding(), ws, baked=declared)

    assert check.status is Status.FAIL
    assert "input schema mismatch" in check.detail
    assert "query" in check.detail and "INT" in check.detail and "STRING" in check.detail
    assert "limit" in check.detail  # present in UC, missing from the declaration


def test_matching_input_schema_passes():
    ws = MagicMock()
    ws.functions.get.return_value = _function_info(("query", "STRING"))
    _grants(ws, "EXECUTE")

    check = check_service_binding(
        _uc_function_binding(), ws, principal=PRINCIPAL, baked=_baked(("query", "STRING")))

    assert check.status is Status.OK
    assert "input schema matches the declaration" in check.detail
    assert "EXECUTE" in check.detail


# ---------------------------------------------------------------------------
# Missing privilege → refused, separate from errors
# ---------------------------------------------------------------------------


def test_missing_execute_privilege_is_refused_separate_from_errors():
    ws = MagicMock()
    ws.functions.get.return_value = _function_info(("query", "STRING"))
    _grants(ws)  # the principal holds nothing on the function

    check = check_service_binding(
        _uc_function_binding(), ws, principal=PRINCIPAL, baked=_baked(("query", "STRING")))

    assert check.status is Status.FAIL
    assert check.detail.startswith("refused:")
    assert "lacks EXECUTE" in check.detail and PRINCIPAL in check.detail
    assert "error" not in check.detail.lower()  # a refusal is not an error
    assert check.fix is not None and "GRANT EXECUTE" in check.fix


def test_all_privileges_counts_as_execute():
    ws = MagicMock()
    ws.functions.get.return_value = _function_info(("query", "STRING"))
    _grants(ws, "ALL_PRIVILEGES")

    check = check_service_binding(_uc_function_binding(), ws, principal=PRINCIPAL)

    assert check.status is Status.OK


def test_denied_read_is_refused_not_an_error():
    ws = MagicMock()
    ws.functions.get.side_effect = PermissionDenied("no access")

    check = check_service_binding(_uc_function_binding(), ws, principal=PRINCIPAL)

    assert check.status is Status.FAIL
    assert check.detail.startswith("refused:")
    assert PRINCIPAL in check.detail
    assert "error" not in check.detail.lower()


def test_denied_mcp_service_is_refused_not_an_error():
    ws = MagicMock()
    ws.api_client.do.side_effect = PermissionDenied("no access")

    check = check_service_binding(ServiceBinding(MCP), ws)

    assert check.status is Status.FAIL
    assert check.detail.startswith("refused:")
    assert "error" not in check.detail.lower()


# ---------------------------------------------------------------------------
# Uninspectable tools → unavailable, without crashing doctor
# ---------------------------------------------------------------------------


def test_uninspectable_function_is_unavailable_without_raising():
    ws = MagicMock()
    ws.functions.get.side_effect = RuntimeError("connection reset")

    check = check_service_binding(_uc_function_binding(), ws)

    assert check.status is Status.WARN
    assert check.detail.startswith("unavailable:")


def test_unreadable_grants_are_unavailable_without_raising():
    ws = MagicMock()
    ws.functions.get.return_value = _function_info(("query", "STRING"))
    ws.grants.get_effective.side_effect = PermissionDenied("no MANAGE")

    check = check_service_binding(_uc_function_binding(), ws, principal=PRINCIPAL)

    assert check.status is Status.WARN
    assert check.detail.startswith("unavailable:")


def test_uninspectable_mcp_service_is_unavailable_without_raising():
    ws = MagicMock()
    ws.api_client.do.side_effect = RuntimeError("tls handshake failed")

    check = check_service_binding(ServiceBinding(MCP), ws)

    assert check.status is Status.WARN
    assert check.detail.startswith("unavailable:")


def test_no_principal_passes_without_grant_verification():
    ws = MagicMock()
    ws.functions.get.return_value = _function_info(("query", "STRING"))

    check = check_service_binding(_uc_function_binding(), ws)

    assert check.status is Status.OK
    assert "not verified" in check.detail
    ws.grants.get_effective.assert_not_called()


# ---------------------------------------------------------------------------
# Read-only
# ---------------------------------------------------------------------------


def test_checks_are_read_only():
    """Every raw API call any check makes is a GET; grants are only ever read."""
    scenarios = []

    missing = MagicMock()
    missing.functions.get.side_effect = NotFound("gone")
    missing.api_client.do.side_effect = NotFound("gone")
    scenarios.append((_uc_function_binding(), missing, {}))

    denied = MagicMock()
    denied.api_client.do.side_effect = PermissionDenied("no")
    scenarios.append((ServiceBinding(MCP), denied, {}))

    passing = MagicMock()
    passing.functions.get.return_value = _function_info(("query", "STRING"))
    _grants(passing, "EXECUTE")
    scenarios.append((_uc_function_binding(), passing, {"principal": PRINCIPAL}))

    for binding, ws, kwargs in scenarios:
        check_service_binding(binding, ws, **kwargs)
        methods = [call.args[0] for call in ws.api_client.do.call_args_list]
        assert set(methods) <= {"GET"}
        ws.grants.update.assert_not_called()


# ---------------------------------------------------------------------------
# MCP service pass
# ---------------------------------------------------------------------------


def test_mcp_service_pass():
    ws = MagicMock()
    ws.api_client.do.return_value = {"name": MCP}

    check = check_service_binding(ServiceBinding(MCP), ws)

    assert check.status is Status.OK
    ws.api_client.do.assert_called_once_with("GET", f"/api/2.1/unity-catalog/mcp-services/{MCP}")
