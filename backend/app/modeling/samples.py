"""Pure Synthetic Downloadable Sample Packs & Blank-Input Guide (`samples.py`).

Generates deterministic, watermarked `[纯合成演练样例]` files on the fly (`.xlsx`, `.docx`, `.md`)
so non-SQL users can download, inspect, and rehearse self-service modeling in an isolated workspace
WITHOUT touching any real customer data or auto-injecting objects into formal workspaces.

Packs:
1. `mfg_teep_pack`: Manufacturing Line TEEP (multi-sheet Excel data source + Word spec +
   conflicting finance memo + independent multi-line Excel reference report).
2. `logistics_sla_renamed_pack`: Logistics Order Fulfillment SLA using 100% renamed/anonymized
   column names (`biz_dt`, `hub_zone`, `depot_id`, `vendor_id`, `pkg_total`, `pkg_shipped_ok`,
   `pkg_delivered_ok`, `log_id`, `log_ts`, `issue_cat`) to validate cross-industry portability.
3. `blank_input_guide`: Plain-language blank-workspace preparation guide + ready-to-fill
   reference answer Excel template.
"""
from __future__ import annotations

from datetime import date, timedelta
from io import BytesIO
from typing import Any

from docx import Document as DocxDocument
import openpyxl


def _build_docx(title: str, paragraphs: list[str]) -> bytes:
    doc = DocxDocument()
    doc.add_heading(title, level=1)
    for p in paragraphs:
        doc.add_paragraph(p)
    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _build_workbook(sheets: list[tuple[str, list[str], list[list[Any]]]]) -> bytes:
    wb = openpyxl.Workbook()
    first = True
    for sname, headers, rows in sheets:
        ws = wb.active if first else wb.create_sheet(title=sname)
        if first:
            ws.title = sname
            first = False
        ws.append(headers)
        for r in rows:
            ws.append(r)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _mfg_data_xlsx() -> bytes:
    """35-day pure synthetic multi-sheet manufacturing workbook importable via /api/datasources/upload."""
    master_rows = [
        ["F01", "L01", "发泡线 L01（合成样例）", "发泡线"],
        ["F01", "L02", "发泡线 L02（合成样例）", "发泡线"],
        ["F01", "L03", "发泡线 L03（合成样例）", "发泡线"],
    ]
    prod_rows: list[list[Any]] = []
    scrap_rows: list[list[Any]] = []
    event_rows: list[list[Any]] = []

    start_d = date(2026, 10, 27)
    ev_seq = 1
    for i in range(35):
        d = start_d + timedelta(days=i)
        ds = d.isoformat()
        next_ds = (d + timedelta(days=1)).isoformat()
        for line in ("L01", "L02", "L03"):
            if line == "L01" and ds in ("2026-11-29", "2026-11-30"):
                # L01 drops from 72.22% (130/180) to 62.22% (112/180):
                # DAY: 64 good, 74 planned, 90 theory; NIGHT: 52 good (split into 2 rows!), 70 planned, 90 theory; scrap=4 -> net=112
                prod_rows.append([ds, "F01", line, "DAY", f"{ds} 08:00:00", f"{ds} 20:00:00", 64, 74, 90, 180])
                prod_rows.append([ds, "F01", line, "NIGHT", f"{ds} 20:00:00", f"{next_ds} 04:00:00", 30, 40, 90, 180])
                prod_rows.append([ds, "F01", line, "NIGHT", f"{next_ds} 04:00:00", f"{next_ds} 08:00:00", 22, 30, 90, 180])
                scrap_rows.append([ds, next_ds, "F01", line, 4])
                if ds == "2026-11-30":
                    event_rows.append([
                        f"EV-{ev_seq:04d}", "F01", line, "NIGHT", f"{ds} 22:15:00",
                        "EQUIPMENT_STOP", "high", "[合成演练] 夜班温控阀异常停机 48 分钟",
                    ])
                    ev_seq += 1
            elif line == "L02" and ds == "2026-11-30":
                # L02 rises slightly to 74.44% (134/180)
                prod_rows.append([ds, "F01", line, "DAY", f"{ds} 08:00:00", f"{ds} 20:00:00", 68, 78, 90, 180])
                prod_rows.append([ds, "F01", line, "NIGHT", f"{ds} 20:00:00", f"{next_ds} 08:00:00", 70, 78, 90, 180])
                scrap_rows.append([ds, next_ds, "F01", line, 4])
            else:
                # Normal baseline: (66 + 68 - 4) / 180 = 130 / 180 = 72.22%
                prod_rows.append([ds, "F01", line, "DAY", f"{ds} 08:00:00", f"{ds} 20:00:00", 66, 76, 90, 180])
                prod_rows.append([ds, "F01", line, "NIGHT", f"{ds} 20:00:00", f"{next_ds} 08:00:00", 68, 76, 90, 180])
                scrap_rows.append([ds, next_ds, "F01", line, 4])

    return _build_workbook([
        ("mfg_line_master", ["factory_code", "line_code", "line_name", "line_type"], master_rows),
        (
            "mfg_shift_prod",
            [
                "stat_date", "factory_code", "line_code", "shift_code",
                "shift_start_ts", "shift_end_ts", "good_racks", "planned_racks",
                "theory_racks_shift", "full_day_theory_racks",
            ],
            prod_rows,
        ),
        ("mfg_scrap_log", ["prod_date", "reg_date", "factory_code", "line_code", "scrap_racks"], scrap_rows),
        (
            "mfg_line_events",
            ["event_id", "factory_code", "line_code", "shift_code", "event_time", "event_type", "severity", "summary"],
            event_rows,
        ),
    ])


