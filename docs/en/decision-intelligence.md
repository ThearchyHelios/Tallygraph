English | [Simplified Chinese](../zh-CN/decision-intelligence.md)

# Enterprise Decision Intelligence Extension Architecture & Specification

> This document defines the **target extension architecture and engineering contract** for integrating AgentLab Full Harness with an Enterprise Decision Intelligence (DI) main product (`enterprise-decision-intelligence-spec v1.0.0`) under **Option A: Headless Decision Governance Kernel + Main-Product Vertical Solvers & Role-Oriented UI**. All future decision modules, vertical solvers, and role-based UIs should use the boundaries, schemas, gate rules, and acceptance criteria specified here as their single source of truth.

---

## 1. Architectural Boundary & Responsibility Split (Main Product vs. AgentLab Harness)

Core positioning: **AgentLab Full Harness serves as the domain-agnostic L1/L2 Decision Governance Kernel (`Decision Harness`), while the main product owns vertical industry solver assets (`Method-as-Code`) and role-oriented Decision UIs.**

```text
+-------------------------------------------------------------------------+
|              Main Product (Vertical Enterprise DI Application)          |
|                                                                         |
|  [Reusable Decision UI (1 Primitive Kit + 3 Mode Shells + Visual Slot)] |
|   - Workbench Mode: Event Queue, Trade-Off Matrix, Sliders, Visual Slot |
|   - Approval Mode: One-Screen Sign-Off, Click-to-Verify, Override Log   |
|   - Audit Mode: Decision Drift Console & Policy Shadow Replay           |
|                                                                         |
|  [Vertical Solver Library (Method-as-Code, Forward Models / Services)]  |
|   - Tier 1: Deterministic accounting, policy gates & discrete options   |
|   - Tier 2: Parametric sweeps, sensitivity matrices & Monte Carlo       |
|   - Tier 3: Medium-scale LP / MILP (SciPy HiGHS / OR-Tools)             |
|   - Tier 4: Heavy scheduling & external APS async services (CP-SAT)     |
+------------------------------------+------------------------------------+
                                     | @harness.decision_method / REST+SSE / MCP / A2A / Webhook
+------------------------------------v------------------------------------+
|           AgentLab Decision Harness (Headless Governance Kernel)        |
|                                                                         |
|  - Grounding: Read-only DB gateway, SemanticMetric, CanonicalEntity     |
|  - 7-Stage Gate Engine: Routing, Freshness TTL, Eligibility, Pre-Flight |
|  - Bounded Simulation (simulation.py): LHS, Seeded MC, Margins, Pareto  |
|  - Anti-Hallucination & Sealing: Zero raw math, SHA-256 proof / bundle  |
|  - Safe Execution: L1-L4 guardrails, Task sign-offs, ActionRecord idem  |
|  - Feedback Loop: DecisionLog store, Scheduler outcomes, Drift webhooks |
+-------------------------------------------------------------------------+
```

### 1.1 Five Core Pillars vs. Existing Repository Baseline

| DI Pillar | Reusable Assets Already in This Repository | Planned Extension Scope (P0-P2) |
| :--- | :--- | :--- |
| **1. Operational Ontology Layer** | [`CanonicalEntity`](../../backend/app/db/models_ontology.py) (entities, cross-source column bindings, code mappings, topology relations, event streams), [`SemanticMetric`](../../backend/app/data/semantic_metrics.py) + AST caliber equivalence proofs, [`Capability`](../../backend/app/api/capabilities.py) (governed external read/write capabilities) | Extend `CanonicalEntity` with `action_bindings` (executable actions per entity) and `constraint_rules` (hard/soft redlines and freshness TTL), reusing the `proposed -> confirmed` human review flow |
| **2. Explicit Decision Logic & Method Layer** | [`analysis/contract.py`](../../backend/app/analysis/contract.py) (11 versioned pure-function operators with `status: refused` and deterministic recompute), [`whatif.py`](../../backend/app/api/whatif.py) (cascading What-If recomputation & Goal Seek), [`attribution`](../../packages/harness/src/agentlab_harness/attribution/__init__.py) (L0-L3 controlled attribution) | Add `DecisionMethodRegistry` (Gate 3 eligibility checks), bounded simulation orchestrator `simulation.py` (LHS / seeded Monte Carlo / Goal-Seek safety margins / Pareto pruning), vertical solver packages on the main product, and MILP tools |
| **3. Agentic Reasoning & Orchestration Layer** | [`agent`](../../packages/harness/src/agentlab_harness/agent/__init__.py) (`governed` zero-raw-number compiler, `@blind-recompute`, `@adversary`), [Full Harness Protocol Gateway](./harness.md) (REST/SSE, OpenAI, MCP, A2A) | Add `decision` mode and 7-stage Gate state machine, strict `DecisionRequest` / `DecisionOutput` contracts, 6-item Pre-Flight LSP checks, and explicit causal-grade tagging |
| **4. Governance, Audit & HITL Layer** | [`ActionRecord`](../../backend/app/process/actions.py) (`pending -> sent -> confirmed/unknown`, mandatory idempotency keys, `payload_hash`, `simulated` dry-runs, `lookup` reconciliation), [`Task`](../../backend/app/db/models_process.py) (`any/all/quorum` sign-offs, slot routing, timeout escalation), [`snapshot`](../../packages/harness/src/agentlab_harness/snapshot/__init__.py) (SHA-256 sealing & offline `bundle.html`) | Bridge Harness decisions into `ActionRecord` / `Task` with L1-L4 autonomy guardrails, pre-execution TOCTOU state re-verification, and `RECOMMENDED / NEEDS_INPUT / REFUSED` semantics |
| **5. Closed-Loop Feedback Layer** | `backend/app/scheduler/` (cron scheduling), `backend/app/eval/` (offline evaluation & comparison), [`webhooks`](../../packages/harness/src/agentlab_harness/webhooks/__init__.py) (outbound events), caliber `recall` | Add `DecisionLog` persistence, automated T+N actual-metric harvest, Decision Drift calculation, and reviewable assumption/policy calibration proposals |

