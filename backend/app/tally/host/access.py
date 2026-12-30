"""Identity and current-use checks. Never trust a principal, purpose or source hash from a request."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

from pydantic import AfterValidator, AwareDatetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.auth import current_mode
from app.db.models import DataSource, SourceSnapshot
from app.db.models_tally import (
    TallyDependencyEdge, TallyEvent, TallyGrantGeneration, TallyHead, TallyLearningAction,
    TallyObligation, TallyRegistration, TallyRelease,
)

from ..contracts import Json, Refusal, digest, require
from ..tse.reader import domain, source_identity
from ..tsm.binding import Definition
from ..tsm.glossary import GlossaryRenderer
from ..tsm import graph
from ..tsm.capabilities import restriction
from ..v2_contracts.tsm_ir import BusinessGlossary, DefinitionGraph, GlossaryTerm, PredicateExpr

GLOSSARY_VERSION = "tally.business-glossary/2"


def checked_instant(value: datetime) -> datetime:
    """Preserve the signed offset, but require a UTC coordinate that can be serialized."""
    try:
        if value.utcoffset() is None:
            raise ValueError("知识时点必须携带时区。")
        value.astimezone(UTC)
    except (OverflowError, ValueError) as exc:
        raise ValueError("知识时点必须带时区并能转换为有效的 UTC 时间。") from exc
    return value


KnowledgeInstant = Annotated[AwareDatetime, AfterValidator(checked_instant)]


def logical_id(column):
    return "t_" + digest(column)[:16]


# These strings are business vocabulary, never SQL, connection strings or credentials.
_PRIVATE_TEXT = re.compile(
    r"(?<![a-z0-9])(?:select\s+\S|insert\s+into\b|delete\s+from\b|update\s+\S+\s+set\b|"
    r"(?:create|drop|alter|truncate)\s+(?:table|view|database)\b|[a-z][\w+.-]*://|"
    r"(?:passw(?:or)?d|pwd|(?:access[_ -]?)?token|(?:client[_ -]?)?secret|api[_ -]?key|authorization)"
    r"['\"]?\s*[:=]|bearer\s+\S)"
)


@dataclass(frozen=True)
class LogStatusLiteral:
    """Keep status values distinct from physical names when merging investigation vocabularies."""
    value: str


_WORD_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|\W|_|$)|[A-Z]?[a-z]+|\d+|[^\W\d_a-zA-Z]+")


def _canonical(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip().casefold()


def _words(raw: str) -> tuple[str, ...]:
    # Preserve camel-case and digit boundaries before folding case.
    return tuple(word.casefold() for word in _WORD_RE.findall(unicodedata.normalize("NFKC", raw)))


def _exact_only(value: str) -> bool:
    # Single characters and numbers are also common parts of IDs, subjects and dates.
    return len(value) <= 1 or value.isdigit()


def _status_rules(statuses):
    """Index complete values, punctuation-sensitive patterns and word sequences by length."""
    exact, patterns, sequences = set(), [], {}
    for raw in statuses:
        value = _canonical(raw)
        if not value:
            continue
        exact.add(value)
        if _exact_only(value):
            continue
        parts = re.findall(r"[a-z0-9]+", value)
        if len(parts) >= 2 and re.search(r"[_-]", value):
            patterns.append(re.compile(r"[_-]".join(re.escape(part) for part in parts)))
        elif re.search(r"[^a-z0-9]", value):
            left = r"(?<![a-z0-9])" if value[0].isascii() and value[0].isalnum() else ""
            right = r"(?![a-z0-9])" if value[-1].isascii() and value[-1].isalnum() else ""
            patterns.append(re.compile(left + re.escape(value) + right))
        # Only clean codes can be matched as words. A trailing dot in "Closed." is significant.
        if re.fullmatch(r"[a-z0-9_\-\s]+", value):
            words = _words(raw)
            if sum(map(len, words)) >= 2:
                sequences.setdefault(len(words), set()).add(words)
    return exact, patterns, sequences


def check_labels(identifiers, labels):
    """Check every public label against the whole bound catalog, including other tables."""
    private, statuses = set(), set()
    for name in identifiers:
        if isinstance(name, LogStatusLiteral):
            statuses.add(name.value)
        elif name and (value := _canonical(name)):
            private.add(value)
            if "." in value and (suffix := value.rsplit(".", 1)[-1]):
                private.add(suffix)
    # A quoted, qualified or non-ASCII identifier can span more than one token.
    compound = {name for name in private if not re.fullmatch(r"[a-z0-9_$]+", name)}
    exact, patterns, sequences = _status_rules(statuses)
    for label in labels:
        if label:
            text = _canonical(label)
            require(not _PRIVATE_TEXT.search(text), "private_label", "业务名称、单位或展示标签不能包含查询语句或连接信息。")
            tokens = re.findall(r"[a-z0-9_$]+", text)
            require(text not in private and private.isdisjoint(tokens) and not any(name in text for name in compound),
                    "private_label", "业务名称、单位或展示标签不能包含物理字段名或表名。")
            if statuses:
                words = _words(label) if sequences else ()
                require(text not in exact and not any(pattern.search(text) for pattern in patterns)
                        and not any(words[i:i + size] in candidates for size, candidates in sequences.items()
                                    for i in range(len(words) - size + 1)),
                        "private_label", "调查说明或模板中不能包含日志状态值。")


async def catalog_identifiers(s, tables, *, whole_sources=False):
    """Include masked and unprojected columns, without adding them to any model input."""
    private = set()
    catalogs = {}
    for item in tables:
        table = item["table"]
        private.update((table, item.get("source_id")))
        private.update(item.get("columns", ()))
        snapshot = item.get("snapshot_id")
        key = (SourceSnapshot, snapshot) if snapshot else (DataSource, item["source_id"])
        if key not in catalogs:
            catalog = await s.get(*key, populate_existing=True)
            catalogs[key] = ((catalog.schema_cache if catalog else None) or {}).get("tables", {})
            if whole_sources:
                private.update(catalogs[key])
                private.update(c["name"] for schema in catalogs[key].values() for c in schema.get("columns", ()))
        if whole_sources:
            require(table in catalogs[key], "source_unavailable", "无法核对依赖指标的来源目录。", status=409)
        else:
            private.update(c["name"] for c in catalogs[key].get(table, {}).get("columns", ()))
    return private


def _bound_tables(d):
    if isinstance(d, DefinitionGraph):
        pins = graph_pins(d)
        for sid, table, columns in graph_fields(d).values():
            yield dict(source_id=sid, snapshot_id=pins[sid], table=table, columns=columns)
    else:
        for link in d.program.links().values():
            yield link.wire()


async def check_release_labels(s, d, definition, *, labels=(), children=None):
    """Validate every public field against the union of physical catalogs, in both directions."""
    deps = list((children or {}).values())
    tables = (table for bound in (d, *(r.d for r in deps)) for table in _bound_tables(bound))
    private = await catalog_identifiers(s, tables, whole_sources=bool(deps))
    public = list(labels)
    for g in [definition, *(DefinitionGraph.model_validate(r.row.manifest["definition"]) for r in deps)]:
        private.update(_physical_names(g))
        public.extend(_public_labels(g))
        if children is not None:  # V3 also exposes rejected term IDs and formula coordinates.
            public.extend([*g.glossary.terms, *g.operands, *g.formulas])
    check_labels(private, public)


def _physical_names(g):
    private = set()
    for path in g.binding.facts.values():
        private.update((path.source_id, path.table, path.day_column, path.revision_column, path.known_at_column,
                        path.cancelled_column, *path.term_columns.values(), *path.physical_types))
    for relation in g.binding.relations.values():
        private.update((relation.to_source_id, relation.to_table, relation.valid_from_col, relation.valid_to_col,
                        relation.known_at_col, relation.revision_col, relation.cancelled_col, *relation.physical_types,
                        *relation.exposed_terms.values(), *(name for pair in relation.join_keys for name in pair)))
    for roster in g.assurance.effective_rosters():
        private.update((roster.source_id, roster.table, roster.day_column, *roster.key_columns))
    for batch in g.assurance.batch_controls:
        private.update((batch.source_id, batch.table, batch.control_table, batch.control_day_column, batch.control_count_column,
                        batch.watermark_column, batch.watermark_closed_at_col))
    return private


def _public_labels(g):
    public = [g.name, g.unit, *g.aliases]
    # Dimension identifiers are public query coordinates, including role terms.
    public.extend(k for k, term in g.glossary.terms.items() if term.kind == "dimension")
    if g.binding.relations or len(g.facts) > 1 or g.provenance.get("semantic_projection"):
        public.extend(g.facts)
        public.extend(g.binding.relations)
        public.extend(edge.role for edge in g.binding.relations.values())
    for term in g.glossary.terms.values():
        public.extend((term.display_name, term.unit, *term.codebook.values()))
    for node in (*g.facts.values(), *g.operands.values(), *g.formulas.values()):
        public.extend((node.label, getattr(node, "unit", "")))
    return public


def check_public_graph(g, *, identifiers=(), labels=()):
    check_labels(_physical_names(g).union(identifiers), [*_public_labels(g), *labels])


def vocabulary(d, labels=None):
    """Prefer reviewed catalog terms. Never disclose a raw private column as a fallback."""
    p = d.program
    if p.evidence.get("glossary"):
        return BusinessGlossary.model_validate(p.evidence["glossary"])
    names = {"revenue": "收入", "cost": "成本", "status": "业务状态", "amount": "金额"}
    roles = {field: d.model.dimensions[k].label for k, field in p.roles.items()}
    literals = {}
    for expr in [p.rule.population, *(i.where for i in p.rule.inputs().values())]:
        for branch in expr:
            for atom in branch:
                literals.setdefault(atom.field, []).extend(atom.values)
    terms = {}
    measures = {i.field for i in p.rule.inputs().values()}
    for field, spec in p.domains.items():
        key = logical_id(field)
        kind = ("measure" if field in measures else "date" if field == p.fact.day else
                "identity" if field in p.fact.keys else "dimension" if field in roles else "attribute")
        fallback = {"measure": "度量", "identity": "业务键", "attribute": "属性",
                    "date": "业务日", "dimension": "维度"}[kind] + " " + key[2:8]
        metadata = (labels or {}).get(field, {})
        name = metadata.get("display_name") or roles.get(field) or names.get(field.casefold())
        codes = dict(metadata.get("codebook", {}))
        for v in literals.get(field, []):
            if not codes.get(str(v)) or codes.get(str(v)) == str(v):
                codes[str(v)] = "编码 " + digest(v)[:8]
        terms[key] = GlossaryTerm(term_id=key, display_name=name if name and name != field else fallback,
                                  kind=kind, value_kind=spec.kind, codebook=codes)
    return BusinessGlossary(terms=terms)


def business_graph(d, *, published=False, glossary=None):
    """Translate approved logical occurrences into a graph without carrying model prose."""
    p, m = d.program, d.model
    book = glossary or vocabulary(d)

    def predicate(expr):
        if not expr:
            return None
        groups = []
        for branch in expr:
            leaves = []
            for a in branch:
                key = logical_id(a.field)
                values = [str(v) for v in a.values] if book.terms[key].value_kind in ("code", "identity") else a.values
                leaves.append(PredicateExpr(op="leaf", leaf=dict(term_id=key, op=a.op, values=values)))
            groups.append(PredicateExpr(op="all", children=leaves))
        return PredicateExpr(op="any", children=groups)

    fact = p.fact
    operands = {key: dict(operand_id=key, fact_id="base", op=item.op, label=m.measures[key].label,
                          unit=m.measures[key].unit, where=predicate(item.where),
                          measure_term=logical_id(item.field) if item.field else None)
                for key, item in p.rule.inputs().items()}
    formulas = {k: dict(node_id=k, op=v.op, label=v.label, inputs=v.inputs) for k, v in m.formulas.items()}
    source = p.sources[fact.table]
    path = dict(fact_id="base", **source.wire(), day_column=fact.day, day_kind=fact.date_kind,
                term_columns={logical_id(k): k for k in p.domains},
                physical_types={k: v.physical for k, v in p.domains.items()})
    assurance = {}
    if ctl := p.evidence.get("control"):
        assurance = dict(minimum_publish_level=ctl["level"], enterprise_floor=ctl["floor"],
                         allow_empty_days=ctl["allow_empty_days"])
        if ctl.get("batch"):
            assurance["batch_controls"] = [ctl["batch"]]
        if ctl["level"] == "L3":
            r = p.roster
            # Packets have a verified projection but no signed registration yet.
            # Previously encoded releases store the digest on the registration alone.
            registered = (p.evidence.get("registration") or {}).get("keys")
            roster_digest = ctl.get("roster_digest") or registered
            require(roster_digest and (not registered or roster_digest == registered),
                    "roster_drift", "独立清单缺少核对摘要或与登记不一致。")
            assurance["roster"] = dict(fact_id="base", **p.sources[r.table].wire(), day_column=r.day,
                                       day_kind=r.date_kind, key_columns=r.keys,
                                       content_digest=roster_digest, independent_attested=True)
    definition = DefinitionGraph(lifecycle="published" if published else "draft_explore", object_id=m.object_id,
                           owner=m.owner, name=m.name, aliases=m.aliases, unit=m.unit, digits=m.digits, display_format=m.format,
                           glossary=book, evaluation_scope=dict(population=predicate(p.rule.population),
                                                               calendar_zone=d.binding.calendar.zone),
                           facts={"base": dict(fact_id="base", label=m.name, day_term=logical_id(fact.day),
                                               grain_terms=[logical_id(k) for k in fact.keys])},
                           operands=operands, formulas=formulas, output=m.output, assurance=assurance,
                           policy=dict(allowed=m.policy.allowed, compare=m.policy.compare,
                                       ratio=("left", "right") if p.rule.right else None),
                           binding=dict(calendar=d.binding.calendar, facts={"base": path}, readers=d.binding.readers,
                                        key=d.binding.key, uses=d.binding.uses, basis=d.binding.basis),
                           provenance=dict(study=p.study, revision=p.revision, quote=p.rule.quote, slots=p.slots,
                                           axes=list(p.roles.values()), fact_tag=fact.table,
                                           evidence={k: v for k, v in p.evidence.items() if k != "glossary"}))
    if published:
        check_public_graph(definition)
    return definition


def describe(d):
    if isinstance(d, DefinitionGraph):
        if d.lifecycle == "published":
            check_public_graph(d)
        return GlossaryRenderer().render_definition(d)
    if not isinstance(d, graph.Scoped):
        return d.model.description, d.model.population
    if not d.program.domains:
        return "历史定义缺少已审核字段类型，请重新核对。", "总体尚未核实"
    return GlossaryRenderer().render_definition(business_graph(d))


ARCHIVED_VIEW = "tally.execution-view/1.0.0"


def archived_description(d):
    """Reconstruct only the bytes previously signed in a v1 intent or probe."""
    if not isinstance(d, graph.Scoped):
        return d.model.description, d.model.population

    def scope(branches):
        if not branches:
            return "无附加限制"
        if len(branches) == 1:
            return f"须同时满足 {len(branches[0])} 项条件"
        return f"{len(branches)} 组条件中至少满足一组，组内全部满足"

    def term(item):
        return {"sum": "求和", "count": "计数"}[item.op] + "（" + scope(item.where) + "）"

    rule = d.program.rule
    terms = "分子" + term(rule.left) + "，分母" + term(rule.right) if rule.right else term(rule.left)
    population = scope(rule.population)
    text = "按发布版本执行。总体" + population + "。" + terms + "。"
    if rule.population or any(t.where or t.field for t in rule.inputs().values()):
        text += "这里只列计算结构，具体字段和取值需在有权查看的执行稿中核对。"
    return text, population


def encode(d):
    if isinstance(d, graph.Scoped) and d.program.evidence.get("control"):
        return business_graph(d, published=True).wire()
    return d.wire()


def publication_label(data):
    """Every newly activated definition must carry approved, controlled V2 evidence."""
    from . import learn_completeness, learn_signing
    require(data.get("format") == "tallygraph/2" and data.get("lifecycle") == "published",
            "assurance_required", "旧版草案只能回看，请先登记并核对 L2 或 L3 依据。", status=409)
    try:
        definition = DefinitionGraph.model_validate(data)
        check_public_graph(definition)
        policy = definition.assurance
    except ValueError as exc:
        raise Refusal("assurance_required", "发布缺少可验证的保障依据。", status=409) from exc
    level = policy.minimum_publish_level
    floor = learn_signing.floor()
    require(level == "L3" or (policy.enterprise_floor == floor == "L2" and level == "L2"),
            "assurance_floor", "当前发布未达到工作区要求的保障级别。", status=409)
    evidence = data["provenance"].get("evidence", {})
    label = learn_completeness.label(level)
    require(evidence.get("trust_label") == label and evidence.get("control", {}).get("level") == level,
            "trust_label", "需要与已核对保障级别一致的信任标识。", status=409)
    return label


async def require_publishable(s, row):
    label = publication_label(row.manifest["definition"])
    require(row.manifest.get("format") == "tallygraph/2" and row.manifest.get("trust_label") == label,
            "trust_label", "发布缺少有效的保障标识。", status=409)
    evidence = row.manifest["definition"]["provenance"]["evidence"]["registration"]
    controls = _registered_controls(evidence, local=bool(row.manifest["definition"].get("facts")))
    await require_active_registration(s, evidence["id"], controls_digest=controls)


def _registered_controls(registration, *, local=True):
    if "semantic_projection" not in registration:
        return None
    controls = registration.get("fact_controls")
    require(isinstance(controls, dict) and bool(controls) == local
            and digest(controls) == registration["semantic_projection"]["controls_digest"],
            "registration_changed", "逐事实核对依据与已签认的执行定义不符。", status=409)
    return digest(controls)


def registration_budget(releases):
    receipts = [(r.definition.provenance["evidence"]["registration"], bool(r.definition.facts))
                for r in releases if r]
    budget = {"registrations": [reg["id"] for reg, _ in receipts]}
    controls = {reg["id"]: _registered_controls(reg, local=local)
                for reg, local in receipts if "semantic_projection" in reg}
    if controls:
        budget["control_digests"] = controls
    return budget


async def require_active_registration(s, uid, *, controls_digest=None):
    """Only a live decision, sealed trial and complete obligation set permit a fresh read."""
    reg, trial = TallyRegistration, TallyLearningAction
    active = (await s.execute(select(trial.revision, reg.fact_controls).join(reg, reg.sealed_trial_id == trial.id).where(
        reg.id == uid, reg.status == "active", reg.re_review_required.is_(False), reg.sealed_trial_id != "",
        trial.study_id == reg.study_id, trial.actor_id == reg.actor_id, trial.revision > reg.revision,
        trial.kind == "trial", trial.status == "saved"))).one_or_none()
    require(active, "registration_revoked", "原登记已失效，请重新登记、试算并发布。", status=409)
    sealed, controls = active
    require(controls_digest is None or digest(controls) == controls_digest,
            "registration_changed", "逐事实核对依据已更改，请重新登记。", status=409)
    edge, proof = TallyDependencyEdge, TallyObligation
    expected = set(await s.scalars(select(edge.downstream_id).where(
        edge.upstream_kind == "registration", edge.upstream_id == uid,
        edge.downstream_kind == "obligation", edge.relation == "attests")))
    obligations = (await s.execute(select(proof.id, proof.status, proof.revision).where(
        proof.registration_id == uid))).all()
    require(expected and {o.id for o in obligations} == expected
            and all(o.status == "satisfied" and o.revision == sealed for o in obligations),
            "obligation_changed", "原登记义务与封存试算不一致，请重新审核。", status=409)


async def grant_generation(s, p):
    return await s.scalar(select(TallyGrantGeneration.generation).where(
        TallyGrantGeneration.actor_id == identity(p))) or 0


def decode(data):
    """Project the single persisted graph to the installed scoped execution kernels."""
    if data.get("format") != "tallygraph/2":
        return graph.decode(data)
    from types import SimpleNamespace
    from .learn_completeness import controlled
    g = DefinitionGraph.model_validate(data)
    meta = g.provenance
    evidence = {**meta["evidence"], "glossary": g.glossary.wire()}
    ctl = evidence["control"]
    if (meta.get("semantic_projection") or any(n.metric_ref for n in g.formulas.values()) or g.binding.relations or g.rule_layers or set(g.facts) != {"base"}
            or any(b.known_at_column or b.revision_column or b.cancelled_column for b in g.binding.facts.values())):
        # Native V2 graphs cannot be losslessly expressed by the historical scoped projection.
        from ..tsm.ir import compile_authoring
        return compile_authoring(g)
    fact, path = g.facts["base"], g.binding.facts["base"]
    columns = path.term_columns

    def expr(tree):
        if tree is None:
            return []
        return [[dict(field=columns[node.leaf.term_id], op=node.leaf.op, values=node.leaf.values)
                 for node in group.children] for group in tree.children]

    def operand(key):
        if key not in g.operands:
            return None
        op = g.operands[key]
        return dict(field=columns.get(op.measure_term), op=op.op, where=expr(op.where))

    rule = dict(meaning=describe(g)[0][:180], quote=meta["quote"], population=expr(g.evaluation_scope.population),
                left=operand("left"), right=operand("right"))
    source = meta["fact_tag"]
    tables = {source: dict(source_id=path.source_id, table=path.table, snapshot_id=path.snapshot_id,
                           columns=path.physical_types)}
    if roster := g.assurance.roster:
        tables[ctl["tag"]] = dict(source_id=roster.source_id, table=roster.table, snapshot_id=roster.snapshot_id,
                                  columns=ctl["physical"])
    proposal = dict(name=g.name, unit=g.unit, variants=[rule], roster=ctl.get("roster"),
                    axes={col: g.glossary.label_of(logical_id(col)) for col in meta["axes"]},
                    types={col: g.glossary.terms[key].value_kind for key, col in columns.items()},
                    fact=dict(table=source, day=path.day_column, date_kind=path.day_kind,
                              keys=[columns[t] for t in fact.grain_terms]))
    state = dict(object=g.object_id, zone=g.binding.calendar.zone, proposal=proposal, tables=tables)
    task = SimpleNamespace(id=meta["study"], revision=meta["revision"], state=state)
    result = graph.compile_rule(task, 0, g.owner, readers=g.binding.readers, review=evidence, inherited=meta["slots"])
    result.model.aliases = g.aliases
    result.binding.calendar = g.binding.calendar
    result = controlled(result, ctl)
    require(encode(result) == data, "definition_drift", "执行结构与已核对的业务定义不一致。")
    return result


def identity(p: Principal) -> str:
    require(p.mode == current_mode(), "identity_changed", "登录方式已经切换，请重新认证。", status=401)
    if p.mode == "off":
        return "off"
    require(p.verified and p.user_id and p.username, "login_required", "登录后使用语义服务。", status=401)
    return str(p.user_id)


async def validate_actor(s: AsyncSession, p: Principal) -> None:
    """Revalidate the actor between external reads and before releasing results."""
    from app.auth import keys, personal_keys_enabled
    from app.auth.sessions import groups_of
    from app.db.models_identity import AccessKey, User

    uid = identity(p)
    if p.mode == "off":
        return
    user = await s.get(User, uid, populate_existing=True)
    require(user and not user.disabled and user.username == p.username
            and set(p.groups) == set(await groups_of(s, user.id)),
            "identity_changed", "账号或群组权限已变化，请重新规划。", status=403)
    if p.via == "key":
        key = await s.get(AccessKey, p.key_id, populate_existing=True)
        require(key and key.owner_user_id == user.id and keys.state_of(key, user) == "active"
                and (user.kind == keys.SERVICE_KIND or personal_keys_enabled())
                and keys.principal_for_key(key, user, p.groups, p.mode) == p,
                "key_changed", "密钥权限已经变化。", status=403)
    else:
        require(p.via == "session" and p.role == user.role and user.kind == "person",
                "identity_changed", "当前身份不再适用于本次操作。", status=403)


def signer(p: Principal) -> Json:
    return {"actor": p.username or "本地工作区", "actor_id": identity(p), "verified": p.verified and p.mode != "off"}


def event(p: Principal, subject_id: str, kind: str, reason: str = "", **details: Any) -> TallyEvent:
    return TallyEvent(**signer(p), subject_id=subject_id, kind=kind, reason=reason, details=details)


def manager(p: Principal, *, admin: bool = False) -> None:
    identity(p)
    require(p.via != "key" and p.at_least("admin" if admin else "builder"), "manage_required",
            "需要管理员权限。" if admin else "需要搭建者权限。", status=403)


def audience(p: Principal, d: Definition) -> bool:
    identity(p)
    if p.via == "key" and p.app_ids is not None:
        return False
    return p.at_least("builder") or p.username in d.binding.readers or bool(set(p.groups) & set(d.binding.reader_groups))


def definition(row: TallyRelease) -> Definition:
    require(row and digest(row.manifest) == row.fingerprint and row.id == row.manifest["release_id"]
            and row.family == row.manifest["family"] and row.version == row.manifest["version"],
            "manifest_mismatch", "发布清单内容或身份不一致，已阻止使用。", status=409)
    return decode(row.manifest["definition"])


@dataclass(frozen=True)
class Release:
    row: TallyRelease
    head: TallyHead
    d: Definition | DefinitionGraph

    @property
    def context(self) -> Json:
        return {"release_id": self.row.id, "manifest": self.row.fingerprint, "version": self.row.version,
                "generation": self.head.generation, "model_revision": self.row.manifest["model_revision"],
                "binding_revision": self.row.manifest["binding_revision"],
                "evidence_revision": self.row.manifest.get("evidence_revision"), "disabled": self.head.disabled}


async def authorize(s: AsyncSession, p: Principal, release_id: str, *, purpose: str | None = None,
                    historical: bool = False) -> Release:
    row = await s.get(TallyRelease, release_id)
    require(row, "unavailable", "所选发布不存在或无权访问。", status=404)
    d = definition(row)
    head = await s.get(TallyHead, row.family, populate_existing=True)
    require(head and audience(p, d), "unavailable", "所选发布不存在或无权访问。", status=404)
    if head.release_id != row.id:
        current = definition(await s.get(TallyRelease, head.release_id))
        require(audience(p, current), "permission_changed", "当前已无权访问该口径。", status=403)
        require(historical or purpose == "restate", "superseded", "当前版本已切换，请重新选择。", status=409)
    if not historical:
        require(not head.paused, "paused", "此绑定已暂停新执行。", status=409)
    if purpose:
        if not historical:
            await require_publishable(s, row)
        require(purpose in d.binding.uses, "use_denied", "此发布未批准指定用途。", status=403)
    return Release(row, head, d)


async def current_sources(s: AsyncSession, p: Principal, vector: Json) -> None:
    for sid, expected in vector.items():
        source = await s.get(DataSource, sid, populate_existing=True)
        require(source and source.enabled and source.readonly and domain(source, p) == expected["domain"],
                "scope_changed", "原始来源当前不可用，或读者的可见范围与原件不同。", status=403)


def descriptor(release: Release, p: Principal) -> Json:
    d, row, head = release.d, release.row, release.head
    if isinstance(d, DefinitionGraph):
        if any(n.metric_ref for n in d.formulas.values()):
            # The synchronous gateway cannot reopen dependency grants or catalogs.
            # Return only the handle until presented_descriptor has checked both.
            return dict(**release.context, composite=True, graph_format=d.format, learned=True, needs_types=False,
                        active=head.release_id == row.id, paused=head.paused, uses=[], operations=[])
        return _graph_descriptor(release)
    m, b = d.model, d.binding
    description, population = describe(d)
    item = {**release.context, "learned": isinstance(d, graph.Scoped),
            "needs_types": isinstance(d, graph.Scoped) and not d.program.domains, "active": head.release_id == row.id, "paused": head.paused, "space_id": row.space_id,
            "object_id": m.object_id, "binding_key": b.key, "name": m.name, "aliases": m.aliases,
            "description": description, "population": population, "owner": m.owner, "unit": m.unit,
            "format": m.format, "digits": m.digits, "output": m.output, "basis": m.basis,
            "dimensions": {k: dim.wire() for k, dim in m.dimensions.items()},
            "calendar": b.calendar.wire(), "created_at": row.created_at.isoformat(), "uses": b.uses,
            "operations": [op for op in m.policy.allowed if not restriction(m, op, head.disabled)],
            "references": {k: {"kind": r.kind, "label": r.label, "period": r.period.wire()}
                           for k, r in b.references.items()},
            "hypotheses": {k: {"label": h.label, "subject": h.subject, "alternative": h.alternative,
                               "category": h.category, "signal": h.signal, "mode": h.mode,
                               "limit": h.evidence_limit} for k, h in m.hypotheses.items() if k in b.evidence},
            "inquiry_scopes": {k: case.wire() for k, case in b.inquiry_scopes.items()}
            if not restriction(m, "C09", head.disabled) and "investigation" in b.uses else {},
            "paths": [{"key": path.key, "kind": path.kind} for path in b.implementations],
            "scalar": m.scalar, "ratio": m.ratio, "additive": m.additive(m.output), "formula": bool(m.formulas),
            "comparison": m.policy.compare, "direction": m.policy.direction,
            "measures": {k: v.wire() for k, v in m.measures.items()},
            "formulas": {k: v.wire() for k, v in m.formulas.items()}}
    if row.manifest.get("trust_label"):
        item.update(trust_label=row.manifest["trust_label"], graph_format=row.manifest["format"])
    if p.at_least("builder"):
        item.update(approved_by=row.actor, verified=row.verified, binding_basis=b.basis)
    elif isinstance(d, graph.Scoped):
        # Source excerpts may quote private columns or literals verbatim.
        item["basis"] = description
    return item


async def resolve_person(s: AsyncSession, *, uid: str | None = None, name: str | None = None) -> Principal:
    """Rebuild today's human principal for scheduled or addressed operations."""
    from app.auth.sessions import principal_of
    from app.db.models import User

    mode = current_mode()
    if mode == "off":
        require(uid == "off" and not name, "identity_changed", "未开启登录，不能解析实名收件人或代为运行。", status=403)
        return Principal(username=None, mode="off", via="off")
    require(uid != "off" and bool(uid) != bool(name), "identity_changed", "登录模式或主体发生变化。", status=403)
    user = await s.scalar(select(User).where(User.id == uid if uid else User.username == name)
                          .execution_options(populate_existing=True))
    require(user and not user.disabled and user.kind == "person", "person_unavailable", "无法使用指定账号。", status=403)
    return await principal_of(s, user, mode)


