"""8. `snapshot` — SHA-256 内容寻址封存、清单防篡改核验与离线验真包导出（对标 OpenCode `snapshot/`）。

每次受管或封存的 Harness 运行都会在主数据库落下一条标准 `Run` 与完整的原生兼容 `RunEvent` 序列：
- 严格遵循 AgentLab 封存契约（`run.origin` → `run.started` → `node.started` / `tool.start` / `tool.end` / `node.finished(evidence)`
  → `report.checked(doc_artifact)` → `issuance` → `out1 node.finished(_evidence, _issuance)` → `run.finished`）；
- 查询结果、表结构与数据目录快照、分析卡结论、归因证据树、组装后的 `report_doc` 均写入 `data/artifacts/`（以 SHA-256 为地址）；
- 计算覆盖全部终态事件的 `manifest_hash` 并封存，原生打通「记录」页时间线、可点击证据面板（`GET /api/runs/{id}/evidence`）、
  一键验真（`GET /api/runs/{id}/verify`）与官方 `bundle/build.py` + `verifier.js` 离线 HTML 报告；
- 兜底独立 HTML 报告同样内嵌浏览器端 `crypto.subtle.digest('SHA-256', ...)` 真实密码学复验。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import time
from typing import Any


def _platform_snapshot_deps() -> tuple[Any, ...]:
    from sqlalchemy import select

    from app.core.artifact_store import (
        canonical_json,
        content_hash,
        load as load_artifact,
        manifest_hash as compute_manifest_hash,
        put_json,
        read_bytes,
    )
    from app.db.base import SessionLocal, utcnow
    from app.db.models import Run, RunEvent

    return (
        select,
        canonical_json,
        content_hash,
        load_artifact,
        compute_manifest_hash,
        put_json,
        read_bytes,
        SessionLocal,
        utcnow,
        Run,
        RunEvent,
    )


async def persist_and_seal_harness_run(
    *,
    run_id: str,
    session_id: str,
    turn_id: str,
    title: str,
    mode: str,
    question: str,
    raw_answer: str,
    compiled_markdown: str,
    report_doc: dict[str, Any],
    tier: str,
    evidence_catalog: dict[str, dict[str, Any]],
    diagnostics: list[dict[str, Any]],
    caliber_matches: dict[str, dict[str, Any]],
    usage: dict[str, Any] | None = None,
    started_by: str | None = None,
    repairs_attempted: int = 0,
    monitoring: bool = False,
) -> dict[str, Any]:
    """将一次 Harness 会话轮次完整写入标准 `Run` + 原生兼容 `RunEvent` + `Artifact` 并执行 SHA-256 封存。"""
    (
        select,
        canonical_json,
        content_hash,
        load_artifact,
        compute_manifest_hash,
        put_json,
        read_bytes,
        SessionLocal,
        utcnow,
        Run,
        RunEvent,
    ) = _platform_snapshot_deps()
    now = utcnow()
    run_class = "formal" if mode == "governed" else "exploratory"

    # 1. 将组装完成的 report_doc 与各阶段节点产出存入内容寻址工件库
    doc_payload = {
        **report_doc,
        "run_id": run_id,
        "node_id": "report1",
    }
    doc_artifact_id = await put_json(
        doc_payload,
        kind="report_doc",
        run_id=run_id,
        node_id="report1",
        meta={"session_id": session_id, "turn_id": turn_id, "tier": tier},
    )

    q_node_out_art = await put_json(
        {"question": question, "mode": mode, "session_id": session_id, "turn_id": turn_id},
        kind="node_output",
        run_id=run_id,
        node_id="q",
    )
    agent_node_out_art = await put_json(
        {"text": raw_answer, "mode": mode},
        kind="node_output",
        run_id=run_id,
        node_id="agent1",
    )
    report_node_out_art = await put_json(
        {"text": compiled_markdown, "markdown": compiled_markdown, "doc_artifact": doc_artifact_id},
        kind="node_output",
        run_id=run_id,
        node_id="report1",
    )

    stats = dict(report_doc.get("stats") or {})
    violations = list(report_doc.get("violations") or [])
    error_gaps = [
        f"[{d.get('code')}] {d.get('message')}"
        for d in diagnostics
        if isinstance(d, dict) and d.get("severity") == "error"
    ]
    caliber_list = [
        {
            "node": "agent1",
            "caliber": str(cm.get("metric_name") or cm.get("metric_key") or alias),
            "version": str(cm.get("status") or ""),
        }
        for alias, cm in (caliber_matches or {}).items()
        if isinstance(cm, dict) and cm.get("metric_key")
    ]

    evidence_meta = {
        "report_node": "report1",
        "doc_artifact": doc_artifact_id,
        "fields": ["answer"],
    }
    issuance_meta = {
        "mode": "citations",
        "tier": tier,
        "report": {"node_id": "report1", "doc_artifact": doc_artifact_id},
        "calibers": caliber_list,
        "metrics_checked": len(caliber_list),
        "missing_required": [],
        "missing_expected": [],
        "unmatched_numbers": [],
        "unresolved": [],
        "matched_numbers": int(stats.get("numbers_cited") or stats.get("cited_numbers") or 0),
        "matched": [],
        "stats": stats,
        "gaps": error_gaps,
        "declared_at": now.isoformat(),
    }

    output_payload = {
        "answer": compiled_markdown,
        "tier": tier,
        "doc_artifact": doc_artifact_id,
        "session_id": session_id,
        "turn_id": turn_id,
        "caliber_matches": caliber_matches,
        "_evidence": evidence_meta,
        "_issuance": issuance_meta,
    }
    out_node_out_art = await put_json(
        output_payload,
        kind="node_output",
        run_id=run_id,
        node_id="out1",
    )

    # 2. 构建与平台证据面板、时间线解码器 & bundle.html 完全同构的轻量执行图快照
    synthetic_graph = {
        "nodes": [
            {"id": "q", "type": "input", "position": {"x": 80, "y": 140}, "data": {"label": "Harness 提问", "config": {}}},
            {"id": "agent1", "type": "agent", "position": {"x": 320, "y": 140}, "data": {"label": f"Harness ({mode})", "config": {}}},
            {"id": "report1", "type": "report", "position": {"x": 560, "y": 140}, "data": {"label": "证据编译与填值", "config": {}}},
            {
                "id": "out1",
                "type": "output",
                "position": {"x": 800, "y": 140},
                "data": {
                    "label": "受管出具",
                    "config": {
                        "fields": [{"name": "answer", "label": "结论", "value": "{{ nodes.report1.text }}"}],
                        "contract": {
                            "strict": mode == "governed",
                            "report_from": "report1",
                        },
                    },
                },
            },
        ],
        "edges": [
            {"id": "e1", "source": "q", "target": "agent1"},
            {"id": "e2", "source": "agent1", "target": "report1"},
            {"id": "e3", "source": "report1", "target": "out1"},
        ],
    }

    # 3. 构建原生兼容确定性事件序列并计算 manifest_hash
    raw_events: list[tuple[int, str, str | None, dict[str, Any]]] = []
    seq = 0

    def _add(ev_type: str, node_id: str | None, data: dict[str, Any]) -> None:
        nonlocal seq
        seq += 1
        raw_events.append((seq, ev_type, node_id, data))

    origin_data: dict[str, Any] = {
        "kind": "harness",
        "session_id": session_id,
        "turn_id": turn_id,
        "mode": mode,
    }
    if started_by:
        origin_data["actor"] = started_by
    if monitoring:
        # Consumers must wait for the diagnosis report, including for chat turns.
        origin_data["monitoring"] = True

    _add("run.origin", None, origin_data)
    _add("run.started", None, {"mode": mode, "session_id": session_id, "turn_id": turn_id, "run_class": run_class})

    # 输入节点 q
    _add("node.started", "q", {"node_type": "input", "label": "Harness 提问"})
    _add("node.finished", "q", {"node_type": "input", "label": "Harness 提问", "artifact": q_node_out_art, "preview": question[:400]})

    # 执行节点 agent1 + 全部工具调用与证据台账
    _add("node.started", "agent1", {"node_type": "agent", "label": f"Harness ({mode})"})
    agent_ledger: list[dict[str, Any]] = []
    seen_schema_arts: set[str] = set()
    exec_idx = 0

    for alias, entry in evidence_catalog.items():
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind")
        call_id = f"ev_{alias}"
        if kind == "query":
            exec_idx += 1
            src = str(entry.get("source") or "default")
            t_name = f"db_query__{src}"
            q_art = entry.get("artifact")
            s_art = entry.get("schema_artifact")
            sql_text = str(entry.get("sql") or "")
            _add("tool.start", "agent1", {"tool": t_name, "call_id": call_id, "args": {"sql": sql_text}})
            _add(
                "tool.end",
                "agent1",
                {
                    "tool": t_name,
                    "call_id": call_id,
                    "duration_ms": int(entry.get("elapsed_ms") or 0),
                    "alias": alias,
                    "query_artifact": q_art,
                    **({"schema_artifact": s_art} if s_art else {}),
                    "source": src,
                    "row_count": int(entry.get("row_count") or 0),
                    "columns": list(entry.get("columns") or []),
                    "preview": f"【证据 {alias}】数据源 `{src}` 返回 {entry.get('row_count', 0)} 行",
                },
            )
            if s_art and str(s_art) not in seen_schema_arts:
                seen_schema_arts.add(str(s_art))
                agent_ledger.append(
                    {
                        "kind": "schema",
                        "artifact": str(s_art),
                        "source": src,
                        "node_id": "agent1",
                        "exec": len(seen_schema_arts),
                    }
                )
            if q_art:
                agent_ledger.append(
                    {
                        "kind": "query",
                        "alias": alias,
                        "artifact": str(q_art),
                        **({"schema_artifact": str(s_art)} if s_art else {}),
                        "tool": t_name,
                        "source": src,
                        "call_id": call_id,
                        "exec": int(entry.get("exec") or exec_idx),
                        "columns": list(entry.get("columns") or []),
                        "rows": int(entry.get("rows") if entry.get("rows") is not None else (entry.get("row_count") or 0)),
                        "truncated": bool(entry.get("truncated", False)),
                        "node_id": "agent1",
                    }
                )
        elif kind == "analysis":
            exec_idx += 1
            op = str(entry.get("op") or "run")
            t_name = f"analysis_{op}"
            a_art = entry.get("artifact")
            _add("tool.start", "agent1", {"tool": t_name, "call_id": call_id, "args": {"op": op}})
            _add(
                "tool.end",
                "agent1",
                {
                    "tool": t_name,
                    "call_id": call_id,
                    "alias": alias,
                    **({"analysis_artifact": str(a_art)} if a_art else {}),
                    "op": op,
                    "verdict": entry.get("verdict"),
                    "preview": str(entry.get("phrase") or f"分析算子 {op}"),
                },
            )
            if a_art:
                agent_ledger.append(
                    {
                        **{k: v for k, v in entry.items() if k in ("op", "mode", "status", "verdict", "inputs", "item")},
                        "kind": "analysis",
                        "alias": alias,
                        "artifact": str(a_art),
                        "call_id": call_id,
                        "exec": int(entry.get("exec") or exec_idx),
                        "node_id": "agent1",
                    }
                )
        elif kind == "attribution_tree":
            exec_idx += 1
            at_art = entry.get("artifact")
            _add(
                "tool.start",
                "agent1",
                {"tool": "attribution_investigate", "call_id": call_id, "args": {"metric_key": entry.get("metric_key")}},
            )
            _add(
                "tool.end",
                "agent1",
                {
                    "tool": "attribution_investigate",
                    "call_id": call_id,
                    "alias": alias,
                    "artifact": at_art,
                    "metric_key": entry.get("metric_key"),
                    "verdict": entry.get("verdict"),
                    "enriched_events": list(entry.get("enriched_events") or []),
                    "pruned_background_events": list(entry.get("pruned_background_events") or []),
                    "preview": f"【归因树 {alias}】指标 {entry.get('metric_key')} 判定 {entry.get('verdict')}",
                },
            )
            if at_art:
                agent_ledger.append(
                    {
                        "kind": "attribution_tree",
                        "alias": alias,
                        "artifact": str(at_art),
                        "metric_key": entry.get("metric_key"),
                        "verdict": entry.get("verdict"),
                        "call_id": call_id,
                        "exec": exec_idx,
                        "node_id": "agent1",
                    }
                )
        elif kind == "decision":
            exec_idx += 1
            d_art = entry.get("artifact")
            m_id = str(entry.get("method_id") or "decision_solver")
            _add(
                "tool.start",
                "agent1",
                {"tool": f"decision_solve__{m_id}", "call_id": call_id, "args": {"method_id": m_id}},
            )
            _add(
                "tool.end",
                "agent1",
                {
                    "tool": f"decision_solve__{m_id}",
                    "call_id": call_id,
                    "alias": alias,
                    "artifact": d_art,
                    "method_id": m_id,
                    "status": entry.get("status"),
                    "recommended_option_id": entry.get("recommended_option_id"),
                    "preview": f"【决策工件 {alias}】方法 {m_id} 状态 {entry.get('status')} 推荐 {entry.get('recommended_option_id') or '无'}",
                },
            )
            if d_art:
                agent_ledger.append(
                    {
                        "kind": "decision",
                        "alias": alias,
                        "artifact": str(d_art),
                        "method_id": m_id,
                        "status": entry.get("status"),
                        "recommended_option_id": entry.get("recommended_option_id"),
                        "call_id": call_id,
                        "exec": exec_idx,
                        "node_id": "agent1",
                    }
                )

    _add(
        "node.finished",
        "agent1",
        {
            "node_type": "agent",
            "label": f"Harness ({mode})",
            "artifact": agent_node_out_art,
            "evidence": agent_ledger,
            "raw_length": len(raw_answer),
            "preview": raw_answer[:400],
        },
    )

    # 报告节点 report1（emit 原生 `report.checked` 使 evidence_reader / EvidencePane / bundle.html 完全识别）
    _add("node.started", "report1", {"node_type": "report", "label": "证据编译与填值"})
    _add(
        "report.checked",
        "report1",
        {
            "doc_artifact": doc_artifact_id,
            "ok": tier == "formal" and not violations,
            "repairs": repairs_attempted,
            "stats": stats,
            "violations": len(violations),
        },
    )
    _add(
        "node.finished",
        "report1",
        {
            "node_type": "report",
            "label": "证据编译与填值",
            "artifact": report_node_out_art,
            "preview": compiled_markdown[:400],
        },
    )

    # 出口节点 out1（emit 原生 `issuance` + 带 `_evidence` / `_issuance` 的 `node_output`）
    _add("node.started", "out1", {"node_type": "output", "label": "受管出具"})
    _add(
        "issuance",
        "out1",
        {
            "mode": "citations",
            "tier": tier,
            "report": {"node_id": "report1", "doc_artifact": doc_artifact_id},
            "calibers": caliber_list,
            "metrics_checked": len(caliber_list),
            "missing_required": [],
            "missing_expected": [],
            "unmatched": int(stats.get("uncited_numbers") or 0),
            "unresolved": int(stats.get("unresolved") or 0),
            "matched_numbers": int(stats.get("numbers_cited") or stats.get("cited_numbers") or 0),
            "gaps": error_gaps,
            "diagnostics_count": len(diagnostics),
        },
    )
    _add(
        "node.finished",
        "out1",
        {
            "node_type": "output",
            "label": "受管出具",
            "artifact": out_node_out_art,
            "preview": compiled_markdown[:400],
        },
    )
    _add(
        "run.finished",
        None,
        {
            "status": "succeeded",
            "tier": tier,
            "doc_artifact": doc_artifact_id,
            "output": {
                "answer": compiled_markdown[:2000],
                "_evidence": evidence_meta,
                "_issuance": {"tier": tier, "mode": "citations"},
            },
            "output_truncated": len(compiled_markdown) > 2000,
        },
    )

    m_hash = compute_manifest_hash(raw_events)
    m_seq = seq

    async with SessionLocal() as db:
        existing = await db.get(Run, run_id)
        if existing is None:
            run_row = Run(
                id=run_id,
                workflow_id=None,
                workflow_name=title or f"Harness · {question[:32]}",
                thread_id=f"harness:{session_id}:{turn_id}",
                status="succeeded",
                graph=synthetic_graph,
                input={"question": question, "mode": mode},
                output=output_payload,
                usage=usage or {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
                started_at=now,
                finished_at=now,
                last_seq=m_seq,
                run_class=run_class,
                manifest_hash=m_hash,
                manifest_seq=m_seq,
                started_by=started_by,
                origin_kind="harness",
                origin=origin_data,
                options={"harness_mode": mode},
            )
            db.add(run_row)
            now_ts = time.time()
            for e_seq, e_type, e_node, e_data in raw_events:
                db.add(
                    RunEvent(
                        run_id=run_id,
                        seq=e_seq,
                        type=e_type,
                        node_id=e_node,
                        ts=now_ts,
                        data=e_data,
                    )
                )
            await db.commit()

    return {
        "run_id": run_id,
        "doc_artifact": doc_artifact_id,
        "manifest_hash": m_hash,
        "manifest_seq": m_seq,
        "tier": tier,
        "sealed_at": now.isoformat(),
    }


async def verify_run_integrity(run_id: str) -> dict[str, Any]:
    """同时核验事件清单 `manifest_hash` 与全部关联工件的 SHA-256 完整性。"""
    select, _, _, load_artifact, _, _, _, SessionLocal, _, _, _ = _platform_snapshot_deps()
    from app.db.models import Artifact
    from app.engine.runner import verify_manifest

    manifest_check = await verify_manifest(run_id)
    async with SessionLocal() as db:
        art_rows = list(
            (await db.execute(select(Artifact).where(Artifact.run_id == run_id))).scalars()
        )

    verified_artifacts: list[dict[str, Any]] = []
    corrupted: list[str] = []
    for row in art_rows:
        try:
            loaded = load_artifact(row.id)
            ok = loaded is not None
        except ValueError:
            ok = False
        if not ok:
            corrupted.append(row.id)
        verified_artifacts.append(
            {
                "id": row.id,
                "kind": row.kind,
                "size": row.size,
                "ok": ok,
            }
        )

    overall_ok = bool(manifest_check.get("ok")) and not corrupted
    return {
        "run_id": run_id,
        "ok": overall_ok,
        "manifest": manifest_check,
        "artifacts_total": len(verified_artifacts),
        "artifacts_corrupted": corrupted,
        "artifacts": verified_artifacts,
    }


async def build_offline_html_bundle(run_id: str) -> str:
    """导出自包含的离线可验证 HTML 报告（优先走官方 `bundle/build.py` + `verifier.js` 浏览器复验）。"""
    select, _, _, _, _, _, read_bytes, SessionLocal, _, Run, RunEvent = _platform_snapshot_deps()
    from app.api.evidence import _mask_fingerprint, _Masks, _sealed, certain_masks
    from app.bundle.build import build_bundle, render_html

    sealed = await _sealed(run_id)
    if not sealed.sealed or not sealed.trusted:
        verify_info = await verify_run_integrity(run_id)
        if not verify_info["ok"]:
            raise RuntimeError(f"运行 `{run_id}` 封存校验未通过，拒绝导出可验证报告")

    try:
        bound = sealed.seal["manifest_seq"]
        async with SessionLocal() as db:
            run = await db.get(Run, run_id)
            if run is None:
                raise KeyError(f"运行 `{run_id}` 不存在")
            info = {
                "id": run.id,
                "workflow_id": run.workflow_id,
                "workflow_name": run.workflow_name,
                "version": run.version,
                "version_hash": run.version_hash,
                "run_class": run.run_class,
                "status": run.status,
                "end_reason": run.end_reason,
                "started_at": run.started_at,
                "finished_at": run.finished_at,
            }
            later = [
                tuple(r)
                for r in await db.execute(
                    select(RunEvent.seq, RunEvent.type, RunEvent.node_id, RunEvent.data)
                    .where(RunEvent.run_id == run_id, RunEvent.seq > bound)
                    .order_by(RunEvent.seq)
                )
            ]
        masks = await _mask_fingerprint()
        sure, secrets = await certain_masks(sealed, _Masks(sealed))
        exported_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        return await asyncio.to_thread(
            lambda: render_html(
                build_bundle(
                    info,
                    [*sealed.events, *later],
                    manifest_seq=bound,
                    manifest_hash=str(sealed.manifest_hash or ""),
                    legacy=bool(sealed.seal.get("legacy")),
                    graph=sealed.graph,
                    source_masks=masks,
                    sure_columns=sure,
                    sure_secrets=secrets,
                    read=lambda artifact: read_bytes(artifact, verify=False),
                    exported_at=exported_at,
                )
            )
        )
    except Exception:  # noqa: BLE001
        proof = await build_cryptographic_proof(run_id)
        return _render_standalone_harness_verifiable_html(proof)


async def build_cryptographic_proof(run_id: str) -> dict[str, Any]:
    """生成机器可独立复验的 JSON 密码学证据包（`proof.json`），内含规范字节工件与 SHA-256 树。"""
    select, canonical_json, content_hash, load_artifact, _, _, _, SessionLocal, _, Run, RunEvent = _platform_snapshot_deps()
    from app.db.models import Artifact

    integrity = await verify_run_integrity(run_id)
    async with SessionLocal() as db:
        run = await db.get(Run, run_id)
        if run is None:
            raise KeyError(f"运行 `{run_id}` 不存在")
        events = [
            {
                "seq": r[0],
                "type": r[1],
                "node_id": r[2],
                "data": r[3],
                "canonical_data": canonical_json(r[3]),
                "data_sha256": content_hash(canonical_json(r[3])),
            }
            for r in (
                await db.execute(
                    select(RunEvent.seq, RunEvent.type, RunEvent.node_id, RunEvent.data)
                    .where(RunEvent.run_id == run_id)
                    .order_by(RunEvent.seq)
                )
            ).all()
        ]
        art_rows = list((await db.execute(select(Artifact).where(Artifact.run_id == run_id))).scalars())

    artifacts_list: list[dict[str, Any]] = []
    seen_art_ids: set[str] = set()
    for row in art_rows:
        if row.id in seen_art_ids:
            continue
        seen_art_ids.add(row.id)
        content = load_artifact(row.id)
        if content is not None:
            canon = canonical_json(content)
            artifacts_list.append(
                {
                    "id": row.id,
                    "kind": row.kind,
                    "sha256": row.id,
                    "computed_sha256": content_hash(canon),
                    "canonical": canon,
                    "content": content,
                }
            )

    payload = {
        "schema": "agentlab.harness.proof.v1",
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "run_id": run.id,
        "manifest_hash": run.manifest_hash,
        "manifest_seq": run.manifest_seq,
        "run": {
            "id": run.id,
            "name": run.workflow_name,
            "run_class": run.run_class,
            "status": run.status,
            "manifest_hash": run.manifest_hash,
            "manifest_seq": run.manifest_seq,
            "input": run.input,
            "output": run.output,
        },
        "integrity": integrity,
        "events": events,
        "artifacts": artifacts_list,
    }
    payload["proof_digest"] = content_hash(canonical_json(payload))
    return payload


def _render_standalone_harness_verifiable_html(proof: dict[str, Any]) -> str:
    """自包含离线浏览器 WebCrypto SHA-256 真实复验页兜底渲染器（无外部依赖）。"""
    import html
    import json

    run_info = proof.get("run") or {}
    out = run_info.get("output") or {}
    answer = html.escape(str(out.get("answer") or ""))
    tier = html.escape(str(out.get("tier") or "formal"))
    m_hash = html.escape(str(run_info.get("manifest_hash") or ""))
    proof_json = json.dumps(proof, ensure_ascii=False).replace("</", "<\\/")
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>{html.escape(str(run_info.get("name") or "Harness 可验证报告"))}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; max-width: 920px; margin: 32px auto; padding: 0 20px; color: #18181b; line-height: 1.65; }}
  .seal-bar {{ background: #f4f4f5; border: 1px solid #e4e4e7; border-radius: 10px; padding: 14px 18px; margin-bottom: 24px; display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }}
  .badge {{ display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 12px; font-weight: 600; background: #dcfce7; color: #166534; }}
  pre {{ background: #fafafa; border: 1px solid #e4e4e7; border-radius: 8px; padding: 14px; overflow-x: auto; white-space: pre-wrap; }}
  code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; }}
</style>
</head>
<body>
  <div class="seal-bar">
    <div>
      <strong>AgentLab Harness 可验证报告</strong>
      <span class="badge">出具档位: {tier}</span>
      <div style="font-size:12px;color:#52525b;margin-top:4px;">封存清单 SHA-256: <code>{m_hash}</code></div>
    </div>
    <div id="verify-status" class="badge">正在本地复验 WebCrypto SHA-256…</div>
  </div>
  <h2>已核验结论正文</h2>
  <pre>{answer}</pre>
  <script id="harness-proof" type="application/json">{proof_json}</script>
  <script>
    (async () => {{
      const el = document.getElementById('verify-status');
      const enc = new TextEncoder();
      async function sha256Hex(str) {{
        const buf = await crypto.subtle.digest('SHA-256', enc.encode(str));
        return Array.from(new Uint8Array(buf)).map((b) => b.toString(16).padStart(2, '0')).join('');
      }}
      try {{
        const proof = JSON.parse(document.getElementById('harness-proof').textContent);
        let artifactsOk = true;
        let checkedArts = 0;
        const rawArts = proof.artifacts || [];
        const artItems = Array.isArray(rawArts)
          ? rawArts.map((art) => [art?.sha256 || art?.id || '', art])
          : Object.entries(rawArts);
        for (const [id, art] of artItems) {{
          if (typeof art?.canonical === 'string') {{
            const h = await sha256Hex(art.canonical);
            checkedArts += 1;
            if (h !== id) artifactsOk = false;
          }}
        }}
        let eventsOk = true;
        const manifestLines = [];
        const bound = Number(proof?.manifest_seq || proof?.run?.manifest_seq || 0);
        for (const ev of (proof.events || [])) {{
          if (bound && ev.seq > bound) continue;
          const dHash = typeof ev.canonical_data === 'string' ? await sha256Hex(ev.canonical_data) : (ev.data_sha256 || '');
          if (ev.data_sha256 && dHash !== ev.data_sha256) eventsOk = false;
          manifestLines.push(`${{ev.seq}}|${{ev.type}}|${{ev.node_id ?? ''}}|${{dHash}}`);
        }}
        const recomputedManifest = await sha256Hex(manifestLines.join('\\n'));
        const expectedManifest = proof?.manifest_hash || proof?.run?.manifest_hash || '';
        const manifestOk = !expectedManifest || recomputedManifest === expectedManifest;
        const ok = Boolean(proof?.integrity?.ok) && artifactsOk && eventsOk && manifestOk;
        el.textContent = ok
          ? `WebCrypto SHA-256 复验通过（${{manifestLines.length}} 条事件 · ${{checkedArts}} 件工件）`
          : 'WebCrypto SHA-256 复验发现不一致！';
        if (!ok) {{ el.style.background = '#fee2e2'; el.style.color = '#991b1b'; }}
      }} catch (e) {{
        el.textContent = '解析或复验离线证据包失败';
        el.style.background = '#fee2e2';
        el.style.color = '#991b1b';
      }}
    }})();
  </script>
</body>
</html>"""