### 1.2 Explicit Non-Goals & Architectural Red Lines

1. **Never place L4 millisecond-to-minute high-frequency closed-loop control on this hot path**: Real-time dynamic pricing, AGV routing, and industrial PLC loops belong to dedicated low-latency engines (Rust/Go/C++/Flink). This architecture serves **L1 decision support, L2 decision augmentation, low-frequency L3 guardrailed automation & exception escalation**, plus **offline review and calibration for L4**.
2. **Never hardcode heavy vertical OR solvers inside the AgentLab monolith**: Vertical domain algorithms (APS job-shop scheduling, multi-level BOM explosion, vertical pricing models) must live in the main product as plugins or external microservices.
3. **Never skip pre-execution state re-verification (TOCTOU contention guard)**: L2 human approvals can take minutes to hours. Before calling `ActionRecord` to write back to ERP/MES/WMS, the runtime must re-fetch critical capacity/inventory facts and re-validate hard constraints; if state drifted past tolerance, abort write-back and bounce back for re-confirmation.
4. **Never conflate deterministic computation with behavioral assumptions**: Accounting/capacity identities (`deterministic_formula`), controlled observational enrichment (`controlled_enrichment`), and human/external elasticity assumptions (`explicit_assumption`, e.g., 20% order-loss risk on price hike) must remain strictly separated in schemas and UI.
5. **Never bypass `ActionRecord` for irreversible external writes**: Every production write-back must pass through idempotency keys, `payload_hash` verification, `simulated / test / prod` isolation, and `unknown`-outcome reconciliation.

---

## 2. Target `packages/harness/decision/` Module Specification (P0-P2)

Add a 13th orthogonal module `decision/` under [`packages/harness/src/agentlab_harness/`](../../packages/harness/src/agentlab_harness/__init__.py) that composes with the existing bus, diagnostics, tool, session, and snapshot modules.

### 2.1 Module Directory Layout & Top-Level Python API

```text
packages/harness/src/agentlab_harness/decision/
├── __init__.py       # Public exports, singleton decision_engine & ContextVar isolation
├── schema.py         # Strict Pydantic schemas, enums, override taxonomy & causal-grade labels
├── methods.py        # DecisionMethodRegistry, @harness.decision_method & built-in reference solver
├── constraints.py    # Safe AST hard-constraint evaluator, Pareto frontier & baseline checks
├── simulation.py     # Bounded simulation layer: Grid/LHS, seeded MC, Goal-Seek margins & minimal fixes
├── contention.py     # Multi-decision scarce resource soft-reservation & contention ledger
├── engine.py         # 7-stage Gate state machine (Stages 1-5), 6-item Pre-Flight gate & SHA-256 sealing
├── execution.py      # Stage 6: L1-L4 policy guard, TTL/TOCTOU stale-diff, shadow mode & ActionRecord bridge
├── log.py            # Stage 7: DecisionLog store, override clustering, drift calibration & Policy Replay
└── triggers.py       # Event-driven proactive decision trigger registry with cooldown deduplication
```

Top-level `Harness` facade additions ([`runtime/__init__.py`](../../packages/harness/src/agentlab_harness/runtime/__init__.py)):

```python
@harness.decision_method(
    method_id="mfg-order-quote-gate@1.0.0",
    domain="manufacturing.order_acceptance",
    default_autonomy="L2",
    freshness_ttl_seconds=900,
)
def solve_rush_order(facts: dict, policy: dict, assumptions: dict) -> dict:
    ...

decision = await harness.decide(request_payload)                                                # Stages 1-5 -> sealed DecisionOutput
sim_out = await harness.simulate_decision(decision["decision_id"], assumptions_override={...})  # Bounded replay / stress test (fixed seed, read-only)
exec_out = await harness.execute_decision(decision["decision_id"], option_id="OPT-2", actor="sales_vp")  # Stage 6 (shadow / TTL / TOCTOU diff)
drift = await harness.record_decision_outcome(decision["decision_id"], actual_metrics={"gross_margin_rate": 0.179})  # Stage 7
replay = await harness.replay_decision_policy("mfg-order-quote-gate@1.0.0", policy_overrides={"min_margin": 0.18})   # Historical Policy Replay
```

### 2.2 Inter-Agent JSON Contracts (`DecisionRequest` / `DecisionOutput`)

#### Standard Input Contract (`DecisionRequest`)

```json
{
  "request_id": "dec-req-20261218-001",
  "decision_domain": "manufacturing.order_acceptance",
  "autonomy_level": "L2",
  "trigger_event": "Customer requests rush order of 500 Type-A units in 7 days at target unit price 420 CNY",
  "objectives": [
    { "name": "gross_margin_rate", "direction": "maximize", "weight": 0.6 },
    { "name": "on_time_delivery_rate", "direction": "maximize", "weight": 0.4 }
  ],
  "hard_constraints": [
    "gross_margin_rate >= 0.15",
    "existing_vip_orders_delay_days == 0"
  ],
  "context_refs": [
    "erp://orders/active",
    "mes://line_b/capacity_next_14d",
    "wms://inventory/bom_a"
  ],
  "policy_overrides": {},
  "assumptions_override": {},
  "as_of_timestamp": "2026-12-18T08:00:00Z"
}
```

