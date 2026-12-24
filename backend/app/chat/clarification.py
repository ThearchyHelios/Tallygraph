"""Resolve a short reply against just the preceding server-owned question.

A choice refers to the displayed ordering and the exact metric revision. The
caller checks permissions again before any use, including retries and reruns.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import date
import re
from typing import Any
import unicodedata

from app.chat.period import Period, grouping_conflict, period_reply, resolve_period


@dataclass(frozen=True)
class Subject:
    question: str
    period: Period
    selected: tuple[str, int] | None = None
    options: tuple[str, ...] = ()
    candidates: tuple[tuple[str, int], ...] = ()
    calendar_day: str = ""
    members: tuple[tuple[str, int], ...] = ()
    # Only pending metric choices need the date replies replayed in the winning calendar.
    calendar_edits: tuple[str, ...] | None = None
    object_term: str = ""
    object_values: tuple[tuple[str, str], ...] = ()
    object_date_text: str = ""
    intent_kind: str = ""
    exclusions: tuple[str, ...] = ()
    comparison_reply: str = ""
    comparison_filters: tuple[tuple[str, str], ...] = ()

    @property
    def published_choice(self) -> bool:
        return any(key.startswith("published:") for key, _ in self.candidates)

    @property
    def published_selected(self) -> bool:
        return bool(self.selected and self.selected[0].startswith("published:"))

    def dump(self) -> dict[str, Any]:
        raw = asdict(self)
        for key in ("start", "end"):
            if value := raw["period"][key]:
                raw["period"][key] = value.isoformat()
        return raw

    @classmethod
    def load(cls, raw: dict[str, Any]) -> Subject:
        p = raw["period"]
        return cls(raw["question"], Period(
            date.fromisoformat(p["start"]) if p["start"] else None,
            date.fromisoformat(p["end"]) if p["end"] else None,
            p["grain"], p["reason"], tuple(p["options"])),
            tuple(raw["selected"]) if raw["selected"] else None,
            tuple(raw["options"]), tuple((k, v) for k, v in raw["candidates"]),
            members=tuple((k, v) for k, v in raw.get("members", ())),
            exclusions=tuple(raw.get("exclusions") or ()),
            intent_kind=raw.get("intent_kind") or "",
            comparison_reply=raw.get("comparison_reply") or "",
            comparison_filters=tuple((k, v) for k, v in raw.get("comparison_filters", ())),
            object_date_text=raw.get("object_date_text") or "",
            object_values=tuple((k, v) for k, v in raw.get("object_values", ())),
            calendar_day=raw.get("calendar_day") or "", object_term=raw.get("object_term") or "",
            calendar_edits=tuple(raw["calendar_edits"]) if raw.get("calendar_edits") is not None else None)

    def amend(self, answer: str, today: date) -> Subject | None:
        """None starts afresh. Retain unanswered constraints, never a guessed choice."""
        # A verbatim button label may itself be an ordinal or end with punctuation.
        # Interpret conversational shorthand only after checking that exact identity.
        if self.candidates and (not self.period.reason or self.published_choice) and answer in self.options:
            return replace(self, selected=self.candidates[self.options.index(answer)], options=(), candidates=())
        text = unicodedata.normalize("NFKC", answer).strip().rstrip("。?!").strip()
        labels = self.period.options if self.period.reason and not self.published_choice else self.options
        ordinal = _ORDINAL.fullmatch(text)
        if ordinal:
            number = ordinal[1]
            index = int(number) if number.isdigit() else "零一二三四五六七八九十".index(number)
            if not 1 <= index <= len(labels):
                return self if labels else None
            text = unicodedata.normalize("NFKC", labels[index - 1])
        if self.object_term and (self.selected or self.members) and not self.period.reason:
            for label in self.options:
                qualified = self.object_term + label
                if text in (label, qualified):
                    # Bind only the previous server-owned ambiguity, never an arbitrary rewrite.
                    i = self.question.find(self.object_term)
                    if i < 0 or self.question.count(self.object_term) != 1:
                        return None
                    return replace(self, question=self.question.replace(self.object_term, qualified, 1),
                                   options=(), object_term="")
        if self.candidates and (not self.period.reason or self.published_choice):
            for label, candidate in zip(self.options, self.candidates):
                if text == unicodedata.normalize("NFKC", label):
                    return replace(self, selected=candidate, options=(), candidates=())
        if (self.period.reason or self.options) and _UNSURE.fullmatch(text):
            return self
        if self.published_choice:
            return self if period_reply(text) else None
        if self.intent_kind == "compare" and period_reply(text):
            return Subject(answer, Period(reason="这次要比较哪两个期间？请一起写明指标和两个期间。"))
        if self.published_selected:
            # A published card binds its own dates. Never silently reuse the old window.
            if period_reply(text):
                return Subject(answer, Period(reason="请在同一句话中说明已发布口径名称和新的日期。"))
            return None
        if text not in labels and not period_reply(text):
            return None
        edit = resolve_period(text, date.fromisoformat(self.calendar_day) if self.calendar_day else today)
        if not (edit.start or edit.end or edit.reason or edit.grain):
            return None
        before = self.period
        start, end = edit.start, edit.end
        if not start and not end:
            start, end = before.start, before.end
        elif start == end and (before.start is None) != (before.end is None):
            start, end = before.start or start, before.end or end
        if start and end and start > end:
            return self
        grain = edit.grain or before.grain
        if edit.reason:
            after = replace(edit, start=start, end=end, grain=grain)
        elif before.reason and not (start and end):
            after = replace(before, grain=grain, start=start, end=end)
        else:
            after = Period(start, end, grain)
        if not after.reason and after.start and after.end and not after.grain:
            after = grouping_conflict(self.question, after.start, after.end) or after
        edits = self.calendar_edits + (text,) if self.calendar_edits is not None else None
        return replace(self, period=after, calendar_edits=edits)


_ORDINAL = re.compile(r"(?:我?选(?:择)?)?第?([一二三四五六七八九十]|\d{1,2})(?:个|项|种|条)?")
_UNSURE = re.compile(r"(?:随便|都可以|哪个都行|你决定|不知道|不确定|不清楚|都行|都要|嗯|好的?)")


def reply(previous: dict[str, Any] | None, answer: str, today: date) -> Subject | None:
    if previous:
        amended = Subject.load(previous).amend(answer, today)
        if amended:
            return amended
    if _ORDINAL.fullmatch(answer.strip().rstrip("。！？?!")) and "第" in answer:
        return Subject(answer, Period(reason="没有可用的上次选项，请重新说明指标和时间范围。"))
    return None


def require_period(subject: Subject) -> Subject:
    """Ask for missing information for a single known calendar metric."""
    p = subject.period
    if p.reason:
        return subject
    if not (p.start and p.end):
        p = replace(p, reason="你想看哪段时间的数据？", options=("近7天", "上周", "本月至今"))
    elif not p.grain and re.search(r"趋势|走势", subject.question):
        p = replace(p, reason="你希望按什么时间粒度统计？", options=("按天", "按周", "按月"))
    return replace(subject, period=p)


def scope_changed(question: str) -> Subject:
    return Subject(question, Period(reason="数据范围已改变，请在新范围内重新说明指标和时间。"))
