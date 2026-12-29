# TallyGraph TSM 2.0 — Phase 3 Synchronized Contracts & Acceptance Redlines

**Branch**: `arch/tsm2-phase3` (branched cleanly from accepted tag `tsm2-phase2-accepted@3951213c`; Phase 1 preserved worktrees `P`/`H3`/`L` and tags `tsm2-phase1-accepted` & `tsm2-phase2-accepted` remain 100% read-only untouched).
**Frozen Contract Package (Strictly Acyclic Layering)**:
- Tier 0: `backend/app/tally/v2_contracts/tsm_ir.py` (additive pure-`metric_ref` composite graph allowance)
- Tier 1: `backend/app/tally/v2_contracts/proofs.py` & `llm_protocol.py`
- Tier 2: `backend/app/tally/v2_contracts/tse_plan.py` & `host_storage.py`
- Tier 3: `backend/app/tally/v2_contracts/phase2_temporal.py`, `phase3_planning.py` & `__init__.py`

**Python Venv & Test Command**:
```bash
PYTHONPATH="$PWD/packages/harness/src:$PWD/backend" /Users/yilunjiang/llmplayground/backend/.venv/bin/python -m pytest backend/tests/<file>.py -v
```
**Dual-Model Verification Policy (A2)**:
- **Primary Live Model**: `openai_compatible` · `https://litellm.ike-data.com/v1` · `deepseek-v4.1-flash-1214` (`extra.reasoning_hint="enable_thinking"` or `"none"`, API key injected ONLY via ephemeral process env var — NEVER committed to git, docs, or logs).
- **Control Regression Model**: Local LM Studio `qwen/qwen4-35b-a3b` (keyless).

---

## 7 Non-Negotiable Phase 3 Acceptance Redlines (`R-P3-1` ~ `R-P3-7`)

- **R-P3-1 (Pinned Cross-Metric DAG Resolution & Common Watermark Closure — `metric_ref`)**:
  - Lift the `metric_ref` execution blocker via `tsm/metrics.py` (`MetricDagResolver`) and `tse/composite.py`, supporting BOTH pure composite graphs (`facts={}`, `operands={}`, `formulas` with `metric_ref`) AND hybrid graphs (local facts + `metric_ref` children), bounded to depth `<= 16` and `<= 32` distinct transitive releases.
  - Every `MetricRef` MUST match an immutable `ReleaseWrapperV2` by `(release_id, object_id, version, fingerprint)`. Cycles (`object_id` or `release_id`), missing/mismatched pins, cross-zone calendar mismatches, unit mismatches across `add`/`subtract` (including resolved child units), or a `published` parent referencing a draft/lower-assurance child MUST fail closed.
  - Seal a `CommonWatermarkClosure` & `CompositeExecutionResultV3`: `minimum_achieved_level` equals the minimum across all children (and hybrid root local facts via `parent_has_local_facts`/`parent_local_achieved_level`, never upgraded), `common_watermark` equals the earliest UTC closed watermark across the whole DAG including hybrid root local facts via `parent_local_watermark` (or `None` with explicit `incomplete_watermarks` when any child or hybrid root local fact lacks a closed watermark). Identical child executions (`(release_fingerprint, period, as_of, groups, scope_filters, source_pins, actor_domain)`) within one composite graph (e.g., `(rev - cost) / rev`) execute once and record canonical reuse aliases in `reused_child_aliases`.
- **R-P3-2 (Factor Dependency Graphs & Linked Player Replacement Groups in C07)**:
  - Distinguish direct players, underlying primitive players, and `LinkedPlayerGroup`s derived from shared underlying operands/constraints (including across resolved `metric_ref` subgraphs).
  - When replacing a single direct player causes an illegal intermediate mixed state (`denominator_domain`, `measure_domain`, or coupled constraint violation), NEVER coerce or zero-fill that coalition state: derive canonical linked replacement groups and execute `linked_shapley` verifying every coalition state (`states[0] == base`, `states[-1] == target`, exact conservation). If no legal grouping eliminates illegal mixed states, fail closed (`illegal_mixed_state`) while preserving verified endpoints.
  - Support exact `product_integral`, `lmdi`, `shapley`, `linked_shapley`, and composite/multi-fact `member_drilldown` (explicitly refusing drilldown on non-additive children while preserving verified parent formula attribution).
