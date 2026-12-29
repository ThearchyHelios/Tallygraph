"""Read-only legacy import. The original manifest remains the replay authority.

A historical approval never counts as new L2/L3 evidence. The translated graph is
a draft, with the original release, binding and fingerprint retained by the wrapper.
"""
from __future__ import annotations

from copy import deepcopy

from ..contracts import FORMAT, Json, Refusal, digest, require
from ..v2_contracts.tsm_ir import (
    AnalysisPolicyV2, BusinessGlossary, DefinitionGraph, EvaluationScope, FactBindingV2, FactSpec,
    FormulaNode, GlossaryTerm, OperandSpec, PhysicalBindingV2, PredicateExpr, PredicateLeaf,
    ReleaseWrapperV2, WorkflowBindingV2,
)
from .binding import Definition, Tables, Workflow
from .graph import FORMAT as SCOPED_FORMAT, Scoped
from .identity import slots
from .ir import _connect, compile_proposal
from .knowledge import Proposal


def _policy(d: Definition) -> AnalysisPolicyV2:
    m = d.model
    return AnalysisPolicyV2(**m.policy.model_dump(exclude={"allow_binary_float", "unequal_months", "ratio"}),
                            unequal_months=m.policy.unequal_months, ratio=m.ratio)


def _scoped(d: Scoped) -> DefinitionGraph:
    pg, m, b = d.program, d.model, d.binding
    refs = slots(pg)
    roles = {col: role for role, col in pg.roles.items()}
    ids = {col: "t_" + digest(slot)[:24] for col, slot in refs.items()} | roles
    # The program, not its placeholder SUM measures, decides conditional COUNTs.
    types = {c: v.kind for c, v in pg.domains.items()}
    physical = {c: v.physical for c, v in pg.domains.items()}
    if not types:
        # Pre-typed programs retain a replay-only manifest. Use the declared
        # aggregation and literal domains for the descriptive projection.
        for col in pg.rule.columns() | set(roles) | set(pg.fact.keys) | {pg.fact.day}:
            physical[col] = "TEXT"
        for part in pg.rule.inputs().values():
            if part.field:
                types[part.field] = "number"
        for rows in [pg.rule.population, *(v.where for v in pg.rule.inputs().values())]:
            for row in rows:
                for atom in row:
                    if atom.values and type(atom.values[0]) in (int, bool):
                        types[atom.field] = "boolean" if type(atom.values[0]) is bool else "number"
    proposal = Proposal(name=m.name, unit=m.unit, fact=pg.fact, axes={c: m.dimensions[k].label for c, k in roles.items()},
                        types=types, variants=[pg.rule])
    tables = {pg.fact.table: {**pg.sources[pg.fact.table].wire(), "columns": physical}}
    graph = compile_proposal(proposal, tables=tables, object_id=m.object_id, owner=m.owner, term_ids=ids,
                             space_id=b.space_id, calendar=b.calendar, binding_key=b.key, readers=b.readers,
                             reader_groups=b.reader_groups, uses=b.uses, policy=_policy(d),
                             provenance={"legacy_format": SCOPED_FORMAT, "replay_only": True})
    graph.aliases = list(m.aliases)
    graph.digits = m.digits
    graph.display_format = m.format
    for col, role in roles.items():
        graph.glossary.terms[role].display_name = m.dimensions[role].label
    if not pg.domains:
        graph.binding.facts["base"].physical_types = {}
    return DefinitionGraph.model_validate(graph.wire())


