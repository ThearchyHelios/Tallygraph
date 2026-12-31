"""Mechanical question binding and per-occurrence confirmation by its original user."""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, ValidationError, field_validator

from ..contracts import Constraint, Contract, Member, MemberValue, Period, Reference, Refusal, digest, require
from ..tse.request import Request, explain, parse, tree
from ..tse.planning import bind
from ..tae.requirements import contribution
from ..tsm.graph import Scoped
from ..tsm.predicates import conjunction
from . import access, agent, intent_confirmation as confirmations, records
from .access import authorize, identity


class Question(Contract):
    text: Annotated[str, StringConstraints(strip_whitespace=False, min_length=1, max_length=1000)]
    consent: agent.Consent
    release_id: Member | None = None
    previous: Member | None = None
    source_ids: list[Member] = Field(default_factory=list, max_length=80)
    confirmation: confirmations.Confirmation | None = None


class Clause(Contract):
    quote: Annotated[str, StringConstraints(strip_whitespace=False, min_length=1, max_length=300)]
    metric: Member | None = None
    use: Literal["metric", "period", "reference", "filter", "group", "goal", "inherit", "connective",
                 "and", "or", "not", "open", "close", "extend", "alternative", "replace"]
    period: Period | None = None
    role: Member | None = None
    op: Literal["in", "exclude", "clear"] | None = None
    members: list[MemberValue] = Field(default_factory=list)
    goal: Literal["value", "compare", "explain"] | None = None

    @field_validator("period", mode="before")
    @classmethod
    def dates(cls, value):
        if value is not None and not isinstance(value, Period):
            if (not isinstance(value, dict) or set(value) != {"start", "end"}
                    or any(type(v) is not str or date.fromisoformat(v).isoformat() != v for v in value.values())):
                raise ValueError("期间必须使用明确的 ISO 业务日。")
        return value


class Reading(Contract):
    metric: Member
    clauses: list[Clause] = Field(min_length=1, max_length=40)


PROMPT = """
将原问题逐字分段并绑定到目录。只返回 {metric:目录里的唯一标识字符串,clauses:[...]}，metric 参数只放在最外层。
若目标或限制不明确，或要求超出能力，只返回 {question:需要澄清的问题}，不可忽略限制或近似替换。
clauses 是数组，每段必须是独立对象，use 是单个字符串。各字段平级，不能嵌套在 use 内。
各段 quote 必须连续，原样拼接覆盖完整原句，包括空白和标点，不重复。每类的对象格式如下（尖括号表示变量）。
{"quote":"<原话>","use":"metric"}
{"quote":"<原话>","use":"period","period":{"start":"<ISO>","end":"<ISO>"}}
{"quote":"<原话>","use":"reference","period":{"start":"<ISO>","end":"<ISO>"}}
{"quote":"<原话>","use":"filter","role":"<角色名>","op":"in","members":["<原值>"]}
{"quote":"<原话>","use":"goal","goal":"<目标>"}
use 为 metric 时仅绑定指标名，日期单独分段。一次比较必须区分唯一的本期 use=period 和唯一的对照期 use=reference，
两者均附 period:{start:ISO日期,end:ISO日期不含}。不要根据日期先后或出现顺序猜测对照方向。
filter 限定（附 role 角色名、op 为 in/exclude/clear、members 原值数组，每个 filter 仅绑定一个成员，同一角色可多次出现），
group 展示分组（附 role 角色名，最多一个），goal 目标（附 goal 为 value/compare/explain 之一），
每个条件之间的逻辑词须单独占一段。use 为 and 合取、or 析取、not 对后面一个条件或组取反、open 开组、close 闭组。
逻辑段只含 quote 和 use，不能用 connective 代替。分组必须有原文依据，不可推测混合逻辑的优先级，无法保真则追问。
inherit 沿用上次，connective 仅限非逻辑连接。已有筛选时，新增一组筛选须从追问原文单独标明范围变化段，
use 为 extend 与原条件取交、alternative 与原条件取并、replace 整体替换。不能无损修改局部范围则追问。每段只附该类所需字段。比较和解释变化需有两个实际期间。
追问仅提交变化项，其他从前次继承。不要添加未要求的分组。角色限制同时作用于所有输入和实际期间。
不支持单独改变一个计算输入的定义、时间或限制，不支持任意脚本。目录标注为手工的定义仅支持各筛选条件共同满足，不能承接析取和整组取反。"""


