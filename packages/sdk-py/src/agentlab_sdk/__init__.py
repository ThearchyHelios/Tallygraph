"""`agentlab_sdk` — AgentLab Full Harness Python SDK（对标 `@opencode-ai/sdk`）。

支持两种连接形态：
1. **远程 / 本地守护进程模式**：`AsyncHarnessClient("http://127.0.0.1:8000")`，通过 HTTP + SSE 流式交互；
2. **零端口进程内嵌入模式**：`AsyncHarnessClient.embedded()`，直接经 `httpx.ASGITransport` 驱动进程内 FastAPI Harness，
   无需另起端口即可在脚本、自动化流水线与单元测试中享受完整会话、认知诊断与封存能力。
"""
from __future__ import annotations

import json
from typing import Any, AsyncIterator, Literal

import httpx

HarnessMode = Literal["explore", "governed", "architect"]
PermissionDecision = Literal["once", "always", "reject"]


class AsyncHarnessClient:
    """类型化异步 Harness 客户端，提供 `sessions`、`diagnostics`、`workspace` 等领域访问接口。"""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8000",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 180.0,
    ) -> None:
        merged_headers = {"X-AgentLab-Request": "1", **(headers or {})}
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            transport=transport,
            headers=merged_headers,
            timeout=timeout,
        )

    @classmethod
    def embedded(cls) -> "AsyncHarnessClient":
        """构造零端口进程内嵌入式 Harness 客户端。"""
        from app.main import app

        return cls(
            base_url="http://harness.local",
            transport=httpx.ASGITransport(app=app),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> "AsyncHarnessClient":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()

    async def status(self) -> dict[str, Any]:
        r = await self._client.get("/api/harness/status")
        r.raise_for_status()
        return r.json()

    async def init_workspace(self, directory: str | None = None, *, name: str | None = None) -> dict[str, Any]:
        r = await self._client.post(
            "/api/harness/workspace/init",
            json={"directory": directory, "name": name},
        )
        r.raise_for_status()
        return r.json()

    async def sync_workspace(self, directory: str | None = None) -> dict[str, Any]:
        r = await self._client.post("/api/harness/workspace/sync", json={"directory": directory})
        r.raise_for_status()
        return r.json()

    async def export_workspace(self, directory: str | None = None) -> dict[str, Any]:
        r = await self._client.post("/api/harness/workspace/export", json={"directory": directory})
        r.raise_for_status()
        return r.json()

    async def list_sessions(self, *, limit: int = 50) -> list[dict[str, Any]]:
        r = await self._client.get("/api/harness/sessions", params={"limit": limit})
        r.raise_for_status()
        return list(r.json().get("sessions") or [])

    async def create_session(
        self,
        *,
        title: str | None = None,
        mode: HarnessMode | None = None,
        model: dict[str, Any] | None = None,
        permissions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        r = await self._client.post(
            "/api/harness/sessions",
            json={
                "title": title,
                "mode": mode,
                "model": model,
                "permissions": permissions,
            },
        )
        r.raise_for_status()
        return r.json()

    async def get_session(self, session_id: str) -> dict[str, Any]:
        r = await self._client.get(f"/api/harness/sessions/{session_id}")
        r.raise_for_status()
        return r.json()

    async def set_mode(self, session_id: str, mode: HarnessMode) -> dict[str, Any]:
        r = await self._client.patch(f"/api/harness/sessions/{session_id}", json={"mode": mode})
        r.raise_for_status()
        return r.json()

    async def fork_session(self, session_id: str, *, title: str | None = None) -> dict[str, Any]:
        r = await self._client.post(f"/api/harness/sessions/{session_id}/fork", json={"title": title})
        r.raise_for_status()
        return r.json()

    async def run_turn(
        self,
        session_id: str,
        prompt: str,
        *,
        mode: HarnessMode | None = None,
    ) -> dict[str, Any]:
        r = await self._client.post(
            f"/api/harness/sessions/{session_id}/turns",
            json={"prompt": prompt, "mode": mode, "stream": False},
        )
        r.raise_for_status()
        return r.json()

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
            resp.raise_for_status()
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

    async def reply_permission(
        self,
        session_id: str,
        request_id: str,
        decision: PermissionDecision,
        *,
        note: str = "",
    ) -> dict[str, Any]:
        r = await self._client.post(
            f"/api/harness/sessions/{session_id}/permissions/{request_id}",
            json={"decision": decision, "note": note},
        )
        r.raise_for_status()
        return r.json()

    async def list_evidence(self, session_id: str) -> dict[str, Any]:
        r = await self._client.get(f"/api/harness/sessions/{session_id}/evidence")
        r.raise_for_status()
        return r.json()

    async def get_evidence(self, session_id: str, alias: str) -> dict[str, Any]:
        r = await self._client.get(f"/api/harness/sessions/{session_id}/evidence/{alias}")
        r.raise_for_status()
        return r.json()

    async def run_subagent(
        self,
        session_id: str,
        subagent_name: str,
        *,
        task: str | None = None,
    ) -> dict[str, Any]:
        clean = subagent_name.lstrip("@")
        r = await self._client.post(
            f"/api/harness/sessions/{session_id}/subagents/{clean}",
            json={"task": task},
        )
        r.raise_for_status()
        return r.json()

    async def solidify(
        self,
        session_id: str,
        *,
        name: str | None = None,
        description: str = "",
        report_template: str | None = None,
    ) -> dict[str, Any]:
        r = await self._client.post(
            f"/api/harness/sessions/{session_id}/solidify",
            json={"name": name, "description": description, "report_template": report_template},
        )
        r.raise_for_status()
        return r.json()

    async def verify(self, session_id: str) -> dict[str, Any]:
        r = await self._client.get(f"/api/harness/sessions/{session_id}/verify")
        r.raise_for_status()
        return r.json()

    async def export_bundle_html(self, session_id: str) -> str:
        r = await self._client.get(f"/api/harness/sessions/{session_id}/bundle.html")
        r.raise_for_status()
        return r.text

    async def export_proof_json(self, session_id: str) -> dict[str, Any]:
        r = await self._client.get(f"/api/harness/sessions/{session_id}/proof.json")
        r.raise_for_status()
        return r.json()

    async def diagnose_sql(self, datasource: str, sql: str) -> dict[str, Any]:
        r = await self._client.post(
            "/api/harness/diagnostics/sql",
            json={"datasource": datasource, "sql": sql},
        )
        r.raise_for_status()
        return r.json()

    async def diagnose_draft(
        self,
        draft: str,
        *,
        session_id: str | None = None,
        mode: HarnessMode = "governed",
    ) -> dict[str, Any]:
        r = await self._client.post(
            "/api/harness/diagnostics/draft",
            json={"draft": draft, "session_id": session_id, "mode": mode},
        )
        r.raise_for_status()
        return r.json()

    async def inspect_ontology(self, *, include_proposed: bool = True) -> dict[str, Any]:
        r = await self._client.get(
            "/api/harness/ontology",
            params={"include_proposed": include_proposed},
        )
        r.raise_for_status()
        return r.json()

    async def discover_ontology(
        self,
        *,
        datasource: str | None = None,
        source_ids: list[str] | None = None,
        note: str = "",
        use_llm: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        r = await self._client.post(
            "/api/harness/ontology/discover",
            json={
                "datasource": datasource,
                "source_ids": source_ids,
                "note": note,
                "use_llm": use_llm,
                "dry_run": dry_run,
            },
        )
        r.raise_for_status()
        return r.json()

    async def review_ontology(
        self,
        *,
        subject_kind: Literal["entity", "metric"],
        subject_key: str,
        target_kind: Literal["binding", "caliber_param", "relation", "event_binding", "link"],
        item_id: str,
        status: Literal["confirmed", "verified", "rejected"],
        reason: str = "",
    ) -> dict[str, Any]:
        r = await self._client.post(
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
        r.raise_for_status()
        return r.json()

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
    ) -> dict[str, Any]:
        r = await self._client.post(
            f"/api/harness/sessions/{session_id}/attribute",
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
        r.raise_for_status()
        return r.json()


__all__ = ["AsyncHarnessClient", "HarnessMode", "PermissionDecision"]