#### Standard Output Contract (`DecisionOutput`)

```json
{
  "decision_id": "dec_9f2a1c4b8e7d",
  "request_id": "dec-req-20261218-001",
  "session_id": "hs_...",
  "run_id": "run_...",
  "manifest_hash": "sha256:...",
  "status": "RECOMMENDED",
  "autonomy_level": "L2",
  "method_used": {
    "method_id": "mfg-order-quote-gate@1.2.0",
    "execution_engine": "deterministic_python_solver",
    "policy_version": "pol_2026_q4"
  },
  "recommended_option_id": "OPT-2",
  "baseline_option_id": "OPT-3",
  "options": [
    {
      "option_id": "OPT-1",
      "is_baseline": false,
      "summary": "Accept full 500 units at 420 CNY delivered within 7 days",
      "feasible": false,
      "constraint_violations": ["Overtime and air freight reduce gross margin to 11.2%, below the 15% hard floor"],
      "projected_metrics": { "gross_margin_rate": 0.112, "net_profit_cny": 23520, "vip_delay_days": 0 },
      "metric_deltas_vs_baseline": { "net_profit_cny": 23520 },
      "trade_offs": [],
      "action_plan": []
    },
    {
      "option_id": "OPT-2",
      "is_baseline": false,
      "summary": "Split delivery: 300 units in 7 days and 200 units on day 12 at 435 CNY",
      "feasible": true,
      "constraint_violations": [],
      "projected_metrics": { "gross_margin_rate": 0.184, "net_profit_cny": 40020, "vip_delay_days": 0 },
      "metric_deltas_vs_baseline": { "net_profit_cny": 40020 },
      "trade_offs": ["Requires split-shipment and +15 CNY price negotiation; estimated 20% deal-loss risk (explicit assumption)"],
      "action_plan": [{ "capability": "erp.reserve_material", "args": { "sku": "M-104", "qty": 300 } }]
    },
    {
      "option_id": "OPT-3",
      "is_baseline": true,
      "summary": "Decline rush order and preserve current production schedule (baseline)",
      "feasible": true,
      "constraint_violations": [],
      "projected_metrics": { "gross_margin_rate": 0.0, "net_profit_cny": 0, "vip_delay_days": 0 },
      "metric_deltas_vs_baseline": { "net_profit_cny": 0 },
      "trade_offs": ["Zero schedule disruption, but forgoes 217,500 CNY incremental revenue"],
      "action_plan": []
    }
  ],
  "assumptions": [
    { "key": "weekend_overtime_factor", "label": "Weekend overtime wage multiplier", "value": 2.0, "editable": true, "range": [1.5, 3.0] },
    { "key": "price_hike_loss_prob", "label": "Deal-loss probability on split + price hike", "value": 0.2, "editable": true, "range": [0.05, 0.5] }
  ],
  "sensitivity_matrix": { "x_param": "material_cost_pct", "y_param": "overtime_factor", "cells": [] },
  "simulation_summary": {
    "engine": "lhs_plus_monte_carlo",
    "seed": 419820731,
    "evaluations": 500,
    "feasible_count": 142,
    "pareto_count": 3,
    "breach_probability_by_option": { "OPT-2": 0.06, "OPT-3": 0.0 },
    "safety_margins": [{ "option_id": "OPT-2", "variable": "material_cost_pct", "max_drift_before_breach": "+6.4%" }],
    "minimal_fixes": [{ "option_id": "OPT-1", "variable": "target_unit_price", "current_value": 420.0, "required_value": 438.5, "summary": "Raise unit price to >= 438.5 CNY to restore gross_margin_rate >= 15%" }]
  },
  "contention_warnings": [],
  "valid_until": "2026-12-18T12:00:00Z",
  "fact_fingerprint": "sha256:...",
  "shadow_mode": false,
  "evidence_refs": [
    {
      "claim": "Line B has 42 remaining available hours over the next 7 days",
      "artifact_alias": "Q1",
      "artifact_sha256": "...",
      "source": "mes://line_b/capacity_next_14d",
      "snapshot_time": "2026-12-18T07:55:00Z",
      "formula_or_query": "SUM(available_hours) - SUM(locked_wo_hours)",
      "causal_grade": "deterministic_formula"
    }
  ],
  "missing_inputs": [],
  "refusal_reason": null,
  "hitl_required": true,
  "required_approver_role": "VP of Sales and Production Planning Manager",
  "rollback_or_followup": "If customer accepts OPT-2, reserve SKU M-104 in ERP and track actual labor-hour variance at T+14d"
}
```

**Canonical status and causal enums**:
- `status`: `RECOMMENDED` (complete facts, eligible method, and at least one feasible option satisfying all hard constraints) | `NEEDS_INPUT` (critical facts or constraints missing; must enumerate exact `missing_inputs` and how to acquire them) | `REFUSED` (outside verified method boundaries, compliance violation, or no feasible solution exists).
- `causal_grade`: `deterministic_formula` (accounting/capacity identity) | `controlled_enrichment` (control-group validated L3 attribution) | `statistical_correlation` (observational correlation, never presented as guaranteed causal effect) | `explicit_assumption` (human or external-model input assumption).

### 2.3 7-Stage Decision Lifecycle State Machine & 6-Item Pre-Flight Gate