- **R-P3-3 (Declarative Method Registry & Goal-Driven TAE Bounded Planner — `tae.graph/3.0.0`)**:
  - Implement declarative `MethodRegistry` and bounded backward planner `plan_analysis` (`tae/planner.py` implementing `GoalMethodPlanner`) registering C01–C08/C10 methods with preconditions, required proofs, estimated cost, and non-causal disclosures.
  - Reuses same-version certified observations (`same release_fingerprint + side + groups + source_pins_digest + actor_domain`, NEVER cross-version!), prunes strictly dominated plans while preserving distinct analytical perspectives, emits explicit `MethodRejection` for every disqualified method, and enforces `max_plan_nodes` & `max_query_cost` with honest `complete=False` + `unexplored_branches` on truncation.
  - Register **`EDITION_V3 = "tae.graph/3.0.0"`** (`analyze_v3`) in `tae/analysis.py:METHODS`, keeping `tae.graph/2.0.0` and `tae.graph/2.2.0` 100% byte-identical for historical Phase 1 & Phase 2 replay!
- **R-P3-4 (Automatic Authorized Axis Discovery & Safe-Bound Multi-Dim Combinatorial Discovery)**:
  - `tae/axes.py` (`discover_axes` implementing `AxisDiscoverer`): enumerate authorized `dimension` terms reachable via direct fact bindings or `1:1`/`N:1` relations (rejecting `1:N`/`N:M` fan-out), deduplicate by canonical `identity_signature`, compute common eligible axis intersection across facts & composite children, and emit explicit `AxisRejection` for every excluded dimension.
  - `tae/search.py` (`search_v3` / `MultiDimSearchResult`): level-by-level bounded search over certified joint cells using exact safe absolute upper bound `abs_upper_bound = sum(|net_i|)` (NEVER pruning by small net sum!). Reserve explicit marginal-cancellation exploration budget so cancelling opposing sub-segments (e.g., `+50` and `-50` netting to `0`) are guaranteed to surface; record `searched_axes`, `unvisited_axes`, `marginal_cancellation_reserved`, `cutoff_ties`, `complete`, `overlap`, and `"已检查范围内"` whenever truncated; preserve display mask `D` strictly outside search inputs (`search_scope="global"`).
- **R-P3-5 (Complex Aggregations & Verified Large-Scale Batched Pushdown Parity on 3 DBs)**:
  - Verified exact parity between SQL pushdown (`sql_pushdown`/`hybrid`) and `python_exact_ref` (`ReferenceState`) across SQLite 3.49.1, PostgreSQL 18.6, and MySQL 8.0.46 for `distinct` (text/code/identity/number under `strict_exact` & `bounded_decimal`/boolean + `NULL` policies), `avg` (exact rational, zero float drift), `min`, `max`, and `latest` (including `ambiguous_latest` fail-closed parity).
  - Verified large-scale batched execution (`>= 10,000` rows across SQLite, PostgreSQL 18.6, MySQL 8.0.46) with identical totals, grouped partitions, `CommonWatermarkClosure`, and offline `replay_proof` under bounded query/row budgets.
- **R-P3-6 (Host Composite Governance/Execution/Replay, Active Learning 2.3, SDK & Frontend UI)**:
  - Governance validates transitive `metric_ref` dependencies on draft/publish, records dependency edges, and blocks publishing against draft or lower-assurance children.
  - Host `/v2/plan`, `/v2/execute`, `/v2/records/{id}/verify` support composite `metric_ref` releases with full offline replay (zero DB opens on verify); new `/v2/plan-analysis` and `/v2/discover` endpoints expose `AnalysisPlanV3`, `AxisDiscoveryResult`, `MultiDimSearchResult`, and `tae.graph/3.0.0` with strict `access.py` masking.
  - Active Learning 2.3 (`tsm/knowledge.py`, `host/learn_*`) supports proposing composite `metric_ref` formulas over authorized published metrics with `SemanticProjectionDigest` + blind re-extraction verification (preserving Phase 1/2 replay).
  - TypeScript SDK & React UI render composite dependency closure, goal-driven method plan (selected + rejected reasons), discovered axes, and cancellation-aware multi-dim candidates with honest non-causal / `"已检查范围内"` disclosures.