def _logic(q):
    # Manual definitions execute the conjunction of all filters. Scoped
    # questions have a checked tree, including every repeated occurrence.
    if q.filters and q.logic is None:
        return conjunction(list(range(len(q.filters))))
    return tree(q)


def _all(node):
    return (node is None or type(node) is int
            or ("all" in node and all(_all(child) for child in node["all"])))


def assemble(reading, body, rel, previous, *, legacy=False):
    if legacy:
        # Schema 3 allowed spaces between its saved segments. Replay only.
        rest = body.text
        for clause in reading.clauses:
            rest = rest.lstrip()
            if not rest.startswith(clause.quote):
                raise agent.Repair("旧分段与封存问题不同。")
            rest = rest[len(clause.quote):]
        if rest.strip():
            raise agent.Repair("旧分段未覆盖封存问题。")
    elif not body.text.strip() or "".join(c.quote for c in reading.clauses) != body.text:
        raise agent.Repair("请逐段原样覆盖全部原文，保留所有空白和标点，不得遗漏或重复。")
    roles = {v.label: k for k, v in rel.d.model.dimensions.items()}
    if not legacy and len(roles) != len(rel.d.model.dimensions):
        raise agent.Repair("角色标签不能唯一绑定。")
    if previous and not legacy:
        require(previous.release_id == rel.row.id, "complex_context", "前次记录不属于本次定义。")
        if isinstance(rel.d, Scoped):
            tree(previous)
        else:
            require(previous.logic is None, "unsupported_logic", "手工定义无法继承条件树。")
    target = previous.period if previous else None
    ref = previous.reference if previous else None
    inherited = list(previous.filters) if previous else []
    filters, tokens, edits = [], [], []
    groups = previous.groups if previous else []
    goals = set()
    method = contribution(rel.d.model)
    if previous and (set(previous.operations) - {"C01", "C02", "C04", method}
                     or previous.preferred or previous.implementation or previous.method != "auto"
                     or previous.reference and previous.reference.kind != "actual"):
        raise agent.Repair("前次含独立操作、固定路径或特殊参照，不能无损继承，请重新提问。")
    seen = set()
    if not previous and not any(c.use == "metric" for c in reading.clauses):
        raise agent.Repair("未定位所问业务概念的原文，须逐段标注或请用户明确。")
    if len([c for c in reading.clauses if c.use == "group"]) > 1:
        raise agent.Repair("原问题需要多个分组。本阶段一次只能按一个角色分组，请追问用户选择，不能替用户省略。")
    for c in reading.clauses:
        use = c.use
        attached = {k for k, v in c.wire().items() if v and k not in {"use", "quote"}}
        if c.metric and c.metric not in (reading.metric, rel.d.model.name):
            raise agent.Repair("各段指标与选择不一致。")
        allowed = {"metric": {"metric"}, "period": {"period", "metric"}, "reference": {"period"}, "goal": {"goal"},
                   "group": {"role"}, "filter": {"role", "op", "members"}}
        if unused := attached - allowed.get(use, set()):
            raise agent.Repair(f"{c.quote} 包含未绑定的字段 {sorted(unused)}，请拆成独立分段。")
        key = use
        if key in seen and use in allowed and use not in ("filter", "goal"):
            raise agent.Repair(f"{use} 的绑定重复，请合并或追问。")
        seen.add(key)
        if c.metric and c.use != "metric":
            raise agent.Repair("指标名应标注在指标原文上。")
        if use in ("period", "reference") and not c.period:
            raise agent.Repair("期间缺少左闭右开日期。")
        if use == "period":
            target = c.period
        if use == "reference":
            ref = Reference(kind="actual", period=c.period)
        if use == "goal":
            if not c.goal:
                raise agent.Repair("请明确目标。")
            goals.add(c.goal)
        if use == "inherit" and not previous:
            raise agent.Repair("没有可沿用的上次记录。")
        if use in ("and", "or", "not", "open", "close"):
            tokens.append(use)
        if use in ("extend", "alternative", "replace"):
            if tokens and not legacy:
                raise agent.Repair("请在新条件前标明与上次条件的关系。")
            edits.append(use)
        if use in ("group", "filter"):
            if c.role not in roles:
                raise agent.Repair("业务角色只能使用目录中的名称。")
            k = roles[c.role]
            if use == "group":
                groups = [k]
            elif c.op == "clear":
                if len(inherited) != 1 or inherited[0].dimension != k or c.members:
                    raise agent.Repair("只可直接清空唯一的已有条件。复合逻辑请明确完整新范围。")
                edits.append("clear")
            else:
                if len(c.members) != 1 or not c.op:
                    raise agent.Repair("每段 filter 须指定操作和一个成员。多个条件分开标注，并保留连接和否定。")
                tokens.append(len(filters))
                filters.append(Constraint(dimension=k, op=c.op, members=c.members, wording=c.quote))
    if len(edits) > 1 or (edits and not inherited):
        raise agent.Repair("只有已限定的追问允许一个整体条件修改。")
    if edits == ["clear"]:
        if tokens:
            raise agent.Repair("清除与替换条件不可混用。")
        inherited = []
    elif edits and not filters:
        raise agent.Repair("缺少追问变更后的完整条件。")
    if inherited and filters and not edits:
        raise agent.Repair("请明确与前次条件的关系，按原话标注 extend、alternative 或 replace。")
    try:
        if inherited and filters and edits != ["replace"]:
            tokens = [i+len(inherited) if type(i) is int else i for i in tokens]
            logic = {"all" if edits == ["extend"] else "any": [_logic(previous), parse(tokens)]}
            filters = inherited + filters
        elif not tokens and inherited:
            logic, filters = _logic(previous), inherited
        else:
            logic = parse(tokens)
    except Refusal as error:
        raise agent.Repair(error.message) from None
    if not goals:
        goals.add("explain" if previous and method in previous.operations else "compare" if ref else "value")
    if not target or (goals - {"value"} and not ref):
        raise agent.Repair("缺少本期或比较依据，请补全或追问。")
    if goals == {"value"} and ref:
        raise agent.Repair("存在实际参照，目标应为比较或解释。")
    ops = ["C04"] if ref else ["C01"]
    if "explain" in goals:
        if not method:
            raise agent.Repair("该输出没有能回答变化贡献的已知方法，请确认是否仅作比较。")
        ops.append(method)
    if not legacy and not isinstance(rel.d, Scoped):
        if not _all(logic) or any(c.use in ("or", "not", "alternative") for c in reading.clauses):
            raise agent.Repair("该定义不能无损执行条件树。请改用可承接此逻辑的定义或明确条件。")
        logic = None
    q = Request(question=body.text, period=target, reference=ref, release_id=rel.row.id,
                source_ids=body.source_ids or (previous.source_ids if previous else []),
                operations=ops, groups=groups, filters=filters, logic=logic)
    bind(rel.d, q, "explore")
    return q