| Stage | Action | Gate Check & Failure Transition | Reused AgentLab Primitives |
| :--- | :--- | :--- | :--- |
| **Stage 1: Trigger & Framing** | Identify trigger, domain, objectives (G), hard constraints (C), autonomy level (L1-L4), and time horizon | **Gate 1**: Plain BI/lookup requests route back to `governed` Ask Data; ambiguous objectives prompt or return `NEEDS_INPUT` | `agent` router + `DecisionRequest` validator |
| **Stage 2: Context & Grounding** | Fetch latest entity states, verify calibers, units, currencies, timestamps, and completeness | **Gate 2**: Missing critical inputs or stale data past `freshness_ttl` -> forbid fabricated defaults; populate `missing_inputs` and return `NEEDS_INPUT` | `CanonicalEntity`, `SemanticMetric`, 7-rule catalog SQL LSP |
| **Stage 3: Method Selection & Eligibility** | Retrieve versioned method by `decision_domain` and run `eligibility_check()` | **Gate 3**: Outside verified method scope or violated preconditions -> return explicit `REFUSED` with justification | `DecisionMethodRegistry` (modeled on `analysis/contract.py`) |
| **Stage 4: Simulation & Trade-Offs** | Invoke deterministic solver to generate `>=2` options (including mandatory baseline), sensitivity matrix, constraint checks, and ranking | **Gate 4**: 100% deterministic artifacts `D1..Dn`; options violating hard constraints are marked `feasible=false` and barred from recommendation | Vertical solvers + `whatif.py` + `constraints.py` |
| **Stage 5: Risk & Refusal Gate** | Execute **6-item Pre-Flight LSP Checklist**, bind evidence refs, determine final status, and seal | **Gate 5**: Passing all 6 checks runs `persist_and_seal_harness_run()`, producing `manifest_hash`, `proof.json`, and offline `bundle.html` | `diagnostics/` + `@blind-recompute` + `snapshot/` |
| **Stage 6: Authorization & Execution** | `L1` display only; `L2` create multi-sign `Task`; `L3` auto-execute within guardrails or escalate to `L2`; run **pre-execution TOCTOU re-check** | **Gate 6**: Role permissions, idempotency key, `payload_hash`, and re-verified constraints must all pass before `ActionRecord` write-back | `Task`, `TaskAssignment`, `ActionRecord` |
| **Stage 7: Outcome Logging & Calibration** | Persist `DecisionLog`; scheduler harvests `actual_metrics` at T+N and computes Decision Drift | **Gate 7**: Complete log stored; drift beyond threshold emits `decision.drifted` webhook and reviewable calibration proposals | `DecisionLog` + `scheduler/` + `webhooks/` |

**6-Item Pre-Flight Checklist enforced deterministically in `diagnostics/`**:
1. Hard constraints and soft objectives are explicitly separated, and `recommended_option_id` has `feasible == true` with zero violations.
2. Every quantitative metric is bound to deterministic artifacts (`Q/A/D/S`) with zero LLM mental math.
3. `options` contains at least 2 options including 1 mandatory `is_baseline == true` option with explicit `trade_offs`.
4. All `assumptions`, `as_of_timestamp`, and `causal_grade` fields are explicitly populated.
5. Critical data gaps or out-of-scope requests honestly return `NEEDS_INPUT` or `REFUSED`.
6. `hitl_required`, `required_approver_role`, and `rollback_or_followup` match the active autonomy level (`L1`-`L4`).

### 2.4 External Protocol Surface (REST / OpenAI / MCP / A2A / Access Keys)

- **REST + SSE endpoints (`/api/harness/*`)**:
  - `GET /api/harness/decision-methods` (`harness.read`): list registered vertical methods, versions, domain scope, and declarative `ui_schema`.
  - `POST /api/harness/decisions` (`harness.run`): submit `DecisionRequest` (supports `stream=true` SSE emitting `decision.stage.entered` / `decision.solver.completed` / `decision.evaluated`, and `shadow=true` shadow mode) and return sealed `DecisionOutput`.
  - `GET /api/harness/decisions/{decision_id}` (`harness.read`): inspect a single decision output and its execution/reservation state.
  - `POST /api/harness/decisions/{decision_id}/simulate` (`harness.run`): recompute options or run fixed-seed Monte Carlo stress tests against sealed facts with modified `assumptions_override` / `policy_overrides`.
  - `POST /api/harness/decisions/{decision_id}/execute` (`harness.run`): initiate L1-L4 authorization or guardrailed write-back with `override_reason_code` capture, TTL/TOCTOU stale-diff checks, and `shadow=true` dry-run mode.
  - `POST /api/harness/decisions/replay` (`harness.run`): replay historical sealed `DecisionLog` snapshots under alternate policies or method versions and output a Shadow Diff impact summary.
  - `GET /api/harness/decision-logs`, `POST /api/harness/decision-logs/{decision_id}/outcome`, & `GET /api/harness/decision-logs/calibration` (`harness.read` / `harness.run`): inspect logs, record actual outcomes, and retrieve Decision Drift & override calibration proposals.
  - `GET /api/harness/decision-reservations` (`harness.read`): inspect active soft resource reservations across pending decisions.
  - `GET /api/harness/decision-triggers`, `POST /api/harness/decision-triggers`, `DELETE /api/harness/decision-triggers/{trigger_id}`, & `POST /api/harness/decision-triggers/fire` (`harness.read` / `harness.run`): manage and trigger event-driven proactive decisions.
