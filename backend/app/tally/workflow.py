"""Portable, validated canvas task. All business choices are static on the saved graph."""
from __future__ import annotations

from datetime import date
from typing import Literal, Self

from pydantic import Field, model_validator

from .contracts import Contract, Json, Key, Member, Period, Refusal, require
from .tse.request import Request


class Task(Contract):
    action: Literal["query", "report"] = "query"
    request: Request | None = None
    start_field: Key | None = None
    anchor: Member | None = None
    sources: list[Member] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.anchor and (self.action != "query" or self.start_field):
            raise ValueError("固定观测不能修改期间或作为报告配置。")
        if self.action == "query":
            if not self.request or self.sources:
                raise ValueError("语义查询需要完整的请求。")
            if self.start_field and (self.request.as_of or self.request.reference
                                     and self.request.reference.kind != "actual"):
                raise ValueError("指定已批准的参照或知识时点后不能移动期间。")
        elif self.request or self.start_field or not self.sources or len(self.sources) != len(set(self.sources)):
            raise ValueError("固定报告需要不重复的上游语义节点。")
        return self

    def bind(self, payload: Json) -> Request:
        q = self.request
        require(q, "missing_request", "缺少语义请求。")
        if not self.start_field:
            return q
        raw = payload.get(self.start_field)
        try:
            start = date.fromisoformat(str(raw))
            shift = start - q.period.start

            def move(period: Period) -> Json:
                return {"start": period.start + shift, "end": period.end + shift}

            data = q.wire()
            data["period"] = move(q.period)
            if q.reference and q.reference.period:
                data["reference"]["period"] = move(q.reference.period)
            return Request.model_validate(data)
        except (TypeError, ValueError, OverflowError):
            raise Refusal("invalid_date", f"入口参数 {self.start_field} 需要合法的业务开始日期。") from None


def draft(request: Request, *, name: str, report: bool, anchor: str | None = None) -> Json:
    movable = not anchor and not request.as_of and (not request.reference or request.reference.kind == "actual")
    field = "period_start" if movable else None
    clean = request.model_copy(update={"question": ""})
    query = Task(action="query", request=clean, start_field=field, anchor=anchor)
    fields = [{"name": field, "type": "string", "description": "业务开始日 YYYY-MM-DD", "required": True,
               "default": request.period.start.isoformat()}] if field else []
    nodes = [("start", "input", "选择业务期", {"fields": fields}),
             ("measure", "tally", name, {"task": query.wire()})]
    if report:
        nodes.append(("issue", "tally", "固定报告", {"task": Task(action="report", sources=["measure"]).wire()}))
    last = "issue" if report else "measure"
    nodes.append(("out", "output", "工作区原件", {"tally_from": last, "fields": [
        {"name": "record_id", "label": "原件标识", "value": "{{ nodes." + last + ".record_id }}"},
        {"name": "record_url", "label": "查看结果", "value": "{{ nodes." + last + ".url }}"},
        {"name": "tier", "label": "出具状态", "value": "{{ nodes." + last + ".tier }}"},
    ]}))
    return {"nodes": [{"id": key, "type": kind, "data": {"label": label, "config": config},
                       "position": {"x": 60 + 280 * i, "y": 140}}
                      for i, (key, kind, label, config) in enumerate(nodes)],
            "edges": [{"id": f"{a[0]}-{b[0]}", "source": a[0], "target": b[0]}
                      for a, b in zip(nodes, nodes[1:])]}
