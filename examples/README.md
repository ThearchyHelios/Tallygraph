# AgentLab Full Harness Integration Examples

Four ready-to-run templates showing how to embed or consume AgentLab Full Harness from external projects:

| Example | Use Case | Entry File |
| :--- | :--- | :--- |
| **1. Python Embedded Runtime** | Embed `Harness` directly in any Python service, register custom `@harness.tool` & `@harness.hook`, attach SQLite/SQL databases, run governed queries, verify SHA-256 seals | [python-embedded/main.py](python-embedded/main.py) |
| **2. FastAPI Plugin Mount** | Mount Full Harness REST + OpenAI-compatible `/api/v1/*` APIs onto an existing FastAPI application with Bearer API Key protection | [fastapi-plugin/app.py](fastapi-plugin/app.py) |
| **3. External TypeScript / Node.js Client** | Call Harness REST/SSE & OpenAI-compatible APIs via `@agentlab/sdk` using `AGENTLAB_API_KEY` | [external-api-ts/index.ts](external-api-ts/index.ts) |
| **4. MCP Client Config (Claude / Cursor / Windsurf)** | Connect external AI coding/agent tools to AgentLab via Streamable HTTP (`/api/mcp`) or stdio (`agentlab mcp-stdio`) | [mcp-client-config.json](mcp-client-config.json) |
| **5. Enterprise Decision Intelligence Demo** | End-to-end 7-stage deterministic decision evaluation, bounded simulation, soft resource contention, TOCTOU stale diff, policy replay & event triggers | [decision_intelligence_demo.py](decision_intelligence_demo.py) |

## Quick Scaffold for New Projects

Generate a fresh project skeleton directly from the CLI:

```bash
./agentlab scaffold ./my-analytics-agent --lang python
./agentlab scaffold ./my-ts-consumer --lang ts
```
