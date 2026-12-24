"""快速直查（Fast Direct Ask）零延迟数字证据封装。

设计原则：
- 零额外模型调用（0 LLM calls，纯 Python 内存处理 < 5ms），不退回深度模式 25–30s 的二次报告重写；
- 对 Agent 单轮直出文本中的显式标记（`[[v:Q1.r0.col]]`、`[[table:Q1 ...]]`、`[[see:Q1]]`）做容错归一与遮罩守卫，
  杜绝漏写 `.r0.`、列名大小写差异或未解析占位符 `⟦?...⟧` 暴露给用户；
- 对 Agent 未包裹标记但可唯一无歧义回指到未遮罩查询单元格的裸数字（含 Markdown 表格与正文），确定性升级为
  `[[v:Qn.rR.col]]` 引用标记，交由 `compose_doc` 统一生成内容哈希封存的 `report_doc` 工件。
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
import re
from typing import Any

from app.core.artifact_store import load as load_artifact
from app.engine.evidence import (
    MARKER_MAX,
    MARKER_RE,
    TABLE_MAX_COLS,
    _INLINE_SEE,
    _SYNTAX_BLANK,
    _UNIT_VALUE,
    _structural_number,
    parse_markers,
    placeholder,
    resolve_marker,
    resolve_support,
)
from app.engine.expressions import cell_value, column_kind
from app.engine.issuance import _close, _tolerance, extract_numbers

MASKED_WORD = "已遮罩"

_CELL_REF_RE = re.compile(
    r"^(?P<alias>Q\d+)\.(?:r(?P<row>\d+)|(?P<bare_row>\d+))\.(?P<col>.+)$",
    re.I,
)
_CELL_NOROW_RE = re.compile(r"^(?P<alias>Q\d+)\.(?P<col>[^.]+)$", re.I)
_UNSAFE_COL_RE = re.compile(r"[\[\]|\n\r]")
_FENCE_LINE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"`+[^`\n]*`+")
_MD_LINK_URL_RE = re.compile(r"\]\([^\)\n]*\)")
_TABLE_SEP_LINE_RE = re.compile(r"^\s*\|[\s:\-|]+\|\s*$")
_ZERO_ROW_COUNT_RE = re.compile(r"^\s*(?:行|条记录|条数据)")
_NUMERIC_CODE_TEXT_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_LEADING_ZERO_INT_RE = re.compile(r"^[+-]?0\d+$")
_ID_LIKE_COL_SUFFIXES = ("_id", "_code", "_no", "_key", "_type", "_group", "id", "code", "type", "group")
_TEMPORAL_AXIS_COL_RE = re.compile(
    r"^(?:(?:stat|biz|event|report|data|log|dim|the)_)?(?:"
    r"date|dt|ymd|year|yr|quarter|qtr|month|mon|week|wk|iso_week|"
    r"day|dom|dayofweek|day_of_week|dow|weekday|week_day|"
    r"hour|hr|hourofday|hour_of_day|hod|minute|time_slot"
    r")$|^(?:rn|row_num|row_no|rownum|seq|idx)$",
    re.I,
)
_SINGLE_BACKTICK_IDENT_RE = re.compile(r"(?<![`\\])`([A-Za-z_][A-Za-z0-9_]*)`(?!`)")
_HYPHEN_IDENT_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)+")
_SQL_STRING_LITERAL_RE = re.compile(r"'([^'\n]{2,64})'")
_CN_MONTH_DAY_RE = re.compile(r"(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[日号]?")
_FORMULA_MUL_DIV_PREFIX_RE = re.compile(r"[×*÷/]\s*$")


@dataclass(frozen=True)
class _CellCandidate:
    alias: str
    query_order: int
    row: int
    col: str
    col_idx: int
    dec_value: Decimal
    row_keys: tuple[str, ...]
    raw_text: str = ""
    is_text_code: bool = False
    already_pct: bool = False
    is_temporal_axis: bool = False


@dataclass
class _QueryInfo:
    alias: str
    artifact: str
    columns: list[str]
    col_by_lower: dict[str, str]
    rows: list[list[Any]]
    kinds: list[str | None]
    masked_lower: set[str]
    percent_cols: frozenset[str] = frozenset()
    truncated: bool = False
    sql: str = ""


def _to_decimal(val: Any) -> Decimal | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, Decimal):
        return val if val.is_finite() else None
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, float):
        if val != val or val in (float("inf"), float("-inf")):
            return None
        return Decimal(str(val))
    if isinstance(val, str):
        s = val.strip()
        if not s or s == MASKED_WORD:
            return None
        try:
            d = Decimal(s)
            return d if d.is_finite() else None
        except InvalidOperation:
            return None
    return None


def _load_query_infos(
    catalog: dict[str, Any],
    masked_columns: dict[str, Any] | None = None,
    loader: Any = None,
) -> dict[str, _QueryInfo]:
    read = loader or load_artifact
    infos: dict[str, _QueryInfo] = {}
    for alias, entry in catalog.items():
        if not isinstance(entry, dict) or entry.get("kind") != "query":
            continue
        artifact = str(entry.get("artifact") or "")
        if not artifact:
            continue
        try:
            snap = read(artifact)
        except Exception:  # noqa: BLE001
            snap = None
        if not isinstance(snap, dict):
            continue
        cols = [str(c) for c in (snap.get("columns") or [])]
        raw_rows = snap.get("rows") or []
        rows: list[list[Any]] = []
        if isinstance(raw_rows, list) and (not raw_rows or isinstance(raw_rows[0], list)):
            rows = raw_rows
        else:
            for r in raw_rows:
                if isinstance(r, list):
                    rows.append(r)
                elif isinstance(r, tuple):
                    rows.append(list(r))
                elif isinstance(r, dict):
                    rows.append([r.get(c) for c in cols])
        sample_snap = snap if len(rows) <= 500 else {**snap, "rows": rows[:250] + rows[-250:]}
        kinds = [column_kind(sample_snap, c) for c in cols]
        masked_set: set[str] = set()
        for mc in (*(snap.get("mask_columns") or []), *(snap.get("masked_at_query") or [])):
            if mc:
                masked_set.add(str(mc).lower())
        if masked_columns and artifact in masked_columns:
            extra = masked_columns[artifact]
            for mc in (extra.keys() if isinstance(extra, dict) else extra):
                if mc:
                    masked_set.add(str(mc).lower())
        # 若单元格值在工具边界已被替换为「已遮罩」，整列按遮罩列保护（超长结果集抽样首尾行避免十万格重复遍历）
        probe_rows = rows if len(rows) <= 500 else (rows[:128] + rows[-32:])
        for j, c in enumerate(cols):
            if c.lower() not in masked_set and any(j < len(r) and r[j] == MASKED_WORD for r in probe_rows):
                masked_set.add(c.lower())
        from app.engine.cell_format import percent_columns

        infos[alias] = _QueryInfo(
            alias=alias,
            artifact=artifact,
            columns=cols,
            col_by_lower={c.lower(): c for c in cols},
            rows=rows,
            kinds=kinds,
            masked_lower=masked_set,
            percent_cols=percent_columns(sample_snap),
            truncated=bool(snap.get("truncated") or entry.get("truncated")),
            sql=str(snap.get("sql") or entry.get("sql") or ""),
        )
    return infos


def _fenced_line_ranges(text: str) -> list[tuple[int, int]]:
    """返回围栏代码块（```...``` / ~~~...~~~）覆盖的字符区间，代码块内不做标记改写与自动回绑。"""
    ranges: list[tuple[int, int]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_start = 0
    pos = 0
    for line in text.splitlines(keepends=True):
        m = _FENCE_LINE_RE.match(line)
        if m:
            run = m.group(1)
            if not in_fence:
                in_fence = True
                fence_char = run[0]
                fence_len = len(run)
                fence_start = pos
            elif run[0] == fence_char and len(run) >= fence_len and line[m.end():].strip() == "":
                in_fence = False
                ranges.append((fence_start, pos + len(line)))
        pos += len(line)
    if in_fence:
        ranges.append((fence_start, len(text)))
    return ranges


def _in_ranges(idx: int, end: int, ranges: list[tuple[int, int]]) -> bool:
    return any(a <= idx and end <= b or (a < end and idx < b) for a, b in ranges)


def _normalize_v_marker(
    marker: dict[str, Any],
    catalog: dict[str, Any],
    qinfos: dict[str, _QueryInfo],
    loader: Any = None,
    after_text: str = "",
) -> tuple[str, int]:
    ref = str(marker.get("ref") or "").strip()
    conv = marker.get("conv")
    conv_suffix = f"|{conv}" if conv else ""

    alias = ""
    row_idx: int | None = None
    col_raw = ""

    m_full = _CELL_REF_RE.match(ref)
    if m_full:
        q_upper = m_full.group("alias").upper()
        alias = q_upper if q_upper in qinfos else m_full.group("alias")
        row_idx = int(m_full.group("row") if m_full.group("row") is not None else m_full.group("bare_row"))
        col_raw = m_full.group("col").strip()
    else:
        m_short = _CELL_NOROW_RE.match(ref)
        if m_short:
            q_upper = m_short.group("alias").upper()
            qinfo = qinfos.get(q_upper)
            if qinfo and len(qinfo.rows) == 1:
                alias = q_upper
                row_idx = 0
                col_raw = m_short.group("col").strip()

    if alias and alias in qinfos and row_idx is not None:
        qinfo = qinfos[alias]
        exact_col = qinfo.col_by_lower.get(col_raw.lower(), col_raw)
        if exact_col.lower() in qinfo.masked_lower:
            return MASKED_WORD, 0
        # 防止 SQL 已乘过 100 的百分比列（如 dod_pct = 11.1）被误加 |pct 二次乘 100 变成 1,110.0%
        if conv == "pct" and exact_col in qinfo.percent_cols and 0 <= row_idx < len(qinfo.rows):
            from app.engine.cell_format import already_percent_conv

            col_idx = qinfo.columns.index(exact_col) if exact_col in qinfo.columns else -1
            row_vals = qinfo.rows[row_idx]
            raw_cell = row_vals[col_idx] if 0 <= col_idx < len(row_vals) else None
            if raw_cell is None:
                plain_null = f"[[v:{alias}.r{row_idx}.{exact_col}]]"
                if len(plain_null) <= MARKER_MAX:
                    return plain_null, 0
            else:
                kind = qinfo.kinds[col_idx] if 0 <= col_idx < len(qinfo.kinds) else None
                parsed_cell = cell_value(raw_cell, kind)
                if _to_decimal(parsed_cell) is not None:
                    safe_conv = already_percent_conv(parsed_cell)
                    safe_part = f"|{safe_conv}" if safe_conv else ""
                    pct_candidate = f"[[v:{alias}.r{row_idx}.{exact_col}{safe_part}]]"
                    if len(pct_candidate) > MARKER_MAX:
                        pct_candidate = f"[[v:{alias}.r{row_idx}.{exact_col}]]"
                    if len(pct_candidate) <= MARKER_MAX:
                        p_markers = parse_markers(pct_candidate)
                        if p_markers and resolve_marker(
                            p_markers[0], catalog, cells_allowed=True, loader=loader
                        ).get("status") == "resolved":
                            m_after = re.match(r"^([ \t\u3000]*)([%％])", after_text)
                            if m_after:
                                return pct_candidate, len(m_after.group(1))
                            return f"{pct_candidate}%", 0
        candidate_raw = f"[[v:{alias}.r{row_idx}.{exact_col}{conv_suffix}]]"
        if len(candidate_raw) <= MARKER_MAX:
            parsed = parse_markers(candidate_raw)
            if parsed:
                cite = resolve_marker(parsed[0], catalog, cells_allowed=True, loader=loader)
                if cite.get("status") == "resolved":
                    return candidate_raw, 0
                # 若只是换算不兼容（例如文本列写了 |int），退回无换算再试一次
                if conv:
                    plain_raw = f"[[v:{alias}.r{row_idx}.{exact_col}]]"
                    parsed_plain = parse_markers(plain_raw)
                    if parsed_plain:
                        cite_plain = resolve_marker(parsed_plain[0], catalog, cells_allowed=True, loader=loader)
                        if cite_plain.get("status") == "resolved":
                            return plain_raw, 0

    # 原样试试（例如引用的是分析结论 A1.r0.col）
    cite_orig = resolve_marker(marker, catalog, cells_allowed=True, loader=loader)
    if cite_orig.get("status") == "resolved":
        return str(marker["raw"]), 0
    rendered = str(cite_orig.get("rendered") or "")
    if rendered and rendered != placeholder(marker["kind"], marker["body"]):
        return rendered, 0
    return "—", 0


def _normalize_table_marker(
    marker: dict[str, Any],
    catalog: dict[str, Any],
    qinfos: dict[str, _QueryInfo],
    loader: Any = None,
) -> str:
    ref = str(marker.get("ref") or "").strip()
    q_upper = ref.upper()
    alias = q_upper if q_upper in qinfos else ref
    options = dict(marker.get("options") or {})

    if alias in qinfos:
        qinfo = qinfos[alias]
        if not qinfo.rows:
            return "（未返回记录）"
        if "cols" in options:
            wanted_raw = [c.strip() for c in options["cols"].split(",") if c.strip()]
            valid_cols = [
                qinfo.col_by_lower[c.lower()]
                for c in wanted_raw
                if c.lower() in qinfo.col_by_lower and c.lower() not in qinfo.masked_lower
            ]
            if valid_cols:
                options["cols"] = ",".join(valid_cols[:TABLE_MAX_COLS])
            else:
                options.pop("cols", None)
        else:
            unmasked_cols = [c for c in qinfo.columns if c.lower() not in qinfo.masked_lower]
            if not unmasked_cols:
                return MASKED_WORD
            if len(unmasked_cols) < len(qinfo.columns) or len(unmasked_cols) > TABLE_MAX_COLS:
                options["cols"] = ",".join(unmasked_cols[:TABLE_MAX_COLS])

        opt_str = " ".join(f"{k}={v}" for k, v in options.items())
        body = f"{alias} {opt_str}".strip()
        candidate_raw = f"[[table:{body}]]"
        if len(candidate_raw) <= MARKER_MAX:
            parsed = parse_markers(candidate_raw)
            if parsed:
                cite = resolve_marker(parsed[0], catalog, cells_allowed=True, loader=loader)
                if cite.get("status") == "resolved":
                    return candidate_raw
        # 回退到仅保留安全列的基础整表标记
        safe_cols = [
            c for c in qinfo.columns
            if c.lower() not in qinfo.masked_lower and c.strip() == c and not _UNSAFE_COL_RE.search(c)
        ][:TABLE_MAX_COLS]
        if safe_cols:
            fallback_raw = (
                f"[[table:{alias}]]"
                if len(safe_cols) == len(qinfo.columns)
                else f"[[table:{alias} cols={','.join(safe_cols)}]]"
            )
            parsed_fb = parse_markers(fallback_raw)
            if parsed_fb and resolve_marker(parsed_fb[0], catalog, cells_allowed=True, loader=loader).get("status") == "resolved":
                return fallback_raw

    cite_orig = resolve_marker(marker, catalog, cells_allowed=True, loader=loader)
    if cite_orig.get("status") == "resolved":
        return str(marker["raw"])
    return ""


def _sanitize_existing_markers(
    text: str,
    catalog: dict[str, Any],
    qinfos: dict[str, _QueryInfo],
    loader: Any = None,
) -> str:
    """第一遍：修复与清理模型显式写出的 [[...]] 标记，杜绝未解析占位符和句中 [[see:]] 断句。"""
    # 先移除会造成断句的句中 [[see:...]]（例如「根据 [[see:Q1]]，」->「」）
    fences = _fenced_line_ranges(text)
    markers = parse_markers(text)
    if not markers:
        return text

    out: list[str] = []
    last = 0
    for m in markers:
        start, end = int(m["start"]), int(m["end"])
        if start < last or _in_ranges(start, end, fences):
            continue
        out.append(text[last:start])
        kind = m["kind"]
        skip_after = 0
        if kind == "v":
            norm_v, skip_after = _normalize_v_marker(
                m, catalog, qinfos, loader=loader, after_text=text[end:end + 6]
            )
            out.append(norm_v)
        elif kind == "table":
            out.append(_normalize_table_marker(m, catalog, qinfos, loader=loader))
        elif kind == "see":
            valid_refs = [
                r for r in (m.get("refs") or [])
                if resolve_support(r, catalog, loader=loader).get("status") == "resolved"
            ]
            if valid_refs:
                # 检查周围是否构成句中 _INLINE_SEE 违规，若是则丢弃此标记避免留下「以 为依据」断句
                window = text[max(0, start - 6):min(len(text), end + 6)]
                if _INLINE_SEE.search(window):
                    out.append("")
                else:
                    out.append(f"[[see:{','.join(valid_refs)}]]")
            else:
                out.append("")
        else:
            cite = resolve_marker(m, catalog, cells_allowed=True, loader=loader)
            if cite.get("status") == "resolved":
                out.append(str(m["raw"]))
            else:
                rendered = str(cite.get("rendered") or "")
                if rendered and rendered != placeholder(kind, m["body"]):
                    out.append(rendered)
                elif kind in ("t", "c") and m.get("ref"):
                    out.append(f"`{m['ref']}`")
                else:
                    out.append("")
        last = end + skip_after
    out.append(text[last:])
    return "".join(out)


def _alias_order(alias: str) -> int:
    m = re.match(r"^Q(\d+)$", alias.strip(), re.I)
    return int(m.group(1)) if m else 0


def _build_cell_candidates(
    qinfos: dict[str, _QueryInfo],
    *,
    target_ranges: list[tuple[float, float]] | None = None,
    target_raws: set[str] | None = None,
) -> list[_CellCandidate]:
    candidates: list[_CellCandidate] = []
    for q_pos, (alias, qinfo) in enumerate(qinfos.items()):
        q_order = _alias_order(alias) or (q_pos + 1)
        col_count = len(qinfo.columns)
        col_masked = [c.lower() in qinfo.masked_lower for c in qinfo.columns]
        col_safe = [bool(c.strip()) and c == c.strip() and not _UNSAFE_COL_RE.search(c) for c in qinfo.columns]
        col_axis = [bool(_TEMPORAL_AXIS_COL_RE.match(c.lower())) for c in qinfo.columns]
        col_id = [
            j == 0 or c.lower().endswith(_ID_LIKE_COL_SUFFIXES) or col_axis[j]
            for j, c in enumerate(qinfo.columns)
        ]
        col_pct = [c in qinfo.percent_cols for c in qinfo.columns]

        for r_idx, row in enumerate(qinfo.rows):
            row_len = len(row)
            keys_tuple_cache: tuple[str, ...] | None = None

            def _row_keys() -> tuple[str, ...]:
                nonlocal keys_tuple_cache
                if keys_tuple_cache is not None:
                    return keys_tuple_cache
                r_keys: list[str] = []
                for k_j in range(min(col_count, row_len)):
                    if col_masked[k_j]:
                        continue
                    val = row[k_j]
                    if val is None or isinstance(val, bool):
                        continue
                    s = str(val).strip()
                    if s and s != MASKED_WORD and (
                        qinfo.kinds[k_j] == "text" or col_id[k_j] or not isinstance(val, (int, float, Decimal))
                    ):
                        if qinfo.kinds[k_j] == "text" or col_id[k_j] or _to_decimal(val) is None:
                            r_keys.append(s)
                    if isinstance(val, str) and len(s) >= 7 and s[4:5] == "-" and re.match(r"^\d{4}-\d{2}(?:-\d{2})?", s):
                        r_keys.append(s[:10])
                keys_tuple_cache = tuple(dict.fromkeys(k for k in r_keys if len(k) >= 2))
                return keys_tuple_cache

            for j in range(min(col_count, row_len)):
                if col_masked[j] or not col_safe[j]:
                    continue
                col = qinfo.columns[j]
                is_axis = col_axis[j]
                kind = qinfo.kinds[j]
                raw_val = row[j]
                if raw_val is None or isinstance(raw_val, bool):
                    continue
                if kind == "text":
                    s_val = str(raw_val).strip()
                    if not s_val or s_val == MASKED_WORD:
                        continue
                    if target_raws is not None and s_val not in target_raws:
                        continue
                    if not _NUMERIC_CODE_TEXT_RE.match(s_val):
                        continue
                    dec_code = _to_decimal(s_val)
                    if dec_code is None:
                        continue
                    candidates.append(
                        _CellCandidate(
                            alias=alias,
                            query_order=q_order,
                            row=r_idx,
                            col=col,
                            col_idx=j,
                            dec_value=dec_code,
                            row_keys=_row_keys(),
                            raw_text=s_val,
                            is_text_code=True,
                            is_temporal_axis=is_axis,
                        )
                    )
                    continue
                if target_ranges is not None and isinstance(raw_val, (int, float)):
                    f_raw = float(raw_val)
                    if not math.isfinite(f_raw):
                        continue
                    if not any(lo <= f_raw <= hi for lo, hi in target_ranges):
                        continue
                parsed_val = raw_val if isinstance(raw_val, (int, float)) else cell_value(raw_val, kind)
                if target_ranges is not None and isinstance(parsed_val, (int, float)) and not isinstance(raw_val, (int, float)):
                    f_parsed = float(parsed_val)
                    if not any(lo <= f_parsed <= hi for lo, hi in target_ranges):
                        continue
                dec = _to_decimal(parsed_val)
                if dec is None:
                    continue
                candidates.append(
                    _CellCandidate(
                        alias=alias,
                        query_order=q_order,
                        row=r_idx,
                        col=col,
                        col_idx=j,
                        dec_value=dec,
                        row_keys=_row_keys(),
                        raw_text=str(raw_val).strip(),
                        is_text_code=False,
                        already_pct=col_pct[j],
                        is_temporal_axis=is_axis,
                    )
                )
    return candidates


def _table_headers_by_line(lines: list[str]) -> dict[int, list[str]]:
    """识别手写 Markdown 表格每行对应的表头列名，辅助同名数值按列对齐消歧。"""
    mapping: dict[int, list[str]] = {}
    i = 0
    n = len(lines)
    while i + 1 < n:
        head = lines[i].strip()
        sep = lines[i + 1].strip()
        if head.startswith("|") and head.endswith("|") and _TABLE_SEP_LINE_RE.match(sep):
            headers = [c.strip().strip("`*") for c in head.strip("|").split("|")]
            k = i + 2
            while k < n and lines[k].lstrip().startswith("|") and not _TABLE_SEP_LINE_RE.match(lines[k]):
                mapping[k] = headers
                k += 1
            i = k
            continue
        i += 1
    return mapping


def _auto_bind_bare_numbers(
    text: str,
    catalog: dict[str, Any],
    qinfos: dict[str, _QueryInfo],
    loader: Any = None,
) -> str:
    """第二遍：对正文中未写标记、但能唯一无歧义匹配未遮罩查询结果单元格的裸数字，自动绑定 [[v:Qn.rR.col]]。"""
    rough_tokens = extract_numbers(text)
    if not rough_tokens:
        return text

    total_cells = sum(len(q.rows) * len(q.columns) for q in qinfos.values())
    t_ranges: list[tuple[float, float]] | None = None
    t_raws: set[str] | None = None
    if total_cells > 5000:
        t_ranges = []
        t_raws = set()
        for rt in rough_tokens:
            rc = rt.raw.strip()
            t_raws.add(rc)
            places = max(int(rt.decimals or 0), 0)
            half_ulp = 0.55 * (10.0 ** (-places))
            v = float(rt.value)
            if rc.endswith("万") and not rc.endswith("万亿"):
                num_s = rc[:-1].replace(",", "").strip()
                try:
                    fv = float(num_s)
                    t_ranges.append(((fv - half_ulp) * 1e4 - 1.0, (fv + half_ulp) * 1e4 + 1.0))
                except ValueError:
                    pass
            elif rc.endswith("亿") and not rc.endswith("万亿"):
                num_s = rc[:-1].replace(",", "").strip()
                try:
                    fv = float(num_s)
                    t_ranges.append(((fv - half_ulp) * 1e8 - 100.0, (fv + half_ulp) * 1e8 + 100.0))
                except ValueError:
                    pass
            t_ranges.append((v - half_ulp - 1e-6, v + half_ulp + 1e-6))
            if rt.is_percent:
                t_ranges.append(((v - half_ulp) / 100.0 - 1e-6, (v + half_ulp) / 100.0 + 1e-6))

    cells = _build_cell_candidates(qinfos, target_ranges=t_ranges, target_raws=t_raws)
    if not cells:
        return text

    cell_order = {id(c): idx for idx, c in enumerate(cells)}
    text_code_by_raw: dict[str, list[_CellCandidate]] = {}
    numeric_cells: list[_CellCandidate] = []
    numeric_by_exact: dict[Decimal, list[_CellCandidate]] = {}
    for c in cells:
        if c.is_temporal_axis:
            continue
        if c.is_text_code:
            text_code_by_raw.setdefault(c.raw_text, []).append(c)
        else:
            numeric_cells.append(c)
            numeric_by_exact.setdefault(c.dec_value, []).append(c)

    quant_cache: dict[tuple[str, int], dict[Decimal, list[_CellCandidate]]] = {}

    def _quant_buckets(scale_kind: str, places: int) -> dict[Decimal, list[_CellCandidate]]:
        key = (scale_kind, places)
        cached = quant_cache.get(key)
        if cached is not None:
            return cached
        buckets: dict[Decimal, list[_CellCandidate]] = {}
        quant = Decimal(1).scaleb(-places)
        if scale_kind == "pct":
            for c in numeric_cells:
                if c.already_pct:
                    continue
                q_val = (c.dec_value * Decimal(100)).quantize(quant, rounding=ROUND_HALF_UP)
                buckets.setdefault(q_val, []).append(c)
        else:
            divisor = Decimal(10000) if scale_kind == "万" else Decimal(100_000_000)
            for c in numeric_cells:
                q_val = (c.dec_value / divisor).quantize(quant, rounding=ROUND_HALF_UP)
                buckets.setdefault(q_val, []).append(c)
        quant_cache[key] = buckets
        return buckets

    fences = _fenced_line_ranges(text)
    lines = text.splitlines(keepends=True)
    table_headers = _table_headers_by_line(lines)

    line_offsets: list[int] = []
    acc = 0
    for ln in lines:
        line_offsets.append(acc)
        acc += len(ln)

    out_lines: list[str] = []
    for line_idx, line in enumerate(lines):
        line_start = line_offsets[line_idx]
        line_end = line_start + len(line)
        if _in_ranges(line_start, line_end, fences) or _TABLE_SEP_LINE_RE.match(line):
            out_lines.append(line)
            continue
        # 表头行本身不自动替换列名或日期表头里的数字（下一行是 |---|---| 分隔行）
        if (
            line.strip().startswith("|")
            and line.strip().endswith("|")
            and line_idx + 1 < len(lines)
            and _TABLE_SEP_LINE_RE.match(lines[line_idx + 1].strip())
        ):
            out_lines.append(line)
            continue

        protected: list[tuple[int, int]] = []
        for m in MARKER_RE.finditer(line):
            protected.append((m.start(), m.end()))
        for m in _INLINE_CODE_RE.finditer(line):
            protected.append((m.start(), m.end()))
        for m in _MD_LINK_URL_RE.finditer(line):
            protected.append((m.start(), m.end()))
        for m in _HYPHEN_IDENT_RE.finditer(line):
            protected.append((m.start(), m.end()))

        masked_chars = list(line)
        for a, b in protected:
            for k in range(max(0, a), min(len(masked_chars), b)):
                if masked_chars[k] != "\n":
                    masked_chars[k] = " "
        masked_line = "".join(masked_chars)

        tokens = [
            t for t in extract_numbers(masked_line)
            if not _structural_number(masked_line, t)
        ]
        if not tokens:
            out_lines.append(line)
            continue

        headers_here = table_headers.get(line_idx)
        # 若该行是 Markdown 表格数据行，计算各竖线位置以便定位当前 token 在第几列
        pipe_positions = [idx for idx, ch in enumerate(line) if ch == "|"] if headers_here else []

        replacements: list[tuple[int, int, str]] = []
        for tok in tokens:
            if _in_ranges(tok.start, tok.end, protected):
                continue
            # 只自动回绑阿拉伯数字（跳过「两天」「三成」等中文数字词）
            if not any(ch.isascii() and ch.isdigit() for ch in tok.raw):
                continue
            # 「0 行」「0 条记录」不绑定到业务数值 0
            if tok.value == 0 and _ZERO_ROW_COUNT_RE.match(line[tok.end:tok.end + 6]):
                continue
            # 紧贴连字符的数字对（如 11-10、13-17）属于日期、区间或编码片段，不拆开单边回绑以免制造「-10」伪负数
            if (tok.start >= 2 and line[tok.start - 1] == "-" and line[tok.start - 2].isdigit()) or (
                tok.end + 1 < len(line) and line[tok.end] == "-" and line[tok.end + 1].isdigit()
            ):
                continue
            raw_clean = tok.raw.strip()
            unit_conv: str | None = None
            unit_scale: Decimal | None = None
            if raw_clean.endswith(("万", "亿")) and not raw_clean.endswith("万亿"):
                unit_conv = raw_clean[-1]
                unit_scale = Decimal(10000) if unit_conv == "万" else Decimal(100_000_000)
                num_str = raw_clean[:-1].replace(",", "").strip()
            else:
                num_str = raw_clean.rstrip("%％").replace(",", "").strip()
            target_dec = _to_decimal(num_str)
            if target_dec is None:
                continue

            has_leading_zero = bool(_LEADING_ZERO_INT_RE.match(raw_clean))
            places = max(int(tok.decimals or 0), 0)
            matched: list[tuple[_CellCandidate, str | None]] = []
            if has_leading_zero:
                matched = [(c, None) for c in text_code_by_raw.get(raw_clean, ())]
            elif unit_conv and unit_scale is not None:
                matched = [(c, unit_conv) for c in _quant_buckets(unit_conv, places).get(target_dec, ())]
            elif not tok.is_percent:
                tc_hits = [(c, None) for c in text_code_by_raw.get(raw_clean, ())]
                num_hits = [(c, None) for c in numeric_by_exact.get(target_dec, ())]
                if tc_hits and num_hits:
                    matched = sorted(tc_hits + num_hits, key=lambda pair: cell_order[id(pair[0])])
                else:
                    matched = tc_hits or num_hits
            else:
                # 单元格存 12.6（直接相等）或存 0.1258（正文写 12.6% 或 12.58%）
                exact_hits = [(c, None) for c in numeric_by_exact.get(target_dec, ())]
                pct_hits = [
                    (c, "pct")
                    for c in _quant_buckets("pct", places).get(target_dec, ())
                    if c.dec_value != target_dec
                ]
                if exact_hits and pct_hits:
                    matched = sorted(exact_hits + pct_hits, key=lambda pair: cell_order[id(pair[0])])
                else:
                    matched = exact_hits or pct_hits

            if not matched:
                continue

            # 多候选消歧 1：按同行出现的行键命中数（如同时命中编码、名称、日期的明细行优先于仅命中编码的汇总行）收窄
            if len(matched) > 1:
                scored_rk = [
                    (sum(1 for rk in pair[0].row_keys if rk in line), pair)
                    for pair in matched
                ]
                max_rk_hits = max((cnt for cnt, _ in scored_rk), default=0)
                if max_rk_hits > 0:
                    matched = [pair for cnt, pair in scored_rk if cnt == max_rk_hits]

            # 多候选消歧 2：Markdown 表格行内先按表头列名精确对齐，表头改写为中文时再按同列数查询的列序号对齐
            if len(matched) > 1 and headers_here and len(pipe_positions) >= 2:
                col_pos = sum(1 for p in pipe_positions if p < tok.start) - 1
                if 0 <= col_pos < len(headers_here):
                    hdr = headers_here[col_pos].lower()
                    by_hdr = [pair for pair in matched if pair[0].col.lower() == hdr]
                    if by_hdr:
                        matched = by_hdr
                    if len(matched) > 1:
                        by_col_pos = [
                            pair
                            for pair in matched
                            if pair[0].col_idx == col_pos
                            and len(qinfos[pair[0].alias].columns) == len(headers_here)
                        ]
                        if by_col_pos:
                            matched = by_col_pos

            # 多候选消歧 3：跨汇总/明细查询的同名列同值，或同编码字符串在多行重复出现时，确定性取最新查询首行
            unique_locs = {(c.alias, c.row, c.col) for c, _ in matched}
            if len(unique_locs) > 1:
                convs = {conv for _, conv in matched}
                if len(convs) == 1:
                    col_names = {c.col.lower() for c, _ in matched}
                    all_same_text_code = all(c.is_text_code for c, _ in matched) and len({c.raw_text for c, _ in matched}) == 1
                    if len(col_names) == 1 or all_same_text_code:
                        matched = [
                            max(
                                matched,
                                key=lambda pair: (pair[0].query_order, -pair[0].row, -pair[0].col_idx),
                            )
                        ]
                        unique_locs = {(c.alias, c.row, c.col) for c, _ in matched}

            if len(unique_locs) != 1:
                continue

            chosen, conv = matched[0]
            conv_part = f"|{conv}" if conv else ""
            marker_str = f"[[v:{chosen.alias}.r{chosen.row}.{chosen.col}{conv_part}]]"
            if len(marker_str) > MARKER_MAX:
                continue
            parsed = parse_markers(marker_str)
            if not parsed:
                continue
            cite = resolve_marker(parsed[0], catalog, cells_allowed=True, loader=loader)
            if cite.get("status") != "resolved":
                continue

            rendered = str(cite.get("rendered") or "")
            rep_start, rep_end = tok.start, tok.end
            # 若原文带 %（如 40%），但无 pct 换算的单元格本身存的是 40、渲染为 "40"，保留原文末尾的 %
            if tok.is_percent and not rendered.endswith("%") and line[rep_end - 1:rep_end] in ("%", "％"):
                rep_end -= 1
            replacements.append((rep_start, rep_end, marker_str))

        if not replacements:
            out_lines.append(line)
            continue

        rebuilt: list[str] = []
        cursor = 0
        for a, b, rep in replacements:
            if a < cursor:
                continue
            rebuilt.append(line[cursor:a])
            rebuilt.append(rep)
            cursor = b
        rebuilt.append(line[cursor:])
        out_lines.append("".join(rebuilt))

    return "".join(out_lines)


_TRAILING_V_CLUSTER_RE = re.compile(
    r"(?P<punct>[。！？；.!?;])[ \t]*(?P<tail>(?:\[\[v:[^\]]+\]\][ \t,，、；;。.]*)+)(?P<nl>\r?\n?)$"
)
_ADJACENT_DUP_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?P<num>[+-]?\d[\d,]*(?:\.\d+)?[%％万亿]?)(?:[ \t]*(?P<marker>\[\[v:[^\]]+\]\])|[ \t]*[（(][ \t]*(?P<pmarker>\[\[v:[^\]]+\]\])[ \t]*[）)])"
)


def _comparable_decimal(raw_num: str) -> Decimal | None:
    s = raw_num.strip().lstrip("+")
    if not s:
        return None
    if s.endswith(("万", "亿")) and not s.endswith("万亿"):
        s = s[:-1].strip()
    else:
        s = s.rstrip("%％").strip()
    return _to_decimal(s.replace(",", ""))


def _dedupe_marker_echoes(
    text: str,
    catalog: dict[str, Any],
    loader: Any = None,
) -> str:
    """消除模型误把 [[v:...]] 当作脚注追加在裸数字后或句末造成的重复渲染（如 `12,340 [[v:...]]` 或句末堆叠 `。[[v:...]]`）。"""
    if "[[v:" not in text:
        return text
    fences = _fenced_line_ranges(text)
    lines = text.splitlines(keepends=True)
    acc = 0
    out_lines: list[str] = []

    for line in lines:
        l_start, l_end = acc, acc + len(line)
        acc = l_end
        if _in_ranges(l_start, l_end, fences) or "[[v:" not in line:
            out_lines.append(line)
            continue

        # 1) 紧邻重复：`12,340 [[v:Q1.r0.net_visitors]]` 或 `12,340（[[v:Q1.r0.net_visitors]]）`
        def _collapse_adj(match: re.Match[str]) -> str:
            num_txt = match.group("num")
            m_txt = match.group("marker") or match.group("pmarker") or ""
            d_num = _comparable_decimal(num_txt)
            parsed = parse_markers(m_txt)
            if d_num is not None and parsed:
                cite = resolve_marker(parsed[0], catalog, cells_allowed=True, loader=loader)
                if cite.get("status") == "resolved":
                    d_cite = _comparable_decimal(str(cite.get("rendered") or ""))
                    if d_cite is not None and d_cite == d_num:
                        return m_txt
            return match.group(0)

        cur = _ADJACENT_DUP_RE.sub(_collapse_adj, line)

        # 2) 句末脚注式堆叠：`... 12,340 ... 8,560。[[v:Q1.r0.a]] [[v:Q1.r0.b]]`
        m_tail = _TRAILING_V_CLUSTER_RE.search(cur)
        if m_tail:
            prefix = cur[: m_tail.start("tail")]
            tail_str = m_tail.group("tail")
            tail_markers = parse_markers(tail_str)
            if tail_markers:
                prefix_decs: set[Decimal] = set()
                for tok in extract_numbers(prefix):
                    if any(ch.isascii() and ch.isdigit() for ch in tok.raw):
                        d = _comparable_decimal(tok.raw)
                        if d is not None:
                            prefix_decs.add(d)
                for pm in parse_markers(prefix):
                    c = resolve_marker(pm, catalog, cells_allowed=True, loader=loader)
                    if c.get("status") == "resolved":
                        d = _comparable_decimal(str(c.get("rendered") or ""))
                        if d is not None:
                            prefix_decs.add(d)

                all_dup = True
                for tm in tail_markers:
                    c = resolve_marker(tm, catalog, cells_allowed=True, loader=loader)
                    d = _comparable_decimal(str(c.get("rendered") or "")) if c.get("status") == "resolved" else None
                    if d is None or d not in prefix_decs:
                        all_dup = False
                        break
                if all_dup:
                    cur = prefix + m_tail.group("nl")

        out_lines.append(cur)

    return "".join(out_lines)


def collect_fast_allow_numbers(
    prepared_text: str,
    catalog: dict[str, Any],
    *,
    masked_columns: Mapping[str, Any] | None = None,
    question: str = "",
    loader: Any = None,
) -> list[str]:
    """为快速直查（numbers=off）提取有事实依据的上下文豁免字面量，消除标题复述、公式常数与行数统计的误报，同时保留对真编造数字的拦截。"""
    if not prepared_text or not prepared_text.strip():
        return []

    qinfos = _load_query_infos(catalog, masked_columns=dict(masked_columns) if masked_columns else None, loader=loader)
    fences = _fenced_line_ranges(prepared_text)
    inline_code_spans = [
        m.span()
        for m in _INLINE_CODE_RE.finditer(prepared_text)
        if not _in_ranges(m.start(), m.end(), fences)
    ]

    # 构造与 compose_doc._bare_numbers 对齐的裸数字扫描面（抹去代码块与已绑定 [[...]] 标记）
    chars = list(prepared_text)
    for a, b in fences:
        for k in range(max(0, a), min(len(chars), b)):
            if chars[k] != "\n":
                chars[k] = " "
    for m in MARKER_RE.finditer(prepared_text):
        for k in range(max(0, m.start()), min(len(chars), m.end())):
            if chars[k] != "\n":
                chars[k] = " "
    # 与 compose_doc._name_masks 对齐：未遮罩文本格里真实存在的带数字名称（如「JCK-001-1362」「KX-205 线」）不计入裸数字
    for qinfo in qinfos.values():
        for j, col in enumerate(qinfo.columns):
            if col.lower() in qinfo.masked_lower or qinfo.kinds[j] != "text":
                continue
            seen_strs: set[str] = set()
            for r in qinfo.rows:
                if j >= len(r) or not isinstance(r[j], str):
                    continue
                raw_s = r[j]
                if raw_s in seen_strs:
                    continue
                seen_strs.add(raw_s)
                s = " ".join(raw_s.split())
                if s and s != MASKED_WORD and any(c.isdigit() for c in s) and not s.isdigit() and not _UNIT_VALUE.match(s):
                    at = prepared_text.find(s)
                    while at >= 0:
                        end = at + len(s)
                        before = prepared_text[at - 1:at]
                        after = prepared_text[end:end + 1]
                        if not (before.isdigit() or before == "." or after.isdigit()):
                            for k in range(at, min(end, len(chars))):
                                if chars[k] != "\n":
                                    chars[k] = " "
                        at = prepared_text.find(s, at + 1)
    for idx, ch in enumerate(chars):
        if ch in _SYNTAX_BLANK:
            chars[idx] = _SYNTAX_BLANK[ch]
    masked_doc = "".join(chars)

    bare_tokens = [t for t in extract_numbers(masked_doc) if not _structural_number(masked_doc, t)]
    if not bare_tokens:
        return []

    verified_floats: set[float] = set()
    verified_pct_floats: set[float] = set()

    # 1) 用户原问题中显式给出的数字与编码（先剥离「11月11日」类中文月日，避免粘连编码如「210011月11」误拆成 210011）
    if question and question.strip():
        q_clean = _CN_MONTH_DAY_RE.sub(" ", question)
        for qt in extract_numbers(q_clean):
            verified_floats.add(float(qt.value))
        for dm in re.finditer(r"(?<![A-Za-z0-9_.])\d+(?:\.\d+)?(?![A-Za-z0-9_])", q_clean):
            try:
                verified_floats.add(float(dm.group(0)))
            except ValueError:
                pass

    # 2) 未遮罩查询快照中真实存在的单元格值与未截断结果集的精确计数（对原生 int/float 走快速浮点路径，避免十万级单元格重复构造 Decimal）
    for qinfo in qinfos.values():
        if not qinfo.rows:
            continue
        if not qinfo.truncated:
            verified_floats.add(float(len(qinfo.rows)))
        for j, col in enumerate(qinfo.columns):
            if col.lower() in qinfo.masked_lower:
                continue
            if not col.strip() or col != col.strip() or _UNSAFE_COL_RE.search(col):
                continue
            kind = qinfo.kinds[j]
            is_id_or_text = kind == "text" or j == 0 or col.lower().endswith(_ID_LIKE_COL_SUFFIXES)
            track_counts = not qinfo.truncated
            non_null_counts: Counter[str] = Counter()
            distinct_nums: set[float] = set()
            zero_cnt = 0
            pos_cnt = 0
            for r in qinfo.rows:
                if j >= len(r):
                    continue
                rv = r[j]
                if rv is None or isinstance(rv, bool) or rv == MASKED_WORD:
                    continue
                if kind != "text" and isinstance(rv, (int, float)):
                    fv = float(rv)
                    if math.isfinite(fv):
                        verified_floats.add(fv)
                        if isinstance(rv, float) and 0.0 < fv < 1.0:
                            verified_pct_floats.add(fv * 100.0)
                        if track_counts:
                            if fv == 0.0:
                                zero_cnt += 1
                            elif fv > 0.0:
                                pos_cnt += 1
                            if is_id_or_text:
                                non_null_counts[str(rv)] += 1
                            else:
                                distinct_nums.add(fv)
                    continue
                s = str(rv).strip()
                if not s or s == MASKED_WORD:
                    continue
                if track_counts:
                    non_null_counts[s] += 1
                if kind == "text":
                    if _NUMERIC_CODE_TEXT_RE.match(s):
                        try:
                            verified_floats.add(float(s))
                        except ValueError:
                            pass
                else:
                    dv = _to_decimal(cell_value(rv, kind))
                    if dv is not None:
                        fv_d = float(dv)
                        verified_floats.add(fv_d)
                        if "." in s and Decimal(0) < dv < Decimal(1):
                            verified_pct_floats.add(float(dv * Decimal(100)))
                        if track_counts:
                            if dv == 0:
                                zero_cnt += 1
                            elif dv > 0:
                                pos_cnt += 1
            if track_counts:
                if non_null_counts or distinct_nums:
                    verified_floats.add(float(len(non_null_counts) + len(distinct_nums)))
                if is_id_or_text and non_null_counts:
                    for g_cnt in non_null_counts.values():
                        verified_floats.add(float(g_cnt))
            if track_counts:
                if zero_cnt > 0:
                    verified_floats.add(float(zero_cnt))
                if pos_cnt > 0:
                    verified_floats.add(float(pos_cnt))

    allow_out: list[str] = []
    seen_allow: set[str] = set()

    def _add_allow(token_str: str) -> None:
        s = token_str.strip()
        if s and s not in seen_allow:
            seen_allow.add(s)
            allow_out.append(s)

    arabic_verified: list[tuple[Any, str]] = []
    arabic_contextual: list[tuple[Any, str]] = []
    arabic_unverified: list[Any] = []

    for tok in bare_tokens:
        is_arabic = any(ch.isascii() and ch.isdigit() for ch in tok.raw)
        if not is_arabic:
            # 中文数量词（如「两个班次」中的「两」）：仅当对应数值在查询事实中存在时放行原词字面量，不污染阿拉伯数字容差集
            if any(_close(tok.value, vf, _tolerance(tok)) for vf in verified_floats):
                _add_allow(tok.raw)
            continue

        norm_raw = tok.raw.rstrip("%％").strip()
        matched_verified = any(_close(tok.value, vf, _tolerance(tok)) for vf in verified_floats) or (
            tok.is_percent and any(_close(tok.value, pf, _tolerance(tok)) for pf in verified_pct_floats)
        )
        if matched_verified:
            arabic_verified.append((tok, norm_raw))
            continue

        in_code = _in_ranges(tok.start, tok.end, inline_code_spans)
        before_slice = prepared_text[max(0, tok.start - 6):tok.start]
        is_pct_formula_const = abs(tok.value - 100.0) < 1e-9 and bool(_FORMULA_MUL_DIV_PREFIX_RE.search(before_slice))
        if in_code or is_pct_formula_const:
            arabic_contextual.append((tok, norm_raw))
        else:
            arabic_unverified.append(tok)

    for tok, norm_raw in arabic_verified:
        if not any(_close(u.value, tok.value, _tolerance(u)) for u in arabic_unverified):
            _add_allow(norm_raw)

    for tok, norm_raw in arabic_contextual:
        # 上下文豁免（行内反引号字面量、乘除 100% 公式换算常数）绝不能连带放过正文里同值的无出处编造数字
        if not any(_close(u.value, tok.value, _tolerance(u)) for u in arabic_unverified):
            _add_allow(norm_raw)

    return allow_out


def _demote_value_backticks(
    text: str,
    catalog: dict[str, Any],
    qinfos: dict[str, _QueryInfo],
) -> str:
    """将模型误用单反引号包裹、实为查询枚举/过滤字面量（而非表名或字段名）的标识符改写为单引号，避免被实体层误判为编造字段名。"""
    if "`" not in text or not qinfos:
        return text
    known_entities: set[str] = set()
    has_schema_entities = False
    for alias, entry in catalog.items():
        if not isinstance(entry, dict):
            continue
        ekind = entry.get("kind")
        if ekind in ("table", "column"):
            has_schema_entities = True
            for raw_name in (entry.get("name"), entry.get("qualified"), alias[2:] if ":" in alias else alias):
                if isinstance(raw_name, str) and raw_name:
                    known_entities.add(raw_name.lower())
                    known_entities.add(raw_name.rsplit(".", 1)[-1].lower())
        elif ekind == "query":
            for col in entry.get("columns") or []:
                if col:
                    known_entities.add(str(col).lower())
    if not has_schema_entities:
        return text

    verified_literals: set[str] = set()
    for qinfo in qinfos.values():
        for j, col in enumerate(qinfo.columns):
            if col.lower() in qinfo.masked_lower:
                continue
            for r in qinfo.rows:
                if j < len(r) and isinstance(r[j], str):
                    s = r[j].strip()
                    if s and s != MASKED_WORD:
                        verified_literals.add(s)
        if qinfo.sql:
            for sm in _SQL_STRING_LITERAL_RE.finditer(qinfo.sql):
                verified_literals.add(sm.group(1).strip())
    if not verified_literals:
        return text

    fences = _fenced_line_ranges(text)

    def _replace_code(m: re.Match[str]) -> str:
        if _in_ranges(m.start(), m.end(), fences):
            return m.group(0)
        ident = m.group(1)
        if ident.lower() in known_entities:
            return m.group(0)
        if ident in verified_literals:
            return f"'{ident}'"
        return m.group(0)

    return _SINGLE_BACKTICK_IDENT_RE.sub(_replace_code, text)


def normalize_and_bind_fast_citations(
    raw: str,
    catalog: dict[str, Any],
    *,
    masked_columns: dict[str, Any] | None = None,
    loader: Any = None,
) -> str:
    """将快速直查 Agent 的输出归一为干净、无未解析标记且自动补齐唯一单元格出处的报告源文本。"""
    if not raw or not raw.strip():
        return raw or ""
    qinfos = _load_query_infos(catalog, masked_columns=masked_columns, loader=loader)
    step1 = _sanitize_existing_markers(raw, catalog, qinfos, loader=loader)
    step2 = _dedupe_marker_echoes(step1, catalog, loader=loader)
    step3 = _demote_value_backticks(step2, catalog, qinfos)
    if not qinfos:
        return step3
    return _auto_bind_bare_numbers(step3, catalog, qinfos, loader=loader)


def period_answer(scope: Mapping[str, Any], catalog: dict[str, Any], masks: dict[str, Any]) -> str | None:
    """Render the confirmed single metric and its time coordinates directly from evidence.

    Keep values as cell markers through the normal masking, binding and sealing path.
    Separate business groups and multi-measure analyses still use the report writer.
    """
    from datetime import date, timedelta

    from app.chat.meaning import GRAINS, OPTION
    from app.chat.object_filters import display_names
    from app.chat.query_period import period_count
    from app.engine import cell_format
    from app.engine.evidence import RenderError, render_cell

    if not scope.get("grain"):
        return None
    if scope.get("metrics") and not scope.get("metric_id"):
        unavailable = "有指标未取得相同统计条件下的完整证据，请逐项核对后重试。"
        groups = {m["metric_id"]: {} for m in scope["metrics"]}
        for alias, info in _load_query_infos(catalog, masks).items():
            actual = load_artifact(info.artifact).get(OPTION) or {}
            if actual.get("metric_id") not in groups:
                return unavailable
            groups[actual["metric_id"]][alias] = catalog[alias]
        results = []
        for item in scope["metrics"]:
            answer = period_answer({**scope, **item}, groups[item["metric_id"]], masks)
            if not answer or answer.startswith("无法核对指定指标"):
                return unavailable
            results.append(answer)
        return "\n\n".join(results)
    unverified = "无法核对指定指标与查询结果，暂时无法给出数值。" if scope.get("metric_id") else None
    queries = _load_query_infos(catalog, masks)
    if len({info.artifact for info in queries.values()}) != 1:
        return unverified
    info = next(iter(queries.values()))
    snap = load_artifact(info.artifact)
    actual = snap.get(OPTION) or {}
    if any(actual.get(k) != v for k, v in scope.items()):
        return unverified
    if not actual.get("metric_id"):
        from dataclasses import replace

        measure = snap.get("catalog_sum") or {}
        indices = measure.get("indices")
        if not indices or not measure.get("label"):
            return None
        unverified = "无法核对指定统计条件与查询结果，暂时无法给出数值。"
        if any(not isinstance(i, int) or i < 0 or i >= len(info.columns) for i in indices) or any(
            len(row) != len(info.columns) for row in info.rows
        ):
            return unverified
        info = replace(info, columns=[info.columns[i] for i in indices], kinds=[info.kinds[i] for i in indices],
                       rows=[[row[i] for i in indices] for row in info.rows])
        actual = {"metric_name": measure["label"], "unit": measure.get("unit")}
    start, end, grain = scope["start"], scope["end"], scope["grain"]
    parts = 1 if grain == "total" and not scope.get("metric_group") else 2
    comparing = bool(scope.get("comparison"))
    if len(info.columns) != (3 if comparing else parts):
        return unverified
    label = re.sub(r"[^\w \-（）()·]", "", actual["metric_name"]) or "指标"
    unit = re.sub(r"[^\w%‰/]", "", (actual.get("unit") or "").replace("％", "%"))
    qualifiers = display_names(scope)
    prefix = "、".join(qualifiers) + " 的 " if qualifiers else ""
    undated = scope.get("undated") and scope.get("metric_id") and parts == 1 and start is None and end is None
    window = "未限定日期" if undated else f"{start} 至 {end}，{GRAINS[grain]}"
    if scope.get("comparison_kind"):
        pair = scope["comparison"]
        window = f"{pair['target']} 与 {pair['base']}，{GRAINS[grain]}"
    elif scope.get("metric_group"):
        window = f"{start} 至 {end}，按{scope['group_label']}分组"
    elif qualifiers and grain == "total" and start and start == end:
        window = start
    header = f"{prefix}{label}（{window}）"
    if (snap.get("masked_whole") or snap.get("masked_cells")
            or any(c.lower() in info.masked_lower for c in info.columns)):
        return header + "结果受权限保护。"
    if scope.get("metric_group") and snap.get("group_issue"):
        from app.chat import intent_breakdown
        return header + intent_breakdown.issue(snap)
    if info.truncated or (parts == 1 and len(info.rows) > 1):
        return header + "未能获取完整结果，请缩小范围后重试。"
    if not comparing and (not info.rows or not any(row and row[-1] is not None for row in info.rows)):
        return header + "暂无数据。"
    column = info.columns[1] if comparing else info.columns[-1]
    if not re.fullmatch(r"[\w\u4e00-\u9fff]+", column):
        return unverified

    # COUNT、COALESCE 可能在整段没有源记录的情况下返回 0。只使用当前列、
    # 当前窗口的缺口，不把底表名、物理列名或未经遮罩的诊断原文带进答案。
    first = date.fromisoformat(start) if start else None
    last = date.fromisoformat(end) if end else None
    if not (first and last) and (not undated or snap.get("no_data")):
        return header + "无法确认数据覆盖范围。"
    gaps: list[tuple[date, date]] = []
    for gap in snap.get("no_data") or []:
        if not isinstance(gap, Mapping):
            continue
        columns = gap.get("columns") or []
        if columns and column.casefold() not in {str(c).strip().casefold() for c in columns}:
            continue
        try:
            lo, hi = gap.get("window") or (start, end)
            left = max(first, date.fromisoformat(lo or start))
            right = min(last, date.fromisoformat(hi or end))
        except (TypeError, ValueError):
            return header + "无法确认数据覆盖范围。"
        if left <= right:
            gaps.append((left, right))
    if not undated and (first, last) in gaps:
        return header + "暂无数据。"
    if parts == 1 and gaps:
        return header + "部分日期暂无数据，无法确认整个区间的合计。"

    # 只根据实际 SQL 的计算表达式确认百分比刻度，预存列不能按值的大小推断。
    conversion = ""
    if unit == "%":
        tree = cell_format._parse_any(info.sql)
        scaled = cell_format._sql_percent_scale(column, tree, cell_format._collect_ctes(tree)) if tree else None
        if scaled is False:
            conversion, unit = "|pct", ""
        elif scaled is None:
            unit = "（百分比刻度未确认，展示原值）"

    if comparing:
        from app.chat.intent_comparison import answer
        return answer(scope, info, gaps, header, unit, conversion)

    def value(index: int) -> str:
        if info.rows[index][-1] is None:
            return "暂无数据"
        ref = f"{info.alias}.r{index}.{column}"
        if conversion:
            try:
                render_cell(info.rows[index][-1], "pct", kind=info.kinds[-1])
            except RenderError:  # 极小的非零比率不能按 |pct 舍入成零。
                return f"[[v:{ref}]]（原始比率）"
        suffix = unit if unit in ("%", "‰") or unit.startswith("（") else f" {unit}".rstrip()
        return f"[[v:{ref}{conversion}]]{suffix}"

    if scope.get("metric_group"):
        from app.chat import intent_breakdown
        return intent_breakdown.answer(scope, info, snap, header, value)
    if parts == 1:
        return f"{header}为 {value(0)}。"

    def bucket(day: date) -> date:
        if grain == "week":
            return day - timedelta(days=day.weekday())
        if grain in ("year", "quarter", "month"):
            size = {"year": 12, "quarter": 3, "month": 1}[grain]
            return day.replace(month=day.month - (day.month - 1) % size, day=1)
        return day

    lines = [header, "", "| 期间起点 | " + label + " |", "| --- | ---: |"]
    seen = set()
    for i, row in enumerate(info.rows):
        if len(row) != 2:
            return unverified
        axis = str(row[0])
        day, hour = axis, None
        if grain == "year":
            day = axis + "-01-01"
        elif grain == "quarter":
            quarter = re.fullmatch(r"(\d{4})-Q([1-4])", axis)
            if not quarter:
                return unverified
            day = f"{quarter[1]}-{int(quarter[2]) * 3 - 2:02d}-01"
        elif grain == "month":
            day = axis + "-01"
        elif grain == "hour":
            stamp = re.fullmatch(r"(\d{4}-\d{2}-\d{2})[ T]([01]\d|2[0-3]):00(?::00)?", axis)
            if not stamp:
                return unverified
            day, hour = stamp.groups()
        try:
            when = date.fromisoformat(day)
        except ValueError:
            return unverified
        key = (when, hour)
        if day != when.isoformat() or key in seen or when != bucket(when) or not bucket(first) <= when <= bucket(last):
            return unverified
        seen.add(key)
        missing = any(bucket(lo) <= when <= bucket(hi) for lo, hi in gaps)
        if missing:
            shown = "暂无数据" if grain in ("hour", "day") else "数据不完整"
        else:
            shown = value(i)
        # 年份单独出现时不能让裸数字绑定把它当作指标引用，渲染成「2,026」。
        if grain in ("year", "quarter"):
            axis = axis[:4] + "年" + axis[5:]
        lines.append(f"| {axis} | {shown} |")
    if len(seen) < period_count(first, last, grain):
        lines.extend(["", "部分时段未返回记录，未按零补齐。"])
    return "\n".join(lines)
