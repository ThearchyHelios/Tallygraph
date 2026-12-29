"""Lower a host-approved scoped expression to the existing reduction and formula kernels."""
from __future__ import annotations

from pydantic import Field, model_validator

from ..contracts import Contract, Json, Key, Member, digest, require
from ..v2_contracts.tsm_ir import FORMAT_V2, DefinitionGraph
from .binding import BindingRevision, Calendar, Column, DayBinding, Definition, FactBinding, Role, TableRef, Tables
from .knowledge import Interpretation, Proposal, Relation
from . import predicates
from .model import Dimension, Fact, Formula, Measure, ModelRevision, Policy

FORMAT = "tallygraph/scoped-2"


class Program(Contract):
    rule: Interpretation
    fact: Relation
    roster: Relation | None
    sources: dict[Member, TableRef]
    roles: dict[Key, Column]
    slots: dict[Column, Member] = Field(default_factory=dict, exclude_if=lambda x: not x)
    study: Member
    revision: int
    domains: dict[str, predicates.Domain] = Field(default_factory=dict, exclude_if=lambda x: not x)
    control: dict[str, predicates.Domain] = Field(default_factory=dict, exclude_if=lambda x: not x)
    evidence: Json = Field(default_factory=dict)

    def links(self, axes=None) -> dict[str, FactBinding]:
        result = {}
        for key, rel in (("base", self.fact), ("expected", self.roster)):
            if rel:
                projected = {self.roles[r] for r in (self.roles if axes is None else axes)}
                names = sorted(self.rule.columns() | projected) if key == "base" else []
                types = self.domains if key == "base" else self.control
                link = DayBinding(**self.sources[rel.table].wire(), date_column=rel.day, date_kind=rel.date_kind,
                                  key=rel.keys, fields={f"c{i}": n for i, n in enumerate(names)})
                link._physical = {k: v.physical for k, v in types.items()}
                if rel.date_kind != "business_date":
                    clock = types.get(rel.day)
                    require(clock and clock.date_kind == rel.date_kind and clock.calendar,
                            "clock_required", "归期转换未与日期字段绑定。")
                    link._calendar = clock.calendar
                result[key] = link
        return result


class Scoped(Definition):
    program: Program

    @model_validator(mode="after")
    def bound_clock(self):
        p = self.program
        for rel, types in ((p.fact, p.domains), (p.roster, p.control)):
            if rel and rel.date_kind != "business_date":
                clock = types.get(rel.day)
                if (not clock or clock.kind != "date" or clock.date_kind != rel.date_kind
                        or clock.calendar != self.binding.calendar or "zone" not in self.binding.calendar.model_fields_set):
                    raise ValueError("业务日历与时间戳字段的转换声明不符。")
        return self


def decode(data: Json) -> Definition | DefinitionGraph:
    if data.get("format") == FORMAT_V2:
        from .ir import compile_authoring
        return compile_authoring(data)
    return (Scoped if "program" in data else Definition).model_validate(data)


def type_rule(proposal, rule, tables, *, calendar=None, numeric=None):
    relation = proposal.fact
    schema = tables[relation.table]["columns"]
    names = rule.columns() | proposal.axes.keys() | {relation.day, *relation.keys}
    require(proposal.types.keys() <= schema.keys(), "unknown_type", "类型声明须引用已授权事实列。")
    domains = {}
    for field in sorted(names):
        fixed = "date" if field == relation.day else "identity" if field in relation.keys else None
        kind = proposal.types.get(field)
        require(not fixed or not kind or kind == fixed, "identity_type", "日期与身份角色不可被其他类型覆盖。")
        domains[field] = predicates.domain(schema[field], fixed or kind, calendar=calendar, numeric=numeric,
                                           date_kind=relation.date_kind if field == relation.day else "business_date")
    for term in rule.inputs().values():
        if term.field:
            require(domains[term.field].kind == "number", "measure_type",
                    f"{term.field} 的求和需要明确数值类型。十进制文本须在 types 声明 number 并审核。")
    for branches in [rule.population, *(part.where for part in rule.inputs().values())]:
        for branch in branches:
            for atom in branch:
                predicates.literals(atom, domains[atom.field])
    control = {}
    if link := proposal.roster:
        schema = tables[link.table]["columns"]
        for field in (*link.keys, link.day):
            control[field] = predicates.domain(schema[field], "date" if field == link.day else "identity",
                                               calendar=calendar,
                                               date_kind=link.date_kind if field == link.day else "business_date")
    return domains, control


