English | [Simplified Chinese](../zh-CN/decision-intelligence.md)

# Enterprise Decision Intelligence Architecture and Integration Guide

> This document defines the **canonical layered architecture, dependency-inversion contracts, two honest decision paths, API schemas, and standalone embedding guide** for the AgentLab Full Harness Enterprise Decision Intelligence subsystem (`agentlab_harness.decision`).

---

## Layered Architecture and Pure Kernel Boundary

The decision subsystem follows a strict **Ports & Adapters (Dependency Inversion)** boundary so that `packages/harness/src/agentlab_harness/decision/` maintains **zero `app.*` imports**. It runs both inside the AgentLab platform and standalone in any external Python or FastAPI project:

```text
+-------------------------------------------------------------------------+
|                 Host Platform / External Project Adapters               |
|  AgentLab Platform (backend/app/decision/):                             |
|   - PlatformFactSource / PlatformCatalogPort (metrics, SQL, ontology)   |
|   - PlatformLLMPort (configured providers + 128K budget fallback)       |
|   - DatabaseDecisionRepository (SQLite / PostgreSQL 3-table store)      |
|   - PlatformJobRunner (reuses /api/jobs background job center)          |
|   - PlatformApprovalPort (inbox TaskCard approval + SHA-256 sealing)    |
|  Standalone Local Mode (decision/adapters/local.py):                    |
|   - build_local_ports(storage_dir=...) zero DB, zero platform imports   |
+------------------------------------+------------------------------------+
                                     | 6 Protocol Ports (DecisionPorts)
+------------------------------------v------------------------------------+
|        Pure Decision Kernel (packages/harness/.../decision/)            |
|                                                                         |
|  1. Unified Intake (intake.py): 1 LLM call, zero regex blocking         |
|  2. Path A Explore (explore.py): measured vs assumption, tornado, BE    |
|  3. Unified Model (model.py + models/builtin/ + executors/ + solvers/)  |
|  4. Path B Governed (governed.py + approval.py): 7 stages & 6 checks    |
|  5. Router Factory (api.py): build_router(ports_factory) (~12 routes)   |
|  6. Experimental Quarantine (experimental/): disabled by default        |
+-------------------------------------------------------------------------+
```

### Six Dependency-Inversion Ports (`DecisionPorts`)

Every host platform capability is injected through six `typing.Protocol` interfaces declared in [`ports.py`](../../packages/harness/src/agentlab_harness/decision/ports.py):

| Port Protocol | Responsibility | AgentLab Platform Adapter | Standalone Local Adapter |
| :--- | :--- | :--- | :--- |
| `FactSource` | Resolves `metric://`, `sql://`, `entity://`, `caliber://` facts and Ask-Data turns | `PlatformFactSource` | `LocalFactSource` |
| `CatalogPort` | Lists semantic metrics, entities, and historical metric statistics | `PlatformCatalogPort` | `LocalCatalogPort` |
| `LLMPort` | Structured JSON inference for intake classification and worksheet drafting | `PlatformLLMPort` | `NullLLMPort` / `CallableLLMPort` |
| `DecisionRepository` | Persists governed models, decision records, and worksheets | `DatabaseDecisionRepository` | `FileDecisionRepository` |
| `JobRunner` | Runs long-running governed evaluations asynchronously with progress | `PlatformJobRunner` | `AsyncioJobRunner` |
| `ApprovalPort` | Dispatches human approval tasks, SHA-256 sealing, and experimental actions | `PlatformApprovalPort` | `LocalApprovalPort` |

### Core Architectural Guardrails

1. **Separation of Computation and Reasoning**: Every arithmetic calculation, hard-constraint check, sensitivity sweep, and optimization step executes deterministically via the AST formula engine ([`executors/formula.py`](../../packages/harness/src/agentlab_harness/decision/executors/formula.py)) or registered Python solvers ([`solvers/registry.py`](../../packages/harness/src/agentlab_harness/decision/solvers/registry.py)). LLMs never fabricate numbers.
2. **Strict Measured vs. Assumption Provenance**: Values grounded from queries or semantic metrics carry `provenance="measured"`, while AI suggestions or manual exploratory edits carry `provenance="assumption"`. Dimensional consistency checks reject cross-unit additions.
3. **Single Approval Surface**: Human approval happens exclusively in the platform Inbox (`TaskCard`). The decision detail page submits approval tasks and links directly to the inbox rather than duplicating approval forms.
4. **Experimental Quarantine**: Scarce-resource soft reservations, event triggers, policy replay, and multi-step write-back live in `decision/experimental/` and remain hidden unless `AGENTLAB_DECISION_EXPERIMENTAL=1` is explicitly set.