def graph_pins(g):
    from ..tse.planning import v2_source_requirements
    pins = v2_source_requirements(g)
    # A dated batch control has no snapshot slot on BatchControlRef.
    for ctl in g.provenance.get("evidence", {}).get("control", {}).get("by_fact", {}).values():
        if batch := ctl.get("batch"):
            sid = batch["source_id"]
            fixed = ctl.get("batch_snapshot", ctl["snapshot_id"])
            require(sid in pins and pins[sid] in (None, fixed), "version_conflict", "控制快照与来源不一致。")
            pins[sid] = fixed
    return pins


def graph_fields(g):
    """Enumerate actual physical dependencies, including both sides of every role."""
    fields = {}
    for fid, path in g.binding.facts.items():
        names = {path.day_column, *path.term_columns.values()}
        names.update(c for c in (path.revision_column, path.known_at_column, path.cancelled_column) if c)
        fields["fact/" + fid] = path.source_id, path.table, names
    for eid, edge in g.binding.relations.items():
        fields["fact/" + edge.from_fact][2].update(left for left, _ in edge.join_keys)
        names = {right for _, right in edge.join_keys} | set(edge.exposed_terms.values())
        names.update(c for c in (edge.valid_from_col, edge.valid_to_col, edge.known_at_col,
                                  edge.revision_col, edge.cancelled_col) if c)
        fields["role/" + eid] = edge.to_source_id, edge.to_table, names
    for roster in g.assurance.effective_rosters():
        fields["roster/" + roster.fact_id] = roster.source_id, roster.table, {roster.day_column, *roster.key_columns}
    for i, batch in enumerate(g.assurance.batch_controls):
        if batch.control_table:
            fields[f"batch/{i}"] = batch.source_id, batch.control_table, {
                batch.control_day_column, batch.control_count_column}
        if batch.watermark_column:
            fields[f"watermark/{i}"] = batch.source_id, batch.table, {
                c for c in (batch.watermark_column, batch.watermark_closed_at_col) if c}
    return fields


