"""Select immutable built-ins or a workspace-local, data-only vocabulary."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import re
from typing import Any, Mapping

from .manifests import GENERIC, LOGISTICS, MANUFACTURING

_BUILTINS = {x["id"]: x for x in (GENERIC, MANUFACTURING, LOGISTICS)}
CALENDARS = {k: v for x in _BUILTINS.values() for k, v in x["calendars"].items()}


def _label(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 96 or not value.isprintable():
        raise ValueError("行业术语和标题须为 1 至 96 个可显示字符")
    return value.strip()


def _terms(values: Any) -> list[str]:
    if not isinstance(values, list) or len(values) > 32:
        raise ValueError("每种角色最多提供 32 个术语")
    return list(dict.fromkeys(_label(t).lower() for t in values))


def validate_selection(value: Any) -> str | dict[str, Any]:
    if isinstance(value, str) and (value == "auto" or value in _BUILTINS):
        return value
    if not isinstance(value, dict) or set(value) - {
        "id", "version", "title", "keywords", "metric_names", "period_terms", "roles", "period_prompt", "guidance"
    }:
        raise ValueError("行业包格式无法识别或包含不支持的操作")
    key = _label(value.get("id"))
    if key in {*_BUILTINS, "auto"} or not re.fullmatch("[a-z][a-z0-9_]{1,39}", key):
        raise ValueError("工作区行业包标识无效或与内置包冲突")
    if type(value.get("version")) is not int or not 1 <= value["version"] <= 999999:
        raise ValueError("需要正整数版本")
    out = dict(id=key, version=value["version"], title=_label(value.get("title")),
               keywords=_terms(value.get("keywords", [])))
    if "period_prompt" in value:
        out["period_prompt"] = _label(value["period_prompt"])
    if "guidance" in value:
        hints = value["guidance"]
        if not isinstance(hints, dict) or set(hints) - GENERIC["guidance"].keys():
            raise ValueError("行业引导含未知或不可配置的字段")
        clean = {}
        for field, content in hints.items():
            if field in ("validation_hints", "investigation_hints", "event_terms"):
                limit = 32 if field == "event_terms" else 6
                if not isinstance(content, list) or len(content) > limit:
                    raise ValueError(f"行业引导列表最多包含 {limit} 项")
                clean[field] = list(dict.fromkeys(_label(entry) for entry in content))
            else:
                clean[field] = _label(content)
        out["guidance"] = clean
    names = value.get("metric_names", {})
    if not isinstance(names, dict) or len(names) > 32:
        raise ValueError("指标名称映射无效")
    out["metric_names"] = {_label(k).lower(): _label(v) for k, v in names.items()}
    for kind in ("period_terms", "roles"):
        entries = value.get(kind, {})
        if not isinstance(entries, dict) or set(entries) - GENERIC[kind].keys():
            raise ValueError("行业包中出现未知角色或日期策略")
        out[kind] = {k: _terms(v) for k, v in entries.items()}
    return out


@dataclass(frozen=True)
class DomainPack:
    data: Mapping[str, Any]

    def metadata(self) -> dict[str, Any]:
        return {key: self.data[key] for key in ("id", "version", "title")}

    def terms(self, role: str, kind: str = "roles") -> tuple[str, ...]:
        return tuple(dict.fromkeys([*self.data.get(kind, {}).get(role, []), *GENERIC[kind][role]]))

    def metric_label(self, text: str, default: str) -> str:
        return next((v for k, v in self.data.get("metric_names", {}).items() if k in text.lower()), default)


def select_pack(selection: Any = "auto", *, text: str = "", schema: str = "") -> DomainPack:
    value = validate_selection(selection)
    if isinstance(value, dict):
        return DomainPack(value)
    if value != "auto":
        return DomainPack(_BUILTINS[value])
    for src in (text, schema):
        scores = {k: sum(t in src.lower() for t in d.get("keywords", [])) for k, d in _BUILTINS.items()}
        best = max(scores.values())
        if best:
            winners = [k for k, n in scores.items() if n == best]
            return DomainPack(_BUILTINS[winners[0]] if len(winners) == 1 else GENERIC)
    return DomainPack(GENERIC)


def guidance(selection: Any = "auto") -> dict[str, Any]:
    """Advisory copy only. A schema match never activates an industry's business assumptions.

    Do not put these strings into a query, a model prompt, or a runtime verdict. A
    workspace's custom vocabulary stays local and cannot change calendar execution.
    """
    pack = select_pack(selection)
    guide = deepcopy({**GENERIC["guidance"], **pack.data.get("guidance", {})})
    guide["event_terms"] = list(dict.fromkeys([*GENERIC["guidance"]["event_terms"], *guide["event_terms"]]))
    calendars = {**GENERIC["calendars"], **pack.data.get("calendars", {})}
    return {**pack.metadata(), **guide, "calendars": calendars}


def options(selection: Any = "auto") -> dict[str, Any]:
    """Offer built-in choices without leaking another workspace's custom guide."""
    packs = []
    for key, pack in _BUILTINS.items():
        item = guidance(key)
        packs.append({**DomainPack(pack).metadata(), "calendars": item["calendars"], "guidance": item})
    selected = guidance(selection)
    return {"packs": packs, "calendars": selected["calendars"], "guidance": selected}