- **Open protocols**:
  - OpenAI-compatible virtual model: `agentlab-harness-decision`.
  - MCP tools: `harness_list_decision_methods`, `harness_evaluate_decision`, `harness_simulate_decision`, `harness_execute_decision`, `harness_replay_decision_policy`.
  - A2A skill: `harness:decision`.
  - Outbound webhook events: `decision.evaluated`, `decision.triggered`, `decision.approval_requested`, `decision.contention_detected`, `decision.executed`, `decision.drifted`.

### 2.5 Bounded Simulation Layer Specification (`simulation.py`)

Enterprise decisions **neither can nor should exhaustively brute-force "all possibilities"**: multi-dimensional action variables combined with exogenous uncertainty trigger immediate combinatorial explosion, unmodeled rollouts degrade into LLM hallucination, and reasonable multi-objective decisions are defined by a compact **Pareto frontier** of trade-offs rather than a single blind winner.

Introduce a domain-agnostic **Bounded Simulation Layer (`packages/harness/src/agentlab_harness/decision/simulation.py`)** at Stage 4. Main-product teams only supply a pure deterministic forward model `evaluate(action, env) -> metrics` (or reuse the existing [`whatif.py`](../../backend/app/api/whatif.py) cascading DAG), while Harness orchestrates sampling, stress testing, pruning, and reproducibility:

| Simulation Mode | Target Problem Shape | Anti-Explosion Mechanism | Standard Output |
| :--- | :--- | :--- | :--- |
| **1. Action-Space Sampling (Grid / LHS / Sobol)** | 2-6 controllable action variables (price, split qty, overtime shifts) | Grid in low dimensions; Latin Hypercube Sampling (LHS) of 200-2,000 points in higher dimensions instead of full Cartesian products | Feasible region envelope & Pareto-optimal Top 3 options |
| **2. Uncertainty Stress Test (Fixed-Seed Monte Carlo)** | Exogenous disturbances (material cost swings, labor variance, churn) | Attach explicit distributions to exogenous variables and run 200-1,000 fixed-seed rollouts per candidate action | P10 / P50 / P90 bands & hard-redline breach probability (`breach_probability`) |
| **3. Threshold Boundary Probe (Goal-Seek Safety Margin)** | Critical break-even boundaries ("how much cost increase breaks the 15% floor?") | Reuse [`whatif.py`](../../backend/app/api/whatif.py) safeguarded secant + bisection solver (10-20 evaluations per boundary) | Exact `safety_margins[]` & Tornado sensitivity ranking |
| **4. Constrained Optimization (OR / NSGA-II)** | High-dimensional combinatorial decisions (scheduling, multi-supplier splits, transfers) | Route to HiGHS / OR-Tools / multi-objective evolutionary search directly inside the feasible polytope | Valid non-dominated frontier options |

**Five non-negotiable engineering guardrails**:
1. **Strict `Action x Uncertainty` separation**: Evaluate each controllable action across an explicit scenario matrix (baseline / stress / Monte Carlo) so fragile options that profit in calm weather but breach redlines under minor shocks are pruned.
2. **Three-stage compression funnel (never dump thousands of rows to humans or LLMs)**: `N candidates` -> `Hard-Constraint Filter (drop feasible=false)` -> `Pareto Non-Dominated Pruning (drop strictly dominated solutions)` -> `Policy-Tagged Clustering (3 representative options: Profit-First / Balanced / Conservative + mandatory Baseline)`.
3. **Deterministic seed derivation**: Derive `seed` from `request_id` (or accept an explicit seed) for every LHS/Monte Carlo run so identical inputs reproduce bit-identical P50/P90 metrics and option ordering, preserving SHA-256 sealing and offline verification.
4. **Explicit assumption attribution**: Automatically record every exogenous probability distribution or behavioral elasticity curve in `DecisionOutput.assumptions[]` tagged with `causal_grade: "explicit_assumption"`.
5. **Compute budget circuit breaker & LLM isolation**: Enforce `max_evaluations` (default 2,000) and `timeout_ms` (default 5,000 ms) per synchronous simulation, routing heavier workloads to async jobs; LLMs may propose stress scenarios pre-run and explain trade-offs post-run, **never act as the simulator**.

### 2.6 Six Enterprise Decision Guardrails & Closed-Loop Features

To make Decision Intelligence production-safe and trustworthy under real enterprise contention and drift, the kernel ships six deterministic guardrails:

1. **Counterfactual Feasibility Fixes (`minimal_fixes[]`)**: For every `feasible=false` option and global `REFUSED` outcome, automatically run single-variable Goal-Seek boundary probing to quantify the minimal adjustment (e.g., unit price floor or delivery extension) required to restore feasibility, turning refusals into actionable negotiation leverage.
2. **Multi-Decision Resource Contention Guard (`ResourceContentionLedger`)**: Register TTL-bound soft reservations on scarce ontology resources (line capacity, safety stock, credit limit, promo budget) for pending L2 decisions; concurrent evaluations immediately flag `contention_warnings[]` in Stages 2/4 to prevent oversubscription across independently approved orders.
3. **Decision TTL & Stale-Diff Gate (`valid_until` / `fact_fingerprint`)**: Every `DecisionOutput` carries an expiration timestamp and SHA-256 fact fingerprint. When Stage 6 execution arrives after TTL expiry or live fact drift, blind write-back is blocked and a structured `StaleDiffReport` compares evaluated vs. live metrics and constraint status until explicitly refreshed or re-confirmed.
4. **Shadow Mode & Historical Policy Replay (`shadow=true` / `replay_policy`)**: Shadow mode runs all 7 stages without external writes, while Policy Replay deterministically re-evaluates historical sealed `DecisionLog` snapshots under candidate policies or solver versions, quantifying option flip rates, projected net profit delta, and blocked loss-making cases to safely graduate L1 -> L2 -> L3.
5. **Structured Human Override Taxonomy & Calibration Proposals**: Approvers selecting an alternate option record a standardized `OverrideReasonCode` (`strategic_customer`, `unmodeled_constraint`, `stale_fact`, `risk_preference`, `formula_bug`, `external_negotiation`, `other`) plus final parameters; Stage 7 clusters recurring overrides alongside post-hoc Decision Drift to generate reviewable calibration proposals.
6. **Proactive Event-Driven Decision Triggers (`DecisionTriggerRegistry`)**: Subscribe to entity KPI thresholds or external anomaly events with cooldown deduplication; triggered rules automatically run Stages 1-5 in the background and emit `decision.triggered` and `decision.approval_requested` events on `HarnessBus` / Outbound Webhooks.

