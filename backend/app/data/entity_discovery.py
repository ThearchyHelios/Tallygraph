"""后台主动发现候选标准业务实体任务（E2：扫描发现候选实体）。

扫描范围：
1. 所选已启用数据源的表结构（主键、外键、标识/属性/状态列）与数据目录（中文名、含义、非遮罩码值）；
2. 已发布与草稿口径工作流的入口参数（entry_fields / input 节点）及口径卡；
3. 可选挂载的业务文档或跨系统编码对照表（知识库 Document 或临时上传附件）。

铁律：
- 发现结果一律经 entity_patch.apply_entity_patch(..., mode="proposed") 写入，所有表列绑定与口径入参映射强制标记为
  status="proposed", source="ai"，绝不直接参与线上跨源穿透，也绝不覆盖人工已确认、已验证或已驳回的项。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import Mapping, Sequence
from datetime import timezone
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import describe_exception, first_line
from app.data import catalog, catalog_assistant, entities, entity_assistant, entity_docs, entity_patch, introspect, table_versions
from app.data.engine import masked_columns
from app.db.base import SessionLocal, utcnow
from app.db.models import DataSource, Workflow, WorkflowVersion
from app.db.models_ontology import EntityDiscoveryJob

logger = logging.getLogger(__name__)

OPEN_STATUSES = ("queued", "running")
NOTE_MAX = 1000
MAX_DOC_CHARS_IN_DISCOVERY = 28_000
MAX_SCHEMA_CHARS_IN_DISCOVERY = 36_000

DISCOVERY_BUSY_CODE = "discovery_job_busy"
DISCOVERY_FINISHED_CODE = "discovery_job_finished"

INTERRUPTED_ERROR = "服务重启，候选实体扫描中断"
JOB_FAILED_TEXT = "扫描候选实体失败：{reason}"

_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_ACTIVE_TASKS: dict[str, asyncio.Task[Any]] = {}
_CREATE_LOCK = asyncio.Lock()


class DiscoveryBusy(Exception):
    """已有正在排队或执行的候选实体扫描任务。"""


class DiscoveryFinished(Exception):
    """要取消的候选实体扫描任务已经结束。"""


class DiscoveryEmptyScope(ValueError):
    """扫描范围内没有任何可用的数据源表结构或业务文档。"""


DISCOVERY_SYSTEM_PROMPT = """你是 AgentLab 的「业务实体发现专家」。请根据给定的数据源表结构与数据目录、口径工作流入口参数以及业务文档/编码对照表，识别共用的「标准业务实体」（如产线、工厂、车间、仓库、门店、销售大区、渠道、客户等级、不良代码等），并输出增量操作 JSON。

硬性纪律：
1. 只输出一个合法 JSON 对象，格式为 {"operations": [...]}，不要输出任何额外解释文字。
2. 若输入包含多个数据源，优先发现在多源之间形成桥接的核心业务对象；若仅包含单个数据源，则发现在该源多张业务表、口径入口参数或业务文档之间共用的核心业务维度实体。纯技术自增流水主键不要提议为业务实体。
3. 表名、列名、数据源名、工作流 ID、参数名必须逐字取自输入材料，严禁编造不存在的字段。
4. 标着「[遮罩列]」的敏感字段严禁为其生成 upsert_member 编码映射；标着「已驳回」的历史绑定严禁重复提议。
5. 每条操作必须填写简明的中文 reason：
   - 来自文档或对照表的写「文档《文档名》写着：……」；
   - 来自表目录或字段语义对齐的写「目录语义对齐：……」。

operations 支持以下 7 种结构：
- {"op": "upsert_entity", "entity_key": "小写英文下划线标识（如 production_line）", "label": "中文名称", "description": "粒度与业务对齐说明", "aliases": ["同义词"], "reason": "依据"}
- {"op": "upsert_binding", "entity_key": "实体标识", "entity_label": "中文名称", "source_name": "数据源名称", "table_name": "物理表名", "column_name": "物理列名", "note": "字段角色备注", "reason": "依据"}
- {"op": "upsert_member", "entity_key": "实体标识", "entity_label": "中文名称", "value": "标准编码值", "label": "标准展示名", "aliases": ["别名"], "source_codes": {"数据源名称": "该源编码值"}, "reason": "依据"}
- {"op": "upsert_caliber_param", "entity_key": "实体标识", "entity_label": "中文名称", "workflow_id": "工作流ID", "card_id": "口径卡节点ID（可空串）", "param_name": "入口参数名", "note": "参数对齐说明", "reason": "依据"}
- {"op": "upsert_relation", "entity_key": "源实体标识（如 store）", "entity_label": "源实体中文名", "relation_type": "关系英文标识（如 supplied_by / belongs_to）", "target_entity_key": "目标实体标识（如 warehouse）", "target_entity_label": "目标实体中文名", "cardinality": "N:1 | 1:1 | 1:N | M:N", "join_source_name": "桥接数据源名", "join_table": "桥接物理表名", "from_column": "源实体列", "to_column": "目标实体列", "reason": "依据"}
- {"op": "upsert_event_binding", "entity_key": "实体标识", "entity_label": "中文名称", "name": "事件流中文名", "source_name": "数据源名称", "table_name": "离散事件表名", "entity_column": "关联实体列", "timestamp_column": "事件时间列", "event_type_column": "事件类型/故障码列", "severity_column": "等级列（可空串）", "detail_columns": ["非遮罩详情列"], "reason": "依据"}
- {"op": "upsert_metric_link", "metric_key": "主指标标识", "target_metric_key": "子因子或上游驱动指标标识", "kind": "factor | upstream_driver", "factor_role": "multiplier | numerator | denominator | addend | subtrahend | component", "entity_key": "跨源驱动对齐实体标识（upstream_driver 时填）", "lag_periods": 1, "reason": "依据"}
"""

DISCOVERY_USER_PROMPT = """请扫描以下数据源结构、口径参数与业务文档，提取候选标准业务实体及其跨源绑定与编码映射，输出 {{"operations": [...]}} JSON：

