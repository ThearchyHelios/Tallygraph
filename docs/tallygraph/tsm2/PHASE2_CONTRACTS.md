# TallyGraph TSM 2.0 — Phase 2 Synchronized Contracts & Acceptance Redlines (R1-Hardened)

**Branch**: `arch/tsm2-phase2` (branched cleanly from tag `tsm2-phase1-accepted@81dd2e89`; Phase 1 preserved worktrees `P`/`H3`/`L` remain 100% read-only untouched).  
**Frozen Contract Package (Strictly Acyclic Layering)**:
- Tier 0: `backend/app/tally/v2_contracts/tsm_ir.py`
- Tier 1: `backend/app/tally/v2_contracts/proofs.py` & `llm_protocol.py`
- Tier 2: `backend/app/tally/v2_contracts/tse_plan.py` & `host_storage.py`
- Tier 3: `backend/app/tally/v2_contracts/phase2_temporal.py` & `__init__.py`

**Python Venv & Test Command**:
```bash
PYTHONPATH="$PWD/packages/harness/src:$PWD/backend" /Users/yilunjiang/llmplayground/backend/.venv/bin/python -m pytest backend/tests/<file>.py -v
```
**Dual-Model Verification Policy (A2)**:
- **Primary Live Model**: `openai_compatible` · `https://litellm.ike-data.com/v1` · `deepseek-v4.1-flash-1214` (`extra.reasoning_hint="enable_thinking"` or `"none"`, API key injected ONLY via runtime env var — NEVER committed to git or logs).
- **Control Regression Model**: Local LM Studio `qwen/qwen4-35b-a3b` (keyless).

---

## 8 Non-Negotiable Phase 2 Acceptance Redlines (`R-P2-1` ~ `R-P2-8`)

- **R-P2-1 (Multi-Role & Temporal Entity Relations — `EntityRelation` Runtime)**:
  - Lift static-only gate in `tse/planner_v2.py` to support `temporal_mode` in `{"static", "scd2_interval", "as_of"}`, multi-role joins of the same dimension table under distinct `edge_id`/`role`/`exposed_terms` (e.g., `order_dept` anchored at `fact_day` vs `current_dept` anchored at `period_end` or `as_of_date`), AND cross-source pinned dimension lookups (`LookupNode` linked via `JoinNode.right_id`).
  - **Frozen Temporal Semantics**:
    - `fact_day`: evaluate SCD-2 `[valid_from, valid_to)` at each fact row's business day (`day_term`).
    - `period_end`: evaluate SCD-2 at the **last included business day** (`period.end - timedelta(days=1)`) in `binding.calendar.zone`.
    - `as_of_date`: project timezone-aware `as_of` through `binding.calendar` (`zone` + `cutoff`) to its business date; REQUIRES `known_at_col` on the relation AND `known_at_column` on the parent fact.
    - **Bi-temporal SCD-2 closure order**: `known_at <= as_of` → unique latest revision per stable key `(join_keys_right, valid_from_col)` (ties fail closed!) → exclude `cancelled_col` → half-open `[valid_from, valid_to)` interval lookup (`valid_from <= anchor AND (valid_to IS NULL OR anchor < valid_to)`).
  - **Unified Source-Pin Contract**: `tse/planning.py:v2_source_requirements` MUST include `graph.binding.relations` (`to_source_id`, `snapshot_id`) alongside facts, rosters, and batch controls; `tse/pushdown.py`, `tse/executor_v2.py`, `host/service.py`, and `tae/requirements.py` MUST validate exact dimension `source_pins` (and split cross-source dimension lookups from the one-statement-per-fact loop).
  - Every executed relation emits a verified `TemporalJoinProof` proving `joined_rows == input_fact_rows`, `max_matches_per_fact <= 1`, `unmatched_rows <= input_fact_rows` (and `== 0` when `unmatched_policy == "reject"`), `overlap_violations == 0`, actual `to_source_pin`, and `statement_digests`.
