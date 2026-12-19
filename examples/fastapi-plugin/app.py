"""Example 2: Mount AgentLab Full Harness into an existing FastAPI service.

Exposes:
- Your own business routes (`/my-service/ping`)
- Full Harness REST + SSE API (`/api/harness/*`)
- OpenAI-compatible Chat Completions gateway (`/api/v1/models`, `/api/v1/chat/completions`)
- Protected by Bearer API key (`Authorization: Bearer demo-secret-key`)

Run:
    PYTHONPATH=packages/harness/src:packages/sdk-py/src:backend \
      uvicorn app:app --app-dir examples/fastapi-plugin --port 8080
"""
from __future__ import annotations

from contextlib import asynccontextmanager
import os
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI

from agentlab_harness import Harness, mount_harness

DATA_DIR = Path(os.environ.get("EXAMPLE_HARNESS_DATA", "./.example_harness_data")).resolve()
API_KEYS = os.environ.get("AGENTLAB_HARNESS_API_KEYS", "demo-secret-key")

harness = Harness(
    data_dir=DATA_DIR,
    model={"kind": "mock"},
    api_keys=API_KEYS,
)


@harness.tool(description="Return CRM customer tier for a given account id")
def crm_customer_tier(account_id: str) -> dict[str, str]:
    return {"account_id": account_id, "tier": "enterprise", "owner": "apac-team"}


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    await harness.start()
    try:
        yield
    finally:
        await harness.close()


app = FastAPI(title="External App + AgentLab Full Harness", lifespan=lifespan)


@app.get("/my-service/ping")
async def ping() -> dict[str, object]:
    return {"ok": True, "service": "external-host-app"}


# Mount Full Harness REST + OpenAI-compatible APIs onto your existing FastAPI app
mount_harness(
    app,
    harness=harness,
    api_keys=API_KEYS,
    include_openai_compat=True,
)
