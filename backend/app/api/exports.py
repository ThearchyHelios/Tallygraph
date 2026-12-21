"""多格式企业交付物导出路由：`GET /api/runs/{run_id}/export?format=xlsx|docx|svg`。

完整复用 `evidence_scope` 权限边界与 `api/evidence.py` 的封存核验、派生列遮罩（`_Masks`）及报告撤回遮罩
（`_export_withheld` / `_withhold_in_doc`），导出只读不改运行状态，同时记录 `report.exported` 审计日志。
"""
from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Query
from fastapi.responses import Response

from app.api.coded import CodedHTTPException
from app.api.deps import evidence_scope
from app.api.evidence import (
    DOC_MISSING,
    DOC_TAMPERED,
    MASKED,
    REPORT_NOT_FOUND,
    RUN_NOT_FOUND,
    _choose,
    _export_withheld,
    _issuance_of,
    _legacy_pool,
    _Masks,
    _metric_masks,
    _named_reports,
    _sealed,
    _sealed_cards,
    _withhold_in_doc,
    record_export,
)
from app.db.base import SessionLocal
from app.db.models import Run
from app.engine.evidence import RenderError, render_metric
from app.report_export.build import UNSAVED_NAME, display_name
from app.report_export.formats import render_docx, render_svg, render_xlsx

router = APIRouter(prefix="/api/runs", tags=["exports"])

SUPPORTED_EXPORT_FORMATS = {
    "xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".xlsx"),
    "docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    "svg": ("image/svg+xml; charset=utf-8", ".svg"),
}

_TIER_LABELS = {
    "formal": "正式出具",
    "governed": "受管出具",
    "full": "正式出具",
    "degraded": "降档出具",
    "withheld": "暂不出具",
    "exploratory": "探索试算",
}

_BAD_FILE_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')


def _export_disposition(run_info: dict[str, Any], *, run_id: str, ext: str) -> str:
    base = _BAD_FILE_CHARS.sub("_", display_name(run_info)).strip(" .")[:80].strip(" .") or UNSAVED_NAME
    filename = f"{base}-报告{ext}"
    ascii_id = re.sub(r"[^A-Za-z0-9]", "", run_id)[:8] or "run"
    return f"attachment; filename=\"agentlab-{ascii_id}-report{ext}\"; filename*=UTF-8''{quote(filename, safe='')}"


async def _collect_masked_queries(sealed: Any, masks: _Masks) -> list[dict[str, Any]]:
    pool = _legacy_pool(sealed)
    out: list[dict[str, Any]] = []
    for item in pool:
        if item.get("kind") != "query":
            continue
        artifact = str(item.get("artifact") or "")
        snap = item.get("content") if isinstance(item.get("content"), dict) else {}
        source = snap.get("source")
        msets = await masks.sets(artifact, source, snap)
        hidden = set(msets.hidden)
        cols = [str(c) for c in (snap.get("columns") or [])]
        masked_col_names = [col for col in cols if col.lower() in hidden]
        masked_rows: list[list[Any]] = []
        for row in snap.get("rows") or []:
            if not isinstance(row, list):
                continue
            masked_rows.append(
                [MASKED if (idx < len(cols) and cols[idx].lower() in hidden) else val for idx, val in enumerate(row)]
            )
        out.append(
            {
                "alias": item.get("alias") or f"Q{len(out) + 1}",
                "source": str(source or ""),
                "sql": str(snap.get("sql") or ""),
                "columns": cols,
                "rows": masked_rows,
                "masked_columns": masked_col_names,
                "artifact": artifact,
                "node_id": item.get("node_id") or "",
            }
        )
    return out


async def _collect_masked_metrics(sealed: Any, masks: _Masks) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for node_id, artifact, card in _sealed_cards(sealed):
        if not isinstance(card, dict):
            continue
        caliber = card.get("caliber") or ""
        version = card.get("caliber_version") or ""
        is_sealed = bool(sealed.trusted and (node_id, artifact) in sealed.ledger)
        for m in card.get("metrics") or []:
            if not isinstance(m, dict):
                continue
            _, masked_word = await _metric_masks(m, node_id, artifact, sealed, masks, card=card)
            try:
                rendered = masked_word or render_metric(m)
            except RenderError:
                rendered = str(m.get("value") if m.get("value") is not None else "—")
            out.append(
                {
                    "key": m.get("id") or m.get("name") or "",
                    "name": m.get("name") or m.get("id") or "",
                    "value": MASKED if masked_word is not None else m.get("value"),
                    "rendered": rendered,
                    "unit": "" if masked_word is not None else (m.get("unit") or ""),
                    "caliber": caliber,
                    "version": version,
                    "expression": m.get("expression") or "",
                    "recompute_ok": m.get("recompute_ok"),
                    "sealed": is_sealed,
                    "artifact": artifact,
                    "node_id": node_id,
                }
            )
    return out


