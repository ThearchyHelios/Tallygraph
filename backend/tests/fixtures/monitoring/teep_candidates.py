"""Parallel TEEP Business Validation Prep & 75-Day Synthetic History Fixture.

1. Documents the read-only audit of existing local `iot_*` / `mes_*` metrics and entities
   (`PROPOSED_TEEP_CANDIDATES`), strictly marking every unverified mathematical link,
   entity relation, and event binding as `status="proposed"` (NEVER mutates `data/agentlab.db`).
2. Provides ANSI-SQL-portable candidate templates (replacing SQLite-only `MAX(a,b)` and
   Oracle-only `TO_NUMBER`/`GREATEST` with portable `CASE WHEN` / `CAST`).
3. Builds a 75-day synthetic manufacturing TEEP dataset (`build_60day_teep_watch_db`) with
   warmup, weekday/weekend seasonality, missing day, incomplete shift day, 3-day `72% -> 63%`
   drop, escalation day (`58%`), 3-day recovery (`72%`), recurrence episode, and revision helper.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
import sqlite3
from typing import Any

from tests.fixtures.monitoring.teep_synthetic import _init_db

# ---------------------------------------------------------------------------
# 1. ANSI-Portable TEEP / U_plan / OEE Fixed Candidate SQL Templates
#    (Compatible with both SQLite and PostgreSQL — no SQLite MAX(a,b) or Oracle TO_NUMBER)
# ---------------------------------------------------------------------------

ANSI_PORTABLE_TEEP_TEMPLATE = """
WITH lc AS (
    SELECT factory_code, line_code, AVG(std_slots) AS std_slots
    FROM synth_line_master
    GROUP BY factory_code, line_code
),
cf AS (
    SELECT part_code, AVG(conv_factor) AS conv_factor
    FROM synth_carrier_factors
    GROUP BY part_code
),
prod_shift AS (
    SELECT
        p.factory_code,
        p.line_code,
        p.stat_date,
        p.shift_code,
        SUM(p.actual_output) AS actual_output,
        AVG(CASE WHEN p.cycle_sec > 0 THEN p.cycle_sec END) AS cycle_sec,
        43200.0 AS shift_calendar_sec
    FROM synth_line_production p
    WHERE p.is_valid = 1
    GROUP BY p.factory_code, p.line_code, p.stat_date, p.shift_code
),
scr_shift AS (
    SELECT
        b.factory_code,
        b.line_code,
        b.stat_date,
        b.shift_code,
        SUM(b.scrap_parts * COALESCE(cf.conv_factor, 0.5)) AS scrap_carriers
    FROM synth_scrap_events b
    LEFT JOIN cf ON cf.part_code = b.part_code
    WHERE b.stat_date IS NOT NULL
    GROUP BY b.factory_code, b.line_code, b.stat_date, b.shift_code
),
joined AS (
    SELECT
        ps.factory_code,
        ps.line_code,
        ps.stat_date,
        ps.shift_code,
        ps.actual_output - COALESCE(ss.scrap_carriers, 0.0) AS good_carriers,
        (ps.shift_calendar_sec / NULLIF(ps.cycle_sec, 0)) * lc.std_slots AS full_cap_carriers
    FROM prod_shift ps
    LEFT JOIN lc ON lc.factory_code = ps.factory_code AND lc.line_code = ps.line_code
    LEFT JOIN scr_shift ss
      ON ss.factory_code = ps.factory_code
     AND ss.line_code = ps.line_code
     AND ss.stat_date = ps.stat_date
     AND ss.shift_code = ps.shift_code
)
SELECT
    {{select_dims}}
    ROUND(SUM(s.good_carriers) * 100.0 / NULLIF(SUM(s.full_cap_carriers), 0), 2) AS teep
