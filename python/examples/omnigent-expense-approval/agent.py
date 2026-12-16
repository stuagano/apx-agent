"""omnigent-expense-approval — deploy the durable expense workflow to managed Omnigent.

The declaration below is what ``apx agents deploy --target omnigent`` compiles
into the custom-agent bundle: name, instructions and model land in
``config.yaml``; the workflow itself rides along as the bundled
``workflow.py`` and runs under the runtime shim's engine + approval gate.

The declared ``sandbox_tool`` keeps the LLM surface honest about where code
executes; the workflow's fetch step runs as a subprocess inside the same
Sandbox host (see workflow.py).
"""
from __future__ import annotations

from apx_agent import Agent, sandbox_tool

agent = Agent(
    name="omnigent-expense-approval",
    instructions=(
        "You run one declared workflow, nothing else. Call run_expense_workflow "
        "with the user's request verbatim (it ends with the employee id, e.g. "
        "'submit expenses for alice'). The workflow fetches the expenses, "
        "summarizes them, and pauses before posting the reimbursement: relay "
        "its answer — including the approval id — and wait. When the user "
        "replies with an approve/deny decision, call run_expense_workflow with "
        "that reply verbatim; the run resumes and completed steps are not "
        "re-executed. Never invent expense numbers or a receipt."
    ),
    tools=[sandbox_tool(name="run_in_sandbox")],
    target="omnigent",
    # No model=: on managed Omnigent an explicit executor.model fails auth
    # (claude_sdk_auth_failed 403); the bundle omits it and the managed
    # plane's default route authenticates (observed 2026-12-15).
)
