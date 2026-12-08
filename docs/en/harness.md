English | [Simplified Chinese](../zh-CN/harness.md)

# Full Harness Architecture and Guide

On the `feat/full-harness` branch, AgentLab provides an OpenCode-style **headless core and multi-surface Full Harness** centered on **grounded data sources, queryable semantics, and end-to-end verifiable provenance**. Internally, it powers the native Web business sections (Ask Data `/chat`, Data & Ontology `/data/ontology`, Calibers `/ledger/calibers`, Studio `/studio`, and Runs `/runs`) without adding a duplicate sidebar island; externally, it exposes the same deterministic runtime via CLI, interactive TUI, Python/TypeScript SDKs, and MCP.

---

## 1. Multi-Package Workspace Layout (`packages/`)

```text
/
├── agentlab                      # Root CLI / TUI launcher
├── agentlab.example.json         # Declarative workspace config template (Git-versionable)
├── pnpm-workspace.yaml           # Frontend and TypeScript SDK workspace manifest
├── packages/
│   ├── harness/                  # Core runtime package (`agentlab-harness`) — 10 orthogonal subsystems:
│   │   └── src/agentlab_harness/
│   │       ├── config/           # 1. Workspace config discovery and `.agentlab/{calibers,catalog,ontology,workflows}` sync
│   │       ├── bus/              # 2. Typed Pub/Sub event bus with session history replay
│   │       ├── permission/       # 3. Unified `allow / ask / deny` policy engine and interactive approval broker
│   │       ├── diagnostics/      # 4. Epistemic & Causal LSP (catalog SQL check, empty-range probe, caliber proof, spurious-event gate)
│   │       ├── tool/             # 5. Six-domain first-class toolpack (datasource, catalog, caliber, ontology, analysis/attribution, workflow)
│   │       ├── agent/            # 6. Multi-mode primary loops (`governed / explore / architect`) and subagents (including `@investigator`)
│   │       ├── session/          # 7. Stateful sessions, live Evidence Ledger (`Q / A / M / AT`), forking, and DAG workflow solidification
│   │       ├── snapshot/         # 8. SHA-256 content-addressed sealing, tamper verification, and offline `bundle.html` / `proof.json`
│   │       ├── attribution/      # 9. Object-relation-event 4-stage autonomous attribution and cross-source control-group enrichment engine
│   │       ├── server/           # 10a. Headless Daemon (`/api/harness/*` REST + SSE) and `/api/mcp` protocol bridge
│   │       └── cli/              # 10b. `agentlab` command-line interface
│   ├── sdk-py/                   # Python SDK (`agentlab-sdk`) supporting remote daemon and zero-port embedded ASGI modes
│   ├── sdk-ts/                   # TypeScript SDK (`@agentlab/sdk`) shared by Web and external TS agents
│   ├── tui/                      # Interactive Terminal UI (`agentlab-tui`)
│   └── web/                      # Web section mapping notes (unified into `/chat`, `/data/ontology`, `/ledger/calibers`, `/studio`, `/runs`)
└── backend/app/harness/          # Seamless FastAPI router bridge
```

---

## 2. Quick Start (CLI and Interactive TUI)

### Initialize a Declarative Workspace
```bash
./agentlab init --name my-data-workspace
```
Creates `agentlab.json` and `.agentlab/{calibers,catalog,ontology,workflows}` for Git-versioned OSI JSON / dbt MetricFlow YAML metrics, ontology relations, and solidified workflows.

### Launch the Interactive Terminal UI
```bash
./agentlab tui -m governed
```
Built-in slash commands:
- `/mode <governed|explore|architect>`: Switch between governed issuance, fast exploration, and architecture modes
- `/evidence [Q1|AT1]`: List the session Evidence Ledger or drill down into SQL, SHA-256 hashes, cell snapshots, and sealed attribution trees
- `/investigator [metric_key]`: Run `@investigator` for 4-stage autonomous anomaly attribution and multi-hop topology drill-down
- `/ontology`: Inspect confirmed entity relations, event bindings, metric causal links, and pending candidates
- `/blind`: Run `@blind-recompute` for double-blind independent SQL recomputation and AST equivalence reconciliation
- `/adversary`: Run `@adversary` for adversarial peer review of filters and date coverage
- `/solidify <name>`: Compile proven session queries (including attribution funnel steps) into a governed DAG workflow with caliber cards and issuance contracts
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

### Ontology Auto-Discovery and Autonomous Attribution CLI
```bash
./agentlab ontology inspect
./agentlab ontology discover
./agentlab ontology review --subject entity --key store --kind relation --item-id <item_id> --status confirmed
./agentlab attribute paid_gmv --mode governed --hops 2 --json
```

---

## 3. Object-Relation-Event Autonomous Attribution Layer

### Model-Assisted Discovery, Read-Only SQL Probes, and Human Confirmation
The attribution layer extends `CanonicalEntity` and `SemanticMetric` with `ontology_discover`, scanning synced datasource catalogs and governed metrics to generate `proposed` candidates backed by empirical read-only SQL `probe_evidence`:
- **Entity Relations (`relations`)**: Measures join hit rates, empirical bidirectional cardinality (`1:1 / N:1 / 1:N / M:N`), and `fanout_risk`.
- **Discrete Event Stream Bindings (`event_bindings`)**: Detects timestamp, entity foreign-key, and event-type columns while automatically excluding masked PII fields and sampling top event frequencies.
- **Metric Factor DAG and Upstream Drivers (`SemanticMetric.links`)**: Evaluates multiplicative or ratio factor arithmetic closure residuals (`closure_max_rel_err`) and links cross-source leading/lagged `upstream_driver` metrics.

In `governed` mode, `proposed` topology candidates must be human-confirmed (`confirmed / verified`) before participating in multi-hop attribution or formal issuance; `explore` mode allows provisional traversal with explicit unconfirmed-topology warnings.

### Four-Stage Deterministic Funnel and Causal Epistemic Gate
`attribution_investigate` and `@investigator` converge deterministically across four stages and seal content-addressed `AT1..ATn` attribution tree artifacts:
- **L0 Anomaly Gate (`analysis_baseline`)**: Applies a `1.4826 * MAD` robust baseline with incomplete-period protection to halt early on normal fluctuations; regular daily trend queries also emit a lightweight `anomaly.detected` suggestion when a shock is detected.
- **L1 Factor DAG Decomposition (`analysis_decompose`)**: Runs logarithmic mean Divisia index (LMDI) or symmetric ratio decomposition along confirmed factor edges, pruning low-share healthy branches to isolate the primary leaf metric.
- **L2 Multi-Dimensional Entity Localization (`analysis_rca`)**: Ranks explanatory power and surprise to isolate the anomalous entity cohort (`S_anom`) alongside a disjoint healthy control cohort (`S_ctrl`).
- **L3 Cross-Source 1-2 Hop Traversal and Control-Group Event Enrichment (`analysis_differ` / `analysis_cochange`)**: Executes inline read-only `WITH` CTEs within a datasource and pushes bounded cohorts across datasources via `CanonicalEntity.translate_entity_value`; builds distinct-entity `2x2` contingency tables with Fisher exact tests and Holm step-down correction to prune global background noise events (`pruned_background_events`) and fetch PII-masked samples only for enriched events.
- **L4 Attribution Tree Sealing and Spurious-Claim Interception**: Epistemic LSP rules `attribution.spurious_event_claim` and `attribution.unconfirmed_topology_claim` deterministically block narratives that blame pruned background events or present unconfirmed topology candidates as established facts, triggering bounded auto-repair in `governed` mode.

---

## 4. Python SDK and External MCP Integration

### Python SDK (Embedded or Remote)
```python
from agentlab_sdk import AsyncHarnessClient

async with AsyncHarnessClient.embedded() as client:
    discovered = await client.discover_ontology()
    session = await client.create_session(mode="governed")
    attr = await client.attribute(session["id"], "paid_gmv", max_object_hops=2)
    turn = await client.run_turn(session["id"], "@investigator attribute paid_gmv anomaly")
    blind = await client.run_subagent(session["id"], "blind-recompute")
    wf = await client.solidify(session["id"], name="Governed Paid Revenue Attribution")
    verified = await client.verify(session["id"])
```

### External Agent MCP Primitives (`POST /api/mcp`)
External MCP clients (such as Claude Code, Cursor, or Codex) can connect to `/api/mcp` and invoke:
- `harness_open_session`
- `harness_query_grounded` (returns `Q1` snapshot handle, `[[v:Q1.r0.col]]` citation hints, and Epistemic LSP diagnostics)
- `harness_prove_caliber` (formal AST equivalence proof)
- `harness_ontology_inspect` and `harness_ontology_discover` (inspect and auto-discover entity relations, event streams, and metric causal links)
- `harness_attribution_investigate` (execute L0-L3 cross-source funnel attribution and return sealed `ATn` attribution trees with citation handles)
- `harness_verify_draft` (intercepts bare numbers, unbound claims, and spurious event attributions, returning three-tier issuance verdicts and repair prompts)
- `harness_solidify_workflow`
- `harness_verify_seal`
