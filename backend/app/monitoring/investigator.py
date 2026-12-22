"""Budget-bounded Autonomous Investigation Agent loop (`investigator.py`).

Operates strictly inside already-authorized scopes and datasources:
- Supports three unified modes: `deterministic`, `ai_assisted`, `autonomous`.
- Deterministic Python operators compute ALL numbers (`verify_factor_decomposition`,
  `run_dimension_drilldowns`, Harness L3 event enrichment).
- In `autonomous` mode (with `max_llm_calls > 0`), invokes AgentLab's configured chat model via
  `ai_runtime.resolve_monitoring_llm` + `build_llm_planner_fn` (or injected `planner_fn`), enforcing
  strict Pydantic `StructuredInvestigationPlan`, server-side whitelist, cycle guard, and hard budgets.
- When `max_llm_calls == 0` or `investigation_mode == "deterministic"`, NEVER calls any LLM.
- When the configured provider is unavailable/offline, gracefully falls back to deterministic
  evidence-gap planning while honestly reporting `ai_runtime.provider_kind` & `is_real_llm`.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
import inspect
import time
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DataSource
from app.db.models_metrics import SemanticMetric
from app.monitoring.ai_runtime import build_llm_planner_fn, resolve_monitoring_llm
from app.monitoring.drilldown import run_dimension_drilldowns
from app.monitoring.evaluator import opt_float, opt_int
from app.monitoring.quality import ReconciliationSpec
from app.providers.usage import Meter


@dataclass(frozen=True)
class InvestigationBudget:
    max_queries: int = 12
    max_depth: int = 2
    max_hops: int = 1
    max_seconds: float = 60.0
    max_llm_calls: int = 3
    sufficiency_share: float = 0.80

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "InvestigationBudget":
        d = dict(raw or {})
        return cls(
            max_queries=max(1, opt_int(d, "max_queries", 12)),
            max_depth=max(0, opt_int(d, "max_depth", 2)),
            max_hops=max(0, opt_int(d, "max_hops", 1)),
            max_seconds=max(1.0, opt_float(d, "max_seconds", 60.0)),
            max_llm_calls=max(0, opt_int(d, "max_llm_calls", 3)),
            sufficiency_share=max(0.1, min(1.0, opt_float(d, "sufficiency_share", 0.80))),
        )


def _deterministic_next_step(
    *,
    metric_key: str,
    remaining_dims: list[dict[str, Any]],
    factor_decomp: Mapping[str, Any],
    evidenced_event_count: int,
    explained_share: float,
    sufficiency_share: float,
) -> dict[str, Any]:
    """Offline / fallback deterministic planner choosing the highest-value remaining authorized dimension."""
    if explained_share >= sufficiency_share and evidenced_event_count > 0:
        return {
            "next_action": "stop",
            "dimension": None,
            "target_metric": metric_key,
            "target_object_or_dimension": None,
            "hypothesis": "已验证因子与主切片贡献解释度达标且存在关联事件证据。",
            "known_facts": [f"已闭合量化解释度 {round(explained_share * 100, 1)}%", f"命中关联事件 {evidenced_event_count} 类"],
            "missing_evidence": [],
            "selection_reason": "满足停止条件：贡献解释度与关联事件证据均已达到阈值。",
            "expected_validation": "无需进一步下钻",
            "stop_condition": "evidence_sufficient",
            "stop_reason": "evidence_sufficient",
        }
    if not remaining_dims:
        return {
            "next_action": "stop",
            "dimension": None,
            "target_metric": metric_key,
            "target_object_or_dimension": None,
            "hypothesis": "所有已授权且未锁定的业务维度均已检查完毕。",
            "known_facts": [f"已闭合量化解释度 {round(explained_share * 100, 1)}%"],
            "missing_evidence": ["onsite_event_records"] if evidenced_event_count == 0 else [],
            "selection_reason": "无更多已授权未锁定维度可下钻。",
            "expected_validation": "待现场核查补全非结构化原因",
            "stop_condition": "no_more_authorized_dimensions",
            "stop_reason": "no_more_authorized_dimensions",
        }
    nxt = remaining_dims[0]
    top_f = ((factor_decomp.get("factors") or [{}])[0]).get("metric_name") or "主指标变化"
    return {
        "next_action": "drill_dimension",
        "dimension": str(nxt["key"]),
        "target_metric": metric_key,
        "target_object_or_dimension": str(nxt["key"]),
        "hypothesis": f"检验「{top_f}」是否集中在业务维度「{nxt.get('label') or nxt['key']}」的特定切片中。",
        "known_facts": [f"当前解释度 {round(explained_share * 100, 1)}%"],
        "missing_evidence": [f"dimension_breakdown:{nxt['key']}"],
        "selection_reason": f"按授权维度顺序检验「{nxt.get('label') or nxt['key']}」的贡献集中度。",
        "expected_validation": f"若单切片贡献占比显著，则定位主影响对象。",
        "stop_condition": f"解释度 >= {round(sufficiency_share * 100, 0)}% 或预算耗尽",
        "stop_reason": None,
    }


def _compute_explained_share(
    *,
    parent_delta: float,
    factor_decomp: Mapping[str, Any],
    breakdowns: Sequence[Mapping[str, Any]],
) -> tuple[float, float | None]:
    """Estimate deterministic explained share and unexplained residual."""
    if abs(parent_delta) <= 1e-12:
        return 1.0, 0.0
    shares: list[float] = []
    residual: float | None = None
    if factor_decomp.get("performed") and factor_decomp.get("closure_verified"):
        f_sum = sum(float(f.get("contribution") or 0.0) for f in (factor_decomp.get("factors") or []))
        residual = round(parent_delta - f_sum, 4)
        shares.append(min(1.0, max(0.0, abs(f_sum) / abs(parent_delta))))
    for bd in breakdowns:
        if bd.get("closure_verified") and bd.get("top_items"):
            top_c = sum(abs(float(x.get("contribution") or 0.0)) for x in bd["top_items"])
            shares.append(min(1.0, top_c / abs(parent_delta)))
    return (max(shares) if shares else 0.0), residual


async def run_autonomous_investigation(
    session: AsyncSession,
    *,
    metric: SemanticMetric,
    source: DataSource,
    base_period: str,
    target_period: str,
    base_value: float,
    target_value: float,
    scope: Mapping[str, Any],
    time_grain: str,
    entities: Sequence[Any],
    reconcile_spec: ReconciliationSpec | None,
    factor_decomp: Mapping[str, Any],
    initial_breakdowns: Sequence[Mapping[str, Any]],
    tree: Mapping[str, Any],
    permitted_source_ids: set[str] | None,
    budget: InvestigationBudget | None = None,
    investigation_mode: str = "deterministic",
    planner_fn: Callable[[dict[str, Any]], Awaitable[Mapping[str, Any]] | Mapping[str, Any]] | None = None,
    model_spec: Mapping[str, Any] | None = None,
    injected_model: Any = None,
    meter: Meter | None = None,
) -> dict[str, Any]:
    """Execute bounded hypothesis-driven investigation over authorized dimensions & counter-examples."""
    bud = budget or InvestigationBudget()
    eff_mode = str(investigation_mode or "deterministic").strip().lower()
    if eff_mode not in ("deterministic", "ai_assisted", "autonomous"):
        eff_mode = "deterministic"
    if bud.max_llm_calls <= 0:
        eff_mode = "deterministic"

    eff_meter = meter if meter is not None else Meter()
    started = time.monotonic()
    parent_delta = target_value - base_value

    all_dims = [dict(d) for d in (metric.dimensions or []) if isinstance(d, Mapping) and d.get("key")]
    locked_keys = {
        str(k).lower()
        for k, v in scope.items()
        if (not isinstance(v, (list, tuple, set))) or len(v) == 1
    }
    authorized_unlocked = [d for d in all_dims if str(d["key"]).lower() not in locked_keys]
    allowed_dim_keys = {str(d["key"]).lower() for d in authorized_unlocked}

    # Resolve real/stub LLM planner ONLY in `autonomous` mode with `max_llm_calls > 0`
    active_planner = planner_fn if bud.max_llm_calls > 0 else None
    ai_runtime: dict[str, Any] = {
        "mode": eff_mode,
        "provider_kind": "deterministic_only",
        "provider_name": "",
        "model_name": "",
        "is_real_llm": False,
    }
    if active_planner is not None:
        ai_runtime["provider_kind"] = "custom_callback"
    elif eff_mode == "autonomous" and bud.max_llm_calls > 0:
        chat_model, meta = await resolve_monitoring_llm(
            session,
            model_spec=model_spec,
            injected_model=injected_model,
        )
        ai_runtime.update(meta)
        if chat_model is not None:
            active_planner = build_llm_planner_fn(chat_model, meter=eff_meter, model_meta=meta)

    # Track already executed queries (prevent duplicate / cyclic queries!)
    executed_queries: set[tuple[str, str]] = set()
    all_breakdowns: list[dict[str, Any]] = [dict(b) for b in initial_breakdowns]
    additional_breakdowns: list[dict[str, Any]] = []
    for b in all_breakdowns:
        dk = str(b.get("dimension_key") or "").lower()
        if dk:
            executed_queries.add(("dimension", dk))

    # Initial queries consumed by L0–L3 + initial breakdowns
    initial_q_refs = [r for r in (tree.get("evidence_refs") or []) if str(r).startswith("Q")]
    queries_used = len(initial_q_refs) + len(all_breakdowns)
    llm_calls_used = 0
    depth_used = 0
    duplicate_queries_prevented = 0
    unauthorized_proposals_blocked = 0
    planner_mode = "deterministic"

    l3 = ((tree.get("stages") or {}).get("l3_topology_events") or {})
    enriched_events = list(l3.get("enriched_events") or [])
    pruned_events = list(l3.get("pruned_background_events") or [])

    steps_trace: list[dict[str, Any]] = []
    supporting_evidence: list[dict[str, Any]] = []
    counter_examples: list[dict[str, Any]] = []

    from app.monitoring.claims import normalize_event_enrichment

    # Collect initial supporting evidence & counter-examples (pruned events + offset factors!)
    for ev in enriched_events:
        ne = normalize_event_enrichment(ev)
        supporting_evidence.append({
            "kind": "enriched_event",
            "event_type": ev.get("event_type"),
            "lift": ne["lift"],
            "lift_status": ne["lift_status"],
            "self_history_basis": ne["self_history_basis"],
            "detail": ne["claim_clause"],
        })
    for pr in pruned_events:
        counter_examples.append({
            "kind": "control_group_counter_example",
            "event_type": pr.get("event_type"),
            "reason": pr.get("reason") or "对照组同样高频出现，排除为常规背景事件",
        })
    for off in factor_decomp.get("offset_items") or []:
        counter_examples.append({
            "kind": "offsetting_factor",
            "metric_key": off.get("metric_key"),
            "metric_name": off.get("metric_name"),
            "contribution": off.get("contribution_display"),
            "reason": "该因子变化方向与主指标总变化相反，起到部分对冲作用。",
        })

    stop_reason = "evidence_sufficient"
    max_loop_iters = max(1, min(bud.max_depth + 3, 10))
    inspected_tools: set[str] = set()

    for step_idx in range(1, max_loop_iters + 1):
        elapsed = time.monotonic() - started
        if elapsed >= bud.max_seconds:
            stop_reason = "budget_timeout"
            break
        if queries_used >= bud.max_queries:
            stop_reason = "budget_queries_exhausted"
            break
        if depth_used >= bud.max_depth:
            stop_reason = "budget_depth_reached"
            break

        explained_share, _ = _compute_explained_share(
            parent_delta=parent_delta,
            factor_decomp=factor_decomp,
            breakdowns=all_breakdowns,
        )
        remaining_dims = [
            d for d in authorized_unlocked if ("dimension", str(d["key"]).lower()) not in executed_queries
        ]
        allowed_actions = ["stop"]
        if remaining_dims:
            allowed_actions.insert(0, "drill_dimension")
        if "inspect_events" not in inspected_tools:
            allowed_actions.append("inspect_events")
        if "inspect_counter_examples" not in inspected_tools:
            allowed_actions.append("inspect_counter_examples")

        proposal: dict[str, Any]
        if active_planner is not None:
            if llm_calls_used >= bud.max_llm_calls:
                stop_reason = "budget_llm_exhausted"
                break
            llm_calls_used += 1
            try:
                raw_prop = active_planner({
                    "step": step_idx,
                    "metric_key": metric.key,
                    "metric_name": metric.name,
                    "base_period": base_period,
                    "target_period": target_period,
                    "parent_delta": round(parent_delta, 4),
                    "explained_share": round(explained_share, 4),
                    "allowed_actions": allowed_actions,
                    "remaining_dimensions": [d["key"] for d in remaining_dims],
                    "executed_dimensions": [k for _, k in sorted(executed_queries)],
                    "queries_remaining": max(0, bud.max_queries - queries_used),
                    "depth_remaining": max(0, bud.max_depth - depth_used),
                    "llm_calls_remaining": max(0, bud.max_llm_calls - llm_calls_used),
                    "enriched_events_count": len(enriched_events),
                    "counter_examples_count": len(counter_examples),
                })
                if inspect.isawaitable(raw_prop):
                    raw_prop = await raw_prop
                proposal = dict(raw_prop or {})
                planner_mode = "ai_autonomous_planned" if eff_mode == "autonomous" else "ai_planned"
            except Exception as exc:  # noqa: BLE001 - LLM offline/invalid -> deterministic fallback
                planner_mode = "planner_offline_deterministic_fallback"
                proposal = _deterministic_next_step(
                    metric_key=metric.key,
                    remaining_dims=remaining_dims,
                    factor_decomp=factor_decomp,
                    evidenced_event_count=len(enriched_events),
                    explained_share=explained_share,
                    sufficiency_share=bud.sufficiency_share,
                )
                steps_trace.append({
                    "step": step_idx,
                    "status": "planner_fallback",
                    "selected_tool": "deterministic_fallback",
                    "note": f"规划模型不可用或输出未通过结构校验（{type(exc).__name__}），已切换确定性证据缺口规划。",
                })
        else:
            proposal = _deterministic_next_step(
                metric_key=metric.key,
                remaining_dims=remaining_dims,
                factor_decomp=factor_decomp,
                evidenced_event_count=len(enriched_events),
                explained_share=explained_share,
                sufficiency_share=bud.sufficiency_share,
            )

        next_action = str(proposal.get("next_action") or ("drill_dimension" if proposal.get("dimension") else "stop")).strip().lower()

        if next_action == "stop" or (proposal.get("stop_reason") and not proposal.get("dimension") and next_action not in ("inspect_events", "inspect_counter_examples")):
            stop_reason = str(proposal.get("stop_reason") or proposal.get("stop_condition") or "evidence_sufficient")
            steps_trace.append({
                "step": step_idx,
                "status": "stopped",
                "selected_tool": "stop",
                "goal": proposal.get("hypothesis"),
                "hypothesis": proposal.get("hypothesis"),
                "known_facts": list(proposal.get("known_facts") or []),
                "missing_evidence": list(proposal.get("missing_evidence") or []),
                "selection_reason": proposal.get("selection_reason") or "",
                "expected_validation": proposal.get("expected_validation") or "",
                "stop_condition": proposal.get("stop_condition") or stop_reason,
                "hypothesis_status": "sufficient",
                "stop_reason": stop_reason,
                "queries_used": queries_used,
                "llm_calls_used": llm_calls_used,
            })
            break

        # Non-SQL structured evidence inspection tools (events & counter-examples)
        if next_action == "inspect_events":
            if "inspect_events" in inspected_tools:
                duplicate_queries_prevented += 1
                steps_trace.append({
                    "step": step_idx,
                    "status": "duplicate_query_prevented",
                    "selected_tool": "inspect_events",
                    "note": "已核查过关联事件列表，阻止重复工具调用。",
                })
                if duplicate_queries_prevented >= 2:
                    stop_reason = "duplicate_query_prevented"
                    break
                continue
            inspected_tools.add("inspect_events")
            depth_used += 1
            ev_refs = [
                r
                for ev in enriched_events
                for r in (ev.get("stat_query_ref"), ev.get("sample_query_ref"))
                if r
            ]
            steps_trace.append({
                "step": step_idx,
                "status": "executed",
                "selected_tool": "inspect_events",
                "target_scope": dict(scope),
                "goal": proposal.get("hypothesis"),
                "hypothesis": proposal.get("hypothesis"),
                "known_facts": list(proposal.get("known_facts") or []),
                "missing_evidence": list(proposal.get("missing_evidence") or []),
                "selection_reason": proposal.get("selection_reason") or "",
                "expected_validation": proposal.get("expected_validation") or "",
                "stop_condition": proposal.get("stop_condition") or "",
                "evidence_refs_returned": ev_refs,
                "hypothesis_status": "supported" if enriched_events else "inconclusive",
                "result_status": f"{len(enriched_events)}_enriched_events",
                "queries_used": queries_used,
                "llm_calls_used": llm_calls_used,
            })
            continue

        if next_action == "inspect_counter_examples":
            if "inspect_counter_examples" in inspected_tools:
                duplicate_queries_prevented += 1
                steps_trace.append({
                    "step": step_idx,
                    "status": "duplicate_query_prevented",
                    "selected_tool": "inspect_counter_examples",
                    "note": "已核查过反例与对照组排除项，阻止重复调用。",
                })
                if duplicate_queries_prevented >= 2:
                    stop_reason = "duplicate_query_prevented"
                    break
                continue
            inspected_tools.add("inspect_counter_examples")
            depth_used += 1
            steps_trace.append({
                "step": step_idx,
                "status": "executed",
                "selected_tool": "inspect_counter_examples",
                "target_scope": dict(scope),
                "goal": proposal.get("hypothesis"),
                "hypothesis": proposal.get("hypothesis"),
                "known_facts": list(proposal.get("known_facts") or []),
                "missing_evidence": list(proposal.get("missing_evidence") or []),
                "selection_reason": proposal.get("selection_reason") or "",
                "expected_validation": proposal.get("expected_validation") or "",
                "stop_condition": proposal.get("stop_condition") or "",
                "evidence_refs_returned": [c.get("event_type") or c.get("metric_key") for c in counter_examples if c.get("event_type") or c.get("metric_key")],
                "hypothesis_status": "refuted_background" if counter_examples else "inconclusive",
                "result_status": f"{len(counter_examples)}_counter_examples",
                "queries_used": queries_used,
                "llm_calls_used": llm_calls_used,
            })
            continue

        cand_dim = str(proposal.get("dimension") or proposal.get("target_object_or_dimension") or "").strip().lower()
        if not cand_dim:
            stop_reason = "no_more_authorized_dimensions"
            break

        # Server-side whitelist validation (STRICT: blocks arbitrary dims, SQL, or unauthorized fields)
        if cand_dim not in allowed_dim_keys:
            unauthorized_proposals_blocked += 1
            steps_trace.append({
                "step": step_idx,
                "status": "blocked_unauthorized_dimension",
                "selected_tool": "drill_dimension",
                "dimension": cand_dim,
                "hypothesis": proposal.get("hypothesis"),
                "hypothesis_status": "blocked",
                "note": f"维度「{cand_dim}」不在已授权且未锁定白名单内，服务端已拦截。",
            })
            if unauthorized_proposals_blocked >= 2:
                stop_reason = "unauthorized_proposal_blocked"
                break
            continue

        # Duplicate / cycle query prevention
        q_sig = ("dimension", cand_dim)
        if q_sig in executed_queries:
            duplicate_queries_prevented += 1
            steps_trace.append({
                "step": step_idx,
                "status": "duplicate_query_prevented",
                "selected_tool": "drill_dimension",
                "dimension": cand_dim,
                "hypothesis_status": "blocked",
                "note": f"检测到重复下钻维度「{cand_dim}」，已触发循环防护并阻止重复查询。",
            })
            if duplicate_queries_prevented >= 2 or not remaining_dims:
                stop_reason = "duplicate_query_prevented"
                break
            continue

        # Execute deterministic drill-down within remaining query budget
        executed_queries.add(q_sig)
        queries_used += 1
        depth_used += 1

        new_bds = await run_dimension_drilldowns(
            metric=metric,
            source=source,
            base_period=base_period,
            target_period=target_period,
            parent_base=base_value,
            parent_target=target_value,
            scope=scope,
            time_grain=time_grain,
            entities=entities,
            reconcile_spec=reconcile_spec,
            max_dims=1,
            only_dimensions=[cand_dim],
        )
        hyp_status = "inconclusive"
        if new_bds:
            all_breakdowns.extend(new_bds)
            additional_breakdowns.extend(new_bds)
            top_slice = (new_bds[0].get("top_items") or [{}])[0]
            if new_bds[0].get("closure_verified") and top_slice:
                hyp_status = "supported"
                supporting_evidence.append({
                    "kind": "dimension_drilldown",
                    "dimension": cand_dim,
                    "top_slice": top_slice.get("slice"),
                    "contribution": top_slice.get("contribution_display"),
                })
        steps_trace.append({
            "step": step_idx,
            "status": "executed",
            "selected_tool": "drill_dimension",
            "dimension": cand_dim,
            "target_scope": {**dict(scope), "_drill_dimension": cand_dim},
            "goal": proposal.get("hypothesis"),
            "hypothesis": proposal.get("hypothesis"),
            "known_facts": list(proposal.get("known_facts") or []),
            "missing_evidence": list(proposal.get("missing_evidence") or []),
            "selection_reason": proposal.get("selection_reason") or "",
            "expected_validation": proposal.get("expected_validation") or "",
            "stop_condition": proposal.get("stop_condition") or "",
            "evidence_refs_returned": [f"dimension:{cand_dim}"],
            "hypothesis_status": hyp_status,
            "result_status": new_bds[0].get("status") if new_bds else "empty",
            "queries_used": queries_used,
            "llm_calls_used": llm_calls_used,
        })

    final_explained, unexplained_residual = _compute_explained_share(
        parent_delta=parent_delta,
        factor_decomp=factor_decomp,
        breakdowns=all_breakdowns,
    )
    unexplained_notes: list[str] = []
    if final_explained < bud.sufficiency_share:
        unexplained_notes.append(
            f"当前可闭合量化证据仅解释约 {round(final_explained * 100, 1)}% 的变化幅度（阈值 {round(bud.sufficiency_share * 100, 1)}%），"
            "剩余变化尚未找到充分结构化解释。"
        )
    if unexplained_residual is not None and abs(unexplained_residual) > 0.05:
        unexplained_notes.append(f"构成因子拆解存在 {unexplained_residual:+.4f} 未解释残差，需核查口径或遗漏因子。")
    if stop_reason in ("budget_queries_exhausted", "budget_timeout", "budget_llm_exhausted"):
        unexplained_notes.append(f"自主调查因预算上限停止（{stop_reason}），可能仍有未展开的维度或关联事件。")

    return {
        "investigation_mode": eff_mode,
        "planner_mode": planner_mode,
        "ai_runtime": ai_runtime,
        "ai_usage": eff_meter.summary(),
        "stop_reason": stop_reason,
        "evidence_sufficient": bool(final_explained >= bud.sufficiency_share and len(enriched_events) > 0),
        "explained_share": round(final_explained, 4),
        "unexplained_residual": unexplained_residual,
        "unexplained_notes": unexplained_notes,
        "queries_used": queries_used,
        "depth_used": depth_used,
        "llm_calls_used": llm_calls_used,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "duplicate_queries_prevented": duplicate_queries_prevented,
        "unauthorized_proposals_blocked": unauthorized_proposals_blocked,
        "budget": {
            "max_queries": bud.max_queries,
            "max_depth": bud.max_depth,
            "max_hops": bud.max_hops,
            "max_seconds": bud.max_seconds,
            "max_llm_calls": bud.max_llm_calls,
        },
        "supporting_evidence": supporting_evidence,
        "counter_examples": counter_examples,
        "steps": steps_trace,
        "additional_breakdowns": additional_breakdowns,
    }
