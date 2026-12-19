"""10. `webhooks` — 出站事件 Webhook 注册中心与 HMAC-SHA256 签名投递器。

订阅 `HarnessBus` 全局事件流，向外部系统可靠推送会话生命周期、封存凭证、异动检测、权限审批与固化事件：
- 持久化注册表至 `<data_dir>/harness/webhooks.json`（支持随 `agentlab.json` 声明同步）；
- 默认走 `app.tools.net.assert_safe_url` 阻止 SSRF 与云元数据地址（显式 `allow_private=True` 时允许内网回调）；
- 自动附加 `X-AgentLab-Signature: sha256=<hmac>`、`X-AgentLab-Event`、`X-AgentLab-Delivery` 请求头；
- 指数退避重试 + 有界投递日志（`list_deliveries`）便于审计与排障。
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from fnmatch import fnmatch
import hashlib
import hmac
import json
import os
from pathlib import Path
import threading
import time
from typing import Any
from urllib.parse import urlparse
import uuid

import httpx

from agentlab_harness.bus import HarnessBus, HarnessEvent, harness_bus
from agentlab_harness.config import WebhookSpec


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sign_webhook_payload(secret: str, body: bytes) -> str:
    """计算标准 HMAC-SHA256 Webhook 签名头值 `sha256=<hex>`。"""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(secret: str, body: bytes, signature_header: str) -> bool:
    """常量时间校验收到的 `X-AgentLab-Signature` 头。"""
    expected = sign_webhook_payload(secret, body)
    return hmac.compare_digest(expected, str(signature_header or "").strip())


@dataclass
class WebhookRegistration:
    id: str
    url: str
    events: list[str] = field(default_factory=lambda: ["turn.completed", "session.sealed", "anomaly.detected"])
    secret: str | None = None
    enabled: bool = True
    allow_private: bool = False
    description: str = ""
    created_at: str = field(default_factory=_utc_iso)
    updated_at: str = field(default_factory=_utc_iso)

    def matches(self, event_type: str) -> bool:
        if not self.enabled:
            return False
        if not self.events:
            return True
        for pattern in self.events:
            if pattern == "*" or pattern == event_type or ("*" in pattern and fnmatch(event_type, pattern)):
                return True
        return False

    def to_storage_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_public_dict(self) -> dict[str, Any]:
        d = asdict(self)
        secret = d.pop("secret", None)
        d["has_secret"] = bool(secret)
        return d


@dataclass
class WebhookDelivery:
    id: str
    webhook_id: str
    event_type: str
    session_id: str
    url: str
    ok: bool
    status_code: int | None = None
    attempts: int = 1
    latency_ms: int = 0
    error: str | None = None
    created_at: str = field(default_factory=_utc_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _validate_webhook_url_syntax(url: str) -> str:
    clean = str(url or "").strip()
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Webhook URL 仅支持 http/https 协议，当前为 `{parsed.scheme or '空'}`")
    if not parsed.hostname:
        raise ValueError("Webhook URL 缺少主机名")
    return clean


class WebhookManager:
    """管理 Webhook 订阅、HMAC 签名投递与投递审计记录。"""

    def __init__(
        self,
        *,
        bus: HarnessBus | None = None,
        storage_dir: Path | None = None,
        max_deliveries: int = 200,
        timeout_s: float = 10.0,
        max_attempts: int = 3,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._bus = bus or harness_bus
        self._explicit_dir = Path(storage_dir).resolve() if storage_dir is not None else None
        self._lock = threading.Lock()
        self._loaded_path: str | None = None
        self._loaded_mtime_ns: int = 0
        self._hooks: dict[str, WebhookRegistration] = {}
        self._deliveries: deque[WebhookDelivery] = deque(maxlen=max_deliveries)
        self._timeout_s = timeout_s
        self._max_attempts = max(1, max_attempts)
        self._http_client = http_client
        self._inflight: set[asyncio.Task[Any]] = set()
        self._bus.on("*", self._on_bus_event)

    def _storage_path(self) -> Path:
        if self._explicit_dir is not None:
            self._explicit_dir.mkdir(parents=True, exist_ok=True)
            return self._explicit_dir / "webhooks.json"
        from agentlab_harness._io import default_data_dir

        d = default_data_dir() / "harness"
        d.mkdir(parents=True, exist_ok=True)
        return d / "webhooks.json"

    def set_http_client(self, client: httpx.AsyncClient | None) -> None:
        """注入自定义 `httpx.AsyncClient`（供测试 MockTransport 或企业代理使用）。"""
        self._http_client = client

    def _ensure_loaded(self) -> None:
        from agentlab_harness._io import file_mtime_ns

        path = self._storage_path()
        key = str(path.resolve())
        mtime = file_mtime_ns(path)
        with self._lock:
            if self._loaded_path == key and self._loaded_mtime_ns == mtime:
                return
            self._hooks.clear()
            if path.is_file():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    items = raw.get("webhooks") if isinstance(raw, dict) else raw
                    if isinstance(items, list):
                        for it in items:
                            if isinstance(it, dict) and it.get("id") and it.get("url"):
                                reg = WebhookRegistration(
                                    id=str(it["id"]),
                                    url=str(it["url"]),
                                    events=[str(e) for e in (it.get("events") or ["*"])],
                                    secret=it.get("secret"),
                                    enabled=bool(it.get("enabled", True)),
                                    allow_private=bool(it.get("allow_private", False)),
                                    description=str(it.get("description") or ""),
                                    created_at=str(it.get("created_at") or _utc_iso()),
                                    updated_at=str(it.get("updated_at") or _utc_iso()),
                                )
                                self._hooks[reg.id] = reg
                except Exception:  # noqa: BLE001
                    pass
            self._loaded_path = key
            self._loaded_mtime_ns = mtime

    def _persist(self) -> None:
        from agentlab_harness._io import atomic_write_text, file_mtime_ns

        path = self._storage_path()
        with self._lock:
            payload = {
                "webhooks": [h.to_storage_dict() for h in self._hooks.values()],
            }
            self._loaded_path = str(path.resolve())
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            self._loaded_mtime_ns = file_mtime_ns(path)

    def list_webhooks(self) -> list[dict[str, Any]]:
        self._ensure_loaded()
        with self._lock:
            items = [h.to_public_dict() for h in self._hooks.values()]
        items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return items

    def get_webhook(self, webhook_id: str) -> WebhookRegistration:
        self._ensure_loaded()
        with self._lock:
            reg = self._hooks.get(webhook_id)
        if reg is None:
            raise KeyError(f"Webhook `{webhook_id}` 不存在")
        return reg

    def register(
        self,
        url: str,
        *,
        events: list[str] | None = None,
        secret: str | None = None,
        enabled: bool = True,
        allow_private: bool = False,
        description: str = "",
        webhook_id: str | None = None,
    ) -> dict[str, Any]:
        clean_url = _validate_webhook_url_syntax(url)
        self._ensure_loaded()
        wid = webhook_id or f"wh_{uuid.uuid4().hex[:12]}"
        now = _utc_iso()
        with self._lock:
            prev = self._hooks.get(wid)
            reg = WebhookRegistration(
                id=wid,
                url=clean_url,
                events=[str(e).strip() for e in (events or ["turn.completed", "session.sealed", "anomaly.detected"]) if str(e).strip()],
                secret=secret if secret is not None else (prev.secret if prev else None),
                enabled=bool(enabled),
                allow_private=bool(allow_private),
                description=description,
                created_at=prev.created_at if prev else now,
                updated_at=now,
            )
            self._hooks[wid] = reg
        self._persist()
        return reg.to_public_dict()

    def unregister(self, webhook_id: str) -> dict[str, Any]:
        self._ensure_loaded()
        with self._lock:
            removed = self._hooks.pop(webhook_id, None)
        if removed is None:
            raise KeyError(f"Webhook `{webhook_id}` 不存在")
        self._persist()
        return {"deleted": True, "id": webhook_id}

    def sync_from_config(self, specs: list[WebhookSpec]) -> list[dict[str, Any]]:
        """将 `agentlab.json` 中声明的 `webhooks` 同步进注册表。"""
        synced: list[dict[str, Any]] = []
        for idx, spec in enumerate(specs or ()):
            secret_val = spec.secret
            if not secret_val and spec.secret_env:
                secret_val = os.environ.get(spec.secret_env)
            wid = spec.id or f"cfg_wh_{idx + 1}"
            synced.append(
                self.register(
                    spec.url,
                    events=list(spec.events or []),
                    secret=secret_val,
                    enabled=spec.enabled,
                    allow_private=spec.allow_private,
                    description=spec.description,
                    webhook_id=wid,
                )
            )
        return synced

    def list_deliveries(self, webhook_id: str | None = None, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                d.to_dict()
                for d in self._deliveries
                if webhook_id is None or d.webhook_id == webhook_id
            ]
        rows.reverse()
        return rows[:limit]

    async def deliver_event(
        self,
        reg: WebhookRegistration,
        event: HarnessEvent,
    ) -> WebhookDelivery:
        """向单个目标端点发送带签名 JSON 事件，支持指数退避重试。"""
        delivery_id = f"dlv_{uuid.uuid4().hex[:14]}"
        payload_bytes = json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "User-Agent": "AgentLab-Harness-Webhook/0.2",
            "X-AgentLab-Event": event.type,
            "X-AgentLab-Delivery": delivery_id,
            "X-AgentLab-Session-Id": event.session_id,
        }
        if reg.secret:
            headers["X-AgentLab-Signature"] = sign_webhook_payload(reg.secret, payload_bytes)

        started = time.monotonic()
        last_status: int | None = None
        last_err: str | None = None
        attempts = 0
        ok = False

        # 若未注入测试 client，执行标准 SSRF 安全校验并固定解析 IP（防 DNS Rebinding TOCTOU）
        pins: dict[str, str] = {}
        transport_factory: Any = None
        if self._http_client is None:
            try:
                from urllib.parse import urlparse

                try:
                    from app.tools.net import _pinned_transport, resolve_safe_url

                    safe_url, resolved_ip = await resolve_safe_url(reg.url, allow_intranet=reg.allow_private)
                    transport_factory = _pinned_transport
                except ImportError:
                    from agentlab_harness._io import pinned_transport_standalone, resolve_safe_url_standalone

                    safe_url, resolved_ip = await asyncio.to_thread(
                        resolve_safe_url_standalone, reg.url, allow_private=reg.allow_private
                    )
                    transport_factory = pinned_transport_standalone

                host = urlparse(safe_url).hostname
                if host and resolved_ip:
                    pins[host.split("%", 1)[0].lower()] = resolved_ip
            except Exception as exc:  # noqa: BLE001
                dlv = WebhookDelivery(
                    id=delivery_id,
                    webhook_id=reg.id,
                    event_type=event.type,
                    session_id=event.session_id,
                    url=reg.url,
                    ok=False,
                    status_code=None,
                    attempts=1,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    error=f"URL 安全校验未通过：{exc}",
                )
                with self._lock:
                    self._deliveries.append(dlv)
                return dlv

        for attempt in range(1, self._max_attempts + 1):
            attempts = attempt
            try:
                if self._http_client is not None:
                    resp = await self._http_client.post(
                        reg.url,
                        content=payload_bytes,
                        headers=headers,
                        timeout=self._timeout_s,
                    )
                else:
                    transport = transport_factory(pins) if (pins and transport_factory is not None) else None
                    async with httpx.AsyncClient(
                        timeout=self._timeout_s,
                        follow_redirects=False,
                        trust_env=False,
                        transport=transport,
                    ) as client:
                        resp = await client.post(reg.url, content=payload_bytes, headers=headers)
                last_status = resp.status_code
                if 200 <= resp.status_code < 300:
                    ok = True
                    last_err = None
                    break
                last_err = f"HTTP {resp.status_code}: {resp.text[:240]}"
                if 400 <= resp.status_code < 500 and resp.status_code != 429:
                    break
            except Exception as exc:  # noqa: BLE001
                last_err = str(exc)

            if attempt < self._max_attempts:
                await asyncio.sleep(min(0.2 * (2 ** (attempt - 1)), 2.0))

        dlv = WebhookDelivery(
            id=delivery_id,
            webhook_id=reg.id,
            event_type=event.type,
            session_id=event.session_id,
            url=reg.url,
            ok=ok,
            status_code=last_status,
            attempts=attempts,
            latency_ms=int((time.monotonic() - started) * 1000),
            error=last_err,
        )
        with self._lock:
            self._deliveries.append(dlv)
        return dlv

    def _on_bus_event(self, event: HarnessEvent) -> None:
        try:
            self._ensure_loaded()
        except Exception:  # noqa: BLE001
            return
        with self._lock:
            matched = [h for h in self._hooks.values() if h.matches(event.type)]
        if not matched:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        for reg in matched:
            task = loop.create_task(self.deliver_event(reg, event))
            self._inflight.add(task)
            task.add_done_callback(self._inflight.discard)

    async def flush(self, *, timeout_s: float = 5.0) -> None:
        """等待当前所有在途的 Webhook 异步投递完成（适合关闭前或测试断言前调用）。"""
        pending = list(self._inflight)
        if not pending:
            return
        await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=timeout_s)


#: 全局单例出站 Webhook 管理器
webhook_manager = WebhookManager(bus=harness_bus)