def destinations(reading, q, model):
    # Preserve occurrences, including identical restrictions in separate subtrees.
    leaf = len(q.filters) - sum(c.use == "filter" and c.op != "clear" for c in reading.clauses)
    targets = {"value": "C01", "compare": "C04", "explain": contribution(model)}
    routes = []
    for i, clause in enumerate(reading.clauses):
        use = clause.use
        if use == "goal":
            route = ["claim", targets[clause.goal]]
        elif use == "group":
            route = ["claim", "C02", *q.groups]
        elif use == "filter" and clause.op != "clear":
            route = ["filters", leaf, q.filters[leaf].dimension]
            leaf += 1
        elif use in ("period", "reference", "metric"):
            route = ["window", "target" if use == "period" else use] if use != "metric" else ["release", q.release_id]
        elif use in ("connective", "inherit"):
            route = [use]
        else:
            route = ["logic", "clear" if use == "filter" else use, digest(_logic(q))]
        routes.append({"clause": i, "destination": route})
    return routes


def _explain(q, model):
    if q.filters and q.logic is None:
        q = q.model_copy(update={"logic": _logic(q)})
    return explain(q, model)


def title(q, model, *, description=None):
    def period(w):
        return f"{w.start} 至 {w.end}（不含）"

    lines = [model.name, model.description if description is None else description, "本期 " + period(q.period)]
    if q.reference:
        lines.append("对照 " + period(q.reference.period or q.period.previous()))
    lines.append("各期、各输入共同限定　" + _explain(q, model))
    if q.groups:
        lines.append("分组 " + model.dimensions[q.groups[0]].label)
    if contribution(model) in q.operations:
        lines.append("分析变化贡献" + ("" if q.groups else "，在可证明的分区中自动选轴"))
    return lines


def token(p, q):
    return digest([identity(p), q.wire()])


