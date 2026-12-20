"""13f. `decision.triggers` — 事件驱动主动决策触发器（Guardrail #6）。

将「人找决策」升级为「业务异常倒逼决策找人」：
- 支持按本体指标异常事件（如 `inventory.low_stock`、`mes.line_breakdown`、`crm.rush_order`）注册触发规则；
- 使用安全 AST 表达式评估触发条件（如 `stock_qty < safety_threshold and aging_days >= 180`）；
- 内置冷却去重（`cooldown_seconds`），避免抖动事件在短时间内重复发起相同审批单；
- 命中后自动执行 Stage 1–5 评估，并在 `HarnessBus` 发布 `decision.triggered`（进而自动触达出站 Webhook / IM 审批卡）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from fnmatch import fnmatch
import json
from pathlib import Path
import threading
from typing import Any

from agentlab_harness.decision.constraints import ConstraintSyntaxError, evaluate_expression, validate_expression_ast
from agentlab_harness.decision.schema import DecisionTriggerSpec, parse_utc_iso, utc_iso


class DecisionTriggerRegistry:
    """持久化管理事件驱动主动决策触发规则。"""

    def __init__(self, *, storage_dir: Path | None = None) -> None:
        self._explicit_dir = Path(storage_dir).resolve() if storage_dir is not None else None
        self._lock = threading.Lock()
        self._loaded_path: str | None = None
        self._loaded_mtime_ns: int = 0
        self._triggers: dict[str, DecisionTriggerSpec] = {}

    def _storage_path(self) -> Path:
        if self._explicit_dir is not None:
            self._explicit_dir.mkdir(parents=True, exist_ok=True)
            return self._explicit_dir / "triggers.json"
        from agentlab_harness._io import default_data_dir

        d = default_data_dir() / "harness" / "decisions"
        d.mkdir(parents=True, exist_ok=True)
        return d / "triggers.json"

    def _ensure_loaded(self) -> None:
        from agentlab_harness._io import file_mtime_ns

        path = self._storage_path()
        key = str(path.resolve())
        mtime = file_mtime_ns(path)
        with self._lock:
            if self._loaded_path == key and self._loaded_mtime_ns == mtime:
                return
            self._triggers.clear()
            if path.is_file():
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    rows = raw.get("triggers") if isinstance(raw, dict) else raw
                    if isinstance(rows, list):
                        for item in rows:
                            if isinstance(item, dict) and item.get("id"):
                                spec = DecisionTriggerSpec.model_validate(item)
                                self._triggers[spec.id] = spec
                except Exception:  # noqa: BLE001
                    pass
            self._loaded_path = key
            self._loaded_mtime_ns = mtime

    def _persist(self) -> None:
        from agentlab_harness._io import atomic_write_text, file_mtime_ns

        path = self._storage_path()
        with self._lock:
            payload = {"triggers": [t.model_dump() for t in self._triggers.values()]}
            self._loaded_path = str(path.resolve())
        atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        with self._lock:
            self._loaded_mtime_ns = file_mtime_ns(path)

    def register(
        self,
        spec: DecisionTriggerSpec | dict[str, Any],
        *,
        owner: str | None = None,
        restrict_owner: bool = False,
    ) -> DecisionTriggerSpec:
        parsed = spec if isinstance(spec, DecisionTriggerSpec) else DecisionTriggerSpec.model_validate(spec)
        if owner and not parsed.owner:
            parsed.owner = owner
        # 注册前通过静态 AST 遍历完整校验条件语法，阻断隐藏在短路右侧的非法节点
        validate_expression_ast(parsed.condition)
        self._ensure_loaded()
        with self._lock:
            existing = self._triggers.get(parsed.id)
            if existing is not None and restrict_owner and existing.owner != owner:
                raise PermissionError(f"没有权限覆盖其他账号或密钥的决策触发器 `{parsed.id}`")
            self._triggers[parsed.id] = parsed
        self._persist()
        return parsed

    def get(self, trigger_id: str) -> DecisionTriggerSpec:
        self._ensure_loaded()
        with self._lock:
            found = self._triggers.get(trigger_id)
        if found is None:
            raise KeyError(f"决策触发器 `{trigger_id}` 不存在")
        return found.model_copy(deep=True)

    def delete(self, trigger_id: str) -> dict[str, Any]:
        self._ensure_loaded()
        with self._lock:
            removed = self._triggers.pop(trigger_id, None)
        if removed is None:
            raise KeyError(f"决策触发器 `{trigger_id}` 不存在")
        self._persist()
        return {"deleted": True, "id": trigger_id}

    def list_triggers(self, *, event_type: str | None = None, owner: str | None = None) -> list[dict[str, Any]]:
        self._ensure_loaded()
        with self._lock:
            items = [
                t.model_dump()
                for t in self._triggers.values()
                if (event_type is None or self._event_matches(t.event_type, event_type))
                and (owner is None or t.owner == owner)
            ]
        items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return items

    @staticmethod
    def _event_matches(pattern: str, event_type: str) -> bool:
        return pattern == "*" or pattern == event_type or ("*" in pattern and fnmatch(event_type, pattern))

    def match_event(
        self,
        event_type: str,
        payload: dict[str, Any],
        *,
        owner: str | None = None,
        now: datetime | None = None,
    ) -> tuple[list[DecisionTriggerSpec], list[dict[str, Any]]]:
        """评估入站业务事件，返回 `(matched_ready_triggers, skipped_details)` 并更新冷却计时。"""
        self._ensure_loaded()
        moment = now or datetime.now(timezone.utc)
        ready: list[DecisionTriggerSpec] = []
        skipped: list[dict[str, Any]] = []
        dirty = False

        with self._lock:
            for trig in self._triggers.values():
                if owner is not None and trig.owner != owner:
                    continue
                if not trig.enabled or not self._event_matches(trig.event_type, event_type):
                    continue
                try:
                    cond_ok = bool(evaluate_expression(trig.condition, payload))
                except (KeyError, ConstraintSyntaxError) as exc:
                    skipped.append({"trigger_id": trig.id, "name": trig.name, "reason": f"condition_not_met:{exc}"})
                    continue
                if not cond_ok:
                    skipped.append({"trigger_id": trig.id, "name": trig.name, "reason": "condition_false"})
                    continue

                # 冷却去重检查
                if trig.cooldown_seconds > 0 and trig.last_fired_at:
                    last_dt = parse_utc_iso(trig.last_fired_at)
                    if last_dt is not None and (moment - last_dt).total_seconds() < trig.cooldown_seconds:
                        skipped.append({"trigger_id": trig.id, "name": trig.name, "reason": "cooldown_active"})
                        continue

                trig.last_fired_at = utc_iso(moment)
                trig.fire_count += 1
                dirty = True
                ready.append(trig.model_copy(deep=True))

        if dirty:
            self._persist()
        return ready, skipped