- **R-P2-2 (Bi-Temporal Fact Restoration & Lifecycle Closure — `valid_time` × `known_at`)**:
  - Full runtime execution across SQLite, PostgreSQL 18, and MySQL 8 for `latest`, `increments` (strict `1..n` sequence continuity — gap or repeat fails closed with `revision_sequence`), `cancelled`, and `effective_view` combined with timezone-aware `as_of`.
  - **Revision Identity vs Moved-Day Policy**: `FactSpec.moved_day_policy` explicitly separates `"day_scoped"` (revision keys scoped per `(day, grain)`) vs `"reject_moved_day"` (entity-scoped revision identity that fails closed when a grain key moves across business days instead of silently splitting into two facts; `tse/pushdown.py` and `tse/assurance.py` MUST enforce `moved_day_policy` before day bucketing/closure!).
  - Strict effective order (`implementation.md §2.3`): `known_at <= as_of` → revision closure → cancellation exclusion → business calendar day bucketing → temporal role lookup → shared population `P`.
  - Missing `known_at_column` when `as_of` is requested MUST fail closed (`unsupported_as_of`); never fabricate historical knowledge.
- **R-P2-3 (Rule Inheritance, Effective-Period Slicing & Zero-Data MDD Conflict Adjudication — `RuleLayer`)**:
  - Lift `rule_layers` blocker in `tse/planner_v2.py` via `tsm/rules.py` implementing `RuleCompiler` backed by `tsm/logic.py` MDD.
  - **Frozen 3-Valued Semantics (`implementation.md §2.4`)**:
    - `"population"` is reserved and forbidden as an `operand_id`.
    - `applies_to` uses **TRUE-only** guard (`applies_to IS TRUE`; `FALSE` or `NULL/UNKNOWN` retains parent inheritance).
    - `effect == "require"`: on `applies_to IS TRUE`, row passes iff `predicate IS TRUE`.
    - `effect == "exclude"`: on `applies_to IS TRUE AND predicate IS TRUE`, row is excluded.
    - `effect == "include"`: MUST list ancestor(s) in `overrides`; replaces overridden ancestors ONLY on `applies_to IS TRUE` (passing when `predicate IS TRUE`), retaining parent outside `applies_to`.
    - **Zero implicit priority/order override**: two active layers on the same `target_scope` with overlapping effective windows and overlapping applicability domains that neither override each other nor are proven mutually exclusive/equivalent by MDD MUST fail closed with `RuleConflictWitness` (`counterexample_proved` with `typed_witness`, or `mdd_unknown_fail_closed` on unknown/budget overflow).
  - **Compilation & Verification**:
    - Compile per `(fact_id, day_term, target_scope)` into a gap-free `CompiledRuleSchedule` (1 identity slice when 0 rules; up to 129 slices for 64 layers, explicit overflow refusal above 129).
    - `tse/planner_v2.py` separates `request.scope_filters` cleanly from compiled `RuleLayer` predicates in `verify_logical_plan` (recompiling to verify IDs, predicates, and `mdd_proof_digest`) and `tse/executor_v2.py` uses `accumulator.filter_expr` (which incorporates operand-scoped `RuleLayer`s).
- **R-P2-4 (Multi-Fact Alignment, Per-Fact Assurance & Sparse Events — `AlignNode`)**:
  - Verified 2–3 fact execution (`output` + `plan` + `capacity`, or `orders` + `returns`) on SQLite, PostgreSQL 18, and MySQL 8: distinct outer-aligned `AggregateNode` branches with identical `group_terms == align_terms`, strict `retain_parent_total=True`, `missing_group` (`unknown` vs `structural_zero`), and one-sided entry/exit member pairing.
  - **Per-Fact Proof Separation**: `AssuranceReceipt.fact_proofs` records per-fact `FactAssuranceProof` (`achieved_level`, `raw_row_count`, `verified_empty_days`, `missing_days`, `control_digest`, `source_pin`, `statement_digests`, `join_proofs`, `rule_schedule_digests`). One fact's empty/zero day NEVER masks another fact's `missing_days` or justifies another fact's zero parent in `tae/requirements.py`.
  - Offline replay verifies EVERY fact's `FactAssuranceProof`, `TemporalJoinProof`, `CompiledRuleSchedule` digest, statement digests, and `as_of`.
