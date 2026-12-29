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
    proposal = Proposal(name=m.name, unit=m.unit, fact=pg.fact,
                        axes={c: f"维度#{i}" for i, c in enumerate(sorted(roles), 1)},
                        types=types, variants=[pg.rule])
    tables = {pg.fact.table: {**pg.sources[pg.fact.table].wire(), "columns": physical}}
    graph = compile_proposal(proposal, tables=tables, object_id=m.object_id, owner=m.owner, term_ids=ids,
                             space_id=b.space_id, calendar=b.calendar, binding_key=b.key, readers=b.readers,
                             reader_groups=b.reader_groups, uses=b.uses, policy=_policy(d), display_format=m.format,
                             provenance={"legacy_format": SCOPED_FORMAT, "replay_only": True})
    graph.aliases = list(m.aliases)
    graph.digits = m.digits
    if not pg.domains:
        graph.binding.facts["base"].physical_types = {}
    return DefinitionGraph.model_validate(graph.wire())


def _manual(d: Definition) -> DefinitionGraph:
    m, b = d.model, d.binding
    # Historical labels, including mapping labels, may be SQL fragments or
    # physical identifiers. Only a separately approved glossary may name them.
    terms = {key: GlossaryTerm(term_id=key, display_name=f"维度#{i}", kind="dimension", value_kind="code")
             for i, key in enumerate(sorted(m.dimensions), 1)}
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
        for i, (fid, fact) in enumerate(sorted(m.facts.items()), 1):
            link = path.facts[fid]
            columns = {k: role.column for k, role in link.roles.items() if role.column}

            def register(key, column, label, kind, value_kind):
                if key in terms:
                    key = "t_" + digest([fid, key, kind])[:24]
                require(key not in terms, "term_collision", "历史词条标识重复。")
                terms[key] = GlossaryTerm(term_id=key, display_name=label, kind=kind, value_kind=value_kind)
                columns[key] = column
                return key

            day = register(f"day_{i}", link.date_column, "业务日", "date", "date")
            grain = [register(f"key_{i}_{j}", col, f"业务键 {j}", "identity", "identity")
                     for j, col in enumerate(link.key, 1)]
            if not grain:
                # A rows/effective_view binding has no uniqueness claim. Describe
                # the row grain without manufacturing an identity or a new column.
                grain = [register(f"row_{i}", link.date_column, "来源行所属日", "date", "date")]
            for j, (key, measure) in enumerate(sorted(m.measures.items()), 1):
                if measure.fact != fid:
                    continue
                term = None
                if measure.state != "count":
                    # Preserve the unit on the typed operand for equality checks.
                    # Historical text is not an approved glossary unit.
                    term = register(key, link.fields[key], f"字段#{j}", "measure",
                                    "identity" if measure.state == "distinct" else "number")
                operands[key] = OperandSpec(
                    operand_id=key, label=f"计量项#{j}", fact_id=fid, op=measure.state, measure_term=term,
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
                # Source predicates choose text vs numeric comparison per literal.
                # V2 does not have lexical ordering or a mixed per-literal domain.
                text = {isinstance(v, str) for v in values}
                require(len(text) <= 1 and not (True in text and predicate.op in ("gt", "ge", "lt", "le")),
                        "manifest_only", "历史源条件需按原始清单回放，无法无损转换为统一谓词。")
                numeric = values and not isinstance(values[0], str)
                term = register(f"condition_{i}_{j}", predicate.column, f"条件项 {j}", "attribute",
                                "number" if numeric else "text")
                conditions.append(PredicateExpr(op="leaf", leaf=PredicateLeaf(
                    term_id=term, op=predicate.op, values=[int(v) if isinstance(v, bool) else v for v in values])))
            facts[fid] = FactSpec(fact_id=fid, label=f"事实#{i}", grain_terms=grain, day_term=day,
                                  missing_group=fact.missing_group, revision_mode=fact.revision,
                                  population=_connect("all", conditions))
            links[fid] = FactBindingV2(
                fact_id=fid, source_id=link.source_id, table=link.table, snapshot_id=link.snapshot_id,
                day_column=link.date_column, day_kind=link.date_kind, term_columns=columns,
                revision_column=link.revision, cancelled_column=link.cancelled, known_at_column=link.known_at,
                effective_view_proof=link.proof[:300],
            )
        formulas = {key: FormulaNode(node_id=key, label=f"计算项#{i}", constant_value=node.value,
                                     **node.model_dump(exclude={"value", "label"}))
                    for i, (key, node) in enumerate(sorted(m.formulas.items()), 1)}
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
    def _parts(manifest: Json):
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
            self.decode(payload)
            return True
        except (Refusal, ValueError, TypeError, AttributeError, KeyError, StopIteration):
            return False

    def to_definition_graph(self, payload: Json) -> DefinitionGraph:
        return self.decode(payload).definition

    def decode(self, payload: Json, *, release_id: str | None = None, version: int | None = None,
               fingerprint: str | None = None) -> ReleaseWrapperV2:
        # Hash the original JSON, before validation fills defaults or changes
        # spelling. A flat envelope carries its seal outside the hashed body.
        if "manifest" in payload:
            manifest = payload["manifest"]
            require(isinstance(manifest, dict) and "fingerprint" in payload and all(
                outer in payload and inner in manifest and payload[outer] == manifest[inner]
                for outer, inner in (("id", "release_id"), ("family", "family"), ("version", "version"))),
                "manifest_mismatch", "历史发布行与清单身份不符。")
        else:
            manifest = {k: v for k, v in payload.items() if k != "fingerprint"}
        original = digest(manifest)
        require(all(obj.get("fingerprint", original) == original for obj in (payload, manifest))
                and (fingerprint is None or fingerprint == original),
                "manifest_mismatch", "历史发布指纹与原始清单不符。")
        require((release_id is None or manifest.get("release_id", release_id) == release_id)
                and (version is None or manifest.get("version", version) == version),
                "manifest_mismatch", "不可覆盖历史清单中的发布身份。")
        manifest, kind, d = self._parts(manifest)
        graph = _scoped(d) if isinstance(d, Scoped) else _manual(d)
        return ReleaseWrapperV2(
            release_id=manifest.get("release_id", release_id if release_id is not None else graph.object_id),
            space_id=graph.space_id, version=manifest.get("version", version if version is not None else 1),
            definition=graph,
            fingerprint=original, legacy_format=kind, legacy_fingerprint=original, legacy_manifest=deepcopy(manifest),
        )
