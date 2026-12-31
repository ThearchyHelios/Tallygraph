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


def focus_v2(graph, request, view):
    """Focus only on displayed contributions. The evidence key is the partition, never a fact ID."""
    groups = request["groups"]
    require(groups and request.get("reference_period") and view["check"] == "verified",
            "no_proof", "需要已核验的两期分区贡献。")
    axes = [graph.glossary.label_of(g) for g in groups]
    result = dict(level="partition", keys=axes, axis=axes[0] if len(axes) == 1 else axes,
                  window=request["period"], unit=view["unit"], member=None, subject=None)
    rows = view["rows"]
    magnitude = max((abs(number(r["net"])) for r in rows), default=0)
    leaders = [r for r in rows if abs(number(r["net"])) == magnitude]

    def member(row):
        return row["members"][0] if len(groups) == 1 else row["members"]

    if not magnitude or len(leaders) != 1:
        return dict(result, members=[member(r) for r in leaders],
                    limit="展示分区中没有唯一的非零首要贡献，无法选定取证分区。")
    leader, = leaders
    identity = leader["members"]
    result.update(member=member(leader), net=leader["net"])
    if len(identity) != len(axes) or any(value is None for value in identity):
        return dict(result, limit="分组键不完整，不能指定取证分区。")
    return dict(result, subject=list(map(str, identity)),
                limit="仅对展示分区按分组键核对独立证据。净贡献属于该分区，不能据此归因到个人或单条记录。")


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


def confirmed(archive, history):
    return {h["test_id"]: archive[h["test_id"]] for h in history
            if h.get("approval") and h["test_id"] in archive
            and any(k in {"necessary", "sufficient", "equivalent"} for k in h["links"])}


def propositions(scope, proposal, plan, continuity, archive):
    """Only an explicit, pre-observation decision can identify two business questions."""
    require(len(continuity) == len(plan.tests), "proposition_review", "请为每项检查明确新命题或沿用的同一命题。")
    ids = []
    for j, prior in enumerate(continuity):
        if prior is None:
            prior = digest([scope, proposal, j])
        elif prior.startswith("@") and prior[1:].isdecimal() and int(prior[1:]) < j:
            prior = ids[int(prior[1:])]
        else:
            require(prior in archive, "proposition_scope", "只能沿用本次调查同对象、同期间已确认的命题。")
        ids.append(prior)
    return ids


def origins(history):
    """Collapse transitive provenance overlap, never infer common origin from equal outcomes."""
    clusters = []
    for row in history:
        joined = {row["origin"], *row.get("lineage", [])}
        other = []
        for cluster in clusters:
            if cluster & joined:
                joined.update(cluster)
            else:
                other.append(cluster)
        clusters = [*other, joined]
    return {item: min(cluster) for cluster in clusters for item in cluster}


def assess(hypotheses, history):
    """Pool observations by proposition, then apply approved implications in their own direction."""
    roots = origins(history)
    observations = defaultdict(lambda: defaultdict(set))
    result = []
    for item in history:
        if (item.get("approval") and item["finding"] != "unknown"
                and any(link in {"necessary", "sufficient", "equivalent"} for link in item["links"])):
            observations[item["test_id"]][item["finding"]].add(roots[item["origin"]])

    for i, text in enumerate(hypotheses):
        pro, con, required, satisfied, conflicts = set(), set(), set(), set(), set()
        necessary, sufficient, leads = defaultdict(set), defaultdict(set), []
        for item in history:
            prediction = item["probe"]["expect"][i]
            link = item["links"][i] if item.get("approval") else "lead"
            if item.get("approval"):
                required.update(item["required"][i])
            if prediction == "unknown" or link in {"lead", "association"}:
                leads.append({"kind": link, "finding": item["finding"], "expected": prediction})
                continue
            key = item["test_id"]
            if link in {"necessary", "equivalent"}:
                necessary[key].add(prediction)
            if link in {"sufficient", "equivalent"}:
                sufficient[key].add(prediction)
        for key in necessary.keys() | sufficient.keys():
            findings = observations[key]
            if len(findings) > 1 or len(necessary[key]) > 1:
                conflicts.add(key)
            for observed, sources in findings.items():
                if observed in sufficient[key]:
                    pro.update(sources)
                if necessary[key]:
                    if observed not in necessary[key]:
                        con.update(sources)
                    if key not in conflicts:
                        satisfied.add(key)
        missing = required - satisfied
        status = ("conflict" if conflicts or (pro and con) else "contradicted" if con else
                  "supported" if pro and not missing else "unresolved")
        result.append({"text": text, "status": status, "for": sorted(pro), "against": sorted(con),
                       "pending": len(missing), "unresolved": sorted(missing), "conflicts": sorted(conflicts),
                       "checked_necessary": len(satisfied), "leads": leads})
    return result


def obligations(plan, review, approval, ids):
    """Pre-register necessary tests, including those still waiting to be executed."""
    required = [[] for _ in plan.hypotheses]
    links = [["lead"] * len(plan.hypotheses) for _ in plan.tests]
    if review:
        require(approval and len(review) == len(plan.tests), "prediction_scope", "须逐项核对本轮实际预测。")
        for j, roles in enumerate(review):
            check = plan.tests[j]
            require(len(roles) == len(plan.hypotheses), "prediction_scope", "每条预测需与竞争解释一一对应。")
            for i, role in enumerate(roles):
                require(role in {"lead", "association", "necessary", "sufficient", "equivalent"},
                        "prediction_scope", "无法识别确认的推论方向。")
                if role in {"necessary", "sufficient", "equivalent"}:
                    require(check.expect[i] != "unknown", "unknown_implication", "预测内容未知，不能指定必要或充分关系。")
                if role in {"necessary", "equivalent"}:
                    required[i].append(ids[j])
            links[j] = roles
    return links, required


def next_probe(probes, verdict, committed=(), register=None, *, trace=None):
    """Prioritize separating live alternatives, then challenge the leading explanation."""
    live = [i for i, v in enumerate(verdict) if v["status"] != "contradicted"]
    if committed:
        live = list(range(len(verdict)))

    def score(probe):
        pred = probe.expect
        contrast = sum({pred[i], pred[j]} == {"yes", "no"} for i, j in combinations(live, 2))
        challenge = sum(pred[i] != "unknown" and bool(verdict[i]["for"]) for i in live)
        active = sum(pred[i] != "unknown" for i in live)
        key = register(probe) if register else None
        outstanding = sum(key in v.get("unresolved", ()) or key in v.get("conflicts", ()) for v in verdict)
        return probe in committed, outstanding, contrast, challenge, active

    scores = [score(p) for p in probes]
    if trace is not None:
        trace.update(live=live, scores=[dict(committed=c, outstanding=o, contrasts=d, challenge=h, active=a)
                                       for c, o, d, h, a in scores])
    # Original candidate order breaks equal scores, including after earlier removals.
    choices = [i for i, rank in enumerate(scores) if rank[-1]]
    if choices:
        selected = max(choices, key=scores.__getitem__)
        return probes[selected], [verdict[i]["text"] for i in live], scores[selected][2]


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