async def graph_metadata(s, p, g):
    """Authorize the complete V2 catalog without opening a business connection."""
    from app.data.engine import masked_columns
    from ..tse.executor_v2 import PlanExecutor

    fixed = graph_pins(g)
    vector = {}
    for sid, pin in fixed.items():
        source = await s.get(DataSource, sid, populate_existing=True)
        require(source and source.enabled and source.readonly and source.origin in ("upload", "manual"),
                "source_unavailable", "来源不可用。")
        snapshot = pin or source.current_snapshot_id
        sha = None
        if snapshot:
            snap = await s.get(SourceSnapshot, snapshot, populate_existing=True)
            require(source.origin == "upload" and snap and not snap.retired_at and snap.source_id == sid
                    and snap.db_sha256, "snapshot_expired", "来源快照不可用。")
            sha = snap.db_sha256
        vector[sid] = dict(snapshot=snapshot, sha=sha, source=source_identity(source), kind=source.kind,
                           domain=domain(source, p), schemas={})
    pins = {sid: v["snapshot"] or v["source"] for sid, v in vector.items()}
    executor = await PlanExecutor.from_session(s, p, g, source_pins=pins)
    for branch, (sid, table, names) in graph_fields(g).items():
        source = executor.sources[sid]
        hidden = {k.split(".")[-1].casefold() for k in masked_columns(source.options)}
        schema = (source.schema_cache or {}).get("tables", {}).get(table, {})
        columns = {c["name"]: c for c in schema.get("columns", ()) if c["name"].casefold() not in hidden}
        require(names <= columns.keys(), "masked_input", "绑定列不可用或当前受到遮罩保护。")
        vector[sid]["schemas"][branch] = digest([table, [columns[c] for c in sorted(names)]])
    return {"vector": vector}


