"""Optional, clearly labelled synthetic fixtures imported through the ordinary table publisher.

They become real versioned uploads. No pre-calculated observations, attributions or conclusions.
"""
from __future__ import annotations

import csv
import io

from sqlalchemy.ext.asyncio import AsyncSession

from app.data import table_versions
from app.db.base import new_id
from app.db.models import DataSource

from ..contracts import Json
from ..tsm.binding import Definition


def production() -> dict[str, list[list]]:
    output = {k: [["fact_id", "business_day", "line_code", "shift_code", "amount", "revision_no", "cancelled"]]
              for k in ("production", "approved_plan", "capacity")}
    for day, values in (
        ("2026-12-15", [(1140, 1200, 1500), (1020, 1200, 1500), (260, 400, 500), (220, 400, 500)]),
        ("2026-12-22", [(390, 400, 500), (350, 400, 500), (810, 1200, 1500), (690, 1200, 1500)]),
    ):
        for i, triple in enumerate(values):
            for name, v in zip(output, triple, strict=True):
                row = [f"{name}-{day}-{i}", day, "A" if i < 2 else "B", "day" if i % 2 == 0 else "night", v, 1, 0]
                output[name].append(row)
    output["approved_plan"].extend([
        ["extra", "2026-12-22", "A", "day", 100, 1, 0],
        ["extra", "2026-12-22", "A", "day", 100, 2, 1],
        list(output["approved_plan"][1]),
    ])
    header = ["ticket", "line_code", "asset", "began", "ended", "recorded", "finding", "origin_ref"]
    output["equipment_log"] = [header,
        ["E7-1", "B", "E7", "2026-12-22 09:00:00", "2026-12-22 09:40:00", "2026-12-22 13:00:00",
         "interruption", "log-7"],
        ["E7-2", "B", "E7", "2026-12-22 09:20:00", "2026-12-22 09:50:00", "2026-12-22 13:00:00",
         "interruption", "log-7"],
    ]
    output["assignments"] = [header,
        ["R-1", "B", "E7", "2026-12-22 08:00:00", "2026-12-22 20:00:00", "2026-12-21 17:00:00",
         "transfer", "roster-1"],
        ["R-2", "B", "E7", "2026-12-22 08:00:00", "2026-12-22 20:00:00", "2026-12-22 15:00:00",
         "unchanged", "counter-2"],
    ]
    output["adjustments"] = [header,
        ["P-7", "B", "E7", "2026-12-22 08:00:00", "2026-12-22 20:00:00", "2026-12-21 17:00:00",
         "approved", "roster-1"]]
    output["tasks"] = [header,
        ["W-1", "B", "E7", "2026-12-22 08:00:00", "2026-12-22 12:00:00", "2026-12-21 20:00:00",
         "scheduled", "task-1"]]
    output["substitutions"] = [header,
        ["S-1", "B", "E7", "2026-12-22 09:10:00", "2026-12-22 12:00:00", "2026-12-22 09:10:00",
         "substitute", "sub-1"]]
    return output


async def upload(session: AsyncSession, title: str, tables: dict[str, list[list]]) -> dict[str, Json]:
    suffix = new_id()[:7]
    links = {}
    for key, records in tables.items():
        buffer = io.StringIO()
        csv.writer(buffer).writerows(records)
        source = DataSource(id=new_id(), name=f"{title} · {key} · {suffix}", kind="sqlite",
                            readonly=True, description="TallyGraph 用户主动导入的合成示例", origin="upload")
        await table_versions.publish_upload(session, source, buffer.getvalue().encode(), f"{key}.csv")
        links[key] = {"source_id": source.id, "table": next(iter(source.schema_cache["tables"])),
                      "snapshot_id": source.current_snapshot_id}
    return links


