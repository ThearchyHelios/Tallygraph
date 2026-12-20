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
import uuid
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from agentlab_harness.decision.ports import (
    DecisionPorts,
    EntityInfo,
    GroundingPayload,
    MetricInfo,
    TableSample,
    TurnContext,
)
from agentlab_harness.decision.repository_file import FileDecisionRepository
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
        forecasts: dict[str, Any] | None = None,
    ) -> None:
        self._metrics = list(metrics or [])
        self._entities = list(entities or [])
        self._forecasts = dict(forecasts or {})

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

    async def forecast_metric(
        self,
        metric_key: str,
        *,
        horizon: int = 1,
        principal: Any = None,
    ) -> Any:
        return self._forecasts.get(metric_key)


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
