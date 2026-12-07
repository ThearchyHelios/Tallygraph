English | [Simplified Chinese](../zh-CN/harness.md)

# Full Harness Architecture and Guide

On the `feat/full-harness` branch, AgentLab provides an OpenCode-style **client-server multi-surface Full Harness** centered on **grounded data sources, queryable semantics, and end-to-end verifiable provenance**. It unifies workflow orchestration, verifiable numbers, governed calibers, and the data catalog into a headless runtime accessible via CLI, interactive TUI, Python/TypeScript SDKs, MCP, and the Web Workbench.

---

## 1. Multi-Package Workspace Layout (`packages/`)

```text
/
├── agentlab                      # Root CLI / TUI launcher
├── agentlab.example.json         # Declarative workspace config template (Git-versionable)
├── pnpm-workspace.yaml           # Frontend and TypeScript SDK workspace manifest
├── packages/
│   ├── harness/                  # Core runtime package (`agentlab-harness`) — 9 orthogonal subsystems:
│   │   └── src/agentlab_harness/
│   │       ├── config/           # 1. Workspace config discovery and `.agentlab/{calibers,catalog,workflows}` sync
│   │       ├── bus/              # 2. Typed Pub/Sub event bus with session history replay
│   │       ├── permission/       # 3. Unified `allow / ask / deny` policy engine and interactive approval broker
│   │       ├── diagnostics/      # 4. Epistemic LSP (7-class catalog SQL check, empty-range probe, caliber equivalence, citation repair)
│   │       ├── tool/             # 5. Five-domain first-class toolpack (datasource, catalog, caliber, analysis, workflow)
│   │       ├── agent/            # 6. Multi-mode primary loops (`governed / explore / architect`) and verification subagents
│   │       ├── session/          # 7. Stateful sessions, live Evidence Ledger (`Q / A / M`), forking, and DAG workflow solidification
│   │       ├── snapshot/         # 8. SHA-256 content-addressed sealing, tamper verification, and offline `bundle.html` / `proof.json`
│   │       ├── server/           # 9a. Headless Daemon (`/api/harness/*` REST + SSE) and `/api/mcp` protocol bridge
│   │       └── cli/              # 9b. `agentlab` command-line interface
│   ├── sdk-py/                   # Python SDK (`agentlab-sdk`) supporting remote daemon and zero-port embedded ASGI modes
│   ├── sdk-ts/                   # TypeScript SDK (`@agentlab/sdk`) shared by Web and external TS agents
│   ├── tui/                      # Interactive Terminal UI (`agentlab-tui`)
│   └── web/                      # Web Workbench notes (implemented in `frontend/src/pages/harness/HarnessPage.tsx` at `/harness`)
└── backend/app/harness/          # Seamless FastAPI router bridge
```

---

## 2. Quick Start (CLI and Interactive TUI)

### Initialize a Declarative Workspace
```bash
./agentlab init --name my-data-workspace
```
Creates `agentlab.json` and `.agentlab/{calibers,catalog,workflows}` for Git-versioned OSI JSON / dbt MetricFlow YAML metrics and solidified workflows.

### Launch the Interactive Terminal UI
```bash
./agentlab tui -m governed
```
Built-in slash commands:
- `/mode <governed|explore|architect>`: Switch between governed issuance, fast exploration, and architecture modes
- `/evidence [Q1]`: List the session Evidence Ledger or drill down into SQL, SHA-256 hashes, and cell snapshots
- `/blind`: Run `@blind-recompute` for double-blind independent SQL recomputation and AST equivalence reconciliation
- `/adversary`: Run `@adversary` for adversarial peer review of filters and date coverage
- `/solidify <name>`: Compile proven session queries into an immutable-ready governed DAG workflow with caliber cards and issuance contracts
- `/verify` and `/bundle report.bundle.html`: Verify SHA-256 manifest integrity and export a zero-dependency offline verifiable HTML report

### Headless Execution and CI Sealing
```bash
./agentlab run "Summarize paid order revenue by region" \
  --mode governed \
  --solidify "Regional Revenue Report" \
  --bundle ./daily-report.bundle.html \
  --proof ./daily-report.proof.json \
  --json
```

### Static Epistemic Diagnostics and Caliber Equivalence Proofs
```bash
./agentlab catalog check-sql <datasource> "SELECT SUM(amount) FROM orders"
./agentlab caliber prove "SELECT SUM(amount) FROM orders WHERE status = 'paid'" --metric paid_gmv
./agentlab caliber export --format metricflow_yaml
```

---

## 3. Python SDK and External MCP Integration

### Python SDK (Embedded or Remote)
```python
from agentlab_sdk import AsyncHarnessClient

async with AsyncHarnessClient.embedded() as client:
    session = await client.create_session(mode="governed")
    turn = await client.run_turn(session["id"], "Summarize paid orders")
    blind = await client.run_subagent(session["id"], "blind-recompute")
    wf = await client.solidify(session["id"], name="Governed Paid Orders")
    verified = await client.verify(session["id"])
```

### External Agent MCP Primitives (`POST /api/mcp`)
External MCP clients (such as Claude Code, Cursor, or Codex) can connect to `/api/mcp` and invoke:
- `harness_open_session`
- `harness_query_grounded` (returns `Q1` snapshot handle, `[[v:Q1.r0.col]]` citation hints, and Epistemic LSP diagnostics)
- `harness_prove_caliber` (formal AST equivalence proof)
- `harness_verify_draft` (intercepts bare numbers and unbound claims, returning three-tier issuance verdicts and repair prompts)
- `harness_solidify_workflow`
- `harness_verify_seal`
