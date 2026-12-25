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
    """Reconcile object terms to the selected partition before proposing any investigation."""
    from fractions import Fraction
    from ..tsm.evaluation import delta_scale

    target, base = endpoints["target"], endpoints["reference"]
    table = contributions(d.model, base, target, ratio=bool(d.model.ratio))
    magnitude = max(abs(number(row["net"])) for row in table["rows"])
    leaders = [row for row in table["rows"] if abs(number(row["net"])) == magnitude]
    axis = target["groups"][0]
    pg = d.program
    result = {"axis": d.model.dimensions[axis].label, "keys": pg.fact.keys, "subject": None,
              "member": None, "window": target["window"], "unit": table["unit"], "level": "partition"}
    if not magnitude or len(leaders) != 1:
        return {**result, "members": [row["members"][0] for row in leaders],
                "limit": "分区没有唯一的非零首要贡献。应先核对并列分区的构成和相互抵消，不指定个人或对象。"}
    leader = leaders[0]
    member = leader["members"][0]
    result.update(member=member, net=leader["net"])
    if any("eligibility" not in materials[side] for side in endpoints):
        return {**result, "limit": "缺少原始资格见证，无法选择可比对象。"}
    periods = {}
    for side, ep in endpoints.items():
        data = materials[side]
        roster = defaultdict(list)
        for key, state in data["eligibility"]:
            roster[tuple(key[1:])].append(state)
        raw = {(r["query_id"], r["index"]): r["row"] for r in data["raw"]["base"]}
        active, parts = defaultdict(list), defaultdict(lambda: defaultdict(Fraction))
        for item in data["facts"]["base"]:
            row = raw[tuple(item["coordinate"])]
            subject = tuple(pg.domains[k].key(row[k]) for k in pg.fact.keys)
            active[subject].append(item["members"][axis])
            if item["members"][axis] == member:
                for key, value in item["values"].items():
                    parts[subject][key] += number(value)
        periods[side] = roster, active, parts

    def signature(side, key):
        roster, active, _ = periods[side]
        # Eligibility witnesses are ordered by business day. Equal counts can hide
        # different trajectories, e.g. losing qualification on a different day.
        return (len(roster[key]), tuple(x["population"] for x in roster[key]),
                tuple(x["scope"] for x in roster[key]), tuple(tuple(sorted(x.get("values", {}))) for x in roster[key]),
                tuple(active[key]))

    ratio = d.model.ratio
    mid = number(table["center"]) if ratio else 0
    scale = delta_scale(d.model)
    def denominator(ep):
        return number(ep["parent"]["states"][ratio[1]]["value"]) if ratio else Fraction(1)
    db, dt = denominator(base), denominator(target)
    def residual(values):
        return (values.get(ratio[0], 0) - mid * values.get(ratio[1], 0) if ratio
                else values.get(d.model.output, 0))

    totals, counts, candidates = defaultdict(Fraction), defaultdict(int), []
    before, after = periods["reference"][2], periods["target"][2]
    delta = number(leader["net"])
    for key in sorted(before.keys() | after.keys()):
        a, b = signature("reference", key), signature("target", key)
        x, y = residual(before.get(key, {})), residual(after.get(key, {}))
        bridge = (y / dt - x / db) * scale
        # Symmetric split: true input changes vs movement of the common denominator.
        local = (y - x) * (1 / dt + 1 / db) * scale / 2
        cause = next((k for k, u, v in zip(("roster", "population", "scope", "eligibility", "membership"), a, b)
                      if u != v), "stable")
        if cause == "stable" and (a[0] != base["window"]["days"] or set(a[-1]) != {member}):
            cause = "mixed"
        counts[cause] += 1
        totals[cause] += local
        totals["normalization"] += bridge - local
        if cause == "stable" and local * delta > 0 and bridge * delta > 0:
            candidates.append((abs(local), key, local, bridge))
    require(sum(totals.values()) == delta, "focus_gap", "对象变化与分区贡献不一致。")
    result.update(components={k: exact(v) for k,v in totals.items()}, counts=dict(counts))
    candidates.sort(reverse=True)
    other = sum(max(0, v if delta > 0 else -v) for k,v in totals.items() if k != "stable")
    if (not candidates or totals["stable"] * delta <= 0 or other >= abs(totals["stable"])
            or (len(candidates) > 1 and candidates[0][0] == candidates[1][0])):
        return {**result, "limit": "没有可唯一定位的可比主导对象。请核对分区进退、范围、计入资格及总体分母的变化。"}
    _, key, local, bridge = candidates[0]
    return {**result, "level": "object", "subject": list(key), "local": exact(local), "bridge": exact(bridge),
            "included": {side: {k: exact(v) for k, v in parts[key].items()} for side, (_, _, parts) in periods.items()},
            "limit": "该对象各日可对齐，资格和归属稳定，且实际输入变化与分区贡献同向。仅核查其本期变化线索，不能据此认定原因。"}