FROM joined s
WHERE 1=1 {{and_where}}
{{group_by}}
{{order_by}}
""".strip()

ANSI_PORTABLE_U_PLAN_TEMPLATE = """
WITH lc AS (
    SELECT factory_code, line_code, AVG(std_slots) AS std_slots
    FROM synth_line_master
    GROUP BY factory_code, line_code
),
prod_shift AS (
    SELECT
        p.factory_code,
        p.line_code,
        p.stat_date,
        p.shift_code,
        SUM(CASE
            WHEN p.plan_open_sec IS NOT NULL AND p.plan_stop_sec IS NOT NULL
            THEN (CASE WHEN (p.plan_open_sec - p.plan_stop_sec) > 0 THEN (p.plan_open_sec - p.plan_stop_sec) ELSE 0 END)
        END) AS plan_run_sec,
        AVG(CASE WHEN p.cycle_sec > 0 THEN p.cycle_sec END) AS cycle_sec,
        AVG(p.plan_carriers + p.trial_carriers) AS carriers_per_cycle,
        43200.0 AS shift_calendar_sec
    FROM synth_line_production p
    WHERE p.is_valid = 1
    GROUP BY p.factory_code, p.line_code, p.stat_date, p.shift_code
),
joined AS (
    SELECT
        ps.factory_code,
        ps.line_code,
        ps.stat_date,
        ps.shift_code,
        (ps.plan_run_sec / NULLIF(ps.cycle_sec, 0)) * ps.carriers_per_cycle AS planned_theory_carriers,
        (ps.shift_calendar_sec / NULLIF(ps.cycle_sec, 0)) * lc.std_slots AS full_cap_carriers
    FROM prod_shift ps
    LEFT JOIN lc ON lc.factory_code = ps.factory_code AND lc.line_code = ps.line_code
)
SELECT
    {{select_dims}}
    ROUND(SUM(s.planned_theory_carriers) * 100.0 / NULLIF(SUM(s.full_cap_carriers), 0), 2) AS u_plan
FROM joined s
WHERE 1=1 {{and_where}}
{{group_by}}
{{order_by}}
""".strip()

ANSI_PORTABLE_OEE_TEMPLATE = """
WITH cf AS (
    SELECT part_code, AVG(conv_factor) AS conv_factor
    FROM synth_carrier_factors
    GROUP BY part_code
),
prod_shift AS (
    SELECT
        p.factory_code,
        p.line_code,
        p.stat_date,
        p.shift_code,
        SUM(p.actual_output) AS actual_output,
        SUM(CASE
            WHEN p.plan_open_sec IS NOT NULL AND p.plan_stop_sec IS NOT NULL
            THEN (CASE WHEN (p.plan_open_sec - p.plan_stop_sec) > 0 THEN (p.plan_open_sec - p.plan_stop_sec) ELSE 0 END)
        END) AS plan_run_sec,
        AVG(CASE WHEN p.cycle_sec > 0 THEN p.cycle_sec END) AS cycle_sec,
        AVG(p.plan_carriers + p.trial_carriers) AS carriers_per_cycle
    FROM synth_line_production p
    WHERE p.is_valid = 1
    GROUP BY p.factory_code, p.line_code, p.stat_date, p.shift_code
),
scr_shift AS (
    SELECT
        b.factory_code,
        b.line_code,
        b.stat_date,
        b.shift_code,
        SUM(b.scrap_parts * COALESCE(cf.conv_factor, 0.5)) AS scrap_carriers
    FROM synth_scrap_events b
    LEFT JOIN cf ON cf.part_code = b.part_code
    WHERE b.stat_date IS NOT NULL
    GROUP BY b.factory_code, b.line_code, b.stat_date, b.shift_code
),
joined AS (
    SELECT
        ps.factory_code,
        ps.line_code,
        ps.stat_date,
        ps.shift_code,
        ps.actual_output - COALESCE(ss.scrap_carriers, 0.0) AS good_carriers,
        (ps.plan_run_sec / NULLIF(ps.cycle_sec, 0)) * ps.carriers_per_cycle AS planned_theory_carriers
    FROM prod_shift ps
    LEFT JOIN scr_shift ss
      ON ss.factory_code = ps.factory_code
     AND ss.line_code = ps.line_code
     AND ss.stat_date = ps.stat_date
     AND ss.shift_code = ps.shift_code
)
SELECT
    {{select_dims}}
    ROUND(SUM(s.good_carriers) * 100.0 / NULLIF(SUM(s.planned_theory_carriers), 0), 2) AS oee_eff
