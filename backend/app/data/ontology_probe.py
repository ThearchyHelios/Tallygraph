"""对象关系拓扑、离散异常事件流绑定与指标因子闭合的轻量只读实测数据探针。

在模型自动发现（`mode="proposed"`）或审阅预检阶段对候选拓扑执行有界只读抽样核验：
1. `probe_relation`：实测左表外键在右表中的关联命中率（`join_hit_rate`）、右表键唯一性与真实经验基数（`N:1 / 1:1 / 1:N / M:N`），
   对 0% 命中或声称 `N:1` 实则右表有重复键造成的扇出风险直接标记 `fanout_risk=True`。
2. `probe_event_binding`：实测事件表有效记录数、时间跨度（`min_timestamp` ~ `max_timestamp`）、事件类型去重基数与非遮罩高频类型样本。
3. `probe_metric_factor_closure`：试算主指标与子因子近期聚合值，检验乘积/比率/加总算术闭合误差。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from typing import Any

from app.data.engine import QueryLimits, masked_columns, run_query
from app.data.names import name_key
from app.db.models import DataSource

PROBE_LIMITS = QueryLimits(max_rows=500, max_bytes=500_000, timeout_seconds=3.0)


def _q_ident(ident: str, kind: str | None) -> str:
    clean = str(ident or "").strip()
    k = (kind or "").strip().lower()
    q = "`" if k in ("mysql", "mariadb", "starrocks", "doris") else '"'
    parts = [p.strip() for p in clean.split(".") if p.strip()]
    return ".".join(f"{q}{p.replace(q, q + q)}{q}" for p in parts)


async def probe_relation(
    left_source: DataSource,
    *,
    left_table: str,
    left_col: str,
    right_source: DataSource | None = None,
    right_table: str = "",
    right_col: str = "",
    declared_cardinality: str = "N:1",
    entity_translator: Any = None,
) -> dict[str, Any]:
    """对单条候选对象关系边执行轻量只读关联命中率与基数风险探针。"""
    eff_right_source = right_source or left_source
    evidence: dict[str, Any] = {
        "probed": False,
        "same_source": left_source.id == eff_right_source.id,
        "declared_cardinality": declared_cardinality,
        "fanout_risk": False,
        "warnings": [],
    }
    if not left_table or not left_col or not right_table or not right_col:
        evidence["warnings"].append("缺少完整的左右表或关联列定义")
        return evidence

    try:
        lt = _q_ident(left_table, left_source.kind)
        lc = _q_ident(left_col, left_source.kind)
        rt = _q_ident(right_table, eff_right_source.kind)
        rc = _q_ident(right_col, eff_right_source.kind)

        if left_source.id == eff_right_source.id:
            # 同源单条子查询探针（有界抽样 5,000 行）
            if (left_source.kind or "").lower() == "oracle":
                left_sub = f"SELECT {lc} AS k FROM {lt} WHERE {lc} IS NOT NULL AND ROWNUM <= 5000"
                right_sub = f"SELECT {rc} AS k, COUNT(*) AS cnt FROM {rt} WHERE {rc} IS NOT NULL AND ROWNUM <= 10000 GROUP BY {rc}"
            else:
                left_sub = f"SELECT {lc} AS k FROM {lt} WHERE {lc} IS NOT NULL LIMIT 5000"
                right_sub = f"SELECT {rc} AS k, COUNT(*) AS cnt FROM {rt} WHERE {rc} IS NOT NULL GROUP BY {rc} LIMIT 10000"

            sql = (
                f"WITH l_sample AS ({left_sub}), "
                f"l_grp AS (SELECT k, COUNT(*) AS l_cnt FROM l_sample GROUP BY k), "
                f"r_grp AS ({right_sub}) "
                "SELECT "
                "COALESCE((SELECT SUM(l_cnt) FROM l_grp), 0) AS left_non_null, "
                "COALESCE((SELECT COUNT(*) FROM l_grp), 0) AS left_distinct, "
                "COALESCE((SELECT SUM(l.l_cnt) FROM l_grp l JOIN r_grp r ON l.k = r.k), 0) AS matched_rows, "
                "COALESCE((SELECT MAX(l_cnt) FROM l_grp), 0) AS max_left_dup, "
                "COALESCE((SELECT MAX(cnt) FROM r_grp), 0) AS max_right_dup, "
                "COALESCE((SELECT COUNT(*) FROM r_grp), 0) AS right_distinct"
            )
            res = await run_query(left_source, sql, limits=PROBE_LIMITS)
            if not res.rows:
                return evidence
            row = res.rows[0]
            left_non_null = int(row[0] or 0)
            matched_rows = int(row[2] or 0)
            max_left_dup = int(row[3] or 0)
            max_right_dup = int(row[4] or 0)
        else:
            # 跨源有界抽样核对
            l_lim = "AND ROWNUM <= 500" if (left_source.kind or "").lower() == "oracle" else "LIMIT 500"
            l_where = f"WHERE {lc} IS NOT NULL {l_lim}" if "ROWNUM" in l_lim else f"WHERE {lc} IS NOT NULL {l_lim}"
            r_lim = "AND ROWNUM <= 2000" if (eff_right_source.kind or "").lower() == "oracle" else "LIMIT 2000"
            r_where = f"WHERE {rc} IS NOT NULL {r_lim}" if "ROWNUM" in r_lim else f"WHERE {rc} IS NOT NULL {r_lim}"

            l_res = await run_query(left_source, f"SELECT {lc} FROM {lt} {l_where}", limits=PROBE_LIMITS)
            r_res = await run_query(
                eff_right_source,
                f"SELECT {rc}, COUNT(*) AS cnt FROM {rt} GROUP BY {rc} {r_lim if 'LIMIT' in r_lim else ''}",
                limits=PROBE_LIMITS,
            )
            l_vals = [str(r[0]).strip() for r in l_res.rows if r and r[0] is not None and str(r[0]).strip()]
            r_counts = {str(r[0]).strip(): int(r[1] or 1) for r in r_res.rows if r and r[0] is not None}
            left_non_null = len(l_vals)
            max_left_dup = 2 if len(l_vals) > len(set(l_vals)) else (1 if l_vals else 0)
            max_right_dup = max(r_counts.values(), default=0)
            matched_rows = 0
            for lv in l_vals:
                tv = lv
                if callable(entity_translator):
                    tr = entity_translator(lv)
                    if isinstance(tr, Mapping) and tr.get("target_value"):
                        tv = str(tr["target_value"])
                if tv in r_counts:
                    matched_rows += 1

        hit_rate = round(matched_rows / left_non_null, 4) if left_non_null > 0 else 0.0
        if max_left_dup <= 1 and max_right_dup <= 1:
            emp_card = "1:1"
        elif max_right_dup <= 1:
            emp_card = "N:1"
        elif max_left_dup <= 1:
            emp_card = "1:N"
        else:
            emp_card = "M:N"

        fanout_risk = False
        warnings: list[str] = []
        if left_non_null > 0 and hit_rate == 0.0:
            fanout_risk = True
            warnings.append("抽样关联命中率为 0%，两侧键值编码可能不一致")
        elif left_non_null > 0 and hit_rate < 0.25:
            warnings.append(f"抽样关联命中率偏低（{hit_rate * 100:.1f}%），请核对过滤范围或编码格式")
        if declared_cardinality in ("N:1", "1:1") and max_right_dup > 1:
            fanout_risk = True
            warnings.append(f"声明为 {declared_cardinality}，但目标表关联键存在重复（最大重复 {max_right_dup} 行），直接关联会导致扇出翻倍")

        evidence.update(
            probed=True,
            left_sample_rows=left_non_null,
            matched_rows=matched_rows,
            join_hit_rate=hit_rate,
            right_unique=max_right_dup <= 1,
            empirical_cardinality=emp_card,
            fanout_risk=fanout_risk,
            warnings=warnings,
        )
    except Exception as exc:  # noqa: BLE001
        evidence["warnings"].append(f"探针未完成：{type(exc).__name__}")
    return evidence


async def probe_bridge_relation(
    bridge_source: DataSource,
    *,
    bridge_table: str,
    from_col: str,
    to_col: str,
    declared_cardinality: str = "N:1",
    fact_binding: tuple[DataSource, str, str] | None = None,
    target_binding: tuple[DataSource, str, str] | None = None,
    entity_translator: Any = None,
) -> dict[str, Any]:
    """实测对象拓扑桥接表（如 dim_stores.store_id -> warehouse_id）的基数、扇出风险与跨表/跨源命中率。"""
    evidence: dict[str, Any] = {
        "probed": False,
        "declared_cardinality": declared_cardinality,
        "fanout_risk": False,
        "warnings": [],
    }
    if not bridge_table or not from_col or not to_col:
        evidence["warnings"].append("缺少桥接表或源/目标实体列定义")
        return evidence

    try:
        bt = _q_ident(bridge_table, bridge_source.kind)
        fc = _q_ident(from_col, bridge_source.kind)
        tc = _q_ident(to_col, bridge_source.kind)
        lim = "WHERE ROWNUM <= 10000" if (bridge_source.kind or "").lower() == "oracle" else "LIMIT 10000"
        sample_sub = f"SELECT {fc} AS f_val, {tc} AS t_val FROM {bt} {lim}"
        sql = (
            f"WITH b_sample AS ({sample_sub}), "
            "b_valid AS (SELECT f_val, t_val FROM b_sample WHERE f_val IS NOT NULL AND t_val IS NOT NULL), "
            "f_grp AS (SELECT f_val, COUNT(DISTINCT t_val) AS t_cnt FROM b_valid GROUP BY f_val), "
            "t_grp AS (SELECT t_val, COUNT(DISTINCT f_val) AS f_cnt FROM b_valid GROUP BY t_val) "
            "SELECT "
            "COALESCE((SELECT COUNT(*) FROM b_sample WHERE f_val IS NOT NULL), 0) AS from_non_null, "
            "COALESCE((SELECT COUNT(*) FROM b_valid), 0) AS paired_rows, "
            "COALESCE((SELECT COUNT(*) FROM f_grp), 0) AS distinct_from, "
            "COALESCE((SELECT COUNT(*) FROM t_grp), 0) AS distinct_to, "
            "COALESCE((SELECT MAX(t_cnt) FROM f_grp), 0) AS max_to_per_from, "
            "COALESCE((SELECT MAX(f_cnt) FROM t_grp), 0) AS max_from_per_to"
        )
        res = await run_query(bridge_source, sql, limits=PROBE_LIMITS)
        if not res.rows:
            return evidence
        row = res.rows[0]
        from_non_null = int(row[0] or 0)
        paired_rows = int(row[1] or 0)
        distinct_from = int(row[2] or 0)
        distinct_to = int(row[3] or 0)
        max_to_per_from = int(row[4] or 0)
        max_from_per_to = int(row[5] or 0)

        if max_to_per_from <= 1 and max_from_per_to <= 1:
            emp_card = "1:1"
        elif max_to_per_from <= 1:
            emp_card = "N:1"
        elif max_from_per_to <= 1:
            emp_card = "1:N"
        else:
            emp_card = "M:N"

        hit_rate = round(paired_rows / from_non_null, 4) if from_non_null > 0 else 0.0
        warnings: list[str] = []
        fanout_risk = max_to_per_from > 1
        if max_to_per_from > 1:
            if declared_cardinality in ("N:1", "1:1"):
                warnings.append(
                    f"声明基数为 {declared_cardinality}，但实测单个源对象最多关联 {max_to_per_from} 个目标对象（实测 {emp_card}），存在扇出放大风险"
                )
            else:
                warnings.append(
                    f"实测基数为 {emp_card}（单个源对象最多关联 {max_to_per_from} 个目标对象），下钻聚合将自动按去重实体计数"
                )

        if fact_binding is not None:
            f_src, f_tbl, f_col = fact_binding
            if f_tbl.lower() != bridge_table.lower() or f_src.id != bridge_source.id:
                p_left = await probe_relation(
                    f_src,
                    left_table=f_tbl,
                    left_col=f_col,
                    right_source=bridge_source,
                    right_table=bridge_table,
                    right_col=from_col,
                    declared_cardinality="N:1",
                )
                if p_left.get("probed") and isinstance(p_left.get("join_hit_rate"), (int, float)):
                    hit_rate = min(hit_rate, float(p_left["join_hit_rate"])) if from_non_null > 0 else float(p_left["join_hit_rate"])

        to_hit_rate: float | None = None
        if target_binding is not None:
            t_src, t_tbl, t_col = target_binding
            if t_tbl.lower() != bridge_table.lower() or t_src.id != bridge_source.id:
                p_right = await probe_relation(
                    bridge_source,
                    left_table=bridge_table,
                    left_col=to_col,
                    right_source=t_src,
                    right_table=t_tbl,
                    right_col=t_col,
                    declared_cardinality=declared_cardinality,
                    entity_translator=entity_translator,
                )
                if p_right.get("probed") and isinstance(p_right.get("join_hit_rate"), (int, float)):
                    to_hit_rate = float(p_right["join_hit_rate"])

        if from_non_null > 0 and hit_rate == 0.0:
            fanout_risk = True
            warnings.append("桥接键实测命中率为 0%，请检查关联字段是否匹配")

        evidence.update(
            probed=True,
            bridge_rows=from_non_null,
            paired_rows=paired_rows,
            distinct_from=distinct_from,
            distinct_to=distinct_to,
            max_to_per_from=max_to_per_from,
            max_from_per_to=max_from_per_to,
            join_hit_rate=hit_rate,
            target_hit_rate=to_hit_rate,
            empirical_cardinality=emp_card,
            fanout_risk=fanout_risk,
            warnings=warnings,
        )
    except Exception as exc:  # noqa: BLE001
        evidence["warnings"].append(f"桥接探针未完成：{type(exc).__name__}")
    return evidence


async def probe_event_binding(
    source: DataSource,
    *,
    table_name: str,
    entity_column: str,
    timestamp_column: str,
    event_type_column: str,
    valid_filter: str = "",
) -> dict[str, Any]:
    """对离散异常事件表绑定执行只读探针（时间范围、事件类型去重基数与非敏感类别样本）。"""
    masked_set = {name_key(c) for c in masked_columns(source.options)}
    evidence: dict[str, Any] = {
        "probed": False,
        "warnings": [],
    }
    if name_key(entity_column) in masked_set or name_key(event_type_column) in masked_set:
        evidence["warnings"].append("实体关联列或事件类型列命中敏感遮罩列，已拒绝探查")
        return evidence

    try:
        tbl = _q_ident(table_name, source.kind)
        ecol = _q_ident(entity_column, source.kind)
        tcol = _q_ident(timestamp_column, source.kind)
        kcol = _q_ident(event_type_column, source.kind)
        where_sql = f"WHERE ({valid_filter})" if valid_filter.strip() else ""

        agg_sql = (
            f"SELECT COUNT(*) AS total_cnt, "
            f"COUNT({ecol}) AS entity_non_null, "
            f"MIN({tcol}) AS min_ts, "
            f"MAX({tcol}) AS max_ts, "
            f"COUNT(DISTINCT {kcol}) AS type_cnt "
            f"FROM {tbl} {where_sql}"
        )
        res = await run_query(source, agg_sql, limits=PROBE_LIMITS)
        if not res.rows:
            return evidence
        row = res.rows[0]
        total_cnt = int(row[0] or 0)
        entity_nn = int(row[1] or 0)
        min_ts = str(row[2]) if row[2] is not None else None
        max_ts = str(row[3]) if row[3] is not None else None
        type_cnt = int(row[4] or 0)

        top_types: list[str] = []
        if total_cnt > 0 and type_cnt > 0:
            lim_clause = "FETCH FIRST 5 ROWS ONLY" if (source.kind or "").lower() == "oracle" else "LIMIT 5"
            and_nn = f"{'AND' if where_sql else 'WHERE'} {kcol} IS NOT NULL"
            top_sql = f"SELECT {kcol}, COUNT(*) AS c FROM {tbl} {where_sql} {and_nn} GROUP BY {kcol} ORDER BY c DESC {lim_clause}"
            top_res = await run_query(source, top_sql, limits=PROBE_LIMITS)
            top_types = [str(r[0])[:48] for r in top_res.rows if r and r[0] is not None]

        warnings: list[str] = []
        if total_cnt == 0:
            warnings.append("事件表当前无有效记录")
        if type_cnt > 300:
            warnings.append(f"事件分类列去重值达 {type_cnt} 种，疑似自由文本详情列，建议改绑标准化事件代码列")
        if total_cnt > 0 and entity_nn == 0:
            warnings.append("实体关联列全部为空，无法对齐异动对象")

        evidence.update(
            probed=True,
            total_rows=total_cnt,
            entity_non_null_rate=round(entity_nn / total_cnt, 4) if total_cnt > 0 else 0.0,
            min_timestamp=min_ts,
            max_timestamp=max_ts,
            distinct_event_types=type_cnt,
            sample_event_types=top_types,
            warnings=warnings,
        )
    except Exception as exc:  # noqa: BLE001
        evidence["warnings"].append(f"事件表探针未完成：{type(exc).__name__}")
    return evidence


def evaluate_factor_closure(
    parent_value: float | None,
    factor_values: Sequence[tuple[str, float | None]],
) -> dict[str, Any]:
    """根据子因子角色（multiplier / numerator+denominator / addend+subtrahend）评估与主指标值的算术闭合度。"""
    if parent_value is None or not math.isfinite(parent_value) or not factor_values:
        return {"probed": False, "closed": False}
    if any(v is None or not math.isfinite(float(v)) for _, v in factor_values):
        return {"probed": False, "closed": False}

    roles = {r for r, _ in factor_values}
    expected: float | None = None
    formula_kind = "unknown"
    if roles <= {"multiplier"} and len(factor_values) >= 2:
        formula_kind = "product"
        prod = 1.0
        for _, v in factor_values:
            prod *= float(v)  # type: ignore[arg-type]
        expected = prod
    elif "numerator" in roles and "denominator" in roles:
        formula_kind = "ratio"
        num = sum(float(v) for r, v in factor_values if r == "numerator" and v is not None)
        den = sum(float(v) for r, v in factor_values if r == "denominator" and v is not None)
        if abs(den) > 1e-12:
            expected = num / den
    elif roles <= {"addend", "subtrahend", "component"}:
        formula_kind = "additive"
        acc = 0.0
        for r, v in factor_values:
            acc += -float(v) if r == "subtrahend" else float(v)  # type: ignore[arg-type]
        expected = acc

    if expected is None:
        return {"probed": False, "closed": False, "formula_kind": formula_kind}

    denom = max(abs(parent_value), abs(expected), 1e-9)
    rel_err = abs(parent_value - expected) / denom
    # 兼容百分比与小数差 100 倍的常见场景（如 CVR 存 12.5 vs 0.125）
    if formula_kind in ("product", "ratio") and rel_err > 0.5:
        for scale in (100.0, 0.01):
            alt_err = abs(parent_value - expected * scale) / max(abs(parent_value), abs(expected * scale), 1e-9)
            if alt_err < rel_err:
                rel_err = alt_err

    closed = rel_err <= 0.02
    warnings = [] if closed else [f"因子试算值与主指标相对偏差为 {rel_err * 100:.1f}%，请核对口径过滤条件是否一致"]
    return {
        "probed": True,
        "formula_kind": formula_kind,
        "parent_sample": round(parent_value, 6),
        "reconstructed_sample": round(expected, 6),
        "closure_rel_error": round(rel_err, 6),
        "closed": closed,
        "warnings": warnings,
    }
