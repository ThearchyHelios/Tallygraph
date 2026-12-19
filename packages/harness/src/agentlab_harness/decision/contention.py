"""13e. `decision.contention` — 跨决策稀缺资源软预占与冲突检测台账（Guardrail #2）。

防止多个并行 L2 审批中的决策各自“孤立可行”、获批后同时写回导致产线超负荷或安全库存超卖：
- 当 L2 决策评估通过并等待审批时，按推荐方案的 `resource_claims` 登记带 TTL 的软预占（Soft Reservation）；
- 新决策进入 Stage 2/4 或旧决策在 Stage 6 执行写回前，实时汇总同一 `resource_key` 上其他活跃预占量；
- 若申请量超出「总可用容量 - 其他决策已预占量」，发出 `severity="blocking"` 竞争告警并支持阻断超卖写回。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
from typing import Any, Sequence
import uuid

from agentlab_harness.decision.schema import ContentionWarning, ResourceClaim, parse_utc_iso, utc_iso


@dataclass
class ResourceReservation:
    reservation_id: str
    decision_id: str
    resource_key: str
    quantity: float
    unit: str = ""
    available_capacity: float | None = None
    actor: str = "system"
    owner: str | None = None
    status: str = "active"  # active | committed | released | expired
    created_at: str = field(default_factory=utc_iso)
    expires_at: str = field(default_factory=utc_iso)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ResourceContentionLedger:
    """线程安全、可持久化的跨决策稀缺资源软预占台账。"""

    def __init__(self, *, storage_dir: Path | None = None) -> None:
        self._explicit_dir = Path(storage_dir).resolve() if storage_dir is not None else None
        self._lock = threading.Lock()
        self._loaded_path: str | None = None
        self._loaded_mtime_ns: int = 0
        self._items: dict[str, ResourceReservation] = {}

    def _storage_path(self) -> Path:
        if self._explicit_dir is not None:
            self._explicit_dir.mkdir(parents=True, exist_ok=True)
            return self._explicit_dir / "reservations.json"
        from agentlab_harness._io import default_data_dir

        d = default_data_dir() / "harness" / "decisions"
        d.mkdir(parents=True, exist_ok=True)
        return d / "reservations.json"

    def _ensure_loaded(self) -> None:
        from agentlab_harness._io import file_mtime_ns

        path = self._storage_path()
        key = str(path.resolve())
        mtime = file_mtime_ns(path)
        with self._lock:
            if self._loaded_path == key and self._loaded_mtime_ns == mtime:
                return
            self._items.clear()
            if path.is_file():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    rows = raw.get("reservations") if isinstance(raw, dict) else raw
                    if isinstance(rows, list):
                        for r in rows:
                            if isinstance(r, dict) and r.get("reservation_id"):
                                rec = ResourceReservation(
                                    reservation_id=str(r["reservation_id"]),
                                    decision_id=str(r.get("decision_id") or ""),
                                    resource_key=str(r.get("resource_key") or ""),
                                    quantity=float(r.get("quantity") or 0.0),
                                    unit=str(r.get("unit") or ""),
                                    available_capacity=float(r["available_capacity"]) if r.get("available_capacity") is not None else None,
                                    actor=str(r.get("actor") or "system"),
                                    owner=str(r["owner"]) if r.get("owner") else None,
                                    status=str(r.get("status") or "active"),
                                    created_at=str(r.get("created_at") or utc_iso()),
                                    expires_at=str(r.get("expires_at") or utc_iso()),
                                    note=str(r.get("note") or ""),
                                )
                                self._items[rec.reservation_id] = rec
                except Exception:  # noqa: BLE001
                    pass
            self._loaded_path = key
            self._loaded_mtime_ns = mtime

    def _persist(self) -> None:
        from agentlab_harness._io import atomic_write_text, file_mtime_ns

        path = self._storage_path()
        with self._lock:
            # 清理历史终态占坑，防止长时间运行内存与文件无限增长（INF-3）
            if len(self._items) > 1000:
                terminal = [
                    r for r in self._items.values() if r.status != "active"
                ]
                terminal.sort(key=lambda r: r.created_at)
                for stale in terminal[: max(0, len(self._items) - 800)]:
                    self._items.pop(stale.reservation_id, None)
            payload = {"reservations": [r.to_dict() for r in self._items.values()]}
            self._loaded_path = str(path.resolve())
        atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        with self._lock:
            self._loaded_mtime_ns = file_mtime_ns(path)

    def _expire_locked(self, now: datetime) -> bool:
        changed = False
        for rec in self._items.values():
            if rec.status == "active":
                exp = parse_utc_iso(rec.expires_at)
                if exp is not None and exp <= now:
                    rec.status = "expired"
                    changed = True
        return changed

    def check_contention(
        self,
        claims: Sequence[ResourceClaim],
        *,
        exclude_decision_id: str | None = None,
        now: datetime | None = None,
    ) -> list[ContentionWarning]:
        """核验待申请的资源清单是否与其他活跃审批中的决策存在竞争或超卖风险。"""
        if not claims:
            return []
        self._ensure_loaded()
        moment = now or datetime.now(timezone.utc)
        warnings: list[ContentionWarning] = []
        changed = False
        with self._lock:
            changed = self._expire_locked(moment)
            active_items = [
                r
                for r in self._items.values()
                if r.status == "active" and (exclude_decision_id is None or r.decision_id != exclude_decision_id)
            ]
        if changed:
            self._persist()

        for claim in claims:
            if claim.quantity <= 0:
                continue
            competing = [r for r in active_items if r.resource_key == claim.resource_key]
            if not competing:
                continue
            reserved_qty = round(sum(r.quantity for r in competing), 6)
            competing_ids = sorted({r.decision_id for r in competing})
            cap = claim.available_capacity
            remaining = round(cap - reserved_qty, 6) if cap is not None else None
            overbooked = remaining is not None and claim.quantity > remaining + 1e-9
            unit_s = f" {claim.unit}" if claim.unit else ""
            if overbooked:
                msg = (
                    f"稀缺资源 `{claim.resource_key}` 存在超卖冲突：当前总可用 {cap:g}{unit_s}，"
                    f"已有 {len(competing_ids)} 个待批决策软预占 {reserved_qty:g}{unit_s}（剩余 {max(0.0, remaining or 0.0):g}{unit_s}），"
                    f"本次申请 {claim.quantity:g}{unit_s}，同时批复将突破产能/库存上限。"
                )
            else:
                msg = (
                    f"稀缺资源 `{claim.resource_key}` 存在并行待批预占：已有 {len(competing_ids)} 个待批决策"
                    f"预占 {reserved_qty:g}{unit_s}，本次申请 {claim.quantity:g}{unit_s}，请关注联合负荷。"
                )
            warnings.append(
                ContentionWarning(
                    resource_key=claim.resource_key,
                    requested_qty=round(claim.quantity, 6),
                    reserved_qty=reserved_qty,
                    available_capacity=cap,
                    remaining_after_reservations=remaining,
                    competing_decision_ids=competing_ids,
                    severity="blocking" if overbooked else "warning",
                    message=msg,
                )
            )
        return warnings

    def reserve(
        self,
        decision_id: str,
        claims: Sequence[ResourceClaim],
        *,
        ttl_seconds: int = 14400,
        actor: str = "system",
        owner: str | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """为指定决策登记稀缺资源软预占（幂等替换该决策的旧预占；过期时刻永远基于服务端墙钟防伪造超长锁）。"""
        self._ensure_loaded()
        wall_now = datetime.now(timezone.utc)
        moment = min(now, wall_now) if now is not None else wall_now
        expires = wall_now + timedelta(seconds=max(60, min(604800, int(ttl_seconds))))
        created: list[dict[str, Any]] = []
        with self._lock:
            self._expire_locked(wall_now)
            for r in self._items.values():
                if r.decision_id == decision_id and r.status == "active":
                    r.status = "released"
            for c in claims:
                if c.quantity <= 0:
                    continue
                rec = ResourceReservation(
                    reservation_id=f"rsv_{uuid.uuid4().hex[:12]}",
                    decision_id=decision_id,
                    resource_key=c.resource_key,
                    quantity=round(float(c.quantity), 6),
                    unit=c.unit,
                    available_capacity=c.available_capacity,
                    actor=actor,
                    owner=owner or actor,
                    status="active",
                    created_at=utc_iso(moment),
                    expires_at=utc_iso(expires),
                    note=c.description,
                )
                self._items[rec.reservation_id] = rec
                created.append(rec.to_dict())
        self._persist()
        return created

    def release(self, decision_id: str, *, final_status: str = "released") -> int:
        self._ensure_loaded()
        count = 0
        with self._lock:
            for r in self._items.values():
                if r.decision_id == decision_id and r.status == "active":
                    r.status = final_status
                    count += 1
        if count:
            self._persist()
        return count

    def list_reservations(
        self,
        *,
        active_only: bool = True,
        resource_key: str | None = None,
        decision_id: str | None = None,
        owner: str | None = None,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        self._ensure_loaded()
        moment = now or datetime.now(timezone.utc)
        with self._lock:
            changed = self._expire_locked(moment)
            rows = [
                r.to_dict()
                for r in self._items.values()
                if (not active_only or r.status == "active")
                and (resource_key is None or r.resource_key == resource_key)
                and (decision_id is None or r.decision_id == decision_id)
                and (owner is None or r.owner == owner or r.actor == owner)
            ]
        if changed:
            self._persist()
        rows.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return rows