---

## 3. Vertical Industry Solver Engineering Guide (Main Product)

### 3.1 Four-Tier Solver Complexity Pyramid

Match solver technology to problem structure; **80%+ of high-ROI enterprise decisions are solved cleanly by Tiers 1-3**:

| Tier | Solver Pattern | Recommended Stack | Typical Latency & Hosting |
| :--- | :--- | :--- | :--- |
| **Tier 1** | Deterministic accounting, policy gates & discrete option enumeration | Python `Decimal` + Pydantic + explicit formula trees | `< 50ms`, embedded in-process |
| **Tier 2** | Two-factor sensitivity sweeps, Goal Seek & Monte Carlo risk bands | NumPy / Pandas + `whatif.py` engine | `50ms-500ms`, in-process or worker pool |
| **Tier 3** | Resource allocation, supplier splits & warehouse transfers (LP/MILP) | `scipy.optimize.milp` (open-source HiGHS) or `OR-Tools` | `50ms-3s`, stateless pure-function module |
| **Tier 4** | Sequence-dependent APS job-shop scheduling & complex VRP | Dedicated `OR-Tools CP-SAT` or external APS microservice | `3s-120s`, async job via HTTP Capability / MCP |

### 3.2 Method-as-Code Standard Solver Package Specification

Every vertical solver in the main product repository should follow 5 strict engineering rules so domain experts can audit formulas, safely roll back versions, and replay historical cases:

1. **Pure, zero-I/O computation**: `solve(facts, policy, assumptions)` never queries databases, calls HTTP APIs, or reads wall-clock time (`as_of_timestamp` is passed explicitly), ensuring bit-for-bit reproducibility.
2. **Strict separation of Policy vs. Code**: Business redlines (minimum gross margin, max single-supplier share, overtime factor) live in versioned `PolicyConfig` objects so operators can run **Policy Replay** against historical snapshots before promoting threshold changes.
3. **Explicit eligibility boundaries**: Every solver implements `check_eligibility(facts, policy)` returning exact `NEEDS_INPUT` lists or `REFUSED` reasons when a case falls outside verified assumptions.
4. **Mandatory Baseline & bottleneck diagnostics**: Always emit at least one `is_baseline=True` option alongside recommended options, plus explicit `constraint_violations` (and shadow prices / binding constraints for MILP).
5. **Golden case regression suite (`golden_cases/`)**: Store 5-20 expert-signed real cases per solver; CI replays every case on version bumps (`v1.2.0 -> v1.3.0`) and outputs a Shadow Diff report.
6. **Forward-model hook & declarative `ui_schema`**: Solvers may expose a pure `evaluate(action, env) -> metrics` forward model to plug directly into the Harness bounded simulation layer (LHS / Monte Carlo / Pareto pruning / safety margins), and declare `ui_schema` metadata (primary KPI columns, unit formatting, tunable parameter ranges, optional `visual_plugin` slot ID) so generic frontend shells render zero-rewrite UIs.

### 3.3 Reference Solver Blueprint & 0-to-1 Incubation Flywheel

Reference skeleton for manufacturing rush-order acceptance (`mfg-order-quote-gate@1.0.0`):

```python
from decimal import Decimal
from typing import Any

class MfgOrderQuoteV1:
    method_id = "mfg-order-quote-gate@1.0.0"
    decision_domain = "manufacturing.order_acceptance"
    default_autonomy = "L2"
    required_facts = ("order_qty", "target_unit_price", "unit_bom_cost", "line_available_hours", "hours_per_unit", "material_safety_stock")

    def check_eligibility(self, facts: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
        missing = [k for k in self.required_facts if facts.get(k) is None]
        if missing:
            return {"status": "NEEDS_INPUT", "missing_inputs": missing}
        if Decimal(str(facts["order_qty"])) <= 0:
            return {"status": "REFUSED", "reason": "Rush order quantity must be positive"}
        return {"status": "OK"}

    def solve(self, facts: dict[str, Any], policy: dict[str, Any], assumptions: dict[str, Any]) -> dict[str, Any]:
        # 1. Deterministically compute OPT-1 (rush full), OPT-2 (split + price adjust), OPT-3 (decline baseline) using Decimal
        # 2. Validate hard constraints (gross_margin_rate >= policy["min_margin"], vip_delay_days == 0)
        # 3. Emit options[], sensitivity_matrix, assumptions[], and action_plan[]
        ...
```

