"""Tests for tag-driven PolicyGate rules from Unity Catalog (#1434).

Covers:
  1. ``UCTagPolicy`` ASK rules: ``apx_approval=required`` and
     ``apx_risk`` at/above ``ask_at``.
  2. Fail-closed: unreadable tags and values outside the convention ask
     for approval instead of silently allowing the call.
  3. Abstention: unmapped tools, non-tool_call phases, readable objects
     with no governing tag.
  4. Audit outputs: the decision's rule and tag values on
     ``gate.decisions`` and stamped on the active span as
     ``apx.policy.rule`` / ``apx.policy.uc_tags``.
  5. ``tool_uc_names`` mapping bound tools to their UC objects.
  6. ``uc_tag_reader`` reading tags through a workspace client and
     failing closed on lookup errors.
"""

from __future__ import annotations

from typing import Any

import pytest
from databricks.sdk.service.catalog import EntityTagAssignment

from apx_agent._policy import (
    ApprovalRequired,
    PolicyAction,
    PolicyEvent,
    PolicyGate,
    PolicyResult,
    UCTagPolicy,
    UC_APPROVAL_TAG,
    UC_RISK_TAG,
    evaluate_policies,
)
from apx_agent._resources import ResourceSpec, ServiceBinding, attach_resources, bind_service
from apx_agent.catalog import tool_uc_names, uc_tag_reader


def _event(tool: str = "send_email") -> PolicyEvent:
    return PolicyEvent(
        phase="tool_call", tool_name=tool, arguments={"to": "bob@example.com"},
    )


def _policy(
    tags: dict[str, str] | None,
    *,
    tool_uc_names: dict[str, str] | None = None,
    ask_at: str = "high",
) -> UCTagPolicy:
    """A UCTagPolicy over a fake tag reader (``None`` = unreadable)."""
    return UCTagPolicy(
        lambda uc_name: tags,  # same tags for every object in these tests
        tool_uc_names=tool_uc_names or {"send_email": "main.tools.send_email"},
        ask_at=ask_at,
    )


# ---------------------------------------------------------------------------
# ASK rules from tags
# ---------------------------------------------------------------------------


def test_approval_required_tag_asks():
    policy = _policy({UC_APPROVAL_TAG: "required", UC_RISK_TAG: "low"})
    result = policy.evaluate(_event())
    assert result is not None
    assert result.action == PolicyAction.ASK
    assert result.reason is not None
    assert "approval required" in result.reason


def test_risk_at_or_above_ask_at_asks():
    policy = _policy({UC_RISK_TAG: "high"})
    result = policy.evaluate(_event())
    assert result is not None
    assert result.action == PolicyAction.ASK
    assert result.reason is not None
    assert "apx_risk=high" in result.reason


def test_risk_below_ask_at_abstains():
    policy = _policy({UC_RISK_TAG: "medium"})  # default ask_at="high"
    assert policy.evaluate(_event()) is None


def test_ask_at_low_asks_for_any_declared_risk():
    policy = _policy({UC_RISK_TAG: "low"}, ask_at="low")
    result = policy.evaluate(_event())
    assert result is not None
    assert result.action == PolicyAction.ASK


def test_invalid_ask_at_rejected():
    with pytest.raises(ValueError, match="ask_at"):
        UCTagPolicy(lambda uc_name: {}, ask_at="critical")


# ---------------------------------------------------------------------------
# Fail-closed
# ---------------------------------------------------------------------------


def test_unreadable_tags_fail_closed_to_ask():
    policy = _policy(None)
    result = policy.evaluate(_event())
    assert result is not None
    assert result.action == PolicyAction.ASK
    assert result.reason is not None
    assert "fail closed" in result.reason


def test_unrecognized_risk_value_fails_closed():
    policy = _policy({UC_RISK_TAG: "critical"})
    result = policy.evaluate(_event())
    assert result is not None
    assert result.action == PolicyAction.ASK
    assert result.reason is not None
    assert "unrecognized" in result.reason


def test_unrecognized_approval_value_fails_closed():
    # A typo ("require") must not silently disarm the approval requirement.
    policy = _policy({UC_APPROVAL_TAG: "require"})
    result = policy.evaluate(_event())
    assert result is not None
    assert result.action == PolicyAction.ASK
    assert result.reason is not None
    assert "unrecognized" in result.reason


def test_gate_blocks_call_when_tags_unreadable():
    """End to end: unreadable tags raise ApprovalRequired, never allow."""
    gate = PolicyGate([_policy(None)])
    with pytest.raises(ApprovalRequired):
        gate("send_email", {"to": "bob@example.com"})


# ---------------------------------------------------------------------------
# Abstention
# ---------------------------------------------------------------------------


def test_tool_not_in_mapping_abstains():
    policy = _policy({UC_APPROVAL_TAG: "required"})
    assert policy.evaluate(_event("other_tool")) is None


def test_non_tool_call_phase_abstains():
    policy = _policy({UC_APPROVAL_TAG: "required"})
    assert policy.evaluate(PolicyEvent(phase="response", content="hi")) is None


def test_untagged_object_abstains():
    policy = _policy({})
    assert policy.evaluate(_event()) is None


def test_abstain_composes_allow():
    assert evaluate_policies([_policy({})], _event()).action == PolicyAction.ALLOW


# ---------------------------------------------------------------------------
# Audit outputs: rule + tag values on decisions and spans
# ---------------------------------------------------------------------------


