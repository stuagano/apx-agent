"""composition-registry example — a multi-agent app declared as data.

The whole composition lives in ``registry.json`` plus the prompt files under
``prompts/``; this module declares no agent classes. Adding an agent is a new
registry entry and a new prompt file. Run locally with
``DATABRICKS_APP_PORT=8000 uvicorn app:app``.
"""
from __future__ import annotations

import os
from pathlib import Path

from apx_agent import build_from_registry, create_app

agents = build_from_registry(Path(__file__).parent / "registry.json")

app = create_app(agents["pipeline"])


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ["DATABRICKS_APP_PORT"]))