---

## Unified Intake and Two Honest Paths

Instead of forcing open-ended goals into rigid manufacturing templates or heavyweight approval flows, the system exposes **one unified intake** routing into **two honest execution paths**:

### Unified Intake and Problem-Shape Routing (`POST /api/decisions/intake`)

[`intake.py`](../../packages/harness/src/agentlab_harness/decision/intake.py) makes a **single LLM call** to classify `intent`, `problem_shape`, and published model matching:

| `problem_shape` | Example Requests | Routing & Honest Behavior |
| :--- | :--- | :--- |
| `compare_options` | Production capacity gap (overtime vs. outsource vs. delay), maintenance trade-off, footfall/pricing growth | Routes matched models to **Path B** (returns `uncovered_actions` when user-proposed actions are missing from the matched model, with one-click switch to worksheet); open goals to **Path A Worksheet**; pure lookups to `not_decision` suggestions |
| `combinatorial` | Multi-order multi-line scheduling, shift rostering, cutting-stock optimization | Routes matched solver models to **Path B**; **when no solver is registered, returns `solver_available=false` with a fixed truthful server-side notice** instead of faking a global optimum with 3 options, offering an opt-in downgrade with a permanent non-optimal banner |
| `diagnostic` | Why did yield drop? Why did footfall decline? | Routes to `not_decision` diagnostic card with a direct link to Ask-Data root-cause attribution |
| `realtime_control` | Millisecond/minute closed-loop process control, PLC setpoints | Refuses honestly as L4 real-time control better handled by MES/APC/SCADA |

When no LLM is configured or a call fails, the intake uses **zero regex blocking** and defaults cleanly to `intent="open_goal"`, `problem_shape="compare_options"`.

### Path A: Domain-Agnostic Hypothesis Worksheet (Objectives & Constraints First)

Built for manufacturing, supply chain, service operations, and commercial decisions ([`explore.py`](../../packages/harness/src/agentlab_harness/decision/explore.py)):

- **Explicit Objectives & Hard Constraints**: Every worksheet declares `objectives[]` (metric key, unit, `maximize` / `minimize` direction, weight) and `hard_constraints[]` (AST boolean expressions such as `line_utilization <= 1.0`). Currency is only one possible unit. Infeasible options are vetoed and never marked winner. Multi-objective worksheets support live toggling between **weighted normalized sum** and **lexicographic (primary-first)** ranking alongside the Pareto frontier (`pareto_option_ids`).
- **Strict Provenance, Visible Levers & Pros/Cons**: Query and semantic-metric parameters carry `provenance="measured"` (non-ASCII column names map deterministically to valid identifiers like `measured_1`, and unreferenced measured parameters are listed separately instead of dead zero-spread sliders). Each option displays its key levers (`levers` + `lever_meta`) and explicit `pros` / `cons`.
- **Consistent Sensitivity & Rank-Flip Thresholds**: Direction-aware tornado sensitivity (`TornadoBar`), winner-vs-runner-up rank-flip thresholds (`kind="rank_flip"`), and baseline break-evens (`kind="vs_baseline"`) share the exact same feasibility and ranking engine.
- **Honest Build Failure & Template Mode Isolation**: When a configured LLM times out, errors, or fails AST/dimensional validation after targeted repair retry, the kernel **never silently substitutes a placeholder template**; it persists `build_status="failed"` with `build_failure` (stage, readable reason, elapsed time, draft excerpt) and preserves `source_problem` for same-ID retry via `POST /api/decisions/worksheets/{id}/rebuild`. Offline templates (`template_mode=true`) are returned only when `use_llm=False` or no external LLM is configured, never display a winner badge, and cannot be promoted directly.
- **Background Modeling & Normalized Units**: Both worksheet creation and rebuild support `?background=true` via `/api/jobs` (`kind="decision_worksheet_build"`) with live progress surviving page navigation; English units (`days`, `hours`, `cny`, `ratio`, `pcs`, etc.) are normalized consistently, and rank-flip thresholds state both sides of the boundary plus a near-boundary sensitivity warning.
- **Opt-In Uncertainty Simulation & Causal Evidence Grades**: Path A worksheets default to fast deterministic exploration while allowing opt-in **uncertainty simulation** (`POST /api/decisions/worksheets/{id}/simulate`, chunked NumPy vectorized sampling, sync cap 20,000 trials, background job cap 200,000 trials, fixed-seed reproducible, explicit parameter independence disclaimer, reporting win/breach probabilities and P10/P50/P90 quantiles). Every parameter and lever carries an explicit `evidence_grade` (`deterministic_formula` / `validated_causal` / `statistical_correlation` / `unverified_assumption`) surfacing non-blocking pilot advisories whenever decisive assumptions rely solely on statistical correlation. Builders can promote a ready non-template worksheet (carrying over objectives, hard constraints, and causal grades) via `POST /api/decisions/worksheets/{id}/promote` into a Path B `DecisionModel`.