def _meaning(c, model):
    if c.use == "metric":
        return "选择已发布定义 " + model.name
    if c.use in ("period", "reference"):
        return ("本期" if c.use == "period" else "对照期") + f" {c.period.start} 至 {c.period.end}（不含）"
    if c.use == "goal":
        return {"value": "本期数值", "compare": "两期数值及变化", "explain": "比较并分解变化贡献"}[c.goal]
    if c.use == "group":
        return f"按 {c.role} 分组"
    if c.use == "filter":
        if c.op == "clear":
            return f"清除前次唯一筛选 {c.role}"
        return c.role + (" 属于 " if c.op == "in" else " 排除 ") + f"「{c.members[0]}」"
    return {"and": "同时满足", "or": "任选其一", "not": "对后接条件或组取反",
            "open": "条件组开始", "close": "条件组结束", "inherit": "沿用下列未修改的前次条件",
            "extend": "与前次整组条件同时满足", "alternative": "与前次整组条件任选其一",
            "replace": "替换前次整组条件", "connective": "无执行作用，须核对这里是否遗漏限定、否定或目标"}[c.use]


def _preview(text, reading, q, rel, previous, prior, day, plan, *, legacy=False, archived=False):
    model = rel.d.model
    routes = destinations(reading, q, model)
    segments, offset = [], 0
    for clause, route in zip(reading.clauses, routes, strict=True):
        end = offset + len(clause.quote)
        segment = dict(start=offset, end=end, quote=clause.quote, use=clause.use,
                       meaning=_meaning(clause, model), destination=route["destination"])
        segments.append(dict(id=digest([q.wire(), segment]), **segment))
        offset = end
    require(text and offset == len(text) and "".join(s["quote"] for s in segments) == text,
            "intent_drift", "预览分段与原话不同。")
    uses = {c.use for c in reading.clauses}
    inheritance = []
    previous_scope = None
    if prior:
        for use, label in (("metric", "定义"), ("period", "本期"), ("reference", "对照期"),
                           ("group", "分组"), ("goal", "目标")):
            if use in uses or (use == "reference" and not prior.reference) or (use == "group" and not prior.groups):
                continue
            if use == "goal" and bool(prior.reference) != bool(q.reference):
                continue
            inheritance.append(label)
        if prior.filters:
            previous_scope = _explain(prior, model)
            if "replace" not in uses and not any(c.op == "clear" for c in reading.clauses):
                inheritance.append("前次整组筛选")
    goal = "explain" if contribution(model) in q.operations else "compare" if q.reference else "value"
    scope = "所列筛选共同作用于每个实际期间及全部计算输入，不单独改写任一分量。"
    visible = isinstance(rel.d, Scoped) and not legacy
    render = access.archived_description if archived else access.describe
    marker = {"execution_view": access.ARCHIVED_VIEW} if archived else {"glossary_version": access.GLOSSARY_VERSION}
    description, population = (render(rel.d) if visible
                               else (model.description, model.population))
    summary = title(q, model, description=description)
    summary.extend(["总体　" + population, scope])
    if model.unit:
        summary.append("单位　" + model.unit)
    for side, window in plan["windows"].items():
        role = "本期" if side == "target" else "对照期"
        summary.append(f"{role}时间界限　{window['from']} 至 {window['until']}（不含）")
    comparison = None
    if q.reference:
        comparison = model.policy.compare
        summary.append("比较方向　" + {
            "difference": "本期减对照期",
            "percentage_points": "本期减对照期，换算为百分点",
            "relative": "本期减对照期，再除以正的对照值，换算为百分比",
        }[comparison])
    if previous_scope:
        summary.append("变更前筛选　" + previous_scope)
    summary.append("目标　" + {"value": "本期数值", "compare": "两期数值及变化", "explain": "两期比较及变化贡献"}[goal]
                   + ("（未单独指定，请核对）" if "goal" not in uses else ""))
    if inheritance:
        summary.append("沿用　" + "、".join(inheritance))
    summary.append("请核对所有未执行的片段、否定与限定范围。分段完整不能证明理解完整。")
    execution = dict(metric=model.name, unit=model.unit, population=population,
                     windows=plan["windows"], clock=plan["clock"], comparison=comparison,
                     previous_scope=previous_scope, goal=goal, period=q.period.wire(),
                     reference=q.reference.wire() if q.reference else None,
                     groups=[model.dimensions[key].label for key in q.groups],
                     filters=[dict(f.wire(), label=model.dimensions[f.dimension].label) for f in q.filters],
                     logic=_logic(q), scope=scope, operations=plan["required"], sources=plan["sources"],
                     path=plan["path"], inheritance=inheritance)
    return dict(schema=4, text=text, release_id=q.release_id, version=rel.row.version,
                **(marker if visible else {}),
                learned=isinstance(rel.d, Scoped), zone=rel.d.binding.calendar.zone, today=day,
                previous=previous, segments=segments, summary=summary, execution=execution)