def compile_rule(task, index: int, owner: str, *, review=None, readers=(), inherited=None) -> Scoped:
    """Compatibility projection for the scoped-2 host and historical seals.

    New authoring uses ir.compile_proposal and AnalysisPolicyV2. Do not derive
    permissions for a new graph from this compatibility projection.
    """
    state = task.state
    require(state.get("proposal"), "no_candidate", "请先回答建模问题。")
    proposal = Proposal.model_validate(state["proposal"])
    require(0 <= index < len(proposal.variants), "invalid_choice", "请确认候选版本。")
    rule = proposal.variants[index]
    calendar = Calendar(zone=state["zone"]) if state.get("zone") else Calendar()
    domains, control = type_rule(proposal, rule, state["tables"], calendar=calendar)
    slots = {col: (inherited or {}).get(col, digest([task.id, task.revision, i]))
             for i, col in enumerate(sorted(domains))}
    roles = {"d_" + slots[col][:24]: col for col in proposal.axes}
    dimensions = {k: Dimension(label=proposal.axes[col], entity=k, role=k) for k, col in roles.items()}
    sources = {}
    for rel in (proposal.fact, proposal.roster):
        if rel:
            asset = state["tables"][rel.table]
            sources[rel.table] = TableRef(**{k: asset[k] for k in TableRef.model_fields})
    program = Program(slots=slots, domains=domains, control=control, rule=rule, fact=proposal.fact, roster=proposal.roster, sources=sources,
                      roles=roles, study=task.id, revision=task.revision, evidence=review or {})
    ratio = bool(rule.right)
    percent = ratio and proposal.unit == "%"
    # A formula, a joint grain and reviewed input bindings independently
    # qualify their operations. Never edit the policy of a decoded release.
    allowed = ["C01", "C02", "C03", "C04", "C06" if ratio else "C05"]
    if ratio:
        allowed.append("C07")
    if len(dimensions) >= 2:
        allowed.append("C08")
    allowed.append("C09")
    if review:
        allowed.append("C10")
    fields, measures = {}, {}
    for key, term in (("left", rule.left), ("right", rule.right)):
        if term:
            fields[key] = term.field or proposal.fact.keys[0]
            label = ("分母" if key == "right" else "分子") if ratio else proposal.name
            # Local inclusion, including conditional counts, is evaluated before reduction.
            measures[key] = Measure(label=label, fact="base", state="sum", unit="" if ratio else proposal.unit)
    model = ModelRevision(
        object_id=state["object"], owner=owner, name=proposal.name, description=rule.meaning,
        basis=rule.quote, population=rule.meaning, dimensions=dimensions, unit=proposal.unit,
        format="percent" if percent else "number", output="result" if ratio else "left",
        facts={"base": Fact(label=proposal.name, grain="业务日与业务键唯一", revision="unique", coverage="window")},
        measures=measures, formulas={"result": Formula(label=proposal.name, op="divide",
                                                       inputs=["left", "right"])} if ratio else {},
        policy=Policy(compare="percentage_points" if percent else "difference", allowed=allowed,
                      min_group_size=state.get("min_group_size", 1)))
    # Standard binding remains available for capability and role checks. Only Program.links
    # is executable for this format, including all predicate and coverage dependencies.
    link = program.links()["base"].model_copy(update={
        "fields": fields, "roles": {k: Role(column=c) for k, c in roles.items()}})
    path = Tables(facts={"base": link}, consistency_basis=(review or {}).get("basis", ""))
    binding = BindingRevision(calendar=calendar, space_id=state.get("space_id", "workspace"),
                              reader_groups=state.get("reader_groups", []),
                              basis=(review or {}).get("basis", "未审核试算")[:180],
                              implementations=[path], readers=list(readers),
                              uses=["explore", "workflow", "investigation", "restate"])
    return Scoped(program=program, model=model, binding=binding)