**Four-step incubation flywheel**:
1. **Co-pilot spreadsheet extraction**: Use AgentLab `governed` Ask Data + `whatif` with domain experts on 5-10 real cases to surface implicit constraints and existing Excel formulas.
2. **Code solidification & golden cases**: Extract stable formulas into a Tier 1/2/3 pure-function solver (`v1.0.0`) and commit the real cases into `golden_cases/`.
3. **Shadow mode (`L1`/`L2`)**: Run alongside human decision-makers for 2-4 weeks, capturing `recommended_option_id` vs. `chosen_option_id` and structured override reasons in `DecisionLog`.
4. **Override mining & policy graduation**: Promote recurring implicit business rules exposed by human overrides into explicit `policy` parameters (`v1.1.0`), graduating mature low-risk slices to `L3` guardrailed automation.

---

## 4. Role-Oriented Decision UI Design Specification (Main Product)

### 4.1 Core Principle: Decision-First, Chat-Second

Enterprise decision-makers do not want to author long prompts or sign off on 800-word walls of LLM prose. The primary canvas must render directly from the structured **`DecisionOutput` JSON contract**, keeping natural-language chat as a collapsible right-hand copilot drawer bound to the same `session_id` and evidence catalog.

### 4.2 Three-Layer Reusable UI Architecture (No Per-Job-Title Hardcoding)

When scaling the main product or reusing this framework across vertical projects, **never hand-code a bespoke frontend page per job title** (VP Sales page, Planner page, Buyer page, CFO page, etc.). Structure the frontend into three reusable layers so 80%+ of UI code transfers directly across roles and projects:

1. **Layer 1: One contract-driven Decision UI primitive kit (standalone package, e.g., `@org/decision-ui`)**
   - Bound strictly to `DecisionOutput`, providing 7 reusable primitives: `<OptionComparisonMatrix>` (multi-option & baseline comparison), `<ConstraintBadges>` (hard-constraint veto status), `<EvidenceDrawer>` (click-to-verify `evidence_refs` and offline `bundle.html`), `<AssumptionList>` (assumptions with `causal_grade` badges), `<WhatIfControls>` (parameter sliders generated from `ui_schema`), `<GovernanceActionBar>` (L1-L4 sign-off/reject/submit actions), and `<ExceptionStateCard>` (`NEEDS_INPUT` and `REFUSED` UX).
2. **Layer 2: Three interaction-mode shells rather than job-title pages**
   - Across domains, human participation reduces to three interaction archetypes: `mode="approval"` (sign-off card embeddable in Web / IM / approval workflows), `mode="workbench"` (interactive what-if & trade-off sandbox), and `mode="audit"` (provenance, Decision Drift, and Policy Replay console). Existing ERP/CRM/MES apps can mount `approval` or `workbench` directly as an **inline slide-over drawer** without building standalone portals.
3. **Layer 3: Declarative Role View Profiles & Optional `<DomainVisualSlot>`**
   - **Zero-rewrite adaptation across roles & verticals**: Method `ui_schema` + Role View Profiles control default collapsed sections, primary KPI ordering, risk emphasis, and button permissions.
   - **Isolate the ~15-20% domain-specific charts via a plugin slot**: Only visualizations that tables cannot replace (APS Gantt diffs, logistics/site maps, BOM shortage DAGs, price-volume heatmaps) are authored as optional plugins mounted into `<DomainVisualSlot>`. When no plugin is registered, the shell falls back cleanly to the generic metric comparison matrix so new projects work on day one.

### 4.3 Three Interaction-Mode Views & Refusal State UX

| Interaction Mode & Typical Personas | Primary Surface | Mandatory UI Modules | Anti-Patterns to Avoid |
| :--- | :--- | :--- | :--- |
| **Workbench Mode (`workbench`)**<br/>*Planner / Buyer / Pricing & Sales Ops* | **Event-Driven Decision Queue & Trade-Off Workbench** | 1. Trigger strip with L1-L4 badge, `as_of_timestamp`, and 7-stage Gate progress bar;<br/>2. Side-by-side 2-4 option cards (always including a neutral baseline card, red hard-constraint veto badges, deltas vs. baseline, stress breach probability, safety margins, and optional domain visual slot);<br/>3. Interactive **Assumptions Sandbox** sliders triggering `/simulate` recomputation. | Single-option prose output; editable result numbers without recomputation; exposing raw SQL or DAG editors |
| **Approval Mode (`approval`)**<br/>*VP Sales / Plant Manager / CFO* | **One-Screen Sign-Off Card** (Web / Mobile / IM / Inline Drawer) | 1. Recommended vs. baseline P&L and risk trade-off summary;<br/>2. **Click-to-Verify Evidence Pills** opening `evidence_refs` and one-click offline `bundle.html`;<br/>3. Write-back impact preview, `payload_hash` lock, and rollback plan;<br/>4. Three explicit actions: `Approve Recommended`, `Select Alternate Feasible Option` (requiring a quick override-reason tag), or `Reject / Request Input`. | Hiding trade-offs or risks; non-verifiable numbers; allowing silent overrides without capturing rationale |
| **Audit Mode (`audit`)**<br/>*Domain Owner / Risk / CoE Governance* | **Calibration & Policy Replay Console** | 1. **Decision Drift Dashboard** (projected vs. actual scatter/variance, adoption rate, top override-reason clusters);<br/>2. **Policy Replay Sandbox**: tweak redline thresholds and replay the last 90 days of sealed decision snapshots before publishing. | Silent production threshold edits without versioning; zero post-hoc outcome tracking |

