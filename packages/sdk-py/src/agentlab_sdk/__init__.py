"""`agentlab_sdk` — AgentLab Full Harness Python SDK（异步 + 同步双客户端，支持外部 API Key 与进程内零端口嵌入）。

支持三种接入方式：
1. **远程 / 独立服务模式（支持 Access Key）**：
   `AsyncHarnessClient("https://agentlab.example.com", api_key="agl_...")`
   或同步客户端 `HarnessClient("https://agentlab.example.com", api_key="agl_...")`；
2. **零端口进程内嵌入模式**：
   `AsyncHarnessClient.embedded()` / `HarnessClient.embedded()`，直接经 `httpx.ASGITransport` 驱动 FastAPI Harness；
3. **连接任意外部项目挂载的 Harness ASGI 应用**：
   `AsyncHarnessClient.embedded(app=my_fastapi_app, api_key="...")`。
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
from typing import Any, AsyncIterator, Coroutine, Literal, TypeVar

import httpx

HarnessMode = Literal["explore", "governed", "architect"]
PermissionDecision = Literal["once", "always", "reject"]

_T = TypeVar("_T")


class HarnessAPIError(RuntimeError):
    """结构化 Harness HTTP API 异常，保留状态码、错误码与原始响应体。"""

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        code: str | None = None,
        body: Any = None,
    ) -> None:
        super().__init__(f"HTTP {status_code}: {detail}")
        self.status_code = status_code
        self.detail = detail
        self.code = code
        self.body = body


def _parse_api_error(resp: httpx.Response) -> HarnessAPIError:
    detail = f"{resp.status_code} {resp.reason_phrase or 'Error'}"
    code: str | None = None
    body: Any = None
    try:
        body = resp.json()
        if isinstance(body, dict):
            detail = str(body.get("detail") or body.get("message") or detail)
            if body.get("code"):
                code = str(body["code"])
    except Exception:  # noqa: BLE001
        if resp.text:
            detail = resp.text[:300]
    return HarnessAPIError(resp.status_code, detail, code=code, body=body)


class _SessionsNamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    def list(self, *, limit: int = 50) -> Coroutine[Any, Any, list[dict[str, Any]]]:
        return self._c.list_sessions(limit=limit)
    create = lambda self, **kw: self._c.create_session(**kw)  # noqa: E731
    get = lambda self, session_id: self._c.get_session(session_id)  # noqa: E731
    update = lambda self, session_id, **kw: self._c.update_session(session_id, **kw)  # noqa: E731
    set_mode = lambda self, session_id, mode: self._c.set_mode(session_id, mode)  # noqa: E731
    delete = lambda self, session_id: self._c.delete_session(session_id)  # noqa: E731
    fork = lambda self, session_id, *, title=None: self._c.fork_session(session_id, title=title)  # noqa: E731
    cancel = lambda self, session_id: self._c.cancel_turn(session_id)  # noqa: E731
    compact = lambda self, session_id, *, keep_recent=4: self._c.compact_session(session_id, keep_recent=keep_recent)  # noqa: E731
    export = lambda self, session_id: self._c.export_session(session_id)  # noqa: E731
    import_archive = lambda self, archive, *, preserve_id=False: self._c.import_session(archive, preserve_id=preserve_id)  # noqa: E731
    run_turn = lambda self, session_id, prompt, **kw: self._c.run_turn(session_id, prompt, **kw)  # noqa: E731
    stream_turn = lambda self, session_id, prompt, **kw: self._c.stream_turn(session_id, prompt, **kw)  # noqa: E731
    events = lambda self, session_id, *, after_seq=0: self._c.get_events(session_id, after_seq=after_seq)  # noqa: E731
    stream_events = lambda self, session_id, *, after_seq=0: self._c.stream_events(session_id, after_seq=after_seq)  # noqa: E731
    query = lambda self, session_id, datasource, sql, **kw: self._c.query(session_id, datasource, sql, **kw)  # noqa: E731
    invoke_tool = lambda self, session_id, tool_name, arguments=None, **kw: self._c.invoke_tool(session_id, tool_name, arguments, **kw)  # noqa: E731
    list_evidence = lambda self, session_id: self._c.list_evidence(session_id)  # noqa: E731
    get_evidence = lambda self, session_id, alias: self._c.get_evidence(session_id, alias)  # noqa: E731
    reply_permission = lambda self, session_id, request_id, decision, *, note="": self._c.reply_permission(session_id, request_id, decision, note=note)  # noqa: E731
    run_subagent = lambda self, session_id, subagent_name, *, task=None, background=False: self._c.run_subagent(session_id, subagent_name, task=task, background=background)  # noqa: E731
    attribute = lambda self, session_id, metric_key, **kw: self._c.attribute(session_id, metric_key, **kw)  # noqa: E731
    solidify = lambda self, session_id, **kw: self._c.solidify(session_id, **kw)  # noqa: E731
    verify = lambda self, session_id: self._c.verify(session_id)  # noqa: E731
    export_bundle_html = lambda self, session_id: self._c.export_bundle_html(session_id)  # noqa: E731
    export_proof_json = lambda self, session_id: self._c.export_proof_json(session_id)  # noqa: E731


class _WorkspaceNamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    init = lambda self, directory=None, *, name=None: self._c.init_workspace(directory, name=name)  # noqa: E731
    sync = lambda self, directory=None: self._c.sync_workspace(directory)  # noqa: E731
    export = lambda self, directory=None: self._c.export_workspace(directory)  # noqa: E731


class _DiagnosticsNamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    check_sql = lambda self, datasource, sql: self._c.diagnose_sql(datasource, sql)  # noqa: E731
    verify_draft = lambda self, draft, *, session_id=None, mode="governed": self._c.diagnose_draft(draft, session_id=session_id, mode=mode)  # noqa: E731


class _OntologyNamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    inspect = lambda self, *, include_proposed=True: self._c.inspect_ontology(include_proposed=include_proposed)  # noqa: E731
    discover = lambda self, **kw: self._c.discover_ontology(**kw)  # noqa: E731
    review = lambda self, **kw: self._c.review_ontology(**kw)  # noqa: E731


class _ToolsNamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    list = lambda self: self._c.list_tools()  # noqa: E731


class _DatasourcesNamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    list = lambda self: self._c.list_datasources()  # noqa: E731
    create = lambda self, **kw: self._c.create_datasource(**kw)  # noqa: E731


class _CalibersNamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    list = lambda self: self._c.list_calibers()  # noqa: E731
    prove = lambda self, sql, *, datasource=None, metric_key=None: self._c.prove_caliber(sql, datasource=datasource, metric_key=metric_key)  # noqa: E731
    export = lambda self, *, fmt="osi": self._c.export_calibers(fmt=fmt)  # noqa: E731


class _WorkflowsNamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    list = lambda self, *, limit=50: self._c.list_workflows(limit=limit)  # noqa: E731
    lint = lambda self, workflow_id, *, level="governed": self._c.lint_workflow(workflow_id, level=level)  # noqa: E731
    run = lambda self, workflow_id, *, inputs=None, run_class="formal": self._c.run_workflow(workflow_id, inputs=inputs, run_class=run_class)  # noqa: E731


class _PermissionsNamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    list = lambda self, *, session_id=None, status="pending", limit=100: self._c.list_permissions(session_id=session_id, status=status, limit=limit)  # noqa: E731


class _WebhooksNamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    list = lambda self: self._c.list_webhooks()  # noqa: E731
    register = lambda self, url, **kw: self._c.register_webhook(url, **kw)  # noqa: E731
    delete = lambda self, webhook_id: self._c.delete_webhook(webhook_id)  # noqa: E731
    deliveries = lambda self, webhook_id, *, limit=50: self._c.list_webhook_deliveries(webhook_id, limit=limit)  # noqa: E731


class _RunsNamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    verify = lambda self, run_id: self._c.verify_run(run_id)  # noqa: E731
    proof = lambda self, run_id: self._c.export_run_proof(run_id)  # noqa: E731
    bundle_html = lambda self, run_id: self._c.export_run_bundle_html(run_id)  # noqa: E731


class _OpenAINamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    models = lambda self: self._c.openai_models()  # noqa: E731
    chat_completions = lambda self, messages, **kw: self._c.openai_chat(messages, **kw)  # noqa: E731


class _JobsNamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    summary = lambda self, *, active_only=False, limit=40: self._c.jobs_summary(active_only=active_only, limit=limit)  # noqa: E731
    list = lambda self, *, active_only=False, kind=None, dedupe_key=None, include_result=False, limit=40: self._c.list_jobs(active_only=active_only, kind=kind, dedupe_key=dedupe_key, include_result=include_result, limit=limit)  # noqa: E731
    get = lambda self, job_id: self._c.get_job(job_id)  # noqa: E731
    cancel = lambda self, job_id: self._c.cancel_job(job_id)  # noqa: E731
    stream_events = lambda self, job_id, *, after_seq=0: self._c.stream_job_events(job_id, after_seq=after_seq)  # noqa: E731


class _DecisionsNamespace:
    def __init__(self, client: "AsyncHarnessClient") -> None:
        self._c = client

    methods = lambda self, *, domain=None: self._c.list_decision_methods(domain=domain)  # noqa: E731
    list_blueprints = lambda self, *, status=None, industry=None: self._c.list_decision_blueprints(status=status, industry=industry)  # noqa: E731
    create_blueprint = lambda self, spec: self._c.create_decision_blueprint(spec)  # noqa: E731
    delete_blueprint = lambda self, blueprint_id: self._c.delete_decision_blueprint(blueprint_id)  # noqa: E731
    solidify_blueprint = lambda self, decision_id, **kw: self._c.solidify_decision_blueprint(decision_id, **kw)  # noqa: E731
    evaluate = lambda self, request: self._c.evaluate_decision(request)  # noqa: E731
    stream_evaluate = lambda self, request: self._c.stream_evaluate_decision(request)  # noqa: E731
    draft = lambda self, **kw: self._c.draft_decision(**kw)  # noqa: E731
    grounding_catalog = lambda self, *, turn_id=None: self._c.get_decision_grounding_catalog(turn_id=turn_id)  # noqa: E731
    ground_facts = lambda self, *, context_refs=None, fact_bindings=None: self._c.ground_decision_facts(context_refs=context_refs, fact_bindings=fact_bindings)  # noqa: E731
    get = lambda self, decision_id: self._c.get_decision(decision_id)  # noqa: E731
    simulate = lambda self, decision_id, **kw: self._c.simulate_decision(decision_id, **kw)  # noqa: E731
    execute = lambda self, decision_id, **kw: self._c.execute_decision(decision_id, **kw)  # noqa: E731
    rollback = lambda self, decision_id, **kw: self._c.rollback_decision(decision_id, **kw)  # noqa: E731
    replay = lambda self, **kw: self._c.replay_decision_policy(**kw)  # noqa: E731
    logs = lambda self, **kw: self._c.list_decision_logs(**kw)  # noqa: E731
    record_outcome = lambda self, decision_id, actual_metrics, **kw: self._c.record_decision_outcome(decision_id, actual_metrics, **kw)  # noqa: E731
    calibration = lambda self, *, method_id=None: self._c.get_decision_calibration(method_id=method_id)  # noqa: E731
    review_calibration = lambda self, proposal_id, status, *, note="": self._c.review_decision_calibration(proposal_id, status, note=note)  # noqa: E731
    list_policies = lambda self, *, method_id=None: self._c.list_decision_policies(method_id=method_id)  # noqa: E731
    publish_policy = lambda self, method_id, **kw: self._c.publish_decision_policy(method_id, **kw)  # noqa: E731
    rollback_policy = lambda self, method_id, policy_version: self._c.rollback_decision_policy(method_id, policy_version)  # noqa: E731
    verify_golden = lambda self, method_id: self._c.verify_decision_golden(method_id)  # noqa: E731
    reservations = lambda self, **kw: self._c.list_decision_reservations(**kw)  # noqa: E731
    list_triggers = lambda self, *, event_type=None: self._c.list_decision_triggers(event_type=event_type)  # noqa: E731
    register_trigger = lambda self, spec: self._c.register_decision_trigger(spec)  # noqa: E731
    delete_trigger = lambda self, trigger_id: self._c.delete_decision_trigger(trigger_id)  # noqa: E731
    fire_event = lambda self, event_type, payload: self._c.fire_decision_event(event_type, payload)  # noqa: E731
    create_job = lambda self, kind, **kw: self._c.create_decision_job(kind, **kw)  # noqa: E731
    list_jobs = lambda self, **kw: self._c.list_decision_jobs(**kw)  # noqa: E731
    get_job = lambda self, job_id: self._c.get_decision_job(job_id)  # noqa: E731
    cancel_job = lambda self, job_id: self._c.cancel_decision_job(job_id)  # noqa: E731
    stream_job_events = lambda self, job_id, *, after_seq=0: self._c.stream_decision_job_events(job_id, after_seq=after_seq)  # noqa: E731


class AsyncHarnessClient:
    """类型化异步 Harness 客户端，同时提供平铺方法与 `sessions`/`diagnostics`/`ontology`/`webhooks`/`openai` 命名空间。"""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        api_key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 180.0,
        max_retries: int = 2,
    ) -> None:
        eff_base = (base_url or os.environ.get("AGENTLAB_SERVER") or "http://127.0.0.1:8000").rstrip("/")
        eff_key = api_key if api_key is not None else (os.environ.get("AGENTLAB_API_KEY") or None)
        merged_headers: dict[str, str] = {"X-AgentLab-Request": "1", **(headers or {})}
        if eff_key and "Authorization" not in merged_headers and "authorization" not in merged_headers:
            merged_headers["Authorization"] = f"Bearer {eff_key}"
        self._max_retries = max(0, int(max_retries))
        self._client = httpx.AsyncClient(
            base_url=eff_base,
            transport=transport,
            headers=merged_headers,
            timeout=timeout,
        )
        # 命名空间访问器（对标 @agentlab/sdk）
        self.sessions = _SessionsNamespace(self)
        self.workspace = _WorkspaceNamespace(self)
        self.diagnostics = _DiagnosticsNamespace(self)
        self.ontology = _OntologyNamespace(self)
        self.tools = _ToolsNamespace(self)
        self.datasources = _DatasourcesNamespace(self)
        self.calibers = _CalibersNamespace(self)
        self.workflows = _WorkflowsNamespace(self)
        self.permissions = _PermissionsNamespace(self)
        self.webhooks = _WebhooksNamespace(self)
        self.runs = _RunsNamespace(self)
        self.openai = _OpenAINamespace(self)
        self.jobs = _JobsNamespace(self)
        self.decisions = _DecisionsNamespace(self)

    @classmethod
    def embedded(
        cls,
        *,
        app: Any = None,
        api_key: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 180.0,
    ) -> "AsyncHarnessClient":
        """构造零端口进程内嵌入式 Harness 客户端（可传入外部项目的 FastAPI 应用或默认连接 AgentLab 主应用）。"""
        if app is None:
            from app.main import app as default_app

            app = default_app
        return cls(
            base_url="http://harness.local",
            api_key=api_key,
            transport=httpx.ASGITransport(app=app),
            headers=headers,
            timeout=timeout,
            max_retries=0,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "AsyncHarnessClient":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        upper_m = method.upper()
        req_headers = kwargs.get("headers") or {}
        has_idem = any(str(k).lower() == "idempotency-key" for k in req_headers)
        retryable = upper_m in ("GET", "HEAD", "OPTIONS") or has_idem
        max_attempts = self._max_retries if retryable else 0
        attempt = 0
        while True:
            try:
                resp = await self._client.request(method, path, **kwargs)
            except httpx.TransportError:
                if attempt >= max_attempts:
                    raise
                await asyncio.sleep(min(0.25 * (2**attempt), 2.0))
                attempt += 1
                continue

            if resp.status_code in (429, 502, 503, 504) and attempt < max_attempts:
                retry_after = resp.headers.get("retry-after")
                try:
                    wait_s = min(float(retry_after), 5.0) if retry_after else min(0.3 * (2**attempt), 3.0)
                except ValueError:
                    wait_s = min(0.3 * (2**attempt), 3.0)
                await asyncio.sleep(wait_s)
                attempt += 1
                continue

            if resp.status_code >= 400:
                raise _parse_api_error(resp)
            return resp

    async def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        return (await self._request(method, path, **kwargs)).json()

    # -- 运行时状态与自省 -----------------------------------------------------

    async def status(self) -> dict[str, Any]:
        return await self._json("GET", "/api/harness/status")

    async def capabilities(self) -> dict[str, Any]:
        return await self._json("GET", "/api/harness/capabilities")

    # -- 工作区 ---------------------------------------------------------------

    async def init_workspace(self, directory: str | None = None, *, name: str | None = None) -> dict[str, Any]:
        return await self._json("POST", "/api/harness/workspace/init", json={"directory": directory, "name": name})

    async def sync_workspace(self, directory: str | None = None) -> dict[str, Any]:
        return await self._json("POST", "/api/harness/workspace/sync", json={"directory": directory})

    async def export_workspace(self, directory: str | None = None) -> dict[str, Any]:
        return await self._json("POST", "/api/harness/workspace/export", json={"directory": directory})

    # -- 会话与轮次 -----------------------------------------------------------

    async def list_sessions(self, *, limit: int = 50) -> list[dict[str, Any]]:
        data = await self._json("GET", "/api/harness/sessions", params={"limit": limit})
        return list(data.get("sessions") or [])

    async def create_session(
        self,
        *,
        title: str | None = None,
        mode: HarnessMode | None = None,
        model: dict[str, Any] | None = None,
        permissions: dict[str, str] | None = None,
        workspace_dir: str | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/api/harness/sessions",
            json={
                "title": title,
                "mode": mode,
                "model": model,
                "permissions": permissions,
                "workspace_dir": workspace_dir,
            },
        )

    async def get_session(self, session_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/harness/sessions/{session_id}")

    async def update_session(
        self,
        session_id: str,
        *,
        mode: HarnessMode | None = None,
        title: str | None = None,
        model: dict[str, Any] | None = None,
        permissions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "PATCH",
            f"/api/harness/sessions/{session_id}",
            json={"mode": mode, "title": title, "model": model, "permissions": permissions},
        )

    async def set_mode(self, session_id: str, mode: HarnessMode) -> dict[str, Any]:
        return await self.update_session(session_id, mode=mode)

    async def delete_session(self, session_id: str) -> dict[str, Any]:
        return await self._json("DELETE", f"/api/harness/sessions/{session_id}")

    async def fork_session(self, session_id: str, *, title: str | None = None) -> dict[str, Any]:
        return await self._json("POST", f"/api/harness/sessions/{session_id}/fork", json={"title": title})

    async def cancel_turn(self, session_id: str) -> dict[str, Any]:
        return await self._json("POST", f"/api/harness/sessions/{session_id}/cancel")

    async def compact_session(self, session_id: str, *, keep_recent: int = 4) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/api/harness/sessions/{session_id}/compact",
            json={"keep_recent": keep_recent},
        )

    async def export_session(self, session_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/harness/sessions/{session_id}/export")

    async def import_session(self, archive: dict[str, Any], *, preserve_id: bool = False) -> dict[str, Any]:
        payload = {**archive, "preserve_id": preserve_id}
        return await self._json("POST", "/api/harness/sessions/import", json=payload)

    async def ask(
        self,
        prompt: str,
        *,
        session_id: str | None = None,
        mode: HarnessMode = "governed",
        title: str | None = None,
    ) -> dict[str, Any]:
        """一行式便捷受管问答：自动建/复用会话并执行一轮受管分析与封存。"""
        sid = session_id
        if not sid:
            created = await self.create_session(title=title, mode=mode)
            sid = str(created["id"])
        turn = await self.run_turn(sid, prompt, mode=mode)
        return {"session_id": sid, **turn}

    async def run_turn(
        self,
        session_id: str,
        prompt: str,
        *,
        mode: HarnessMode | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/api/harness/sessions/{session_id}/turns",
            json={"prompt": prompt, "mode": mode, "stream": False},
        )

    async def _parse_sse(self, resp: httpx.Response) -> AsyncIterator[dict[str, Any]]:
        if resp.status_code >= 400:
            await resp.aread()
            raise _parse_api_error(resp)
        event_name = "message"
        data_lines: list[str] = []
        async for raw_line in resp.aiter_lines():
            line = raw_line.rstrip("\r")
            if not line:
                if data_lines:
                    joined = "\n".join(data_lines)
                    data_lines.clear()
                    try:
                        payload = json.loads(joined)
                        if isinstance(payload, dict) and "type" not in payload:
                            payload["type"] = event_name
                        yield payload
                    except json.JSONDecodeError:
                        yield {"type": event_name, "data": {"raw": joined}}
                event_name = "message"
                continue
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data_lines.append(line[len("data:") :].strip())

    async def stream_turn(
        self,
        session_id: str,
        prompt: str,
        *,
        mode: HarnessMode | None = None,
        interactive_permissions: bool = True,
    ) -> AsyncIterator[dict[str, Any]]:
        """发起 SSE 流式轮次，逐条产出类型化 `HarnessEvent` 字典。"""
        async with self._client.stream(
            "POST",
            f"/api/harness/sessions/{session_id}/turns",
            json={
                "prompt": prompt,
                "mode": mode,
                "stream": True,
                "interactive_permissions": interactive_permissions,
            },
        ) as resp:
            async for item in self._parse_sse(resp):
                yield item

    async def get_events(self, session_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        data = await self._json(
            "GET",
            f"/api/harness/sessions/{session_id}/events",
            params={"after_seq": after_seq, "follow": False},
        )
        return list(data.get("events") or [])

    async def stream_events(self, session_id: str, *, after_seq: int = 0) -> AsyncIterator[dict[str, Any]]:
        async with self._client.stream(
            "GET",
            f"/api/harness/sessions/{session_id}/events",
            params={"after_seq": after_seq, "follow": True},
        ) as resp:
            async for item in self._parse_sse(resp):
                yield item

    async def query(
        self,
        session_id: str,
        datasource: str,
        sql: str,
        *,
        direct_metric_key: str | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/api/harness/sessions/{session_id}/query",
            json={"datasource": datasource, "sql": sql, "direct_metric_key": direct_metric_key},
        )

    async def invoke_tool(
        self,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        interactive_permissions: bool = False,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/api/harness/sessions/{session_id}/tools/{tool_name}",
            json={"arguments": dict(arguments or {}), "interactive_permissions": interactive_permissions},
        )

    async def reply_permission(
        self,
        session_id: str,
        request_id: str,
        decision: PermissionDecision,
        *,
        note: str = "",
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/api/harness/sessions/{session_id}/permissions/{request_id}",
            json={"decision": decision, "note": note},
        )

    async def list_permissions(
        self,
        *,
        session_id: str | None = None,
        status: Literal["pending", "all"] = "pending",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"status": status, "limit": limit}
        if session_id:
            params["session_id"] = session_id
        data = await self._json("GET", "/api/harness/permissions", params=params)
        return list(data.get("permissions") or [])

    async def list_evidence(self, session_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/harness/sessions/{session_id}/evidence")

    async def get_evidence(self, session_id: str, alias: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/harness/sessions/{session_id}/evidence/{alias}")

    async def run_subagent(
        self,
        session_id: str,
        subagent_name: str,
        *,
        task: str | None = None,
        background: bool = False,
    ) -> dict[str, Any]:
        clean = subagent_name.lstrip("@")
        params = {"background": True} if background else None
        return await self._json("POST", f"/api/harness/sessions/{session_id}/subagents/{clean}", params=params, json={"task": task})

    async def solidify(
        self,
        session_id: str,
        *,
        name: str | None = None,
        description: str = "",
        report_template: str | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/api/harness/sessions/{session_id}/solidify",
            json={"name": name, "description": description, "report_template": report_template},
        )

    async def verify(self, session_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/harness/sessions/{session_id}/verify")

    async def export_bundle_html(self, session_id: str) -> str:
        return (await self._request("GET", f"/api/harness/sessions/{session_id}/bundle.html")).text

    async def export_proof_json(self, session_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/harness/sessions/{session_id}/proof.json")

    # -- 运行级验证、工具、数据源、口径、工作流、Webhook ---------------------

    async def verify_run(self, run_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/harness/runs/{run_id}/verify")

    async def export_run_proof(self, run_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/harness/runs/{run_id}/proof.json")

    async def export_run_bundle_html(self, run_id: str) -> str:
        return (await self._request("GET", f"/api/harness/runs/{run_id}/bundle.html")).text

    async def list_tools(self) -> list[dict[str, Any]]:
        data = await self._json("GET", "/api/harness/tools")
        return list(data.get("tools") or [])

    async def list_datasources(self) -> list[dict[str, Any]]:
        data = await self._json("GET", "/api/harness/datasources")
        return list(data.get("datasources") or [])

    async def create_datasource(
        self,
        name: str,
        kind: str = "sqlite",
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
        background_introspect: bool = False,
    ) -> dict[str, Any]:
        params = {"background_introspect": True} if background_introspect else None
        return await self._json(
            "POST",
            "/api/harness/datasources",
            params=params,
            json={
                "name": name,
                "kind": kind,
                "database": database,
                "host": host,
                "port": port,
                "username": username,
                "password": password,
                "description": description,
                "readonly": readonly,
                "mask_columns": list(mask_columns or []),
                "introspect": introspect,
            },
        )

    async def list_calibers(self) -> dict[str, Any]:
        return await self._json("GET", "/api/harness/calibers")

    async def prove_caliber(
        self,
        sql: str,
        *,
        datasource: str | None = None,
        metric_key: str | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/api/harness/calibers/prove",
            json={"sql": sql, "datasource": datasource, "metric_key": metric_key},
        )

    async def export_calibers(self, *, fmt: Literal["osi", "metricflow_yaml"] = "osi") -> Any:
        resp = await self._request("GET", "/api/harness/calibers/export", params={"format": fmt})
        return resp.text if fmt == "metricflow_yaml" else resp.json()

    async def list_workflows(self, *, limit: int = 50) -> list[dict[str, Any]]:
        data = await self._json("GET", "/api/harness/workflows", params={"limit": limit})
        return list(data.get("workflows") or [])

    async def lint_workflow(self, workflow_id: str, *, level: Literal["published", "governed"] = "governed") -> dict[str, Any]:
        return await self._json("POST", f"/api/harness/workflows/{workflow_id}/lint", json={"level": level})

    async def run_workflow(
        self,
        workflow_id: str,
        *,
        inputs: dict[str, Any] | None = None,
        run_class: Literal["formal", "exploratory"] = "formal",
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/api/harness/workflows/{workflow_id}/run",
            json={"inputs": dict(inputs or {}), "run_class": run_class},
        )

    async def list_webhooks(self) -> list[dict[str, Any]]:
        data = await self._json("GET", "/api/harness/webhooks")
        return list(data.get("webhooks") or [])

    async def register_webhook(
        self,
        url: str,
        *,
        events: list[str] | None = None,
        secret: str | None = None,
        enabled: bool = True,
        allow_private: bool = False,
        description: str = "",
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/api/harness/webhooks",
            json={
                "url": url,
                "events": events or ["turn.completed", "session.sealed", "anomaly.detected"],
                "secret": secret,
                "enabled": enabled,
                "allow_private": allow_private,
                "description": description,
            },
        )

    async def delete_webhook(self, webhook_id: str) -> dict[str, Any]:
        return await self._json("DELETE", f"/api/harness/webhooks/{webhook_id}")

    async def list_webhook_deliveries(self, webhook_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        data = await self._json("GET", f"/api/harness/webhooks/{webhook_id}/deliveries", params={"limit": limit})
        return list(data.get("deliveries") or [])

    # -- 认知 LSP 诊断 & 本体 & 归因 ------------------------------------------

    async def diagnose_sql(self, datasource: str, sql: str) -> dict[str, Any]:
        return await self._json("POST", "/api/harness/diagnostics/sql", json={"datasource": datasource, "sql": sql})

    async def diagnose_draft(
        self,
        draft: str,
        *,
        session_id: str | None = None,
        mode: HarnessMode = "governed",
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/api/harness/diagnostics/draft",
            json={"draft": draft, "session_id": session_id, "mode": mode},
        )

    async def inspect_ontology(self, *, include_proposed: bool = True) -> dict[str, Any]:
        return await self._json("GET", "/api/harness/ontology", params={"include_proposed": include_proposed})

    async def discover_ontology(
        self,
        *,
        datasource: str | None = None,
        source_ids: list[str] | None = None,
        note: str = "",
        use_llm: bool = True,
        dry_run: bool = False,
        background: bool = False,
    ) -> dict[str, Any]:
        params = {"background": True} if background else None
        return await self._json(
            "POST",
            "/api/harness/ontology/discover",
            params=params,
            json={
                "datasource": datasource,
                "source_ids": source_ids,
                "note": note,
                "use_llm": use_llm,
                "dry_run": dry_run,
            },
        )

    async def review_ontology(
        self,
        *,
        subject_kind: Literal["entity", "metric"],
        subject_key: str,
        target_kind: Literal["binding", "caliber_param", "relation", "event_binding", "action_binding", "constraint_rule", "link"],
        item_id: str,
        status: Literal["confirmed", "verified", "rejected"],
        reason: str = "",
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/api/harness/ontology/review",
            json={
                "subject_kind": subject_kind,
                "subject_key": subject_key,
                "target_kind": target_kind,
                "item_id": item_id,
                "status": status,
                "reason": reason,
            },
        )

    async def attribute(
        self,
        session_id: str,
        metric_key: str,
        *,
        target_period: str | None = None,
        base_period: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        time_grain: str | None = None,
        max_object_hops: int | None = None,
        force_drill: bool = False,
        mode: HarnessMode | None = None,
        background: bool = False,
    ) -> dict[str, Any]:
        params = {"background": True} if background else None
        return await self._json(
            "POST",
            f"/api/harness/sessions/{session_id}/attribute",
            params=params,
            json={
                "metric_key": metric_key,
                "target_period": target_period,
                "base_period": base_period,
                "date_from": date_from,
                "date_to": date_to,
                "time_grain": time_grain,
                "max_object_hops": max_object_hops,
                "force_drill": force_drill,
                "mode": mode,
            },
        )

    # -- OpenAI 兼容网关快捷调用 ----------------------------------------------

    async def openai_models(self) -> dict[str, Any]:
        return await self._json("GET", "/api/v1/models")

    async def openai_chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str = "agentlab-harness-governed",
        session_id: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/api/v1/chat/completions",
            json={
                "model": model,
                "messages": messages,
                "stream": False,
                "session_id": session_id,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "metadata": dict(metadata or {}),
            },
        )

    # -- 全平台统一后台作业中心（/api/jobs）----------------------------------

    async def jobs_summary(self, *, active_only: bool = False, limit: int = 40) -> dict[str, Any]:
        return await self._json("GET", "/api/jobs/summary", params={"active_only": active_only, "limit": limit})

    async def list_jobs(
        self,
        *,
        active_only: bool = False,
        kind: str | None = None,
        dedupe_key: str | None = None,
        include_result: bool = False,
        limit: int = 40,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "active_only": active_only,
            "include_result": include_result,
            "limit": limit,
        }
        if kind:
            params["kind"] = kind
        if dedupe_key:
            params["dedupe_key"] = dedupe_key
        return await self._json("GET", "/api/jobs", params=params)

    async def get_job(self, job_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/jobs/{job_id}")

    async def cancel_job(self, job_id: str) -> dict[str, Any]:
        return await self._json("POST", f"/api/jobs/{job_id}/cancel")

    async def stream_job_events(self, job_id: str, *, after_seq: int = 0) -> AsyncIterator[dict[str, Any]]:
        async with self._client.stream(
            "GET",
            f"/api/jobs/{job_id}/events",
            params={"after_seq": after_seq},
        ) as resp:
            async for item in self._parse_sse(resp):
                yield item

    # -- 企业决策智能（Decision Intelligence）---------------------------------

    async def list_decision_methods(self, *, domain: str | None = None) -> list[dict[str, Any]]:
        params = {"domain": domain} if domain else None
        data = await self._json("GET", "/api/harness/decision-methods", params=params)
        return list(data.get("methods") or [])

    async def evaluate_decision(self, request: dict[str, Any]) -> dict[str, Any]:
        return await self._json("POST", "/api/harness/decisions", json={**request, "stream": False})

    async def stream_evaluate_decision(self, request: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        async with self._client.stream(
            "POST",
            "/api/harness/decisions",
            json={**request, "stream": True},
        ) as resp:
            async for item in self._parse_sse(resp):
                yield item

    async def get_decision(self, decision_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/harness/decisions/{decision_id}")

    async def simulate_decision(
        self,
        decision_id: str,
        *,
        assumptions_override: dict[str, Any] | None = None,
        policy_overrides: dict[str, Any] | None = None,
        hard_constraints: list[str] | None = None,
        simulation_config: dict[str, Any] | None = None,
        facts_override: dict[str, Any] | None = None,
        background: bool = False,
    ) -> dict[str, Any]:
        params = {"background": True} if background else None
        return await self._json(
            "POST",
            f"/api/harness/decisions/{decision_id}/simulate",
            params=params,
            json={
                "assumptions_override": dict(assumptions_override or {}),
                "policy_overrides": dict(policy_overrides or {}),
                "hard_constraints": hard_constraints,
                "simulation_config": dict(simulation_config or {}),
                "facts_override": dict(facts_override or {}),
            },
        )

    async def list_decision_blueprints(
        self,
        *,
        status: str | None = None,
        industry: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if status:
            params["status"] = status
        if industry:
            params["industry"] = industry
        data = await self._json("GET", "/api/harness/decision-blueprints", params=params or None)
        return list(data.get("blueprints") or [])

    async def create_decision_blueprint(self, spec: dict[str, Any]) -> dict[str, Any]:
        return await self._json("POST", "/api/harness/decision-blueprints", json=spec)

    async def delete_decision_blueprint(self, blueprint_id: str) -> dict[str, Any]:
        return await self._json("DELETE", f"/api/harness/decision-blueprints/{blueprint_id}")

    async def solidify_decision_blueprint(
        self,
        decision_id: str,
        *,
        name: str | None = None,
        industry: str = "企业固化蓝图",
        description: str = "",
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/api/harness/decisions/{decision_id}/solidify-blueprint",
            json={"name": name, "industry": industry, "description": description},
        )

    async def draft_decision(
        self,
        *,
        mode: str = "problem",
        problem: str = "",
        datasource: str | None = None,
        table: str | None = None,
        metric_keys: list[str] | None = None,
        entity_keys: list[str] | None = None,
        turn_id: str | None = None,
        mc_trials: int = 100_000,
        use_llm: bool = True,
        blueprint_id: str | None = None,
        force_draft: bool = False,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/api/harness/decisions/draft",
            json={
                "mode": mode,
                "problem": problem,
                "datasource": datasource,
                "table": table,
                "metric_keys": list(metric_keys or []),
                "entity_keys": list(entity_keys or []),
                "turn_id": turn_id,
                "mc_trials": mc_trials,
                "use_llm": use_llm,
                "blueprint_id": blueprint_id,
                "force_draft": force_draft,
            },
        )

    async def get_decision_grounding_catalog(self, *, turn_id: str | None = None) -> dict[str, Any]:
        params = {"turn_id": turn_id} if turn_id else None
        return await self._json("GET", "/api/harness/decisions/grounding-catalog", params=params)

    async def ground_decision_facts(
        self,
        *,
        context_refs: list[str] | None = None,
        fact_bindings: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/api/harness/decisions/ground-facts",
            json={
                "context_refs": list(context_refs or []),
                "fact_bindings": dict(fact_bindings or {}),
            },
        )

    async def execute_decision(self, decision_id: str, **kwargs: Any) -> dict[str, Any]:
        return await self._json("POST", f"/api/harness/decisions/{decision_id}/execute", json=kwargs)

    async def rollback_decision(self, decision_id: str, **kwargs: Any) -> dict[str, Any]:
        return await self._json("POST", f"/api/harness/decisions/{decision_id}/rollback", json=kwargs)

    async def replay_decision_policy(
        self,
        *,
        method_id: str | None = None,
        decision_domain: str | None = None,
        target_method_id: str | None = None,
        policy_overrides: dict[str, Any] | None = None,
        assumptions_override: dict[str, Any] | None = None,
        hard_constraints_override: list[str] | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/api/harness/decisions/replay",
            json={
                "method_id": method_id,
                "decision_domain": decision_domain,
                "target_method_id": target_method_id,
                "policy_overrides": dict(policy_overrides or {}),
                "assumptions_override": dict(assumptions_override or {}),
                "hard_constraints_override": hard_constraints_override,
                "limit": limit,
            },
        )

    async def list_decision_logs(
        self,
        *,
        method_id: str | None = None,
        decision_domain: str | None = None,
        status: str | None = None,
        include_shadow: bool = True,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"include_shadow": include_shadow, "limit": limit}
        if method_id:
            params["method_id"] = method_id
        if decision_domain:
            params["decision_domain"] = decision_domain
        if status:
            params["status"] = status
        data = await self._json("GET", "/api/harness/decision-logs", params=params)
        return list(data.get("logs") or [])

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
        return await self._json(
            "POST",
            f"/api/harness/decision-logs/{decision_id}/outcome",
            params={"drift_threshold": drift_threshold},
            json={
                "actual_metrics": actual_metrics,
                "observed_at": observed_at,
                "notes": notes,
                "actor": actor,
            },
        )

    async def get_decision_calibration(self, *, method_id: str | None = None) -> dict[str, Any]:
        params = {"method_id": method_id} if method_id else None
        return await self._json("GET", "/api/harness/decision-logs/calibration", params=params)

    async def review_decision_calibration(
        self,
        proposal_id: str,
        status: Literal["accepted", "dismissed"],
        *,
        note: str = "",
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/api/harness/decision-logs/calibration/{proposal_id}/review",
            json={"status": status, "note": note},
        )

    async def list_decision_policies(self, *, method_id: str | None = None) -> list[dict[str, Any]]:
        params = {"method_id": method_id} if method_id else None
        data = await self._json("GET", "/api/harness/decision-policies", params=params)
        return list(data.get("policies") or [])

    async def publish_decision_policy(
        self,
        method_id: str,
        *,
        policy_overrides: dict[str, Any] | None = None,
        assumptions_override: dict[str, Any] | None = None,
        note: str = "",
        source_replay_id: str | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/api/harness/decision-policies",
            json={
                "method_id": method_id,
                "policy_overrides": dict(policy_overrides or {}),
                "assumptions_override": dict(assumptions_override or {}),
                "note": note,
                "source_replay_id": source_replay_id,
            },
        )

    async def rollback_decision_policy(self, method_id: str, policy_version: str) -> dict[str, Any]:
        return await self._json(
            "POST",
            f"/api/harness/decision-policies/{method_id}/rollback",
            json={"policy_version": policy_version},
        )

    async def verify_decision_golden(self, method_id: str) -> dict[str, Any]:
        return await self._json("POST", f"/api/harness/decision-methods/{method_id}/verify-golden")

    async def create_decision_job(
        self,
        kind: Literal["evaluate", "replay", "trigger_fire"],
        *,
        request: dict[str, Any] | None = None,
        replay: dict[str, Any] | None = None,
        event_type: str = "",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/api/harness/decision-jobs",
            json={
                "kind": kind,
                "request": request,
                "replay": replay,
                "event_type": event_type,
                "payload": dict(payload or {}),
            },
        )

    async def list_decision_jobs(
        self,
        *,
        active_only: bool = False,
        kind: Literal["evaluate", "replay", "trigger_fire"] | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"active_only": active_only, "limit": limit}
        if kind:
            params["kind"] = kind
        return await self._json("GET", "/api/harness/decision-jobs", params=params)

    async def get_decision_job(self, job_id: str) -> dict[str, Any]:
        return await self._json("GET", f"/api/harness/decision-jobs/{job_id}")

    async def cancel_decision_job(self, job_id: str) -> dict[str, Any]:
        return await self._json("POST", f"/api/harness/decision-jobs/{job_id}/cancel")

    async def stream_decision_job_events(self, job_id: str, *, after_seq: int = 0) -> AsyncIterator[dict[str, Any]]:
        async with self._client.stream(
            "GET",
            f"/api/harness/decision-jobs/{job_id}/events",
            params={"after_seq": after_seq},
        ) as resp:
            async for item in self._parse_sse(resp):
                yield item

    async def list_decision_reservations(
        self,
        *,
        active_only: bool = True,
        resource_key: str | None = None,
        decision_id: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"active_only": active_only}
        if resource_key:
            params["resource_key"] = resource_key
        if decision_id:
            params["decision_id"] = decision_id
        data = await self._json("GET", "/api/harness/decision-reservations", params=params)
        return list(data.get("reservations") or [])

    async def list_decision_triggers(self, *, event_type: str | None = None) -> list[dict[str, Any]]:
        params = {"event_type": event_type} if event_type else None
        data = await self._json("GET", "/api/harness/decision-triggers", params=params)
        return list(data.get("triggers") or [])

    async def register_decision_trigger(self, spec: dict[str, Any]) -> dict[str, Any]:
        return await self._json("POST", "/api/harness/decision-triggers", json=spec)

    async def delete_decision_trigger(self, trigger_id: str) -> dict[str, Any]:
        return await self._json("DELETE", f"/api/harness/decision-triggers/{trigger_id}")

    async def fire_decision_event(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        return await self._json(
            "POST",
            "/api/harness/decision-triggers/fire",
            json={"event_type": event_type, "payload": payload},
        )


class HarnessClient:
    """面向同步脚本、Jupyter、Flask/Django/Streamlit 等同步项目的 Harness 客户端封装。"""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        api_key: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 180.0,
        max_retries: int = 2,
    ) -> None:
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True, name="agentlab-sdk-sync-loop")
        self._thread.start()
        self._async = self._run(
            self._build_async(
                base_url=base_url,
                api_key=api_key,
                transport=transport,
                headers=headers,
                timeout=timeout,
                max_retries=max_retries,
            )
        )

    @staticmethod
    async def _build_async(**kwargs: Any) -> AsyncHarnessClient:
        return AsyncHarnessClient(**kwargs)

    @classmethod
    def embedded(
        cls,
        *,
        app: Any = None,
        api_key: str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 180.0,
    ) -> "HarnessClient":
        if app is None:
            from app.main import app as default_app

            app = default_app
        return cls(
            base_url="http://harness.local",
            api_key=api_key,
            transport=httpx.ASGITransport(app=app),
            headers=headers,
            timeout=timeout,
            max_retries=0,
        )

    def _run(self, coro: Coroutine[Any, Any, _T]) -> _T:
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result()

    def close(self) -> None:
        if not self._loop.is_closed():
            try:
                self._run(self._async.aclose())
            finally:
                self._loop.call_soon_threadsafe(self._loop.stop)
                self._thread.join(timeout=3.0)
                self._loop.close()

    def __enter__(self) -> "HarnessClient":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def status(self) -> dict[str, Any]:
        return self._run(self._async.status())

    def capabilities(self) -> dict[str, Any]:
        return self._run(self._async.capabilities())

    def create_session(self, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.create_session(**kwargs))

    def list_sessions(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return self._run(self._async.list_sessions(limit=limit))

    def get_session(self, session_id: str) -> dict[str, Any]:
        return self._run(self._async.get_session(session_id))

    def delete_session(self, session_id: str) -> dict[str, Any]:
        return self._run(self._async.delete_session(session_id))

    def ask(self, prompt: str, *, session_id: str | None = None, mode: HarnessMode = "governed", title: str | None = None) -> dict[str, Any]:
        return self._run(self._async.ask(prompt, session_id=session_id, mode=mode, title=title))

    def run_turn(self, session_id: str, prompt: str, *, mode: HarnessMode | None = None) -> dict[str, Any]:
        return self._run(self._async.run_turn(session_id, prompt, mode=mode))

    def query(self, session_id: str, datasource: str, sql: str, *, direct_metric_key: str | None = None) -> dict[str, Any]:
        return self._run(self._async.query(session_id, datasource, sql, direct_metric_key=direct_metric_key))

    def invoke_tool(self, session_id: str, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        return self._run(self._async.invoke_tool(session_id, tool_name, arguments))

    def list_tools(self) -> list[dict[str, Any]]:
        return self._run(self._async.list_tools())

    def list_datasources(self) -> list[dict[str, Any]]:
        return self._run(self._async.list_datasources())

    def list_calibers(self) -> dict[str, Any]:
        return self._run(self._async.list_calibers())

    def prove_caliber(self, sql: str, *, datasource: str | None = None, metric_key: str | None = None) -> dict[str, Any]:
        return self._run(self._async.prove_caliber(sql, datasource=datasource, metric_key=metric_key))

    def diagnose_sql(self, datasource: str, sql: str) -> dict[str, Any]:
        return self._run(self._async.diagnose_sql(datasource, sql))

    def diagnose_draft(self, draft: str, *, session_id: str | None = None, mode: HarnessMode = "governed") -> dict[str, Any]:
        return self._run(self._async.diagnose_draft(draft, session_id=session_id, mode=mode))

    def verify(self, session_id: str) -> dict[str, Any]:
        return self._run(self._async.verify(session_id))

    def solidify(self, session_id: str, *, name: str | None = None, description: str = "") -> dict[str, Any]:
        return self._run(self._async.solidify(session_id, name=name, description=description))

    def export_proof_json(self, session_id: str) -> dict[str, Any]:
        return self._run(self._async.export_proof_json(session_id))

    def export_bundle_html(self, session_id: str) -> str:
        return self._run(self._async.export_bundle_html(session_id))

    def list_webhooks(self) -> list[dict[str, Any]]:
        return self._run(self._async.list_webhooks())

    def register_webhook(self, url: str, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.register_webhook(url, **kwargs))

    def delete_webhook(self, webhook_id: str) -> dict[str, Any]:
        return self._run(self._async.delete_webhook(webhook_id))

    def openai_chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.openai_chat(messages, **kwargs))

    def list_decision_methods(self, *, domain: str | None = None) -> list[dict[str, Any]]:
        return self._run(self._async.list_decision_methods(domain=domain))

    def evaluate_decision(self, request: dict[str, Any]) -> dict[str, Any]:
        return self._run(self._async.evaluate_decision(request))

    def get_decision(self, decision_id: str) -> dict[str, Any]:
        return self._run(self._async.get_decision(decision_id))

    def simulate_decision(self, decision_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.simulate_decision(decision_id, **kwargs))

    def execute_decision(self, decision_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.execute_decision(decision_id, **kwargs))

    def replay_decision_policy(self, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.replay_decision_policy(**kwargs))

    def list_decision_logs(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._run(self._async.list_decision_logs(**kwargs))

    def record_decision_outcome(self, decision_id: str, actual_metrics: dict[str, float], **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.record_decision_outcome(decision_id, actual_metrics, **kwargs))

    def get_decision_calibration(self, *, method_id: str | None = None) -> dict[str, Any]:
        return self._run(self._async.get_decision_calibration(method_id=method_id))

    def list_decision_reservations(self, **kwargs: Any) -> list[dict[str, Any]]:
        return self._run(self._async.list_decision_reservations(**kwargs))

    def list_decision_triggers(self, *, event_type: str | None = None) -> list[dict[str, Any]]:
        return self._run(self._async.list_decision_triggers(event_type=event_type))

    def register_decision_trigger(self, spec: dict[str, Any]) -> dict[str, Any]:
        return self._run(self._async.register_decision_trigger(spec))

    def delete_decision_trigger(self, trigger_id: str) -> dict[str, Any]:
        return self._run(self._async.delete_decision_trigger(trigger_id))

    def fire_decision_event(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._run(self._async.fire_decision_event(event_type, payload))

    def inspect_ontology(self, *, include_proposed: bool = True) -> dict[str, Any]:
        return self._run(self._async.inspect_ontology(include_proposed=include_proposed))

    def discover_ontology(self, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.discover_ontology(**kwargs))

    def review_ontology(self, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.review_ontology(**kwargs))

    def fork_session(self, session_id: str, *, title: str | None = None) -> dict[str, Any]:
        return self._run(self._async.fork_session(session_id, title=title))

    def compact_session(self, session_id: str, *, keep_recent: int = 4) -> dict[str, Any]:
        return self._run(self._async.compact_session(session_id, keep_recent=keep_recent))

    def export_session(self, session_id: str) -> dict[str, Any]:
        return self._run(self._async.export_session(session_id))

    def import_session(self, archive: dict[str, Any], *, preserve_id: bool = False) -> dict[str, Any]:
        return self._run(self._async.import_session(archive, preserve_id=preserve_id))

    def list_evidence(self, session_id: str) -> dict[str, Any]:
        return self._run(self._async.list_evidence(session_id))

    def get_evidence(self, session_id: str, alias: str) -> dict[str, Any]:
        return self._run(self._async.get_evidence(session_id, alias))

    def create_datasource(self, name: str, kind: str = "sqlite", **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.create_datasource(name, kind=kind, **kwargs))

    def jobs_summary(self, *, active_only: bool = False, limit: int = 40) -> dict[str, Any]:
        return self._run(self._async.jobs_summary(active_only=active_only, limit=limit))

    def list_jobs(self, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.list_jobs(**kwargs))

    def get_job(self, job_id: str) -> dict[str, Any]:
        return self._run(self._async.get_job(job_id))

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        return self._run(self._async.cancel_job(job_id))

    def draft_decision(self, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.draft_decision(**kwargs))

    def list_decision_blueprints(self, *, status: str | None = None, industry: str | None = None) -> list[dict[str, Any]]:
        return self._run(self._async.list_decision_blueprints(status=status, industry=industry))

    def create_decision_blueprint(self, spec: dict[str, Any]) -> dict[str, Any]:
        return self._run(self._async.create_decision_blueprint(spec))

    def delete_decision_blueprint(self, blueprint_id: str) -> dict[str, Any]:
        return self._run(self._async.delete_decision_blueprint(blueprint_id))

    def solidify_decision_blueprint(self, decision_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.solidify_decision_blueprint(decision_id, **kwargs))

    def get_decision_grounding_catalog(self, *, turn_id: str | None = None) -> dict[str, Any]:
        return self._run(self._async.get_decision_grounding_catalog(turn_id=turn_id))

    def ground_decision_facts(self, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.ground_decision_facts(**kwargs))

    def rollback_decision(self, decision_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.rollback_decision(decision_id, **kwargs))

    def list_decision_policies(self, *, method_id: str | None = None) -> list[dict[str, Any]]:
        return self._run(self._async.list_decision_policies(method_id=method_id))

    def publish_decision_policy(self, method_id: str, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.publish_decision_policy(method_id, **kwargs))

    def rollback_decision_policy(self, method_id: str, policy_version: str) -> dict[str, Any]:
        return self._run(self._async.rollback_decision_policy(method_id, policy_version))

    def verify_decision_golden(self, method_id: str) -> dict[str, Any]:
        return self._run(self._async.verify_decision_golden(method_id))

    def review_decision_calibration(self, proposal_id: str, status: Literal["accepted", "dismissed"], *, note: str = "") -> dict[str, Any]:
        return self._run(self._async.review_decision_calibration(proposal_id, status, note=note))

    def create_decision_job(self, kind: Literal["evaluate", "replay", "trigger_fire"], **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.create_decision_job(kind, **kwargs))

    def list_decision_jobs(self, **kwargs: Any) -> dict[str, Any]:
        return self._run(self._async.list_decision_jobs(**kwargs))

    def get_decision_job(self, job_id: str) -> dict[str, Any]:
        return self._run(self._async.get_decision_job(job_id))

    def cancel_decision_job(self, job_id: str) -> dict[str, Any]:
        return self._run(self._async.cancel_decision_job(job_id))


__all__ = [
    "AsyncHarnessClient",
    "HarnessAPIError",
    "HarnessClient",
    "HarnessMode",
    "PermissionDecision",
]