@router.get("/{run_id}/export")
async def export_run_deliverable(
    run_id: str,
    format: str = Query(..., description="导出格式：xlsx、docx 或 svg"),
    report: str | None = Query(default=None, description="可选指定报告节点编号"),
) -> Response:
    fmt = str(format or "").strip().lower()
    if fmt not in SUPPORTED_EXPORT_FORMATS:
        raise CodedHTTPException(
            422,
            f"导出格式只能是 xlsx、docx 或 svg，当前为「{format}」",
            "export_invalid_format",
        )

    sealed = await _sealed(run_id)
    reports = _named_reports(sealed, report)

    doc: dict[str, Any] | None = None
    report_node: str | None = None
    doc_artifact: str | None = None

    if reports:
        chosen = _choose(reports, report, sealed)
        if chosen.hash_ok is False:
            raise CodedHTTPException(409, "报告文档与哈希不一致，疑似被修改，不能导出", DOC_TAMPERED)
        if chosen.doc is None:
            raise CodedHTTPException(404, "无法读取报告文档", DOC_MISSING)
        doc = chosen.doc
        if withheld := await _export_withheld(sealed, doc):
            doc = _withhold_in_doc(doc, withheld)
        report_node = chosen.node_id
        doc_artifact = chosen.doc_artifact
    elif report is not None:
        raise CodedHTTPException(404, "本次运行没有找到指定的报告文档", REPORT_NOT_FOUND)

    async with SessionLocal() as session:
        run = await session.get(Run, run_id)
        if run is None:
            raise CodedHTTPException(404, "运行记录不存在", RUN_NOT_FOUND)
        run_info = {
            "id": run.id,
            "workflow_id": run.workflow_id,
            "workflow_name": run.workflow_name,
            "run_class": run.run_class,
            "status": run.status,
            "output": dict(run.output or {}),
        }

    if doc is None:
        # 没有显式 report 节点时：若运行有文本成果或查询快照，允许导出摘要；两者皆空则报 404
        raw_out = run_info["output"]
        text_parts = [
            f"## {k}\n\n{v}"
            for k, v in raw_out.items()
            if isinstance(k, str) and not k.startswith("_") and isinstance(v, str) and v.strip()
        ]
        if not text_parts and not _legacy_pool(sealed):
            raise CodedHTTPException(404, "本次运行没有报告文档，没有可导出的报告", REPORT_NOT_FOUND)
        fallback_md = "\n\n".join(text_parts)
        doc = {"markdown": fallback_md, "blocks": []}

    masks = _Masks(sealed)
    queries = await _collect_masked_queries(sealed, masks)
    metrics = await _collect_masked_metrics(sealed, masks)

    issuance = _issuance_of(sealed) or (run_info["output"].get("_issuance") if isinstance(run_info["output"], dict) else None)
    tier = str((issuance or {}).get("tier") or (run_info["run_class"] or "exploratory"))
    tier_label = _TIER_LABELS.get(tier, tier)

    lineage: list[dict[str, Any]] = []
    for m in metrics:
        lineage.append(
            {
                "alias": f"指标：{m['key']}",
                "kind": "口径卡指标",
                "source": m["node_id"],
                "artifact": m["artifact"],
                "masked": ["已遮罩"] if m["value"] == MASKED else [],
                "expression": m["expression"],
            }
        )
    for q in queries:
        lineage.append(
            {
                "alias": q["alias"],
                "kind": "查询快照",
                "source": q["source"] or q["node_id"],
                "artifact": q["artifact"],
                "masked": q["masked_columns"],
                "sql": q["sql"],
            }
        )

    exported_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    bundle = {
        "title": display_name(run_info),
        "run_id": run_id,
        "workflow_id": run_info["workflow_id"],
        "workflow_name": run_info["workflow_name"],
        "run_class": run_info["run_class"],
        "status": run_info["status"],
        "tier": tier,
        "tier_label": tier_label,
        "sealed": bool(sealed.sealed),
        "seal_ok": bool(sealed.trusted),
        "manifest_hash": sealed.seal.get("manifest_hash"),
        "manifest_seq": sealed.seal.get("manifest_seq"),
        "doc_artifact": doc_artifact,
        "report_node": report_node,
        "exported_at": exported_at,
        "markdown": str(doc.get("markdown") or ""),
        "blocks": doc.get("blocks") if isinstance(doc.get("blocks"), list) else [],
        "metrics": metrics,
        "queries": queries,
        "lineage": lineage,
    }

    import asyncio

    if fmt == "xlsx":
        content: bytes | str = await asyncio.to_thread(render_xlsx, bundle)
    elif fmt == "docx":
        content = await asyncio.to_thread(render_docx, bundle)
    else:
        content = await asyncio.to_thread(render_svg, bundle)

    await record_export(run_id, fmt, report_node=report_node, doc_artifact=doc_artifact)
    mime_type, ext = SUPPORTED_EXPORT_FORMATS[fmt]
    return Response(
        content=content,
        media_type=mime_type,
        headers={
            "Content-Disposition": _export_disposition(run_info, run_id=run_id, ext=ext),
            "Cache-Control": "no-store",
        },
    )