{body}
"""


def _iso(val: Any) -> str | None:
    if val is None or not hasattr(val, "isoformat"):
        return None
    if getattr(val, "tzinfo", None) is None:
        val = val.replace(tzinfo=timezone.utc)
    return val.isoformat()


def job_to_dict(row: EntityDiscoveryJob) -> dict[str, Any]:
    return {
        "id": row.id,
        "status": row.status,
        "source_ids": list(row.source_ids or []),
        "document_ids": list(row.document_ids or []),
        "attachment_ids": list(row.attachment_ids or []),
        "note": row.note or "",
        "phase": row.phase or "",
        "summary": dict(row.summary or {}),
        "error": row.error,
        "started_by": row.started_by,
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def parse_discovery_operations(raw_text: str) -> list[dict[str, Any]]:
    """从模型回复中提取 operations 列表。"""
    text = (raw_text or "").strip()
    if not text:
        return []
    m = _FENCE_RE.search(text)
    candidate = m.group(1).strip() if m else text
    if not candidate.startswith(("{", "[")):
        brace = candidate.find("{")
        bracket = candidate.find("[")
        starts = [i for i in (brace, bracket) if i >= 0]
        if starts:
            candidate = candidate[min(starts) :]
    try:
        parsed = json.loads(candidate)
    except ValueError:
        # 尝试截取最后一个匹配括号
        end_brace = candidate.rfind("}")
        if end_brace > 0:
            try:
                parsed = json.loads(candidate[: end_brace + 1])
            except ValueError:
                return []
        else:
            return []
    if isinstance(parsed, list):
        return [dict(x) for x in parsed if isinstance(x, Mapping)]
    if isinstance(parsed, Mapping):
        ops = parsed.get("operations")
        if isinstance(ops, list):
            return [dict(x) for x in ops if isinstance(x, Mapping)]
    return []


async def get_active_or_latest_job(session: AsyncSession) -> dict[str, Any]:
    active = (
        await session.execute(
            select(EntityDiscoveryJob)
            .where(EntityDiscoveryJob.status.in_(OPEN_STATUSES))
            .order_by(EntityDiscoveryJob.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    latest = (
        await session.execute(
            select(EntityDiscoveryJob)
            .order_by(EntityDiscoveryJob.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return {
        "job": job_to_dict(active) if active is not None else None,
        "latest": job_to_dict(latest) if latest is not None else None,
    }


async def get_job(session: AsyncSession, job_id: str) -> EntityDiscoveryJob | None:
    return await session.get(EntityDiscoveryJob, str(job_id or "").strip())


async def _build_discovery_prompt_body(
    session: AsyncSession,
    *,
    source_ids: Sequence[str],
    document_ids: Sequence[str],
    attachment_ids: Sequence[str],
    note: str,
) -> tuple[str, dict[str, Any]]:
    """返回 (prompt_body, 扫描范围量化统计)。"""
    stmt = select(DataSource).where(DataSource.enabled.is_(True)).order_by(DataSource.name)
    if source_ids:
        stmt = stmt.where(DataSource.id.in_(list(source_ids)))
    src_rows = list((await session.execute(stmt)).scalars())

    schema_blocks: list[str] = []
    valid_sources = 0
    source_names: list[str] = []
    tables_scanned = 0
    columns_scanned = 0
    for row in src_rows:
        try:
            resolved = await table_versions.resolve_source(session, row)
        except table_versions.SnapshotMissing:
            resolved = row
        tables = ((resolved.schema_cache or {}).get("tables") or {}) if isinstance(resolved.schema_cache, Mapping) else {}
        if not tables:
            continue
        valid_sources += 1
        source_names.append(row.name)
        opts = dict(row.options or {}) if isinstance(row.options, Mapping) else {}
        masked = {c.lower() for c in masked_columns(opts)}
        cat_entries = await catalog.read_catalog(session, resolved.id)
        t_lines = [f"### 数据源：{row.name}（{row.kind}）"]
        for tname, tmeta in list(tables.items())[:40]:
            if not isinstance(tmeta, Mapping):
                continue
            entry = cat_entries.get(tname)
            notes = entry.notes if entry else {}
            t_label_item = notes.get("label") if isinstance(notes.get("label"), Mapping) else {}
            t_label = str(t_label_item.get("value") or "") if t_label_item.get("status") != "rejected" else ""
            col_notes = notes.get("columns") if isinstance(notes.get("columns"), Mapping) else {}
            cols = introspect.table_columns(dict(tmeta))
            c_parts: list[str] = []
            for col in cols[:40]:
                cname = str(col.get("name") or "")
                is_masked = cname.lower() in masked or f"{tname.lower()}.{cname.lower()}" in masked
                cnote = col_notes.get(cname) if isinstance(cnote := col_notes.get(cname), Mapping) else {}
                measure = ""
                clabel = ""
                cmeaning = ""
                ccodes = ""
                if not is_masked and isinstance(cnote, Mapping):
                    mi = cnote.get("measure")
                    if isinstance(mi, Mapping) and mi.get("status") != "rejected":
                        measure = str(mi.get("value") or "")
                    # 跳过明显的纯度量浮点流量列，聚焦维度/标识/状态/外键或未分类列
                    if measure in ("flow", "stock", "ratio"):
                        continue
                    li = cnote.get("label")
                    if isinstance(li, Mapping) and li.get("status") != "rejected":
                        clabel = str(li.get("value") or "")
                    mgi = cnote.get("meaning")
                    if isinstance(mgi, Mapping) and mgi.get("status") != "rejected":
                        cmeaning = str(mgi.get("value") or "")
                    ci = cnote.get("codes")
                    if isinstance(ci, Mapping) and ci.get("status") != "rejected" and isinstance(ci.get("value"), Mapping):
                        pairs = [f"{k}={v}" for k, v in list(ci["value"].items())[:15]]
                        ccodes = f" 码值[{', '.join(pairs)}]" if pairs else ""
                comment = "" if is_masked else str(col.get("comment") or "")
                tags = [p for p in [clabel, cmeaning, comment] if p]
                pk_tag = "[PK]" if col.get("pk") else ""
                mask_tag = "[遮罩列]" if is_masked else ""
                c_parts.append(
                    f"  - {cname} ({col.get('type') or ''}){pk_tag}{mask_tag}"
                    + (f"：{' / '.join(tags)}" if tags else "")
                    + ccodes
                )
            if c_parts:
                tables_scanned += 1
                columns_scanned += len(c_parts)
                t_lines.append(f"- 表 {tname}" + (f"（{t_label}）" if t_label else "") + "\n" + "\n".join(c_parts))
        block = "\n".join(t_lines)
        schema_blocks.append(block)

    schema_text = "\n\n".join(schema_blocks)
    if len(schema_text) > MAX_SCHEMA_CHARS_IN_DISCOVERY:
        schema_text = schema_text[:MAX_SCHEMA_CHARS_IN_DISCOVERY] + "\n…（表结构摘要已截断）"

    allowed_sources: set[str] | None = (
        {x for r in src_rows for x in (r.id.lower(), r.name.lower())}
        if source_ids
        else None
    )

    wf_rows = list((await session.execute(select(Workflow))).scalars())
    ver_rows = list((await session.execute(select(WorkflowVersion).where(WorkflowVersion.published_at.is_not(None)))).scalars())
    workflows = entity_assistant._extract_wf_summary(wf_rows, ver_rows, allowed_sources=allowed_sources)
    wf_lines: list[str] = []
    if workflows:
        wf_lines.append("## 口径工作流与入口参数")
        for wf in workflows[:30]:
            ins = ", ".join(f"{i['name']}({i['label'] or i['type']})" for i in wf["inputs"])
            cds = ", ".join(f"{c['card_id']}[{'/'.join(c['metrics'])}]" for c in wf["cards"])
            wf_lines.append(f"- {wf['name']}（workflow_id={wf['workflow_id']}）｜入口参数：{ins}｜口径卡：{cds}")

    ent_rows = await entities.list_entities(session)
    ent_lines: list[str] = []
    if ent_rows:
        ent_lines.append("## 既有标准业务实体（请复用同域已有 entity_key 增补绑定，勿重提已驳回项）")
        other_keys: list[str] = []
        for erow in ent_rows[:60]:
            b_list = [b for b in (erow.bindings or []) if isinstance(b, Mapping)]
            if allowed_sources is not None and b_list:
                b_scoped = [
                    b for b in b_list
                    if str(b.get("source_name") or "").strip().lower() in allowed_sources
                    or str(b.get("source_id") or "").strip().lower() in allowed_sources
                ]
                if not b_scoped:
                    other_keys.append(f"{erow.key}({erow.label})")
                    continue
                b_list = b_scoped
            active_b = [f"{b.get('source_name')}.{b.get('table_name')}.{b.get('column_name')}" for b in b_list if b.get("status") != "rejected"]
            rej_b = [f"{b.get('source_name')}.{b.get('table_name')}.{b.get('column_name')}" for b in b_list if b.get("status") == "rejected"]
            line = f"- {erow.label}（entity_key={erow.key}）｜已有绑定：{', '.join(active_b) or '无'}"
            if rej_b:
                line += f"｜已驳回：{', '.join(rej_b)}"
            ent_lines.append(line)
        if other_keys:
            ent_lines.append(f"（其他未选定数据源已占用的实体标识：{', '.join(other_keys[:30])}）")

    bundles = await entity_docs.load_doc_bundles(session, attachment_ids=attachment_ids, document_ids=document_ids)
    doc_blocks: list[str] = []
    used_doc_chars = 0
    for bundle in bundles:
        piece_text = "\n\n".join(bundle.chunks)
        remain = MAX_DOC_CHARS_IN_DISCOVERY - used_doc_chars
        if remain <= 0:
            break
        clipped = piece_text[:remain]
        used_doc_chars += len(clipped)
        doc_blocks.append(f"### 文档《{bundle.title}》\n{clipped}")

    sections: list[str] = []
    if note.strip():
        sections.append(f"## 使用者补充的扫描重点\n{note.strip()}")
    if schema_text:
        sections.append(f"## 数据源与表目录\n{schema_text}")
    if wf_lines:
        sections.append("\n".join(wf_lines))
    if ent_lines:
        sections.append("\n".join(ent_lines))
    if doc_blocks:
        sections.append("## 业务文档与主数据对照表\n" + "\n\n".join(doc_blocks))

    scope_stats: dict[str, Any] = {
        "sources_scanned": valid_sources,
        "source_names": source_names,
        "tables_scanned": tables_scanned,
        "columns_scanned": columns_scanned,
        "workflows_scanned": len(workflows),
        "documents_scanned": len(bundles),
        "doc_titles": [b.title for b in bundles[:15]],
        "chunks_scanned": sum(len(b.chunks) for b in bundles),
    }
    return "\n\n".join(sections), scope_stats


async def create_job(
    session: AsyncSession,
    *,
    source_ids: Sequence[str] | None = None,
    document_ids: Sequence[str] | None = None,
    attachment_ids: Sequence[str] | None = None,
    note: str | None = None,
    actor: str | None = None,
) -> EntityDiscoveryJob:
    clean_note = (note or "").strip()
    if len(clean_note) > NOTE_MAX:
        raise ValueError(f"扫描补充说明最多 {NOTE_MAX} 字，当前 {len(clean_note)} 字")

    # 建任务前先校验起草模型可用性
    await catalog_assistant.resolve_model(session)

    async with _CREATE_LOCK:
        existing = (
            await session.execute(
                select(EntityDiscoveryJob).where(EntityDiscoveryJob.status.in_(OPEN_STATUSES)).limit(1)
            )
        ).scalar_one_or_none()
        if existing is not None:
            raise DiscoveryBusy("已有一个正在执行的候选实体扫描任务，请等待完成后再发起")

        clean_sources = list(dict.fromkeys(str(s).strip() for s in (source_ids or []) if str(s or "").strip()))
        clean_docs = list(dict.fromkeys(str(d).strip() for d in (document_ids or []) if str(d or "").strip()))
        clean_atts = list(dict.fromkeys(str(a).strip() for a in (attachment_ids or []) if str(a or "").strip()))

        prompt_body, scope_stats = await _build_discovery_prompt_body(
            session,
            source_ids=clean_sources,
            document_ids=clean_docs,
            attachment_ids=clean_atts,
            note=clean_note,
        )
        if scope_stats["sources_scanned"] == 0 and scope_stats["documents_scanned"] == 0 or not prompt_body.strip():
            raise DiscoveryEmptyScope("所选范围内没有已探查表结构的数据源或有效业务文档，请先探查表结构或添加文档")

        job = EntityDiscoveryJob(
            status="queued",
            source_ids=clean_sources,
            document_ids=clean_docs,
            attachment_ids=clean_atts,
            note=clean_note,
            phase="已加入扫描队列…",
            summary={
                **scope_stats,
                "step_index": 1,
                "step_total": 4,
                "progress_pct": 8,
            },
            started_by=actor,
        )
        session.add(job)
        await session.commit()
        await session.refresh(job)

        task = asyncio.create_task(_execute_job(job.id))
        _ACTIVE_TASKS[job.id] = task
        task.add_done_callback(lambda _t, jid=job.id: _ACTIVE_TASKS.pop(jid, None))
        return job


async def _flush_job_progress(job_id: str, *, phase: str, summary: Mapping[str, Any]) -> None:
    async with SessionLocal() as session:
        await session.execute(
            update(EntityDiscoveryJob)
            .where(EntityDiscoveryJob.id == job_id, EntityDiscoveryJob.status.in_(OPEN_STATUSES))
            .values(phase=phase, summary=dict(summary))
        )
        await session.commit()


async def _execute_job(job_id: str) -> None:
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.engine.state import message_text

    try:
        async with SessionLocal() as session:
            job = await session.get(EntityDiscoveryJob, job_id)
            if job is None or job.status not in OPEN_STATUSES:
                return
            job.status = "running"
            job.started_at = utcnow()
            base_summary = dict(job.summary or {})
            base_summary.update({"step_index": 1, "step_total": 4, "progress_pct": 18})
            job.summary = base_summary
            job.phase = "步骤 1/4：正在读取数据源表目录与口径参数…"
            await session.commit()

            prompt_body, scope_stats = await _build_discovery_prompt_body(
                session,
                source_ids=job.source_ids or [],
                document_ids=job.document_ids or [],
                attachment_ids=job.attachment_ids or [],
                note=job.note or "",
            )
            model, model_id = await catalog_assistant.resolve_model(session)
            doc_note = (
                f"、{scope_stats['documents_scanned']} 份文档（{scope_stats['chunks_scanned']} 段）"
                if scope_stats["documents_scanned"] > 0
                else ""
            )
            live_summary: dict[str, Any] = {
                **scope_stats,
                "model_id": model_id,
                "step_index": 3,
                "step_total": 4,
                "progress_pct": 38,
                "model_chars": 0,
                "ops_detected": 0,
                "candidate_keys": [],
            }
            job.summary = live_summary
            job.phase = (
                f"步骤 3/4：已汇总 {scope_stats['sources_scanned']} 个源（{scope_stats['tables_scanned']} 张表）{doc_note}，"
                "正在调用模型识别候选实体…"
            )
            await session.commit()

        msgs = [
            SystemMessage(content=DISCOVERY_SYSTEM_PROMPT),
            HumanMessage(content=DISCOVERY_USER_PROMPT.format(body=prompt_body)),
        ]

        first_token_seen = False
        call_started = time.monotonic()

        async def _thinking_heartbeat() -> None:
            nonlocal live_summary
            while not first_token_seen:
                await asyncio.sleep(2.0)
                if first_token_seen:
                    break
                waited = int(time.monotonic() - call_started)
                pct = min(52, 38 + waited // 2)
                live_summary = {
                    **live_summary,
                    "step_index": 3,
                    "step_total": 4,
                    "progress_pct": pct,
                }
                await _flush_job_progress(
                    job_id,
                    phase="步骤 3/4：模型正在深度分析表目录与业务关系，等待生成结果…",
                    summary=live_summary,
                )

        hb_task = asyncio.create_task(_thinking_heartbeat())
        try:
            if hasattr(model, "astream") and not getattr(model, "invoke_reply", ""):
                pieces: list[str] = []
                last_flush = time.monotonic()
                async for chunk in model.astream(msgs):
                    piece = message_text(chunk)
                    if piece:
                        first_token_seen = True
                        pieces.append(piece)
                    now_mono = time.monotonic()
                    if now_mono - last_flush >= 0.8 and pieces:
                        last_flush = now_mono
                        so_far = "".join(pieces)
                        op_count = len(re.findall(r'"op"\s*:', so_far))
                        found_keys = list(dict.fromkeys(re.findall(r'"entity_key"\s*:\s*"([a-z][a-z0-9_]{0,63})"', so_far)))
                        pct = min(86, 53 + min(33, len(so_far) // 80))
                        live_summary = {
                            **live_summary,
                            "step_index": 3,
                            "step_total": 4,
                            "progress_pct": pct,
                            "model_chars": len(so_far),
                            "ops_detected": op_count,
                            "candidate_keys": found_keys[:15],
                        }
                        phase_txt = (
                            f"步骤 3/4：模型正在识别候选实体（已识别 {op_count} 项操作，输出 {len(so_far)} 字）…"
                            if op_count > 0
                            else f"步骤 3/4：模型正在流式输出候选结果（已输出 {len(so_far)} 字）…"
                        )
                        await _flush_job_progress(job_id, phase=phase_txt, summary=live_summary)
                raw_text = "".join(pieces)
            else:
                reply = await model.ainvoke(msgs)
                first_token_seen = True
                raw_text = message_text(reply)
        finally:
            first_token_seen = True
            hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await hb_task

        ops = parse_discovery_operations(raw_text)
        if not ops:
            async with SessionLocal() as heur_session:
                job_check = await heur_session.get(EntityDiscoveryJob, job_id)
                ops = await discover_heuristic_topology_operations(
                    heur_session,
                    source_ids=(job_check.source_ids if job_check else None) or None,
                )
        found_keys_final = list(
            dict.fromkeys(
                str(op.get("entity_key") or op.get("metric_key") or "").strip().lower()
                for op in ops
                if isinstance(op, Mapping) and str(op.get("entity_key") or op.get("metric_key") or "").strip()
            )
        )

        async with SessionLocal() as session:
            job = await session.get(EntityDiscoveryJob, job_id)
            if job is None or job.status == "cancelled":
                return
            job.phase = f"步骤 4/4：正在核验 {len(ops)} 项候选的表列真实性并写入待确认列表…"
            job.summary = {
                **live_summary,
                "step_index": 4,
                "step_total": 4,
                "progress_pct": 90,
                "model_chars": len(raw_text),
                "ops_detected": len(ops),
                "candidate_keys": found_keys_final[:15],
            }
            await session.commit()

            if ops:
                applied = await entity_patch.apply_entity_patch(
                    session,
                    ops,
                    mode="proposed",
                    actor=job.started_by,
                )
            else:
                applied = {
                    "applied_count": 0,
                    "created_entities": 0,
                    "updated_entities": 0,
                    "bindings_changed": 0,
                    "caliber_params_changed": 0,
                    "members_changed": 0,
                    "entities": [],
                    "problems": [],
                }
            touched_entities = [
                {"id": e["id"], "key": e["key"], "label": e["label"]}
                for e in (applied.get("entities") or [])[:30]
                if isinstance(e, Mapping) and e.get("id") and e.get("key")
            ]
            problems = [str(p) for p in (applied.get("problems") or [])]
            job.status = "succeeded"
            job.phase = "扫描完成"
            job.finished_at = utcnow()
            job.summary = {
                **scope_stats,
                "model_id": model_id,
                "step_index": 4,
                "step_total": 4,
                "progress_pct": 100,
                "model_chars": len(raw_text),
                "ops_detected": len(ops),
                "candidate_keys": found_keys_final[:15],
                "applied_count": applied["applied_count"],
                "created_entities": applied["created_entities"],
                "updated_entities": applied["updated_entities"],
                "proposed_bindings": applied["bindings_changed"],
                "proposed_params": applied["caliber_params_changed"],
                "added_members": applied["members_changed"],
                "proposed_relations": applied.get("relations_changed", 0),
                "proposed_events": applied.get("event_bindings_changed", 0),
                "proposed_metric_links": applied.get("metric_links_changed", 0),
                "skipped_count": len(problems),
                "skipped_reasons": problems[:15],
                "touched_entities": touched_entities,
            }
            await session.commit()
    except asyncio.CancelledError:
        async with SessionLocal() as session:
            job = await session.get(EntityDiscoveryJob, job_id)
            if job is not None and job.status in OPEN_STATUSES:
                job.status = "cancelled"
                job.phase = "已停止扫描"
                job.finished_at = utcnow()
                await session.commit()
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("候选实体扫描任务 %s 失败", job_id)
        async with SessionLocal() as session:
            job = await session.get(EntityDiscoveryJob, job_id)
            if job is not None and job.status in OPEN_STATUSES:
                job.status = "failed"
                job.phase = "扫描失败"
                job.error = JOB_FAILED_TEXT.format(reason=first_line(exc) or describe_exception(exc))
                job.finished_at = utcnow()
                await session.commit()


async def cancel_job(session: AsyncSession, job_id: str) -> EntityDiscoveryJob:
    job = await session.get(EntityDiscoveryJob, str(job_id or "").strip())
    if job is None:
        raise LookupError("候选实体扫描任务不存在")
    if job.status not in OPEN_STATUSES:
        raise DiscoveryFinished("该候选实体扫描任务已经结束")
    task = _ACTIVE_TASKS.get(job.id)
    if task is not None and not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
    await session.refresh(job)
    if job.status in OPEN_STATUSES:
        job.status = "cancelled"
        job.phase = "已停止扫描"
        job.finished_at = utcnow()
        await session.commit()
        await session.refresh(job)
    return job


async def startup(*, live: Any = None) -> int:
    """服务启动或清理孤儿任务时，将上次残留的未结束扫描任务标为 interrupted。"""
    _ = live
    running_ids = set(_ACTIVE_TASKS.keys())
    async with SessionLocal() as session:
        rows = list(
            (
                await session.execute(
                    select(EntityDiscoveryJob.id).where(EntityDiscoveryJob.status.in_(OPEN_STATUSES))
                )
            ).scalars()
        )
        stale_ids = [jid for jid in rows if jid not in running_ids]
        if stale_ids:
            await session.execute(
                update(EntityDiscoveryJob)
                .where(EntityDiscoveryJob.id.in_(stale_ids), EntityDiscoveryJob.status.in_(OPEN_STATUSES))
                .values(
                    status="interrupted",
                    phase="扫描中断",
                    error=INTERRUPTED_ERROR,
                    finished_at=utcnow(),
                )
            )
            await session.commit()
        return len(stale_ids)


async def shutdown() -> None:
    """服务关停时取消进程内正在执行的扫描任务并标为 interrupted。"""
    tasks = list(_ACTIVE_TASKS.values())
    for task in tasks:
        if not task.done():
            task.cancel()
    for task in tasks:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
    await startup()


# --------------------------------------------------------------------------
# 确定性拓扑启发式扫描 + 模型增强发现（支持无在线模型配置下的离线发现与实测探针）
# --------------------------------------------------------------------------

_GENERIC_SURROGATE_COLS = frozenset({
    "id", "row_id", "event_id", "log_id", "txn_id", "order_id", "record_id", "trace_id", "seq_id", "uuid",
})
_TIME_COL_HINTS = ("timestamp", "event_time", "occurred_at", "created_at", "alert_time", "log_time", "event_date", "dt", "ts", "date", "time")
_EVENT_TYPE_COL_HINTS = (
    "event_type", "event_code", "alert_type", "alert_code", "incident_type", "incident_code",
    "change_type", "action_type", "fault_code", "fault_type", "error_code", "campaign_type", "op_type",
)
_SEVERITY_COL_HINTS = ("severity", "alert_level", "level", "priority", "grade")
_EVENT_TABLE_HINTS = ("event", "alert", "incident", "alarm", "outage", "change", "fault", "ticket", "audit", "ops_", "log")


def _looks_like_time_col(cname: str, ctype: str) -> bool:
    cl = cname.strip().lower()
    tl = ctype.strip().lower()
    if any(k in tl for k in ("timestamp", "datetime", "date")):
        return True
    return cl in ("dt", "ts", "date", "event_date", "stat_date") or cl.endswith(("_at", "_time", "_ts", "_date"))


def _match_col_to_entity(
    cname: str,
    *,
    source_name: str,
    table_name: str,
    bound_lookup: Mapping[tuple[str, str, str], str],
    entity_tokens: Mapping[str, set[str]],
) -> str | None:
    cl = cname.strip().lower()
    if cl in _GENERIC_SURROGATE_COLS:
        return None
    exact = bound_lookup.get((source_name.lower(), table_name.lower(), cl))
    if exact:
        return exact
    stem = re.sub(r"_(id|code|key|no)$", "", cl)
    for ekey, tokens in entity_tokens.items():
        if cl in tokens or (stem != cl and stem in tokens):
            return ekey
    return None


async def discover_heuristic_topology_operations(
    session: AsyncSession,
    *,
    source_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """基于物理表结构、实体绑定字典与指标算术闭合的确定性候选拓扑扫描（输出一律交由 mode='proposed' 探针落库）。"""
    from itertools import combinations

    from app.data import ontology_probe
    from app.data.engine import run_query
    from app.data.semantic_metrics import compile_metric_sql, list_metrics

    stmt = select(DataSource).where(DataSource.enabled.is_(True)).order_by(DataSource.name)
    if source_ids:
        clean_sids = [str(s).strip() for s in source_ids if str(s or "").strip()]
        if clean_sids:
            stmt = stmt.where(DataSource.id.in_(clean_sids))
    src_rows = list((await session.execute(stmt)).scalars())
    all_entities = await entities.list_entities(session)
    all_metrics = await list_metrics(session, status="enabled")

    ops: list[dict[str, Any]] = []
    bound_lookup: dict[tuple[str, str, str], str] = {}
    entity_labels: dict[str, str] = {}
    entity_tokens: dict[str, set[str]] = {}

    for ent in all_entities:
        ek = ent.key.strip().lower()
        entity_labels[ek] = ent.label or ek
        toks = {ek, f"{ek}_id", f"{ek}_code", f"{ek}_key"}
        if ek == "warehouse":
            toks.update({"wh", "wh_id", "wh_code"})
        elif ek == "store":
            toks.update({"shop", "shop_id", "shop_code", "store_code"})
        for al in ent.aliases or []:
            al_s = str(al or "").strip().lower()
            if re.match(r"^[a-z][a-z0-9_]{1,32}$", al_s):
                toks.update({al_s, f"{al_s}_id", f"{al_s}_code"})
        entity_tokens[ek] = toks
        for b in ent.bindings or []:
            if isinstance(b, Mapping) and b.get("status") != "rejected":
                bound_lookup[(
                    str(b.get("source_name") or "").lower(),
                    str(b.get("table_name") or "").lower(),
                    str(b.get("column_name") or "").lower(),
                )] = ek

    # 同时从指标维度中吸收已声明的 entity_key，或自动补齐缺失的标准维度实体
    for m in all_metrics:
        for d in m.dimensions or []:
            if not isinstance(d, Mapping):
                continue
            col = str(d.get("column") or "").strip().lower()
            ek = str(d.get("entity_key") or "").strip().lower()
            if not ek and col.endswith(("_id", "_code")) and col not in _GENERIC_SURROGATE_COLS:
                cand = re.sub(r"_(id|code)$", "", col)
                if re.match(r"^[a-z][a-z0-9_]{1,40}$", cand):
                    ek = cand
            if ek and ek not in entity_tokens:
                lbl = str(d.get("label") or ek).strip() or ek
                entity_labels[ek] = lbl
                toks = {ek, f"{ek}_id", f"{ek}_code"}
                if ek == "warehouse":
                    toks.update({"wh", "wh_id", "wh_code"})
                entity_tokens[ek] = toks
                ops.append({
                    "op": "upsert_entity",
                    "entity_key": ek,
                    "label": lbl,
                    "description": f"由指标「{m.name}」维度自动识别的标准业务实体",
                    "reason": f"目录语义对齐：指标「{m.name}」包含维度列 {col}",
                })

    # 若跨表多次出现明显的实体外键列（如 warehouse_id / supplier_id / store_id）且尚未建实体，也自动补齐候选实体
    col_occurrences: dict[str, list[tuple[str, str, str]]] = {}
    resolved_sources: list[tuple[DataSource, Mapping[str, Any], set[str]]] = []
    for row in src_rows:
        try:
            resolved = await table_versions.resolve_source(session, row)
        except table_versions.SnapshotMissing:
            resolved = row
        tables = ((resolved.schema_cache or {}).get("tables") or {}) if isinstance(resolved.schema_cache, Mapping) else {}
        if not tables:
            continue
        opts = dict(row.options or {}) if isinstance(row.options, Mapping) else {}
        masked_set = {c.strip().lower() for c in masked_columns(opts)}
        resolved_sources.append((resolved, tables, masked_set))
        for tname, tmeta in tables.items():
            if not isinstance(tmeta, Mapping):
                continue
            for col in introspect.table_columns(dict(tmeta)):
                cname = str(col.get("name") or "").strip()
                cl = cname.lower()
                if cl in _GENERIC_SURROGATE_COLS or not cl.endswith(("_id", "_code")):
                    continue
                if cl in masked_set or f"{tname.lower()}.{cl}" in masked_set:
                    continue
                stem = re.sub(r"_(id|code)$", "", cl)
                if stem in ("wh",):
                    stem = "warehouse"
                if re.match(r"^[a-z][a-z0-9_]{1,40}$", stem):
                    col_occurrences.setdefault(stem, []).append((row.name, tname, cname))

    for stem, occs in col_occurrences.items():
        has_dim_tbl = any(t.lower().startswith("dim_") or stem in t.lower() for _, t, _ in occs)
        if stem not in entity_tokens and (len(occs) >= 2 or has_dim_tbl):
            lbl_map = {
                "store": "门店",
                "warehouse": "履约仓",
                "supplier": "供货方",
                "channel": "渠道",
                "region": "大区",
                "campaign": "营销活动",
                "terminal": "终端设备",
            }
            lbl = lbl_map.get(stem, stem)
            entity_labels[stem] = lbl
            toks = {stem, f"{stem}_id", f"{stem}_code"}
            if stem == "warehouse":
                toks.update({"wh", "wh_id", "wh_code"})
            entity_tokens[stem] = toks
            ops.append({
                "op": "upsert_entity",
                "entity_key": stem,
                "label": lbl,
                "description": f"跨表共用的「{lbl}」业务对象标识",
                "reason": f"目录语义对齐：在 {len(occs)} 处表列中检测到共用标识 {stem}",
            })

    # 1. 扫描物理表：补齐实体列绑定、对象间拓扑关系（upsert_relation）与离散事件表（upsert_event_binding）
    discovered_relations: list[tuple[str, str]] = []
    seen_rel_pairs: set[tuple[str, str, str, str]] = set()

    for ds, tables, masked_set in resolved_sources:
        # 先按 dim_* / map / bridge 优先排序，避免优先把事实流水表当成桥接维表
        ordered_tables = sorted(
            tables.items(),
            key=lambda kv: (
                0 if kv[0].lower().startswith(("dim_", "bridge_", "rel_", "map_")) or "_map" in kv[0].lower() else 1,
                kv[0].lower(),
            ),
        )
        for tname, tmeta in ordered_tables:
            if not isinstance(tmeta, Mapping):
                continue
            cols = introspect.table_columns(dict(tmeta))
            tl = tname.lower()
            is_event_like_table = any(h in tl for h in _EVENT_TABLE_HINTS)

            matched_entities_in_table: list[tuple[str, str, bool]] = []
            time_cols: list[str] = []
            event_type_cols: list[str] = []
            severity_cols: list[str] = []
            detail_cols: list[str] = []

            for col in cols:
                cname = str(col.get("name") or "").strip()
                ctype = str(col.get("type") or "").strip()
                cl = cname.lower()
                is_masked = cl in masked_set or f"{tl}.{cl}" in masked_set
                if is_masked:
                    continue
                ek = _match_col_to_entity(
                    cname,
                    source_name=ds.name,
                    table_name=tname,
                    bound_lookup=bound_lookup,
                    entity_tokens=entity_tokens,
                )
                if ek:
                    is_pk = bool(col.get("pk")) or tl in (f"dim_{ek}", f"dim_{ek}s", ek, f"{ek}s") and cl.startswith(ek)
                    matched_entities_in_table.append((ek, cname, is_pk))
                    if (ds.name.lower(), tl, cl) not in bound_lookup:
                        ops.append({
                            "op": "upsert_binding",
                            "entity_key": ek,
                            "entity_label": entity_labels.get(ek, ek),
                            "source_name": ds.name,
                            "table_name": tname,
                            "column_name": cname,
                            "note": "自动识别的对象关联键",
                            "reason": f"目录语义对齐：表 {ds.name}.{tname} 字段 {cname} 对应实体「{entity_labels.get(ek, ek)}」",
                        })
                        bound_lookup[(ds.name.lower(), tl, cl)] = ek
                    continue

                if _looks_like_time_col(cname, ctype):
                    time_cols.append(cname)
                elif cl in _EVENT_TYPE_COL_HINTS or cl.endswith(("_event_type", "_alert_code", "_fault_code")):
                    event_type_cols.append(cname)
                elif cl in _SEVERITY_COL_HINTS:
                    severity_cols.append(cname)
                elif cl not in _GENERIC_SURROGATE_COLS and len(detail_cols) < 4:
                    detail_cols.append(cname)

            # 识别离散事件流绑定（时间列 + 实体列 + 事件类型列）
            if time_cols and event_type_cols and matched_entities_in_table and (is_event_like_table or event_type_cols):
                t_col = sorted(
                    time_cols,
                    key=lambda c: next((i for i, h in enumerate(_TIME_COL_HINTS) if h in c.lower()), 99),
                )[0]
                ev_col = event_type_cols[0]
                sev_col = severity_cols[0] if severity_cols else ""
                for ek, ecol, _ in matched_entities_in_table:
                    ops.append({
                        "op": "upsert_event_binding",
                        "entity_key": ek,
                        "entity_label": entity_labels.get(ek, ek),
                        "name": f"{entity_labels.get(ek, ek)}事件流（{tname}）",
                        "source_name": ds.name,
                        "table_name": tname,
                        "entity_column": ecol,
                        "timestamp_column": t_col,
                        "event_type_column": ev_col,
                        "severity_column": sev_col,
                        "detail_columns": detail_cols,
                        "reason": f"目录语义对齐：表 {ds.name}.{tname} 具备时间戳列 {t_col}、实体列 {ecol} 与事件分类列 {ev_col}",
                    })

            # 识别对象间拓扑关系边（同一维表或映射表内出现 2 个不同实体键，排除纯事件流水表）
            distinct_ents: list[tuple[str, str, bool]] = []
            seen_ek_in_tbl: set[str] = set()
            for ek, cname, is_pk in matched_entities_in_table:
                if ek not in seen_ek_in_tbl:
                    seen_ek_in_tbl.add(ek)
                    distinct_ents.append((ek, cname, is_pk))

            is_dim_or_bridge = (
                tl.startswith(("dim_", "bridge_", "rel_", "map_"))
                or any(tag in tl for tag in ("_map", "_bridge", "_rel", "_assign", "_campaign"))
                or (not is_event_like_table and not time_cols)
            )
            if len(distinct_ents) >= 2 and is_dim_or_bridge:
                # 优先以 PK 所在实体为源实体（如 dim_stores.store_id -> warehouse_id）
                distinct_ents.sort(key=lambda x: (0 if x[2] else 1))
                from_ek, from_col, _ = distinct_ents[0]
                for to_ek, to_col, _ in distinct_ents[1:]:
                    pair_sig = (from_ek, to_ek)
                    if any(p[:2] == pair_sig for p in seen_rel_pairs):
                        continue
                    seen_rel_pairs.add((from_ek, to_ek, ds.name.lower(), tl))
                    discovered_relations.append((from_ek, to_ek))
                    rel_type = (
                        "supplied_by"
                        if to_ek in ("warehouse", "supplier")
                        else ("belongs_to" if to_ek in ("region", "channel", "factory") else "associated_with")
                    )
                    ops.append({
                        "op": "upsert_relation",
                        "entity_key": from_ek,
                        "entity_label": entity_labels.get(from_ek, from_ek),
                        "relation_type": rel_type,
                        "target_entity_key": to_ek,
                        "target_entity_label": entity_labels.get(to_ek, to_ek),
                        "cardinality": "N:1",
                        "join_source_name": ds.name,
                        "join_table": tname,
                        "from_column": from_col,
                        "to_column": to_col,
                        "reason": f"目录语义对齐：表 {ds.name}.{tname} 同时包含 {from_col}（{from_ek}）与 {to_col}（{to_ek}）关联键",
                    })

    # 2. 扫描语义指标之间的构成因子（factor）与跨实体上游驱动（upstream_driver）
    ds_by_id = {ds.id: ds for ds, _, _ in resolved_sources}
    scalar_cache: dict[str, float | None] = {}
    for m in all_metrics:
        ds = ds_by_id.get(m.source_id)
        if ds is None:
            continue
        try:
            sql, _ = compile_metric_sql(m, source=ds, entities=(), group_by_date=False, group_by=[], limit=5)
            qres = await run_query(ds, sql, limits=ontology_probe.PROBE_LIMITS)
            val = float(qres.rows[0][-1]) if qres.rows and qres.rows[0] and qres.rows[0][-1] is not None else None
        except Exception:  # noqa: BLE001
            val = None
        scalar_cache[m.key] = val

    factor_adj: dict[str, set[str]] = {}
    for m in all_metrics:
        for lk in getattr(m, "links", None) or []:
            if isinstance(lk, Mapping) and lk.get("kind") == "factor" and lk.get("status") != "rejected":
                tgt = str(lk.get("target_metric_key") or "").strip().lower()
                if tgt:
                    factor_adj.setdefault(m.key.lower(), set()).add(tgt)

    def _creates_factor_cycle(src_k: str, dst_keys: Sequence[str]) -> bool:
        s_low = src_k.lower()
        for dk in dst_keys:
            d_low = dk.lower()
            if d_low == s_low:
                return True
            stack = [d_low]
            visited: set[str] = set()
            while stack:
                cur = stack.pop()
                if cur == s_low:
                    return True
                if cur in visited:
                    continue
                visited.add(cur)
                stack.extend(factor_adj.get(cur, ()))
        return False

    by_table: dict[tuple[str, str], list[Any]] = {}
    for m in all_metrics:
        if m.source_id and m.table_name:
            by_table.setdefault((m.source_id, m.table_name.lower()), []).append(m)

    for (_sid, _tbl), siblings in by_table.items():
        if len(siblings) < 3:
            continue
        ordered_siblings = sorted(
            siblings,
            key=lambda x: (1 if "/" in str(x.sql_expression or "") else 0, -(abs(scalar_cache.get(x.key) or 0.0))),
        )
        for parent in ordered_siblings:
            if any(isinstance(lk, Mapping) and lk.get("kind") == "factor" for lk in (getattr(parent, "links", None) or [])):
                continue
            pval = scalar_cache.get(parent.key)
            if pval is None or abs(pval) <= 1e-12:
                continue
            others = [s for s in ordered_siblings if s.key != parent.key and scalar_cache.get(s.key) not in (None, 0.0)]
            matched_factors: list[tuple[Any, str, dict[str, Any]]] = []
            parent_is_ratio = "/" in str(parent.sql_expression or "")

            # 先尝试 2~3 因子乘积闭合（如 GMV = UV * CVR * AOV）
            if not parent_is_ratio:
                for r_len in (3, 2):
                    if len(others) < r_len or matched_factors:
                        continue
                    for combo in combinations(others, r_len):
                        # 排除恒为 1 的退化项或形成有向环的组合
                        if any(abs((scalar_cache[c.key] or 0.0) - 1.0) < 1e-9 for c in combo):
                            continue
                        if _creates_factor_cycle(parent.key, [c.key for c in combo]):
                            continue
                        ev = ontology_probe.evaluate_factor_closure(
                            pval,
                            [("multiplier", scalar_cache[c.key]) for c in combo],
                        )
                        if ev.get("closed"):
                            matched_factors = [(c, "multiplier", ev) for c in combo]
                            break

            # 再对比率型指标尝试比率闭合（如 CVR = paid_orders / visitor_uv）
            if not matched_factors and parent_is_ratio and len(others) >= 2:
                for num_m, den_m in combinations(others, 2):
                    for a_m, b_m in ((num_m, den_m), (den_m, num_m)):
                        if _creates_factor_cycle(parent.key, [a_m.key, b_m.key]):
                            continue
                        ev = ontology_probe.evaluate_factor_closure(
                            pval,
                            [("numerator", scalar_cache[a_m.key]), ("denominator", scalar_cache[b_m.key])],
                        )
                        if ev.get("closed"):
                            matched_factors = [(a_m, "numerator", ev), (b_m, "denominator", ev)]
                            break
                    if matched_factors:
                        break

            for child_m, f_role, ev in matched_factors:
                factor_adj.setdefault(parent.key.lower(), set()).add(child_m.key.lower())
                ops.append({
                    "op": "upsert_metric_link",
                    "metric_key": parent.key,
                    "target_metric_key": child_m.key,
                    "kind": "factor",
                    "factor_role": f_role,
                    "probe_evidence": ev,
                    "reason": f"目录语义对齐：实测指标算术闭合误差 {float(ev.get('closure_rel_error') or 0.0) * 100:.2f}%（{ev.get('formula_kind')}）",
                })

    # 跨实体关系识别上游驱动指标（如门店指标 <-[supplied_by warehouse]-- 仓库履约延迟指标）
    all_rel_pairs = set(discovered_relations)
    for ent in all_entities:
        for rel in getattr(ent, "relations", None) or []:
            if isinstance(rel, Mapping) and rel.get("status") != "rejected" and rel.get("target_entity_key"):
                all_rel_pairs.add((ent.key.lower(), str(rel["target_entity_key"]).lower()))

    def _metric_entities(m: Any) -> set[str]:
        out_e: set[str] = set()
        ds = ds_by_id.get(m.source_id)
        sname = ds.name if ds else ""
        for d in m.dimensions or []:
            if not isinstance(d, Mapping):
                continue
            ek = str(d.get("entity_key") or "").strip().lower()
            if not ek and sname and m.table_name:
                ek = _match_col_to_entity(
                    str(d.get("column") or ""),
                    source_name=sname,
                    table_name=m.table_name,
                    bound_lookup=bound_lookup,
                    entity_tokens=entity_tokens,
                ) or ""
            if ek:
                out_e.add(ek)
        return out_e

    metric_ent_map = {m.key: _metric_entities(m) for m in all_metrics}
    for from_ek, to_ek in sorted(all_rel_pairs):
        down_metrics = [m for m in all_metrics if from_ek in metric_ent_map.get(m.key, set()) and to_ek not in metric_ent_map.get(m.key, set())]
        up_metrics = [m for m in all_metrics if to_ek in metric_ent_map.get(m.key, set())]
        for dm in down_metrics:
            for um in up_metrics:
                if dm.key == um.key:
                    continue
                ops.append({
                    "op": "upsert_metric_link",
                    "metric_key": dm.key,
                    "target_metric_key": um.key,
                    "kind": "upstream_driver",
                    "entity_key": to_ek,
                    "lag_periods": 1,
                    "reason": f"目录语义对齐：实体「{from_ek}」关联至上游实体「{to_ek}」，候选上游滞后驱动指标「{um.name}」",
                })

    return ops


async def discover_ontology_candidates(
    session: AsyncSession,
    *,
    source_ids: Sequence[str] | None = None,
    document_ids: Sequence[str] | None = None,
    note: str = "",
    use_llm: bool = True,
    auto_apply_proposed: bool = True,
    actor: str | None = None,
) -> dict[str, Any]:
    """一键执行候选对象拓扑、事件流绑定与指标关系发现（优先结合在线模型语义推断，无模型时无缝回退确定性探针）。"""
    from langchain_core.messages import HumanMessage, SystemMessage

    from app.engine.state import message_text

    clean_sources = [str(s).strip() for s in (source_ids or []) if str(s or "").strip()]
    clean_docs = [str(d).strip() for d in (document_ids or []) if str(d or "").strip()]

    llm_ops: list[dict[str, Any]] = []
    model_used = "heuristic+sql_probe"
    if use_llm:
        try:
            model, model_id = await catalog_assistant.resolve_model(session)
            prompt_body, _ = await _build_discovery_prompt_body(
                session,
                source_ids=clean_sources,
                document_ids=clean_docs,
                attachment_ids=(),
                note=note,
            )
            if prompt_body.strip():
                reply = await model.ainvoke([
                    SystemMessage(content=DISCOVERY_SYSTEM_PROMPT),
                    HumanMessage(content=DISCOVERY_USER_PROMPT.format(body=prompt_body)),
                ])
                llm_ops = parse_discovery_operations(message_text(reply))
                model_used = f"{model_id}+sql_probe"
        except Exception:  # noqa: BLE001
            llm_ops = []

    heur_ops = await discover_heuristic_topology_operations(session, source_ids=clean_sources or None)
    all_ops = [*llm_ops, *heur_ops]

    if not auto_apply_proposed:
        plan = await entity_patch.plan_entity_patch(session, all_ops, mode="proposed", run_probes=True)
        return {
            "mode": "dry_run",
            "strategy": model_used,
            "operations_detected": len(all_ops),
            "changes": [c.as_dict() for c in plan.changes],
            "problems": plan.problems,
        }

    if not all_ops:
        return {
            "mode": "proposed",
            "strategy": model_used,
            "operations_detected": 0,
            "applied_count": 0,
            "created_entities": 0,
            "updated_entities": 0,
            "bindings_changed": 0,
            "relations_changed": 0,
            "event_bindings_changed": 0,
            "metric_links_changed": 0,
            "entities": [],
            "metrics": [],
            "problems": [],
        }

    applied = await entity_patch.apply_entity_patch(
        session,
        all_ops,
        mode="proposed",
        actor=actor or "ai_discovery",
        run_probes=True,
    )
    await session.commit()
    return {
        "mode": "proposed",
        "strategy": model_used,
        "operations_detected": len(all_ops),
        **applied,
    }