def assess(hypotheses, history):
    """Only confirmed implications have a direction. Matching H => E never proves H."""
    result = []
    for i, text in enumerate(hypotheses):
        pro, con, pending, satisfied = set(), set(), set(), set()
        tests, leads = {}, []
        for item in history:
            prediction, finding = item["probe"]["expect"][i], item["finding"]
            approval = item.get("approval")
            link = item["links"][i] if approval else "lead"
            if approval:
                pending.update(item["required"][i])
            if prediction == "unknown" or link in {"lead", "association"}:
                leads.append({"kind": link, "finding": finding, "expected": prediction})
                continue
            if finding == "unknown":
                continue
            origin = item["origin"]
            matches = prediction == finding
            if link in {"necessary", "equivalent"}:
                satisfied.add(item["test_id"])
                if not matches:
                    con.add(origin)
                # Opposing observations of one declared consequence remain a conflict.
                signature = digest([item["probe"]["condition"], prediction])
                tests.setdefault(signature, set()).add(finding)
            if link in {"sufficient", "equivalent"} and matches:
                pro.add(origin)
        missing = pending - satisfied
        conflict = bool(pro and con) or any(len(values) > 1 for values in tests.values())
        status = ("conflict" if conflict else "contradicted" if con else
                  "supported" if pro and not missing else "unresolved")
        result.append({"text": text, "status": status, "for": sorted(pro), "against": sorted(con),
                       "pending": len(missing), "checked_necessary": len(satisfied), "leads": leads})
    return result


def obligations(plan, review, approval):
    """Pre-register necessary tests, including those still waiting to be executed."""
    required = [[] for _ in plan.hypotheses]
    links = [["lead"] * len(plan.hypotheses) for _ in plan.tests]
    if review:
        require(approval and len(review) == len(plan.tests), "prediction_scope", "须逐项核对本轮实际预测。")
        for j, roles in enumerate(review):
            check = plan.tests[j]
            require(len(roles) == len(plan.hypotheses), "prediction_scope", "每条预测需与竞争解释一一对应。")
            for i, role in enumerate(roles):
                if role in {"necessary", "sufficient", "equivalent"}:
                    require(check.expect[i] != "unknown", "unknown_implication", "预测内容未知，不能指定必要或充分关系。")
                if role in {"necessary", "equivalent"}:
                    required[i].append(digest([approval, j]))
            links[j] = roles
    return links, required


def next_probe(probes, verdict, committed=()):
    """Prioritize separating live alternatives, then challenge the leading explanation."""
    live = [i for i, v in enumerate(verdict) if v["status"] != "contradicted"]
    if committed:
        live = list(range(len(verdict)))
    if not live:
        return None

    def score(probe):
        pred = probe.expect
        contrast = sum({pred[i], pred[j]} == {"yes", "no"} for i, j in combinations(live, 2))
        challenge = sum(pred[i] != "unknown" and bool(verdict[i]["for"]) for i in live)
        active = sum(pred[i] != "unknown" for i in live)
        return probe in committed, contrast, challenge, active
    choices = [p for p in probes if score(p)[3]]
    if choices:
        selected = max(choices, key=score)
        return selected, [verdict[i]["text"] for i in live], score(selected)[1]


def check(probe, subject, rows, *, exhaustive, spec=None):
    matches, inspected, unknown = [], [], False
    rel = probe.relation
    for item in rows:
        r = item["row"]
        identity = [r[k] for k in rel.keys]
        if any(type(v) not in (int, str) or not str(v).strip() for v in identity):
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
        ok = test(probe.condition, val, spec)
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
