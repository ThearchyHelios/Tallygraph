"""Offer a continuation of an evidenced answer. A request alone never starts a write."""
from __future__ import annotations

from dataclasses import dataclass
import re

from app.chat import attribution_scope, intent, period
from app.chat.intent_reply import Prior, reset, undo

_WATCH = re.compile(r"监控|跟踪|盯住|盯一下|预警|提醒我|监测")
_CORRECT = re.compile(r"(?:纠正|修改|更正|修正|反馈|调整|改一下).{0,8}(?:口径|定义)|(?:口径|定义)(?:不对|有误|错了|需要修改)")
_DIAGNOSE = re.compile(r"为什么|为何|怎么会|怎么回事|归因|原因|拖累|拉低|导致|为啥|排查|哪里出了问题")
_NEGATIVE = re.compile(r"不要|不想|别再|不需要|取消|删除|停用|不用|关闭|停止")


@dataclass(frozen=True)
class Offer:
    message: str
    kind: str = ""


def offer(prior: Prior | None, text: str, reading: intent.Reading | None) -> Offer | None:
    """Actions point to the previous query. Never reinterpret a new request as approval."""
    if len(text) > 128 or undo(text) or reset(text):
        return None
    hits = {name for name, pattern in [("watch", _WATCH), ("correct", _CORRECT), ("diagnose", _DIAGNOSE)]
            if pattern.search(text)}
    # A model suggestion needs an action-specific phrase. "撤销上一次修改"
    # is a condition edit even when the assistant suggests changing a definition.
    if reading and reading.kind in {"diagnose", "watch", "correct"} and reading.cue and reading.cue in text:
        hints = {"diagnose": r"缘故|怎么了|哪儿|查因|动因|影响因素|差在哪里|找找问题",
                 "watch": r"盯着|盯紧|留意|通知|持续关注|告警|看着点",
                 "correct": r"口径|定义|计算方法|计算规则"}
        if re.search(hints[reading.kind], text) and (reading.kind != "correct" or re.search(r"改|错|纠|修", text)):
            hits.add(reading.kind)
    if not hits or _NEGATIVE.search(text):
        return None
    if not prior:
        return Offer("无法继续使用之前的结果，请重新问数并核对口径和权限。")
    if len(hits) > 1:
        return Offer("请先选一个操作，核对变化原因、跟踪结果或纠正口径。")
    kind = hits.pop()
    if (reading and (reading.filters or reading.date_text) or period._TOKEN.search(text)
            or re.search(r"\d|去掉|排除|只看|只算|不含|换成", text)):
        return Offer("这次还提到了新的条件。请先按新条件查一次，再从结果继续操作。")
    report = prior.context["指标"]
    objects = "、".join(prior.context["筛选"])
    scope = prior.scope
    source = " · ".join(filter(None, [report, objects, scope.get("group_label")]))
    if pair := scope.get("comparison"):
        source += f"（{pair['target']} 对比 {pair['base']}）"
    elif scope.get("start"):
        window = scope["start"] if scope["start"] == scope["end"] else f"{scope['start']} 至 {scope['end']}"
        source += f"（{window}）"
    if kind == "correct":
        return Offer(f"可以核对「{source}」实际使用的口径，再提出修改。原答案会保留。", kind)
    comparison = attribution_scope.periods(scope)
    if comparison.reason:
        return Offer(f"「{source}」无法直接沿用。{comparison.reason}")
    if kind == "diagnose":
        named = [d for d in prior.labels.values() if d and d in text]
        hint = f"请重点核对{'、'.join(named)}的贡献。" if named else ""
        return Offer(f"可从「{source}」排查 {comparison.base} 到 {comparison.target} 的变化。"
                     f"{hint}请核对范围后开始排查，差额方向以实际数据为准。", kind)
    if scope.get("metrics"):
        return Offer("请选择其中一个指标查询，再从单项结果建立监控。")
    if re.search(r"几个|这些|分别|单独|逐个", text) and not scope.get("metric_group"):
        return Offer("请先按要跟踪的对象分组查询，再从分组结果中勾选监控名单。")
    step = "请勾选要跟踪的对象。" if scope.get("metric_group") else "请确认要跟踪的范围。"
    return Offer(f"可以从「{source}」建立监控。{step}预览规则并保存后，再决定是否启用。", kind)
