"""Identity and current-use checks. Never trust a principal, purpose or source hash from a request."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.auth import current_mode
from app.db.models import DataSource
from app.db.models_tally import TallyEvent, TallyHead, TallyRegistration, TallyRelease

from ..contracts import Json, Refusal, digest, require
from ..tse.reader import domain
from ..tsm.binding import Definition
from ..tsm import graph
from ..tsm.capabilities import restriction
from ..v2_contracts.tsm_ir import BusinessGlossary, DefinitionGraph, GlossaryTerm, PredicateExpr

GLOSSARY_VERSION = "tally.business-glossary/2"


class _LocalRenderer:
    """Deterministic contract bridge for staged installations without tsm.glossary."""
    def render_predicate(self, expr, glossary):
        if expr is None:
            return "无附加限制"
        if expr.op == "leaf":
            a = expr.leaf
            op = {"eq": "等于", "ne": "不等于", "gt": "大于", "lt": "小于", "ge": "不小于", "le": "不大于",
                  "in": "属于", "not_in": "不属于", "is_null": "为空", "present": "非空"}[a.op]
            values = "、".join(f"「{glossary.value_label(a.term_id, v)}」" for v in a.values)
            return glossary.label_of(a.term_id) + op + values
        if expr.op == "not":
            return "非（" + self.render_predicate(expr.children[0], glossary) + "）"
        join = " 且 " if expr.op == "all" else " 或 "
        return "（" + join.join(self.render_predicate(c, glossary) for c in expr.children) + "）"

    def render_definition(self, g):
        if g.scalar_only:
            return g.name + "（工作流输出）", "按批准的工作流范围"
        def render(expr):
            return self.render_predicate(expr, g.glossary)
        names = {"sum": "求和", "count": "计数", "distinct": "去重计数", "min": "最小值",
                 "max": "最大值", "latest": "最新值", "avg": "均值"}
        values = {}
        for key, op in g.operands.items():
            measure = g.glossary.label_of(op.measure_term) if op.measure_term else "业务记录"
            values[key] = measure + names[op.op] + ("（" + render(op.where) + "）" if op.where else "")
        symbols = {"divide": " ÷ ", "multiply": " × ", "subtract": " − ", "add": " + "}
        for key in g.topological_order():
            if key in g.formulas:
                node = g.formulas[key]
                values[key] = (node.constant_value or node.label if node.op not in symbols else
                               "（" + symbols[node.op].join(values[n] for n in node.inputs) + "）")
        population = [render(g.evaluation_scope.population)] if g.evaluation_scope.population else []
        population.extend(f.label + "：" + render(f.population) for f in g.facts.values() if f.population)
        summary = " 且 ".join(population) or render(None)
        text = values[g.output] + "。总体" + summary + "。"
        policy = g.assurance
        if policy.batch_controls or policy.effective_rosters():
            control = "按日控制总数" if policy.batch_controls else "独立清单"
            days = "允许已核实的空日" if policy.allow_empty_days else "不允许空日"
            text += f"企业底线 {policy.enterprise_floor}，发布门槛 {policy.minimum_publish_level}，{days}，{control}。"
        return text, summary

    def render_diff(self, before, after):
        return " → ".join(self.render_definition(g)[0] for g in (before, after))


try:
    from ..tsm.glossary import GlossaryRenderer
except ModuleNotFoundError as exc:
    if exc.name != "app.tally.tsm.glossary":
        raise
    GlossaryRenderer = _LocalRenderer


def logical_id(column):
    return "t_" + digest(column)[:16]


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
        else:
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
    return DefinitionGraph(lifecycle="published" if published else "draft_explore", object_id=m.object_id,
                           owner=m.owner, name=m.name, unit=m.unit, digits=m.digits, display_format=m.format,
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


def describe(d):
    if isinstance(d, DefinitionGraph):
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
        policy = DefinitionGraph.model_validate(data).assurance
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
    # A rejected retrial invalidates just the decision that backed this release.
    # Historical verification continues to use the original immutable receipts.
    signature = row.manifest["definition"]["provenance"]["evidence"]["registration"]["id"]
    revoked = await s.scalar(select(TallyRegistration.re_review_required).where(TallyRegistration.id == signature))
    require(revoked is False, "registration_revoked", "原登记已失效，请重新登记、试算并发布。", status=409)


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
    d: Definition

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
        item.update(trust_label=row.manifest["trust_label"])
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