def _graph_descriptor(release):
    from ..tsm.evaluation import dimensions
    g, row, head = release.d, release.row, release.head
    description, population = describe(g)
    available = [k for k in sorted(dimensions(g)) if all(
        k in g.binding.facts[f].term_columns or any(e.from_fact == f and k in e.exposed_terms
                                                    for e in g.binding.relations.values()) for f in g.facts)]
    return dict(**release.context, graph_format=g.format, learned=True, needs_types=False,
                **({"composite": True} if any(n.metric_ref for n in g.formulas.values()) else {}),
                active=head.release_id == row.id, paused=head.paused, space_id=g.space_id, object_id=g.object_id,
                binding_key=g.binding.key, name=g.name, aliases=g.aliases, description=description, population=population,
                owner=g.owner, unit=g.unit, format=g.display_format, digits=g.digits, output=g.output, basis=description,
                dimensions={k: dict(label=g.glossary.label_of(k), role=k, entity=k) for k in available},
                calendar=g.binding.calendar.wire(), created_at=row.created_at.isoformat(), uses=g.binding.uses,
                operations=[op for op in g.policy.allowed if not restriction(g, op, head.disabled)],
                references={}, hypotheses={}, inquiry_scopes={}, paths=[], scalar=g.scalar_only, ratio=g.policy.ratio,
                additive=g.is_linear_additive(g.output), formula=bool(g.formulas), comparison=g.policy.compare,
                direction=g.policy.direction, measures={k: dict(label=v.label, unit=v.unit) for k, v in g.operands.items()},
                formulas={k: dict(label=v.label, inputs=v.inputs, op=v.op) for k, v in g.formulas.items()},
                trust_label=row.manifest["trust_label"], supports_as_of=all(
                    b.known_at_column for b in g.binding.facts.values()))