### Extensible Plausibility Rule Packs (`decision.plausibility`)

[`plausibility.py`](../../packages/harness/src/agentlab_harness/decision/plausibility.py) automatically mounts four rule packs by physical dimension and objective type instead of a money-only check:

- `general` (always active): non-negative counts, bounded rates in `[0, 1]`, and `max(expr, 0)` floor-clamp distortion warnings;
- `capacity` (utilization/capacity metrics): utilization > 100% and planned output exceeding available capacity;
- `conservation` (declared `part_of` totals): part sums diverging from declared totals by > 1%;
- `economics` (currency objectives/metrics): negative-ROI dominated options, excessive single-period net return (> 3x spend, prompting ownership/take-rate & conversion review), and excessive implied unit cost.

Domain packs can register custom checks via `register_plausibility_rule(name, fn, pack="...")` without modifying the kernel. The dimensional checker also supports `throughput` (`count / duration`) natively for production line rates.

### Path B: Governed Decision Engine, Guardrails, and Closed-Loop Execution

Built on the unified [`DecisionModel`](../../packages/harness/src/agentlab_harness/decision/model.py) ([`governed.py`](../../packages/harness/src/agentlab_harness/decision/governed.py), [`approval.py`](../../packages/harness/src/agentlab_harness/decision/approval.py), [`execution.py`](../../packages/harness/src/agentlab_harness/decision/execution.py), and [`calibration.py`](../../packages/harness/src/agentlab_harness/decision/calibration.py)):

- **7-Stage Decision Lifecycle with Hard Governance Guardrails**: Framing -> Fact grounding & freshness TTL -> Model eligibility -> Deterministic solving & declared simulation -> Economic audit, L3 guardrail check, causal advisories, 6-item Pre-Flight check & SHA-256 sealing -> Inbox approval & write-back execution -> Outcome recording, drift calibration & historical replay;
- **Autonomy Ceiling & Separation of Duties (SoD)**: Models declare `max_autonomy` (all 10 built-in models default to `L2`), runtime caps over-privileged requests and enforces `l3_guardrails` (downgrading to `L2` on any unmet guardrail); approvals target `approver_groups` + `approval_policy` (`any` / `all`, falling back to admin group and never `"anyone"`), and self-approval is blocked with HTTP 403 (`decision_self_approval_forbidden`) whenever login is enabled;
- **Model-Declared Monte Carlo**: Runs seeded stress simulation only when `DecisionModel.simulation.distributions` is declared (default 2,000 trials, sync cap 20,000, background job cap 200,000); executes 0 trials when undeclared;
- **Double-Gate Write-Back & Reverse-Order Rollback**: Defaults to `execution_environment="ledger_only"` (audit-only `decision.record_only` receipt with no external side effects). Live external capability execution requires both `model.execution_environment == "live"` and server `AGENTLAB_DECISION_LIVE_WRITEBACK=1`, with TOCTOU checks, duplicate-execution blocking, and reverse-order compensation rollback;
- **Calibration & Policy Replay**: Once a model accumulates `>= 5` outcome-recorded decisions, `GET /api/decision-models/{id}/performance` aggregates median metric drift and dual-source override rates, generating replayable calibration proposals that save as a draft version rather than mutating published models in place;
- **10 Built-In Models & Combinatorial Solver**: In addition to 9 general/manufacturing/procurement/commercial models, includes `mfg-job-sequencing` backed by OR-Tools CP-SAT ([`solvers/sequencing.py`](../../packages/harness/src/agentlab_harness/decision/solvers/sequencing.py)) for multi-job multi-line sequence-dependent scheduling with optimality proof / `optimality_gap_pct` and Gantt visualization. Unregistered combinatorial shapes continue to return `solver_available=false` honestly;
- **Measured ARM64 Benchmarks (4-core `aarch64`)**: Vectorized Path A worksheet Monte Carlo finishes 10,000 trials in ~`61 ms`, 50,000 trials in ~`36 ms`, and the 200,000-trial background cap in ~`118 ms`; OR-Tools CP-SAT proves `OPTIMAL` (`0.0%` gap) on 10 jobs / 2 lines in ~`2.0 s`, and reduces weighted tardiness by 85.8% (`214.25 h` -> `30.5 h`) on 30 jobs / 3 lines within a 5 s solver budget;
- **Executive Overview & Role View Switcher**: `GET /api/decisions/summary` and `/decisions/overview` provide role-focused view switching (`Executive Overview` / `Explore & Model` / `My Inbox`) strictly reusing existing owner isolation with no additional RBAC roles.

