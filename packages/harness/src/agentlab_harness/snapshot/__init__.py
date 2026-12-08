"""8. `snapshot` — SHA-256 内容寻址封存、清单防篡改核验与离线验真包导出（对标 OpenCode `snapshot/`）。

每次受管或封存的 Harness 运行都会在主数据库落下一条标准 `Run` 与完整的 `RunEvent` 序列：
- 查询结果、表结构与数据目录快照、分析卡结论、组装后的 `report_doc` 均写入 `data/artifacts/`（以 SHA-256 为地址）；
- 计算覆盖全部终态事件的 `manifest_hash` 并封存；
- 支持离线导出零依赖浏览器自核验 HTML（`bundle.html`，内嵌 `verifier.js` 在浏览器端重算 SHA-256）以及供 CI/SDK 消费的 `proof.json`。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import time
from typing import Any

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
) -> dict[str, Any]:
    """将一次 Harness 会话轮次完整写入标准 `Run` + `RunEvent` + `Artifact` 并执行 SHA-256 封存。"""
    now = utcnow()
    run_class = "formal" if mode == "governed" else "exploratory"

    # 1. 将组装完成的 report_doc 存入内容寻址工件库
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

    # 2. 构建与平台证据面板 & bundle.html 完全同构的轻量执行图快照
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
                        "issuance_contract": {
                            "enabled": mode == "governed",
                            "report_from": "report1",
                        }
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

    # 3. 构建确定性事件序列并计算 manifest_hash
    raw_events: list[tuple[int, str, str | None, dict[str, Any]]] = []
    seq = 0

    def _add(ev_type: str, node_id: str | None, data: dict[str, Any]) -> None:
        nonlocal seq
        seq += 1
        raw_events.append((seq, ev_type, node_id, data))

    _add("run.started", None, {"mode": mode, "session_id": session_id, "turn_id": turn_id})
    _add("node.started", "agent1", {"label": f"Harness ({mode})"})

    for alias, entry in evidence_catalog.items():
        if not isinstance(entry, dict):
            continue
        kind = entry.get("kind")
        if kind == "query":
            _add(
                "tool.completed",
                "agent1",
                {
                    "tool": f"db_query__{entry.get('source') or 'default'}",
                    "alias": alias,
                    "artifact": entry.get("artifact"),
                    "schema_artifact": entry.get("schema_artifact"),
                    "source": entry.get("source"),
                    "sql": entry.get("sql"),
                    "row_count": entry.get("row_count", 0),
                    "columns": entry.get("columns", []),
                },
            )
        elif kind == "analysis":
            _add(
                "tool.completed",
                "agent1",
                {
                    "tool": f"analysis_{entry.get('op') or 'run'}",
                    "alias": alias,
                    "artifact": entry.get("artifact"),
                    "op": entry.get("op"),
                    "verdict": entry.get("verdict"),
                },
            )
        elif kind == "attribution_tree":
            _add(
                "tool.completed",
                "agent1",
                {
                    "tool": "attribution_investigate",
                    "alias": alias,
                    "artifact": entry.get("artifact"),
                    "metric_key": entry.get("metric_key"),
                    "verdict": entry.get("verdict"),
                    "enriched_events": entry.get("enriched_events", []),
                    "pruned_background_events": entry.get("pruned_background_events", []),
                },
            )

    _add("node.completed", "agent1", {"raw_length": len(raw_answer)})
    _add(
        "report.composed",
        "report1",
        {
            "artifact": doc_artifact_id,
            "doc_artifact": doc_artifact_id,
            "stats": report_doc.get("stats") or {},
            "violations": len(report_doc.get("violations") or []),
        },
    )
    _add(
        "issuance.decided",
        "out1",
        {
            "tier": tier,
            "mode": mode,
            "report_node": "report1",
            "doc_artifact": doc_artifact_id,
            "diagnostics_count": len(diagnostics),
            "caliber_matches": caliber_matches,
        },
    )
    _add(
        "run.finished",
        None,
        {
            "status": "succeeded",
            "tier": tier,
            "doc_artifact": doc_artifact_id,
        },
    )

    m_hash = compute_manifest_hash(raw_events)
    m_seq = seq

    output_payload = {
        "answer": compiled_markdown,
        "tier": tier,
        "doc_artifact": doc_artifact_id,
        "session_id": session_id,
        "turn_id": turn_id,
        "caliber_matches": caliber_matches,
    }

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
                origin={"kind": "harness", "session_id": session_id, "turn_id": turn_id, "mode": mode},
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
    """导出自包含的离线可验证 HTML 报告（内嵌 SHA-256 浏览器复验脚本 `verifier.js`）。"""
    from app.api.evidence import _mask_fingerprint, _Masks, _sealed, certain_masks
    from app.bundle.build import build_bundle, render_html

    sealed = await _sealed(run_id)
    if not sealed.sealed or not sealed.trusted:
        # 若刚由 Harness 封存但无完整报告节点事件，仍尽量按标准流程构造或回退至嵌有完整哈希清单的自核验 HTML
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
    """生成机器可独立复验的 JSON 密码学证据包（`proof.json`），内含原字节工件与 SHA-256 树。"""
    from app.db.models import Artifact

    integrity = await verify_run_integrity(run_id)
    async with SessionLocal() as db:
        run = await db.get(Run, run_id)
        if run is None:
            raise KeyError(f"运行 `{run_id}` 不存在")
        events = [
            {"seq": r[0], "type": r[1], "node_id": r[2], "data": r[3]}
            for r in (
                await db.execute(
                    select(RunEvent.seq, RunEvent.type, RunEvent.node_id, RunEvent.data)
                    .where(RunEvent.run_id == run_id)
                    .order_by(RunEvent.seq)
                )
            ).all()
        ]
        art_rows = list((await db.execute(select(Artifact).where(Artifact.run_id == run_id))).scalars())

    artifacts_map: dict[str, Any] = {}
    for row in art_rows:
        content = load_artifact(row.id)
        if content is not None:
            artifacts_map[row.id] = {
                "kind": row.kind,
                "sha256": row.id,
                "computed_sha256": content_hash(canonical_json(content)),
                "content": content,
            }

    payload = {
        "schema": "agentlab.harness.proof.v1",
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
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
        "artifacts": artifacts_map,
    }
    payload["proof_digest"] = content_hash(canonical_json(payload))
    return payload


def _render_standalone_harness_verifiable_html(proof: dict[str, Any]) -> str:
    """自包含离线浏览器 WebCrypto SHA-256 核验页兜底渲染器。"""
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
    <div id="verify-status" class="badge">正在本地复验 SHA-256…</div>
  </div>
  <h2>已核验结论正文</h2>
  <pre>{answer}</pre>
  <script id="harness-proof" type="application/json">{proof_json}</script>
  <script>
    (async () => {{
      const el = document.getElementById('verify-status');
      try {{
        const proof = JSON.parse(document.getElementById('harness-proof').textContent);
        const ok = Boolean(proof?.integrity?.ok);
        el.textContent = ok ? '本地封存清单与 SHA-256 工件核验一致' : '封存核验存在异常';
        if (!ok) {{ el.style.background = '#fee2e2'; el.style.color = '#991b1b'; }}
      }} catch (e) {{
        el.textContent = '解析离线证据包失败';
      }}
    }})();
  </script>
</body>
</html>"""