async def _previous(s, p, key):
    if not key:
        return None, None
    record = (await records.load(s, p, key))[key]
    require(record.kind == "analysis" and record.actor_id == identity(p),
            "no_context", "请选择本人的问数记录。")
    q = Request.model_validate(record.body["request"])
    require(len(q.groups) <= 1 and not q.as_of, "complex_context", "该查询范围不能无损继承。")
    return q, record.fingerprint


def _restore(trace, rel, sources):
    old = Request.model_validate(trace["prior"]) if trace.get("prior") else None
    reading = Reading.model_validate(trace["reading"])
    preview = trace["preview"]
    body = SimpleNamespace(text=preview["text"], source_ids=sources)
    q = assemble(reading, body, rel, old)
    expected = _preview(body.text, reading, q, rel, trace["previous"], old, preview["today"], trace["binding"],
                        legacy="glossary_version" not in preview and "execution_view" not in preview,
                        archived=preview.get("execution_view") == access.ARCHIVED_VIEW)
    require(expected == preview and trace["manifest"] == rel.row.fingerprint
            and trace["request_hash"] == digest(q.wire()) and trace["summary"] == expected["summary"]
            and trace["routes"] == destinations(reading, q, rel.d.model),
            "intent_drift", "问题、执行含义或分段用途已变化。")
    return q