---

## API Contracts and Open Protocols

### Core REST Endpoints

All routes are mounted via `build_router(ports_factory)` from [`api.py`](../../packages/harness/src/agentlab_harness/decision/api.py) under `/api`:

| Group | Method and Path | Description |
| :--- | :--- | :--- |
| Unified Intake | `POST /api/decisions/intake` | Classify intent and match published models |
| Unified Intake | `GET /api/decisions/context` | List semantic metrics, entities, turn context, and experimental flag |
| Executive Overview | `GET /api/decisions/summary` | Aggregate owner-scoped pending approvals, monthly executions, drift alerts, high-risk assumptions, and model override rates |
| Path A Worksheet | `POST /api/decisions/worksheets` | Create hypothesis worksheet (supports `?background=true` via `/api/jobs`) |
| Path A Worksheet | `POST /api/decisions/worksheets/{id}/rebuild` | Rebuild an existing worksheet under the same ID (supports `?background=true`) |
| Path A Worksheet | `GET /api/decisions/worksheets` | List recent hypothesis worksheets (with `build_status` and `template_mode`) |
| Path A Worksheet | `GET / PUT /api/decisions/worksheets/{id}` | Fetch or save worksheet parameters and formulas |
| Path A Worksheet | `POST /api/decisions/worksheets/{id}/evaluate` | Live deterministic recompute (tornado + break-even) |
| Path A Worksheet | `POST /api/decisions/worksheets/{id}/simulate` | Opt-in Monte Carlo simulation (sync cap 20k, background cap 200k; P10/P50/P90, win/breach probs) |
| Path A Worksheet | `POST /api/decisions/worksheets/{id}/promote` | Promote a ready non-template worksheet into a governed model (422 for failed/template) |
| Model Library | `GET / POST /api/decision-models` | List or create governed decision models |
| Model Library | `GET / PUT / DELETE /api/decision-models/{id}` | Read, update, or delete custom governed models |
| Model Library | `PUT /api/decision-models/{id}/publish` | Run golden regression checks and publish a version |
| Calibration & Replay | `GET /api/decision-models/{id}/performance` | Inspect model override rates, median drift, and calibration proposals (`>= 5` outcomes) |
| Calibration & Replay | `POST /api/decision-models/{id}/replay` | Replay candidate policy/assumptions on historical snapshots |
| Calibration & Replay | `POST /api/decision-models/{id}/calibration/accept` | Generate a draft model version from an accepted calibration proposal |
| Path B Governed | `POST /api/decisions` | Run governed evaluation (supports `?background=true` via `/api/jobs`, background MC cap 200k) |
| Path B Governed | `GET /api/decisions`, `GET /api/decisions/{id}` | List or inspect decision records and evidence trail |
| Path B Execution | `POST /api/decisions/{id}/submit-approval` | Create inbox approval task (`approver_groups` + SoD; override reason required when deviating) |
| Path B Execution | `POST /api/decisions/{id}/execute` | Write-back execution (double-gated; auto-triggered after L2 approval or L3 pass) |
| Path B Execution | `POST /api/decisions/{id}/rollback` | Reverse-order compensation rollback |
| Path B Execution | `POST /api/decisions/{id}/outcome` | Actual metrics recording and Decision Drift report |

For one-version compatibility, `POST /api/harness/decisions` and `GET /api/harness/decisions/{decision_id}` remain as forwarding shims.

### MCP Tools, CLI, and SDK Support

- **MCP Tool Set (7 tools)**:
  - Read-only tools (registered in `_HARNESS_READ_ONLY_MCP_TOOLS`): `harness_decision_intake`, `harness_get_decision`, `harness_get_worksheet`, `harness_evaluate_worksheet`;
  - Modeling and evaluation tools: `harness_evaluate_decision`, `harness_create_worksheet` (background by default returning `job_id`), and `harness_rebuild_worksheet` (enforcing owner isolation and background rebuilds).
