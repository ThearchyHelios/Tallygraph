"""独立运行用的本地决策适配器（零 `app.*` 依赖）。

供独立包、CLI、外部项目或单元测试直接使用：
- `LocalFactSource` / `LocalCatalogPort`：支持注入内存字典或静态指标/实体；
- `NullLLMPort` / `CallableLLMPort`：未配置模型时返回 None，外部项目可传入任意异步 JSON 函数；
- `FileDecisionRepository`：原子写入 JSON 文件（始终回退 `default_data_dir()`，不再因 `storage_dir=None` 丢数据）；
- `AsyncioJobRunner`：进程内 asyncio 后台任务执行器；
- `LocalApprovalPort`：本地审批与模拟动作记录桩。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import uuid
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from agentlab_harness._io import atomic_write_text, default_data_dir, file_mtime_ns
from agentlab_harness.decision.ports import (
    DecisionPorts,
    EntityInfo,
    GroundingPayload,
    MetricInfo,
    TableSample,
    TurnContext,
)
from agentlab_harness.decision.schema import utc_iso


class LocalFactSource:
    """独立模式事实源：支持可选的内存键值映射，用于嵌入式外部项目或单测。"""

    def __init__(
        self,
        *,
        static_facts: Mapping[str, Any] | None = None,
        turns: Mapping[str, TurnContext] | None = None,
        tables: Mapping[tuple[str, str], TableSample] | None = None,
    ) -> None:
        self._static_facts = dict(static_facts or {})
        self._turns = dict(turns or {})
        self._tables = dict(tables or {})

    async def resolve(
        self,
        refs: list[str],
        *,
        fact_bindings: dict[str, str] | None = None,
        as_of_iso: str | None = None,
        principal: Any = None,
    ) -> GroundingPayload:
        now_iso = as_of_iso or utc_iso()
        out = GroundingPayload()
        pairs: list[tuple[str | None, str]] = []
        for k, uri in (fact_bindings or {}).items():
            if uri:
                pairs.append((str(k).strip(), str(uri).strip()))
        for uri in (refs or []):
            if uri:
                pairs.append((None, str(uri).strip()))
        for fk, uri in pairs:
            if uri in self._static_facts:
                key = fk or uri
                val = self._static_facts[uri]
                out.facts[key] = val
                out.fact_timestamps[key] = now_iso
                out.evidence_refs.append(
                    {
                        "claim": f"静态绑定 `{key}` = {val}",
                        "source": uri,
                        "snapshot_time": now_iso,
                        "formula_or_query": uri,
                        "causal_grade": "deterministic_formula",
                    }
                )
                out.grounded_count += 1
        return out

    async def describe_turn(self, turn_id: str, *, principal: Any = None) -> TurnContext | None:
        return self._turns.get(str(turn_id or "").strip())

    async def sample_table(
        self,
        datasource: str,
        table: str,
        *,
        limit: int = 300,
        principal: Any = None,
    ) -> TableSample | None:
        return self._tables.get((datasource, table))


class LocalCatalogPort:
    """独立模式指标与实体目录适配器。"""

    def __init__(
        self,
        *,
        metrics: list[MetricInfo] | None = None,
        entities: list[EntityInfo] | None = None,
    ) -> None:
        self._metrics = list(metrics or [])
        self._entities = list(entities or [])

    async def list_metrics(self, *, principal: Any = None) -> list[MetricInfo]:
        return list(self._metrics)

    async def list_entities(self, *, principal: Any = None) -> list[EntityInfo]:
        return list(self._entities)

    async def get_metric_history(
        self,
        metric_key: str,
        *,
        limit: int = 60,
        principal: Any = None,
    ) -> MetricInfo | None:
        return next((m for m in self._metrics if m.key == metric_key), None)


class NullLLMPort:
    """无模型接入时的空实现：直接返回 None 触发确定性兜底。"""

    async def complete_json(
        self,
        system: str,
        user: str,
        *,
        temperature: float = 0.0,
        timeout_s: float = 30.0,
    ) -> tuple[dict[str, Any] | None, str | None, str]:
        return None, None, "独立运行模式未配置语言模型端口"


class CallableLLMPort:
    """允许外部项目用一行异步函数接入任意大模型服务。"""

    def __init__(
        self,
        fn: Callable[[str, str], Awaitable[dict[str, Any] | None]],
        *,
        model_id: str = "external-llm",
    ) -> None:
        self._fn = fn
        self._model_id = model_id

    async def complete_json(
        self,
        system: str,
        user: str,
        *,
        temperature: float = 0.0,
        timeout_s: float = 30.0,
    ) -> tuple[dict[str, Any] | None, str | None, str]:
        try:
            res = await asyncio.wait_for(self._fn(system, user), timeout=timeout_s)
            if isinstance(res, dict):
                return res, self._model_id, f"已由模型「{self._model_id}」完成语义推理"
            return None, self._model_id, f"模型「{self._model_id}」未返回 JSON 对象"
        except asyncio.TimeoutError:
            return None, self._model_id, f"模型「{self._model_id}」调用超时"
        except Exception as exc:  # noqa: BLE001
            return None, self._model_id, f"模型「{self._model_id}」调用异常：{type(exc).__name__}"


class FileDecisionRepository:
    """基于本地 JSON 文件的原子仓储（供独立包、CLI 与离线测试使用）。"""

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
        p = self._root() / "logs"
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
        rec["updated_at"] = utc_iso()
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


class AsyncioJobRunner:
    """独立模式进程内任务执行器。"""

    def __init__(self) -> None:
        self._jobs: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, asyncio.Task[Any]] = {}

    async def submit(
        self,
        kind: str,
        fn: Callable[[Any], Awaitable[Any]],
        *,
        dedupe_key: str,
        owner: str,
        title: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        for existing in self._jobs.values():
            if existing.get("dedupe_key") == dedupe_key and existing.get("status") in ("queued", "running"):
                return dict(existing)
        jid = f"djob_{uuid.uuid4().hex[:12]}"
        rec: dict[str, Any] = {
            "id": jid,
            "kind": kind,
            "dedupe_key": dedupe_key,
            "owner": owner,
            "title": title,
            "meta": dict(meta or {}),
            "status": "running",
            "progress": 0,
            "result": None,
            "error": None,
            "created_at": utc_iso(),
        }
        self._jobs[jid] = rec

        class _Ctx:
            def __init__(self, target: dict[str, Any]) -> None:
                self._t = target

            def emit(self, _kind: str = "progress", **data: Any) -> None:
                if "progress" in data:
                    self._t["progress"] = data["progress"]

            def progress(self, pct: int, message: str = "") -> None:
                self._t["progress"] = pct
                if message:
                    self._t["message"] = message

        async def _runner() -> None:
            try:
                res = await fn(_Ctx(rec))
                rec["result"] = res
                rec["status"] = "succeeded"
                rec["progress"] = 100
            except asyncio.CancelledError:
                rec["status"] = "cancelled"
                raise
            except Exception as exc:  # noqa: BLE001
                rec["status"] = "failed"
                rec["error"] = str(exc)

        self._tasks[jid] = asyncio.create_task(_runner())
        return dict(rec)

    async def get(self, job_id: str) -> dict[str, Any] | None:
        hit = self._jobs.get(job_id)
        return dict(hit) if hit else None

    async def cancel(self, job_id: str) -> bool:
        task = self._tasks.get(job_id)
        if task is None or task.done():
            return False
        task.cancel()
        if job_id in self._jobs:
            self._jobs[job_id]["status"] = "cancelled"
        return True


class LocalApprovalPort:
    """独立模式审批与封存桩（无数据库依赖）。"""

    async def request_approval(
        self,
        *,
        decision: Any,
        option: Any,
        actor: str,
        title_prefix: str = "决策审批",
        approval_policy: dict[str, Any] | None = None,
        approvers: list[dict[str, Any]] | None = None,
    ) -> str | None:
        return f"local_task_{uuid.uuid4().hex[:10]}"

    async def seal_decision(
        self,
        *,
        request: Any,
        output: Any,
        facts_snapshot: dict[str, Any],
        policy_snapshot: dict[str, Any],
        assumptions_snapshot: dict[str, Any],
        markdown: str,
    ) -> tuple[str | None, str | None, str | None]:
        payload = {
            "decision_id": getattr(output, "decision_id", ""),
            "request_id": getattr(request, "request_id", ""),
            "status": getattr(output, "status", ""),
            "recommended_option_id": getattr(output, "recommended_option_id", None),
            "facts": facts_snapshot,
            "policy": policy_snapshot,
            "assumptions": assumptions_snapshot,
        }
        digest = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()
        run_id = f"local_run_{getattr(output, 'decision_id', uuid.uuid4().hex[:10])}"
        return run_id, digest, None

    async def dispatch_action_step(
        self,
        *,
        decision: Any,
        option_id: str,
        step: Any,
        step_index: int,
        environment: str,
        explicit_idem_key: str | None,
        actor: str,
        idempotency_key: str,
        action_key: str,
        payload_hash: str,
    ) -> dict[str, Any]:
        eff_state = "simulated" if environment == "simulated" else "confirmed"
        return {
            "action_record_id": None,
            "capability": step.capability,
            "args": step.args,
            "rollback_capability": step.rollback_capability,
            "state": eff_state,
            "connector_mode": "simulated" if environment == "simulated" else "ledger_only",
            "environment": environment,
            "idempotency_key": idempotency_key,
            "payload_hash": payload_hash,
            "simulated": eff_state == "simulated",
            "error": None,
            "response_status": 200,
            "summary": step.description or f"已按 {environment} 环境记录动作 `{step.capability}`",
        }


def build_local_ports(
    *,
    storage_dir: str | Path | None = None,
    llm: Any = None,
    fact_source: Any = None,
    catalog: Any = None,
    repository: Any = None,
    jobs: Any = None,
    approval: Any = None,
) -> DecisionPorts:
    """构建可直接独立运行的本地端口集合。"""
    return DecisionPorts(
        fact_source=fact_source or LocalFactSource(),
        catalog=catalog or LocalCatalogPort(),
        llm=llm or NullLLMPort(),
        repository=repository or FileDecisionRepository(storage_dir=storage_dir),
        jobs=jobs or AsyncioJobRunner(),
        approval=approval or LocalApprovalPort(),
    )


__all__ = [
    "AsyncioJobRunner",
    "CallableLLMPort",
    "FileDecisionRepository",
    "LocalApprovalPort",
    "LocalCatalogPort",
    "LocalFactSource",
    "NullLLMPort",
    "build_local_ports",
]