def factory(links: dict[str, Json]) -> Definition:
    names = {"A": ("production", "实际产量"), "P": ("approved_plan", "批准计划"), "C": ("capacity", "理论产能")}
    model = {
        "object_id": "factory_teep", "name": "综合产能利用率", "aliases": ["TEEP", "工厂效率"],
        "description": "实际产量与批准计划之比，乘以批准计划与理论产能之比。先按业务事实去重，再按角色对齐。",
        "owner": "生产运营", "basis": "合成工厂班报 · 1.0", "population": "已纳入排产的生产线及其班次",
        "unit": "%", "format": "percent", "output": "teep",
        "dimensions": {"line": {"label": "产线", "entity": "line", "role": "production_line"},
                       "shift": {"label": "班次", "entity": "shift", "role": "work_shift"},
                       "factory": {"label": "工厂", "entity": "factory", "role": "site"}},
        "facts": {name: {"label": label, "grain": "生产线、班次、业务日、单据", "revision": "latest"}
                  for name, label in names.values()},
        "measures": {key: {"label": label, "fact": name, "unit": "件", "domain": "nonnegative"}
                     for key, (name, label) in names.items()},
        "formulas": {
            "O": {"label": "计划达成率", "op": "divide", "inputs": ["A", "P"]},
            "U": {"label": "计划负荷率", "op": "divide", "inputs": ["P", "C"]},
            "teep": {"label": "综合产能利用率", "op": "multiply", "inputs": ["O", "U"]}},
        "policy": {"ratio": ["A", "C"], "compare": "percentage_points", "direction": "higher"},
        "hypotheses": {
            "transfer": {"label": "产能配置调整", "subject": "line", "proposition": "转入配置和相应调整审批均有记录",
                         "signal": "share", "direction": "increase", "mode": "occurrence",
                         "alternative": "成员映射或统计批次改变", "support": ["transfer", "approved"],
                         "require_all_support": True,
                         "contradict": ["unchanged"], "evidence_limit": "排产记录只支持配置调查，需与实际执行核对。"},
            "interruption": {"label": "设备中断", "subject": "line", "proposition": "所查时段有设备中断记录",
                             "signal": "within", "direction": "decrease",
                             "alternative": "重复上报或窗口外检修", "support": ["interruption"],
                             "contradict": ["normal"], "evidence_limit": "仅核算设备暴露时间，不能推定产量损失或责任。"},
        }}
    roles = {"line": {"column": "line_code", "mapping": [
        {"source_value": x, "member_id": x, "label": label} for x, label in [("A", "甲线"), ("B", "乙线")]]},
        "shift": {"column": "shift_code", "mapping": [
            {"source_value": x, "member_id": x, "label": label} for x, label in [("day", "日班"), ("night", "夜班")]]},
        "factory": {"fixed": "1050"}}
    facts = {name: {**links[name], "date_column": "business_day", "key": ["fact_id"],
                    "revision": "revision_no", "cancelled": "cancelled", "roles": roles, "fields": {k: "amount"}}
             for k, (name, _) in names.items()}
    evidence = {"subject": "line_code", "event_id": "ticket", "asset": "asset",
                "start": "began", "end": "ended", "known_at": "recorded", "status": "finding",
                "origin": "origin_ref", "proof": "合成设备与排班日志，按产线登记",
                "coverage": {"start": "2026-12-22", "end": "2026-12-23"}, "late_minutes": 180}
    binding = {
        "basis": "1050 合成工厂 · 生产、计划、理论产能和设备原始表",
        "calendar": {"cutoff": "08:00", "shifts": {"day": "08:00", "night": "20:00"},
                     "closed_through": "2026-12-22"},
        "implementations": [{"key": "factory", "kind": "tables", "facts": facts,
                             "consistency_basis": "同一闭账批次的三份冻结原表"}],
        "references": {"goal": {"label": "全厂目标", "revision": "goal@4", "authority": "合成经营计划",
                                "kind": "target", "unit": "%", "value": "0.60",
                                "period": {"start": "2026-12-22", "end": "2026-12-23"}}},
        "uses": ["explore", "workflow", "monitor", "report", "investigation", "restate"],
        "evidence": {
            "transfer": [{**evidence, **links["assignments"]}, {**evidence, **links["adjustments"]}],
            "interruption": [{**evidence, **links["equipment_log"]},
                             {**evidence, **links["tasks"], "role": "window", "accepted": ["scheduled"]},
                             {**evidence, **links["substitutions"], "role": "response", "accepted": ["substitute"]}],
        },
        "inquiry_scopes": {"E7_day": {"label": "乙线日班 · E7 作业", "hypothesis": "interruption",
                                     "subject": "B", "asset": "E7", "authority": "合成排产任务 W-1",
                                     "start": "2026-12-22T08:00:00+08:00", "end": "2026-12-22T12:00:00+08:00"}},
    }
    return Definition(model=model, binding=binding)
