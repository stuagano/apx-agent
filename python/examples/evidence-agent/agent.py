"""evidence-agent — governed analytics that shows its work, or declines.

The agent answers questions about a synthetic players dataset. Every final
answer must satisfy the declared output contract (``output_schema=Synthesis``):
takeaways, findings that cite declared sources, figures, the executed SQL, and
caveats — or a typed refusal / clarification instead. Two guardrails back the
contract:

- ``before_tool`` (``make_sql_guard``): parse-based SQL policy — read-only,
  fully-qualified declared relations only.
- ``output_guardrails`` (``evidence_gate``): an ``answered`` payload whose
  claims cite no declared source is vetoed before it can be published.

Identity is the framework default: both tools run as the calling user (OBO),
so Unity Catalog grants decide what the answer may read. Inspired by the
Player Insights Agent's answer contract.
"""
from __future__ import annotations

import os

from apx_agent import Agent, genie_tool, sql_tool

from evidence import Synthesis, evidence_gate, make_sql_guard

# Set these in .env (local) or databricks.yml env (deployed). The defaults are
# placeholders that make the module importable for tests and doctor.
_PLACEHOLDER_WAREHOUSE_ID = "0000000000000000"
_DEFAULT_CATALOG = "main"
_DEFAULT_SCHEMA = "evidence_demo"

WAREHOUSE_ID = os.environ.get("EVIDENCE_WAREHOUSE_ID", _PLACEHOLDER_WAREHOUSE_ID)
# Optional: None (unset) or empty means SQL-only — documented in .env.example.
GENIE_SPACE_ID = os.environ.get("EVIDENCE_GENIE_SPACE_ID")
CATALOG = os.environ.get("EVIDENCE_CATALOG", _DEFAULT_CATALOG)
SCHEMA = os.environ.get("EVIDENCE_SCHEMA", _DEFAULT_SCHEMA)

ALLOWED_RELATIONS = {
    f"{CATALOG}.{SCHEMA}.players",
    f"{CATALOG}.{SCHEMA}.game_stats",
}

tools = [
    sql_tool(
        warehouse_id=WAREHOUSE_ID,
        description=(
            "Run a read-only SELECT against the players dataset "
            f"({', '.join(sorted(ALLOWED_RELATIONS))}) and return the rows. "
            "Use fully-qualified table names. The query runs as the calling "
            "user, so Unity Catalog grants apply."
        ),
    ),
]
if GENIE_SPACE_ID:
    tools.append(genie_tool(GENIE_SPACE_ID))

agent = Agent(
    tools=tools,
    instructions=(
        f"You are a governed analytics assistant for the players dataset ({CATALOG}.{SCHEMA}). "
        "Answer only what the data supports: run SQL with fully-qualified table names, then "
        "answer with the Synthesis contract — takeaways, findings (each citing a declared "
        "source), figures, the exact SQL you ran, and caveats. If the data cannot support a "
        "safe answer, answer with status='refused' and a typed refusal; if the question is "
        "ambiguous, status='clarify'. Never present an unsupported claim as an answer."
    ),
    output_schema=Synthesis,
    output_guardrails=[evidence_gate],
    before_tool=make_sql_guard(ALLOWED_RELATIONS),
    max_iterations=8,
)

agent.configure(
    description=(
        "Evidence-gated analytics: answers carry takeaways, findings, figures, sources, "
        "executed SQL and caveats — or a typed refusal. Inspired by the Player Insights Agent."
    ),
)
