"""9b. `server.openai_compat` — OpenAI Chat Completions 兼容协议网关 (`/api/v1/*`)。

使任意支持 OpenAI SDK / LangChain / LlamaIndex / Vercel AI SDK / Cursor / Dify 的外部项目，
只需将 `base_url` 指向 `<host>/api/v1`、将 `api_key` 设为 AgentLab Access Key（`agl_...`），
即可零改动接入 AgentLab Full Harness 的受管取数、认知 LSP 自愈与 SHA-256 封存能力：
- `GET  /api/v1/models`           : 列出可用的 Harness 虚拟模型（`agentlab-harness-governed` 等）；
- `POST /api/v1/chat/completions` : 支持同步 JSON 响应与标准 SSE `stream=true`（`chat.completion.chunk` + `[DONE]`），
  响应体附加 `x_agentlab` 证据封存元数据，响应头附加 `X-Harness-Session-Id` / `X-Harness-Run-Id` / `X-Harness-Tier`。
"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any, AsyncIterator
import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from agentlab_harness.session import get_active_session_manager

openai_router = APIRouter(prefix="/api/v1", tags=["openai-compat"])

_HARNESS_MODELS: tuple[dict[str, Any], ...] = (
    {
        "id": "agentlab-harness-governed",
        "object": "model",
        "created": 1735689600,
        "owned_by": "agentlab-harness",
        "mode": "governed",
        "description": "受管出具模式：零裸数字门禁、认知 LSP 自动重修与 SHA-256 内容寻址封存",
    },
    {
        "id": "agentlab-harness-explore",
        "object": "model",
        "created": 1735689600,
        "owned_by": "agentlab-harness",
        "mode": "explore",
        "description": "敏捷探索模式：快速查数、自动回指绑定与非阻塞诊断提示",
    },
    {
        "id": "agentlab-harness-architect",
        "object": "model",
        "created": 1735689600,
        "owned_by": "agentlab-harness",
        "mode": "architect",
        "description": "编排与语义架构师模式：数据目录治理、口径等价证明与 DAG 工作流固化",
    },
    {
        "id": "agentlab-harness-investigator",
        "object": "model",
        "created": 1735689600,
        "owned_by": "agentlab-harness",
        "mode": "governed",
        "subagent": "investigator",
        "description": "自主异动归因调查员：L0-L3 四步确定性漏斗归因与对照组噪声事件剪除",
    },
    {
        "id": "agentlab-harness-decision",
        "object": "model",
        "created": 1735689600,
        "owned_by": "agentlab-harness",
        "mode": "decision",
        "description": "企业决策智能（DI）内核：7 阶段 Gate 状态机、确定性求解、有界模拟、不可行最小修复与 SHA-256 封存",
    },
)

_MODEL_MAP = {m["id"]: m for m in _HARNESS_MODELS}


class ChatCompletionMessage(BaseModel):
    role: str
    content: Any = ""


class ChatCompletionBody(BaseModel):
    model: str = "agentlab-harness-governed"
    messages: list[ChatCompletionMessage] = Field(min_length=1)
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    user: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    session_id: str | None = None
    mode: str | None = None
    interactive_permissions: bool = False


def _flatten_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in (None, "text", "input_text"):
                parts.append(str(item.get("text") or ""))
        return "\n".join(p for p in parts if p)
    return str(content or "")


def _extract_prompt_and_system(messages: list[ChatCompletionMessage]) -> tuple[str, list[str]]:
    sys_notes: list[str] = []
    user_parts: list[str] = []
    for m in messages:
        txt = _flatten_content(m.content).strip()
        if not txt:
            continue
        if m.role in ("system", "developer"):
            sys_notes.append(txt)
        elif m.role == "user":
            user_parts.append(txt)
    if not user_parts:
        # 若所有消息都是非 user，取最后一条有内容的消息
        last = next((_flatten_content(m.content).strip() for m in reversed(messages) if _flatten_content(m.content).strip()), "")
        return last, sys_notes
    return user_parts[-1], sys_notes


def _resolve_model_behavior(model_name: str, explicit_mode: str | None) -> tuple[str, str | None]:
    meta = _MODEL_MAP.get(model_name)
    if meta is not None:
        eff_mode = explicit_mode if explicit_mode in ("explore", "governed", "architect", "decision") else str(meta["mode"])
        return eff_mode, meta.get("subagent")
    lowered = (model_name or "").lower()
    if explicit_mode in ("explore", "governed", "architect", "decision"):
        return explicit_mode, None
    if "decision" in lowered:
        return "decision", None
    if "explore" in lowered:
        return "explore", None
    if "architect" in lowered:
        return "architect", None
    if "investigator" in lowered:
        return "governed", "investigator"
    return "governed", None


def _build_x_agentlab(sm: Any, session_id: str, turn: dict[str, Any]) -> dict[str, Any]:
    seal = turn.get("seal") if isinstance(turn.get("seal"), dict) else {}
    try:
        rec = sm.get_session(session_id)
        evidence_aliases = sorted((rec.get("evidence_catalog") or {}).keys())
    except KeyError:
        evidence_aliases = []
    return {
        "session_id": session_id,
        "turn_id": turn.get("id"),
        "run_id": turn.get("run_id"),
        "mode": turn.get("mode"),
        "tier": turn.get("tier"),
        "manifest_hash": seal.get("manifest_hash"),
        "diagnostics_count": len(turn.get("diagnostics") or []),
        "evidence_aliases": evidence_aliases,
        "verify_url": f"/api/harness/sessions/{session_id}/verify",
        "proof_url": f"/api/harness/sessions/{session_id}/proof.json",
        "bundle_url": f"/api/harness/sessions/{session_id}/bundle.html",
    }


@openai_router.get("/models")
async def openai_list_models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [
            {
                "id": m["id"],
                "object": m["object"],
                "created": m["created"],
                "owned_by": m["owned_by"],
            }
            for m in _HARNESS_MODELS
        ],
    }


@openai_router.post("/chat/completions")
async def openai_chat_completions(request: Request, body: ChatCompletionBody) -> Response:
    from app.api import deps

    sm = get_active_session_manager()
    prompt, sys_notes = _extract_prompt_and_system(body.messages)
    if not prompt:
        raise HTTPException(status_code=400, detail="messages 中缺少有效的用户输入内容")

    mode, forced_subagent = _resolve_model_behavior(body.model, body.mode)
    if forced_subagent and not prompt.lstrip().startswith("@"):
        prompt = f"@{forced_subagent} {prompt}"

    requested_sid = (
        body.session_id
        or str((body.metadata or {}).get("session_id") or "").strip()
        or str(request.headers.get("x-harness-session-id") or "").strip()
        or None
    )
    principal = deps.current_principal()
    actor = principal.username or body.user or "openai_compat"
    is_restr = bool(deps.restricted())
    # 受限访问密钥经 OpenAI 兼容网关发起执行/决策时必须显式拥有 harness.run 权限
    if principal.via == "key" and "harness.run" not in (principal.scopes or ()):
        raise HTTPException(status_code=403, detail="访问密钥调用 /api/v1/chat/completions 执行受管对话或决策需具备 harness.run 权限")
    if requested_sid:
        try:
            existing_s = sm.get_session(requested_sid)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if is_restr and existing_s.get("owner") != (principal.username or getattr(principal, "user_id", None)):
            raise HTTPException(status_code=403, detail="没有权限访问其他账号或密钥的 Harness 会话")
    cmpl_id = f"chatcmpl-{uuid.uuid4().hex[:20]}"
    created_ts = int(time.time())

    # 虚拟模型 agentlab-harness-decision：直接走企业决策 7 阶段确定性治理引擎（不创建多余聊天会话）
    if body.model == "agentlab-harness-decision" or "decision" in (body.model or "").lower():
        from agentlab_harness.decision import (
            DecisionRequest,
            get_active_decision_engine,
            render_decision_markdown,
        )

        dec_payload: dict[str, Any] = {}
        if isinstance(body.metadata.get("decision_request"), dict):
            dec_payload.update(body.metadata["decision_request"])
        else:
            if prompt.lstrip().startswith("{"):
                try:
                    parsed_prompt = json.loads(prompt)
                    if isinstance(parsed_prompt, dict):
                        dec_payload.update(parsed_prompt)
                except ValueError:
                    pass
            for k in (
                "request_id",
                "decision_domain",
                "method_id",
                "autonomy_level",
                "objectives",
                "hard_constraints",
                "context_refs",
                "facts",
                "fact_timestamps",
                "policy_overrides",
                "assumptions_override",
                "simulation_config",
                "as_of_timestamp",
                "ttl_seconds",
                "shadow",
            ):
                if k in body.metadata and k not in dec_payload:
                    dec_payload[k] = body.metadata[k]
        dec_payload.setdefault("trigger_event", prompt)
        dec_payload.setdefault("actor", actor)
        if requested_sid:
            dec_payload.setdefault("session_id", requested_sid)

        dec_out = await get_active_decision_engine().evaluate(
            DecisionRequest.model_validate(dec_payload),
            persist=True,
            seal=True,
            owner=actor,
        )
        answer_md = render_decision_markdown(dec_out)
        x_dec_meta = {
            "mode": "decision",
            "decision_id": dec_out.decision_id,
            "status": dec_out.status,
            "autonomy_level": dec_out.autonomy_level,
            "recommended_option_id": dec_out.recommended_option_id,
            "run_id": dec_out.run_id,
            "manifest_hash": dec_out.manifest_hash,
            "decision": dec_out.model_dump(),
        }
        headers = {
            "X-Harness-Decision-Id": dec_out.decision_id,
            "X-Harness-Decision-Status": dec_out.status,
            "X-Harness-Run-Id": str(dec_out.run_id or ""),
        }
        if dec_out.manifest_hash:
            headers["X-Harness-Manifest-Hash"] = str(dec_out.manifest_hash)

        if not body.stream:
            return JSONResponse(
                {
                    "id": cmpl_id,
                    "object": "chat.completion",
                    "created": created_ts,
                    "model": body.model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": answer_md},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                    "x_agentlab": x_dec_meta,
                },
                headers=headers,
            )

        async def _decision_openai_sse() -> AsyncIterator[str]:
            first = {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": body.model,
                "choices": [{"index": 0, "delta": {"role": "assistant", "content": answer_md}, "finish_reason": None}],
            }
            yield f"data: {json.dumps(first, ensure_ascii=False)}\n\n"
            final = {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": body.model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "x_agentlab": x_dec_meta,
            }
            yield f"data: {json.dumps(final, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            _decision_openai_sse(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", **headers},
        )

    if requested_sid:
        try:
            sm.get_session(requested_sid)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        sid = requested_sid
    else:
        model_opts: dict[str, Any] = {}
        if body.temperature is not None:
            model_opts["temperature"] = body.temperature
        if body.max_tokens is not None:
            model_opts["max_tokens"] = body.max_tokens
        rec = sm.create_session(
            title=prompt.splitlines()[0][:48] or "OpenAI API 会话",
            mode=mode,  # type: ignore[arg-type]
            model=model_opts or None,
            owner=principal.username or getattr(principal, "user_id", None) or actor,
        )
        if sys_notes:
            rec.setdefault("config", {}).setdefault("instructions", []).extend(sys_notes)
            sm._save(rec)
        sid = rec["id"]

    if not body.stream:
        turn = await sm.run_turn(
            sid,
            prompt,
            mode_override=mode,  # type: ignore[arg-type]
            interactive_permissions=body.interactive_permissions,
            started_by=actor,
        )
        usage = turn.get("usage") if isinstance(turn.get("usage"), dict) else {}
        inp_tok = int(usage.get("input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        x_meta = _build_x_agentlab(sm, sid, turn)
        payload = {
            "id": cmpl_id,
            "object": "chat.completion",
            "created": created_ts,
            "model": body.model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": str(turn.get("answer") or ""),
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": inp_tok,
                "completion_tokens": out_tok,
                "total_tokens": inp_tok + out_tok,
            },
            "x_agentlab": x_meta,
        }
        headers = {
            "X-Harness-Session-Id": sid,
            "X-Harness-Run-Id": str(turn.get("run_id") or ""),
            "X-Harness-Tier": str(turn.get("tier") or ""),
        }
        if x_meta.get("manifest_hash"):
            headers["X-Harness-Manifest-Hash"] = str(x_meta["manifest_hash"])
        return JSONResponse(payload, headers=headers)

    # OpenAI 标准 SSE 流式输出 (`chat.completion.chunk` + `[DONE]`)
    last_hist = sm.bus.history(sid)
    start_seq = last_hist[-1].seq if last_hist else 0

    async def _sse_chunks() -> AsyncIterator[str]:
        cursor = start_seq
        emitted_delta = False

        def _chunk_line(delta: dict[str, Any], finish_reason: str | None = None, extra: dict[str, Any] | None = None) -> str:
            obj: dict[str, Any] = {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": body.model,
                "choices": [
                    {
                        "index": 0,
                        "delta": delta,
                        "finish_reason": finish_reason,
                    }
                ],
            }
            if extra:
                obj.update(extra)
            return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"

        yield _chunk_line({"role": "assistant", "content": ""})
        task = asyncio.create_task(
            sm.run_turn(
                sid,
                prompt,
                mode_override=mode,  # type: ignore[arg-type]
                interactive_permissions=body.interactive_permissions,
                started_by=actor,
            )
        )
        final_turn: dict[str, Any] | None = None
        try:
            with sm.bus.open_subscription(sid, after_seq=cursor, replay=True) as (backlog, queue):
                for item in backlog:
                    if item.seq > cursor:
                        cursor = item.seq
                        if item.type == "turn.delta" and item.data.get("delta"):
                            emitted_delta = True
                            yield _chunk_line({"content": str(item.data["delta"])})
                while True:
                    if task.done():
                        for ev in sm.bus.history(sid, after_seq=cursor):
                            cursor = max(cursor, ev.seq)
                            if ev.type == "turn.delta" and ev.data.get("delta"):
                                emitted_delta = True
                                yield _chunk_line({"content": str(ev.data["delta"])})
                        if not task.cancelled():
                            if exc := task.exception():
                                yield _chunk_line({"content": f"\n[Error] {exc}"}, finish_reason="stop")
                            else:
                                final_turn = task.result()
                        break
                    try:
                        ev = await asyncio.wait_for(queue.get(), timeout=0.15)
                        if ev.seq <= cursor:
                            continue
                        cursor = ev.seq
                        if ev.type == "turn.delta" and ev.data.get("delta"):
                            emitted_delta = True
                            yield _chunk_line({"content": str(ev.data["delta"])})
                        elif ev.type in ("turn.completed", "turn.failed", "turn.cancelled"):
                            try:
                                final_turn = await task
                            except BaseException as exc:  # noqa: BLE001
                                yield _chunk_line({"content": f"\n[Error] {exc}"}, finish_reason="stop")
                            break
                    except asyncio.TimeoutError:
                        continue

            if final_turn is not None:
                answer = str(final_turn.get("answer") or "")
                # 若编译后文本未通过 turn.delta 发送或与最终引用替换后文本存在更新，补发完整正文
                if answer and not emitted_delta:
                    yield _chunk_line({"content": answer})
                usage = final_turn.get("usage") if isinstance(final_turn.get("usage"), dict) else {}
                inp_tok = int(usage.get("input_tokens") or 0)
                out_tok = int(usage.get("output_tokens") or 0)
                yield _chunk_line(
                    {},
                    finish_reason="stop",
                    extra={
                        "usage": {
                            "prompt_tokens": inp_tok,
                            "completion_tokens": out_tok,
                            "total_tokens": inp_tok + out_tok,
                        },
                        "x_agentlab": _build_x_agentlab(sm, sid, final_turn),
                    },
                )
            yield "data: [DONE]\n\n"
        except (asyncio.CancelledError, GeneratorExit):
            # 断连不强杀后台已启动的受管轮次，让其正常完成并封存
            from agentlab_harness.server import _track_detached_task

            _track_detached_task(task)
            return

    return StreamingResponse(
        _sse_chunks(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Harness-Session-Id": sid,
        },
    )
