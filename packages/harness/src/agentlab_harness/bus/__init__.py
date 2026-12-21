"""2. `bus` — 统一类型化事件总线（对标 OpenCode `bus/`）。

所有 Harness 会话生命周期事件、流式 Token、工具调用、证据入账、认知 LSP 诊断、权限门禁与封存状态
全部经由此总线广播，保证 CLI、TUI、Python/TS SDK、MCP 与 Web 工作台消费完全一致的事件契约。
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict, defaultdict, deque
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import threading
from typing import Any, AsyncIterator, Iterator


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass(frozen=True)
class HarnessEvent:
    seq: int
    type: str
    session_id: str
    turn_id: str | None = None
    run_id: str | None = None
    ts: str = field(default_factory=_utc_iso)
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class HarnessBus:
    """协程与线程安全的会话级 Pub/Sub 事件总线，内置环形历史缓存支持断线重放。"""

    def __init__(self, *, max_history_per_session: int = 1000, max_sessions: int = 500) -> None:
        self._max_history = max_history_per_session
        self._max_sessions = max(16, int(max_sessions))
        self._lock = threading.Lock()
        self._seq_by_session: dict[str, int] = defaultdict(int)
        self._history: OrderedDict[str, deque[HarnessEvent]] = OrderedDict()
        self._subscribers: dict[str | None, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[HarnessEvent]]]] = (
            defaultdict(set)
        )
        # 本地事件监听器（支持精确事件名或 "*" 通配，供嵌入项目与 Outbound Webhook 消费）
        self._listeners: dict[str, list[Any]] = defaultdict(list)

    def _history_for_locked(self, session_id: str) -> deque[HarnessEvent]:
        buf = self._history.get(session_id)
        if buf is None:
            buf = deque(maxlen=self._max_history)
            self._history[session_id] = buf
        else:
            self._history.move_to_end(session_id)
        return buf

    def _evict_stale_sessions_locked(self) -> None:
        while len(self._history) > self._max_sessions:
            victim: str | None = None
            for sid in self._history:
                if not self._subscribers.get(sid):
                    victim = sid
                    break
            if victim is None:
                break
            self._history.pop(victim, None)
            self._seq_by_session.pop(victim, None)
            self._subscribers.pop(victim, None)

    def on(self, event_type: str, callback: Any) -> Any:
        """注册本地事件监听器（同步或异步可调用对象），支持 `event_type="*"` 监听全部事件。"""
        with self._lock:
            if callback not in self._listeners[event_type]:
                self._listeners[event_type].append(callback)
        return callback

    def off(self, event_type: str, callback: Any) -> None:
        """注销本地事件监听器。"""
        with self._lock:
            items = self._listeners.get(event_type)
            if items and callback in items:
                items.remove(callback)

    def seed_sequence(self, session_id: str, last_seq: int) -> None:
        with self._lock:
            if last_seq > self._seq_by_session[session_id]:
                self._seq_by_session[session_id] = last_seq
            self._history_for_locked(session_id)
            self._evict_stale_sessions_locked()

    def publish(
        self,
        event_type: str,
        *,
        session_id: str,
        turn_id: str | None = None,
        run_id: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> HarnessEvent:
        with self._lock:
            self._seq_by_session[session_id] += 1
            seq = self._seq_by_session[session_id]
            ev = HarnessEvent(
                seq=seq,
                type=event_type,
                session_id=session_id,
                turn_id=turn_id,
                run_id=run_id,
                data=dict(data or {}),
            )
            self._history_for_locked(session_id).append(ev)
            self._evict_stale_sessions_locked()
            targets = list(self._subscribers.get(session_id, set())) + list(self._subscribers.get(None, set()))
            listeners = list(self._listeners.get(event_type, ())) + list(self._listeners.get("*", ()))

        for loop, queue in targets:
            if not loop.is_closed():
                loop.call_soon_threadsafe(self._safe_put, queue, ev)

        for cb in listeners:
            try:
                res = cb(ev)
                if asyncio.iscoroutine(res):
                    try:
                        running_loop = asyncio.get_running_loop()
                        running_loop.create_task(res)
                    except RuntimeError:
                        res.close()
            except Exception:  # noqa: BLE001
                pass
        return ev

    @staticmethod
    def _safe_put(queue: asyncio.Queue[HarnessEvent], ev: HarnessEvent) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(ev)
        except asyncio.QueueFull:
            pass

    def history(self, session_id: str, *, after_seq: int = 0) -> list[HarnessEvent]:
        with self._lock:
            buf = self._history.get(session_id)
            if buf is None:
                return []
            self._history.move_to_end(session_id)
            return [e for e in buf if e.seq > after_seq]

    @contextmanager
    def open_subscription(
        self,
        session_id: str | None = None,
        *,
        after_seq: int = 0,
        replay: bool = True,
    ) -> Iterator[tuple[list[HarnessEvent], asyncio.Queue[HarnessEvent]]]:
        """直接暴露订阅队列与历史积压（供 SSE 心跳轮询 `queue.get()`，避免 `wait_for` 超时取消异步生成器）。"""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[HarnessEvent] = asyncio.Queue(maxsize=1024)
        sub_entry = (loop, queue)
        with self._lock:
            backlog = (
                [e for e in self._history.get(session_id, ()) if e.seq > after_seq]
                if (replay and session_id is not None)
                else []
            )
            self._subscribers[session_id].add(sub_entry)
        try:
            yield backlog, queue
        finally:
            with self._lock:
                subs = self._subscribers.get(session_id)
                if subs is not None:
                    subs.discard(sub_entry)
                    if not subs and session_id is not None:
                        self._subscribers.pop(session_id, None)

    async def subscribe(
        self,
        session_id: str | None = None,
        *,
        after_seq: int = 0,
        replay: bool = True,
    ) -> AsyncIterator[HarnessEvent]:
        with self.open_subscription(session_id, after_seq=after_seq, replay=replay) as (backlog, queue):
            last_seen = after_seq
            for item in backlog:
                last_seen = max(last_seen, item.seq)
                yield item
            while True:
                ev = await queue.get()
                if session_id is not None and ev.seq <= last_seen:
                    continue
                last_seen = max(last_seen, ev.seq)
                yield ev


#: 进程内全局单例总线
harness_bus = HarnessBus()