async def presented_descriptor(s: AsyncSession, p: Principal, rel: Release, *, labels=()) -> Json:
    """Only serialize composite vocabulary after reopening the entire authorized closure."""
    from . import governance
    if not isinstance(rel.d, DefinitionGraph):
        return descriptor(rel, p)
    children = None
    if any(node.metric_ref for node in rel.d.formulas.values()):
        _, children = await governance.resolve_metrics(s, p, governance.release_wrapper(rel),
                                                       manifest=rel.row.manifest, purpose=None, historical=True)
    await check_release_labels(s, rel.d, rel.d, labels=labels, children=children)
    return _graph_descriptor(rel)


async def investigation_catalog(s, p, rel, *, historical=True):
    """Reopen the pinned graphs, including unpublished columns of every source.

    The disclosure check is metadata-only. A label from one branch must not
    name a physical field in another, even if that branch has no local facts.
    """
    from . import governance

    children = {}
    if isinstance(rel.d, DefinitionGraph) and any(n.metric_ref for n in rel.d.formulas.values()):
        _, children = await governance.resolve_metrics(
            s, p, governance.release_wrapper(rel), manifest=rel.row.manifest,
            purpose=None, historical=historical,
        )
    graphs, tables = [], []
    for release in (rel, *children.values()):
        definition = release.row.manifest["definition"]
        if definition.get("format") == "tallygraph/2":
            graph = DefinitionGraph.model_validate(definition)
            graphs.append(graph)
            tables.extend(_bound_tables(graph))
        else:
            binding = release.d.binding
            tables.extend(fact.wire() for impl in binding.implementations if impl.kind == "tables"
                          for fact in impl.facts.values())
            tables.extend(link.wire() for links in binding.evidence.values() for link in links)
    private = await catalog_identifiers(s, tables, whole_sources=True)
    private.update(t.get("snapshot_id") for t in tables)
    for g in graphs:
        private.update(_physical_names(g))
    return private, {t["source_id"] for t in tables}, {r.row.family: r.head.generation for r in children.values()}


