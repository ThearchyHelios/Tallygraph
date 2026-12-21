English | [Simplified Chinese](../zh-CN/harness.md)

# Full Harness Architecture, External APIs & Embedding Guide

AgentLab ships a complete, embeddable **Full Harness runtime** built around **"grounded data sources; inspectable semantics and provenance."** It packages governed SQL execution, Epistemic & Causal LSP diagnostics, L0–L3 autonomous attribution, DAG workflow solidification, and SHA-256 cryptographic sealing into a deterministic framework that:
- Powers the built-in Web workbench seamlessly across existing workspaces (Ask Data, Data & Business Ontology, Calibers, Workflows, Runs, Settings → Access Keys / Runtime);
- Exposes first-class external APIs (REST + SSE, OpenAI-compatible `/api/v1/*`, MCP Streamable HTTP & `mcp-stdio`, A2A, and HMAC-SHA256 outbound webhooks) behind scoped Access Keys;
- Embeds cleanly into external Python, FastAPI, and TypeScript projects in minutes via `Harness`, `create_harness_app()`, `mount_harness()`, `@harness.tool`, `@harness.hook`, `agentlab-sdk`, and `@agentlab/sdk`. For extending this runtime as a headless Enterprise Decision Intelligence kernel (including vertical solver engineering and role-oriented Decision UI specs), see [Enterprise Decision Intelligence Extension Architecture](./decision-intelligence.md).

---

## 1. Architecture & `packages/` Layout

- `packages/harness` (`agentlab_harness`): 12 orthogonal modules — `config`, `bus`, `permission`, `diagnostics`, `tool`, `agent`, `session`, `snapshot`, `attribution`, `webhooks`, `plugin`, `runtime`, plus `server` (REST/SSE/OpenAI-compat/MCP bridge) and `cli`.
- `packages/sdk-py` (`agentlab_sdk`): Async (`AsyncHarnessClient`) and sync (`HarnessClient`) clients with Bearer `api_key` auth, retry backoff, namespaced resources, and zero-port `embedded()` transport.
- `packages/sdk-ts` (`@agentlab/sdk`): Compiled ESM JS + `.d.ts` TypeScript client (`pnpm --dir packages/sdk-ts build`) with typed `HarnessApiError`, Bearer `apiKey`, retries, SSE streaming, webhooks, and OpenAI-compat helpers.
- `packages/tui` (`agentlab_tui`): Interactive terminal UI with live streaming, interactive permission prompts, evidence drill-down, and 18+ slash commands.
- `examples/`: Runnable starters for embedded Python, FastAPI plugin mounting, external TypeScript/Node.js, and MCP client config.

---

## 2. Embed AgentLab Harness in Your Own Project

### Embedded Python Runtime (Zero Port)
```python
import asyncio
from agentlab_harness import Harness

async def main() -> None:
    async with Harness(
        workspace="./my_project",
        data_dir="./.harness_data",
        model={
            "kind": "openai_compatible",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
            "api_key_env": "DEEPSEEK_API_KEY",
        },
    ) as harness:
        await harness.register_sqlite("sales", "./sales.sqlite")

        @harness.tool(description="Look up SLA budget for a region", record_evidence=True)
        def region_budget(region: str) -> dict:
            return {"region": region, "budget_usd": 2500.0}

        turn = await harness.ask("Summarize paid orders in sales", mode="governed")
        verify = await harness.verify(turn["session_id"])
        print(turn["tier"], verify["ok"], turn["answer"])

asyncio.run(main())
```
See [`examples/python-embedded/main.py`](../../examples/python-embedded/main.py).

### Mount into an Existing FastAPI App or Run Standalone
```python
from fastapi import FastAPI
from agentlab_harness import Harness, create_harness_app, mount_harness

# Option A: Standalone Headless ASGI Service
standalone = create_harness_app(
    workspace="./my_project",
    data_dir="./.harness_data",
    api_keys=["my-secret-key"],
    include_openai_compat=True,
    include_mcp=True,
    include_a2a=True,
)

# Option B: Mount into your own FastAPI application
app = FastAPI()
harness = Harness(data_dir="./.harness_data", api_keys=["my-secret-key"])
mount_harness(app, harness=harness, api_keys=["my-secret-key"], include_openai_compat=True)
```
See [`examples/fastapi-plugin/app.py`](../../examples/fastapi-plugin/app.py).

### Scaffold a New External Project
```bash
./agentlab scaffold ./my-analytics-agent --lang python
./agentlab scaffold ./my-ts-consumer --lang ts
```

---

## 3. External APIs & Open Protocols