def _manual(d: Definition) -> DefinitionGraph:
    m, b = d.model, d.binding
    terms = {key: GlossaryTerm(term_id=key, display_name=v.label, kind="dimension", value_kind="code")
             for key, v in m.dimensions.items()}
    facts, links, operands, formulas = {}, {}, {}, {}
    workflow = None
    if m.scalar:
        path = next(p for p in b.implementations if isinstance(p, Workflow))
        # Short historical manifest references are not digests. Only the
        # original envelope can replay such a workflow.
        if 16 <= len(path.manifest) <= 128:
            workflow = WorkflowBindingV2(
                workflow_id=path.workflow_id, publication_event_id=path.publication_id, graph_version=path.version,
                manifest_digest=path.manifest, output_name=m.output, start_input=path.start_input,
                end_input=path.end_input, end_inclusive=path.end_inclusive, fixed_inputs=path.inputs,
                filter_inputs=path.filters,
            )
    else:
        path = next((p for p in b.implementations if isinstance(p, Tables)), None)
        require(path, "legacy_binding", "旧版口径缺少可解码的事实绑定。")
        for i, (fid, fact) in enumerate(m.facts.items(), 1):
            link = path.facts[fid]
            columns = {k: role.column for k, role in link.roles.items() if role.column}
            for key, role in link.roles.items():
                for entry in role.mapping:
                    terms[key].codebook[entry.member_id] = entry.label

            def register(key, column, label, kind, value_kind, unit=""):
                if key in terms:
                    key = "t_" + digest([fid, key, kind])[:24]
                require(key not in terms, "term_collision", "历史词条标识重复。")
                terms[key] = GlossaryTerm(term_id=key, display_name=label, kind=kind,
                                          value_kind=value_kind, unit=unit)
                columns[key] = column
                return key

            day = register(f"day_{i}", link.date_column, "业务日", "date", "date")
            grain = [register(f"key_{i}_{j}", col, f"业务键 {j}", "identity", "identity")
                     for j, col in enumerate(link.key, 1)]
            if not grain:
                # A rows/effective_view binding has no uniqueness claim. Describe
                # the row grain without manufacturing an identity or a new column.
                grain = [register(f"row_{i}", link.date_column, "来源行所属日", "date", "date")]
            for j, (key, measure) in enumerate(m.measures.items(), 1):
                if measure.fact != fid:
                    continue
                term = None
                if measure.state != "count":
                    # Imported metric labels can be SQL expressions. They are
                    # historical evidence, never an approved public vocabulary.
                    label = f"计量项 {j}" if path.native_metric or measure.label == link.fields[key] else measure.label
                    term = register(key, link.fields[key], label, "measure",
                                    "identity" if measure.state == "distinct" else "number", measure.unit)
                operands[key] = OperandSpec(
                    operand_id=key, label=measure.label, fact_id=fid, op=measure.state, measure_term=term,
                    unit=measure.unit, missing=measure.missing, domain=measure.domain,
                )
            conditions = []
            for key, members in fact.population.items():
                if key not in columns:
                    role = link.roles[key]
                    require(role.fixed in members, "legacy_scope", "旧版派生角色需按原件重放。")
                    continue
                conditions.append(PredicateExpr(op="leaf", leaf=PredicateLeaf(term_id=key, op="in", values=members)))
            for j, predicate in enumerate(link.predicates, 1):
                values = predicate.values
                numeric = values and not isinstance(values[0], str)
                term = register(f"condition_{i}_{j}", predicate.column, f"条件项 {j}", "attribute",
                                "number" if numeric else "text")
                conditions.append(PredicateExpr(op="leaf", leaf=PredicateLeaf(
                    term_id=term, op=predicate.op, values=[int(v) if isinstance(v, bool) else v for v in values])))
            facts[fid] = FactSpec(fact_id=fid, label=fact.label, grain_terms=grain, day_term=day,
                                  missing_group=fact.missing_group, revision_mode=fact.revision,
                                  population=_connect("all", conditions))
            links[fid] = FactBindingV2(
                fact_id=fid, source_id=link.source_id, table=link.table, snapshot_id=link.snapshot_id,
                day_column=link.date_column, day_kind=link.date_kind, term_columns=columns,
                revision_column=link.revision, cancelled_column=link.cancelled, known_at_column=link.known_at,
                effective_view_proof=link.proof[:300],
            )
        formulas = {key: FormulaNode(node_id=key, constant_value=node.value, **node.model_dump(exclude={"value"}))
                    for key, node in m.formulas.items()}
    return DefinitionGraph(
        lifecycle="draft_explore", object_id=m.object_id, name=m.name, aliases=m.aliases, owner=m.owner,
        space_id=b.space_id, unit=m.unit, display_format=m.format, digits=m.digits, scalar_only=m.scalar,
        glossary=BusinessGlossary(terms=terms), evaluation_scope=EvaluationScope(calendar_zone=b.calendar.zone),
        facts=facts, operands=operands, formulas=formulas, output=m.output, policy=_policy(d),
        binding=PhysicalBindingV2(key=b.key, calendar=b.calendar, facts=links, workflow=workflow,
                                  readers=b.readers, reader_groups=b.reader_groups, uses=b.uses, basis=b.basis),
        provenance={"legacy_format": FORMAT, "replay_only": True},
    )


class LegacyDecoder:
    """Accept raw definitions, manifests or release rows serialized as JSON."""

    @staticmethod
    def _parts(payload: Json):
        manifest = payload.get("manifest", payload)
        raw = manifest.get("definition", manifest)
        kind = manifest.get("format", raw.get("format", SCOPED_FORMAT if "program" in raw else FORMAT))
        require(kind in (FORMAT, SCOPED_FORMAT) and ("program" in raw) == (kind == SCOPED_FORMAT)
                and raw.get("format", kind) == kind, "legacy_format", "历史口径的载荷与格式不匹配。")
        if "definition" not in manifest:
            raw = {k: v for k, v in raw.items() if k not in ("release_id", "version", "fingerprint", "space_id")}
        data = {k: v for k, v in raw.items() if k != "format"}
        return manifest, kind, (Scoped if kind == SCOPED_FORMAT else Definition).model_validate(data)

    def can_decode(self, payload: Json) -> bool:
        try:
            self._parts(payload)
            return True
        except (Refusal, ValueError, TypeError, AttributeError):
            return False

    def to_definition_graph(self, payload: Json) -> DefinitionGraph:
        _, _, definition = self._parts(payload)
        return _scoped(definition) if isinstance(definition, Scoped) else _manual(definition)

    def decode(self, payload: Json, *, release_id: str | None = None, version: int | None = None,
               fingerprint: str | None = None) -> ReleaseWrapperV2:
        manifest, kind, d = self._parts(payload)
        graph = _scoped(d) if isinstance(d, Scoped) else _manual(d)
        original = fingerprint or payload.get("fingerprint") or manifest.get("fingerprint") or digest(manifest)
        return ReleaseWrapperV2(
            release_id=release_id or manifest.get("release_id") or payload.get("id") or graph.object_id,
            space_id=graph.space_id, version=version or manifest.get("version", 1), definition=graph,
            fingerprint=original, legacy_format=kind, legacy_fingerprint=original, legacy_manifest=deepcopy(manifest),
        )