def _mfg_spec_docx() -> bytes:
    return _build_docx(
        "[纯合成演练样例] 产线综合效能 TEEP 口径规范（生产部 v1）",
        [
            "声明：本文件为 AgentLab 离线自测纯合成演练样例，不含任何真实企业数据。",
            "1. 指标定义：产线 TEEP（%）=（净良品模架数 ÷ 理论产能模架数）× 100%，其中净良品模架数 = 产出模架数（good_racks）扣除对应生产日发生的报废模架数（scrap_racks）。",
            "2. 跨日夜班归属：夜班（20:00 至次日 08:00）统一归入开班日（shift_start_date），按 08:00 班次切日统计。",
            "3. 报废日期归属：报废按生产发生日（prod_date / occurrence_date）归属统计期，不得按次日登记日（reg_date）跨期扣减。",
            "4. 多行理论产能去重：同一产线同一班次若因换型或停机拆分为多条生产记录，应按「产线 × 业务日 × 班次」先取本班理论产能（theory_racks_shift）去重汇总，严禁直接累加全天理论产能列（full_day_theory_racks）。",
            "5. 构成因子关系：计划达成因子 = Σplanned_racks ÷ Σ按班次去重(theory_racks_shift)。"
            "执行效率因子 = (Σgood_racks − Σscrap_racks) ÷ Σplanned_racks。"
            "报废按工厂、产线和生产日扣减一次。TEEP = 计划达成因子 × 执行效率因子，先用未舍入的比值相乘，再换算为百分数。",
            "6. 异常事件时间窗：设备停机记录（mfg_line_events）按工厂与产线复合对象隔离，严格仅查目标异常当期（lag=0），仅作为排查线索，最终根因须现场核实。",
        ],
    )


def _mfg_conflict_md() -> bytes:
    text = (
        "# [纯合成演练样例] 工厂日报旧口径备忘（财务计划历史稿 · 用于冲突演练）\n\n"
        "> 本文件故意与生产部 v1 规范在 3 处规则存在冲突，用于验证 AgentLab 冲突识别、业务确认、误选撤回与对账纠错。\n\n"
        "1. 夜班跨零点归入结束日（按交班次日统计）。\n"
        "2. 报废按财务登记日（reg_date）统一扣减，历史报表未严格限定生产发生日。\n"
        "3. 原口径直接对所有明细行求和全天理论产能（full_day_theory_racks）。\n"
    )
    return text.encode("utf-8")


