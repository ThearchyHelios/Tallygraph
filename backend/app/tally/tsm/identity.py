"""Business slots survive only an approved one-to-one correspondence.

A column, its storage type, a display label and a study are never equality
witnesses. Older definitions have release-local slots until reviewed.
"""
from . import predicates
from ..contracts import digest, exact, require


def slots(program):
    if program.slots:
        return program.slots
    return {col: digest([program.study, "legacy", col]) for col in program.domains}


def inherit(old, domains, mapping):
    require(mapping is not None and set(mapping) == set(domains), "identity_review",
            "请确认各项业务含义和成员相等规则是否沿用，变更项请选择新含义。")
    refs = slots(old)
    selected = [v for v in mapping.values() if v is not None]
    require(len(set(selected)) == len(selected) and set(selected) <= refs.keys(),
            "identity_mapping", "只能一对一沿用已确认的业务身份。")
    return {k: refs[v] for k, v in mapping.items() if v is not None}


def predicate(atom, domain, slot):
    op = {"eq": "in", "ne": "not_in"}.get(atom.op, atom.op)
    values = predicates.literals(atom, domain)
    def canonical(v):
        if domain.kind == "number":
            return exact(v)
        return v.isoformat() if domain.kind == "date" else v
    return (slot, domain.kind, op, tuple(sorted({canonical(v) for v in values})))


def meaning(d):
    p, m = d.program, d.model
    refs = slots(p)
    if not p.domains:
        return {"legacy": digest(p.wire())}

    def expression(terms):
        return [[list(atom[:3]) + [list(atom[3])] for atom in branch] for branch in sorted({
            tuple(sorted({predicate(a, p.domains[a.field], refs[a.field]) for a in group}))
            for group in terms})]

    return {"object": m.object_id, "unit": m.unit, "format": m.format, "compare": m.policy.compare,
            "time": [refs[p.fact.day], d.binding.calendar.wire(), d.binding.valid.wire() if d.binding.valid else None,
                     p.fact.date_kind, p.roster.date_kind if p.roster else None],
            "grain": [refs[k] for k in p.fact.keys], "control": "independent_day_keys" if p.roster else None,
            "types": {refs[k]: v.kind for k, v in p.domains.items()},
            "roles": {refs[k]: m.dimensions[r].membership for r, k in p.roles.items()},
            "population": expression(p.rule.population),
            "inputs": {key: [v.op, refs.get(v.field), expression(v.where)] for key, v in p.rule.inputs().items()},
            "output": m.output, "formula": {k: [v.op, v.inputs] for k, v in m.formulas.items()}}


def projections(d, contracts):
    p, b = d.program, d.binding
    return {"definition": meaning(d),
            "binding": {"slots": slots(p), "fact": p.fact.wire(), "control": p.roster.wire() if p.roster else None,
                        "storage": [{k: v.physical for k, v in x.items()} for x in (p.domains, p.control)],
                        "sources": {k: src.wire() for k, src in p.sources.items()}, "contracts": contracts,
                        "access": [b.space_id, b.key, sorted(b.readers), sorted(b.uses)]},
            "evidence": {"study": p.study, "revision": p.revision, "review": digest(p.evidence),
                         "quote": p.rule.quote, "explanation": p.rule.meaning},
            "presentation": {"name": d.model.name,
                             "labels": {k: dim.label for k, dim in d.model.dimensions.items()}}}


def restatement(before, after, roles):
    a, b = meaning(before), meaning(after)
    require("legacy" not in a and "legacy" not in b, "legacy_scope", "旧版缺少可核对的字段身份，请重新问数。")
    for key in ("object", "unit", "format", "time", "grain", "control", "compare", "output", "formula"):
        require(a[key] == b[key], "non_comparable", "统计身份、时间、单位或计算形态已经改变，请重新问数。", field=key)
    shared = a["types"].keys() & b["types"].keys()
    require(all(a["types"][k] == b["types"][k] for k in shared),
            "member_semantics", "字段类型或成员相等规则已改变，不能直接重用旧问题。")
    for role in roles:
        def axis(p):
            return slots(p).get(p.roles.get(role))
        slot = axis(before.program)
        require(slot and slot == axis(after.program) and a["roles"][slot] == b["roles"][slot],
                "role_drift", "原问题使用的业务角色、成员域或分区关系已改变，请重新选择。")
    return sorted(key for key in a if a[key] != b[key])