- **R-P2-5 (Phase 2 AI Active Learning — Multi-Role, Temporal & Rule-Conflict Probes)**:
  - Backward-compatible extension of `tsm/knowledge.py` & Host learning protocol (`learn_tasks`, `learn_native`, `learn_output`, `active_learning`, `learn_inquiry`, `learn_reextract`) with prompt version bumping (preserving old Phase 1 receipts!).
  - Budgeted read-only probes `check_relation_cardinality` (`RelationProbeSpec`) and `check_temporal_coverage` (`TemporalProbeSpec`) using T-tags (`table`, `dimension_table`), catalog-checked `Column` names, and JSON-Schema-portable `JoinKeyPair` objects (reusing `host/learning_checks.py` metering with `args["table"]`). Zero raw SQL in probe specs; bounded sanitized `ProbeContrastSummary` output.
  - Single shared `SemanticProjectionDigest` consumed uniformly by `learn_registration.py`, `trials.py`, `learn_reextract.py`, and `learn_signing.py` (with per-fact `fact_controls: dict[Key, RosterBinding]` on `RegistrationCommandV2`/`RegistrationRecord`).
- **R-P2-6 (Bi-Temporal Restatement, Qualification Attribution & Multi-Fact C07 in TAE)**:
  - Implement `BiTemporalRestater` in `tae/version.py` (`restate_bitemporal`): verify every cell via `tae/requirements.py` (authorized release/graph, `period`, `as_of`, `source_pins`, `actor_domain`, `groups`, `scope_filters`, `purpose="restate"`, `C10`, L2/L3 parents), normalize `daily_rate` once, scale `×100` ONLY for `percentage_points`, reject `relative`, permit same release (`qualification_and_rule_delta="0"`) or same instant/pins (`data_revision_delta="0"`), and return `status="insufficient_evidence"` (never fake deltas) when history/common domain is missing.
  - Remove overly restrictive distinct-release/distinct-window assumptions blocking pure bi-temporal restatement in `tae/version.py`, `host/service.py`, and `host/revision.py`.
  - Full C07 multi-fact formula decomposition and multi-role dimension drilldown (`C05`/`C06`/`C07`) preserving parent totals & post-attribution display mask `D` (`hidden_net`).
  - **Identity & Glossary Precision (R1 P1)**: `tsm/identity.py:executable_identity` MUST exclude dimension `snapshot_id`, `RuleLayer.priority`, and list order (normalizing order) while preserving `temporal_anchor`, `unmatched_policy`, `moved_day_policy`, `effect`, `applies_to`, and `target_scope`; `tsm/glossary.py:GlossaryRenderer` MUST render approved `target_scope`, `applies_to`, `effect`, and role `temporal_anchor` distinctly (never rendering opposite `include`/`exclude` identically!); `host/access.py` MUST mask new relation physical names.
- **R-P2-7 (Zero Phase 1 Regression + Real 3-DB + Dual-Model Proof)**:
  - All Phase 1 tests (1,240+) remain 100% green.
  - Real SQLite + PostgreSQL 18 + MySQL 8 execution proof for SCD-2 multi-role, bi-temporal `as_of` + `latest`/`increments`/`cancelled`, mid-period `RuleLayer` split + MDD conflict rejection, and 2–3 fact `AlignNode` + C07.
  - Dual-model live proof: primary `deepseek-v4.1-flash-1214` (`https://litellm.ike-data.com/v1`) autonomously discovering a real role/temporal attribution difference end-to-end, plus local `qwen/qwen4-35b-a3b` control regression (0 fatal 422s).
- **R-P2-8 (Three-Way Separation of Powers)**:
  - Author Codex != Adversarial Reviewer Codex (`R1`/`R1b`) != Independent Final Acceptance Codex (`R2`) != Chief Architect Gate.

---

## Strict Phase 2 File Ownership (Exhaustive — Zero Overlap)

- **Chief Architect (Frozen — Workers MUST NOT edit!)**:
  - `backend/app/tally/v2_contracts/*` (`tsm_ir.py`, `proofs.py`, `tse_plan.py`, `host_storage.py`, `llm_protocol.py`, `phase2_temporal.py`, `__init__.py`)
  - `backend/app/tally/editions.py`
  - `backend/app/providers/factory.py`
  - `backend/tests/test_tally_v2_contracts.py`, `backend/tests/test_tally_v2_phase2_contracts.py`
  - `docs/tallygraph/tsm2/*`