def _mfg_reference_xlsx() -> bytes:
    rows = [
        ["cand_mfg_shift_prod_rate", "2026-11-18", "F01", "L01", 72.22],
        ["cand_mfg_shift_prod_rate", "2026-11-23", "F01", "L01", 72.22],
        ["cand_mfg_shift_prod_rate", "2026-11-30", "F01", "L01", 62.22],
        ["cand_mfg_shift_prod_rate", "2026-11-23", "F01", "L02", 72.22],
        ["cand_mfg_shift_prod_rate", "2026-11-30", "F01", "L02", 74.44],
    ]
    return _build_workbook([
        ("TEEP_独立核对表", ["metric_key", "period", "factory_code", "line_code", "expected_value"], rows),
    ])


def _logistics_renamed_data_xlsx() -> bytes:
    """35-day pure synthetic logistics workbook with 100% renamed/anonymized column names."""
    fact_rows: list[list[Any]] = []
    inc_rows: list[list[Any]] = []
    start_d = date(2026, 11, 7)
    seq = 1
    for i in range(35):
        d = start_d + timedelta(days=i)
        ds = d.isoformat()
        for depot in ("WH01", "WH02"):
            if depot == "WH01" and ds in ("2026-12-10", "2026-12-11"):
                # WH01 drops from 90.00% (180/200) to 80.00% (160/200), driven by JD
                fact_rows.append([ds, "EAST", depot, "SF", 100, 96, 92])
                fact_rows.append([ds, "EAST", depot, "JD", 100, 84, 68])
                if ds == "2026-12-11":
                    inc_rows.append([
                        f"LOG-{seq:04d}", f"{ds} 09:30:00", "EAST", depot,
                        "LINEHAUL_OUTAGE", 65, "[合成演练] 华东干线分拨晚点导致 JD 准时送达率下滑",
                    ])
                    seq += 1
            else:
                fact_rows.append([ds, "EAST", depot, "SF", 100, 96, 92])
                fact_rows.append([ds, "EAST", depot, "JD", 100, 94, 88])
    return _build_workbook([
        (
            "ops_daily_fact",
            ["biz_dt", "hub_zone", "depot_id", "vendor_id", "pkg_total", "pkg_shipped_ok", "pkg_delivered_ok"],
            fact_rows,
        ),
        (
            "ops_incident_log",
            ["log_id", "log_ts", "hub_zone", "depot_id", "issue_cat", "delay_min", "note"],
            inc_rows,
        ),
    ])


def _logistics_renamed_spec_docx() -> bytes:
    return _build_docx(
        "[纯合成演练样例] 区域仓配履约达成率口径规范（匿名字段版 v1）",
        [
            "声明：本文件为 AgentLab 离线自测纯合成演练样例（表与列名全部改名匿名），用于验证跨行业、跨字段名复用能力。",
            "1. 指标定义：仓配准时履约率（%）=（按时签收包裹数 ÷ 总受理包裹数）× 100%。",
            "2. 复合对象层级：上级大区编码（hub_zone）→ 核心仓库编码（depot_id）→ 承运商切片（vendor_id）。按自然日（00:00 切日，Asia/Shanghai）统计。",
            "3. 构成因子关系：准时履约率 = 准时发运率（按时出库数 ÷ 总受理数）× 干线送达率（按时签收数 ÷ 按时出库数），在单仓与大区汇总口径下均通分闭合。",
            "4. 异常事件关联：运营异常日志（ops_incident_log）按大区与仓库复合对象关联，严格仅查异常目标当期（lag=0），仅作证据线索，需仓配运营团队现场核实。",
        ],
    )


def _logistics_renamed_reference_xlsx() -> bytes:
    rows = [
        ["2026-11-27", "EAST", "WH01", 90.00],
        ["2026-12-04", "EAST", "WH01", 90.00],
        ["2026-12-11", "EAST", "WH01", 80.00],
        ["2026-12-04", "EAST", "WH02", 90.00],
        ["2026-12-11", "EAST", "WH02", 90.00],
    ]
    return _build_workbook([
        ("SLA_独立核对表", ["period", "hub_zone", "depot_id", "expected_value"], rows),
    ])


