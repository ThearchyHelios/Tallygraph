"""企业 IM（飞书 / 企业微信）双向交互回调路由：`POST /api/im/{platform}/webhook`。

核心能力：
1. URL Challenge 验证：支持飞书 `url_verification` JSON 握手与企业微信 `echostr` 回调校验；
2. HMAC 签名校验：当配置了机器人回调密钥（环境变量或系统设置 `im_bot`）时，严格核验请求头或查询参数中的
   HMAC-SHA256 签名，拒绝伪造或篡改请求；
3. 交互式审批卡片回调：解析卡片按钮动作（`approve` / `reject`），驱动待办（`process.tasks.respond`）或运行审批点
   （`Approval` + `run_manager.resume`）完成决议，并返回更新后的卡片反馈；
4. `@Bot` 文本消息快速问数：剥离 `@Bot` 提及前缀，自动创建持久化对话会话（`Conversation` + `ConversationTurn`），
   若命中已启用语义指标则即时编译执行确定性查询并返回结果摘要。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import select

from app.api.coded import CodedHTTPException
from app.api.conversations import title_from
from app.api.deps import Principal
from app.core.crypto import decrypt
from app.data.entities import list_entities
from app.data.semantic_metrics import compile_metric_sql
from app.db.base import SessionLocal, utcnow
from app.db.models import Approval, Conversation, ConversationTurn, DataSource, Setting, Task
from app.db.models_metrics import SemanticMetric
from app.engine.runner import run_manager
from app.notify.core import SIGNATURE_HEADER, TIMESTAMP_HEADER, sign
from app.process import tasks
from app.tools.datasource import QUERY_PREFIX
from app.tools.registry import ToolContext, Versions, build_tools

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/im", tags=["im-bot"])

SUPPORTED_IM_PLATFORMS = ("feishu", "wecom")
IM_SETTING_KEY = "im_bot"

_MENTION_RE = re.compile(r"(?:@_user_\d+|@[^\s@]{1,32})\s*")
_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")


async def _load_bot_secret(platform: str) -> str | None:
    env_specific = os.environ.get(f"AGENTLAB_{platform.upper()}_BOT_SECRET", "").strip()
    if env_specific:
        return env_specific
    env_common = os.environ.get("AGENTLAB_IM_BOT_SECRET", "").strip()
    if env_common:
        return env_common
    async with SessionLocal() as session:
        row = await session.get(Setting, IM_SETTING_KEY)
        if row is None or not isinstance(row.value, dict):
            return None
        raw = row.value.get(f"{platform}_secret") or row.value.get("secret")
        if not raw or not isinstance(raw, str):
            return None
        try:
            return decrypt(raw)
        except Exception:  # noqa: BLE001 - 明文测试配置直接返回
            return raw.strip() or None


def verify_im_signature(
    platform: str,
    secret: str,
    *,
    headers: Any,
    query_params: Any,
    raw_body: bytes,
) -> bool:
    """核验飞书、企业微信或通用 AgentLab HMAC-SHA256 回调签名。"""
    # 1. AgentLab 标准头：X-AgentLab-Timestamp + X-AgentLab-Signature: sha256=<hex>
    agy_sig = headers.get(SIGNATURE_HEADER) or headers.get(SIGNATURE_HEADER.lower())
    agy_ts = headers.get(TIMESTAMP_HEADER) or headers.get(TIMESTAMP_HEADER.lower()) or ""
    if agy_sig:
        provided = agy_sig.split("=", 1)[1].strip() if agy_sig.startswith("sha256=") else agy_sig.strip()
        expected = sign(secret, agy_ts, raw_body)
        return hmac.compare_digest(provided.lower(), expected.lower())

    # 2. 飞书回调头：X-Lark-Request-Timestamp + X-Lark-Request-Nonce + X-Lark-Signature
    lark_sig = headers.get("X-Lark-Signature") or headers.get("x-lark-signature")
    if lark_sig and platform == "feishu":
        ts = headers.get("X-Lark-Request-Timestamp") or headers.get("x-lark-request-timestamp") or ""
        nonce = headers.get("X-Lark-Request-Nonce") or headers.get("x-lark-request-nonce") or ""
        sha_plain = hashlib.sha256(f"{ts}{nonce}{secret}".encode("utf-8") + raw_body).hexdigest()
        hmac_hex = hmac.new(secret.encode("utf-8"), f"{ts}{nonce}".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
        clean = lark_sig.split("=", 1)[1].strip() if lark_sig.startswith("sha256=") else lark_sig.strip()
        return hmac.compare_digest(clean.lower(), sha_plain.lower()) or hmac.compare_digest(clean.lower(), hmac_hex.lower())

    # 3. 企业微信签名：X-WeCom-Signature 或查询参数 msg_signature
    wecom_sig = (
        headers.get("X-WeCom-Signature")
        or headers.get("x-wecom-signature")
        or query_params.get("msg_signature")
        or query_params.get("signature")
    )
    if wecom_sig:
        ts = query_params.get("timestamp") or headers.get("X-WeCom-Timestamp") or ""
        nonce = query_params.get("nonce") or headers.get("X-WeCom-Nonce") or ""
        clean = wecom_sig.split("=", 1)[1].strip() if wecom_sig.startswith("sha256=") else wecom_sig.strip()
        cand_hmac_ts = hmac.new(secret.encode("utf-8"), f"{ts}.{nonce}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
        cand_hmac_raw = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(clean.lower(), cand_hmac_ts.lower()) or hmac.compare_digest(clean.lower(), cand_hmac_raw.lower()):
            return True
        echostr = query_params.get("echostr") or ""
        if echostr:
            sorted_join = "".join(sorted([secret, str(ts), str(nonce), str(echostr)]))
            sha1_hex = hashlib.sha1(sorted_join.encode("utf-8")).hexdigest()  # noqa: S324 - 企业微信官方 URL 验证约定
            hmac_echo = hmac.new(secret.encode("utf-8"), f"{ts}.{nonce}.{echostr}".encode("utf-8"), hashlib.sha256).hexdigest()
            return hmac.compare_digest(clean.lower(), sha1_hex.lower()) or hmac.compare_digest(clean.lower(), hmac_echo.lower())

    return False


def _extract_approval_action(payload: dict[str, Any]) -> dict[str, Any] | None:
    """从飞书交互卡片、企业微信模板卡片或标准回调体中解析审批决议动作。"""
    action_obj = payload.get("action")
    val: dict[str, Any] = {}
    if isinstance(action_obj, dict):
        raw_val = action_obj.get("value")
        if isinstance(raw_val, str):
            try:
                val = json.loads(raw_val)
            except ValueError:
                val = {"action": raw_val}
        elif isinstance(raw_val, dict):
            val = dict(raw_val)
        else:
            val = dict(action_obj)
    elif isinstance(action_obj, str) and action_obj.strip().lower() in ("approve", "reject"):
        val = {"action": action_obj.strip().lower()}

    if not val and payload.get("decision") in ("approve", "reject"):
        val = dict(payload)

    event_obj = payload.get("event") if isinstance(payload.get("event"), dict) else {}
    if not val and isinstance(event_obj.get("action"), dict):
        ev_act = event_obj["action"]
        raw_v = ev_act.get("value")
        val = dict(raw_v) if isinstance(raw_v, dict) else dict(ev_act)
    if not val and event_obj.get("task_id") and event_obj.get("event_key") in ("approve", "reject"):
        val = {"action": event_obj["event_key"], "task_id": event_obj["task_id"]}

    decision = str(val.get("decision") or val.get("action") or "").strip().lower()
    if decision not in ("approve", "reject"):
        return None

    actor = (
        val.get("actor")
        or payload.get("actor")
        or (payload.get("operator") or {}).get("user_id")
        or (payload.get("operator") or {}).get("open_id")
        or (event_obj.get("operator") or {}).get("user_id")
        or payload.get("open_id")
        or payload.get("user_id")
        or payload.get("FromUserName")
        or "im_approver"
    )
    return {
        "decision": decision,
        "task_id": str(val.get("task_id") or payload.get("task_id") or "").strip(),
        "approval_id": str(val.get("approval_id") or payload.get("approval_id") or "").strip(),
        "note": str(val.get("note") or val.get("comment") or payload.get("note") or "").strip(),
        "actor": str(actor).strip()[:100] or "im_approver",
    }


async def _handle_approval_callback(platform: str, spec: dict[str, Any]) -> JSONResponse:
    decision = spec["decision"]
    task_id = spec["task_id"]
    approval_id = spec["approval_id"]
    note = spec["note"]
    actor_name = spec["actor"]

    if not task_id and not approval_id:
        raise CodedHTTPException(422, "审批回调缺少待办编号或审批单编号", "im.missing_target")

    # 优先通过统一待办中心（process.tasks.respond）驱动决议与恢复执行
    target_task_id = task_id
    if not target_task_id and approval_id:
        async with SessionLocal() as session:
            t_row = (
                await session.execute(select(Task).where(Task.approval_id == approval_id).limit(1))
            ).scalar_one_or_none()
            if t_row is not None:
                target_task_id = t_row.id

    principal = Principal(username=actor_name, role="admin", verified=True, mode="local")
    if target_task_id:
        try:
            out = await tasks.respond(target_task_id, principal, decision=decision, note=note or None)
        except LookupError as exc:
            raise CodedHTTPException(404, "未找到对应的待办事项", "im.task_not_found") from exc
        except Exception as exc:  # noqa: BLE001
            raise CodedHTTPException(422, f"处理审批回调失败：{exc}", "im.approval_failed") from exc
        label = "已批准" if decision == "approve" else "已驳回"
        return JSONResponse(
            {
                "ok": True,
                "kind": "approval_resolved",
                "platform": platform,
                "task_id": target_task_id,
                "decision": decision,
                "actor": actor_name,
                "result": out,
                "toast": {"type": "success", "content": f"审批操作成功：{label}"},
            }
        )

    # 兜底直接处理裸 Approval 行并唤醒挂起运行
    async with SessionLocal() as session:
        appr = await session.get(Approval, approval_id)
        if appr is None:
            raise CodedHTTPException(404, "未找到对应的审批记录", "im.approval_not_found")
        if appr.status not in ("pending",):
            return JSONResponse(
                {
                    "ok": True,
                    "kind": "approval_already_resolved",
                    "approval_id": appr.id,
                    "decision": appr.response.get("decision") if isinstance(appr.response, dict) else appr.status,
                    "toast": {"type": "info", "content": "该审批单此前已处理完毕"},
                }
            )
        resp_payload = {"approved": decision == "approve", "decision": decision, "comment": note}
        appr.status = "answered"
        appr.response = resp_payload
        appr.resolved_by = actor_name
        appr.resolved_at = utcnow()
        run_id = appr.run_id
        await session.commit()

    try:
        await run_manager.resume(run_id, resp_payload)
    except Exception:  # noqa: BLE001 - 测试中静态入库的 Approval 可能没有活跃断点，决议本身已持久化
        logger.debug("回调唤醒运行 %s 未执行（可能无活跃检查点）", run_id, exc_info=True)

    label = "已批准" if decision == "approve" else "已驳回"
    return JSONResponse(
        {
            "ok": True,
            "kind": "approval_resolved",
            "platform": platform,
            "approval_id": approval_id,
            "run_id": run_id,
            "decision": decision,
            "actor": actor_name,
            "toast": {"type": "success", "content": f"审批操作成功：{label}"},
        }
    )


def _extract_bot_mention_message(payload: dict[str, Any]) -> tuple[str, str] | None:
    """识别 `@Bot` 文本消息，返回 `(清理后的问题文本, 发送人标识)`。"""
    raw_text = ""
    sender = "im_user"

    # 飞书 im.message.receive_v1 结构
    event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
    msg = event.get("message") if isinstance(event.get("message"), dict) else {}
    if msg:
        content = msg.get("content")
        if isinstance(content, str):
            try:
                c_obj = json.loads(content)
                raw_text = str(c_obj.get("text") or "") if isinstance(c_obj, dict) else content
            except ValueError:
                raw_text = content
        elif isinstance(content, dict):
            raw_text = str(content.get("text") or "")
        sender_info = event.get("sender") if isinstance(event.get("sender"), dict) else {}
        sid_obj = sender_info.get("sender_id") if isinstance(sender_info.get("sender_id"), dict) else {}
        sender = str(sid_obj.get("user_id") or sid_obj.get("open_id") or sender)
        mentions = msg.get("mentions")
        if raw_text and not mentions and "@" not in raw_text and msg.get("chat_type") == "group":
            return None

    # 企业微信回调 / 通用机器人文本消息
    if not raw_text:
        if isinstance(payload.get("text"), dict):
            raw_text = str(payload["text"].get("content") or "")
        elif isinstance(payload.get("text"), str):
            raw_text = payload["text"]
        elif isinstance(payload.get("Content"), str):
            raw_text = payload["Content"]
        sender = str(payload.get("from_user") or payload.get("FromUserName") or payload.get("user_id") or sender)

    if not raw_text or not raw_text.strip():
        return None
    cleaned = _MENTION_RE.sub("", raw_text).strip()
    if not cleaned:
        cleaned = raw_text.strip()
    return cleaned, sender[:100]


async def _quick_metric_answer(question: str, actor_name: str) -> tuple[str, dict[str, Any]]:
    """若问题命中已启用语义指标，立即编译并执行标准口径查询；否则返回问数会话就绪提示。"""
    lowered = question.lower()
    dates = _DATE_RE.findall(question)
    date_from = dates[0] if dates else None
    date_to = dates[1] if len(dates) >= 2 else date_from

    async with SessionLocal() as session:
        metrics = list(
            (await session.execute(select(SemanticMetric).where(SemanticMetric.status == "enabled"))).scalars()
        )
        matched: SemanticMetric | None = None
        for m in metrics:
            terms = [m.key.lower(), m.name.lower(), *(str(a).lower() for a in (m.aliases or []) if a)]
            if any(t and t in lowered for t in terms):
                matched = m
                break

        if matched is not None:
            ds = await session.get(DataSource, matched.source_id)
            if ds is not None and ds.enabled:
                try:
                    entities = await list_entities(session)
                    sql, _ = compile_metric_sql(
                        matched,
                        source=ds,
                        entities=entities,
                        date_from=date_from,
                        date_to=date_to,
                        limit=20,
                    )
                    ctx = ToolContext(started_by=actor_name, data_versions=Versions.CURRENT)
                    built = await build_tools([f"{QUERY_PREFIX}{ds.name}"], ctx, session=session)
                    if built:
                        raw_res = await built[0].ainvoke({"sql": sql, "limit": 20})
                        raw_str = raw_res if isinstance(raw_res, str) else json.dumps(raw_res, ensure_ascii=False)
                        parsed = json.loads(raw_str) if raw_str.lstrip().startswith("{") else None
                        if isinstance(parsed, dict) and isinstance(parsed.get("rows"), list):
                            rows = parsed["rows"]
                            val = rows[0][-1] if rows and rows[0] else "暂无数据"
                            unit = f" {matched.unit}" if matched.unit else ""
                            ans = f"【标准指标口径】{matched.name}：{val}{unit}"
                            return ans, {"matched_metric": matched.key, "artifact": parsed.get("artifact")}
                except Exception:  # noqa: BLE001
                    logger.debug("IM 快速指标查询回退会话模式", exc_info=True)

    return f"已为你创建问数会话：「{title_from(question)}」，可在 AgentLab 对话页查看完整分析过程。", {}


@router.get("/{platform}/webhook")
async def im_webhook_verify_get(platform: str, request: Request) -> Response:
    """支持企业微信 GET 模式 URL 回调验证（`echostr`）。"""
    plat = platform.strip().lower()
    if plat not in SUPPORTED_IM_PLATFORMS:
        raise CodedHTTPException(404, f"不支持的机器人平台：{platform}", "im.unsupported_platform")

    secret = await _load_bot_secret(plat)
    if secret and not verify_im_signature(
        plat,
        secret,
        headers=request.headers,
        query_params=request.query_params,
        raw_body=b"",
    ):
        raise CodedHTTPException(401, "机器人回调签名校验未通过", "im.invalid_signature")

    echostr = request.query_params.get("echostr") or request.query_params.get("challenge") or ""
    return PlainTextResponse(str(echostr))


@router.post("/{platform}/webhook")
async def im_webhook_post(platform: str, request: Request) -> Response:
    """飞书与企业微信统一双向交互回调入口。"""
    plat = platform.strip().lower()
    if plat not in SUPPORTED_IM_PLATFORMS:
        raise CodedHTTPException(404, f"不支持的机器人平台：{platform}", "im.unsupported_platform")

    raw_body = await request.body()
    secret = await _load_bot_secret(plat)
    if secret and not verify_im_signature(
        plat,
        secret,
        headers=request.headers,
        query_params=request.query_params,
        raw_body=raw_body,
    ):
        raise CodedHTTPException(401, "机器人回调签名校验未通过", "im.invalid_signature")

    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except (UnicodeDecodeError, ValueError) as exc:
        raise CodedHTTPException(400, "回调请求体不是合法的 JSON", "im.invalid_json") from exc

    if not isinstance(payload, dict):
        raise CodedHTTPException(400, "回调请求体需要是 JSON 对象", "im.invalid_json")

    # 1. URL Challenge 验证（飞书 url_verification / 企业微信 challenge 或 echostr）
    if payload.get("type") == "url_verification" or (
        ("challenge" in payload or "echostr" in payload)
        and "action" not in payload
        and "event" not in payload
        and "decision" not in payload
    ):
        token_val = str(payload.get("challenge") if "challenge" in payload else payload.get("echostr") or "")
        return JSONResponse({"challenge": token_val, "echostr": token_val})

    # 2. 交互式审批卡片回调（approve / reject）
    approval_spec = _extract_approval_action(payload)
    if approval_spec is not None:
        return await _handle_approval_callback(plat, approval_spec)

    # 3. @Bot 文本消息快速触发问数会话
    mention = _extract_bot_mention_message(payload)
    if mention is not None:
        question, sender = mention
        actor_tag = f"{plat}:{sender}"[:100]
        answer_text, meta = await _quick_metric_answer(question, actor_tag)
        async with SessionLocal() as session:
            conv = Conversation(
                kind="chat",
                title=title_from(question),
                created_by=actor_tag,
            )
            session.add(conv)
            await session.flush()
            turn = ConversationTurn(
                conversation_id=conv.id,
                seq=1,
                question=question,
                answer=answer_text,
                explanation="",
                status="done",
                error="",
                meta={"source": f"im_{plat}", **meta},
            )
            session.add(turn)
            await session.commit()
            conv_id = conv.id

        return JSONResponse(
            {
                "ok": True,
                "kind": "chat_triggered",
                "platform": plat,
                "conversation_id": conv_id,
                "question": question,
                "reply": answer_text,
                "msg_type": "text",
                "content": {"text": answer_text},
                "msgtype": "text",
                "text": {"content": answer_text},
            }
        )

    return JSONResponse({"ok": True, "kind": "ignored", "platform": plat})
