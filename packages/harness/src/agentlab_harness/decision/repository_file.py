"""独立运行模式下的原子 JSON 文件仓储实现（`FileDecisionRepository`，零 `app.*` 依赖）。

供独立包、CLI、第三方嵌入式项目与离线单测使用；主平台运行时由 `DatabaseDecisionRepository` 取代。
始终回退 `default_data_dir() / "harness" / "decisions"`，杜绝 `storage_dir=None` 重启丢数据问题。
"""
from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path
from typing import Any

from agentlab_harness._io import atomic_write_text, default_data_dir, file_mtime_ns
from agentlab_harness.decision.schema import utc_iso


class FileDecisionRepository:
    """实现 `DecisionRepository` 协议的本地文件原子仓储。"""

    def __init__(self, storage_dir: str | Path | None = None) -> None:
        self._explicit_dir = Path(storage_dir).resolve() if storage_dir is not None else None
        self._lock = threading.RLock()
        self._models_mtime = -1
        self._worksheets_mtime = -1
        self._models: dict[str, dict[str, Any]] = {}
        self._worksheets: dict[str, dict[str, Any]] = {}

    def _root(self) -> Path:
        base = self._explicit_dir if self._explicit_dir is not None else (default_data_dir() / "harness" / "decisions")
        base.mkdir(parents=True, exist_ok=True)
        return base

    def _models_path(self) -> Path:
        return self._root() / "models.json"

    def _worksheets_path(self) -> Path:
        return self._root() / "worksheets.json"

    def _records_dir(self) -> Path:
        p = self._root() / "records"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _reload_models(self) -> None:
        p = self._models_path()
        mt = file_mtime_ns(p)
        if mt == self._models_mtime:
            return
        self._models_mtime = mt
        if not p.exists():
            self._models = {}
            return
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                self._models = {
                    f"{m['model_id']}@{m.get('version', '1.0.0')}": dict(m)
                    for m in raw
                    if isinstance(m, dict) and m.get("model_id")
                }
        except Exception:  # noqa: BLE001
            self._models = {}

    def _flush_models(self) -> None:
        p = self._models_path()
        atomic_write_text(p, json.dumps(list(self._models.values()), ensure_ascii=False, indent=2) + "\n")
        self._models_mtime = file_mtime_ns(p)

    def _reload_worksheets(self) -> None:
        p = self._worksheets_path()
        mt = file_mtime_ns(p)
        if mt == self._worksheets_mtime:
            return
        self._worksheets_mtime = mt
        if not p.exists():
            self._worksheets = {}
            return
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                self._worksheets = {
                    str(w["worksheet_id"]): dict(w)
                    for w in raw
                    if isinstance(w, dict) and w.get("worksheet_id")
                }
        except Exception:  # noqa: BLE001
            self._worksheets = {}

    def _flush_worksheets(self) -> None:
        p = self._worksheets_path()
        atomic_write_text(p, json.dumps(list(self._worksheets.values()), ensure_ascii=False, indent=2) + "\n")
        self._worksheets_mtime = file_mtime_ns(p)

    async def get_model(self, model_id: str, version: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            self._reload_models()
            if version:
                found = self._models.get(f"{model_id}@{version}")
                return dict(found) if found else None
            if model_id in self._models:
                return dict(self._models[model_id])
            candidates = [m for m in self._models.values() if m.get("model_id") == model_id]
            if not candidates:
                return None
            candidates.sort(key=lambda m: str(m.get("updated_at") or m.get("version") or ""), reverse=True)
            return dict(candidates[0])

    async def list_models(self, *, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            self._reload_models()
            items = [dict(m) for m in self._models.values()]
            if status:
                items = [m for m in items if m.get("status") == status]
            items.sort(key=lambda m: (str(m.get("model_id") or ""), str(m.get("version") or "")))
            return items

    async def save_model(self, model: dict[str, Any]) -> dict[str, Any]:
        rec = dict(model)
        rec.setdefault("version", "1.0.0")
        now = utc_iso()
        rec.setdefault("created_at", now)
        rec["updated_at"] = now
        key = f"{rec['model_id']}@{rec['version']}"
        with self._lock:
            self._reload_models()
            self._models[key] = rec
            self._flush_models()
        return dict(rec)

    async def delete_model(self, model_id: str) -> bool:
        with self._lock:
            self._reload_models()
            keys = [k for k, v in self._models.items() if k == model_id or v.get("model_id") == model_id]
            if not keys:
                return False
            for k in keys:
                self._models.pop(k, None)
            self._flush_models()
            return True

    async def save_record(self, record: dict[str, Any]) -> None:
        did = str(record.get("decision_id") or "").strip()
        if not did:
            return
        safe_id = "".join(ch for ch in did if ch.isalnum() or ch in ("-", "_"))
        path = self._records_dir() / f"{safe_id}.json"
        atomic_write_text(path, json.dumps(record, ensure_ascii=False, indent=2) + "\n")

    async def get_record(self, decision_id: str) -> dict[str, Any] | None:
        safe_id = "".join(ch for ch in str(decision_id or "") if ch.isalnum() or ch in ("-", "_"))
        path = self._records_dir() / f"{safe_id}.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:  # noqa: BLE001
            return None

    async def list_records(self, **filters: Any) -> list[dict[str, Any]]:
        limit = int(filters.get("limit") or 50)
        owner_key = filters.get("owner_key")
        status = filters.get("status")
        model_id = filters.get("model_id") or filters.get("method_id")
        out: list[dict[str, Any]] = []
        for p in sorted(self._records_dir().glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(rec, dict):
                continue
            if owner_key and rec.get("owner_key") not in (None, "", owner_key):
                continue
            if status and rec.get("status") != status:
                continue
            if model_id and rec.get("model_id") != model_id and (rec.get("method_used") or {}).get("method_id") != model_id:
                continue
            out.append(rec)
            if len(out) >= limit:
                break
        return out

    async def save_worksheet(self, worksheet: dict[str, Any]) -> dict[str, Any]:
        rec = dict(worksheet)
        rec.setdefault("worksheet_id", f"ws_{uuid.uuid4().hex[:12]}")
        now = utc_iso()
        rec.setdefault("created_at", now)
        rec["updated_at"] = now
        with self._lock:
            self._reload_worksheets()
            self._worksheets[str(rec["worksheet_id"])] = rec
            self._flush_worksheets()
        return dict(rec)

    async def get_worksheet(self, worksheet_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._reload_worksheets()
            hit = self._worksheets.get(str(worksheet_id))
            return dict(hit) if hit else None

    async def list_worksheets(self, *, owner_key: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            self._reload_worksheets()
            items = [dict(w) for w in self._worksheets.values()]
            if owner_key:
                items = [w for w in items if w.get("owner_key") in (None, "", owner_key)]
            items.sort(key=lambda w: str(w.get("updated_at") or w.get("created_at") or ""), reverse=True)
            return items[:limit]


__all__ = ["FileDecisionRepository"]
