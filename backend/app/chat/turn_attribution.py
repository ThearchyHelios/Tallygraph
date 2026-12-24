"""「问数据」轮次级异动归因、事后双盲/反方核查与受管工作流固化服务。

将原本孤立在 Harness 页面中的四步确定性漏斗跨源归因、双盲独立复算、反方审稿核查与方案 3A 受管 DAG 固化能力，
无缝下沉为「问数据（`/chat`）」轮次的渐进式增强接口，所有产出的证据树与运行均按标准 `Run` + `Artifact` SHA-256 封存，
统一在「记录（`/runs`）」与「编排（`/studio`）」中闭环查看。
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Literal
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.chat.attribution_scope import UNAVAILABLE, Comparison, comparison
import app.harness  # noqa: F401  确保 packages/harness 在 sys.path 中


_ATTRIBUTION_INTENT_TOKENS = (
    "为什么",
    "为何",
    "原因",
    "归因",
    "异动",
    "暴跌",
    "突增",
    "下跌",
    "下滑",
    "激增",
    "波动原因",
    "怎么回事",
    "根因",
    "下钻",
)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def has_attribution_intent(question: str) -> bool:
    q = (question or "").strip().lower()
    if not q:
        return False
    return any(tok in q for tok in _ATTRIBUTION_INTENT_TOKENS) or any(
        w in q for w in ("why ", "root cause", "attribute", "anomaly")
    )


async def count_pending_topology(session: AsyncSession) -> dict[str, int]:
    """统计全局尚未人工确认（`status == 'proposed'`）的对象关系/事件流绑定与语义指标因子/驱动边数量。"""
    from app.data.entities import list_entities
    from app.api import deps
    from app.db.models_metrics import SemanticMetric

    if deps.restricted():
        return {"entity_candidates": 0, "metric_links": 0, "total": 0}
    ent_rows = await list_entities(session)
    entity_candidates = 0
    for ent in ent_rows:
        for rel in getattr(ent, "relations", None) or []:
            if isinstance(rel, Mapping) and rel.get("status") == "proposed":
                entity_candidates += 1
        for eb in getattr(ent, "event_bindings", None) or []:
            if isinstance(eb, Mapping) and eb.get("status") == "proposed":
                entity_candidates += 1

    links = await session.scalars(select(SemanticMetric.links).filter_by(status="enabled"))
    metric_links = 0
    for items in links:
        for lk in items or []:
            if isinstance(lk, Mapping) and lk.get("status") == "proposed":
                metric_links += 1

    return {
        "entity_candidates": entity_candidates,
        "metric_links": metric_links,
        "total": entity_candidates + metric_links,
    }


async def _collect_turn_query_evidence(
    session: AsyncSession,
    *,
    turn: Any,
) -> tuple[dict[str, dict[str, Any]], list[tuple[str, dict[str, Any]]]]:
    """从轮次关联的 `Run`（及已执行的归因运行）中提取标准 `Q1..Qn` 证据台账与快照内容。"""
    from app.api.conversations import turn_meta, turn_run_id
    from app.core.artifact_store import load as load_artifact
    from app.data.catalog import QUERY_SNAPSHOT_KIND
    from app.db.models import Artifact

    meta = dict(turn_meta(turn) or {})
    run_ids: list[str] = []
    primary_run_id = turn_run_id(turn)
    if primary_run_id:
        run_ids.append(primary_run_id)
    for tree_item in meta.get("attribution_trees") or []:
        if isinstance(tree_item, Mapping):
            ar_id = str(tree_item.get("attribution_run_id") or "").strip()
            if ar_id and ar_id not in run_ids:
                run_ids.append(ar_id)

    from app.api import deps

    run_ids = [rid for rid in run_ids if await deps.can_read_run(deps.current_principal(), rid)]
    evidence_catalog: dict[str, dict[str, Any]] = {}
    loaded_snaps: list[tuple[str, dict[str, Any]]] = []
    if not run_ids:
        return evidence_catalog, loaded_snaps

    art_rows = list(
        (
            await session.execute(
                select(Artifact)
                .where(Artifact.run_id.in_(run_ids), Artifact.kind == QUERY_SNAPSHOT_KIND)
                .order_by(Artifact.created_at.asc())
            )
        ).scalars()
    )

    seen_art_ids: set[str] = set()
    q_seq = 0
    for art in art_rows:
        if art.id in seen_art_ids:
            continue
        seen_art_ids.add(art.id)
        try:
            snap = load_artifact(art.id)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(snap, dict):
            continue
        cols = list(snap.get("columns") or [])
        rows = list(snap.get("rows") or [])
        src = str(snap.get("source") or "").strip()
        sql = str(snap.get("sql") or "").strip()
        if not src or not sql:
            continue
        q_seq += 1
        alias = f"Q{q_seq}"
        numeric_cols: list[str] = []
        for idx, c in enumerate(cols):
            if any(idx < len(r) and isinstance(r[idx], (int, float)) and not isinstance(r[idx], bool) for r in rows[:20]):
                numeric_cols.append(str(c))
        entry = {
            "kind": "query",
            "alias": alias,
            "node_id": art.node_id or "agent1",
            "exec": q_seq,
            "artifact": art.id,
            "source": src,
            "sql": sql,
            "columns": cols,
            "numeric_columns": numeric_cols,
            "rows": len(rows),
            "row_count": int(snap.get("row_count") if snap.get("row_count") is not None else len(rows)),
            "truncated": bool(snap.get("truncated", False)),
        }
        evidence_catalog[alias] = entry
        loaded_snaps.append((alias, snap))

    return evidence_catalog, loaded_snaps


async def _resolve_candidate_metric_for_turn(
    session: AsyncSession,
    *,
    turn: Any,
    explicit_metric_key: str | None = None,
    binding: Comparison | None = None,
    checked: bool = False,
) -> Any | None:
    """优先使用本轮核实的口径，普通探索问题保留手动选择。"""
    from app.api.conversations import turn_meta
    from app.semantics.metric_access import active_metrics

    if not checked:
        binding = await comparison(session, turn)
    if binding is not None:
        item = binding.choose(explicit_metric_key)
        if not item:
            return None
        current = binding.bindings.get(item["metric_key"])
        return current.metric if current else None
    if explicit_metric_key and explicit_metric_key.strip():
        _, _, rows = await active_metrics(session, keys=[explicit_metric_key.strip()])
        return rows[0] if rows else None

    meta = dict(turn_meta(turn) or {})
    grounding = meta.get("grounding") if isinstance(meta.get("grounding"), Mapping) else {}
    g_metrics = grounding.get("metrics") if isinstance(grounding, Mapping) else None
    if isinstance(g_metrics, list) and len(g_metrics) == 1:
        for gm in g_metrics:
            if isinstance(gm, Mapping) and gm.get("key"):
                _, _, rows = await active_metrics(session, keys=[str(gm["key"])])
                if rows:
                    return rows[0]

    _, _, all_metrics = await active_metrics(session)
    q_low = str(getattr(turn, "question", "") or "").lower()
    # 结合本轮查询涉及的物理表对候选口径打分，避免问题提到「月报」却盲目命中审计日志操作次数
    ev_cat, _ = await _collect_turn_query_evidence(session, turn=turn)
    queried_sql = " ".join(str(v.get("sql") or "").lower() for v in ev_cat.values())
    scored: list[tuple[int, Any]] = []
    for m in all_metrics:
        tokens = [m.key.lower(), (m.name or "").lower(), *[str(a).lower() for a in (m.aliases or [])]]
        score = 0
        if any(tok and len(tok) >= 2 and tok in q_low for tok in tokens):
            score += 20
        mtbl = str(getattr(m, "table_name", "") or "").lower()
        if mtbl and mtbl in queried_sql:
            score += 30
        if score > 0:
            if "total" in m.key.lower() or "合计" in (m.name or "") or "总" in (m.name or ""):
                score += 8
            if "audit" in m.key.lower() or "操作次数" in (m.name or ""):
                score -= 10
            scored.append((score, m))
    if scored:
        scored.sort(key=lambda x: x[0], reverse=True)
        return scored[0][1] if len(scored) == 1 or scored[0][0] > scored[1][0] else None
    return None


# 公开给决策适配层等外部模块使用的正式接口（保持旧下划线名称向后兼容）
collect_turn_query_evidence = _collect_turn_query_evidence
resolve_candidate_metric_for_turn = _resolve_candidate_metric_for_turn


async def inspect_turn_attribution_context(
    session: AsyncSession,
    *,
    turn: Any,
) -> dict[str, Any]:
    """获取问数据单轮的归因卡片列表、L0 异动下钻提示、全局待确认拓扑计数及事后核查状态。"""
    from agentlab_harness.attribution import quick_l0_anomaly_check
    from app.api.conversations import turn_meta, turn_run_id
    from app.core.artifact_store import load as load_artifact
    from app.db.models import Artifact

    meta = dict(turn_meta(turn) or {})
    run_id = turn_run_id(turn)
    reading = meta.get("intent")
    kind = reading.get("kind") if isinstance(reading, Mapping) else None
    ev_cat, snaps = await _collect_turn_query_evidence(session, turn=turn)
    pending_top = await count_pending_topology(session)

    from app.api import deps
    from app.monitoring.projection import visible_report

    viewer = deps.current_principal()
    saved_trees: list[dict[str, Any]] = []
    linked_runs = list(dict.fromkeys(
        saved["attribution_run_id"] for saved in meta.get("attribution_trees") or []
        if isinstance(saved, Mapping) and isinstance(saved.get("attribution_run_id"), str)
        and saved["attribution_run_id"]
    ))
    if run_id and run_id not in linked_runs:
        linked_runs.append(run_id)
    for rid in linked_runs:
        fresh = await visible_report(session, rid, viewer)
        if fresh and fresh.get("attribution_tree"):
            saved_trees.append(fresh["attribution_tree"])

    binding = await comparison(session, turn)
    matched_metric = await _resolve_candidate_metric_for_turn(session, turn=turn, binding=binding, checked=True)
    detected_filters: dict[str, Any] = {}
    detected_scope_label = ""
    if binding is not None:
        from app.chat.object_filters import display_names

        chosen = binding.choose(None)
        detected_filters = (chosen or {}).get("metric_filters") or {}
        # A multi-metric query can represent the same business object with different keys.
        names = dict.fromkeys(name for item in binding.metrics for name in display_names(item))
        detected_scope_label = "、".join(names)
    elif matched_metric is not None:
        from agentlab_harness.attribution.diagnostics import extract_scope_filters_for_metric
        from app.db.models import DataSource

        m_ds = await session.get(DataSource, matched_metric.source_id)
        sql_list = [str(v.get("sql") or "") for v in ev_cat.values() if v.get("sql")]
        grounding_map = meta.get("grounding") if isinstance(meta.get("grounding"), Mapping) else None
        detected_filters, detected_scope_label = extract_scope_filters_for_metric(
            metric=matched_metric,
            source_name=m_ds.name if m_ds is not None else "",
            grounding=grounding_map,
            sql_list=sql_list,
            use_turn_scope=True,
            dialect=m_ds.kind if m_ds is not None else None,
        )

    anomaly_hint: dict[str, Any] | None = None
    if matched_metric is not None and not saved_trees:
        for _alias, snap in snaps:
            cols = list(snap.get("columns") or [])
            rows = list(snap.get("rows") or [])
            if len(cols) == 2 and len(rows) >= 7:
                l0 = quick_l0_anomaly_check(cols, rows)
                if l0.get("is_anomaly"):
                    anomaly_hint = {
                        **l0,
                        "metric_key": matched_metric.key,
                        "metric_name": matched_metric.name,
                    }
                    break

    suggest_attribution = bool(
        matched_metric is not None
        and not saved_trees
        and (anomaly_hint is not None or kind == "diagnose" or has_attribution_intent(str(getattr(turn, "question", "") or "")))
    )

    # 收集本轮问数直接调用 decision_evaluate 产出的决策快照（decision_snapshot）
    decisions_out: list[dict[str, Any]] = []
    if run_id and await deps.can_read_run(viewer, run_id):
        dec_arts = list(
            (
                await session.execute(
                    select(Artifact)
                    .where(Artifact.run_id == run_id, Artifact.kind == "decision_snapshot")
                    .order_by(Artifact.created_at.desc())
                )
            ).scalars()
        )
        seen_dids: set[str] = set()
        for dart in dec_arts:
            try:
                loaded_d = load_artifact(dart.id)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(loaded_d, dict):
                continue
            did = str(loaded_d.get("decision_id") or "")
            if not did or did in seen_dids:
                continue
            seen_dids.add(did)
            sim = loaded_d.get("simulation_summary") if isinstance(loaded_d.get("simulation_summary"), dict) else {}
            decisions_out.append(
                {
                    "decision_id": did,
                    "status": loaded_d.get("status"),
                    "decision_domain": loaded_d.get("decision_domain"),
                    "method_id": (loaded_d.get("method_used") or {}).get("method_id") if isinstance(loaded_d.get("method_used"), dict) else None,
                    "recommended_option_id": loaded_d.get("recommended_option_id"),
                    "baseline_option_id": loaded_d.get("baseline_option_id"),
                    "options": (loaded_d.get("options") or [])[:4],
                    "mc_trials": sim.get("mc_trials", 0),
                    "breach_probability_by_option": sim.get("breach_probability_by_option") or {},
                    "win_probability_by_option": sim.get("win_probability_by_option") or {},
                    "hitl_required": bool(loaded_d.get("hitl_required", True)),
                    "required_approver_role": loaded_d.get("required_approver_role") or "",
                }
            )

    from app.chat.router import is_decision_intent
    from app.semantics.metric_access import active_metrics

    if binding is not None:
        all_m = [b.metric for b in binding.bindings.values()] if not binding.reason else []
    else:
        _, _, all_m = await active_metrics(session)
    # Keep the selected metric first even in a large catalog.
    ordered = ([matched_metric] if matched_metric is not None else []) + all_m
    names = {m.key: m.name for m in ordered}
    avail_metrics = [{"key": key, "name": name} for key, name in list(names.items())[:20]]

    q_text = str(getattr(turn, "question", "") or "")
    a_text = str(getattr(turn, "answer", "") or "")
    suggest_decision = kind == "decision" or is_decision_intent(q_text)
    has_forecast = bool(
        (kind == "forecast" or any(kw in q_text for kw in ("预测", "预计", "趋势", "展望", "下个月", "下季度", "未来")))
        and (
            len(ev_cat) > 0
            or any(kw in a_text for kw in ("预测", "P10", "P50", "P90", "置信区间", "预测区间", "预测值"))
        )
    )

    return {
        "turn_id": turn.id,
        "run_id": run_id,
        "has_queries": len(ev_cat) > 0,
        "query_count": len(ev_cat),
        "has_forecast": has_forecast,
        "comparison": binding.public() if binding else None,
        "candidate_metric": (
            {"key": matched_metric.key, "name": matched_metric.name}
            if matched_metric is not None
            else None
        ),
        "detected_filters": detected_filters,
        "detected_scope_label": detected_scope_label,
        "available_metrics": avail_metrics,
        "anomaly_hint": anomaly_hint,
        "suggest_attribution": suggest_attribution,
        "suggest_decision": suggest_decision,
        "decisions": decisions_out,
        "attribution_trees": saved_trees,
        "pending_topology": pending_top,
        "audits": [dict(a) for a in (meta.get("audits") or []) if isinstance(a, Mapping)],
        "solidified_workflow": (
            dict(meta["solidified_workflow"])
            if isinstance(meta.get("solidified_workflow"), Mapping)
            else None
        ),
    }


async def execute_turn_attribution(
    session: AsyncSession,
    *,
    turn: Any,
    metric_key: str | None = None,
    target_period: str | None = None,
    base_period: str | None = None,
    max_object_hops: int = 2,
    allow_proposed: bool = False,
    force_drill: bool = False,
    filters: Mapping[str, Any] | None = None,
    use_turn_scope: bool = True,
    actor: str | None = None,
) -> dict[str, Any]:
    """针对问数据某一轮执行四步确定性漏斗异动归因，封存标准 `Run` 并将归因证据树挂载到该轮元数据。

    核心授权、归因执行与封存逻辑已抽离至 `app.monitoring.diagnose.execute_metric_diagnosis`，
    本入口保留会话轮次权限上下文提取与 `turn.meta` 回写，确保会话路径与独立监控路径同源一致。
    """
    from agentlab_harness.attribution.diagnostics import extract_scope_filters_for_metric
    from app.api import deps
    from app.api.conversations import turn_meta
    from app.db.models import DataSource
    from app.monitoring.diagnose import DiagnosisRequest, execute_metric_diagnosis

    binding = await comparison(session, turn)
    if binding and binding.reason:
        raise ValueError(binding.reason)
    target_metric = await _resolve_candidate_metric_for_turn(
        session,
        turn=turn,
        explicit_metric_key=metric_key, binding=binding, checked=True,
    )
    if target_metric is None:
        raise ValueError("请明确选择本次查询中可用的归因指标。")

    eff_principal = deps.current_principal() if deps.restricted() else (actor or deps.current_principal())
    business_filters = None
    if binding:
        if (base_period and base_period != binding.base) or (target_period and target_period != binding.target):
            raise ValueError("比较日期与本次问数不一致，请重新提问。")
        base_period, target_period = binding.base, binding.target
        item = binding.choose(metric_key)
        if not item:
            raise ValueError(UNAVAILABLE)
        business_filters = dict(item.get("metric_filters") or {})
        if (business_filters and not use_turn_scope) or (filters is not None and filters != business_filters):
            raise ValueError("归因对象与本次问数不一致，请重新提问。")
        eff_filters = binding.local_filters.get(target_metric.key, business_filters)
        if set(eff_filters) != set(business_filters):
            raise ValueError(UNAVAILABLE)
    else:
        turn_meta_cur = dict(turn_meta(turn) or {})
        ev_cat_for_scope, _ = await _collect_turn_query_evidence(session, turn=turn)
        target_ds = await session.get(DataSource, target_metric.source_id)
        eff_filters, _ = extract_scope_filters_for_metric(
            metric=target_metric,
            source_name=target_ds.name if target_ds is not None else "",
            grounding=turn_meta_cur.get("grounding") if isinstance(turn_meta_cur.get("grounding"), Mapping) else None,
            sql_list=[str(v.get("sql") or "") for v in ev_cat_for_scope.values() if v.get("sql")],
            explicit_filters=filters,
            use_turn_scope=use_turn_scope,
            dialect=target_ds.kind if target_ds is not None else None,
        )

    diag = await execute_metric_diagnosis(
        session,
        DiagnosisRequest(
            metric_key=target_metric.key,
            expected_binding=binding.bindings[target_metric.key].receipt() if binding else None,
            time_grain=binding.grain if binding else None,
            base_period=base_period,
            target_period=target_period,
            scope=eff_filters,
            business_scope=business_filters,
            mode="diagnose",
            force_drill=force_drill,
            max_object_hops=max_object_hops,
            allow_proposed=allow_proposed,
            principal=eff_principal,
            origin_kind="chat_turn",
            session_id=f"chat_{turn.conversation_id}",
            turn_id=turn.id,
            question=turn.question or f"归因指标 {target_metric.name}",
            strict_scope_keys=binding is not None,
        ),
    )

    attr_run_id = str(diag["attribution_run_id"])
    from app.api import deps
    from app.monitoring.projection import authorized_report
    viewer = eff_principal if isinstance(eff_principal, deps.Principal) else deps.current_principal()
    visible = await authorized_report(session, run_id=attr_run_id, principal=viewer)
    enriched_tree = visible.get("attribution_tree")
    summary_md = visible.get("summary_markdown") or ""
    tier = str(diag.get("tier") or "formal")

    if isinstance(enriched_tree, dict):
        meta = dict(turn_meta(turn) or {})
        existing_trees = [
            dict(x)
            for x in (meta.get("attribution_trees") or [])
            if isinstance(x, Mapping)
            and not (
                x.get("metric_key") == enriched_tree["metric_key"]
                and bool(x.get("used_unconfirmed_topology")) == bool(enriched_tree["used_unconfirmed_topology"])
            )
        ]
        existing_trees.append(enriched_tree)
        meta["attribution_trees"] = existing_trees
        turn.meta = meta
        await session.commit()

    pending_top = await count_pending_topology(session)
    return {
        "ok": True,
        "attribution_tree": enriched_tree,
        "attribution_run_id": attr_run_id,
        "tier": tier,
        "summary_markdown": summary_md,
        "pending_topology": pending_top,
    }


async def execute_turn_audit(
    session: AsyncSession,
    *,
    turn: Any,
    kind: Literal["blind_recompute", "adversary"],
    actor: str | None = None,
) -> dict[str, Any]:
    """对问数据轮次已执行的 SQL 证据台账执行确定性双盲复算对账或反方审稿挑刺，并封存独立审计 `Run`。"""
    from agentlab_harness.agent import _resolve_live_or_mock_model, run_subagent_verification
    from agentlab_harness.config import load_config
    from agentlab_harness.diagnostics import diagnose_response, prove_caliber_equivalence
    from agentlab_harness.snapshot import persist_and_seal_harness_run
    from agentlab_harness.tool import HarnessToolContext, execute_and_record_query
    from app.api.conversations import turn_meta
    from app.core.artifact_store import load as load_artifact
    from app.data.sql_semantics import explain_sql_diff
    from app.db.models import DataSource

    ev_cat, orig_snaps = await _collect_turn_query_evidence(session, turn=turn)
    if not ev_cat:
        raise ValueError("该轮回答尚未包含可核查的数据库查询快照")
    orig_snap_map = dict(orig_snaps)

    cfg, _, _ = load_config()
    audit_run_id = uuid.uuid4().hex
    ctx = HarnessToolContext(
        session_id=f"chat_{turn.conversation_id}",
        turn_id=turn.id,
        run_id=audit_run_id,
        mode="governed",
        config=cfg,
        interactive_permissions=False,
    )

    lines: list[str] = []
    _, _, is_mock = await _resolve_live_or_mock_model(cfg)
    if kind == "blind_recompute":
        lines.append("### 双盲独立复算与口径语义对账结论")
        # 1. 若配置了实时模型，优先触发真正隔离原 SQL 的 @blind-recompute 子 Agent 独立编写验证 SQL
        live_recon_note = ""
        if not is_mock and turn.question:
            try:
                primary_for_blind = HarnessToolContext(
                    session_id=f"chat_{turn.conversation_id}",
                    turn_id=turn.id,
                    run_id=audit_run_id,
                    mode="governed",
                    config=cfg,
                    evidence_catalog=dict(ev_cat),
                    interactive_permissions=False,
                )
                blind_sub = await run_subagent_verification(
                    subagent_name="blind-recompute",
                    question=str(turn.question),
                    primary_ctx=primary_for_blind,
                )
                recon = blind_sub.get("reconciliation") or {}
                if recon.get("compared"):
                    eq_txt = "独立盲算 SQL 与主查询 AST 语义等价" if recon.get("sql_equivalent") else "独立盲算 SQL 与主查询存在口径差异"
                    live_recon_note = f"- **双盲隔离复算（@blind-recompute）**：{eq_txt}。"
                    for d_item in (recon.get("differences") or [])[:4]:
                        live_recon_note += f"\n  - [{d_item.get('aspect')}] {d_item.get('text')}"
            except Exception:  # noqa: BLE001
                live_recon_note = ""
        if live_recon_note:
            lines.append(live_recon_note)

        # 2. 对每条原始查询执行确定性重查、快照逐行数值一致核对，以及与受管语义口径编译 SQL 的 AST 等价证明
        for orig_alias, entry in list(ev_cat.items())[:6]:
            src_name = str(entry["source"])
            orig_sql = str(entry["sql"])
            orig_snap = orig_snap_map.get(orig_alias) or (load_artifact(str(entry.get("artifact") or "")) or {})
            ds = (await session.execute(select(DataSource).where(DataSource.name == src_name))).scalar_one_or_none()
            re_alias, re_snap, re_diag = await execute_and_record_query(
                ctx,
                datasource_name=src_name,
                sql=orig_sql,
            )

            # 校验重查结果与原始封存快照的行列值是否完全一致（捕捉底表漂移或非确定性排序）
            orig_rows = list(orig_snap.get("rows") or [])
            re_rows = list(re_snap.get("rows") or [])
            orig_cols = list(orig_snap.get("columns") or [])
            re_cols = list(re_snap.get("columns") or [])
            rows_identical = orig_cols == re_cols and orig_rows == re_rows
            parity_txt = "重查结果与原封存快照完全一致" if rows_identical else "重查结果与原封存快照存在数据变动（底层数据可能已更新）"

            # 与受管语义指标编译 SQL 做真实 AST 语义等价对账（绝不拿 orig_sql 和自己比）
            caliber_proof = re_diag.caliber_proof
            if caliber_proof is None and ds is not None:
                caliber_proof = await prove_caliber_equivalence(
                    session,
                    source_id=ds.id,
                    source_kind=ds.kind,
                    schema_cache=ds.schema_cache if isinstance(ds.schema_cache, dict) else None,
                    sql=orig_sql,
                )
            if caliber_proof is not None and caliber_proof.compiled_sql:
                diff = explain_sql_diff(
                    orig_sql,
                    caliber_proof.compiled_sql,
                    dialect=ds.kind if ds else "sqlite",
                    schema=ds.schema_cache if (ds and isinstance(ds.schema_cache, dict)) else None,
                )
                caliber_note = (
                    f"；与受管口径「{caliber_proof.metric_name or caliber_proof.metric_key}」AST 语义完全等价"
                    if diff.equivalent
                    else f"；与相关口径「{caliber_proof.metric_name or caliber_proof.metric_key}」存在语义差异（"
                    + "；".join(it.text for it in (diff.items or [])[:3])
                    + "）"
                )
            elif caliber_proof is not None:
                caliber_note = f"；口径账本判定：{caliber_proof.summary}"
            else:
                caliber_note = ""

            cols = list(re_snap.get("columns") or [])
            rows = list(re_snap.get("rows") or [])
            sample_cite = ""
            for ci, c in enumerate(cols):
                if rows and ci < len(rows[0]) and isinstance(rows[0][ci], (int, float)) and not isinstance(rows[0][ci], bool):
                    sample_cite = f"，首行核验值 [[v:{re_alias}.r0.{c}]]"
                    break
            lines.append(
                f"- **复算快照（{re_alias} 对应原查询 {orig_alias}）**：{parity_txt}{caliber_note}{sample_cite}。"
            )
    else:
        lines.append("### 反方审稿与数据目录边界挑刺结论")
        finding_cnt = 0
        for orig_alias, entry in list(ev_cat.items())[:8]:
            src_name = str(entry["source"])
            orig_sql = str(entry["sql"])
            ds = (await session.execute(select(DataSource).where(DataSource.name == src_name))).scalar_one_or_none()
            if ds is None:
                continue
            re_alias, re_snap, sql_rep = await execute_and_record_query(
                ctx,
                datasource_name=src_name,
                sql=orig_sql,
            )
            diags = list(sql_rep.diagnostics or [])
            if re_snap.get("row_count") == 0:
                finding_cnt += 1
                lines.append(f"- **空结果风险（{orig_alias} / {re_alias}）**：查询返回 0 行记录，请核实筛选条件与业务日期覆盖范围。")
            if re_snap.get("truncated"):
                finding_cnt += 1
                lines.append(f"- **结果截断提示（{orig_alias} / {re_alias}）**：原始查询命中行数上限被截断，聚合或排序结论可能不完整。")
            if diags:
                for d in diags:
                    finding_cnt += 1
                    lines.append(f"- **风险提示（{orig_alias} · {d.code}）**：{d.message}")
            elif re_snap.get("row_count", 0) > 0 and not re_snap.get("truncated"):
                lines.append(
                    f"- **边界核查通过（{orig_alias}）**：未检出关联膨胀求和、存量跨期误加、空区间假零或缺失有效记录过滤问题。"
                )
        meta_cur = dict(turn_meta(turn) or {})
        for at_item in meta_cur.get("attribution_trees") or []:
            if isinstance(at_item, Mapping) and at_item.get("used_unconfirmed_topology"):
                finding_cnt += 1
                lines.append(
                    "- **候选拓扑提示**：当前试探归因包含尚未人工确认的候选关系，正式汇报前请前往「数据 → 业务本体」或「口径」完成审阅确认。"
                )
        if finding_cnt == 0:
            lines.append("- **审稿总结**：本轮取数 SQL 与时间覆盖边界均通过反方静态与动态探针核查。")

    raw_md = "\n".join(lines)
    rep = diagnose_response(
        raw_text=raw_md,
        evidence_catalog=ctx.evidence_catalog,
        mode="explore",
        sql_reports=ctx.sql_reports,
        masked_columns=ctx.masked_columns,
        run_id=audit_run_id,
        cfg=cfg.diagnostics,
    )
    title_label = "双盲独立复算" if kind == "blind_recompute" else "反方审稿核查"
    seal = await persist_and_seal_harness_run(
        run_id=audit_run_id,
        session_id=f"chat_{turn.conversation_id}",
        turn_id=turn.id,
        title=f"问数据{title_label}",
        mode="governed",
        question=turn.question or title_label,
        raw_answer=raw_md,
        compiled_markdown=rep.markdown,
        report_doc=rep.doc,
        tier=rep.tier,
        evidence_catalog=ctx.evidence_catalog,
        diagnostics=[d.to_dict() for d in rep.diagnostics],
        caliber_matches=rep.caliber_matches,
        usage={"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "model": f"deterministic/{kind}"},
        started_by=str(actor or "chat_user"),
    )

    audit_record = {
        "kind": kind,
        "label": title_label,
        "run_id": audit_run_id,
        "manifest_hash": seal["manifest_hash"],
        "tier": rep.tier,
        "markdown": rep.markdown,
        "created_at": _utc_iso(),
    }
    meta = dict(turn_meta(turn) or {})
    audits = [dict(a) for a in (meta.get("audits") or []) if isinstance(a, Mapping) and a.get("kind") != kind]
    audits.append(audit_record)
    meta["audits"] = audits
    turn.meta = meta
    await session.commit()
    return {"ok": True, "audit": audit_record}


async def execute_turn_solidify(
    session: AsyncSession,
    *,
    turn: Any,
    name: str | None = None,
    description: str = "",
) -> dict[str, Any]:
    """将问数据单轮（含异动归因查询）已验证的取数证据固化为带受控口径卡与出具契约的受管 DAG 工作流。"""
    from agentlab_harness.tool import solidify_session_to_workflow
    from app.api.conversations import turn_meta, turn_run_id
    from app.db.models import Workflow

    ev_cat, _ = await _collect_turn_query_evidence(session, turn=turn)
    if not ev_cat:
        raise ValueError("当前轮次没有可固化的数据库查询快照")

    q_title = str(getattr(turn, "question", "") or "").strip()[:24] or "未命名"
    wf_name = (name or "").strip() or f"受管固化流：{q_title}"
    wf_desc = description.strip() or f"从问数据对话轮次 {turn.id[:8]} 固化生成的受管口径与三档出具工作流"

    solid = await solidify_session_to_workflow(
        session_id=f"chat_{turn.conversation_id}",
        evidence_catalog=ev_cat,
        name=wf_name,
        description=wf_desc,
    )
    run_id = turn_run_id(turn)
    if run_id:
        wf_row = await session.get(Workflow, solid["workflow_id"])
        if wf_row is not None and hasattr(wf_row, "origin"):
            wf_row.origin = {
                "run_id": run_id,
                "conversation_id": turn.conversation_id,
                "turn_id": turn.id,
            }

    meta = dict(turn_meta(turn) or {})
    meta["solidified_workflow"] = solid
    turn.meta = meta
    await session.commit()
    return {"ok": True, "workflow": solid}