def investigation_menu_tokens(bindings):
    """Selectors for consented model calls must not become reader-facing prose."""
    tokens = set()
    for binding in bindings:
        tokens.add(binding["binding_id"])
        for field in ("support_statuses", "refute_statuses", "window_statuses", "response_statuses"):
            tokens.update(LogStatusLiteral(value) for value in binding[field])
    return tokens


def investigation_identifiers(plan, material):
    """Recover the private vocabulary of a sealed probe without consulting a business source."""
    names = investigation_menu_tokens(material["bindings"].values())
    for binding in material["bindings"].values():
        names.update(value for key, value in binding.items()
                     if key.endswith("_column") or key in ("source_id", "source_origin_id", "table", "snapshot_id"))
    for probe in plan["probes"]:
        proof = probe["coverage_proof"]
        names.update((proof["statement_digest"], proof["source_id"], proof["source_origin_id"]))
    for events in material["events"].values():
        for event in events:
            names.update((event["event_id"], LogStatusLiteral(event["status"]), event["source_id"],
                          event["source_origin_id"], event["coordinate"][0], event["stream_digest"]))
    return names


def check_investigation_labels(identifiers, labels):
    """Apply the vocabulary gate to free prose, including embedded identifiers."""
    check_labels(identifiers, labels)

    def compact(value):
        return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value).casefold())

    names = {compact(part) for name in identifiers if isinstance(name, str) for part in name.split(".")}
    names = {name for name in names if len(name) >= 4}
    # Short status words such as OPEN can occur across ordinary word boundaries after compaction.
    for name in identifiers:
        if isinstance(name, LogStatusLiteral) and not _exact_only(_canonical(name.value)):
            code = compact(name.value)
            if len(code) >= 8 or (len(code) >= 5 and re.search(r"[a-z]", code) and re.search(r"[0-9]", code)):
                names.add(code)
    for label in labels:
        if label:
            text = compact(label)
            normalized = unicodedata.normalize("NFKC", label).casefold()
            require(not re.search(r"(?<![a-z0-9_$])(?:select|update|insert|delete|alter|create|drop|truncate)(?=[^\w\s$])",
                                  normalized)
                    and not any(name in text for name in names),
                    "private_label", "调查说明或模板中不能包含来源、表或字段标识。")