When authentication is enabled, issue an Access Key (`Authorization: Bearer agl_...`) under **Settings → Access Keys** with the needed opt-in scopes:
- `harness.read`: Read-only access to status, capabilities, sessions, evidence, tools, datasources summary, calibers, ontology, webhooks, and SHA-256 verification/proofs.
- `harness.run`: Create/manage sessions, run turns/queries/tools/subagents/attribution, solidify workflows, run SQL/draft diagnostics, and manage webhooks.
- `protocols.use`: Access OpenAI-compatible `/api/v1/*`, MCP `/api/mcp`, and A2A `/api/a2a`.

### OpenAI-Compatible Gateway (`/api/v1/*`)
Point any OpenAI SDK, LangChain, LlamaIndex, or Dify client to `<host>/api/v1`:
- Models (`GET /api/v1/models`): `agentlab-harness-governed`, `agentlab-harness-explore`, `agentlab-harness-architect`, `agentlab-harness-investigator`.
- Chat Completions (`POST /api/v1/chat/completions`): Supports both JSON and `stream: true` SSE (`[DONE]`), attaching `x_agentlab` provenance metadata (`session_id`, `run_id`, `tier`, `manifest_hash`, `proof_url`, `bundle_url`) and `X-Harness-*` headers.

### Full Harness REST, SSE & Outbound Webhooks (`/api/harness/*`)
- Introspection & sessions: `GET /api/harness/status | /capabilities`, `POST/GET /sessions`, `GET/PATCH/DELETE /sessions/{id}`, `POST /fork | /cancel | /compact | /turns | /query | /tools/{name} | /subagents/{name} | /attribute | /solidify`, `GET /events | /evidence | /export | /verify | /bundle.html | /proof.json`, and `POST /sessions/import`.
- Run verification & domain tools: `GET /api/harness/runs/{run_id}/verify | /proof.json | /bundle.html`, `GET /tools | /permissions`, `GET/POST /datasources`, `GET /calibers`, `POST /calibers/prove`, `GET /calibers/export`, `GET /workflows`, `POST /workflows/{id}/lint | /run`, `GET /ontology`, `POST /ontology/discover | /review`, `POST /diagnostics/sql | /draft`.
- Outbound webhooks (`GET/POST /api/harness/webhooks`, `DELETE /webhooks/{id}`, `GET /webhooks/{id}/deliveries`): Subscribe to `turn.completed`, `session.sealed`, `anomaly.detected`, `permission.asked`, or `*` with `X-AgentLab-Signature: sha256=<hmac-sha256>` signing and exponential backoff retries.

### MCP (Streamable HTTP & stdio) and A2A
- **MCP HTTP** (`/api/mcp`): Exposes 15 `harness_*` tools, 4 workflow prompt templates (`prompts/list`, `prompts/get`), and `agentlab://harness/status` & `agentlab://harness/ontology` resources.
- **MCP stdio**: Run `./agentlab mcp-stdio` for Claude Desktop / Cursor / Windsurf (see [`examples/mcp-client-config.json`](../../examples/mcp-client-config.json)).
- **A2A** (`/.well-known/agent.json`, `POST /api/a2a`): Exposes `harness:governed`, `harness:explore`, `harness:attribute`, and `harness:verify` skills.

---

## 4. Python SDK, TypeScript SDK, CLI & TUI

### Python SDK (`AsyncHarnessClient` & `HarnessClient`)
```python
from agentlab_sdk import HarnessClient

with HarnessClient("http://127.0.0.1:8000", api_key="agl_...") as client:
    turn = client.ask("Summarize paid revenue by region", mode="governed")
    seal = client.verify(turn["session_id"])
    print(turn["tier"], seal["ok"])
```

### TypeScript SDK (`@agentlab/sdk`)
Run `pnpm --dir packages/sdk-ts build` to emit `dist/index.js` + `dist/index.d.ts` for Node.js 18+, Edge, and browsers:
```ts
import { createHarnessClient } from '@agentlab/sdk'

const client = createHarnessClient({ baseUrl: 'http://127.0.0.1:8000', apiKey: process.env.AGENTLAB_API_KEY })
const turn = await client.ask('Summarize core metrics', { mode: 'governed' })
const seal = await client.sessions.verify(turn.session_id)
```

### CLI & TUI Quick Reference
```bash
./agentlab doctor                                        # Check workspace, DB, tools, datasources, calibers
./agentlab init --name my-workspace                      # Create agentlab.json & .agentlab/
./agentlab workspace sync && ./agentlab workspace export # Bidirectional sync with .agentlab/
./agentlab run "Check total sales" --mode governed --bundle ./report.html --proof ./proof.json
./agentlab tui -m governed                               # Launch interactive TUI
./agentlab mcp-stdio                                     # Start stdio MCP server
./agentlab serve --host 0.0.0.0 --port 8000              # Start headless daemon
```