- **Codex-P2-W1 (TSM Rule Compiler + MDD Conflict Witness + Glossary/Identity + Bi-Temporal & Multi-Fact TAE)**:
  - Create: `backend/app/tally/tsm/rules.py`
  - Own: `backend/app/tally/tsm/{logic.py, ir.py, glossary.py, identity.py, capabilities.py, evaluation.py, graph.py, binding.py, predicates.py, legacy.py}`, `backend/app/tally/tae/{version.py, analysis.py, formula.py, contributions.py, requirements.py, axes.py, probes.py}`.
  - Tests: `backend/tests/test_tally_p2_tsm_rules_tae.py`.
- **Codex-P2-W2 (TSE Temporal/Multi-Role Joins + Bi-Temporal Lifecycle + RuleLayer Lowering + Multi-Fact Align & Assurance)**:
  - Own: `backend/app/tally/tse/{planner_v2.py, pushdown.py, executor_v2.py, assurance.py, database.py, aggregate.py, facts.py, planning.py, rollup.py, reader.py, request.py, projection.py, calendar.py, qualified.py}`, `backend/app/data/tally_readonly.py`.
  - Tests: `backend/tests/test_tally_p2_tse_temporal_multifact.py`.
- **Codex-P2-W3 (AI Active Learning 2.2: Role/Temporal/RuleLayer Proposals, Probes & Dual-Model Wire)**:
  - Own: `backend/app/tally/tsm/knowledge.py`, `backend/app/tally/host/{learn_tasks.py, learn_native.py, learn_output.py, learn_guard_reads.py, learn_guard_models.py, active_learning.py, learn_inquiry.py, learn_reextract.py, learn_protocol.py, learning_checks.py, learning_turn.py, learn_preflight.py}`.
  - Tests: `backend/tests/test_tally_p2_active_learning.py`.
- **Codex-P2-W4 (Host Governance, Bi-Temporal Restatement API, ReviewPacket Contrasts & Frontend UI)**:
  - Own: `backend/app/tally/host/{learning.py, learning_events.py, learn_registration.py, learn_signing.py, learn_completeness.py, learn_dispositions.py, learn_inventory.py, learn_consequences.py, learn_eligibility.py, learn_omissions.py, trials.py, governance.py, service.py, revision.py, actions.py, records.py, probing.py, probe_replay.py, versions.py, access.py}`, `backend/app/db/models_tally.py` (only if additive storage columns/indexes needed), `backend/app/api/tally.py`, `packages/sdk-ts/src/tally.ts`, `frontend/src/pages/tally/*`.
  - Tests: `backend/tests/test_tally_p2_host_bitemporal_ui.py`.

## Staged Merge & Interface Sequencing (Zero Circular Blocking)
1. **Wave 1 (Parallel)**: Launch **P2-W1** (TSM rules/MDD + TAE bi-temporal/C07) & **P2-W3** (Active Learning `Proposal` extensions + `RelationProbeSpec`/`TemporalProbeSpec` in `learning_checks.py`) in parallel against frozen `v2_contracts` (note: `P2-W1` does NOT depend on `P2-W3` — `ir.py` continues compiling existing `Proposal`, and `P2-W3` exposes backward-compatible additive fields on `Proposal`!).
2. **Wave 2 (Parallel after P2-W1 R1-approved merge)**: Rebase & run **P2-W2** (TSE temporal joins + `LookupNode` + `tsm/rules.py` lowering + per-fact `FactAssuranceProof` + multi-fact `AlignNode`) & **P2-W4** (Host/API/UI bi-temporal restatement + `fact_controls` + shared `SemanticProjectionDigest`, rebased on `P2-W1`+`P2-W3`)!
   - *(Or run `P2-W2` concurrently with `P2-W1` against `RuleCompiler` protocol and rebase onto merged `P2-W1` before R1b review!)*
3. **Final Integration & Acceptance**: `Codex-P2-Glue` wires end-to-end flows + full Phase 1+2 regression → R1 review → `Codex-R2` independent 3-DB + Dual-Model (`deepseek-v4.1-flash-1214` + `qwen/qwen4-35b-a3b`) final acceptance.