def test_result_and_decision_record_rule_and_tags():
    policy = _policy({UC_APPROVAL_TAG: "required", UC_RISK_TAG: "high"})
    gate = PolicyGate([policy])
    with pytest.raises(ApprovalRequired):
        gate("send_email", {"to": "bob@example.com"})
    decision = gate.decisions[-1]
    assert decision.policy == "uc_tag_policy"
    assert decision.action == PolicyAction.ASK
    assert decision.attrs["policy_rule"] == "uc_tag:apx_approval=required"
    assert decision.attrs["policy_uc_tags"] == "apx_approval=required,apx_risk=high"
    expected = policy.evaluate(_event())
    assert expected is not None
    assert decision.attrs == expected.attrs


def test_fail_closed_decision_records_unreadable_rule():
    gate = PolicyGate([_policy(None)])
    with pytest.raises(ApprovalRequired):
        gate("send_email", {"to": "bob@example.com"})
    attrs = gate.decisions[-1].attrs
    assert attrs["policy_rule"] == "uc_tag:unreadable"
    assert "policy_uc_tags" not in attrs  # nothing was read


def test_verdict_stamps_rule_and_tags_on_span(monkeypatch: pytest.MonkeyPatch):
    class _Span:
        def __init__(self) -> None:
            self.attrs: dict[str, Any] = {}

        def set_attribute(self, key: str, value: Any) -> None:
            self.attrs[key] = value

    span = _Span()
    import apx_agent._mlflow_tracing as tracing

    monkeypatch.setattr(tracing, "current_active_span", lambda: span)
    gate = PolicyGate([_policy({UC_RISK_TAG: "high"})])
    with pytest.raises(ApprovalRequired):
        gate("send_email", {"to": "bob@example.com"})
    assert span.attrs["apx.policy.phase"] == "tool_call"
    assert span.attrs["apx.policy.action"] == "ask"
    assert span.attrs["apx.policy.rule"] == "uc_tag:apx_risk>=high"
    assert span.attrs["apx.policy.uc_tags"] == "apx_risk=high"


def test_composed_attrs_merge_across_policies():
    tag_policy = _policy({UC_APPROVAL_TAG: "required"})
    other = PolicyResult(
        action=PolicyAction.ASK, reason="other", attrs={"policy_rule": "custom"},
    )
    composed = evaluate_policies(
        [tag_policy, _const(other)], _event(),
    )
    # Later policies win on key conflicts, mirroring set_labels.
    assert composed.attrs["policy_rule"] == "custom"
    assert composed.action == PolicyAction.ASK


def _const(result: PolicyResult) -> Any:
    class _Fixed:
        name = "fixed"

        def evaluate(self, event: PolicyEvent) -> PolicyResult:
            return result

    return _Fixed()


# ---------------------------------------------------------------------------
# tool_uc_names — mapping bound tools to UC objects
# ---------------------------------------------------------------------------


def _bound_tool(name: str, uc_name: str) -> Any:
    def send_email(to: str) -> str:
        return "sent"

    send_email.__name__ = name
    attach_resources(send_email, [ResourceSpec("uc_function", uc_name)])
    bind_service(send_email, ServiceBinding(uc_name, "user", kind="function"))
    return send_email


def test_tool_uc_names_from_bound_tools():
    tools = [
        _bound_tool("send_email", "main.tools.send_email"),
        _bound_tool("classify", "main.tools.classify_intent"),
    ]

    def python_only() -> str:
        return "ok"

    tools.append(python_only)
    assert tool_uc_names(tools) == {
        "send_email": "main.tools.send_email",
        "classify": "main.tools.classify_intent",
    }


def test_tool_uc_names_empty_without_bindings():
    def python_only() -> str:
        return "ok"

    assert tool_uc_names([python_only]) == {}


def test_policy_uses_bound_tool_mapping():
    mapping = tool_uc_names([_bound_tool("send_email", "main.tools.send_email")])
    policy = UCTagPolicy(
        lambda uc_name: {UC_APPROVAL_TAG: "required"}, tool_uc_names=mapping,
    )
    assert policy.evaluate(_event()) is not None
    assert policy.evaluate(_event("other_tool")) is None


# ---------------------------------------------------------------------------
# uc_tag_reader — the workspace-client reader
# ---------------------------------------------------------------------------


class _FakeTagAssignments:
    def __init__(self, assignments: list[EntityTagAssignment] | Exception) -> None:
        self._assignments = assignments

    def list(self, entity_type: str, entity_name: str) -> Any:
        if isinstance(self._assignments, Exception):
            raise self._assignments
        return iter(self._assignments)


class _FakeWs:
    def __init__(self, assignments: list[EntityTagAssignment] | Exception) -> None:
        self.entity_tag_assignments = _FakeTagAssignments(assignments)


def test_uc_tag_reader_reads_assignments():
    ws = _FakeWs([
        EntityTagAssignment(
            entity_type="function", entity_name="main.tools.send_email",
            tag_key=UC_APPROVAL_TAG, tag_value="required",
        ),
        EntityTagAssignment(
            entity_type="function", entity_name="main.tools.send_email",
            tag_key=UC_RISK_TAG, tag_value="high",
        ),
    ])
    reader = uc_tag_reader(ws)
    assert reader("main.tools.send_email") == {
        UC_APPROVAL_TAG: "required",
        UC_RISK_TAG: "high",
    }


def test_uc_tag_reader_fails_closed_on_error():
    ws = _FakeWs(RuntimeError("catalog unavailable"))
    reader = uc_tag_reader(ws)
    assert reader("main.tools.send_email") is None