def _blank_guide_md() -> bytes:
    text = """# AgentLab 空白工作区首次接入指南（无源码 / 无需编写 SQL）

> 本文档面向首次使用 AgentLab 的业务人员与实施搭建人员。正式业务建模空间默认完全空白，不会自动注入演示指标或演示对象。

## 一、开始前需要准备的三类材料

1. **业务数据来源（二选一）**
   - **本地表格导入（最快上手）**：准备一份包含明细数据的 `.xlsx`（支持多工作表，如产量表 + 报废表 + 事件日志表）或 `.csv` 文件，在「1. 资料导入 → 数据接入」中一键导入为只读数据源。
   - **企业只读数据库连接**：由实施搭建人员填写只读账号（支持 SQLite、PostgreSQL、MySQL/MariaDB、Oracle、Parquet），先点击「运行连接与权限测试」完成 **驱动 → 配置 → 连通性 → 只读权限 → 表结构预览** 5 项前置检查，再关联至建模空间。

2. **业务口径说明文档（至少 1 份）**
   - 支持 `.docx` / `.md` / `.txt` / `.pdf`，用自然业务语言写明：指标分子分母含义、跨日班次归属、报废/扣减归属期、多行去重规则、构成因子及异常事件时间窗口。
   - 若多部门存在口径分歧，可同时上传两份文档，系统会自动提取冲突点并交由业务人员逐项确认。

3. **独立参考核对表（强烈建议，用于“防自证”独立对账）**
   - 可下载同包的 `reference_answer_template.xlsx`，按模板填入至少 2 个不同对象或日期的人工已核定结果（`period`、上级编码、对象编码、`expected_value`）。
   - 系统严禁“自己算自己对账”，只有与独立参考表或分子分母独立复算核验通过后，才允许进入正式发布。

## 二、角色分工边界

- **业务人员**：上传业务文档与参考报表、设置业务时区/日历/班次/事件时间窗口、逐项确认或撤回口径冲突、查看试算对账结果。**无需接触 SQL 或底层表列名。**
- **实施搭建人员 / 管理员**：配置只读数据库连接、当数据表使用内部缩写或匿名字段名时通过下拉列表映射字段角色、预览发布影响、执行原子发布与版本回退。

## 三、演练数据与正式空间隔离说明

- 您下载的纯合成样例包均带有 `[纯合成演练样例]` 标注，不含任何真实客户数据。
- 下载样例文件不会自动写入数据库；建议单独新建一个命名含 `[演练]` 的空间体验全流程，正式接入客户数据时另建正式空间，互不干扰。
"""
    return text.encode("utf-8")


def _blank_reference_template_xlsx() -> bytes:
    rows = [
        ["2026-11-23", "F01", "L01", 72.22, "示例行：请替换为贵司人工已核定结果后删除本说明列"],
        ["2026-11-30", "F01", "L01", 62.22, "示例行：建议覆盖至少 2 个日期与 2 个核心对象"],
    ]
    return _build_workbook([
        ("独立参考答案模板", ["period", "parent_code", "object_id", "expected_value", "note_optional"], rows),
    ])