def check_reading(trace, q, rel, *, actor_id=None):
    """Historical replay has no dependency on a live session or a fresh challenge."""
    require(isinstance(trace, dict) and trace.get("schema") in (3, 4)
            and trace.get("request_hash") == digest(q.wire()), "unbound_logic", "原问题缺少可复核的绑定。")
    try:
        if trace["schema"] == 4:
            confirmations.verify_receipt(trace)
            if actor_id is not None:
                require(trace["confirmation"]["actor"] == digest(actor_id),
                        "intent_drift", "原确认人与执行人不一致。")
            require(_restore(trace, rel, q.source_ids) == q, "intent_drift", "原执行请求与确认内容不同。")
            return
        old = Request.model_validate(trace["prior"]) if trace.get("prior") else None
        reading = Reading.model_validate(trace["reading"])
        rebuilt = assemble(reading, SimpleNamespace(text=q.question, source_ids=q.source_ids), rel, old, legacy=True)
        require(rebuilt == q and trace["summary"] == title(q, rel.d.model)
                and trace["routes"] == destinations(reading, q, rel.d.model),
                "intent_drift", "历史原话和绑定不同。")
    except (agent.Repair, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise Refusal("intent_drift", "无法重建原话及对应操作。") from exc


async def _recheck(s, p, trace, q, rel):
    old, stamp = await _previous(s, p, trace["previous"])
    require((old.wire() if old else None) == trace["prior"] and stamp == trace["previous_hash"]
            and confirmations.today(rel) == trace["preview"]["today"]
            and await confirmations.binding(s, p, rel, q, trace["preview"]["execution"]["logic"]) == trace["binding"],
            "stale_confirmation", "问数日期、原件、版本、执行路径或权限已变化。", status=409)


async def lookup(s, p, q):
    trace = await confirmations.accepted(s, p, token(p, q))
    rel = await authorize(s, p, q.release_id, purpose="explore")
    check_reading(trace, q, rel, actor_id=identity(p))
    await _recheck(s, p, trace, q, rel)
    # Do not return a previous authorization after a concurrent refusal, new
    # challenge, or an expiry while revalidating metadata and ownership.
    require(await confirmations.accepted(s, p, token(p, q)) == trace,
            "stale_confirmation", "执行前问数确认已变化。", status=409)
    return trace


async def _resolve(s, p, body):
    row = await confirmations.pending(s, p, body)
    choice = body.confirmation
    if choice.decision == "reject":
        await confirmations.settle(s, p, row)
        return {"rejected": True}
    trace = row.details["proposal"]
    rel = await authorize(s, p, trace["preview"]["release_id"], purpose="explore")
    require(not isinstance(rel.d, Scoped) or trace["preview"].get("glossary_version") == access.GLOSSARY_VERSION,
            "stale_confirmation", "执行条件的展示已更新，请重新生成预览。", status=409)
    try:
        q = _restore(trace, rel, body.source_ids)
    except (agent.Repair, ValueError, KeyError, TypeError, IndexError, AttributeError) as exc:
        raise Refusal("intent_drift", "无法重建原预览。", status=409) from exc
    require(token(p, q) == row.subject_id, "intent_drift", "问数目标已变化。", status=409)
    await _recheck(s, p, trace, q, rel)
    details = dict(trace, confirmation=confirmations.receipt(row, choice))
    check_reading(details, q, rel, actor_id=identity(p))
    await confirmations.settle(s, p, row, details)
    return {"request": q.wire(), **details}


async def understand(s, p, body):
    if body.confirmation is not None:
        return await _resolve(s, p, body)
    await confirmations.person(s, p)
    require(body.text.strip() and body.consent.approved, "consent", "请提供问题并确认模型调用授权。")
    previous, prior_hash = await _previous(s, p, body.previous)
    require(not previous or not body.source_ids or body.source_ids == previous.source_ids,
            "complex_context", "该来源范围不能无损继承。")
    options = await confirmations.options(s, p, body, previous)
    context = {"原话": body.text,
               "可执行目标": "value 本期，compare 两期原值与变化，explain 还包含变化贡献。限定条件适用于全部实际期间及计算输入。",
               "目录": {
                   k: [r.d.model.name, access.describe(r.d)[0], [v.label for v in r.d.model.dimensions.values()],
                       {"业务时区": r.d.binding.calendar.zone, "今天": day,
                        "定义": "学习" if isinstance(r.d, Scoped) else "手工"}]
                   for k, (r, day, _) in options.items()}}
    if previous:
        prior_definition = next(iter(options.values()))[0].d
        if isinstance(prior_definition, Scoped):
            tree(previous)
        context["前次"] = title(previous, prior_definition.model, description=access.describe(prior_definition)[0])

    async def interpret(obj):
        if isinstance(obj, dict) and set(obj) == {"question"} and isinstance(obj["question"], str) and obj["question"].strip():
            return obj["question"][:600]
        try:
            reading = Reading.model_validate(obj)
            hits = [item for k, item in options.items() if reading.metric in (k, item[0].d.model.name)]
            if len(hits) != 1:
                raise agent.Repair("请使用当前目录的唯一标识，歧义时向用户追问。")
            rel, day, source_stamp = hits[0]
            return rel.row.id, day, source_stamp, assemble(reading, body, rel, previous), reading
        except (Refusal, ValidationError) as exc:
            raise agent.Repair("请核对当前目录、段落用途、角色和带类型的操作。") from exc

    try:
        result, audit = await agent.ask(s, p, body.consent, PROMPT, context, interpret, tokens=1600)
    except Refusal as exc:
        if exc.code != "agent_incomplete":
            raise
        return {"question": "请明确本期、对照期、计算目标及各项条件的作用范围。",
                "diagnostics": exc.details.get("diagnostics", [])}
    if isinstance(result, str):
        return {"question": result}
    uid, day, source_stamp, q, reading = result
    rel = await authorize(s, p, uid, purpose="explore")
    require(day == confirmations.today(rel) and source_stamp == await confirmations.catalog_stamp(
        s, p, rel, q.source_ids), "stale_confirmation", "提议期间目录、日期或来源变化，请重新核对。", status=409)
    plan = await confirmations.binding(s, p, rel, q, _logic(q))
    require(plan["clock"]["civil"] == day, "stale_confirmation", "日期已变化，请重新核对。", status=409)
    preview = _preview(body.text, reading, q, rel, body.previous, previous, day, plan)
    details = dict(schema=4, routes=destinations(reading, q, rel.d.model), prior=previous.wire() if previous else None,
                   reading=reading.wire(), summary=preview["summary"], audit=[audit], previous=body.previous,
                   request_hash=digest(q.wire()), manifest=rel.row.fingerprint, previous_hash=prior_hash,
                   preview=preview, binding=plan, input_hash=confirmations.input_hash(body))
    return await confirmations.offer(s, p, token(p, q), details)