- **R-P3-7 (Zero Regression + 3-DB + Dual-Model Proof + Three-Way Separation)**:
  - All Phase 1 (`1,244`) & Phase 2 (`560`) tests + exact `81dd2e89` & `3951213c` offline replays remain 100% green and byte-identical.
  - Live 3-DB matrix (SQLite 3.49.1, PostgreSQL 18.6, MySQL 8.0.46) + live dual-model proof (`deepseek-v4.1-flash-1214` + local `qwen/qwen4-35b-a3b`) + strict Author != R1 != R2 != Chief separation.

---

## Strict Phase 3 File Ownership (Exhaustive — Zero Overlap)

- **Chief Architect (Frozen — Workers MUST NOT edit!)**:
  - `backend/app/tally/v2_contracts/*`
  - `backend/app/tally/editions.py`
  - `backend/app/providers/factory.py`
  - `backend/tests/test_tally_v2_contracts.py`, `backend/tests/test_tally_v2_phase2_contracts.py`, `backend/tests/test_tally_v2_phase3_contracts.py`
  - `docs/tallygraph/tsm2/*`
- **Codex-P3-W1 (Cross-Metric DAG Compiler + Linked Shapley + Goal-Driven TAE Planner + Axis/Multi-Dim Discovery)**:
  - Create: `backend/app/tally/tsm/metrics.py`, `backend/app/tally/tae/planner.py`
  - Own: `backend/app/tally/tsm/{evaluation.py, capabilities.py, identity.py, glossary.py, ir.py}`, `backend/app/tally/tae/{formula.py, axes.py, search.py, analysis.py, requirements.py, contributions.py, version.py}`
  - Tests: `backend/tests/test_tally_p3_metrics_planner_discovery.py`
- **Codex-P3-W2 (TSE Cross-Metric Composite Execution + Common Watermark Closure + Complex States 3-DB Parity + Batched Pushdown)**:
  - Create: `backend/app/tally/tse/composite.py`
  - Own: `backend/app/tally/tse/{planner_v2.py, pushdown.py, executor_v2.py, assurance.py, aggregate.py, database.py, facts.py, planning.py, projection.py, reader.py, rollup.py}`
  - Tests: `backend/tests/test_tally_p3_tse_composite_complex.py`
- **Codex-P3-W3 (Active Learning 2.3 — Composite MetricRef Proposals & Blind Verification)**:
  - Own: `backend/app/tally/tsm/knowledge.py`, `backend/app/tally/host/{learning.py, learning_turn.py, learn_tasks.py, learn_native.py, learn_output.py, active_learning.py, learn_inquiry.py, learn_reextract.py, learning_checks.py, learn_preflight.py, learn_protocol.py, learn_inventory.py, learn_guard_reads.py, learn_coverage.py}`
  - Tests: `backend/tests/test_tally_p3_active_learning_composite.py`
- **Codex-P3-W4 (Host Governance/Service/API for Composite, Planning & Discovery + Snapshot Retention + SDK & Frontend UI)**:
  - Own: `backend/app/tally/host/{governance.py, service.py, records.py, actions.py, access.py, learn_registration.py, learn_signing.py, learn_completeness.py, learn_eligibility.py, trials.py, versions.py, revision.py}`, `backend/app/data/table_versions.py`, `backend/app/api/tally.py`, `packages/sdk-ts/src/tally.ts`, `frontend/src/pages/tally/*`
  - Tests: `backend/tests/test_tally_p3_host_api_ui.py`
