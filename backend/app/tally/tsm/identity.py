"""Business slots survive only an approved one-to-one correspondence.

A column, its storage type, a display label and a study are never equality
witnesses. Older definitions have release-local slots until reviewed.
"""
from . import predicates
from ..contracts import digest, exact, require
from ..v2_contracts.phase3_planning import MetricDagBundle
from ..v2_contracts.tse_plan import ExecutionRequestV2
from ..v2_contracts.tsm_ir import DefinitionGraph, RuleLayer
from .metrics import verified_bundle


def execution_coordinates(graph: DefinitionGraph, request: ExecutionRequestV2, side: str) -> dict:
    """Wire fields to seal at dispatch. Display and presentation limits do not change the population."""
    wire = request.wire()
    period = wire["reference_period"] if side == "reference" else wire["period"]
    require(period and side in ("target", "reference", "trial"), "missing_period", "缺少获准的执行期间。")
    return {**{k: wire[k] for k in ("release_id", "purpose", "scope_filters", "as_of", "groups")},
            "side": side, "period": period, "graph_fingerprint": digest(graph.wire())}


def layer_semantics(layer: RuleLayer) -> dict:
    """Only explicit override edges affect precedence. Their order is immaterial."""
    return {**layer.model_dump(mode="json", exclude={"provenance_ref", "priority"}),
            "overrides": sorted(layer.overrides)}


def executable_identity(graph: DefinitionGraph, *, bundle: MetricDagBundle | None = None) -> str:
    """C10 rule identity. The full graph seal above still authenticates each release.

    A new label, approval or glossary revision cannot produce a different
    observation. Snapshot pins belong to C10's input axis, mappings to its rule axis.
    """
    # Formula pins commit to the entire child definition or its manifest,
    # including all further pins. Resolution order and reuse are immaterial.
    if bundle is not None:
        verified_bundle(graph, bundle)
    logical = meaning(graph)
    rule = {k: logical[k] for k in ("facts", "operands", "formulas", "output", "unit", "evaluation_scope", "numeric")}
    rule["terms"] = logical["glossary"]["terms"]
    rule["rule_layers"] = [layer_semantics(layer) for layer in sorted(graph.rule_layers, key=lambda r: r.layer_id)]
    rule["binding"] = graph.binding.model_dump(
        mode="json", include={"calendar", "facts", "relations", "workflow"},
        exclude={"facts": {"__all__": {"snapshot_id", "effective_view_proof", "allow_views"}},
                 "relations": {"__all__": {"snapshot_id"}}},
    )
    # digest sorts mapping keys (including edge IDs). A composite equality
    # is a conjunction of matched pairs, not two independently sorted lists.
    for relation in rule["binding"]["relations"].values():
        relation["join_keys"].sort()
    return digest(rule)


def version_domain(graph: DefinitionGraph):
    """Stable business coordinates needed to apply two rules to the same governed inputs."""
    def term(key):
        item = graph.glossary.terms[key]
        return key, item.kind, item.value_kind, item.unit
    return (graph.object_id, graph.space_id, graph.unit, graph.display_format, graph.policy.compare,
            graph.policy.unequal_months, graph.numeric, graph.binding.calendar,
            {k: (term(f.day_term), [term(v) for v in f.grain_terms]) for k, f in graph.facts.items()})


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
    if isinstance(d, DefinitionGraph):
        # The graph itself is authoritative. Never substitute business wording
        # or a storage spelling for a logical term or a predicate occurrence.
        return d.model_dump(mode="json", exclude={
            "name": True, "aliases": True, "owner": True, "binding": True, "provenance": True,
            "glossary": {"terms": {"__all__": {"display_name", "business_meaning", "codebook"}}},
            **{key: {"__all__": {"label"}} for key in ("facts", "operands", "formulas")},
        })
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
    if isinstance(d, DefinitionGraph):
        return {"definition": meaning(d), "binding": {"mapping": d.binding.wire(), "contracts": contracts},
                "evidence": {"provenance": digest(d.provenance)},
                "presentation": {"name": d.name, "aliases": d.aliases,
                                 "terms": {k: [term.display_name, term.codebook]
                                           for k, term in d.glossary.terms.items()}}}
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
    if isinstance(before, DefinitionGraph) or isinstance(after, DefinitionGraph):
        require(isinstance(before, DefinitionGraph) and isinstance(after, DefinitionGraph)
                and version_domain(before) == version_domain(after),
                "non_comparable", "统计身份、粒度、时间、单位或数值策略已经改变。")
        for role in roles:
            terms = [g.glossary.terms.get(role) for g in (before, after)]
            require(all(t and t.kind == "dimension" for t in terms)
                    and terms[0].value_kind == terms[1].value_kind and terms[0].unit == terms[1].unit,
                    "role_drift", "原问题角色或成员域已变更。")
        return sorted(key for key in a if a[key] != b[key])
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
