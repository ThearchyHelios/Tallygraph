"""多格式企业级报告交付物构建器（原生多 Sheet `.xlsx`、零依赖 OOXML `.docx`、高管转发矢量 `.svg` 摘要卡）。

设计要点：
1. `.xlsx`：优先使用 `openpyxl` 生成多工作表原生工作簿，若环境未安装 `openpyxl` 则平滑回退至纯标准库
   `zipfile` + SpreadsheetML XML 生成器（`render_xlsx_stdlib`）：
   - `Sheet1 报告与指标摘要`：标题横幅、出具印章、核心指标汇总表、正文结论摘要；
   - `Sheet2..N 查询快照 Q1..Qn`：已脱敏结果集，数值列写入原生数值类型，长数字编号与前导零编码写入字符串
     防止科学计数法失真，自动计算列宽；
   - `末页 数据血缘与封存哈希`：运行元数据、封存核验结论、清单哈希、报告文档哈希与各查询快照 SQL 血缘。
2. `.docx`：纯标准库 `zipfile` + WordprocessingML（`word/document.xml`）生成 Word 与 WPS 可直接编辑的正式文档，
   包含标题、出具印章框、指标表、结构化段落列表、内嵌快照数据表与封存指纹页脚，零外部依赖。
3. `.svg`：生成适配移动端群聊转发的高清矢量「核心结论与指标摘要长图卡片」。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import html
import io
import math
import re
from typing import Any
import zipfile

try:
    import openpyxl  # type: ignore[import-untyped]
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side  # type: ignore[import-untyped]
    from openpyxl.utils import get_column_letter  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover
    openpyxl = None  # type: ignore[assignment]

_PLAIN_NUM_RE = re.compile(r"^-?(?:0|[1-9]\d*)(?:\.\d+)?$")
_ALL_DIGITS_RE = re.compile(r"^\d+$")
_ID_COL_HINTS = (
    "id",
    "_id",
    "code",
    "no",
    "sn",
    "phone",
    "mobile",
    "tel",
    "card",
    "order_no",
    "编号",
    "单号",
    "编码",
    "工号",
    "卡号",
    "手机",
    "电话",
    "身份证",
    "流水号",
)
_FORMULA_CHARS = ("=", "+", "-", "@")
_CITE_TAG_RE = re.compile(r"\[\[(?:v|m|a|q|s|see|table):([^\]]+)\]\]")
_MD_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_MD_CODE_RE = re.compile(r"`([^`]+)`")
_INVALID_SHEET_CHARS = re.compile(r"[:\\/?*\[\]]")


def _xml_esc(val: Any) -> str:
    text = str(val if val is not None else "")
    # 过滤 XML 1.0 非法控制字符
    cleaned = "".join(ch for ch in text if ch in ("\t", "\n", "\r") or ord(ch) >= 0x20)
    return html.escape(cleaned, quote=True)


def _visual_width(text: str) -> int:
    width = 0
    for ch in str(text or ""):
        width += 2 if ord(ch) > 127 else 1
    return width


def _is_id_column(col_name: str) -> bool:
    low = str(col_name or "").strip().lower()
    if not low:
        return False
    if low == "id" or low.endswith(("_id", "_no", "_code", "_sn")):
        return True
    return any(h in low for h in _ID_COL_HINTS if len(h) >= 2 and h not in ("id", "no", "sn"))


def classify_excel_cell(value: Any, *, column_name: str = "") -> tuple[str, int | float | str]:
    """判定写入 Excel 单元格的类型与值：返回 `('n', 数值)` 或 `('s', 字符串)`。

    - 原生短整数 / 浮点数写入数值类型（`'n'`）；
    - 12 位及以上的长整数、带前导零的数字串（如门店码 `0042`）或标识列一律写入字符串（`'s'`），防止科学计数法与精度丢失；
    - 以 `=+-@` 开头的非数值文本自动加前导单引号防止公式注入。
    """
    if value is None:
        return ("s", "")
    if isinstance(value, bool):
        return ("s", "是" if value else "否")
    is_id_col = _is_id_column(column_name)
    if isinstance(value, int):
        if is_id_col or abs(value) >= 10**11:
            return ("s", str(value))
        return ("n", value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return ("s", "")
        return ("n", value)

    text = str(value)
    stripped = text.strip()
    if not stripped:
        return ("s", "")
    # 前导零数字编码（如 0042）保留字符串
    if len(stripped) > 1 and stripped[0] == "0" and _ALL_DIGITS_RE.match(stripped):
        return ("s", stripped)
    # 超长纯数字（订单号、身份证号、手机号）写字符串防科学计数法
    digits_only = stripped.lstrip("-")
    if _ALL_DIGITS_RE.match(digits_only) and (len(digits_only) >= 11 or is_id_col):
        return ("s", stripped)
    if not is_id_col and _PLAIN_NUM_RE.match(stripped):
        int_part = stripped.lstrip("-").split(".", 1)[0]
        if len(int_part) <= 10:
            if "." in stripped:
                fval = float(stripped)
                if math.isfinite(fval):
                    return ("n", fval)
            else:
                return ("n", int(stripped))
    if text.startswith(_FORMULA_CHARS):
        return ("s", "'" + text)
    return ("s", text)


def _clean_report_lines(bundle: Mapping[str, Any]) -> list[dict[str, Any]]:
    """从报告 blocks 或 markdown 提取可读结构块：heading / paragraph / list / table / quote。"""
    blocks = bundle.get("blocks")
    queries_by_alias = {str(q.get("alias")): q for q in (bundle.get("queries") or []) if isinstance(q, dict)}
    parsed: list[dict[str, Any]] = []

    if isinstance(blocks, list) and blocks:
        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "paragraph")
            if btype == "table":
                cols = [str(c) for c in (blk.get("columns") or blk.get("headers") or [])]
                rows = blk.get("rows") or []
                if cols or rows:
                    parsed.append({"type": "table", "columns": cols, "rows": rows})
                continue
            # 拼接句与片段文本
            unit_texts: list[str] = []
            for unit in blk.get("units") or []:
                if not isinstance(unit, dict):
                    continue
                segs = unit.get("segments")
                if isinstance(segs, list) and segs:
                    ut = "".join(str(s.get("text") or "") for s in segs if isinstance(s, dict))
                else:
                    ut = str(unit.get("text") or "")
                if ut.strip():
                    unit_texts.append(ut)
            full_text = "".join(unit_texts).strip() or str(blk.get("text") or "").strip()
            if not full_text:
                continue
            if btype in ("heading", "h1", "h2", "h3"):
                lvl = int(blk.get("level") or (1 if btype == "h1" else 3 if btype == "h3" else 2))
                parsed.append({"type": "heading", "level": min(max(lvl, 1), 3), "text": full_text.lstrip("#").strip()})
            elif btype in ("list", "bullet_list", "ordered_list"):
                items = [ln.lstrip("-*+0123456789.) \t").strip() for ln in full_text.splitlines() if ln.strip()]
                parsed.append({"type": "list", "items": items or [full_text]})
            elif btype == "blockquote":
                parsed.append({"type": "quote", "text": full_text.lstrip("> ").strip()})
            else:
                parsed.append({"type": "paragraph", "text": full_text})
        if parsed:
            return parsed

    raw_md = str(bundle.get("markdown") or "").strip()
    if not raw_md:
        return [{"type": "paragraph", "text": "暂无正文摘要。"}]

    lines = raw_md.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx].strip()
        if not line:
            idx += 1
            continue
        # [[table:Q1 ...]] 展开为查询快照表
        t_match = re.match(r"^\[\[table:(Q\d+)([^\]]*)\]\]$", line)
        if t_match:
            q_alias = t_match.group(1)
            q = queries_by_alias.get(q_alias)
            if q:
                parsed.append(
                    {
                        "type": "table",
                        "columns": list(q.get("columns") or []),
                        "rows": list(q.get("rows") or [])[:50],
                    }
                )
            idx += 1
            continue
        # Markdown 表格
        if "|" in line and idx + 1 < len(lines) and re.match(r"^\|?[\s:-]+\|[\s|:-]*$", lines[idx + 1].strip()):
            headers = [c.strip() for c in line.strip("|").split("|")]
            idx += 2
            t_rows: list[list[str]] = []
            while idx < len(lines) and "|" in lines[idx]:
                t_rows.append([c.strip() for c in lines[idx].strip().strip("|").split("|")])
                idx += 1
            parsed.append({"type": "table", "columns": headers, "rows": t_rows})
            continue
        if line.startswith("### "):
            parsed.append({"type": "heading", "level": 3, "text": _strip_cite_tags(line[4:].strip())})
            idx += 1
            continue
        if line.startswith("## "):
            parsed.append({"type": "heading", "level": 2, "text": _strip_cite_tags(line[3:].strip())})
            idx += 1
            continue
        if line.startswith("# "):
            parsed.append({"type": "heading", "level": 1, "text": _strip_cite_tags(line[2:].strip())})
            idx += 1
            continue
        if re.match(r"^([-*+]|\d+[.)])\s+", line):
            items: list[str] = []
            while idx < len(lines) and re.match(r"^([-*+]|\d+[.)])\s+", lines[idx].strip()):
                cleaned = re.sub(r"^([-*+]|\d+[.)])\s+", "", lines[idx].strip())
                items.append(_strip_cite_tags(cleaned))
                idx += 1
            parsed.append({"type": "list", "items": items})
            continue
        if line.startswith(">"):
            parsed.append({"type": "quote", "text": _strip_cite_tags(line.lstrip("> ").strip())})
            idx += 1
            continue
        parsed.append({"type": "paragraph", "text": _strip_cite_tags(line)})
        idx += 1
    return parsed


def _strip_cite_tags(text: str) -> str:
    return _CITE_TAG_RE.sub(r"[\1]", text)


def _plain_inline(text: str) -> str:
    s = _MD_BOLD_RE.sub(r"\1", text)
    s = _MD_CODE_RE.sub(r"\1", s)
    return _strip_cite_tags(s)


def _safe_sheet_title(raw: str, used: set[str]) -> str:
    clean = _INVALID_SHEET_CHARS.sub("_", str(raw or "Sheet")).strip(" '")[:31] or "Sheet"
    candidate = clean
    seq = 2
    while candidate.lower() in used:
        suffix = f"_{seq}"
        candidate = f"{clean[: 31 - len(suffix)]}{suffix}"
        seq += 1
    used.add(candidate.lower())
    return candidate


def _build_sheets_data(bundle: Mapping[str, Any]) -> list[tuple[str, list[list[tuple[str, int | float | str]]], bool]]:
    """构造统一的多工作表二维网格：[(sheet_title, rows_of_typed_cells, has_header_row)]。"""
    used_names: set[str] = set()
    sheets: list[tuple[str, list[list[tuple[str, int | float | str]]], bool]] = []

    title = str(bundle.get("title") or "分析报告")
    tier_label = str(bundle.get("tier_label") or "探索试算")
    seal_label = "已封存且复验通过" if bundle.get("seal_ok") else ("已封存" if bundle.get("sealed") else "未封存")
    manifest_hash = str(bundle.get("manifest_hash") or "—")
    run_id = str(bundle.get("run_id") or "")
    exported_at = str(bundle.get("exported_at") or "")

    # Sheet 1: 报告与指标摘要
    s1_rows: list[list[tuple[str, int | float | str]]] = [
        [("s", f"【AgentLab 企业报告】{title}"), ("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", "")],
        [
            ("s", "出具档位"),
            ("s", tier_label),
            ("s", "封存状态"),
            ("s", seal_label),
            ("s", "运行编号"),
            ("s", f"#{run_id[:8]}" if run_id else "—"),
        ],
        [
            ("s", "清单哈希"),
            ("s", manifest_hash[:24] if manifest_hash != "—" else "—"),
            ("s", "导出时间"),
            ("s", exported_at),
            ("s", ""),
            ("s", ""),
        ],
        [("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", "")],
        [("s", "一、核心指标摘要"), ("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", "")],
        [
            ("s", "指标名称"),
            ("s", "指标标识"),
            ("s", "指标数值"),
            ("s", "单位"),
            ("s", "口径与版本"),
            ("s", "复算与封存"),
        ],
    ]
    metrics = list(bundle.get("metrics") or [])
    if metrics:
        for m in metrics:
            if not isinstance(m, dict):
                continue
            val_cell = classify_excel_cell(m.get("value"), column_name=str(m.get("key") or "value"))
            caliber = str(m.get("caliber") or "标准口径")
            ver = str(m.get("version") or "")
            caliber_text = f"{caliber}（{ver}）" if ver else caliber
            status_parts: list[str] = []
            if m.get("recompute_ok") is True:
                status_parts.append("复算一致")
            if m.get("sealed") is True:
                status_parts.append("已封存")
            s1_rows.append(
                [
                    ("s", str(m.get("name") or m.get("key") or "")),
                    ("s", str(m.get("key") or "")),
                    val_cell,
                    ("s", str(m.get("unit") or "")),
                    ("s", caliber_text),
                    ("s", " / ".join(status_parts) or "已记录"),
                ]
            )
    else:
        s1_rows.append([("s", "本次运行未单独声明口径卡指标，详见正文结论与查询快照。"), ("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", "")])

    s1_rows.append([("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", "")])
    s1_rows.append([("s", "二、核心结论与报告正文"), ("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", "")])

    for blk in _clean_report_lines(bundle):
        btype = blk["type"]
        if btype == "heading":
            s1_rows.append([("s", f"【{blk['text']}】"), ("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", "")])
        elif btype == "list":
            for item in blk["items"]:
                s1_rows.append([("s", f"• {_plain_inline(item)}"), ("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", "")])
        elif btype == "quote":
            s1_rows.append([("s", f"引用：{_plain_inline(blk['text'])}"), ("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", "")])
        elif btype == "table":
            cols = blk.get("columns") or []
            if cols:
                s1_rows.append([("s", str(c)) for c in cols])
            for r in blk.get("rows") or []:
                if isinstance(r, Sequence) and not isinstance(r, (str, bytes)):
                    s1_rows.append(
                        [
                            classify_excel_cell(cell, column_name=str(cols[i]) if i < len(cols) else "")
                            for i, cell in enumerate(r)
                        ]
                    )
        else:
            s1_rows.append([("s", _plain_inline(blk["text"])), ("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", "")])

    sheets.append((_safe_sheet_title("报告与指标摘要", used_names), s1_rows, False))

    # Sheet 2..N: 查询快照 Q1..Qn
    for idx, q in enumerate(bundle.get("queries") or [], start=1):
        if not isinstance(q, dict):
            continue
        alias = str(q.get("alias") or f"Q{idx}")
        cols = [str(c) for c in (q.get("columns") or [])]
        q_rows: list[list[tuple[str, int | float | str]]] = []
        if cols:
            q_rows.append([("s", c) for c in cols])
        for row in q.get("rows") or []:
            if not isinstance(row, Sequence) or isinstance(row, (str, bytes)):
                continue
            q_rows.append(
                [
                    classify_excel_cell(cell, column_name=cols[c_idx] if c_idx < len(cols) else "")
                    for c_idx, cell in enumerate(row)
                ]
            )
        if not q_rows:
            q_rows.append([("s", "空结果集")])
        sheets.append((_safe_sheet_title(f"查询快照 {alias}", used_names), q_rows, True))

    # 末页: 数据血缘与封存哈希
    lin_rows: list[list[tuple[str, int | float | str]]] = [
        [("s", "核验项"), ("s", "记录值"), ("s", "说明"), ("s", ""), ("s", ""), ("s", "")],
        [("s", "运行编号"), ("s", run_id), ("s", "平台全局唯一运行标识"), ("s", ""), ("s", ""), ("s", "")],
        [("s", "工作流名称"), ("s", title), ("s", str(bundle.get("run_class") or "")), ("s", ""), ("s", ""), ("s", "")],
        [("s", "封存核验结论"), ("s", seal_label), ("s", tier_label), ("s", ""), ("s", ""), ("s", "")],
        [
            ("s", "清单序号"),
            classify_excel_cell(bundle.get("manifest_seq"), column_name="seq"),
            ("s", "封存覆盖的最终事件序号"),
            ("s", ""),
            ("s", ""),
            ("s", ""),
        ],
        [("s", "清单哈希"), ("s", manifest_hash), ("s", "SHA-256 完整性封存指纹"), ("s", ""), ("s", ""), ("s", "")],
        [
            ("s", "报告文档哈希"),
            ("s", str(bundle.get("doc_artifact") or "—")),
            ("s", f"报告节点：{bundle.get('report_node') or '—'}"),
            ("s", ""),
            ("s", ""),
            ("s", ""),
        ],
        [("s", "导出时间"), ("s", exported_at), ("s", "UTC 标准时间"), ("s", ""), ("s", ""), ("s", "")],
        [("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", ""), ("s", "")],
        [
            ("s", "血缘编号"),
            ("s", "证据种类"),
            ("s", "数据源或节点"),
            ("s", "工件 SHA-256"),
            ("s", "已脱敏遮罩列"),
            ("s", "可溯源 SQL 或表达式"),
        ],
    ]
    for item in bundle.get("lineage") or []:
        if not isinstance(item, dict):
            continue
        lin_rows.append(
            [
                ("s", str(item.get("alias") or "")),
                ("s", str(item.get("kind") or "")),
                ("s", str(item.get("source") or "")),
                ("s", str(item.get("artifact") or "")),
                ("s", "、".join(str(m) for m in (item.get("masked") or [])) or "无"),
                ("s", str(item.get("sql") or item.get("expression") or "")),
            ]
        )
    sheets.append((_safe_sheet_title("数据血缘与封存哈希", used_names), lin_rows, True))
    return sheets


def _col_letter_stdlib(col_idx_1based: int) -> str:
    res = ""
    n = col_idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        res = chr(65 + rem) + res
    return res


def render_xlsx_stdlib(bundle: Mapping[str, Any]) -> bytes:
    """零第三方依赖的纯标准库 OOXML `.xlsx` 生成器（当未安装 `openpyxl` 时自动兜底）。"""
    sheets = _build_sheets_data(bundle)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        override_parts = "".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            f'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
            f"{override_parts}</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="xl/workbook.xml"/></Relationships>',
        )
        sheet_entries = "".join(
            f'<sheet name="{_xml_esc(name)}" sheetId="{i}" r:id="rId{i}"/>'
            for i, (name, _, _) in enumerate(sheets, start=1)
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f"<sheets>{sheet_entries}</sheets></workbook>",
        )
        wb_rels = "".join(
            f'<Relationship Id="rId{i}" '
            f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        wb_rels += (
            f'<Relationship Id="rId{len(sheets) + 1}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
            'Target="styles.xml"/>'
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{wb_rels}</Relationships>',
        )
        zf.writestr(
            "xl/styles.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<fonts count="2">'
            '<font><sz val="11"/><name val="Calibri"/></font>'
            '<font><b/><sz val="11"/><name val="Calibri"/></font>'
            "</fonts>"
            '<fills count="2"><fill><patternFill patternType="none"/></fill>'
            '<fill><patternFill patternType="gray125"/></fill></fills>'
            '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
            '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
            '<cellXfs count="2">'
            '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
            '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
            "</cellXfs>"
            '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
            "</styleSheet>",
        )
        for s_idx, (_, grid, bold_first) in enumerate(sheets, start=1):
            col_widths: dict[int, int] = {}
            row_xml_parts: list[str] = []
            for r_idx, row in enumerate(grid, start=1):
                c_parts: list[str] = []
                style_attr = ' s="1"' if (bold_first and r_idx == 1) or (s_idx == 1 and r_idx in (1, 5, 6, 10)) else ""
                for c_idx, (ctype, cval) in enumerate(row, start=1):
                    ref = f"{_col_letter_stdlib(c_idx)}{r_idx}"
                    disp_w = min(max(_visual_width(str(cval)) + 4, 10), 60)
                    col_widths[c_idx] = max(col_widths.get(c_idx, 10), disp_w)
                    if ctype == "n" and isinstance(cval, (int, float)):
                        c_parts.append(f'<c r="{ref}"{style_attr} t="n"><v>{cval}</v></c>')
                    else:
                        esc = _xml_esc(cval)
                        c_parts.append(
                            f'<c r="{ref}"{style_attr} t="inlineStr"><is><t xml:space="preserve">{esc}</t></is></c>'
                        )
                row_xml_parts.append(f'<row r="{r_idx}">{"".join(c_parts)}</row>')
            cols_xml = ""
            if col_widths:
                cols_xml = "<cols>" + "".join(
                    f'<col min="{c}" max="{c}" width="{w}" customWidth="1"/>' for c, w in sorted(col_widths.items())
                ) + "</cols>"
            zf.writestr(
                f"xl/worksheets/sheet{s_idx}.xml",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"{cols_xml}<sheetData>{''.join(row_xml_parts)}</sheetData></worksheet>",
            )
    return buf.getvalue()


def render_xlsx(bundle: Mapping[str, Any], *, prefer_openpyxl: bool = True) -> bytes:
    """生成企业级多工作表 `.xlsx` 交付物。"""
    if openpyxl is None or not prefer_openpyxl:
        return render_xlsx_stdlib(bundle)

    sheets = _build_sheets_data(bundle)
    wb = openpyxl.Workbook()
    # 移除默认空白表
    wb.remove(wb.active)

    title_font = Font(name="PingFang SC", size=14, bold=True, color="FFFFFF")
    title_fill = PatternFill(fill_type="solid", fgColor="1E293B")
    sec_font = Font(name="PingFang SC", size=11, bold=True, color="0F172A")
    sec_fill = PatternFill(fill_type="solid", fgColor="E2E8F0")
    head_font = Font(name="PingFang SC", size=10, bold=True, color="1E293B")
    head_fill = PatternFill(fill_type="solid", fgColor="F1F5F9")
    body_font = Font(name="PingFang SC", size=10, color="1E293B")
    thin_side = Side(border_style="thin", color="CBD5E1")
    grid_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    for s_idx, (sheet_name, grid, is_table_sheet) in enumerate(sheets):
        ws = wb.create_sheet(title=sheet_name)
        col_widths: dict[int, int] = {}
        for r_idx, row in enumerate(grid, start=1):
            for c_idx, (ctype, cval) in enumerate(row, start=1):
                cell = ws.cell(row=r_idx, column=c_idx)
                if ctype == "n" and isinstance(cval, (int, float)):
                    cell.value = cval
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                else:
                    text_val = str(cval)
                    cell.value = text_val
                    cell.data_type = "s"
                    cell.number_format = "@"
                    cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=len(text_val) > 48)
                cell.font = body_font
                cell.border = grid_border

                if s_idx == 0 and r_idx == 1:
                    cell.font = title_font
                    cell.fill = title_fill
                elif s_idx == 0 and c_idx == 1 and str(cval).startswith(("一、", "二、")):
                    cell.font = sec_font
                    cell.fill = sec_fill
                elif (is_table_sheet and r_idx == 1) or (s_idx == 0 and r_idx == 6):
                    cell.font = head_font
                    cell.fill = head_fill

                w = min(max(_visual_width(str(cval)) + 4, 10), 62)
                col_widths[c_idx] = max(col_widths.get(c_idx, 10), w)

        if s_idx == 0 and len(grid) >= 1:
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=6)
            ws.row_dimensions[1].height = 28
        elif is_table_sheet and grid:
            ws.freeze_panes = "A2"

        for c_idx, width in col_widths.items():
            ws.column_dimensions[get_column_letter(c_idx)].width = float(width)

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# --------------------------------------------------------------------------
# 纯标准库 WordprocessingML（.docx）生成器
# --------------------------------------------------------------------------


def _w_runs_from_inline(text: str) -> str:
    """支持 `**加粗**` 与 `` `行内代码` `` 的 WordprocessingML `<w:r>` 序列。"""
    cleaned = _strip_cite_tags(text)
    tokens = re.split(r"(\*\*[^*]+\*\*|`[^`]+`)", cleaned)
    parts: list[str] = []
    for tok in tokens:
        if not tok:
            continue
        if tok.startswith("**") and tok.endswith("**") and len(tok) > 4:
            inner = _xml_esc(tok[2:-2])
            parts.append(f'<w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">{inner}</w:t></w:r>')
        elif tok.startswith("`") and tok.endswith("`") and len(tok) > 2:
            inner = _xml_esc(tok[1:-1])
            parts.append(
                '<w:r><w:rPr><w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/>'
                '<w:color w:val="0F172A"/><w:shd w:val="clear" w:color="auto" w:fill="F1F5F9"/></w:rPr>'
                f'<w:t xml:space="preserve">{inner}</w:t></w:r>'
            )
        else:
            parts.append(f'<w:r><w:t xml:space="preserve">{_xml_esc(tok)}</w:t></w:r>')
    return "".join(parts) or '<w:r><w:t xml:space="preserve"></w:t></w:r>'


def _w_para(runs_xml: str, *, style: str | None = None, shading: str | None = None, spacing_after: int = 120) -> str:
    ppr_items: list[str] = [f'<w:spacing w:after="{spacing_after}"/>']
    if style:
        ppr_items.insert(0, f'<w:pStyle w:val="{style}"/>')
    if shading:
        ppr_items.append(
            f'<w:pBdr><w:left w:val="single" w:sz="18" w:space="8" w:color="2563EB"/></w:pBdr>'
            f'<w:shd w:val="clear" w:color="auto" w:fill="{shading}"/>'
        )
    ppr = f"<w:pPr>{''.join(ppr_items)}</w:pPr>"
    return f"<w:p>{ppr}{runs_xml}</w:p>"


def _w_table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    tbl_pr = (
        "<w:tblPr>"
        '<w:tblW w:w="5000" w:type="pct"/>'
        "<w:tblBorders>"
        '<w:top w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
        '<w:left w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
        '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
        '<w:right w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
        '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="E2E8F0"/>'
        '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="E2E8F0"/>'
        "</w:tblBorders>"
        "</w:tblPr>"
    )
    tr_list: list[str] = []
    if headers:
        h_cells = "".join(
            "<w:tc>"
            '<w:tcPr><w:shd w:val="clear" w:color="auto" w:fill="F1F5F9"/></w:tcPr>'
            f'<w:p><w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">{_xml_esc(h)}</w:t></w:r></w:p>'
            "</w:tc>"
            for h in headers
        )
        tr_list.append(f"<w:tr><w:trPr><w:tblHeader/></w:trPr>{h_cells}</w:tr>")
    col_cnt = max(len(headers), max((len(r) for r in rows), default=1))
    for r in rows:
        padded = list(r) + [""] * max(0, col_cnt - len(r))
        cells = "".join(
            f'<w:tc><w:p><w:r><w:t xml:space="preserve">{_xml_esc(c)}</w:t></w:r></w:p></w:tc>'
            for c in padded[:col_cnt]
        )
        tr_list.append(f"<w:tr>{cells}</w:tr>")
    return f"<w:tbl>{tbl_pr}{''.join(tr_list)}</w:tbl>"


def render_docx(bundle: Mapping[str, Any]) -> bytes:
    """使用纯标准库 `zipfile` + WordprocessingML 生成可直接编辑的 `.docx` 正式报告。"""
    title = str(bundle.get("title") or "分析报告")
    tier_label = str(bundle.get("tier_label") or "探索试算")
    seal_label = "已封存且复验通过" if bundle.get("seal_ok") else ("已封存" if bundle.get("sealed") else "未封存")
    manifest_hash = str(bundle.get("manifest_hash") or "—")
    run_id = str(bundle.get("run_id") or "")
    exported_at = str(bundle.get("exported_at") or "")

    body_parts: list[str] = [
        _w_para(f'<w:r><w:rPr><w:b/></w:rPr><w:t>{_xml_esc(title)}</w:t></w:r>', style="Title", spacing_after=160),
        _w_para(
            f'<w:r><w:rPr><w:b/><w:color w:val="1E3A8A"/></w:rPr>'
            f'<w:t xml:space="preserve">【出具印章】{tier_label} ｜ 封存状态：{seal_label} ｜ 运行：#{_xml_esc(run_id[:8])} ｜ 指纹：{_xml_esc(manifest_hash[:16])}</w:t></w:r>',
            shading="EFF6FF",
            spacing_after=200,
        ),
    ]

    metrics = [m for m in (bundle.get("metrics") or []) if isinstance(m, dict)]
    if metrics:
        body_parts.append(_w_para('<w:r><w:rPr><w:b/></w:rPr><w:t>核心指标摘要</w:t></w:r>', style="Heading1"))
        m_rows = [
            [
                str(m.get("name") or m.get("key") or ""),
                str(m.get("rendered") or m.get("value") or ""),
                str(m.get("unit") or ""),
                f"{m.get('caliber') or '标准口径'}" + (f"（{m['version']}）" if m.get("version") else ""),
                "已封存" if m.get("sealed") else "未封存",
            ]
            for m in metrics
        ]
        body_parts.append(_w_table(["指标名称", "数值", "单位", "口径与版本", "状态"], m_rows))
        body_parts.append(_w_para('<w:r><w:t></w:t></w:r>', spacing_after=80))

    for blk in _clean_report_lines(bundle):
        btype = blk["type"]
        if btype == "heading":
            lvl = min(max(int(blk.get("level") or 2), 1), 3)
            body_parts.append(_w_para(_w_runs_from_inline(blk["text"]), style=f"Heading{lvl}", spacing_after=120))
        elif btype == "list":
            for item in blk["items"]:
                body_parts.append(_w_para(_w_runs_from_inline(f"• {item}"), spacing_after=80))
        elif btype == "quote":
            body_parts.append(_w_para(_w_runs_from_inline(blk["text"]), shading="F8FAFC", spacing_after=120))
        elif btype == "table":
            body_parts.append(_w_table(blk.get("columns") or [], blk.get("rows") or []))
            body_parts.append(_w_para('<w:r><w:t></w:t></w:r>', spacing_after=80))
        else:
            body_parts.append(_w_para(_w_runs_from_inline(blk["text"]), spacing_after=120))

    queries = [q for q in (bundle.get("queries") or []) if isinstance(q, dict) and q.get("rows")]
    if queries:
        body_parts.append(_w_para('<w:r><w:rPr><w:b/></w:rPr><w:t>查询快照摘录（已应用脱敏规则）</w:t></w:r>', style="Heading1"))
        for q in queries[:6]:
            q_title = f"快照 {q.get('alias') or ''}（数据源：{q.get('source') or '默认'}）"
            body_parts.append(_w_para(f'<w:r><w:rPr><w:b/></w:rPr><w:t>{_xml_esc(q_title)}</w:t></w:r>', style="Heading2"))
            body_parts.append(_w_table(q.get("columns") or [], list(q.get("rows") or [])[:30]))

    body_parts.append(_w_para('<w:r><w:rPr><w:b/></w:rPr><w:t>数据血缘与封存核验指纹</w:t></w:r>', style="Heading1"))
    body_parts.append(
        _w_para(
            _w_runs_from_inline(
                f"运行编号：{run_id} ｜ 清单哈希：{manifest_hash} ｜ 报告文档工件：{bundle.get('doc_artifact') or '—'} ｜ 导出时间：{exported_at}"
            ),
            shading="F8FAFC",
            spacing_after=120,
        )
    )
    body_parts.append(
        "<w:sectPr>"
        '<w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="720" w:footer="720" w:gutter="0"/>'
        "</w:sectPr>"
    )

    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{''.join(body_parts)}</w:body></w:document>"
    )

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:docDefaults><w:rPrDefault><w:rPr>"
        '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="PingFang SC"/>'
        '<w:sz w:val="21"/><w:szCs w:val="21"/><w:color w:val="1E293B"/>'
        "</w:rPr></w:rPrDefault></w:docDefaults>"
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'
        '<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/>'
        '<w:pPr><w:spacing w:before="120" w:after="200"/></w:pPr>'
        '<w:rPr><w:b/><w:sz w:val="36"/><w:color w:val="0F172A"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/>'
        '<w:pPr><w:spacing w:before="240" w:after="120"/></w:pPr>'
        '<w:rPr><w:b/><w:sz w:val="28"/><w:color w:val="0F172A"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/>'
        '<w:pPr><w:spacing w:before="180" w:after="80"/></w:pPr>'
        '<w:rPr><w:b/><w:sz w:val="24"/><w:color w:val="1E293B"/></w:rPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="Heading3"><w:name w:val="heading 3"/>'
        '<w:pPr><w:spacing w:before="140" w:after="60"/></w:pPr>'
        '<w:rPr><w:b/><w:sz w:val="22"/><w:color w:val="334155"/></w:rPr></w:style>'
        "</w:styles>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Override PartName="/word/styles.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
            '<Override PartName="/docProps/core.xml" '
            'ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/>'
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" '
            'Target="docProps/core.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "word/_rels/document.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
            'Target="styles.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "docProps/core.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<dc:title>{_xml_esc(title)}</dc:title>"
            "<dc:creator>AgentLab</dc:creator>"
            "</cp:coreProperties>",
        )
        zf.writestr("word/styles.xml", styles_xml)
        zf.writestr("word/document.xml", document_xml)
    return buf.getvalue()


# --------------------------------------------------------------------------
# 高管手机转发矢量摘要长图卡（.svg）
# --------------------------------------------------------------------------


def _wrap_svg_lines(text: str, max_visual_chars: int = 56) -> list[str]:
    out: list[str] = []
    cur: list[str] = []
    cur_w = 0
    for ch in text:
        if ch == "\n":
            out.append("".join(cur))
            cur, cur_w = [], 0
            continue
        w = 2 if ord(ch) > 127 else 1
        if cur_w + w > max_visual_chars and cur:
            out.append("".join(cur))
            cur, cur_w = [ch], w
        else:
            cur.append(ch)
            cur_w += w
    if cur:
        out.append("".join(cur))
    return out or [""]


def render_svg(bundle: Mapping[str, Any]) -> str:
    """生成高管移动端群聊转发专用的矢量「核心结论与指标摘要长图卡片（.svg）」。"""
    width = 750
    title = str(bundle.get("title") or "分析报告摘要")
    tier_label = str(bundle.get("tier_label") or "探索试算")
    seal_ok = bool(bundle.get("seal_ok"))
    sealed = bool(bundle.get("sealed"))
    seal_badge = "已封存核验" if seal_ok else ("已封存" if sealed else "未封存")
    badge_bg = "#059669" if seal_ok else ("#D97706" if sealed else "#475569")
    manifest_hash = str(bundle.get("manifest_hash") or "—")
    run_id = str(bundle.get("run_id") or "")
    exported_at = str(bundle.get("exported_at") or "")

    title_lines = _wrap_svg_lines(title, max_visual_chars=34)[:2]
    header_h = 156 + (len(title_lines) - 1) * 34

    metrics = [m for m in (bundle.get("metrics") or []) if isinstance(m, dict)][:6]
    # 提取核心结论要点
    bullet_lines: list[str] = []
    for blk in _clean_report_lines(bundle):
        if blk["type"] == "list":
            for it in blk["items"]:
                bullet_lines.append(_plain_inline(it))
        elif blk["type"] in ("paragraph", "quote"):
            txt = _plain_inline(blk["text"]).strip()
            if txt:
                bullet_lines.append(txt)
        if len(bullet_lines) >= 6:
            break
    if not bullet_lines:
        bullet_lines = ["报告已完成结构化证据核验，详见附件完整工作簿或可验证报告。"]

    y = header_h + 28
    svg_nodes: list[str] = []

    # KPI 指标双列卡片区
    if metrics:
        svg_nodes.append(
            f'<text x="40" y="{y + 18}" font-size="18" font-weight="700" fill="#0F172A">核心指标概览</text>'
        )
        y += 34
        card_w = 325
        card_h = 104
        for idx, m in enumerate(metrics):
            col = idx % 2
            row = idx // 2
            cx = 40 + col * (card_w + 20)
            cy = y + row * (card_h + 16)
            m_name = _wrap_svg_lines(str(m.get("name") or m.get("key") or ""), 24)[0]
            m_val = str(m.get("rendered") or m.get("value") or "—")
            m_unit = str(m.get("unit") or "")
            m_cal = _wrap_svg_lines(str(m.get("caliber") or "标准口径"), 26)[0]
            svg_nodes.append(
                f'<rect x="{cx}" y="{cy}" width="{card_w}" height="{card_h}" rx="12" fill="#F8FAFC" stroke="#E2E8F0" stroke-width="1.5"/>'
                f'<text x="{cx + 18}" y="{cy + 30}" font-size="14" font-weight="600" fill="#475569">{_xml_esc(m_name)}</text>'
                f'<text x="{cx + 18}" y="{cy + 66}" font-size="26" font-weight="700" fill="#0F172A">{_xml_esc(m_val)}'
                f'<tspan font-size="14" font-weight="500" fill="#64748B"> {_xml_esc(m_unit)}</tspan></text>'
                f'<text x="{cx + 18}" y="{cy + 90}" font-size="12" fill="#64748B">{_xml_esc(m_cal)}</text>'
            )
        rows_cnt = (len(metrics) + 1) // 2
        y += rows_cnt * (card_h + 16) + 18

    # 核心结论卡片区
    svg_nodes.append(
        f'<text x="40" y="{y + 18}" font-size="18" font-weight="700" fill="#0F172A">核心结论摘要</text>'
    )
    y += 36
    wrapped_bullets: list[list[str]] = [_wrap_svg_lines(b, max_visual_chars=54)[:3] for b in bullet_lines[:6]]
    box_inner_h = sum(len(lines) * 26 + 12 for lines in wrapped_bullets) + 20
    svg_nodes.append(
        f'<rect x="40" y="{y}" width="670" height="{box_inner_h}" rx="12" fill="#FFFFFF" stroke="#E2E8F0" stroke-width="1.5"/>'
    )
    by = y + 30
    for lines in wrapped_bullets:
        svg_nodes.append(f'<circle cx="62" cy="{by - 5}" r="4" fill="#2563EB"/>')
        for l_idx, ln in enumerate(lines):
            svg_nodes.append(
                f'<text x="78" y="{by}" font-size="15" fill="#1E293B">{_xml_esc(ln)}</text>'
            )
            by += 26
        by += 12
    y += box_inner_h + 28

    # 底部封存血缘栏
    footer_h = 88
    total_h = y + footer_h
    hash_short = manifest_hash[:20] if manifest_hash != "—" else "未封存"

    title_svg = "".join(
        f'<text x="40" y="{94 + i * 34}" font-size="26" font-weight="700" fill="#FFFFFF">{_xml_esc(t)}</text>'
        for i, t in enumerate(title_lines)
    )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{total_h}" viewBox="0 0 {width} {total_h}" '
        'font-family="-apple-system, BlinkMacSystemFont, \'PingFang SC\', \'Microsoft YaHei\', sans-serif">\n'
        "  <defs>\n"
        '    <linearGradient id="hdrGrad" x1="0%" y1="0%" x2="100%" y2="100%">\n'
        '      <stop offset="0%" stop-color="#0F172A"/>\n'
        '      <stop offset="100%" stop-color="#1E3A8A"/>\n'
        "    </linearGradient>\n"
        "  </defs>\n"
        f'  <rect width="{width}" height="{total_h}" fill="#F1F5F9"/>\n'
        f'  <rect x="16" y="16" width="{width - 32}" height="{total_h - 32}" rx="20" fill="#FFFFFF"/>\n'
        f'  <path d="M16 36 Q16 16 36 16 L{width - 36} 16 Q{width - 16} 16 {width - 16} 36 L{width - 16} {header_h} L16 {header_h} Z" fill="url(#hdrGrad)"/>\n'
        '  <text x="40" y="50" font-size="13" font-weight="600" fill="#93C5FD" letter-spacing="1">AGENTLAB 治理级数据摘要卡</text>\n'
        f'  <rect x="572" y="32" width="138" height="28" rx="14" fill="{badge_bg}"/>\n'
        f'  <text x="641" y="51" font-size="12" font-weight="600" fill="#FFFFFF" text-anchor="middle">{_xml_esc(tier_label)} · {_xml_esc(seal_badge)}</text>\n'
        f"  {title_svg}\n"
        f'  <text x="40" y="{header_h - 18}" font-size="12" fill="#CBD5E1">运行 #{_xml_esc(run_id[:8])} ｜ 导出时间 {_xml_esc(exported_at)}</text>\n'
        f"  {''.join(svg_nodes)}\n"
        f'  <line x1="40" y1="{y}" x2="710" y2="{y}" stroke="#E2E8F0" stroke-width="1"/>\n'
        f'  <text x="40" y="{y + 30}" font-size="12" fill="#64748B">封存清单指纹：{_xml_esc(hash_short)} ｜ 查询快照：{len(bundle.get("queries") or [])} 份</text>\n'
        f'  <text x="40" y="{y + 54}" font-size="12" fill="#94A3B8">本摘要卡敏感列已按数据源遮罩策略自动脱敏，真伪核验以平台封存哈希为准。</text>\n'
        "</svg>\n"
    )
