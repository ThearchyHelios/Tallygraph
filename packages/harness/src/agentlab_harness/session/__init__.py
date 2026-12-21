"""7. `session` — 持久化会话状态机、跨轮证据台账、分叉续跑与一键固化（对标 OpenCode `session/`）。

会话状态使用原子 JSON 落盘于 `<data_dir>/harness/sessions/<session_id>.json`（不侵入既有 ORM `Base.metadata` 迁移契约），
同时每个完成的轮次自动在主库落下一条 SHA-256 封存的标准 `Run` + `RunEvent` + `Artifact` 链，
使任意会话天然打通平台证据面板、口径账本、双盲复算与离线 `bundle.html` 验真。
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import uuid
from typing import Any

from agentlab_harness.agent import (
    AGENT_PROFILES,
    SUBAGENT_PROFILES,
    execute_agent_loop,
    parse_subagent_mention,
    run_subagent_verification,
)
from agentlab_harness.bus import HarnessBus, harness_bus
from agentlab_harness.config import HarnessConfig, HarnessMode, load_config
from agentlab_harness.diagnostics import diagnose_response
from agentlab_harness.permission import PermissionBroker, permission_broker
from agentlab_harness.plugin import HookRegistry, ToolRegistry, emit_hooks
from agentlab_harness.snapshot import (
    build_cryptographic_proof,
    build_offline_html_bundle,
    persist_and_seal_harness_run,
    verify_run_integrity,
)
from agentlab_harness.tool import (
    HarnessToolContext,
    execute_and_record_query,
    invoke_harness_tool,
    solidify_session_to_workflow,
)


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class HarnessSessionManager:
    """管理所有 Harness 会话的创建、模式切换、轮次执行、分叉、证据下钻、固化与离线封存。"""

    def __init__(
        self,
        *,
        bus: HarnessBus | None = None,
        permissions: PermissionBroker | None = None,
        extra_tools: ToolRegistry | None = None,
        hooks: HookRegistry | None = None,
        storage_dir: Path | None = None,
    ) -> None:
        self.bus = bus or harness_bus
        self.permissions = permissions or permission_broker
        self.extra_tools = extra_tools
        self.hooks = hooks
        self._explicit_dir = Path(storage_dir).resolve() if storage_dir is not None else None
        self._cancel_events: dict[str, asyncio.Event] = {}

    def _sessions_dir(self) -> Path:
        if self._explicit_dir is not None:
            self._explicit_dir.mkdir(parents=True, exist_ok=True)
            return self._explicit_dir
        from agentlab_harness._io import default_data_dir

        d = default_data_dir() / "harness" / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def reap_stale_running_sessions(self) -> int:
        """服务启动时将上次异常中断遗留的 `status == "running"` 会话重置为 `idle`。"""
        reaped = 0
        for f in self._sessions_dir().glob("*.json"):
            try:
                raw = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("status") == "running" and raw.get("id"):
                    raw["status"] = "idle"
                    self._save(raw)
                    reaped += 1
            except Exception:  # noqa: BLE001
                continue
        return reaped

    def _path_of(self, session_id: str) -> Path:
        safe = "".join(ch for ch in session_id if ch.isalnum() or ch in ("_", "-"))
        if not safe:
            raise ValueError("无效的 session_id")
        return self._sessions_dir() / f"{safe}.json"

    def _save(self, record: dict[str, Any]) -> dict[str, Any]:
        from agentlab_harness._io import atomic_write_text

        record["updated_at"] = _utc_iso()
        atomic_write_text(
            self._path_of(record["id"]),
            json.dumps(record, ensure_ascii=False, indent=2) + "\n",
        )
        return record

    def get_session(self, session_id: str) -> dict[str, Any]:
        p = self._path_of(session_id)
        if not p.is_file():
            raise KeyError(f"Harness 会话 `{session_id}` 不存在")
        return json.loads(p.read_text(encoding="utf-8"))

    def list_sessions(self, *, limit: int = 50, owner: str | None = None) -> list[dict[str, Any]]:
        d = self._sessions_dir()
        items: list[dict[str, Any]] = []
        for f in d.glob("*.json"):
            try:
                raw = json.loads(f.read_text(encoding="utf-8"))
                if owner is not None and raw.get("owner") != owner:
                    continue
                items.append(
                    {
                        "id": raw["id"],
                        "title": raw.get("title") or "未命名会话",
                        "mode": raw.get("mode") or "governed",
                        "status": raw.get("status") or "idle",
                        "owner": raw.get("owner"),
                        "turns_count": len(raw.get("turns") or []),
                        "evidence_count": len(raw.get("evidence_catalog") or {}),
                        "latest_tier": raw.get("latest_tier"),
                        "latest_run_id": raw.get("latest_run_id"),
                        "parent_session_id": raw.get("parent_session_id"),
                        "solidified_workflows": raw.get("solidified_workflows") or [],
                        "created_at": raw.get("created_at"),
                        "updated_at": raw.get("updated_at"),
                    }
                )
            except Exception:  # noqa: BLE001
                continue
        items.sort(key=lambda x: str(x.get("updated_at") or ""), reverse=True)
        return items[:limit]

    def create_session(
        self,
        *,
        title: str | None = None,
        mode: HarnessMode | None = None,
        model: dict[str, Any] | None = None,
        permissions: dict[str, str] | None = None,
        workspace_dir: str | None = None,
        owner: str | None = None,
    ) -> dict[str, Any]:
        cfg, ws_root, cfg_path = load_config(workspace_dir)
        effective_mode: HarnessMode = mode if mode in ("explore", "governed", "architect") else cfg.default_mode
        cfg_dict = cfg.model_dump()
        if isinstance(model, dict):
            for k in (
                "provider",
                "kind",
                "model",
                "base_url",
                "api_key",
                "api_key_env",
                "headers",
                "temperature",
                "max_tokens",
            ):
                if k in model and model[k] is not None:
                    cfg_dict["model"][k] = model[k]
        if isinstance(permissions, dict):
            for k, v in permissions.items():
                if v in ("allow", "ask", "deny"):
                    cfg_dict["permissions"][k] = v

        sid = f"hs_{uuid.uuid4().hex[:16]}"
        now = _utc_iso()
        record: dict[str, Any] = {
            "id": sid,
            "title": title or "新 Harness 会话",
            "mode": effective_mode,
            "status": "idle",
            "owner": owner,
            "workspace_root": str(ws_root),
            "config_path": str(cfg_path) if cfg_path else None,
            "config": cfg_dict,
            "always_allowed": [],
            "evidence_catalog": {},
            "masked_columns": {},
            "turns": [],
            "subagent_reports": [],
            "solidified_workflows": [],
            "latest_run_id": None,
            "latest_tier": None,
            "latest_manifest_hash": None,
            "parent_session_id": None,
            "created_at": now,
            "updated_at": now,
        }
        self._save(record)
        self.bus.publish(
            "session.created",
            session_id=sid,
            data={"session_id": sid, "mode": effective_mode, "title": record["title"]},
        )
        return record

    def update_session(
        self,
        session_id: str,
        *,
        mode: HarnessMode | None = None,
        title: str | None = None,
        model: dict[str, Any] | None = None,
        permissions: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        rec = self.get_session(session_id)
        if mode in ("explore", "governed", "architect") and mode != rec.get("mode"):
            rec["mode"] = mode
            self.bus.publish("session.mode_changed", session_id=session_id, data={"mode": mode})
        if title:
            rec["title"] = title
        if isinstance(model, dict):
            rec.setdefault("config", {}).setdefault("model", {}).update(
                {k: v for k, v in model.items() if v is not None}
            )
        if isinstance(permissions, dict):
            for k, v in permissions.items():
                if v in ("allow", "ask", "deny"):
                    rec.setdefault("config", {}).setdefault("permissions", {})[k] = v
        return self._save(rec)

    def fork_session(self, session_id: str, *, title: str | None = None, owner: str | None = None) -> dict[str, Any]:
        """像 OpenCode `session fork` 一样分叉当前会话，完整继承已核实的证据台账 `Q/A/M` 与消息历史。"""
        src = self.get_session(session_id)
        fork_rec = copy.deepcopy(src)
        new_id = f"hs_{uuid.uuid4().hex[:16]}"
        now = _utc_iso()
        fork_rec["id"] = new_id
        fork_rec["parent_session_id"] = session_id
        if owner is not None:
            fork_rec["owner"] = owner
        fork_rec["title"] = title or f"{src.get('title') or '会话'} (分叉)"
        fork_rec["status"] = "idle"
        fork_rec["created_at"] = now
        fork_rec["updated_at"] = now
        self._save(fork_rec)
        self.bus.publish(
            "session.forked",
            session_id=new_id,
            data={"session_id": new_id, "parent_session_id": session_id},
        )
        return fork_rec

    def delete_session(self, session_id: str) -> dict[str, Any]:
        """删除持久化会话记录并通知活跃任务取消。"""
        p = self._path_of(session_id)
        if not p.is_file():
            raise KeyError(f"Harness 会话 `{session_id}` 不存在")
        ev = self._cancel_events.get(session_id)
        if ev is not None:
            ev.set()
        p.unlink(missing_ok=True)
        self.bus.publish("session.deleted", session_id=session_id, data={"session_id": session_id})
        return {"deleted": True, "session_id": session_id}

    def cancel_turn(self, session_id: str) -> dict[str, Any]:
        """协作式取消正在执行的 Harness 轮次（同时自动驳回挂起的交互式权限等待）。"""
        rec = self.get_session(session_id)
        ev = self._cancel_events.get(session_id)
        was_running = ev is not None and not ev.is_set()
        if ev is not None:
            ev.set()
        for pending in self.permissions.list_pending(session_id):
            pid = pending.get("id")
            if isinstance(pid, str) and pid:
                try:
                    self.permissions.reply(pid, "reject", note="turn_cancelled", session_id=session_id)
                except KeyError:
                    pass
        if rec.get("status") == "running":
            rec["status"] = "cancelled"
            self._save(rec)
        return {"session_id": session_id, "cancelled": was_running or rec.get("status") == "cancelled"}

    def compact_session(self, session_id: str, *, keep_recent: int = 4) -> dict[str, Any]:
        """压缩较早对话轮次为摘要，同时完整保留全部 `evidence_catalog` 快照编号与封存记录。"""
        rec = self.get_session(session_id)
        turns = list(rec.get("turns") or [])
        keep = max(1, int(keep_recent))
        if len(turns) <= keep:
            return {
                "session_id": session_id,
                "compacted": False,
                "compacted_turns": 0,
                "remaining_turns": len(turns),
                "evidence_count": len(rec.get("evidence_catalog") or {}),
            }

        older = turns[:-keep]
        recent = turns[-keep:]
        summary_lines = []
        if rec.get("compacted_summary"):
            summary_lines.append(str(rec["compacted_summary"]))
        for t in older:
            q_snip = str(t.get("prompt") or "").strip().replace("\n", " ")[:120]
            a_snip = str(t.get("answer") or "").strip().replace("\n", " ")[:220]
            tier = t.get("tier") or "-"
            summary_lines.append(f"- Q: {q_snip} | A[{tier}]: {a_snip}")

        rec["compacted_summary"] = "\n".join(summary_lines)[-8000:]
        rec["turns"] = recent
        rec["compacted_count"] = int(rec.get("compacted_count") or 0) + len(older)
        self._save(rec)
        self.bus.publish(
            "session.compacted",
            session_id=session_id,
            data={"compacted_turns": len(older), "remaining_turns": len(recent)},
        )
        return {
            "session_id": session_id,
            "compacted": True,
            "compacted_turns": len(older),
            "remaining_turns": len(recent),
            "evidence_count": len(rec.get("evidence_catalog") or {}),
        }

    def export_session(self, session_id: str) -> dict[str, Any]:
        """导出可迁移的会话归档（含完整会话状态与全部内容寻址证据快照）。"""
        from app.core.artifact_store import load as load_artifact

        rec = self.get_session(session_id)
        artifacts: dict[str, Any] = {}
        for entry in (rec.get("evidence_catalog") or {}).values():
            if not isinstance(entry, dict):
                continue
            for key in ("artifact", "schema_artifact"):
                art_id = entry.get(key)
                if isinstance(art_id, str) and art_id and art_id not in artifacts:
                    payload = load_artifact(art_id)
                    if payload is not None:
                        artifacts[art_id] = payload
        return {
            "format": "agentlab.harness.session.v1",
            "exported_at": _utc_iso(),
            "session": rec,
            "artifacts": artifacts,
        }

    async def import_session(self, archive: dict[str, Any], *, preserve_id: bool = False) -> dict[str, Any]:
        """导入由 `export_session` 生成的可迁移会话归档，还原全部内容寻址工件并落盘会话。"""
        from app.core.artifact_store import put_json

        if not isinstance(archive, dict) or not isinstance(archive.get("session"), dict):
            raise ValueError("无效的会话归档格式，缺少 `session` 字段")
        rec = copy.deepcopy(archive["session"])
        new_id = str(rec.get("id") or "") if preserve_id else f"hs_{uuid.uuid4().hex[:16]}"
        if not new_id:
            new_id = f"hs_{uuid.uuid4().hex[:16]}"
        rec["id"] = new_id
        rec["status"] = "idle"
        # 安全兜底：导入归档时剥离持久化的 always_allowed，避免绕过权限门禁
        rec["always_allowed"] = []
        if rec.get("latest_run_id"):
            from app.db.base import SessionLocal
            from app.db.models import Run

            async with SessionLocal() as db:
                if await db.get(Run, str(rec["latest_run_id"])) is None:
                    rec["latest_run_id"] = None
                    rec["latest_manifest_hash"] = None

        artifacts = archive.get("artifacts") if isinstance(archive.get("artifacts"), dict) else {}
        id_remap: dict[str, str] = {}
        for old_id, payload in artifacts.items():
            if isinstance(payload, dict):
                restored_id = await put_json(
                    payload,
                    kind="imported_snapshot",
                    run_id=str(rec.get("latest_run_id") or new_id),
                    node_id="agent1",
                    meta={"imported_from": old_id},
                )
                id_remap[old_id] = restored_id

        for entry in (rec.get("evidence_catalog") or {}).values():
            if not isinstance(entry, dict):
                continue
            for key in ("artifact", "schema_artifact"):
                old = entry.get(key)
                if isinstance(old, str) and old:
                    if old in id_remap:
                        entry[key] = id_remap[old]
                    else:
                        # 禁止归档伪造指向本机其他运行未授权 SHA-256 工件的引用
                        entry.pop(key, None)

        self._save(rec)
        self.bus.publish(
            "session.imported",
            session_id=new_id,
            data={"session_id": new_id, "restored_artifacts": len(id_remap)},
        )
        return rec

    async def run_grounded_query(
        self,
        session_id: str,
        *,
        datasource: str,
        sql: str,
        direct_metric_key: str | None = None,
    ) -> dict[str, Any]:
        """在会话内直接执行受管查数、入账 `Qn` 并返回快照与认知 LSP 诊断。"""
        rec = self.get_session(session_id)
        cfg = HarnessConfig.model_validate(rec.get("config") or {})
        ctx = HarnessToolContext(
            session_id=session_id,
            turn_id=f"query_{uuid.uuid4().hex[:8]}",
            run_id=str(rec.get("latest_run_id") or uuid.uuid4().hex),
            mode=rec.get("mode") or "governed",
            config=cfg,
            evidence_catalog=copy.deepcopy(rec.get("evidence_catalog") or {}),
            masked_columns=copy.deepcopy(rec.get("masked_columns") or {}),
            always_allowed=set(rec.get("always_allowed") or []),
            bus=self.bus,
            permissions=self.permissions,
            extra_tools=self.extra_tools,
            hooks=self.hooks,
        )
        alias, snap, diag = await execute_and_record_query(
            ctx,
            datasource_name=datasource,
            sql=sql,
            direct_metric_key=direct_metric_key,
        )
        rec["evidence_catalog"] = ctx.evidence_catalog
        rec["masked_columns"] = ctx.masked_columns
        rec["always_allowed"] = sorted(ctx.always_allowed)
        self._save(rec)
        return {
            "session_id": session_id,
            "alias": alias,
            "citation_hint": (
                f"[[v:{alias}.r0.{snap['columns'][0]}]]" if snap.get("columns") else f"[[table:{alias}]]"
            ),
            "snapshot": snap,
            "diagnostics": diag.to_dict(),
        }

    async def invoke_tool(
        self,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        interactive_permissions: bool = False,
    ) -> dict[str, Any]:
        """在指定会话上下文中直接执行单个内置或自定义插件工具。"""
        rec = self.get_session(session_id)
        cfg = HarnessConfig.model_validate(rec.get("config") or {})
        ctx = HarnessToolContext(
            session_id=session_id,
            turn_id=f"tool_{uuid.uuid4().hex[:8]}",
            run_id=str(rec.get("latest_run_id") or uuid.uuid4().hex),
            mode=rec.get("mode") or "governed",
            config=cfg,
            evidence_catalog=copy.deepcopy(rec.get("evidence_catalog") or {}),
            masked_columns=copy.deepcopy(rec.get("masked_columns") or {}),
            always_allowed=set(rec.get("always_allowed") or []),
            interactive_permissions=interactive_permissions,
            bus=self.bus,
            permissions=self.permissions,
            extra_tools=self.extra_tools,
            hooks=self.hooks,
        )
        res = await invoke_harness_tool(ctx, tool_name, arguments)
        rec["evidence_catalog"] = ctx.evidence_catalog
        rec["masked_columns"] = ctx.masked_columns
        rec["always_allowed"] = sorted(ctx.always_allowed)
        if ctx.solidified_workflows:
            rec.setdefault("solidified_workflows", []).extend(ctx.solidified_workflows)
        self._save(rec)
        return {"session_id": session_id, **res}

    async def run_turn(
        self,
        session_id: str,
        prompt: str,
        *,
        mode_override: HarnessMode | None = None,
        interactive_permissions: bool = False,
        started_by: str | None = None,
    ) -> dict[str, Any]:
        """执行一轮完整的 Harness 循环：支持主模式推理、显式 `@subagent` 核查、认知 LSP 自愈与 SHA-256 封存。"""
        rec = self.get_session(session_id)
        if mode_override in ("explore", "governed", "architect"):
            rec["mode"] = mode_override
        mode: str = rec.get("mode") or "governed"
        cfg = HarnessConfig.model_validate(rec.get("config") or {})

        turn_id = f"turn_{uuid.uuid4().hex[:12]}"
        run_id = uuid.uuid4().hex
        hook_before = await emit_hooks(
            "before_turn",
            {
                "session_id": session_id,
                "turn_id": turn_id,
                "run_id": run_id,
                "mode": mode,
                "prompt": prompt,
            },
            local_hooks=self.hooks,
        )
        prompt = str(hook_before.get("prompt") or prompt)
        if hook_before.get("mode") in ("explore", "governed", "architect"):
            mode = str(hook_before["mode"])

        if len(rec.get("turns") or []) == 0 and rec.get("title") in (None, "", "新 Harness 会话"):
            rec["title"] = prompt.strip().splitlines()[0][:48]
        rec["status"] = "running"
        self._save(rec)

        cancel_ev = asyncio.Event()
        self._cancel_events[session_id] = cancel_ev

        self.bus.publish(
            "turn.started",
            session_id=session_id,
            turn_id=turn_id,
            run_id=run_id,
            data={"prompt": prompt, "mode": mode},
        )

        ctx = HarnessToolContext(
            session_id=session_id,
            turn_id=turn_id,
            run_id=run_id,
            mode=mode,
            config=cfg,
            evidence_catalog=copy.deepcopy(rec.get("evidence_catalog") or {}),
            masked_columns=copy.deepcopy(rec.get("masked_columns") or {}),
            always_allowed=set(rec.get("always_allowed") or []),
            interactive_permissions=interactive_permissions,
            bus=self.bus,
            permissions=self.permissions,
            extra_tools=self.extra_tools,
            hooks=self.hooks,
            cancel_event=cancel_ev,
        )

        history_msgs: list[dict[str, str]] = []
        if rec.get("compacted_summary"):
            history_msgs.append(
                {
                    "role": "system",
                    "content": "【已压缩的历史对话摘要】\n" + str(rec["compacted_summary"]),
                }
            )
        for t in rec.get("turns") or []:
            if t.get("prompt"):
                history_msgs.append({"role": "user", "content": str(t["prompt"])})
            if t.get("answer"):
                history_msgs.append({"role": "assistant", "content": str(t["answer"])})

        before_at_keys = {
            k for k, v in (rec.get("evidence_catalog") or {}).items()
            if isinstance(v, dict) and v.get("kind") == "attribution_tree"
        }

        try:
            sub_name, sub_task = parse_subagent_mention(prompt)
            if sub_name:
                last_q = next(
                    (str(t.get("prompt")) for t in reversed(rec.get("turns") or []) if t.get("prompt")),
                    prompt,
                )
                sub_res = await run_subagent_verification(
                    subagent_name=sub_name,
                    question=sub_task or last_q,
                    primary_ctx=ctx,
                )
                rec.setdefault("subagent_reports", []).append(sub_res)
                sub_md = str(sub_res.get("markdown") or "")
                sub_rep = diagnose_response(
                    raw_text=sub_md,
                    evidence_catalog=ctx.evidence_catalog,
                    mode="explore",
                    masked_columns=ctx.masked_columns,
                )
                sub_tier = str(sub_res.get("tier") or sub_rep.tier or "formal")
                sub_diags = [d.to_dict() for d in sub_rep.diagnostics]
                seal_info = await persist_and_seal_harness_run(
                    run_id=run_id,
                    session_id=session_id,
                    turn_id=turn_id,
                    title=rec["title"],
                    mode=mode,
                    question=prompt,
                    raw_answer=sub_md,
                    compiled_markdown=sub_rep.markdown,
                    report_doc=sub_rep.doc,
                    tier=sub_tier,  # type: ignore[arg-type]
                    evidence_catalog=ctx.evidence_catalog,
                    diagnostics=sub_diags,
                    caliber_matches=sub_rep.caliber_matches,
                    usage=sub_res.get("usage") or {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
                    repairs_attempted=0,
                    started_by=started_by,
                )
                await emit_hooks(
                    "on_seal",
                    {"session_id": session_id, "turn_id": turn_id, "run_id": run_id, "seal": seal_info},
                    local_hooks=self.hooks,
                )
                self.bus.publish(
                    "session.sealed",
                    session_id=session_id,
                    turn_id=turn_id,
                    run_id=run_id,
                    data=seal_info,
                )
                turn_record = {
                    "id": turn_id,
                    "run_id": run_id,
                    "kind": "subagent",
                    "subagent": sub_name,
                    "mode": mode,
                    "prompt": prompt,
                    "answer": sub_rep.markdown,
                    "tier": sub_tier,
                    "reconciliation": sub_res.get("reconciliation"),
                    "attribution_tree": sub_res.get("tree"),
                    "diagnostics": sub_diags,
                    "seal": seal_info,
                    "created_at": _utc_iso(),
                }
                rec["turns"].append(turn_record)
                rec["status"] = "idle"
                rec["always_allowed"] = sorted(ctx.always_allowed)
                rec["evidence_catalog"] = ctx.evidence_catalog
                rec["masked_columns"] = ctx.masked_columns
                rec["latest_run_id"] = run_id
                rec["latest_tier"] = sub_tier
                rec["latest_manifest_hash"] = seal_info["manifest_hash"]
                self._save(rec)
                await emit_hooks(
                    "after_turn",
                    {"session_id": session_id, "turn": turn_record},
                    local_hooks=self.hooks,
                )
                self.bus.publish(
                    "turn.completed",
                    session_id=session_id,
                    turn_id=turn_id,
                    run_id=run_id,
                    data={"turn": turn_record},
                )
                return turn_record

            profile = AGENT_PROFILES.get(mode, AGENT_PROFILES["governed"])
            exec_out = await execute_agent_loop(
                profile=profile,
                user_prompt=prompt,
                history_messages=history_msgs,
                ctx=ctx,
            )
            rep = exec_out["report"]
            diags_list = [d.to_dict() for d in rep.diagnostics]

            seal_info = await persist_and_seal_harness_run(
                run_id=run_id,
                session_id=session_id,
                turn_id=turn_id,
                title=rec["title"],
                mode=mode,
                question=prompt,
                raw_answer=exec_out["raw_answer"],
                compiled_markdown=rep.markdown,
                report_doc=rep.doc,
                tier=rep.tier,
                evidence_catalog=ctx.evidence_catalog,
                diagnostics=diags_list,
                caliber_matches=rep.caliber_matches,
                usage=exec_out["usage"],
                repairs_attempted=exec_out["repairs_attempted"],
                started_by=started_by,
            )

            await emit_hooks(
                "on_seal",
                {"session_id": session_id, "turn_id": turn_id, "run_id": run_id, "seal": seal_info},
                local_hooks=self.hooks,
            )
            self.bus.publish(
                "session.sealed",
                session_id=session_id,
                turn_id=turn_id,
                run_id=run_id,
                data=seal_info,
            )

            new_at_tree = None
            for k, v in ctx.evidence_catalog.items():
                if k not in before_at_keys and isinstance(v, dict) and v.get("kind") == "attribution_tree":
                    from app.core.artifact_store import load as load_art

                    loaded_tree = load_art(str(v.get("artifact") or ""))
                    if isinstance(loaded_tree, dict):
                        new_at_tree = {**loaded_tree, "artifact": v.get("artifact")}

            turn_record = {
                "id": turn_id,
                "run_id": run_id,
                "kind": "primary",
                "mode": mode,
                "prompt": prompt,
                "raw_source": rep.raw_source,
                "answer": rep.markdown,
                "tier": rep.tier,
                "stats": rep.stats,
                "diagnostics": diags_list,
                "caliber_matches": rep.caliber_matches,
                "attribution_tree": new_at_tree,
                "tool_trace": exec_out["tool_trace"],
                "repairs_attempted": exec_out["repairs_attempted"],
                "usage": exec_out["usage"],
                "seal": seal_info,
                "created_at": _utc_iso(),
            }

            rec["turns"].append(turn_record)
            rec["evidence_catalog"] = ctx.evidence_catalog
            rec["masked_columns"] = ctx.masked_columns
            rec["always_allowed"] = sorted(ctx.always_allowed)
            if ctx.solidified_workflows:
                rec.setdefault("solidified_workflows", []).extend(ctx.solidified_workflows)
            rec["latest_run_id"] = run_id
            rec["latest_tier"] = rep.tier
            rec["latest_manifest_hash"] = seal_info["manifest_hash"]
            rec["status"] = "idle"
            self._save(rec)

            await emit_hooks(
                "after_turn",
                {"session_id": session_id, "turn_id": turn_id, "run_id": run_id, "turn": turn_record},
                local_hooks=self.hooks,
            )
            self.bus.publish(
                "turn.completed",
                session_id=session_id,
                turn_id=turn_id,
                run_id=run_id,
                data={"turn": turn_record},
            )
            return turn_record
        except asyncio.CancelledError:
            rec["status"] = "cancelled"
            self._save(rec)
            self.bus.publish(
                "turn.cancelled",
                session_id=session_id,
                turn_id=turn_id,
                run_id=run_id,
                data={"session_id": session_id, "turn_id": turn_id},
            )
            raise
        except Exception as exc:
            rec["status"] = "error"
            self._save(rec)
            self.bus.publish(
                "turn.failed",
                session_id=session_id,
                turn_id=turn_id,
                run_id=run_id,
                data={"error": str(exc)},
            )
            raise
        finally:
            if self._cancel_events.get(session_id) is cancel_ev:
                self._cancel_events.pop(session_id, None)

    async def run_attribution(
        self,
        session_id: str,
        *,
        metric_key: str,
        target_period: str | None = None,
        base_period: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        time_grain: str | None = None,
        max_object_hops: int | None = None,
        force_drill: bool = False,
        mode_override: HarnessMode | None = None,
        started_by: str | None = None,
    ) -> dict[str, Any]:
        """在指定会话中直接运行确定性四步漏斗归因、生成受管引用报告并完成 SHA-256 封存。"""
        from agentlab_harness.agent import _render_governed_attribution_draft
        from agentlab_harness.attribution import run_autonomous_attribution
        from agentlab_harness.diagnostics import diagnose_response

        rec = self.get_session(session_id)
        if mode_override in ("explore", "governed", "architect"):
            rec["mode"] = mode_override
        mode: str = rec.get("mode") or "governed"
        cfg = HarnessConfig.model_validate(rec.get("config") or {})

        turn_id = f"turn_{uuid.uuid4().hex[:12]}"
        run_id = uuid.uuid4().hex
        prompt = f"@investigator 对指标 `{metric_key}` 执行四步漏斗异动归因" + (
            f"（目标期 {target_period}）" if target_period else ""
        )
        if len(rec.get("turns") or []) == 0 and rec.get("title") in (None, "", "新 Harness 会话"):
            rec["title"] = f"异动归因 · {metric_key}"
        rec["status"] = "running"
        self._save(rec)

        self.bus.publish(
            "turn.started",
            session_id=session_id,
            turn_id=turn_id,
            run_id=run_id,
            data={"prompt": prompt, "mode": mode},
        )

        ctx = HarnessToolContext(
            session_id=session_id,
            turn_id=turn_id,
            run_id=run_id,
            mode=mode,
            config=cfg,
            evidence_catalog=copy.deepcopy(rec.get("evidence_catalog") or {}),
            masked_columns=copy.deepcopy(rec.get("masked_columns") or {}),
            always_allowed=set(rec.get("always_allowed") or []),
            interactive_permissions=False,
            bus=self.bus,
            permissions=self.permissions,
            extra_tools=self.extra_tools,
            hooks=self.hooks,
        )

        try:
            tree = await run_autonomous_attribution(
                ctx,
                metric_key=metric_key,
                target_period=target_period,
                base_period=base_period,
                date_from=date_from,
                date_to=date_to,
                time_grain=time_grain,
                max_object_hops=max_object_hops,
                force_drill=force_drill,
            )
            raw_draft = _render_governed_attribution_draft(tree, ctx)
            rep = diagnose_response(
                raw_text=raw_draft,
                evidence_catalog=ctx.evidence_catalog,
                mode=mode,
                sql_reports=ctx.sql_reports,
                masked_columns=ctx.masked_columns,
                run_id=run_id,
                cfg=cfg.diagnostics,
            )
            diags_list = [d.to_dict() for d in rep.diagnostics]
            seal_info = await persist_and_seal_harness_run(
                run_id=run_id,
                session_id=session_id,
                turn_id=turn_id,
                title=rec["title"],
                mode=mode,
                question=prompt,
                raw_answer=raw_draft,
                compiled_markdown=rep.markdown,
                report_doc=rep.doc,
                tier=rep.tier,
                evidence_catalog=ctx.evidence_catalog,
                diagnostics=diags_list,
                caliber_matches=rep.caliber_matches,
                usage={"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0, "model": "deterministic/attribution-funnel"},
                started_by=started_by,
            )
            turn_record = {
                "id": turn_id,
                "run_id": run_id,
                "kind": "attribution",
                "subagent": "investigator",
                "mode": mode,
                "prompt": prompt,
                "raw_source": rep.raw_source,
                "answer": rep.markdown,
                "tier": rep.tier,
                "stats": rep.stats,
                "diagnostics": diags_list,
                "caliber_matches": rep.caliber_matches,
                "attribution_tree": tree,
                "seal": seal_info,
                "created_at": _utc_iso(),
            }
            rec["turns"].append(turn_record)
            rec["evidence_catalog"] = ctx.evidence_catalog
            rec["masked_columns"] = ctx.masked_columns
            rec["always_allowed"] = sorted(ctx.always_allowed)
            rec["latest_run_id"] = run_id
            rec["latest_tier"] = rep.tier
            rec["latest_manifest_hash"] = seal_info["manifest_hash"]
            rec["status"] = "idle"
            self._save(rec)

            self.bus.publish(
                "turn.completed",
                session_id=session_id,
                turn_id=turn_id,
                run_id=run_id,
                data={"turn": turn_record},
            )
            return turn_record
        except Exception as exc:
            rec["status"] = "error"
            self._save(rec)
            self.bus.publish(
                "turn.failed",
                session_id=session_id,
                turn_id=turn_id,
                run_id=run_id,
                data={"error": str(exc)},
            )
            raise

    def inspect_evidence(self, session_id: str, alias: str | None = None) -> dict[str, Any]:
        """下钻查看会话证据台账或单个编号（如 `Q1`、`A1`、`M1`）的完整内容寻址快照（含原始行与 SQL）。"""
        from app.core.artifact_store import load as load_artifact

        rec = self.get_session(session_id)
        catalog = rec.get("evidence_catalog") or {}
        if alias is None:
            return {
                "session_id": session_id,
                "count": len(catalog),
                "entries": catalog,
            }
        entry = catalog.get(alias) or catalog.get(alias.upper())
        if entry is None:
            raise KeyError(f"证据编号 `{alias}` 在会话 `{session_id}` 中不存在")
        art_id = entry.get("artifact")
        snapshot = load_artifact(art_id) if art_id else None
        return {
            "session_id": session_id,
            "alias": entry.get("alias") or alias,
            "entry": entry,
            "snapshot": snapshot,
            "sha256_verified": bool(art_id and snapshot is not None),
        }

    async def trigger_subagent(
        self,
        session_id: str,
        subagent_name: str,
        *,
        task: str | None = None,
    ) -> dict[str, Any]:
        clean = subagent_name.lstrip("@").strip().lower()
        if clean not in SUBAGENT_PROFILES:
            raise ValueError(f"不支持的子 Agent `{subagent_name}`")
        prompt = f"@{clean} {task}".strip() if task else f"@{clean}"
        return await self.run_turn(session_id, prompt)

    async def solidify(
        self,
        session_id: str,
        *,
        name: str | None = None,
        description: str = "",
        report_template: str | None = None,
    ) -> dict[str, Any]:
        rec = self.get_session(session_id)
        wf_name = name or f"{rec.get('title') or 'Harness 固化流程'}"
        res = await solidify_session_to_workflow(
            session_id=session_id,
            evidence_catalog=rec.get("evidence_catalog") or {},
            name=wf_name,
            description=description,
            report_template=report_template,
        )
        rec.setdefault("solidified_workflows", []).append(res)
        self._save(rec)
        await emit_hooks("on_solidify", {"session_id": session_id, "workflow": res}, local_hooks=self.hooks)
        self.bus.publish("session.solidified", session_id=session_id, data=res)
        return res

    async def verify_session(self, session_id: str) -> dict[str, Any]:
        rec = self.get_session(session_id)
        run_id = rec.get("latest_run_id")
        if not run_id:
            return {"session_id": session_id, "sealed": False, "ok": None, "message": "该会话尚未产出已封存轮次"}
        res = await verify_run_integrity(run_id)
        return {"session_id": session_id, "sealed": True, **res}

    async def export_bundle_html(self, session_id: str) -> str:
        rec = self.get_session(session_id)
        run_id = rec.get("latest_run_id")
        if not run_id:
            raise ValueError("该会话尚未产出可导出的已封存运行")
        return await build_offline_html_bundle(run_id)

    async def export_proof_json(self, session_id: str) -> dict[str, Any]:
        rec = self.get_session(session_id)
        run_id = rec.get("latest_run_id")
        if not run_id:
            raise ValueError("该会话尚未产出可导出的已封存运行")
        return await build_cryptographic_proof(run_id)


#: 全局单例会话管理器
session_manager = HarnessSessionManager()

#: 嵌入式多实例 ContextVar（由 `Harness.asgi_app()` / `mount_harness()` 中间件设置）
_ACTIVE_SESSION_MANAGER: ContextVar[HarnessSessionManager | None] = ContextVar(
    "agentlab_active_harness_session_manager",
    default=None,
)


def get_active_session_manager() -> HarnessSessionManager:
    """返回当前请求上下文绑定的 `HarnessSessionManager`（默认回落至全局单例）。"""
    return _ACTIVE_SESSION_MANAGER.get() or session_manager
