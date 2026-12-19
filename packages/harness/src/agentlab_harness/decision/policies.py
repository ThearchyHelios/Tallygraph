"""13l. `decision.policies` — Stage 7 决策策略版本库与校准提案人工审批状态持久化。

职责：
- 将历史策略回放（Policy Replay）验证通过的候选策略发布为单调递增的版本化策略（`pol_<base>_v<N>`），
  支持版本查询、一键回滚与回放证据关联（`source_replay_id`）；
- 持久化人工对 `CalibrationProposal` 的审阅决定（`accepted` / `dismissed`），避免提案刷新后反复弹出。
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import threading
from typing import Any, Literal

from pydantic import BaseModel, Field

from agentlab_harness.decision.schema import utc_iso


class DecisionPolicyVersion(BaseModel):
    policy_version: str
    method_id: str
    policy_overrides: dict[str, Any] = Field(default_factory=dict)
    assumptions_override: dict[str, Any] = Field(default_factory=dict)
    published_by: str = "operator"
    published_at: str = Field(default_factory=utc_iso)
    note: str = ""
    source_replay_id: str | None = None
    active: bool = True


class PolicyRegistry:
    """线程安全、文件持久化的决策策略版本与校准提案状态注册表。"""

    def __init__(self, *, storage_dir: Path | None = None) -> None:
        self._explicit_dir = Path(storage_dir).resolve() if storage_dir is not None else None
        self._lock = threading.Lock()
        self._loaded_path: str | None = None
        self._versions: dict[str, list[dict[str, Any]]] = {}
        self._proposal_reviews: dict[str, dict[str, Any]] = {}

    def _file_path(self) -> Path:
        if self._explicit_dir is not None:
            d = self._explicit_dir
            d.mkdir(parents=True, exist_ok=True)
            return d / "policies.json"
        from agentlab_harness._io import default_data_dir

        d = default_data_dir() / "harness" / "decisions"
        d.mkdir(parents=True, exist_ok=True)
        return d / "policies.json"

    def _ensure_loaded(self) -> None:
        from agentlab_harness._io import file_mtime_ns

        fp = self._file_path()
        key = str(fp.resolve())
        mtime = file_mtime_ns(fp)
        with self._lock:
            if self._loaded_path == key and getattr(self, "_loaded_mtime_ns", 0) == mtime:
                return
            self._versions.clear()
            self._proposal_reviews.clear()
            if fp.exists():
                try:
                    raw = json.loads(fp.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        v = raw.get("versions")
                        if isinstance(v, dict):
                            self._versions = {str(k): list(val) for k, val in v.items() if isinstance(val, list)}
                        pr = raw.get("proposal_reviews")
                        if isinstance(pr, dict):
                            self._proposal_reviews = {str(k): dict(val) for k, val in pr.items() if isinstance(val, dict)}
                except Exception:  # noqa: BLE001
                    pass
            self._loaded_path = key
            self._loaded_mtime_ns = mtime

    def _save_locked(self) -> None:
        from agentlab_harness._io import atomic_write_text, file_mtime_ns

        fp = self._file_path()
        payload = json.dumps(
            {"versions": self._versions, "proposal_reviews": self._proposal_reviews},
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        atomic_write_text(fp, payload + "\n")
        self._loaded_mtime_ns = file_mtime_ns(fp)

    @staticmethod
    def _method_key(method_id: str) -> str:
        return str(method_id or "").strip().split("@", 1)[0]

    def get_active_policy(self, method_id: str) -> DecisionPolicyVersion | None:
        self._ensure_loaded()
        mkey = self._method_key(method_id)
        with self._lock:
            items = self._versions.get(mkey) or []
            for row in reversed(items):
                if row.get("active"):
                    return DecisionPolicyVersion.model_validate(row)
        return None

    def list_versions(self, method_id: str | None = None) -> list[dict[str, Any]]:
        self._ensure_loaded()
        with self._lock:
            if method_id:
                mkey = self._method_key(method_id)
                rows = list(self._versions.get(mkey) or [])
            else:
                rows = [r for grp in self._versions.values() for r in grp]
        rows.sort(key=lambda x: str(x.get("published_at") or ""), reverse=True)
        return copy.deepcopy(rows)

    def publish(
        self,
        *,
        method_id: str,
        policy_overrides: dict[str, Any],
        assumptions_override: dict[str, Any] | None = None,
        published_by: str = "operator",
        note: str = "",
        source_replay_id: str | None = None,
    ) -> DecisionPolicyVersion:
        self._ensure_loaded()
        clean_mid = str(method_id or "").strip()
        if not clean_mid:
            raise ValueError("必须指定 method_id 才能发布决策策略版本")
        mkey = self._method_key(clean_mid)
        with self._lock:
            history = self._versions.setdefault(mkey, [])
            for item in history:
                item["active"] = False
            next_num = len(history) + 1
            safe_base = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in mkey)[:28].strip("_") or "method"
            ver = DecisionPolicyVersion(
                policy_version=f"pol_{safe_base}_v{next_num}",
                method_id=clean_mid,
                policy_overrides=dict(policy_overrides or {}),
                assumptions_override=dict(assumptions_override or {}),
                published_by=published_by or "operator",
                published_at=utc_iso(),
                note=note or "",
                source_replay_id=source_replay_id,
                active=True,
            )
            history.append(ver.model_dump())
            self._save_locked()
            return ver

    def rollback(
        self,
        *,
        method_id: str,
        target_version: str,
        actor: str = "operator",
    ) -> DecisionPolicyVersion:
        self._ensure_loaded()
        mkey = self._method_key(method_id)
        with self._lock:
            history = self._versions.get(mkey) or []
            target = next((r for r in history if r.get("policy_version") == target_version), None)
            if target is None:
                raise KeyError(f"策略版本 `{target_version}` 不存在于方法 `{method_id}` 的历史记录中")
            for r in history:
                r["active"] = r.get("policy_version") == target_version
            target["rolled_back_by"] = actor
            target["rolled_back_at"] = utc_iso()
            self._save_locked()
            return DecisionPolicyVersion.model_validate(target)

    def review_proposal(
        self,
        proposal_id: str,
        *,
        status: Literal["accepted", "dismissed"],
        actor: str = "operator",
        note: str = "",
    ) -> dict[str, Any]:
        self._ensure_loaded()
        with self._lock:
            rec = {
                "proposal_id": proposal_id,
                "status": status,
                "reviewed_by": actor,
                "reviewed_at": utc_iso(),
                "note": note,
            }
            self._proposal_reviews[proposal_id] = rec
            self._save_locked()
            return copy.deepcopy(rec)

    def proposal_reviews(self) -> dict[str, dict[str, Any]]:
        self._ensure_loaded()
        with self._lock:
            return copy.deepcopy(self._proposal_reviews)
