"""12. `runtime` — 可嵌入外部项目的顶层 `Harness` 门面、独立 ASGI 工厂与 FastAPI 挂载器。

面向“将该套 Full Harness 框架方便嵌入任意外部 Python / FastAPI 项目”的核心入口：
```python
from agentlab_harness import Harness, create_harness_app, mount_harness

async with Harness(workspace="./my_project", data_dir="./.harness_data") as h:
    await h.register_sqlite("sales", "./sales.db")

    @h.tool(description="查询库存告警")
    def stock_alert(sku: str) -> dict:
        return {"sku": sku, "status": "ok"}

    turn = await h.ask("上月营收是多少？")
    print(turn["tier"], turn["answer"])
```
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar
import hmac
import os
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Iterable

try:
    from starlette.requests import Request
except ImportError:  # pragma: no cover
    Request = Any  # type: ignore[misc,assignment]

from agentlab_harness.bus import HarnessBus, HarnessEvent, harness_bus
from agentlab_harness.config import (
    HarnessConfig,
    HarnessMode,
    export_workspace_from_db,
    load_config,
    sync_workspace_to_db,
)
from agentlab_harness.decision import (
    DecisionEngine,
    _ACTIVE_DECISION_ENGINE,
    decision_engine,
)
from agentlab_harness.permission import PermissionBroker, permission_broker
from agentlab_harness.plugin import HookRegistry, ToolRegistry
from agentlab_harness.session import (
    HarnessSessionManager,
    _ACTIVE_SESSION_MANAGER,
    session_manager,
)
from agentlab_harness.webhooks import WebhookManager, webhook_manager

_ACTIVE_WEBHOOK_MANAGER: ContextVar[WebhookManager | None] = ContextVar(
    "agentlab_active_harness_webhook_manager",
    default=None,
)


def get_active_webhook_manager() -> WebhookManager:
    return _ACTIVE_WEBHOOK_MANAGER.get() or webhook_manager


def _normalize_api_keys(api_keys: str | Iterable[str] | None) -> tuple[str, ...]:
    keys: list[str] = []
    if isinstance(api_keys, str):
        keys.extend(k.strip() for k in api_keys.split(",") if k.strip())
    elif api_keys is not None:
        for item in api_keys:
            s = str(item or "").strip()
            if s:
                keys.append(s)
    if not keys:
        env_keys = os.environ.get("AGENTLAB_HARNESS_API_KEYS", "")
        keys.extend(k.strip() for k in env_keys.split(",") if k.strip())
    return tuple(dict.fromkeys(keys))


def _check_bearer_api_key(auth_header: str | None, x_api_key: str | None, allowed: tuple[str, ...]) -> bool:
    if not allowed:
        return True
    token = ""
    if auth_header:
        parts = auth_header.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            token = parts[1].strip()
    if not token and x_api_key:
        token = x_api_key.strip()
    if not token:
        return False
    return any(hmac.compare_digest(token, k) for k in allowed)


class Harness:
    """可直接嵌入任意外部 Python 应用的一体化 Full Harness 运行时门面。"""

    def __init__(
        self,
        *,
        workspace: str | Path | None = None,
        data_dir: str | Path | None = None,
        config: HarnessConfig | dict[str, Any] | None = None,
        model: dict[str, Any] | None = None,
        permissions: dict[str, str] | None = None,
        api_keys: str | Iterable[str] | None = None,
        auto_sync: bool = False,
        isolated: bool = True,
    ) -> None:
        self.workspace_dir: Path | None = Path(workspace).resolve() if workspace else None
        self.data_dir: Path | None = Path(data_dir).resolve() if data_dir else None
        self._explicit_config = (
            HarnessConfig.model_validate(config)
            if isinstance(config, dict)
            else config
        )
        self._model_override = dict(model) if isinstance(model, dict) else None
        self._permissions_override = dict(permissions) if isinstance(permissions, dict) else None
        self.api_keys = _normalize_api_keys(api_keys)
        self._auto_sync = auto_sync
        self._started = False
        self._prev_data_dir: Path | None = None

        self.bus = HarnessBus() if isolated else harness_bus
        self.permissions = PermissionBroker(bus=self.bus) if isolated else permission_broker
        self.tools = ToolRegistry()
        self.hooks = HookRegistry()
        wh_dir = (self.data_dir / "harness") if (isolated and self.data_dir is not None) else None
        sess_dir = (self.data_dir / "harness" / "sessions") if (isolated and self.data_dir is not None) else None
        dec_dir = (self.data_dir / "harness" / "decisions") if (isolated and self.data_dir is not None) else None
        self.webhooks = WebhookManager(bus=self.bus, storage_dir=wh_dir) if isolated else webhook_manager
        self.decisions = DecisionEngine(bus=self.bus, storage_dir=dec_dir) if isolated else decision_engine
        self.sessions = (
            HarnessSessionManager(
                bus=self.bus,
                permissions=self.permissions,
                extra_tools=self.tools,
                hooks=self.hooks,
                storage_dir=sess_dir,
            )
            if isolated
            else session_manager
        )

    def _effective_config(self) -> tuple[HarnessConfig, Path, Path | None]:
        if self._explicit_config is not None:
            cfg = self._explicit_config.model_copy(deep=True)
            ws_root = self.workspace_dir or Path.cwd().resolve()
            cfg_path = None
        else:
            cfg, ws_root, cfg_path = load_config(self.workspace_dir)

        if self._model_override:
            m_data = cfg.model.model_dump()
            m_data.update({k: v for k, v in self._model_override.items() if v is not None})
            cfg.model = cfg.model.model_validate(m_data)
        if self._permissions_override:
            for k, v in self._permissions_override.items():
                if v in ("allow", "ask", "deny"):
                    cfg.permissions[k] = v  # type: ignore[assignment]
        return cfg, ws_root, cfg_path

    async def start(self) -> "Harness":
        """初始化底层持久化存储、同步工作区声明与配置 Webhook。"""
        if self._started:
            return self
        has_platform_db = False
        try:
            from app.core.config import settings
            from app.db.base import SessionLocal, init_db, rebind_sqlite_data_dir

            has_platform_db = True
        except ImportError:
            settings = None  # type: ignore[assignment]
            SessionLocal = None  # type: ignore[assignment]
            init_db = None  # type: ignore[assignment]
            rebind_sqlite_data_dir = None  # type: ignore[assignment]

        if has_platform_db:
            if self.data_dir is not None and Path(settings.data_dir).resolve() != self.data_dir:
                self._prev_data_dir = Path(settings.data_dir).resolve()
                await rebind_sqlite_data_dir(self.data_dir)
            await init_db()

        self.sessions.reap_stale_running_sessions()
        cfg, _, _ = self._effective_config()
        if cfg.webhooks:
            self.webhooks.sync_from_config(cfg.webhooks)
        if has_platform_db and self._auto_sync and self.workspace_dir is not None:
            async with SessionLocal() as db:
                await sync_workspace_to_db(db, start_dir=self.workspace_dir)
        self._started = True
        return self

    async def close(self) -> None:
        """优雅刷出在途 Webhook、恢复外层数据库连接并释放资源。"""
        try:
            await self.webhooks.flush(timeout_s=3.0)
        except Exception:  # noqa: BLE001
            pass
        if self._prev_data_dir is not None:
            try:
                from app.db.base import rebind_sqlite_data_dir

                await rebind_sqlite_data_dir(self._prev_data_dir)
            except Exception:  # noqa: BLE001
                pass
            self._prev_data_dir = None
        self._started = False

    async def __aenter__(self) -> "Harness":
        return await self.start()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    # -- 插件扩展 API --------------------------------------------------------

    def tool(
        self,
        func: Callable[..., Any] | None = None,
        *,
        name: str | None = None,
        description: str | None = None,
        category: str = "custom_tool",
        args_schema: Any = None,
        record_evidence: bool = False,
    ) -> Any:
        """装饰器：向当前 Harness 实例注册自定义同步/异步工具。"""
        return self.tools.register(
            func,
            name=name,
            description=description,
            category=category,
            args_schema=args_schema,
            record_evidence=record_evidence,
        )

    def register_http_tool(
        self,
        name: str,
        url: str,
        *,
        method: str = "GET",
        description: str = "",
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
        timeout_s: int = 15,
        category: str = "external_http",
        record_evidence: bool = False,
    ) -> Any:
        """声明式注册外部 HTTP API 工具。"""
        return self.tools.register_http_tool(
            name=name,
            url=url,
            method=method,
            description=description,
            headers=headers,
            allow_private=allow_private,
            timeout_s=timeout_s,
            category=category,
            record_evidence=record_evidence,
        )

    def hook(self, event: str, fn: Callable[..., Any] | None = None) -> Any:
        """装饰器：注册生命周期中间件钩子（before_turn / after_turn / before_tool / after_tool / on_diagnostic / on_seal / on_solidify）。"""
        return self.hooks.on(event, fn)

    def decision_method(
        self,
        func: Callable[..., Any] | None = None,
        *,
        method_id: str,
        domain: str,
        title: str | None = None,
        description: str = "",
        default_autonomy: Any = "L2",
        freshness_ttl_seconds: int = 900,
        ttl_seconds: int = 14400,
        required_approver_role: str = "业务负责人审批",
        required_facts: tuple[str, ...] = (),
        default_objectives: list[Any] | None = None,
        default_hard_constraints: list[str] | None = None,
        default_policy: dict[str, Any] | None = None,
        default_assumptions: dict[str, Any] | None = None,
        l3_guardrails: list[str] | None = None,
        tunable_params: list[Any] | None = None,
        stress_distributions: list[Any] | None = None,
        fact_schema: list[dict[str, Any]] | None = None,
        policy_schema: list[dict[str, Any]] | None = None,
        golden_cases: list[dict[str, Any]] | None = None,
        execution_engine: str = "deterministic_python_solver",
        ui_schema: dict[str, Any] | None = None,
        eligibility_fn: Callable[..., Any] | None = None,
        forward_model_fn: Callable[..., Any] | None = None,
        policy_version: str = "pol_custom_v1",
    ) -> Any:
        """装饰器：向当前 Harness 实例注册垂直行业确定性决策方法（Method-as-Code）。"""
        return self.decisions.registry.register(
            func,
            method_id=method_id,
            domain=domain,
            title=title,
            description=description,
            default_autonomy=default_autonomy,
            freshness_ttl_seconds=freshness_ttl_seconds,
            ttl_seconds=ttl_seconds,
            required_approver_role=required_approver_role,
            required_facts=required_facts,
            default_objectives=default_objectives,
            default_hard_constraints=default_hard_constraints,
            default_policy=default_policy,
            default_assumptions=default_assumptions,
            l3_guardrails=l3_guardrails,
            tunable_params=tunable_params,
            stress_distributions=stress_distributions,
            fact_schema=fact_schema,
            policy_schema=policy_schema,
            golden_cases=golden_cases,
            execution_engine=execution_engine,
            ui_schema=ui_schema,
            eligibility_fn=eligibility_fn,
            forward_model_fn=forward_model_fn,
            policy_version=policy_version,
        )

    async def decide(self, request_payload: dict[str, Any] | Any, *, seal: bool = True) -> dict[str, Any]:
        """执行 Stage 1–5 企业决策评估、有界模拟、6 项 Pre-Flight 门禁与 SHA-256 封存。"""
        await self.start()
        out = await self.decisions.evaluate(request_payload, persist=True, seal=seal)
        return out.model_dump()

    async def simulate_decision(
        self,
        decision_id: str,
        *,
        assumptions_override: dict[str, Any] | None = None,
        policy_overrides: dict[str, Any] | None = None,
        hard_constraints: list[str] | None = None,
        simulation_config: dict[str, Any] | None = None,
        facts_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """基于已封存决策快照执行无副作用重演、LHS 采样或固定种子蒙特卡洛压力测试。"""
        await self.start()
        out = await self.decisions.simulate(
            decision_id,
            assumptions_override=assumptions_override,
            policy_overrides=policy_overrides,
            hard_constraints=hard_constraints,
            simulation_config=simulation_config,
            facts_override=facts_override,
        )
        return out.model_dump()

    async def submit_decision_approval(self, decision_id: str, **kwargs: Any) -> dict[str, Any]:
        """为受管决策单提交待办审批任务。"""
        await self.start()
        return await self.decisions.submit_approval(decision_id, **kwargs)

    async def execute_decision(self, decision_id: str, **kwargs: Any) -> dict[str, Any]:
        """Experimental：外部多步写回（需启用 AGENTLAB_DECISION_EXPERIMENTAL=1）。"""
        await self.start()
        res = await self.decisions.execute_experimental_writeback(decision_id, kwargs)
        return res.model_dump()

    async def record_decision_outcome(
        self,
        decision_id: str,
        actual_metrics: dict[str, float],
        *,
        observed_at: str | None = None,
        notes: str = "",
        actor: str = "system",
        drift_threshold: float = 0.10,
    ) -> dict[str, Any]:
        """Stage 7：回写事后实测业务结果并计算 Decision Drift。"""
        await self.start()
        _, rep = await self.decisions.record_outcome(
            decision_id,
            {"actual_metrics": actual_metrics, "observed_at": observed_at, "notes": notes, "actor": actor},
            drift_threshold=drift_threshold,
        )
        return rep.model_dump()

    async def replay_decision_policy(
        self,
        method_id: str | None = None,
        *,
        decision_domain: str | None = None,
        target_method_id: str | None = None,
        policy_overrides: dict[str, Any] | None = None,
        assumptions_override: dict[str, Any] | None = None,
        hard_constraints_override: list[str] | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        """Experimental：基于历史封存决策快照执行策略回放。"""
        from agentlab_harness.decision.experimental.replay import run_policy_replay
        from agentlab_harness.decision.schema import PolicyReplayRequest

        await self.start()
        rows = await self.decisions.list_records(method_id=method_id, decision_domain=decision_domain, limit=limit)
        req = PolicyReplayRequest(
            method_id=method_id,
            decision_domain=decision_domain,
            target_method_id=target_method_id,
            policy_overrides=dict(policy_overrides or {}),
            assumptions_override=dict(assumptions_override or {}),
            hard_constraints_override=hard_constraints_override,
            limit=limit,
        )
        rep = await run_policy_replay(rows, req, lambda r: self.decisions.evaluate(r, persist=False, seal=False))
        return rep.model_dump()

    def register_decision_trigger(self, spec: dict[str, Any] | Any) -> dict[str, Any]:
        return self.decisions.triggers.register(spec).model_dump()

    def register_webhook(
        self,
        url: str,
        *,
        events: list[str] | None = None,
        secret: str | None = None,
        allow_private: bool = False,
        description: str = "",
    ) -> dict[str, Any]:
        return self.webhooks.register(
            url,
            events=events,
            secret=secret,
            allow_private=allow_private,
            description=description,
        )

    # -- 数据源与口径便捷注册 -------------------------------------------------

    async def register_datasource(
        self,
        name: str,
        kind: str,
        *,
        database: str = "",
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        description: str = "",
        readonly: bool = True,
        mask_columns: list[str] | None = None,
        introspect: bool = True,
    ) -> dict[str, Any]:
        """幂等注册或更新数据源，可选立即反射物理表结构。"""
        from sqlalchemy import select
        from app.api.datasources import _reserved_reason
        from app.core.crypto import encrypt
        from app.data.introspect import introspect as introspect_datasource
        from app.db.base import SessionLocal
        from app.db.models import DataSource

        await self.start()
        if reason := _reserved_reason(kind, database):
            raise ValueError(reason)
        async with SessionLocal() as db:
            row = (
                await db.execute(select(DataSource).where(DataSource.name == name))
            ).scalar_one_or_none()
            opts = {"mask_columns": list(mask_columns)} if mask_columns else {}
            if row is None:
                row = DataSource(
                    name=name,
                    kind=kind,
                    host=host,
                    port=port,
                    database=database,
                    username=username,
                    password=encrypt(password) if password else None,
                    description=description,
                    readonly=readonly,
                    options=opts,
                )
                db.add(row)
                await db.flush()
            else:
                row.kind = kind
                row.host = host
                row.port = port
                row.database = database
                row.username = username
                if password is not None:
                    row.password = encrypt(password)
                if description:
                    row.description = description
                row.readonly = readonly
                if mask_columns is not None:
                    row.options = opts

            if introspect:
                try:
                    row.schema_cache = await introspect_datasource(row)
                except Exception:  # noqa: BLE001
                    pass
            await db.commit()
            await db.refresh(row)
            tables = ((row.schema_cache or {}).get("tables") or {}) if isinstance(row.schema_cache, dict) else {}
            return {
                "id": row.id,
                "name": row.name,
                "kind": row.kind,
                "readonly": row.readonly,
                "tables_count": len(tables),
                "tables": sorted(tables.keys()),
            }

    async def register_sqlite(
        self,
        name: str,
        path: str | Path,
        *,
        description: str = "",
        readonly: bool = True,
        mask_columns: list[str] | None = None,
        introspect: bool = True,
    ) -> dict[str, Any]:
        """一键挂载本地 SQLite 数据库为受管只读数据源。"""
        return await self.register_datasource(
            name=name,
            kind="sqlite",
            database=str(Path(path).resolve()),
            description=description,
            readonly=readonly,
            mask_columns=mask_columns,
            introspect=introspect,
        )

    async def register_metric(
        self,
        key: str,
        name: str,
        *,
        datasource: str,
        table_name: str,
        sql_expression: str,
        date_column: str | None = None,
        filter_sql: str | None = None,
        default_filters: list[dict[str, Any]] | None = None,
        dimensions: list[dict[str, Any]] | None = None,
        description: str = "",
        unit: str | None = None,
    ) -> dict[str, Any]:
        """以编程方式登记受管语义指标（SemanticMetric），立即纳入口径等价证明与归因体系。"""
        from sqlalchemy import select
        from app.data.semantic_metrics import create_metric, metric_to_dict, update_metric
        from app.db.base import SessionLocal
        from app.db.models import DataSource, SemanticMetric

        await self.start()
        eff_filter_sql = filter_sql
        if eff_filter_sql is None and default_filters:
            clauses: list[str] = []
            for item in default_filters:
                col = str(item.get("column") or "").strip()
                op = str(item.get("op") or "=").strip().upper()
                val = item.get("value")
                if not col:
                    continue
                if val is None:
                    clauses.append(f"{col} IS NULL" if op in ("=", "IS") else f"{col} IS NOT NULL")
                elif isinstance(val, bool):
                    clauses.append(f"{col} {op} {1 if val else 0}")
                elif isinstance(val, (int, float)):
                    clauses.append(f"{col} {op} {val}")
                else:
                    escaped = str(val).replace("'", "''")
                    clauses.append(f"{col} {op} '{escaped}'")
            eff_filter_sql = " AND ".join(clauses)

        async with SessionLocal() as db:
            ds = (
                await db.execute(
                    select(DataSource).where((DataSource.name == datasource) | (DataSource.id == datasource))
                )
            ).scalar_one_or_none()
            if ds is None:
                raise ValueError(f"数据源 `{datasource}` 不存在，请先调用 `register_datasource` / `register_sqlite`")

            payload: dict[str, Any] = {
                "key": key,
                "name": name,
                "source_id": ds.id,
                "table_name": table_name,
                "sql_expression": sql_expression,
                "description": description,
            }
            if date_column:
                payload["date_column"] = date_column
            if eff_filter_sql is not None:
                payload["filter_sql"] = eff_filter_sql
            if dimensions is not None:
                payload["dimensions"] = dimensions
            if unit is not None:
                payload["unit"] = unit

            existing = (
                await db.execute(select(SemanticMetric).where(SemanticMetric.key == key))
            ).scalar_one_or_none()
            if existing is not None:
                updated, updated_ds = await update_metric(db, existing.id, payload)
                await db.commit()
                return metric_to_dict(updated, source_name=updated_ds.name)

            created, created_ds = await create_metric(db, payload)
            await db.commit()
            return metric_to_dict(created, source_name=created_ds.name)

    async def sync_workspace(self) -> dict[str, Any]:
        from app.db.base import SessionLocal

        await self.start()
        async with SessionLocal() as db:
            return await sync_workspace_to_db(db, start_dir=self.workspace_dir)

    async def export_workspace(self) -> dict[str, Any]:
        from app.db.base import SessionLocal

        await self.start()
        async with SessionLocal() as db:
            return await export_workspace_from_db(db, start_dir=self.workspace_dir)

    # -- 会话与执行便捷方法 ---------------------------------------------------

    def create_session(
        self,
        *,
        title: str | None = None,
        mode: HarnessMode | None = None,
        model: dict[str, Any] | None = None,
        permissions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        cfg, _, _ = self._effective_config()
        merged_model = cfg.model.model_dump()
        if isinstance(model, dict):
            merged_model.update({k: v for k, v in model.items() if v is not None})
        merged_perms = dict(cfg.permissions)
        if isinstance(permissions, dict):
            merged_perms.update(permissions)
        return self.sessions.create_session(
            title=title,
            mode=mode or cfg.default_mode,
            model=merged_model,
            permissions=merged_perms,
            workspace_dir=str(self.workspace_dir) if self.workspace_dir else None,
        )

    async def ask(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        mode: HarnessMode | None = None,
        interactive_permissions: bool = False,
        started_by: str | None = None,
    ) -> dict[str, Any]:
        """一行完成受管问答：自动建/复用会话 -> 取数 -> 认知 LSP 自愈 -> SHA-256 封存。"""
        await self.start()
        sid = session_id or self.create_session(mode=mode)["id"]
        turn = await self.sessions.run_turn(
            sid,
            prompt,
            mode_override=mode,
            interactive_permissions=interactive_permissions,
            started_by=started_by,
        )
        return {"session_id": sid, **turn}

    async def stream(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        mode: HarnessMode | None = None,
        interactive_permissions: bool = False,
        started_by: str | None = None,
    ) -> AsyncIterator[HarnessEvent]:
        """异步事件流接口：实时产出 `turn.started` / `tool.called` / `evidence.recorded` / `turn.delta` / `session.sealed` / `turn.completed`。"""
        await self.start()
        sid = session_id or self.create_session(mode=mode)["id"]
        hist = self.bus.history(sid)
        cursor = hist[-1].seq if hist else 0
        task = asyncio.create_task(
            self.sessions.run_turn(
                sid,
                prompt,
                mode_override=mode,
                interactive_permissions=interactive_permissions,
                started_by=started_by,
            )
        )
        try:
            with self.bus.open_subscription(sid, after_seq=cursor, replay=True) as (backlog, queue):
                for item in backlog:
                    if item.seq > cursor:
                        cursor = item.seq
                        yield item
                while True:
                    if task.done():
                        for ev in self.bus.history(sid, after_seq=cursor):
                            cursor = max(cursor, ev.seq)
                            yield ev
                        if not task.cancelled() and (exc := task.exception()):
                            raise exc
                        break
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=0.1)
                        if ev.seq <= cursor:
                            continue
                        cursor = ev.seq
                        yield ev
                        if ev.type in ("turn.completed", "turn.failed", "turn.cancelled"):
                            await task
                            break
                    except asyncio.TimeoutError:
                        continue
        finally:
            if not task.done():
                task.cancel()
                try:
                    await task
                except BaseException:  # noqa: BLE001
                    pass

    async def query(self, datasource: str, sql: str, *, session_id: str | None = None) -> dict[str, Any]:
        await self.start()
        sid = session_id or self.create_session(title="Grounded Query Session")["id"]
        return await self.sessions.run_grounded_query(sid, datasource=datasource, sql=sql)

    async def invoke_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        await self.start()
        sid = session_id or self.create_session(title="Direct Tool Session")["id"]
        return await self.sessions.invoke_tool(sid, tool_name, arguments)

    async def attribute(
        self,
        metric_key: str,
        *,
        session_id: str | None = None,
        target_period: str | None = None,
        base_period: str | None = None,
        force_drill: bool = False,
        mode: HarnessMode | None = None,
    ) -> dict[str, Any]:
        await self.start()
        sid = session_id or self.create_session(title=f"异动归因 · {metric_key}", mode=mode)["id"]
        turn = await self.sessions.run_attribution(
            sid,
            metric_key=metric_key,
            target_period=target_period,
            base_period=base_period,
            force_drill=force_drill,
            mode_override=mode,
        )
        return {"session_id": sid, **turn}

    async def verify(self, session_id: str) -> dict[str, Any]:
        await self.start()
        return await self.sessions.verify_session(session_id)

    async def solidify(
        self,
        session_id: str,
        *,
        name: str | None = None,
        description: str = "",
        report_template: str | None = None,
    ) -> dict[str, Any]:
        await self.start()
        return await self.sessions.solidify(
            session_id,
            name=name,
            description=description,
            report_template=report_template,
        )

    async def export_bundle_html(self, session_id: str) -> str:
        await self.start()
        return await self.sessions.export_bundle_html(session_id)

    async def export_proof_json(self, session_id: str) -> dict[str, Any]:
        await self.start()
        return await self.sessions.export_proof_json(session_id)

    def asgi_app(
        self,
        *,
        api_keys: str | Iterable[str] | None = None,
        cors_origins: list[str] | None = None,
        include_openai_compat: bool = True,
        include_mcp: bool = True,
        include_a2a: bool = True,
        title: str = "AgentLab Harness API",
    ) -> Any:
        """生成可直接用 `uvicorn` 启动或被其他 ASGI 框架挂载的独立 FastAPI 应用。"""
        eff_keys = _normalize_api_keys(api_keys) if api_keys is not None else self.api_keys
        return create_harness_app(
            harness=self,
            api_keys=eff_keys,
            cors_origins=cors_origins,
            include_openai_compat=include_openai_compat,
            include_mcp=include_mcp,
            include_a2a=include_a2a,
            title=title,
        )


def mount_harness(
    app: Any,
    *,
    harness: Harness | None = None,
    prefix: str = "",
    api_keys: str | Iterable[str] | None = None,
    include_openai_compat: bool = True,
    include_mcp: bool = False,
    include_a2a: bool = False,
) -> Any:
    """将完整 AgentLab Harness 路由一键挂载至任意已有 FastAPI 应用。"""
    from fastapi import Depends, HTTPException

    from agentlab_harness.server import router as harness_router
    from agentlab_harness.server.openai_compat import openai_router

    allowed_keys = _normalize_api_keys(api_keys)
    clean_prefix = prefix.rstrip("/")

    async def _guard_and_bind(request: Request) -> AsyncIterator[None]:
        principal_tok = None
        if allowed_keys:
            ok = _check_bearer_api_key(
                request.headers.get("authorization"),
                request.headers.get("x-api-key"),
                allowed_keys,
            )
            if not ok:
                raise HTTPException(
                    status_code=401,
                    detail="Missing or invalid Bearer API key",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            try:
                import hashlib
                from app.api import deps as _app_deps

                raw_auth = (request.headers.get("authorization") or "").strip()
                raw_tok = raw_auth[7:].strip() if raw_auth.lower().startswith("bearer ") else (request.headers.get("x-api-key") or "").strip()
                key_fp = f"apikey_{hashlib.sha256(raw_tok.encode('utf-8')).hexdigest()[:10]}"
                principal_tok = _app_deps.set_principal(
                    _app_deps.Principal(
                        username=key_fp,
                        role="builder",
                        display_name=key_fp,
                        verified=True,
                        mode="local",
                        via="session",
                    )
                )
            except Exception:  # noqa: BLE001
                principal_tok = None
        tok_sm = _ACTIVE_SESSION_MANAGER.set(harness.sessions) if harness is not None else None
        tok_wh = _ACTIVE_WEBHOOK_MANAGER.set(harness.webhooks) if harness is not None else None
        tok_dec = _ACTIVE_DECISION_ENGINE.set(harness.decisions) if harness is not None else None
        try:
            yield
        finally:
            if principal_tok is not None:
                try:
                    from app.api import deps as _app_deps

                    _app_deps.reset_principal(principal_tok)
                except Exception:  # noqa: BLE001
                    pass
            if tok_sm is not None:
                _ACTIVE_SESSION_MANAGER.reset(tok_sm)
            if tok_wh is not None:
                _ACTIVE_WEBHOOK_MANAGER.reset(tok_wh)
            if tok_dec is not None:
                _ACTIVE_DECISION_ENGINE.reset(tok_dec)

    deps = [Depends(_guard_and_bind)]
    app.include_router(harness_router, prefix=clean_prefix, dependencies=deps)
    from agentlab_harness.decision.api import build_router as build_decision_router
    from agentlab_harness.decision.ports import get_decision_ports

    app.include_router(
        build_decision_router(
            lambda: harness.decisions._ports() if harness is not None else get_decision_ports(),
            prefix=clean_prefix + "/api",
        ),
        dependencies=deps,
    )
    if include_openai_compat:
        app.include_router(openai_router, prefix=clean_prefix, dependencies=deps)
    if include_mcp:
        try:
            from app.api import mcp_server as mcp_api

            app.include_router(mcp_api.router, prefix=clean_prefix, dependencies=deps)
        except ImportError:
            pass
    if include_a2a:
        try:
            from app.api import a2a as a2a_api

            app.include_router(a2a_api.router, prefix=clean_prefix, dependencies=deps)
            app.include_router(a2a_api.well_known_router, prefix=clean_prefix)
        except ImportError:
            pass
    try:
        from app.api import bg_jobs as bg_jobs_api

        app.include_router(bg_jobs_api.router, prefix=clean_prefix, dependencies=deps)
    except Exception:  # noqa: BLE001 - 独立无主平台依赖时安全跳过
        pass
    return app


def create_harness_app(
    *,
    harness: Harness | None = None,
    workspace: str | Path | None = None,
    data_dir: str | Path | None = None,
    config: HarnessConfig | dict[str, Any] | None = None,
    model: dict[str, Any] | None = None,
    permissions: dict[str, str] | None = None,
    api_keys: str | Iterable[str] | None = None,
    cors_origins: list[str] | None = None,
    include_openai_compat: bool = True,
    include_mcp: bool = True,
    include_a2a: bool = True,
    auto_sync: bool = False,
    title: str = "AgentLab Harness API",
) -> Any:
    """构建零依赖 Web 前端的独立 Headless Harness FastAPI 服务（适合微服务部署或跨项目集成）。"""
    from fastapi import FastAPI
    from fastapi.middleware.cors import CORSMiddleware

    instance = harness or Harness(
        workspace=workspace,
        data_dir=data_dir,
        config=config,
        model=model,
        permissions=permissions,
        api_keys=api_keys,
        auto_sync=auto_sync,
        isolated=True,
    )
    eff_keys = _normalize_api_keys(api_keys) if api_keys is not None else instance.api_keys

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await instance.start()
        try:
            yield
        finally:
            await instance.close()

    app = FastAPI(title=title, lifespan=_lifespan)
    app.state.harness = instance

    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.get("/health")
    async def _health() -> dict[str, Any]:
        return {"ok": True, "service": "agentlab-harness"}

    from fastapi.responses import JSONResponse

    @app.exception_handler(ValueError)
    async def _value_error_handler(_req: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    mount_harness(
        app,
        harness=instance,
        api_keys=eff_keys,
        include_openai_compat=include_openai_compat,
        include_mcp=include_mcp,
        include_a2a=include_a2a,
    )
    return app
