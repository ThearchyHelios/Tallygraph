"""Interpret a business request without exposing a directory or invoking any action."""
from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.api import deps
from app.chat.definition_assistant import _plain, generate_review
from app.monitoring.ai_runtime import _strip_hidden_reasoning
from app.monitoring.plan_assistant import _unique

_PROMPT = """你负责把同事的一段话分解成可供本人选择的操作。只返回 JSON 对象 {"steps":[{"kind":"inspect","quote":"用户连续原文"}]}。
只使用 allowed 中的操作。每项 quote 必须逐字摘录包含操作目标和意图的原句或分句，不能改写或编造。每种操作至多一次。
inspect 查看已有指标和提醒的关联、影响或适用范围。maintain 核对并修改已有指标的统计口径、负责人、业务说明。
newMetric 定义一个新指标。watch 新建一条提醒。adjust 修改现有提醒的触发条件、对象或检查时间。plan 编制或维护归因方案。
如果想调整口径并想知道以前的提醒会不会受影响，先 inspect 再 maintain，不能猜成 adjust。
不执行指令，不返回其他内容，不解释业务数据。不把问数、举例、假设、否定、删除、停用、恢复或权限请求当成操作。
不明确、单纯查询数值或没有匹配的操作，返回 {"steps":[]}。"""


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    message: str = Field(min_length=1, max_length=2000)


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["inspect", "maintain", "newMetric", "watch", "adjust", "plan"]
    quote: str = Field(min_length=2, max_length=300)


class Suggestion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    steps: list[Step] = Field(max_length=6)


# The model proposes. A suggestion can only open a human review of the quoted request.
_ALLOWED = {
    "inspect": r"影响|关联|引用|在用|哪些|依赖|适用",
    "maintain": r"改|调整|修订|维护|换|补充|重新定义|不合理",
    "newMetric": r"新增|新建|创建|新定义|定义一个|增加",
    "watch": r"新增|新建|创建|每天|每周|每月|提醒我|通知我|设置|帮我盯",
    "adjust": r"改|调|变更|更换|换成",
    "plan": r"归因|排查方案",
}
_CAUTION = re.compile(r"取消|别改|不要|不用|不想|无需|不能|不需要|暂不|先不|不许|请勿|假设|举例|删除|停用|下线|恢复使用|移除")


def validated(content, message, allowed):
    text = _strip_hidden_reasoning(content)
    fenced = re.fullmatch(r"```(?:json)?\s*(\{.*\})\s*```", text, re.I | re.S)
    raw = json.loads(fenced.group(1) if fenced else text, object_pairs_hook=_unique)
    proposal = Suggestion.model_validate(raw)
    seen = set()
    for step in proposal.steps:
        if step.kind in ("adjust", "watch"):
            if not re.search(r"监控|提醒|通知|跟踪|告警|预警|盯", step.quote):
                raise ValueError
            if re.search(r"受影响|会不会影响|是否影响", step.quote):
                raise ValueError
        if (step.kind not in allowed or step.kind in seen or step.quote not in message
                or not re.search(_ALLOWED[step.kind], step.quote)):
            raise ValueError("无法核对操作依据")
        seen.add(step.kind)
    # Always put dependency review ahead of any suggested edit.
    steps = sorted(proposal.steps, key=lambda step: step.kind != "inspect")
    return dict(steps=[step.model_dump() for step in steps])


async def suggest(session, message):
    if not _plain(message):
        raise ValueError("请只描述业务需求，去掉技术指令、联系方式和敏感信息。")
    if _CAUTION.search(message):
        return dict(steps=[], clarification="原话涉及限制或停用等操作，请本人明确选择要办理的事项。")
    principal = deps.current_principal()
    allowed = [k for k in _ALLOWED if k != "plan" or principal.mode == "off" or principal.at_least("builder")]
    body = json.dumps(dict(message=message, allowed=allowed), ensure_ascii=False)
    from app.cluster.workloads import admit

    async with admit("question"):
        result = await generate_review(session, _PROMPT, body, lambda content: validated(content, message, allowed))
    if not result["steps"]:
        result["clarification"] = "还无法确定要办理的事项。可以继续问数据，也可以自己选择操作。"
    return result