FROM joined s
WHERE 1=1 {{and_where}}
{{group_by}}
{{order_by}}
""".strip()

# ---------------------------------------------------------------------------
# 2. Candidate TEEP Ontology, Factor Links & Event Mapping Package (ALL `proposed`!)
# ---------------------------------------------------------------------------

PROPOSED_TEEP_CANDIDATES: dict[str, Any] = {
    "status": "proposed",
    "audit_note": (
        "基于只读审查本地 data/agentlab.db 元数据整理的候选配置包。"
        "所有因子关系、对象关系与事件映射均标为 proposed，未经现场数据双跑复核与业务签字前严禁转为生产口径。"
    ),
    "existing_metrics_audited": [
        {
            "key": "iot_teep",
            "mode": "sql_template",
            "verified_defects": [
                "scr CTE 按 (gc_code, scx_code) 汇总，缺少业务日期分组与时间范围过滤（导致跨期报废混入）",
                "主查询 SUM(({{period_days}} * 86400 / NULLIF(s.attribute12, 0)) * lc.m_line) 在同线同日多班次记录下重复放大全天产能与重复扣减报废",
                "links=[]（缺少已确认构成因子与上游驱动链接）",
            ],
        },
        {
            "key": "iot_equipment_plan_utilization",
            "mode": "sql_template",
            "verified_risks": [
                "公式为 mold_load_rate × (planned_run_time / (period_days * 86400 * COUNT(DISTINCT object_id)))",
                "与 iot_oee_formula 相乘仅在单班次且 attribute12/attribute54 恒定、BEAT 等于实际满载模架数时才与 iot_teep 精确闭合；多产线/多节拍汇总下存在加权残差风险，须现场对账确认",
            ],
        },
        {
            "key": "iot_oee_formula",
            "mode": "sql_template",
            "verified_defects": [
                "与 iot_teep 相同，scr CTE 缺少日期过滤与分组，多行关联会放大报废扣减",
            ],
        },
        {
            "key": "iot_good_mold_count",
            "mode": "sql_template",
            "verified_defects": [
                "与 iot_teep 相同，scr CTE 缺少日期过滤与分组",
            ],
        },
        {
            "key": "iot_mold_load_rate",
            "mode": "sql_template",
            "verified_risks": [
                "物理上界 <= 100%，描述已注明 BEAT 字段与每圈模架数口径不匹配时可能出现 170%~190%",
            ],
        },
    ],
    "proposed_factor_links": [
        {
            "parent_metric_key": "iot_teep_candidate_v2",
            "kind": "factor",
            "target_metric_key": "iot_equipment_plan_utilization_candidate_v2",
            "role": "multiplier",
            "status": "proposed",
            "closure_precondition": "要求两因子采用同一 (factory_code, object_id, stat_date, shift) 预聚合分母：planned_theory_carriers / full_cap_carriers",
        },
        {
            "parent_metric_key": "iot_teep_candidate_v2",
            "kind": "factor",
            "target_metric_key": "iot_oee_formula_candidate_v2",
            "role": "multiplier",
            "status": "proposed",
            "closure_precondition": "good_carriers / planned_theory_carriers；相乘后 planned_theory_carriers 严格约分等于 good_carriers / full_cap_carriers = TEEP",
        },
        {
            "parent_metric_key": "iot_teep_candidate_v2",
            "kind": "upstream_driver",
            "target_metric_key": "iot_stop_total_duration",
            "entity_key": "production_line",
            "status": "proposed",
        },
        {
            "parent_metric_key": "iot_teep_candidate_v2",
            "kind": "upstream_driver",
            "target_metric_key": "mes_rty_rate",
            "entity_key": "production_line",
            "status": "proposed",
        },
        {
            "parent_metric_key": "iot_teep_candidate_v2",
            "kind": "upstream_driver",
            "target_metric_key": "iot_empty_mold_rate",
            "entity_key": "production_line",
            "status": "proposed",
        },
    ],
    "proposed_entity_relations": [
        {"from_entity": "plant", "to_entity": "production_line", "relation": "contains", "status": "proposed"},
        {"from_entity": "production_line", "to_entity": "shift", "relation": "operates_shift", "status": "proposed"},
        {"from_entity": "production_line", "to_entity": "part", "relation": "produces_part", "status": "proposed"},
        {"from_entity": "part", "to_entity": "defect", "relation": "has_defect", "status": "proposed"},
    ],
    "proposed_event_bindings": [
        {
            "entity_key": "production_line",
            "table_name": "vi_ike_iot_stop_detail",
            "entity_column": "line_code",
            "time_column": "alarm_trigger_time",
            "event_type_column": "andeng_type",
            "summary_column": "andeng_type_detail",
            "status": "proposed",
            "onsite_check_required": "核实 line_code 与 object_id 编码一致性及停机重叠区间合并规则",
        },
        {
            "entity_key": "production_line",
            "table_name": "vi_ike_mes_bhgsj",
            "entity_column": "scx_code",
            "time_column": "jc_sj",
            "event_type_column": "qx_layer1",
            "summary_column": "qx_mc",
            "status": "proposed",
            "onsite_check_required": "核实 scx_code 与 IOT object_id 桥接列 mes_line_code 及 jc_sj 跨日班次归属",
        },
        {
            "entity_key": "production_line",
            "table_name": "vi_ike_iot_wlth_scpgjh",
            "entity_column": "line_code",
            "time_column": "bc_date",
            "event_type_column": "bc",
            "summary_column": "wlmc",
            "status": "proposed",
            "onsite_check_required": "核实排产计划变更日志表或计划模架数 cpsl 与实绩 active_qty 差异口径",
        },
    ],
    "onsite_verification_blockers": [
        "真实库方言确认（Oracle vs PostgreSQL）及 vi_ike_iot_dn_productionline.beat 物理含义（节拍 vs 产线工位/模架数）",
        "vi_ike_iot_dn_productionline.mes_line_code 与 vi_ike_mes_bhgsj.scx_code 的真实一对一映射抽样核验",
        "vi_ike_mes_bhgsj.jc_sj（检验时间）与生产班次早 8 点切日规则确认，以及空日期记录处理策略",
        "发泡线 vs 装配线分线口径（公式 OEE vs 源系统 ATTRIBUTE36）及多班次自然日历秒数切分（43200s vs 实际班次时长）",
        "真实厂区停产/法定节假日/计划检修日历表接入，防止计划停产误报",
        "至少 4–8 周真实脱敏历史样本双跑对账（新候选口径 vs 现网 iot_teep vs 厂区权威月/日报）及业务负责人签字确认",
    ],
}


# ---------------------------------------------------------------------------
# 3. 75-Day Synthetic TEEP Acceptance Scenario Builder (15d warmup + 60d window)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SixtyDayTeepScenario:
    db_path: Path
    factory_code: str
    target_line: str
    control_lines: tuple[str, ...]
    warmup_start: str
    eval_start: str
    eval_end: str
    missing_day: str
    incomplete_shift_day: str
    drop_days: tuple[str, ...]       # 3 consecutive 72% -> 63% days
    escalation_day: str              # 72% -> 58% escalation day
    recovery_days: tuple[str, ...]   # 3 consecutive 72% recovery days
    recurrence_days: tuple[str, ...] # 2 consecutive 72% -> 65% recurrence days


def build_60day_teep_watch_db(db_path: Path) -> SixtyDayTeepScenario:
    """Build a 75-day (15d warmup + 60d evaluation) synthetic manufacturing TEEP DB.

    Timeline:
    - Warmup:     2026-10-06 .. 2026-10-20 (15 days, stable ~72.0% on L01)
    - Eval window: 2026-10-21 .. 2026-12-19 (60 days)
      * Missing day:          2026-11-14 (no rows on L01)
      * Incomplete shift day: 2026-11-19 (only day shift on L01 -> incomplete_period)
      * Drop episode (3d):    2026-11-29, 2026-11-30, 2026-12-01 (72.0% -> 63.0%, U_plan 80%->70%, OEE 90%->90%;
                              night shift -6.0 pp, day shift -3.0 pp; SCHEDULE_REDUCTION + EQUIPMENT_STOP on L01)
      * Escalation day:       2026-12-02 (72.0% -> 58.0%, -14.0 pp)
      * Recovery (3d):        2026-12-03, 2026-12-04, 2026-12-05 (back to 72.0%)
      * Recurrence (2d):      2026-12-11, 2026-12-12 (72.0% -> 65.0%, -7.0 pp)
    """
    conn = _init_db(db_path)
    control_lines = ("L02", "L03", "L04")
    warmup_start = date(2026, 10, 6)
    eval_start = date(2026, 10, 21)
    eval_end = date(2026, 12, 19)  # 60 days inclusive

    missing_d = date(2026, 11, 14)
    incomplete_d = date(2026, 11, 19)
    drop_ds = (date(2026, 11, 29), date(2026, 11, 30), date(2026, 12, 1))
    esc_d = date(2026, 12, 2)
    recov_ds = (date(2026, 12, 3), date(2026, 12, 4), date(2026, 12, 5))
    recur_ds = (date(2026, 12, 11), date(2026, 12, 12))

    try:
        lines = [
            ("F01", "L01", "Synthetic Foam Line A03", "molding", 1.0),
            ("F01", "L02", "Synthetic Control Line L02", "molding", 1.0),
            ("F01", "L03", "Synthetic Control Line L03", "molding", 1.0),
            ("F01", "L04", "Synthetic Control Line L04", "molding", 1.0),
        ]
        conn.executemany(
            "INSERT INTO synth_line_master (factory_code, line_code, line_name, line_type, std_slots, line_state) "
            "VALUES (?, ?, ?, ?, ?, 'active')",
            lines,
        )
        conn.execute("INSERT INTO synth_carrier_factors (part_code, conv_factor) VALUES ('P01', 1.0)")

        jitter_seq = [0.0, 0.3, -0.2, 0.4, -0.3, 0.2, -0.1, 0.0, -0.2, 0.3]
        total_days = (eval_end - warmup_start).days + 1
        for idx in range(total_days):
            d = warmup_start + timedelta(days=idx)
            ds = d.isoformat()
            nxt = (d + timedelta(days=1)).isoformat()

            # --- Target Line L01 ---
            if d == missing_d:
                shift_specs: list[tuple[str, str, str, float, float, float, float]] = []
            elif d == incomplete_d:
                # Only day shift reported (missing night shift!)
                shift_specs = [
                    ("day", f"{ds} 08:00:00", f"{ds} 20:00:00", 34560.0, 0.0, 538.4, 20.0),
                ]
            elif d in drop_ds:
                # Exact 72% -> 63% (-9.00 pp): U_plan 80% -> 70%, OEE 90% -> 90%
                # Day shift: plan_run 528m (31680s) -> good 475.2 (66.0%, -3.0 pp)
                # Night shift: plan_run 480m (28800s) -> good 432.0 (60.0%, -6.0 pp)
                shift_specs = [
                    ("day", f"{ds} 08:00:00", f"{ds} 20:00:00", 34560.0, 2880.0, 495.2, 20.0),
                    ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00", 34560.0, 5760.0, 452.0, 20.0),
                ]
            elif d == esc_d:
                # Escalation: TEEP drops further to 58.00% (-14.00 pp), U_plan ~64.44%, OEE 90%
                # Day: 496m (29760s) -> good 446.4 (62.0%); Night: 432m (25920s) -> good 388.8 (54.0%)
                # Full day good = 835.2 / 1440 = 58.00%
                shift_specs = [
                    ("day", f"{ds} 08:00:00", f"{ds} 20:00:00", 34560.0, 4800.0, 466.4, 20.0),
                    ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00", 34560.0, 8640.0, 408.8, 20.0),
                ]
            elif d in recur_ds:
                # Recurrence: 65.00% (-7.00 pp) -> Day 68% (544m), Night 62% (496m)
                shift_specs = [
                    ("day", f"{ds} 08:00:00", f"{ds} 20:00:00", 34560.0, 1920.0, 509.6, 20.0),
                    ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00", 34560.0, 4800.0, 466.4, 20.0),
                ]
            elif d in recov_ds or d in (date(2026, 11, 22), date(2026, 11, 23), date(2026, 11, 24)):
                # Exact clean 72.00% baseline / recovery days
                shift_specs = [
                    ("day", f"{ds} 08:00:00", f"{ds} 20:00:00", 34560.0, 0.0, 538.4, 20.0),
                    ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00", 34560.0, 0.0, 538.4, 20.0),
                ]
            else:
                # Normal days with tiny realistic jitter (~72% +/- 0.4 pp)
                j_min = jitter_seq[idx % len(jitter_seq)] * 3.0
                p_open = (576.0 + j_min) * 60.0
                good = (p_open / 60.0) * 0.90
                shift_specs = [
                    ("day", f"{ds} 08:00:00", f"{ds} 20:00:00", p_open, 0.0, good + 20.0, 20.0),
                    ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00", p_open, 0.0, good + 20.0, 20.0),
                ]

            for sh, st_ts, en_ts, p_open, p_stop, actual_out, scrap_c in shift_specs:
                p_run = max(p_open - p_stop, 0.0)
                conn.execute(
                    "INSERT INTO synth_line_production "
                    "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
                    " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
                    " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                    "VALUES ('F01', 'L01', ?, ?, ?, ?, ?, ?, ?, ?, 60.0, 1.0, 0.0, ?, 100.0, 1)",
                    (ds, sh, st_ts, en_ts, p_open, p_stop, p_open, p_run * 0.9, actual_out),
                )
                if scrap_c > 0:
                    conn.execute(
                        "INSERT INTO synth_scrap_events "
                        "(factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
                        "VALUES ('F01', 'L01', ?, ?, 'P01', ?)",
                        (ds, sh, scrap_c),
                    )

            # --- Control lines L02..L04 (always stable ~76%) ---
            for c_idx, lc in enumerate(control_lines):
                p_run_s = (608.0 + jitter_seq[(idx + c_idx) % len(jitter_seq)] * 2.0) * 60.0
                good_c = (p_run_s / 60.0) * 0.90
                for sh, st_ts, en_ts in (
                    ("day", f"{ds} 08:00:00", f"{ds} 20:00:00"),
                    ("night", f"{ds} 20:00:00", f"{nxt} 08:00:00"),
                ):
                    conn.execute(
                        "INSERT INTO synth_line_production "
                        "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
                        " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
                        " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                        "VALUES ('F01', ?, ?, ?, ?, ?, ?, 0.0, ?, ?, 60.0, 1.0, 0.0, ?, 100.0, 1)",
                        (lc, ds, sh, st_ts, en_ts, p_run_s, p_run_s, p_run_s * 0.9, good_c + 10.0),
                    )
                    conn.execute(
                        "INSERT INTO synth_scrap_events "
                        "(factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
                        "VALUES ('F01', ?, ?, ?, 'P01', 10.0)",
                        (lc, ds, sh),
                    )

            # --- Events ---
            for lc in ("L01", *control_lines):
                conn.execute(
                    "INSERT INTO synth_line_events "
                    "(factory_code, line_code, shift_code, event_time, end_time, event_type, severity, work_order_id, revision, summary, operator_phone) "
                    "VALUES ('F01', ?, 'day', ?, ?, 'ROUTINE_CALIBRATION', 'INFO', ?, 1, 'Routine daily startup check', '13900001111')",
                    (lc, f"{ds} 08:05:00", f"{ds} 08:15:00", f"WO-CAL-{lc}-{ds}"),
                )
            if d in drop_ds or d == esc_d:
                conn.execute(
                    "INSERT INTO synth_line_events "
                    "(factory_code, line_code, shift_code, event_time, end_time, event_type, severity, work_order_id, revision, summary, operator_phone) "
                    "VALUES ('F01', 'L01', 'night', ?, ?, 'SCHEDULE_REDUCTION', 'WARN', ?, 1, 'Night shift schedule reduced', '13900002222')",
                    (f"{ds} 20:00:00", f"{ds} 21:36:00", f"WO-SCH-L01-{ds}"),
                )
            if d == esc_d:
                conn.execute(
                    "INSERT INTO synth_line_events "
                    "(factory_code, line_code, shift_code, event_time, end_time, event_type, severity, work_order_id, revision, summary, operator_phone) "
                    "VALUES ('F01', 'L01', 'night', ?, ?, 'EQUIPMENT_STOP', 'HIGH', ?, 1, 'Unplanned mold clamp fault', '13900003333')",
                    (f"{ds} 21:00:00", f"{ds} 22:24:00", f"WO-EQ-L01-{ds}"),
                )

        conn.commit()
    finally:
        conn.close()

    return SixtyDayTeepScenario(
        db_path=db_path,
        factory_code="F01",
        target_line="L01",
        control_lines=control_lines,
        warmup_start=warmup_start.isoformat(),
        eval_start=eval_start.isoformat(),
        eval_end=eval_end.isoformat(),
        missing_day=missing_d.isoformat(),
        incomplete_shift_day=incomplete_d.isoformat(),
        drop_days=tuple(d.isoformat() for d in drop_ds),
        escalation_day=esc_d.isoformat(),
        recovery_days=tuple(d.isoformat() for d in recov_ds),
        recurrence_days=tuple(d.isoformat() for d in recur_ds),
    )


def inject_revised_teep_day(
    db_path: Path,
    *,
    stat_date: str,
    line_code: str = "L01",
    day_output: float = 538.4,
    night_output: float = 538.4,
    day_stop_sec: float = 0.0,
    night_stop_sec: float = 0.0,
) -> None:
    """Simulate late-arriving / revised production data for a specific date (triggers superseding observation)."""
    d = date.fromisoformat(stat_date)
    nxt = (d + timedelta(days=1)).isoformat()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "DELETE FROM synth_line_production WHERE factory_code = 'F01' AND line_code = ? AND stat_date = ?",
            (line_code, stat_date),
        )
        conn.execute(
            "DELETE FROM synth_scrap_events WHERE factory_code = 'F01' AND line_code = ? AND stat_date = ?",
            (line_code, stat_date),
        )
        for sh, st_ts, en_ts, p_stop, out_v in (
            ("day", f"{stat_date} 08:00:00", f"{stat_date} 20:00:00", day_stop_sec, day_output),
            ("night", f"{stat_date} 20:00:00", f"{nxt} 08:00:00", night_stop_sec, night_output),
        ):
            p_run = max(34560.0 - p_stop, 0.0)
            conn.execute(
                "INSERT INTO synth_line_production "
                "(factory_code, line_code, stat_date, shift_code, shift_start_ts, shift_end_ts, "
                " plan_open_sec, plan_stop_sec, actual_open_sec, actual_run_sec, cycle_sec, "
                " plan_carriers, trial_carriers, actual_output, total_cycles, is_valid) "
                "VALUES ('F01', ?, ?, ?, ?, ?, 34560.0, ?, 34560.0, ?, 60.0, 1.0, 0.0, ?, 100.0, 1)",
                (line_code, stat_date, sh, st_ts, en_ts, p_stop, p_run * 0.9, out_v),
            )
            conn.execute(
                "INSERT INTO synth_scrap_events "
                "(factory_code, line_code, stat_date, shift_code, part_code, scrap_parts) "
                "VALUES ('F01', ?, ?, ?, 'P01', 20.0)",
                (line_code, stat_date, sh),
            )
        conn.commit()
    finally:
        conn.close()