def disabled_axes(axes):
    from ..v2_contracts import AxisDiscoveryResult, AxisRejection
    rejected = [AxisRejection(term_id=a.term_id, code="policy_disabled", reason="当前发布或依赖已暂停分组。")
                for a in axes.common_axes]
    return AxisDiscoveryResult(required_facts=axes.required_facts, criterion=axes.criterion,
                               rejected_axes=[*axes.rejected_axes, *rejected])


def public_dag(bundle):
    """Only authorized business nodes and edges, never manifests or execution bindings."""
    from ..tsm.metrics import references
    root = bundle.parent_release
    return dict(parent_release_id=root.release_id, dependency_digest=bundle.dependency_digest,
                topological_releases=bundle.topological_releases,
                nodes=[dict(release_id=r.release_id, name=r.definition.name, version=r.version,
                            minimum_publish_level=r.definition.assurance.minimum_publish_level,
                            has_local_facts=bool(r.definition.facts), references=references(r.definition))
                       for r in [*(bundle.resolved_releases[k] for k in bundle.topological_releases), root]])


def public_closure(closure):
    wire = closure.wire()
    wire["dependencies"] = [{k: v for k, v in pin.items() if k != "source_pins"}
                            for pin in wire["dependencies"]]
    return wire


def _public_fact_proof(proof):
    # FactAssuranceProof and TemporalJoinProof are the only physical schemas
    # on public observation receipts. Logical IDs in their maps are user data.
    hidden = {"to_table", "to_source_id", "to_source_pin", "to_snapshot_id"}
    result = {k: v for k, v in proof.items() if k != "source_pin"}
    result["join_proofs"] = [{k: v for k, v in join.items() if k not in hidden}
                             for join in proof["join_proofs"]]
    return result


def public_observation(value):
    """Redact AssuranceReceipt fields in claims, operation receipts and failure details."""
    if isinstance(value, list):
        return [public_observation(v) for v in value]
    if not isinstance(value, dict):
        return value
    if isinstance(value.get("achieved_level"), str) and isinstance(value.get("fact_proofs"), dict):
        return {**value, "fact_proofs": {fid: _public_fact_proof(proof)
                                         for fid, proof in value["fact_proofs"].items()}}
    return {k: public_observation(v) for k, v in value.items()}
