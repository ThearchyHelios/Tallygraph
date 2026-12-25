"""Lower a host-approved scoped expression to the existing reduction and formula kernels."""
from __future__ import annotations

from pydantic import Field

from ..contracts import Contract, Json, Key, Member, digest, require
from .binding import BindingRevision, Column, Definition, FactBinding, Role, TableRef, Tables
from .knowledge import Interpretation, Proposal, Relation
from .model import Dimension, Fact, Formula, Measure, ModelRevision, Policy

FORMAT = "tallygraph/scoped-1"


class Program(Contract):
    rule: Interpretation
    fact: Relation
    roster: Relation | None
    sources: dict[Member, TableRef]
    roles: dict[Key, Column]
    study: Member
    revision: int
    evidence: Json = Field(default_factory=dict)

    def links(self) -> dict[str, FactBinding]:
        result = {}
        for key, rel in (("base", self.fact), ("expected", self.roster)):
            if rel:
                names = sorted(self.rule.columns() | set(self.roles.values())) if key == "base" else []
                result[key] = FactBinding(**self.sources[rel.table].wire(), date_column=rel.day, key=rel.keys,
                                          fields={f"c{i}": n for i, n in enumerate(names)})
        return result


class Scoped(Definition):
    program: Program


def decode(data: Json) -> Definition:
    return (Scoped if "program" in data else Definition).model_validate(data)


def compile_rule(task, index: int, owner: str, *, review=None, readers=()) -> Scoped:
    state = task.state
    require(state.get("proposal"), "no_candidate", "请先回答建模问题。")
    proposal = Proposal.model_validate(state["proposal"])
    require(0 <= index < len(proposal.variants), "invalid_choice", "请确认候选版本。")
    rule = proposal.variants[index]
    roles = {"d_" + digest(col)[:16]: col for col in proposal.axes}
    dimensions = {k: Dimension(label=proposal.axes[col], entity=k, role=k) for k, col in roles.items()}
    sources = {}
    for rel in (proposal.fact, proposal.roster):
        if rel:
            asset = state["tables"][rel.table]
            sources[rel.table] = TableRef(**{k: asset[k] for k in TableRef.model_fields})
    program = Program(rule=rule, fact=proposal.fact, roster=proposal.roster, sources=sources,
                      roles=roles, study=task.id, revision=task.revision, evidence=review or {})
    ratio = bool(rule.right)
    percent = ratio and proposal.unit == "%"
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
        policy=Policy(compare="percentage_points" if percent else "difference",
                      allowed=["C01", "C02", "C03", "C04", "C06" if ratio else "C05", "C09"]))
    # Standard binding remains available for capability and role checks. Only Program.links
    # is executable for this format, including all predicate and coverage dependencies.
    link = program.links()["base"].model_copy(update={
        "fields": fields, "roles": {k: Role(column=c) for k, c in roles.items()}})
    path = Tables(facts={"base": link}, consistency_basis=(review or {}).get("basis", ""))
    binding = BindingRevision(basis=(review or {}).get("basis", "未审核试算")[:180],
                              implementations=[path], readers=list(readers),
                              uses=["explore", "workflow", "investigation", "restate"])
    return Scoped(program=program, model=model, binding=binding)
