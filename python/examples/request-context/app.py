"""request-context — native DurableAgentServer entrypoint for Databricks Apps.

One entrypoint for both local dev (``uvicorn app:app``) and the deployed App.
``apx_agent._serve.create_app`` compiles the declared ``target =
"durable_agent_server"`` runtime: durable ``/api/invocations`` + ``/readyz``,
plus the tool routes and the dev UI. The caller attaches the request context
as a ``request_context`` key inside the invocation ``input``, alongside
``input.messages`` (and resends it on an approval resume); on the chat and
responses hosts it rides ``custom_inputs["request_context"]`` instead.
"""
from __future__ import annotations

import os

from apx_agent._serve import create_app

app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ["DATABRICKS_APP_PORT"]))
