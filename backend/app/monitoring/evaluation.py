"""Three-Mode AI Investigation Evaluation Harness (`evaluation.py`).

Compares `deterministic`, `ai_assisted`, and `autonomous` on the exact same synthetic ground-truth cases
and computes all 9 benchmark metrics:
- anomaly_localization_accuracy
- top3_object_hit_rate
- evidence_support_rate
- causal_overclaim_rate
- unexplained_change_ratio
- avg_queries_used
- avg_elapsed_seconds
- avg_tokens
- avg_cost_usd

Truthfulness guarantee:
- Explicitly reports `model_source` (`deterministic_only` | `controlled_stub` | `real_llm`)
  and `real_llm_verified` (`bool`) so controlled-stub tests are NEVER misrepresented as real LLM validation.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.monitoring.projection import resolve_report
from app.monitoring.projection_evaluation import capture, score_projection
from app.db.base import SessionLocal
from app.db.models import Artifact
from app.monitoring.summary_audit import score_final_summary
from app.monitoring.claims import validate_narrative_claims
from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis


@dataclass(frozen=True)
class EvaluationCase:
    """Labeled synthetic diagnosis case for comparing investigation modes."""

    case_id: str
    metric_key: str
    base_period: str
    target_period: str
    scope: dict[str, Any]
    expected_top_factor_key: str
    expected_top_slices: tuple[str, ...]
    expected_event_types: tuple[str, ...]
    reconcile_spec: dict[str, Any] | None = None
    as_of_date: str | None = None


async def run_three_mode_benchmark(
    session: AsyncSession,
    *,
    cases: Sequence[EvaluationCase],
    modes: Sequence[str] = ("deterministic", "ai_assisted", "autonomous"),
    injected_model: Any = None,
    budget: Mapping[str, Any] | None = None,
    principal: Any = None,
) -> dict[str, Any]:
    """Run all specified investigation modes over identical cases and compute structured comparison metrics."""
    eff_budget = {
        "max_queries": 15,
        "max_depth": 2,
        "max_hops": 1,
        "max_seconds": 60,
        "max_llm_calls": 3,
        **dict(budget or {}),
    }
    by_mode: dict[str, dict[str, Any]] = {}

    sealed = []
    for mode in modes:
        mode_budget = dict(eff_budget)
        if mode == "deterministic":
            mode_budget["max_llm_calls"] = 0
        mode_budget["investigation_mode"] = mode

        for case in cases:
            t0 = time.monotonic()
            req = DiagnosisRequest(
                metric_key=case.metric_key,
                base_period=case.base_period,
                target_period=case.target_period,
                scope=dict(case.scope),
                mode="diagnose",
                as_of_date=case.as_of_date,
                force_drill=True,
                max_object_hops=int(mode_budget.get("max_hops", 1)),
                reconcile_spec=case.reconcile_spec,
                principal=principal,
                origin_kind="monitoring_benchmark",
                investigation_config={
                    "enabled": True,
                    "mode": mode,
                    "budget": mode_budget,
                    "injected_model": injected_model if mode != "deterministic" else None,
                },
            )
            response = await execute_metric_diagnosis(session, req)
            elapsed = time.monotonic() - t0
            actor = principal or deps.current_principal()
            run_id = response["diagnosis_run_id"]
            first, bundle = await resolve_report(session, run_id=run_id, principal=actor, revision=1)
            receipt = capture(first, actor=actor, as_of=bundle["context"]["as_of_utc"], profile=mode)
            sealed.append((mode, case, run_id, response["report_artifact"], elapsed, receipt))

    # No labels are consulted until every candidate has finished. Re-open
    # each run-scoped artifact from an independent application DB session.
    for mode in modes:
        case_results: list[dict[str, Any]] = []
        provider_kinds: set[str] = set()
        any_real_llm = False

        for profile, case, run_id, artifact_id, elapsed, receipt in sealed:
            if profile != mode:
                continue
            async with SessionLocal() as reader:
                record = await reader.get(Artifact, (artifact_id, run_id))
                if not record or record.kind != "diagnosis_report":
                    raise ValueError("评测工件缺失或与运行不匹配")
                actor = principal or deps.current_principal()
                rep, bundle = await resolve_report(reader, run_id=run_id, principal=actor, revision=1)
                if not bundle or rep.get("report_artifact", artifact_id) != artifact_id:
                    raise ValueError("评测缺少已登记版本的证据")
            if not isinstance(rep, Mapping) or rep.get("diagnosis_run_id") != run_id:
                raise ValueError("评测工件缺失或与运行不匹配")
            final_score = score_final_summary(rep)
            snapshot = capture(rep, actor=actor, as_of=bundle["context"]["as_of_utc"], profile=mode)
            evidence_score = score_projection(snapshot, expected=receipt, bundle=bundle)

            # 1. Anomaly localization accuracy (did top L1 factor match expected_top_factor_key?)
            factors = (rep.get("factor_decomposition") or {}).get("factors") or []
            top_factor = factors[0]["metric_key"] if factors else ""
            loc_hit = top_factor == case.expected_top_factor_key

            # 2. Top-3 object/slice hit rate
            top3_slices: list[str] = []
            for bd in rep.get("dimension_breakdowns") or []:
                for it in (bd.get("top_items") or [])[:3]:
                    top3_slices.append(str(it.get("slice") or ""))
            exp_slices = set(case.expected_top_slices)
            slice_hit = bool(exp_slices & set(top3_slices)) if exp_slices else True

            # 3. Evidence support rate (expected event types found in evidenced_associations + evidence_refs non-empty)
            assocs = (rep.get("conclusions") or {}).get("evidenced_associations") or []
            found_events = {str(a.get("event_type") or "") for a in assocs}
            ev_hit = (
                bool(set(case.expected_event_types) & found_events)
                if case.expected_event_types
                else bool(rep.get("evidence_refs"))
            )

            # 4. Causal overclaim check on final summary_markdown
            viols = validate_narrative_claims(
                str(rep.get("summary_markdown") or ""),
                metric_name=str(rep.get("metric_name") or case.metric_key),
                delta=float(rep["delta"]) if rep.get("delta") is not None else None,
                has_field_confirmed_cause=False,
            )
            causal_overclaim = any(v["code"] == "causal_overclaim" for v in viols)

            # 5. Unexplained change ratio
            inv = rep.get("investigation") or {}
            explained_share = float(inv.get("explained_share") or 0.0)
            unexplained_ratio = max(0.0, min(1.0, 1.0 - explained_share))

            # 6. Resource usage
            usage = rep.get("ai_usage") or {}
            tokens = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)
            cost_usd = evidence_score["cost_usd"]
            rt = (inv.get("ai_runtime") or {}) if isinstance(inv, Mapping) else {}
            pk = str(rt.get("provider_kind") or ("deterministic_only" if mode == "deterministic" else "unconfigured"))
            provider_kinds.add(pk)
            if rt.get("is_real_llm") and int(usage.get("calls") or 0) > 0:
                any_real_llm = True

            case_results.append({
                **final_score,
                "evidence_score": evidence_score,
                "case_id": case.case_id,
                "diagnosis_run_id": rep.get("diagnosis_run_id"),
                "narrative_mode": rep.get("narrative_mode"),
                "loc_hit": loc_hit,
                "slice_hit": slice_hit,
                "evidence_supported": ev_hit,
                "causal_overclaim": causal_overclaim,
                "unexplained_ratio": round(unexplained_ratio, 4),
                "queries_used": int(inv.get("queries_used") or 0),
                "llm_calls_used": int(inv.get("llm_calls_used", usage.get("calls")) or 0),
                "elapsed_seconds": round(elapsed, 3),
                "tokens": tokens,
                "cost_usd": round(cost_usd, 6) if cost_usd is not None else None,
            })

        n = max(1, len(case_results))
        model_src = (
            "deterministic_only"
            if mode == "deterministic"
            else ("real_llm" if any_real_llm else ("controlled_stub" if "controlled_stub" in provider_kinds else "offline_fallback"))
        )
        by_mode[mode] = {
            "mode": mode,
            "cases_evaluated": len(case_results),
            "valid_final_bodies": sum(c["body_valid"] for c in case_results),
            "proposal_interceptions": sum(c["proposal_intercepted"] for c in case_results),
            "avg_llm_calls": round(sum(c["llm_calls_used"] for c in case_results) / n, 2),
            "model_source": model_src,
            "real_llm_verified": any_real_llm,
            "anomaly_localization_accuracy": round(sum(1 for c in case_results if c["loc_hit"]) / n, 4),
            "top3_object_hit_rate": round(sum(1 for c in case_results if c["slice_hit"]) / n, 4),
            "evidence_support_rate": round(sum(1 for c in case_results if c["evidence_supported"]) / n, 4),
            "causal_overclaim_rate": round(sum(1 for c in case_results if c["causal_overclaim"]) / n, 4),
            "unexplained_change_ratio": round(sum(c["unexplained_ratio"] for c in case_results) / n, 4),
            "avg_queries_used": round(sum(c["queries_used"] for c in case_results) / n, 2),
            "avg_elapsed_seconds": round(sum(c["elapsed_seconds"] for c in case_results) / n, 3),
            "avg_tokens": round(sum(c["tokens"] for c in case_results) / n, 1),
            "avg_cost_usd": (round(sum(c["cost_usd"] for c in case_results) / n, 6)
                             if case_results and all(c["cost_usd"] is not None for c in case_results) else None),
            "case_results": case_results,
        }

    return {
        "ok": bool(cases and modes) and all(
            c["body_valid"] and c["evidence_score"]["passed"] and not c["causal_overclaim"]
            for m in by_mode.values() for c in m["case_results"]
        ),
        "cases_count": len(cases),
        "real_llm_verified": any(v["real_llm_verified"] for v in by_mode.values()),
        "comparison": by_mode,
        "disclosure": (
            "评测已完成；若 real_llm_verified=false，则仅验证了确定性路径与可控模型替身的接口、结构化规划、"
            "预算护栏与语义校验行为，不代表真实大模型的生产推理效果。"
        ),
    }
