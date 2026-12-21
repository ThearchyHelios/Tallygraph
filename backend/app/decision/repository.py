"""基于主平台关系型数据库（SQLite / PostgreSQL）的决策持久化仓储实现。

实现纯内核 `DecisionRepository` 协议，供受管模型、受管决策记录与路径 A 假设推演工作表统一入库，
彻底消除本地 JSON 文件并发竞态与遗漏备份问题。
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import delete, select

from agentlab_harness.decision.schema import utc_iso


class DatabaseDecisionRepository:
    """基于 `SessionLocal` 的 `DecisionRepository` 实现（兼容 SQLite 与 PostgreSQL）。"""

    async def get_model(self, model_id: str, version: str | None = None) -> dict[str, Any] | None:
        from app.db.base import SessionLocal
        from app.db.models_decision import DecisionModelRow

        mid = str(model_id or "").strip()
        if not mid:
            return None
        if "@" in mid and not version:
            mid, version = mid.split("@", 1)

        async with SessionLocal() as db:
            if version:
                row = await db.get(DecisionModelRow, (mid, str(version)))
            else:
                row = (
                    await db.execute(
                        select(DecisionModelRow)
                        .where(DecisionModelRow.model_id == mid)
                        .order_by(DecisionModelRow.updated_at.desc(), DecisionModelRow.version.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
            if row is None:
                return None
            return dict(row.body or {})

    async def list_models(self, *, status: str | None = None) -> list[dict[str, Any]]:
        from app.db.base import SessionLocal
        from app.db.models_decision import DecisionModelRow

        async with SessionLocal() as db:
            stmt = select(DecisionModelRow).order_by(
                DecisionModelRow.industry.asc(),
                DecisionModelRow.model_id.asc(),
                DecisionModelRow.version.desc(),
            )
            if status:
                stmt = stmt.where(DecisionModelRow.status == str(status))
            rows = list((await db.execute(stmt)).scalars())
            return [dict(r.body or {}) for r in rows]

    async def save_model(self, model: dict[str, Any]) -> dict[str, Any]:
        from app.db.base import SessionLocal
        from app.db.models_decision import DecisionModelRow

        rec = dict(model)
        mid = str(rec.get("model_id") or "").strip()
        if not mid:
            raise ValueError("model_id 不能为空")
        ver = str(rec.get("version") or "1.0.0").strip()
        now = utc_iso()
        rec["model_id"] = mid
        rec["version"] = ver
        rec.setdefault("created_at", now)
        rec["updated_at"] = now

        async with SessionLocal() as db:
            row = await db.get(DecisionModelRow, (mid, ver))
            if row is None:
                row = DecisionModelRow(
                    model_id=mid,
                    version=ver,
                    title=str(rec.get("title") or mid)[:200],
                    industry=str(rec.get("industry") or "")[:80],
                    decision_domain=str(rec.get("decision_domain") or "")[:120],
                    status=str(rec.get("status") or "draft")[:24],
                    source=str(rec.get("source") or "custom")[:24],
                    compute=str(rec.get("compute") or "formula")[:24],
                    created_by=str(rec["created_by"])[:100] if rec.get("created_by") else None,
                    body=rec,
                )
                db.add(row)
            else:
                row.title = str(rec.get("title") or mid)[:200]
                row.industry = str(rec.get("industry") or "")[:80]
                row.decision_domain = str(rec.get("decision_domain") or "")[:120]
                row.status = str(rec.get("status") or row.status)[:24]
                row.source = str(rec.get("source") or row.source)[:24]
                row.compute = str(rec.get("compute") or row.compute)[:24]
                row.body = rec
            await db.commit()
        return dict(rec)

    async def delete_model(self, model_id: str) -> bool:
        from app.db.base import SessionLocal
        from app.db.models_decision import DecisionModelRow

        mid = str(model_id or "").strip()
        if not mid:
            return False
        ver: str | None = None
        if "@" in mid:
            mid, ver = mid.split("@", 1)

        async with SessionLocal() as db:
            stmt = delete(DecisionModelRow).where(DecisionModelRow.model_id == mid)
            if ver:
                stmt = stmt.where(DecisionModelRow.version == ver)
            res = await db.execute(stmt)
            await db.commit()
            return bool(res.rowcount and res.rowcount > 0)

    async def save_record(self, record: dict[str, Any]) -> None:
        from app.db.base import SessionLocal
        from app.db.models_decision import DecisionRecordRow

        rec = dict(record)
        did = str(rec.get("decision_id") or "").strip()
        if not did:
            return
        now = utc_iso()
        rec.setdefault("created_at", now)
        rec["updated_at"] = now

        out = rec.get("output") if isinstance(rec.get("output"), dict) else {}
        req = rec.get("request") if isinstance(rec.get("request"), dict) else {}
        method_used = out.get("method_used") if isinstance(out.get("method_used"), dict) else {}
        raw_mid = str(rec.get("model_id") or method_used.get("method_id") or req.get("method_id") or "")
        model_id = raw_mid.split("@", 1)[0]
        model_ver = str(rec.get("model_version") or (raw_mid.split("@", 1)[1] if "@" in raw_mid else "1.0.0"))

        async with SessionLocal() as db:
            row = await db.get(DecisionRecordRow, did)
            if row is None:
                row = DecisionRecordRow(
                    decision_id=did,
                    request_id=str(rec.get("request_id") or out.get("request_id") or req.get("request_id") or "")[:80],
                    model_id=model_id[:80],
                    model_version=model_ver[:32],
                    decision_domain=str(rec.get("decision_domain") or out.get("decision_domain") or req.get("decision_domain") or "")[:120],
                    trigger_event=str(rec.get("trigger_event") or req.get("trigger_event") or ""),
                    status=str(rec.get("status") or out.get("status") or "RECOMMENDED")[:24],
                    autonomy_level=str(rec.get("autonomy_level") or out.get("autonomy_level") or "L2")[:8],
                    recommended_option_id=rec.get("recommended_option_id") or out.get("recommended_option_id"),
                    chosen_option_id=rec.get("chosen_option_id"),
                    approval_task_id=rec.get("approval_task_id"),
                    approval_status=str(rec.get("approval_status") or "not_submitted")[:24],
                    owner_key=str(rec["owner_key"])[:120] if rec.get("owner_key") else None,
                    run_id=rec.get("run_id") or out.get("run_id"),
                    manifest_hash=rec.get("manifest_hash") or out.get("manifest_hash"),
                    body=rec,
                    outcome=rec.get("outcome") if isinstance(rec.get("outcome"), dict) else None,
                )
                db.add(row)
            else:
                row.status = str(rec.get("status") or out.get("status") or row.status)[:24]
                row.recommended_option_id = rec.get("recommended_option_id") or out.get("recommended_option_id") or row.recommended_option_id
                row.chosen_option_id = rec.get("chosen_option_id") or row.chosen_option_id
                row.approval_task_id = rec.get("approval_task_id") or row.approval_task_id
                row.approval_status = str(rec.get("approval_status") or row.approval_status)[:24]
                row.run_id = rec.get("run_id") or out.get("run_id") or row.run_id
                row.manifest_hash = rec.get("manifest_hash") or out.get("manifest_hash") or row.manifest_hash
                row.body = rec
                if isinstance(rec.get("outcome"), dict):
                    row.outcome = rec["outcome"]
            await db.commit()

    async def get_record(self, decision_id: str) -> dict[str, Any] | None:
        from app.db.base import SessionLocal
        from app.db.models_decision import DecisionRecordRow

        did = str(decision_id or "").strip()
        if not did:
            return None
        async with SessionLocal() as db:
            row = await db.get(DecisionRecordRow, did)
            if row is None:
                return None
            data = dict(row.body or {})
            if row.outcome is not None:
                data["outcome"] = dict(row.outcome)
            data.setdefault("decision_id", row.decision_id)
            data.setdefault("approval_task_id", row.approval_task_id)
            data.setdefault("approval_status", row.approval_status)
            data.setdefault("chosen_option_id", row.chosen_option_id)
            return data

    async def list_records(self, **filters: Any) -> list[dict[str, Any]]:
        from app.db.base import SessionLocal
        from app.db.models_decision import DecisionRecordRow

        limit = max(1, min(200, int(filters.get("limit") or 50)))
        owner_key = filters.get("owner_key")
        status = filters.get("status")
        model_id = filters.get("model_id") or filters.get("method_id")
        decision_domain = filters.get("decision_domain")

        async with SessionLocal() as db:
            stmt = select(DecisionRecordRow).order_by(DecisionRecordRow.created_at.desc()).limit(limit)
            if owner_key:
                stmt = stmt.where(DecisionRecordRow.owner_key == str(owner_key))
            if status:
                stmt = stmt.where(DecisionRecordRow.status == str(status))
            if model_id:
                stmt = stmt.where(DecisionRecordRow.model_id == str(model_id).split("@", 1)[0])
            if decision_domain:
                stmt = stmt.where(DecisionRecordRow.decision_domain == str(decision_domain))
            rows = list((await db.execute(stmt)).scalars())
            out: list[dict[str, Any]] = []
            for row in rows:
                item = dict(row.body or {})
                item.setdefault("decision_id", row.decision_id)
                item.setdefault("status", row.status)
                item.setdefault("model_id", row.model_id)
                item.setdefault("approval_status", row.approval_status)
                if row.outcome is not None:
                    item["outcome"] = dict(row.outcome)
                out.append(item)
            return out

    async def save_worksheet(self, worksheet: dict[str, Any]) -> dict[str, Any]:
        from app.db.base import SessionLocal
        from app.db.models_decision import DecisionWorksheetRow

        rec = dict(worksheet)
        ws_id = str(rec.get("worksheet_id") or f"ws_{uuid.uuid4().hex[:12]}").strip()
        now = utc_iso()
        rec["worksheet_id"] = ws_id
        rec.setdefault("created_at", now)
        rec["updated_at"] = now

        async with SessionLocal() as db:
            row = await db.get(DecisionWorksheetRow, ws_id)
            if row is None:
                row = DecisionWorksheetRow(
                    worksheet_id=ws_id,
                    problem=str(rec.get("problem") or ""),
                    turn_id=str(rec["turn_id"])[:64] if rec.get("turn_id") else None,
                    owner_key=str(rec["owner_key"])[:120] if rec.get("owner_key") else None,
                    promoted_model_id=str(rec["promoted_model_id"])[:80] if rec.get("promoted_model_id") else None,
                    body=rec,
                )
                db.add(row)
            else:
                row.problem = str(rec.get("problem") or row.problem)
                row.turn_id = str(rec["turn_id"])[:64] if rec.get("turn_id") else row.turn_id
                row.promoted_model_id = str(rec["promoted_model_id"])[:80] if rec.get("promoted_model_id") else row.promoted_model_id
                row.body = rec
            await db.commit()
        return dict(rec)

    async def get_worksheet(self, worksheet_id: str) -> dict[str, Any] | None:
        from app.db.base import SessionLocal
        from app.db.models_decision import DecisionWorksheetRow

        ws_id = str(worksheet_id or "").strip()
        if not ws_id:
            return None
        async with SessionLocal() as db:
            row = await db.get(DecisionWorksheetRow, ws_id)
            return dict(row.body or {}) if row is not None else None

    async def list_worksheets(self, *, owner_key: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        from app.db.base import SessionLocal
        from app.db.models_decision import DecisionWorksheetRow

        async with SessionLocal() as db:
            stmt = select(DecisionWorksheetRow).order_by(DecisionWorksheetRow.updated_at.desc()).limit(max(1, min(200, int(limit))))
            if owner_key:
                stmt = stmt.where(DecisionWorksheetRow.owner_key == str(owner_key))
            rows = list((await db.execute(stmt)).scalars())
            return [dict(r.body or {}) for r in rows]


__all__ = ["DatabaseDecisionRepository"]