- **Python SDK (`agentlab-sdk >= 1.0.0`) & TypeScript SDK (`@agentlab/sdk >= 1.0.0`)**: `@agentlab/sdk` is the single source of truth for worksheet and governed decision TypeScript types shared directly by the frontend, with full typed wrappers under `client.decisions.*`.
- **CLI (`agentlab decision ...`)**: Supports `intake`, `worksheet [--background] [--wait]`, `rebuild <worksheet_id> [--background] [--wait]`, `worksheet-get <worksheet_id>`, `models`, `publish-model`, `evaluate`, `list`, `get`, `submit-approval`, and `outcome`.

---

## Embedding in External Projects (Standalone Mode)

External Python or FastAPI services can embed the decision kernel directly without AgentLab database models or `backend/app`:

```python
from pathlib import Path
from fastapi import FastAPI
from agentlab_harness.decision import build_local_ports, build_router

ports = build_local_ports(storage_dir=Path("./data/decisions"))
app = FastAPI()
app.include_router(build_router(lambda: ports), prefix="/api")
```

To connect external databases, LLMs, or enterprise approval systems, override only the relevant protocols (`FactSource`, `LLMPort`, `DecisionRepository`, or `ApprovalPort`) in `DecisionPorts`. See [`examples/decision_intelligence_demo.py`](../../examples/decision_intelligence_demo.py) and the generic HTTP writeback example [`examples/decision_http_writeback_demo.py`](../../examples/decision_http_writeback_demo.py) for complete runnable scripts.

---

## Truthfulness Guardrails, Generic LP/MILP Optimization & Closed-Loop Review

Choose whether to recalculate a fact or reuse an issued statement. Builders can configure the following references. Business users should check the statement, period, filters and evidence time.

- `metric://receipts?version=2&date_from=2026-09-01&date_to=2026-09-30&region=east` recalculates an enabled metric. The optional version must match the current revision. Filters must refer to declared dimensions.
- `caliber://workflow_id?version=2&run_id=run_id&card=card_id&metric=receipts` reuses a sealed formal result. Replace the placeholders with actual identifiers. Omitting the version selects the current publication. Without a run identifier, provide all statement inputs, such as `date_from`, `date_to` and `region`. The latest eligible run with those exact inputs supplies the figure. The evidence timestamp records its completion. An ambiguous, invalid or inaccessible value stays unresolved.

- **Fact Provenance & Example-Data Approval Gate**: Every fact records its source (`bound`, `turn`, `user_entered`, or `model_example`). Evaluations relying on unconfirmed example values on required inputs are forced to `L1` reference-only with a watermark banner, fail pre-flight check #5, and are rejected with `HTTP 409` (`decision_example_facts`) on `POST /api/decisions/{id}/submit-approval`.
- **Ask-Data Turn Prefill, Metric Bindings & Table-Typed Inputs**: `POST /api/decisions/prefill-turn` maps measured Ask-Data snapshots into governed model facts (leaving unmapped required fields empty rather than filling examples); the Model Library provides a `metric://` binding editor; `value_type="table"` supports spreadsheet editing, CSV paste, and authorized DB table imports (`POST /api/decisions/table-sample`).
- **Lexicographic CP-SAT & Data-Driven Distributions**: The multi-line job sequencing solver runs two-stage lexicographic CP-SAT (first minimize pure tardiness for an exact tardiness gap, then preserve optimal tardiness while minimizing changeover and makespan) with WSPT/EDD warm-start hints under a shared time budget. Worksheet Monte Carlo prefers historical P10–P90 or forecast P10/P50/P90 intervals and badges each parameter's distribution source.
- **Automated Outcome Harvesting & Generic HTTP Writeback**: Models declare `default_review_days` (default 30) and `outcome_metric_bindings`; approved/executed decisions stamp `review_at` and automatically ingest actual metrics with evidence references via the scheduler tick or `POST /api/decisions/harvest-outcomes`. Live external HTTP writeback requires both `execution_environment="live"` on the model and `AGENTLAB_DECISION_LIVE_WRITEBACK=1` on the server, enforcing idempotency and reverse-order compensation rollback.
- **Generic LP/MILP Optimization, Forecast Routing & Pilot Experiment Designer**:
  - Uncovered combinatorial problems (shift rostering, blending, allocation) can be drafted and solved deterministically via `POST /api/decisions/optimize` (OR-Tools GLOP / SCIP with 2,000-variable/constraint hard caps, dimensional checks, and dual shadow prices; `L1` reference by default, promotable after confirmation);
  - Intake classifies pure trend questions as `problem_shape="forecast"`, directing users to Ask-Data interval forecasts with a one-click CTA back into decision modeling;
  - Unverified or correlation-only assumptions can be sized deterministically via `POST /api/decisions/worksheets/{id}/pilot-design` and upgraded to `controlled_enrichment` upon `pilot-complete`.
