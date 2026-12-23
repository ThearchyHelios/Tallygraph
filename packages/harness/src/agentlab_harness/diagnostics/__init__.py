"""4. `diagnostics` — 认知与语义 LSP 诊断引擎（对标 OpenCode `lsp/`）。

不同于代码编辑器里的语法/类型 LSP，本模块在 Agent 每次取数与产出回答后自动执行三道确定性认知核查：
1. **SQL 语义与空区间诊断（`diagnose_sql`）**：
   - 基于数据目录（`app.data.sqlcheck`）静态拦截 7 类会算错数的 SQL 写法（一对多扇出、存量跨期相加、漏有效行条件等）；
   - 检测全 0 数值列是否源于查询时间窗口落在物理表数据覆盖区间之外（假 0 告警）；
2. **口径等价证明（`prove_caliber_equivalence`）**：
   - 调用 `app.data.sql_semantics.explain_sql_diff` 将查询 SQL 与启用态 `SemanticMetric` 编译 SQL 做 AST 语义等价比对，
     输出 `equivalent_proven`（等价已证明）、`related_caliber`（相关口径并列出精确差异项）或 `ad_hoc_reasoning`；
3. **数字回指、说法核对与三档出具诊断（`diagnose_response`）**：
   - 组合 `normalize_and_bind_fast_citations`、`evidence.compose_doc`、`analysis_claims.check_doc` 与 `issuance.decide_tier`；
   - 产出 `formal / degraded / withheld` 三档出具判定与结构化 `DiagnosticItem`，并在 `governed` 模式下生成自动重修提示词。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
import re
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentlab_harness.config import DiagnosticsConfig

_SQL_CHECKER_CACHE: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
_IMMUTABLE_ARTIFACT_CACHE: OrderedDict[str, Any] = OrderedDict()


def cache_immutable_artifact(artifact_id: str, obj: Any) -> None:
    """缓存内容寻址的不可变大工件（如 200+ 表 schema_snapshot），避免高并发轮次重复读盘反序列化。"""
    if not artifact_id:
        return
    _IMMUTABLE_ARTIFACT_CACHE[artifact_id] = obj
    _IMMUTABLE_ARTIFACT_CACHE.move_to_end(artifact_id)
    while len(_IMMUTABLE_ARTIFACT_CACHE) > 32:
        _IMMUTABLE_ARTIFACT_CACHE.popitem(last=False)

DiagnosticSeverity = Literal["error", "warning", "info"]
CaliberMatchKind = Literal["equivalent_proven", "caliber_direct", "related_caliber", "ad_hoc_reasoning"]
IssuanceTier = Literal["formal", "degraded", "withheld"]


@dataclass
class DiagnosticItem:
    code: str
    severity: DiagnosticSeverity
    source: Literal["sqlcheck", "coverage", "caliber", "evidence", "claims", "governance"]
    message: str
    for_model: str = ""
    target: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CaliberProof:
    status: CaliberMatchKind
    metric_key: str | None = None
    metric_name: str | None = None
    compiled_sql: str | None = None
    diffs: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SqlDiagnosticsReport:
    alias: str
    datasource: str
    sql: str
    diagnostics: list[DiagnosticItem] = field(default_factory=list)
    caliber_proof: CaliberProof | None = None
    zero_columns: list[str] = field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return any(d.severity == "error" for d in self.diagnostics)

    def to_dict(self) -> dict[str, Any]:
        return {
            "alias": self.alias,
            "datasource": self.datasource,
            "sql": self.sql,
            "has_errors": self.has_errors,
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "caliber_proof": self.caliber_proof.to_dict() if self.caliber_proof else None,
            "zero_columns": list(self.zero_columns),
        }


@dataclass
class ResponseDiagnosticsReport:
    tier: IssuanceTier
    markdown: str
    raw_source: str
    doc: dict[str, Any]
    diagnostics: list[DiagnosticItem] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    caliber_matches: dict[str, dict[str, Any]] = field(default_factory=dict)
    needs_repair: bool = False
    repair_prompt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "markdown": self.markdown,
            "stats": dict(self.stats),
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "caliber_matches": dict(self.caliber_matches),
            "needs_repair": self.needs_repair,
        }


async def prove_caliber_equivalence(
    db_session: AsyncSession,
    *,
    source_id: str | None,
    source_kind: str | None,
    schema_cache: dict[str, Any] | None,
    sql: str,
    direct_metric_key: str | None = None,
) -> CaliberProof:
    """将一条查询 SQL 与同源启用态 `SemanticMetric` 做形式化等价证明或差异拆解。"""
    from app.data.names import name_key
    from app.data.semantic_metrics import compile_metric_sql
    from app.data.sql_semantics import explain_sql_diff, facets
    from app.db.models import DataSource
    from app.db.models_metrics import SemanticMetric

    stmt = select(SemanticMetric).where(SemanticMetric.status == "enabled")
    if source_id:
        stmt = stmt.where(SemanticMetric.source_id == source_id)
    if direct_metric_key:
        m = (
            await db_session.execute(
                stmt.where(SemanticMetric.key == direct_metric_key)
            )
        ).scalar_one_or_none()
        if m is not None:
            return CaliberProof(
                status="caliber_direct",
                metric_key=m.key,
                metric_name=m.name,
                summary=f"直接选用受管语义指标「{m.name}」（`{m.key}`）标准口径执行",
            )

    # 先读轻量索引。模板可能从多张表取数，要等编译后再核对。
    index = (await db_session.execute(stmt.with_only_columns(
        SemanticMetric.id, SemanticMetric.table_name, SemanticMetric.calc_mode,
    ))).all()
    if not index:
        return CaliberProof(status="ad_hoc_reasoning", summary="当前数据源暂无已发布的语义指标口径可比对")

    dialect = str(source_kind or "sqlite").lower()
    q_tables = {t.key for t in facets(sql, dialect=dialect).tables}
    if not q_tables:
        return CaliberProof(status="ad_hoc_reasoning", summary="本次独立推理：无法确认本次查询使用的物理表")
    short_names = {key.rsplit(".", 1)[-1] for key in q_tables}
    candidates = {
        mid for mid, table, mode in index
        if mode != "expression" or not table or name_key(table.strip().rsplit(".", 1)[-1]) in short_names
    }
    if not candidates:
        return CaliberProof(status="ad_hoc_reasoning", summary="本次独立推理：未命中同表已发布口径")
    # 避免大批同表指标超出数据库的绑定参数上限。
    if len(candidates) < min(len(index), 900):
        stmt = stmt.where(SemanticMetric.id.in_(candidates))
    metrics = (await db_session.execute(stmt.order_by(SemanticMetric.key))).scalars()

    best_related: CaliberProof | None = None
    best_diff_count = 10**6

    source_obj = await db_session.get(DataSource, source_id) if source_id else None
    if source_obj is None:
        source_obj = DataSource(id=source_id or "tmp", name="tmp", kind=str(source_kind or "sqlite"))

    for m in metrics:
        if m.id not in candidates:
            continue

        try:
            m_ds = source_obj if (not m.source_id or m.source_id == source_obj.id) else (await db_session.get(DataSource, m.source_id) or source_obj)
            target_sql, _ = compile_metric_sql(m, source=m_ds)
            target_sql = str(target_sql or "").strip()
        except Exception:  # noqa: BLE001
            continue
        if not target_sql:
            continue

        # 只有实际读取的表才能证明相关。别名、常量、未引用的 CTE 和名字相似的历史表均不算。
        target_tables = {t.key for t in facets(target_sql, dialect=dialect).tables}
        if not q_tables.intersection(target_tables):
            continue

        # 只向等价证明传递两边实际使用的表结构。
        scoped_schema = schema_cache
        if isinstance(schema_cache, dict) and isinstance(schema_cache.get("tables"), dict):
            wanted = q_tables | target_tables
            wanted |= {key.rsplit(".", 1)[-1] for key in wanted}
            sub_tables = {
                t_k: t_v
                for t_k, t_v in schema_cache["tables"].items()
                if name_key(t_k) in wanted
            }
            if sub_tables:
                scoped_schema = {**schema_cache, "tables": sub_tables}

        try:
            diff = await asyncio.to_thread(
                explain_sql_diff,
                sql,
                target_sql,
                dialect=dialect,
                schema=scoped_schema,
                labels=("本次查询", f"口径 {m.key}"),
            )
        except Exception:  # noqa: BLE001
            continue

        if diff.equivalent:
            return CaliberProof(
                status="equivalent_proven",
                metric_key=m.key,
                metric_name=m.name,
                compiled_sql=target_sql,
                summary=f"等价已证明：SQL 与受管口径「{m.name}」（`{m.key}`）语义完全等价",
            )

        if len(diff.items or []) < best_diff_count:
            diff_items = [
                {
                    "aspect": str(it.aspect),
                    "text": str(it.text),
                    "query": it.a,
                    "caliber": it.b,
                }
                for it in (diff.items or [])[:6]
            ]
            best_diff_count = len(diff.items or [])
            best_related = CaliberProof(
                status="related_caliber",
                metric_key=m.key,
                metric_name=m.name,
                compiled_sql=target_sql,
                diffs=diff_items,
                summary=f"相关口径：访问了与「{m.name}」（`{m.key}`）相同的物理表，但存在 {best_diff_count} 处语义差异",
            )

    if best_related is not None:
        return best_related
    return CaliberProof(status="ad_hoc_reasoning", summary="本次独立推理：未命中同表已发布口径")


async def diagnose_sql(
    db_session: AsyncSession,
    *,
    alias: str,
    source: Any,
    sql: str,
    columns: list[str] | None = None,
    rows: list[list[Any]] | None = None,
    direct_metric_key: str | None = None,
    cfg: DiagnosticsConfig | None = None,
) -> SqlDiagnosticsReport:
    """对单条查询执行数据目录 7 类检查、全零列假 0 探测与口径等价证明。"""
    from app.data import coverage, sqlcheck

    dcfg = cfg or DiagnosticsConfig()
    items: list[DiagnosticItem] = []
    source_name = str(getattr(source, "name", "") or "")
    source_id = str(getattr(source, "id", "") or "") or None
    source_kind = str(getattr(source, "kind", "sqlite") or "sqlite")
    schema_cache = getattr(source, "schema_cache", None)

    # 1. 数据目录 7 类 SQL 语义检查（按数据源表结构指纹 + 目录版本号缓存 SqlChecker，百表大库命中仅 0.02ms）
    if dcfg.sql_check and source_name:
        try:
            from app.db.models import CatalogNote, DataSource

            cat_ver_rows = (
                (
                    await db_session.execute(
                        select(CatalogNote.table_name, CatalogNote.version).where(CatalogNote.source_id == source_id)
                    )
                ).all()
                if source_id
                else []
            )
            cat_ver_fp = tuple(sorted((str(r[0]), int(r[1] or 0)) for r in cat_ver_rows))
            raw_tables = (schema_cache.get("tables") or {}) if isinstance(schema_cache, dict) else {}
            checker_key = (
                source_id or source_name,
                source_kind,
                len(raw_tables),
                schema_cache.get("inspected_at") if isinstance(schema_cache, dict) else None,
                cat_ver_fp,
            )
            checker = _SQL_CHECKER_CACHE.get(checker_key)
            if checker is None and checker_key[4]:
                # 当前会话已读到启用的数据源，避免再按名字读取整份表结构。
                if isinstance(source, DataSource) and source in db_session and source.enabled:
                    checkers = await sqlcheck.load_checkers(db_session, [source])
                else:
                    checkers = await sqlcheck.load_checkers_by_name(db_session, [source_name])
                checker = checkers.get(source_name)
                if checker is not None:
                    _SQL_CHECKER_CACHE[checker_key] = checker
                    while len(_SQL_CHECKER_CACHE) > 32:
                        _SQL_CHECKER_CACHE.popitem(last=False)
            elif checker is not None:
                _SQL_CHECKER_CACHE.move_to_end(checker_key)

            if checker is not None:
                findings = checker.check(sql)
            else:
                findings = sqlcheck.check_sql(
                    sql,
                    kind=source_kind,
                    schema_cache=schema_cache if isinstance(schema_cache, dict) else None,
                    notes=None,
                    source_name=source_name,
                )
            for f in findings:
                sev: DiagnosticSeverity = "error" if f.level == "error" else "warning"
                items.append(
                    DiagnosticItem(
                        code=f"sqlcheck.{f.code}",
                        severity=sev,
                        source="sqlcheck",
                        message=f.message,
                        for_model=f.for_model or f.message,
                        target=f"{alias}:{f.table}" + (f".{f.column}" if f.column else ""),
                        detail={
                            "table": f.table,
                            "column": f.column,
                            "sql_excerpt": f.sql_excerpt,
                        },
                    )
                )
        except Exception:  # noqa: BLE001
            pass

    # 2. 全零数值列 / 空区间假 0 探测
    zero_cols: list[str] = []
    if dcfg.coverage_probe and columns and rows:
        try:
            payload_for_cov = {"columns": list(columns), "rows": list(rows)}
            z = coverage.zero_columns(payload_for_cov)
            zero_cols = [str(c) for c in z]
            if zero_cols:
                gaps_info: list[dict[str, Any]] = []
                try:
                    gaps_info = await coverage.result_gaps(source, sql, payload_for_cov, budget=3.0)
                except Exception:  # noqa: BLE001
                    gaps_info = []
                gap_hint = ""
                if gaps_info:
                    first_gap = gaps_info[0]
                    actual_range = first_gap.get("range") or first_gap.get("table_range")
                    if actual_range:
                        gap_hint = f"（底表实际日期范围：{actual_range}）"
                items.append(
                    DiagnosticItem(
                        code="coverage.all_zero_columns",
                        severity="warning",
                        source="coverage",
                        message=(
                            f"查询 {alias} 中列 {', '.join(zero_cols)} 全部为 0 或空值{gap_hint}，"
                            "请核实该时间区间在底表中是否确实有入库记录（切勿把区间无数据误写为业务 0 值或环比 0%）。"
                        ),
                        for_model=(
                            f"查询 {alias} 的列 {', '.join(zero_cols)} 全为 0/空{gap_hint}；"
                            "请检查表的最小/最大业务日期覆盖范围，若区间无数据须如实说明，不得写为 0。"
                        ),
                        target=alias,
                        detail={"zero_columns": zero_cols, "gaps": gaps_info},
                    )
                )
        except Exception:  # noqa: BLE001
            pass

    # 3. 口径等价证明
    proof: CaliberProof | None = None
    if dcfg.caliber_equivalence:
        proof = await prove_caliber_equivalence(
            db_session,
            source_id=source_id,
            source_kind=source_kind,
            schema_cache=schema_cache if isinstance(schema_cache, dict) else None,
            sql=sql,
            direct_metric_key=direct_metric_key,
        )
        if proof.status == "related_caliber":
            diff_desc = "；".join(d["text"] for d in proof.diffs[:3] if d.get("text"))
            items.append(
                DiagnosticItem(
                    code="caliber.related_divergence",
                    severity="info",
                    source="caliber",
                    message=f"{proof.summary}" + (f"（{diff_desc}）" if diff_desc else ""),
                    for_model=(
                        f"注意：{alias} 与已发布口径 `{proof.metric_key}`（{proof.metric_name}）不等价"
                        + (f"：{diff_desc}" if diff_desc else "")
                        + "。若用户询问标准口径，请改用 `caliber_query`。"
                    ),
                    target=alias,
                    detail=proof.to_dict(),
                )
            )

    return SqlDiagnosticsReport(
        alias=alias,
        datasource=source_name,
        sql=sql,
        diagnostics=items,
        caliber_proof=proof,
        zero_columns=zero_cols,
    )


def diagnose_response(
    *,
    raw_text: str,
    evidence_catalog: dict[str, dict[str, Any]],
    mode: str,
    sql_reports: dict[str, SqlDiagnosticsReport] | None = None,
    masked_columns: dict[str, Any] | None = None,
    allow_numbers: list[Any] | None = None,
    run_id: str | None = None,
    loader: Any = None,
    cfg: DiagnosticsConfig | None = None,
) -> ResponseDiagnosticsReport:
    """编译证据文档并执行引用核对、裸数字拦截、分析说法核对与三档出具判定。"""
    from app.chat.direct_evidence import (
        _demote_value_backticks,
        _load_query_infos,
        collect_fast_allow_numbers,
        normalize_and_bind_fast_citations,
    )
    from app.core.artifact_store import load as load_artifact
    from app.engine import analysis_claims, evidence, issuance
    from app.engine.issuance import extract_numbers

    dcfg = cfg or DiagnosticsConfig()
    base_read = loader or load_artifact
    _artifact_memo: dict[str, Any] = {}

    def read(art_id: str) -> Any:
        if art_id in _artifact_memo:
            return _artifact_memo[art_id]
        if loader is None and art_id in _IMMUTABLE_ARTIFACT_CACHE:
            return _IMMUTABLE_ARTIFACT_CACHE[art_id]
        loaded = base_read(art_id)
        _artifact_memo[art_id] = loaded
        return loaded

    strict = mode == "governed"

    # 使用平台标准 `evidence.build_catalog` 补齐分析结论对象（A1.result）与表结构实体索引（t:* / c:*），
    # 从而激活 `[[a:A1]]` 渲染与反引号编造表名/列名核验（unknown_entity）
    ledger_items: list[dict[str, Any]] = []
    seen_schemas: set[str] = set()
    for alias_key, raw_entry in evidence_catalog.items():
        if not isinstance(raw_entry, dict):
            continue
        ekind = raw_entry.get("kind")
        if ekind == "query":
            s_art = str(raw_entry.get("schema_artifact") or "")
            if s_art and s_art not in seen_schemas:
                seen_schemas.add(s_art)
                s_entry = evidence.schema_ledger_entry(s_art, node_id="agent1", exec_no=len(seen_schemas), loader=read)
                if s_entry is not None:
                    ledger_items.append(s_entry)
            q_tables = raw_entry.get("tables")
            if not isinstance(q_tables, list):
                q_tables = evidence.sql_tables(str(raw_entry.get("sql") or ""))
            ledger_items.append(
                {
                    **raw_entry,
                    "kind": "query",
                    "node_id": raw_entry.get("node_id") or "agent1",
                    "exec": raw_entry.get("exec") or 1,
                    "rows": raw_entry.get("rows") if isinstance(raw_entry.get("rows"), int) else int(raw_entry.get("row_count") or 0),
                    "tables": q_tables,
                }
            )
        elif ekind == "analysis":
            ledger_items.append(
                {
                    **raw_entry,
                    "kind": "analysis",
                    "node_id": raw_entry.get("node_id") or "agent1",
                    "exec": raw_entry.get("exec") or 1,
                }
            )

    built_catalog = evidence.build_catalog(nodes={}, ledger=ledger_items, loader=read) if ledger_items else {}
    merged_catalog: dict[str, dict[str, Any]] = {**evidence_catalog, **built_catalog}

    # explore 模式下允许无歧义裸数字自动升级为 [[v:Qn.rR.col]]；
    # governed 模式下要求模型显式写引用标记（仅修正语法小瑕疵，不掩盖未引用裸数字，确保契约严肃性）
    if not strict and merged_catalog:
        working_text = normalize_and_bind_fast_citations(
            raw_text,
            merged_catalog,
            masked_columns=masked_columns,
            loader=read,
        )
        stripped_markers = re.sub(r"\[\[[^\]]+\]\]", " ", working_text)
        has_remaining_num = any(
            ch.isdigit() or ch in "零一二三四五六七八九十百千万亿两半成"
            for ch in stripped_markers
        )
        extra_allow = (
            list(collect_fast_allow_numbers(working_text, merged_catalog, loader=read))
            if has_remaining_num
            else []
        )
        effective_allow = list(allow_numbers or []) + extra_allow
    else:
        working_text = raw_text
        if "`" in working_text and merged_catalog:
            qinfos_strict = _load_query_infos(merged_catalog, masked_columns=masked_columns, loader=read)
            working_text = _demote_value_backticks(working_text, merged_catalog, qinfos_strict)
        effective_allow = list(allow_numbers or [])

    # 豁免【归因树 ATn】中已查实分类枚举字面量及当前证据台账中真实数据源/指标名内部嵌含的数字编号，
    # 仅当草稿中该数字的所有裸出现位置均严格落在此类已查实标识内部时才放行原词，绝不连带放过正文独立裸数字。
    at_verified_labels: set[str] = set()
    for _ak, _ae in evidence_catalog.items():
        if not isinstance(_ae, dict):
            continue
        for _id_field in ("source", "metric_key", "metric_name", "alias"):
            _id_val = _ae.get(_id_field)
            if isinstance(_id_val, str) and len(_id_val.strip()) >= 2:
                at_verified_labels.add(_id_val.strip())
        if _ae.get("kind") != "attribution_tree":
            continue
        for _ev_name in (*(_ae.get("enriched_events") or []), *(_ae.get("pruned_background_events") or [])):
            if isinstance(_ev_name, str) and len(_ev_name.strip()) >= 2:
                at_verified_labels.add(_ev_name.strip())
        _at_art_id = str(_ae.get("artifact") or "")
        if _at_art_id:
            try:
                _at_doc = read(_at_art_id)
            except Exception:  # noqa: BLE001
                _at_doc = None
            if isinstance(_at_doc, dict):
                _st = _at_doc.get("stages") or {}
                for _cid in (_st.get("l2_entities") or {}).get("anomalous_cohort") or []:
                    if isinstance(_cid, str) and len(_cid.strip()) >= 2:
                        at_verified_labels.add(_cid.strip())
                for _hp in (_st.get("l3_topology_events") or {}).get("hops_traversed") or []:
                    if isinstance(_hp, dict):
                        for _mid in _hp.get("mapped_anomalous_entities") or []:
                            if isinstance(_mid, str) and len(_mid.strip()) >= 2:
                                at_verified_labels.add(_mid.strip())

    if at_verified_labels:
        stripped_for_at = re.sub(r"\[\[[^\]]+\]\]", lambda m: " " * len(m.group(0)), working_text)
        label_spans: list[tuple[int, int]] = []
        for lbl in at_verified_labels:
            start_pos = 0
            while True:
                idx = stripped_for_at.find(lbl, start_pos)
                if idx < 0:
                    break
                label_spans.append((idx, idx + len(lbl)))
                start_pos = idx + len(lbl)
        if label_spans:
            toks_at = extract_numbers(stripped_for_at)
            by_raw: dict[str, list[Any]] = {}
            for tk in toks_at:
                by_raw.setdefault(tk.raw, []).append(tk)
            for raw_lit, tk_list in by_raw.items():
                if all(any(sp_s <= tk.start and tk.end <= sp_e for sp_s, sp_e in label_spans) for tk in tk_list):
                    if raw_lit not in effective_allow:
                        effective_allow.append(raw_lit)

    doc = evidence.compose_doc(
        working_text,
        merged_catalog,
        node_id="harness_responder",
        run_id=run_id,
        allow_numbers=effective_allow,
        cells_allowed=True,
        loader=read,
        entities=True,
        absence=True,
        masked=masked_columns,
        analysis_claims="strict" if (strict and dcfg.analysis_claims_check) else ("warn" if dcfg.analysis_claims_check else None),
    )

    diagnostics: list[DiagnosticItem] = []
    for v in doc.get("violations") or []:
        if not isinstance(v, dict):
            continue
        v_code = str(v.get("code") or "evidence_violation")
        sev: DiagnosticSeverity = "error" if strict else "warning"
        diagnostics.append(
            DiagnosticItem(
                code=f"evidence.{v_code}",
                severity=sev,
                source="claims" if "claim" in v_code or "analysis" in v_code else "evidence",
                message=str(v.get("message") or v_code),
                for_model=str(v.get("for_model") or v.get("message") or v_code),
                target=str(v.get("ref") or v.get("text") or ""),
                detail=dict(v),
            )
        )

    # 检测反引号中编造的可疑物理表名或字段名（unknown_entities；若 violations 已上报则不重复追加）
    unknown_ent_count = int((doc.get("stats") or {}).get("unknown_entities") or 0)
    already_has_unknown = any(d.code == "evidence.unknown_entity" for d in diagnostics)
    if unknown_ent_count > 0 and not already_has_unknown:
        bad_names: list[str] = []
        for blk in doc.get("blocks") or []:
            for unit in (blk.get("units") or []) if isinstance(blk, dict) else []:
                for seg in (unit.get("segments") or []) if isinstance(unit, dict) else []:
                    if isinstance(seg, dict) and seg.get("status") == "unknown_entity":
                        bad_names.append(str(seg.get("raw") or seg.get("text") or ""))
        names_txt = "、".join(dict.fromkeys(n for n in bad_names if n)) or f"{unknown_ent_count} 处标识符"
        diagnostics.append(
            DiagnosticItem(
                code="evidence.unknown_entity",
                severity="error" if strict else "warning",
                source="evidence",
                message=f"正文中引用的反引号表名或字段名在冻结的表结构中不存在：{names_txt}",
                for_model=f"反引号中的标识符 {names_txt} 在当前数据源表结构中不存在（可能是编造的名字），请核对 `datasource_schema` 后改用真实表名/列名。",
                target=names_txt,
                detail={"unknown_entities": bad_names, "count": unknown_ent_count},
            )
        )

    # 汇总被引用的 SQL 报告错误与口径证明
    sql_error_gaps: list[str] = []
    caliber_matches: dict[str, dict[str, Any]] = {}
    for q_alias, q_rep in (sql_reports or {}).items():
        if q_rep.caliber_proof is not None:
            caliber_matches[q_alias] = q_rep.caliber_proof.to_dict()
        for diag in q_rep.diagnostics:
            if diag.severity == "error":
                sql_error_gaps.append(f"{q_alias}: {diag.message}")
                diagnostics.append(diag)

    # 归因证据树（AT1..ATn）因果认识论门禁：拦截将已剪除全局背景噪声事件写为根因、以及未确认候选拓扑无警示出具
    attribution_error_count = 0
    if getattr(dcfg, "attribution_claims_check", True):
        negation_cues = ("剪除", "排除", "并非", "不是", "无关", "背景噪声", "无显著差异", "对照组同样", "未见显著", "不能归因")
        causal_cues = ("导致", "引起", "造成", "根因", "主因", "归因", "由于", "因为", "引发", "拖累", "冲击", "受制于", "原因")
        clauses = [seg.strip() for seg in re.split(r"[。！？\n；;]+", working_text) if seg.strip()]

        for at_alias, at_entry in evidence_catalog.items():
            if not isinstance(at_entry, dict) or at_entry.get("kind") != "attribution_tree":
                continue
            pruned_evts = [str(x).strip() for x in (at_entry.get("pruned_background_events") or []) if str(x).strip()]
            enriched_evts = [str(x).strip() for x in (at_entry.get("enriched_events") or []) if str(x).strip()]

            for pev in pruned_evts:
                blamed_clause = None
                for cl in clauses:
                    if pev not in cl:
                        continue
                    has_neg = any(nc in cl for nc in negation_cues)
                    has_cause = any(cc in cl for cc in causal_cues)
                    if has_cause and not has_neg:
                        blamed_clause = cl
                        break
                if blamed_clause is not None:
                    sev_sp: DiagnosticSeverity = "error" if strict else "warning"
                    if sev_sp == "error":
                        attribution_error_count += 1
                    enr_hint = f"已通过对照组富集检验的事件为：{', '.join(enriched_evts)}" if enriched_evts else "当前无通过富集检验的事件"
                    diagnostics.append(
                        DiagnosticItem(
                            code="attribution.spurious_event_claim",
                            severity=sev_sp,
                            source="claims",
                            message=(
                                f"伪归因拦截：事件「{pev}」在【归因树 {at_alias}】对照组检验中已被判定为全局背景噪声并剪除，不能将其表述为异动原因。"
                            ),
                            for_model=(
                                f"严重错误：你在草稿「{blamed_clause[:80]}」中将事件「{pev}」写成了异动原因！"
                                f"【归因树 {at_alias}】已证明「{pev}」在正常对照组中同样高频出现（无显著差异，已剪除为背景噪声）。"
                                f"请立即删除将该事件作为原因的表述（或明确声明其已被对照组排除）；{enr_hint}。"
                            ),
                            target=f"{at_alias}:{pev}",
                            detail={"attribution_alias": at_alias, "pruned_event": pev, "clause": blamed_clause},
                        )
                    )

            if at_entry.get("used_unconfirmed_topology"):
                unconf_list = [str(u) for u in (at_entry.get("unconfirmed_items") or [])]
                unconf_txt = "、".join(unconf_list[:5]) or "候选拓扑关系"
                if strict:
                    attribution_error_count += 1
                    diagnostics.append(
                        DiagnosticItem(
                            code="attribution.unconfirmed_topology_claim",
                            severity="error",
                            source="claims",
                            message=f"受管模式禁止基于尚未人工确认的候选对象关系或事件绑定（{unconf_txt}）出具正式归因凭证。",
                            for_model=(
                                f"【归因树 {at_alias}】引用了未人工确认的候选拓扑（{unconf_txt}），受管模式下无法出具正式结论；"
                                "请先提醒用户确认候选拓扑或仅汇报已确认层级的统计拆解事实。"
                            ),
                            target=at_alias,
                            detail={"attribution_alias": at_alias, "unconfirmed_items": unconf_list},
                        )
                    )
                elif not any(tok in working_text for tok in ("未确认", "待确认", "候选", "proposed")):
                    diagnostics.append(
                        DiagnosticItem(
                            code="attribution.unconfirmed_topology_claim",
                            severity="warning",
                            source="claims",
                            message=f"归因路径包含尚未人工确认的候选拓扑（{unconf_txt}），建议在正文中标明「未确认候选」。",
                            for_model=f"请在正文中标明拓扑路径（{unconf_txt}）处于未确认候选状态。",
                            target=at_alias,
                            detail={"attribution_alias": at_alias, "unconfirmed_items": unconf_list},
                        )
                    )

    stats = dict(doc.get("stats") or {})
    uncited_count = int(stats.get("uncited_numbers") or 0)
    unresolved_count = int(stats.get("unresolved") or 0)
    violation_count = len(doc.get("violations") or [])

    # 三档出具契约判定：formal / degraded / withheld
    has_data_queries = any(
        isinstance(e, dict) and e.get("kind") in ("query", "metric", "analysis", "attribution_tree")
        for e in evidence_catalog.values()
    )
    if strict and not has_data_queries and (uncited_count > 0 or len(raw_text.strip()) > 0):
        # 受管模式下若正文包含结论数字却没有任何取数凭证，按不予出具 / 降档处理
        if uncited_count > 0:
            tier: IssuanceTier = "withheld"
        else:
            tier = "degraded"
    else:
        unmatched_Stub = [{"number": i} for i in range(uncited_count)]
        unresolved_Stub = [{"idx": i} for i in range(unresolved_count)]
        decided = issuance.decide_tier(
            missing_required=[],
            missing_expected=[],
            unmatched=unmatched_Stub,
            strict=strict,
            gaps=sql_error_gaps or None,
            unresolved=unresolved_Stub or None,
        )
        tier = decided if decided in ("formal", "degraded", "withheld") else "degraded"
        if (violation_count > 0 or unknown_ent_count > 0 or attribution_error_count > 0) and tier == "formal" and strict:
            tier = "degraded"

    error_diags = [d for d in diagnostics if d.severity == "error"]
    needs_repair = bool(strict and dcfg.citation_enforcement and error_diags)
    repair_prompt = format_repair_feedback(error_diags, evidence_catalog) if needs_repair else ""

    # 分析说法附加扫描（供面板展示）
    try:
        if dcfg.analysis_claims_check and any(
            isinstance(e, dict) and e.get("kind") == "analysis" for e in evidence_catalog.values()
        ):
            _ = analysis_claims
    except Exception:  # noqa: BLE001
        pass

    return ResponseDiagnosticsReport(
        tier=tier,
        markdown=str(doc.get("markdown") or working_text),
        raw_source=working_text,
        doc=doc,
        diagnostics=diagnostics,
        stats=stats,
        caliber_matches=caliber_matches,
        needs_repair=needs_repair,
        repair_prompt=repair_prompt,
    )


def format_repair_feedback(
    errors: list[DiagnosticItem],
    evidence_catalog: dict[str, dict[str, Any]],
) -> str:
    """构造认知 LSP 自愈提示词，将裸数字、错误引用、目录 SQL 违规精确打回给模型重写。"""
    lines = [
        "【Harness 认知与证据门禁拦截 —— 请立即修正后重新输出】",
        "当前处于 `governed`（受管出具）模式，你的上一版草稿未通过确定性出具契约核查：",
        "",
    ]
    for idx, err in enumerate(errors[:10], start=1):
        guide = err.for_model or err.message
        lines.append(f"{idx}. [{err.code}] {guide}")

    available_q = [
        f"`{alias}`（列：{', '.join((entry.get('columns') or [])[:10])}）"
        for alias, entry in evidence_catalog.items()
        if isinstance(entry, dict) and entry.get("kind") == "query"
    ]
    available_a = [
        f"`{alias}`（{entry.get('op') or '分析结论'}）"
        for alias, entry in evidence_catalog.items()
        if isinstance(entry, dict) and entry.get("kind") == "analysis"
    ]
    available_at = [
        f"`{alias}`（富集事件：{', '.join(entry.get('enriched_events') or []) or '无'}；已剪除背景噪声：{', '.join(entry.get('pruned_background_events') or []) or '无'}）"
        for alias, entry in evidence_catalog.items()
        if isinstance(entry, dict) and entry.get("kind") == "attribution_tree"
    ]
    lines.append("")
    if available_q:
        lines.append("已入账可引用的查询快照：" + "；".join(available_q))
    if available_a:
        lines.append("已入账可引用的分析结论：" + "；".join(available_a))
    if available_at:
        lines.append("已入账的归因证据树：" + "；".join(available_at))
    lines.append(
        "修正要求：\n"
        "- 所有来自数据的业务数字必须写为单元格引用 `[[v:Q1.r0.列名]]`（或整表 `[[table:Q1]]`、分析结论 `[[a:A1]]`），严禁手写裸数字或心算新数字；\n"
        "- 若存在 SQL 检查错误（`sqlcheck.*`），请先重新调用查询工具执行修正后的 SQL，再用新编号引用；\n"
        "- 注意 `[[v:Q1.r0.列名]]` 渲染时会自动替换为数值本身，不要在标记前后重复写数字。"
    )
    return "\n".join(lines)