**Dedicated refusal & input-gap UX**:
- **`NEEDS_INPUT`**: Render `missing_inputs[]` as a structured input-completion form (supporting direct entry or one-click delegation to the owning role), resuming Stage 2-5 in place once completed.
- **`REFUSED`**: Render a clear neutral constraint-conflict or out-of-scope card detailing binding bottlenecks and offering safe next steps (relax soft criteria to re-simulate or route to manual exception review).

### 4.4 Frontend-to-Harness Integration Contract

The main product frontend consumes [`@agentlab/sdk`](../../packages/sdk-ts/README.md) (or via its BFF) across four clean seams, avoiding any re-implementation of provenance or auditing UI:
1. **Evaluation & assumption simulation**: `POST /api/harness/decisions` (with SSE stage events) and `POST /api/harness/decisions/{id}/simulate` for live slider recomputation.
2. **Zero-rewrite evidence drill-down**: Hover/click pills read `evidence_refs`, while deep audit actions open `/api/harness/runs/{run_id}/verify`, `/proof.json`, or standalone offline `/bundle.html`.
3. **Sign-off & external receipts**: Reuse platform `Task` (`/api/tasks/{id}/respond`) and `ActionRecord` (`/api/actions/{id}`) streams to display approval sign-offs and ERP/MES write-back receipts.
4. **Contextual copilot follow-ups**: Right-hand follow-up drawer sends ad-hoc questions to `/api/harness/sessions/{id}/turns` sharing the exact sealed evidence ledger.

---

## 5. Platform Core Extensions & Phased Implementation Roadmap

### 5.1 Three Structural Extensions Needed in Platform Core

1. **Entity actions & constraint metadata ([`models_ontology.py`](../../backend/app/db/models_ontology.py))**:
   - Extend `CanonicalEntity` with `action_bindings` (`{id, name, capability_name, arg_mapping, min_autonomy_level, rollback_capability, status}`) and `constraint_rules` (`{id, expression, severity: "hard"|"soft", freshness_ttl_seconds, status}`), governed by the existing `proposed -> confirmed` workflow and optimistic locking.
2. **L1-L4 execution bridge & TOCTOU re-verification (`decision/execution.py` -> [`actions.py`](../../backend/app/process/actions.py))**:
   - Encapsulate `L1` (read-only), `L2` (create multi-sign `Task` -> re-verify facts on approval -> execute `ActionRecord`), `L3` (evaluate guardrail expressions -> re-verify and execute inside bounds, escalate to `L2` outside bounds), and `L4` (circuit breaker + external real-time engine contract).
3. **Decision log & drift calibration loop (`decision_logs` table + `scheduler`)**:
   - Store `request_id`, `method_id@version`, `policy_version`, `status`, `recommended_option_id`, `chosen_option_id`, `override_reason_tags`, `projected_metrics`, `assumptions`, `action_record_ids`, `run_id`, `manifest_hash`, `outcome_due_at`, `actual_metrics`, and `drift_report`.
   - Schedule periodic outcome harvesting via `SemanticMetric` queries, emitting `decision.drifted` webhooks and reviewable calibration proposals when drift exceeds bounds.

### 5.2 Phased Implementation Roadmap & Acceptance Gates (P0 -> P1 -> P2)

| Phase | Core Deliverables | Verifiable Acceptance Gates |
| :--- | :--- | :--- |
| **P0: Decision Harness Core** | `packages/harness/src/agentlab_harness/decision/{schema,methods,constraints,engine}.py`; `decision` mode; `POST /api/harness/decisions` & `/simulate`; 6-item Pre-Flight gate; MCP/A2A/OpenAI decision entrypoints; reference solver `mfg-order-quote-gate@1.0.0` | 1. Strict schema tests cover `RECOMMENDED`, `NEEDS_INPUT`, and `REFUSED`;<br/>2. Infeasible options are 100% blocked from recommendation;<br/>3. Every evaluated decision seals with SHA-256 `proof.json` / `bundle.html`;<br/>4. All new `/api/*` routes pass `test_access_key_gate.py` |
| **P1: Ontology Actions, Bounded Simulation & L1-L4 Bridge** | `CanonicalEntity.action_bindings` & `constraint_rules`; `decision/simulation.py` (LHS sampling / seeded Monte Carlo / Goal-Seek safety margins / Pareto pruning / budget guard) & HiGHS tools; `decision/execution.py` bridging `Task` + `ActionRecord` + TOCTOU re-check | 1. Identical `request_id` / `seed` replays produce bit-exact simulation results and `max_evaluations` halts cleanly;<br/>2. Stale capacity/inventory drift after L2 approval halts write-back and requests re-confirmation;<br/>3. Out-of-bounds L3 cases automatically escalate to L2 `Task`;<br/>4. `simulated` dry-run and `unknown` `lookup` reconciliation pass end-to-end |
| **P2: `DecisionLog` Calibration & First Vertical Pilot** | `decision_logs` persistence + `scheduler` T+N outcome harvesting + Decision Drift & `decision.drifted` webhook; reusable Decision UI primitive kit (3 mode shells + `<DomainVisualSlot>`) powering the first vertical pilot (rush-order quote or slow-moving inventory) in 30-day shadow mode | 1. 100% of human option overrides record structured rationale;<br/>2. Historical Policy Replay executes deterministically over sealed snapshots;<br/>3. Onboarding a second decision method requires `ui_schema` configuration only to reuse approval and workbench views;<br/>4. Pilot reports verified adoption rate, forecast variance, and quantified financial impact |
