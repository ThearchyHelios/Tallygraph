"""Predictions are conditional tests, never assertions of a cause."""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from itertools import combinations
from typing import Literal

from pydantic import Field

from ..contracts import Contract, Label, digest, exact, number, require
from ..tse.qualified import test
from ..tsm.knowledge import Relation, Test
from .contributions import contributions


class Probe(Contract):
    question: Label
    quote: Label
    relation: Relation
    condition: Test
    expect: list[Literal["yes", "no", "unknown"]] = Field(min_length=2, max_length=5)


class Agenda(Contract):
    hypotheses: list[Label] = Field(min_length=2, max_length=5)
    tests: list[Probe] = Field(default_factory=list, max_length=10)
    need: str = Field(min_length=1, max_length=600)


def focus(d, endpoints, materials):
    """Select a witness within the leading partition. Not a second decomposition."""
    target = endpoints["target"]
    base = endpoints["reference"]
    table = contributions(d.model, base, target, ratio=bool(d.model.ratio))
    leader = max(table["rows"], key=lambda row: abs(number(row["net"])))
    require(number(leader["net"]), "no_change", "当前分区没有可定位的贡献变化。")
    axis, member = target["groups"][0], leader["members"][0]
    parts = defaultdict(dict)
    pg = d.program
    for side, ep in endpoints.items():
        raw = {(r["query_id"], r["index"]): r["row"] for r in materials[side]["raw"]["base"]}
        scale = number(ep["parent"]["states"]["right"]["value"]) if d.model.ratio else 1
        for item in materials[side]["facts"]["base"]:
            if item["members"][axis] == member:
                row = raw[tuple(item["coordinate"])]
                subject = tuple(str(row[k]) for k in pg.fact.keys)
                values = parts[subject]
                values[side] = values.get(side, 0) + number(item["values"]["left"]) / scale
    common = [k for k, v in parts.items() if len(v) == 2]
    require(common, "subject_changed", "此分区没有两期均可核对身份的对象，不能自动连接取证。")
    key = max(common, key=lambda k: abs(parts[k]["target"] - parts[k]["reference"]))
    return {"axis": d.model.dimensions[axis].label, "member": member, "net": leader["net"], "unit": table["unit"],
            "keys": pg.fact.keys, "subject": list(key), "window": target["window"],
            "included": {k: exact(v) for k, v in parts[key].items()},
            "limit": "按组内两期均可追溯对象对总体原值的计入变化选择线索，调查只及该对象、本期。分组贡献不是原因。"}


def assess(hypotheses, history):
    result = []
    for i, text in enumerate(hypotheses):
        pro, con = set(), set()
        for item in history:
            prediction = item["probe"]["expect"][i]
            if prediction == "unknown" or item["finding"] == "unknown":
                continue
            (pro if item["finding"] == prediction else con).add(item["origin"])
        # A prediction is conjunctive within one underlying source. Matching
        # several implications cannot rescue one falsified required implication.
        pro -= con
        state = ("conflict" if pro else "contradicted") if con else ("supported" if pro else "unresolved")
        result.append({"text": text, "status": state, "for": sorted(pro), "against": sorted(con)})
    return result


def next_probe(probes, verdict):
    """Prioritize separating live alternatives, then challenge the leading explanation."""
    live = [i for i, v in enumerate(verdict) if v["status"] != "contradicted"]
    if not live:
        return None

    def score(probe):
        pred = probe.expect
        contrast = sum({pred[i], pred[j]} == {"yes", "no"} for i, j in combinations(live, 2))
        challenge = sum(pred[i] != "unknown" and bool(verdict[i]["for"]) for i in live)
        active = sum(pred[i] != "unknown" for i in live)
        return contrast, challenge, active
    choices = [p for p in probes if score(p)[2]]
    if choices:
        selected = max(choices, key=score)
        return selected, [verdict[i]["text"] for i in live], score(selected)[0]


def check(probe, subject, rows, *, exhaustive):
    matches, inspected, unknown = [], [], False
    rel = probe.relation
    for item in rows:
        r = item["row"]
        identity = [r[k] for k in rel.keys]
        if any(v is None for v in identity):
            unknown = True
            continue
        if list(map(str, identity)) != subject["subject"]:
            continue
        try:
            day = date.fromisoformat(str(r[rel.day])).isoformat()
        except ValueError:
            unknown = True
            continue
        if not subject["window"]["start"] <= day < subject["window"]["end"]:
            continue
        val = r[probe.condition.field]
        ok = test(probe.condition, val)
        inspected.append([day, val])
        if ok is None:
            unknown = True
        if ok:
            matches.append([item["query_id"], item["index"]])
    outcome = "yes" if matches else ("no" if exhaustive and not unknown else "unknown")
    return {"finding": outcome, "checked": len(inspected), "matched": len(matches), "coordinates": matches[:5],
            "material": digest(sorted(digest(row) for row in inspected)),
            "limit": "仅证明在指定材料中的存在。" if matches else
            "缺席依赖经确认的完整覆盖。" if outcome == "no" else "未见匹配，缺少完整覆盖或存在未知值。"}