_PACKS: dict[str, dict[str, Any]] = {
    "mfg_teep_pack": {
        "pack_id": "mfg_teep_pack",
        "title": "制造业产线效能（TEEP）纯合成演练包",
        "industry": "离散/流程制造",
        "is_synthetic": True,
        "renamed_schema": False,
        "summary": "含 35 天双班拆行与跨日报废陷阱的多表 Excel 数据源、生产部 Word 规范、财务冲突旧稿与多线独立核对表。",
        "files": [
            {
                "file_key": "data_xlsx",
                "filename": "mfg_teep_synthetic_data.xlsx",
                "role": "datasource_upload",
                "label": "多工作表合成数据（导入为数据源）",
                "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "builder": _mfg_data_xlsx,
            },
            {
                "file_key": "spec_docx",
                "filename": "mfg_teep_spec_v1.docx",
                "role": "business_spec",
                "label": "生产部口径规范 Word（v1）",
                "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "builder": _mfg_spec_docx,
            },
            {
                "file_key": "conflict_md",
                "filename": "mfg_teep_legacy_conflict.md",
                "role": "supplement",
                "label": "财务旧口径冲突备忘（可选演练冲突）",
                "mime": "text/markdown; charset=utf-8",
                "builder": _mfg_conflict_md,
            },
            {
                "file_key": "reference_xlsx",
                "filename": "mfg_teep_reference_answers.xlsx",
                "role": "reference_answer",
                "label": "独立多线参考核对表（Excel）",
                "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "builder": _mfg_reference_xlsx,
            },
        ],
    },
    "logistics_sla_renamed_pack": {
        "pack_id": "logistics_sla_renamed_pack",
        "title": "供应链仓配履约率纯合成演练包（全匿名改名字段）",
        "industry": "供应链与仓配物流",
        "is_synthetic": True,
        "renamed_schema": True,
        "summary": "全部表名与字段名改名（biz_dt, hub_zone, depot_id, vendor_id, pkg_total, pkg_shipped_ok, pkg_delivered_ok, issue_cat），验证跨行业与陌生表结构零硬编码搭建。",
        "files": [
            {
                "file_key": "data_xlsx",
                "filename": "logistics_sla_renamed_data.xlsx",
                "role": "datasource_upload",
                "label": "匿名字段多表合成数据（导入为数据源）",
                "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "builder": _logistics_renamed_data_xlsx,
            },
            {
                "file_key": "spec_docx",
                "filename": "logistics_sla_spec_v1.docx",
                "role": "business_spec",
                "label": "仓配履约率口径规范 Word（v1）",
                "mime": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "builder": _logistics_renamed_spec_docx,
            },
            {
                "file_key": "reference_xlsx",
                "filename": "logistics_sla_reference_answers.xlsx",
                "role": "reference_answer",
                "label": "独立多仓参考核对表（Excel）",
                "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "builder": _logistics_renamed_reference_xlsx,
            },
        ],
    },
    "blank_input_guide": {
        "pack_id": "blank_input_guide",
        "title": "空白工作区接入准备指南与空白模板",
        "industry": "通用（跨行业）",
        "is_synthetic": True,
        "renamed_schema": False,
        "summary": "面向非技术用户的准备清单（说明需准备哪些表格、规范与核对列）及可直接填写的空白参考核对 Excel 模板。",
        "files": [
            {
                "file_key": "guide_md",
                "filename": "AgentLab_空白建模接入说明.md",
                "role": "guide",
                "label": "空白接入准备说明（Markdown）",
                "mime": "text/markdown; charset=utf-8",
                "builder": _blank_guide_md,
            },
            {
                "file_key": "ref_template_xlsx",
                "filename": "reference_answer_template.xlsx",
                "role": "reference_answer",
                "label": "空白独立参考核对表模板（Excel）",
                "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "builder": _blank_reference_template_xlsx,
            },
        ],
    },
}


def list_sample_packs() -> list[dict[str, Any]]:
    """Return metadata for all downloadable pure synthetic sample packs & blank-input guide."""
    out: list[dict[str, Any]] = []
    for pack in _PACKS.values():
        out.append({
            "pack_id": pack["pack_id"],
            "title": pack["title"],
            "industry": pack["industry"],
            "is_synthetic": pack["is_synthetic"],
            "renamed_schema": pack["renamed_schema"],
            "summary": pack["summary"],
            "files": [
                {
                    "file_key": f["file_key"],
                    "filename": f["filename"],
                    "role": f["role"],
                    "label": f["label"],
                    "download_url": f"/api/modeling/samples/{pack['pack_id']}/download/{f['file_key']}",
                }
                for f in pack["files"]
            ],
        })
    return out


def build_sample_file(pack_id: str, file_key: str) -> tuple[str, str, bytes]:
    """Generate `(filename, media_type, content_bytes)` for a synthetic sample file."""
    pack = _PACKS.get(pack_id)
    if not pack:
        raise KeyError(f"找不到演练样例包「{pack_id}」")
    for f in pack["files"]:
        if f["file_key"] == file_key:
            return str(f["filename"]), str(f["mime"]), f["builder"]()
    raise KeyError(f"样例包「{pack_id}」中不存在文件「{file_key}」")
