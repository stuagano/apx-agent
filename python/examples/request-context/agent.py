"""request-context — caller-attached app data that tools can read (#1454).

A two-member HandoffAgent (triage → orders specialist). The caller attaches
app-defined data to the turn as ``custom_inputs["request_context"]`` — a
dedicated request field, never the user message — and the specialist's tool
reads it through ``Dependencies.RequestContext`` after the handoff. The
context never enters model input, streamed output, or stored conversation
history, and it is app data, never an identity source.
"""
from __future__ import annotations

from apx_agent import Dependencies, HandoffAgent, LlmAgent

# Synthetic catalog rows the demo tool filters. A real app would query UC —
# the point is where the filter comes from, not the storage.
_ORDERS = [
    {"order_id": "ORD-100", "region": "emea", "item": "anvil", "total": 42.0},
    {"order_id": "ORD-101", "region": "emea", "item": "piano", "total": 900.0},
    {"order_id": "ORD-102", "region": "amers", "item": "anvil", "total": 43.5},
]


def list_orders(query: str, context: Dependencies.RequestContext) -> list[dict]:
    """List orders matching the query.

    Applies the caller's ``region`` filter and ``display_limit`` from the
    turn's request context — app data the caller attached, not something the
    model supplied.
    """
    region = context.get("region")
    limit = int(context.get("display_limit", 10))
    rows = [row for row in _ORDERS if region is None or row["region"] == region]
    return rows[:limit]


triage = LlmAgent(
    name="triage",
    tools=[],
    instructions=(
        "You route questions. Anything about orders goes to the orders "
        "specialist. Never ask which region to show — the caller's app "
        "attaches display settings with the request, and the specialist's "
        "tools read them directly."
    ),
)

orders = LlmAgent(
    name="orders",
    tools=[list_orders],
    instructions=(
        "You answer order questions with the list_orders tool. Region and "
        "display limit come from the caller's request context, not from the "
        "user's message — never ask for them."
    ),
)

agent = HandoffAgent(agents={"triage": triage, "orders": orders}, start="triage")
