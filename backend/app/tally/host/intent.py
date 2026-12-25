"""Separate idiomatic understanding, binding, adversarial reading and execution."""
from __future__ import annotations

from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import select

from app.db.models_tally import TallyEvent

from ..contracts import Constraint, Contract, Member, MemberValue, Period, Reference, Refusal, digest, require
from ..tse.request import Request, explain, parse, tree
from ..tse.planning import bind
from ..tae.requirements import contribution
from . import agent, records
from .access import authorize, event, identity


class Question(Contract):
    text: str = Field(min_length=1, max_length=1000)
    consent: agent.Consent
    release_id: Member | None = None
    previous: Member | None = None
    source_ids: list[Member] = Field(default_factory=list, max_length=80)


class Clause(Contract):
    quote: str = Field(min_length=1, max_length=300)
    metric: Member | None = None
    use: Literal["metric", "period", "reference", "filter", "group", "goal", "inherit", "connective",
                 "and", "or", "not", "open", "close", "extend", "alternative", "replace"]
    period: Period | None = None
    role: Member | None = None
    op: Literal["in", "exclude", "clear"] | None = None
    members: list[MemberValue] = Field(default_factory=list)
    goal: Literal["value", "compare", "explain"] | None = None


class Reading(Contract):
    metric: Member
    clauses: list[Clause] = Field(min_length=1, max_length=40)


PROMPT = """
将原问题逐字分段并绑定到目录。只返回 {metric:目录里的唯一标识字符串,clauses:[...]}，metric 参数只放在最外层。
若目标或限制不明确，或要求超出能力，只返回 {question:需要澄清的问题}，不可忽略限制或近似替换。
clauses 是数组，每段必须是独立对象，use 是单个字符串。各字段平级，不能嵌套在 use 内。
各段 quote 必须连续，原样拼接覆盖完整原句，包括标点，不重复。每类的对象格式如下（尖括号表示变量）。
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
不支持单独改变一个计算输入的定义、时间或限制，不支持任意脚本。"""
AUDIT = """
独立检查原话与绑定结果。逐字查找遗漏或多加的限制，尤其是排除、对象、比较方向、期间、分母范围和拆解目标。
检查原话中有没有把实质业务条件标成连接词、指标、目标或沿用。检查追问是否只变更指定部分。
当存在遗漏、歧义、不受支持或范围改变，返回 {"question":"需要核实的具体业务问题"}。
确认完全对应才返回 {"verified":true}。"""


def normalize(text):
    return " ".join(text.split())


def assemble(reading, body, rel, previous):
    original = normalize(body.text)
    # Strip whitespace between segments only. An internal space can distinguish business codes.
    joined = normalize("".join(c.quote for c in reading.clauses))
    rest = body.text
    mismatched = False
    problems = []
    for c in reading.clauses:
        rest = rest.lstrip()
        if not rest.startswith(c.quote):
            mismatched = True
            break
        rest = rest[len(c.quote):]
    if mismatched or rest.strip():
        pos = next((i for i, (a, b) in enumerate(zip(original, joined)) if a != b), min(len(joined), len(original)))
        problems.append(f"分段拼接不符，首处差异，原文 {original[pos:pos+15]!r}，拼接 {joined[pos:pos+15]!r}。"
                        "请保留全部标点，不得遗漏或重复。")
    periods = [c.use for c in reading.clauses if c.period]
    if periods and (len(periods) > 2 or periods.count("reference") > 1
                    or len(periods) - periods.count("reference") > 1):
        problems.append("期间角色重复。请区分本期 use=period 与对照期 use=reference，各只能有一段。"
                        "不清楚比较方向时请追问。")
    if problems:
        raise agent.Repair("".join(problems))
    roles = {v.label: k for k, v in rel.d.model.dimensions.items()}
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
            logic = {"all" if edits == ["extend"] else "any": [tree(previous), parse(tokens)]}
            filters = inherited + filters
        elif not tokens and inherited:
            logic, filters = tree(previous), inherited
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
            route = ["logic", "clear" if use == "filter" else use, digest(tree(q))]
        routes.append({"clause": i, "destination": route})
    return routes


def title(q, model):
    def period(w):
        return f"{w.start} 至 {w.end}（不含）"

    lines = [model.name, model.description, "本期 " + period(q.period)]
    if q.reference:
        lines.append("对照 " + period(q.reference.period or q.period.previous()))
    lines.append("各期、各输入共同限定　" + explain(q, model))
    if q.groups:
        lines.append("分组 " + model.dimensions[q.groups[0]].label)
    if contribution(model) in q.operations:
        lines.append("分析变化贡献" + ("" if q.groups else "，在可证明的分区中自动选轴"))
    return lines


def token(p, q):
    return digest([identity(p), q.wire()])


async def lookup(s, p, q):
    row = await s.scalar(select(TallyEvent).where(TallyEvent.subject_id == token(p, q),
                          TallyEvent.kind == "bound_question", TallyEvent.actor_id == identity(p))
                         .order_by(TallyEvent.created_at.desc()))
    require(row, "unbound_question", "原话或条件已改变，请重新绑定并核对。")
    check_reading(row.details, q, await authorize(s, p, q.release_id))
    return row.details


def check_reading(trace, q, rel):
    from types import SimpleNamespace
    from pydantic import ValidationError
    require(trace and trace.get("schema") == 3 and trace.get("request_hash") == digest(q.wire()),
            "unbound_logic", "旧问题未留存完整逻辑，请重新理解原话。")
    try:
        old = Request.model_validate(trace["prior"]) if trace.get("prior") else None
        rebuilt = assemble(Reading.model_validate(trace["reading"]),
                           SimpleNamespace(text=q.question, source_ids=q.source_ids), rel, old)
    except (agent.Repair, ValidationError) as exc:
        raise Refusal("intent_drift", "无法从原话分段恢复绑定条件。") from exc
    require(rebuilt == q and trace["summary"] == title(q, rel.d.model)
            and trace["routes"] == destinations(Reading.model_validate(trace["reading"]), q, rel.d.model),
            "intent_drift", "问题逻辑、期间、操作或条件去向与确认结果不同。")


async def understand(s, p, body):
    from .gateway import catalog

    previous = None
    if body.previous:
        record = (await records.load(s, p, body.previous))[body.previous]
        require(record.kind == "analysis", "no_context", "请选择可沿用的问数记录。")
        previous = Request.model_validate(record.body["request"])
        require(len(previous.groups) <= 1
                and not previous.as_of and (not body.source_ids or body.source_ids == previous.source_ids),
                "complex_context", "该查询范围不能无损继承。")
    options = {}
    for item in (await catalog(s, p))["releases"]:
        if not item["learned"] or item["needs_types"] or item["paused"] or (body.release_id and body.release_id != item["release_id"]):
            continue
        if previous and previous.release_id != item["release_id"]:
            continue
        if body.source_ids:
            rel = await authorize(s, p, item["release_id"])
            if not {t.source_id for t in rel.d.program.sources.values()} <= set(body.source_ids):
                continue
        options["M" + str(len(options)+1)] = item
    require(0 < len(options) <= 50, "no_metric", "请缩小目录或确认所选发布和授权来源。")
    context = {"原话": body.text,
               "可执行目标": "value 返回本期，compare 包括两期原值与差额，explain 还包含变化贡献。"
                         "未指定分组时由系统从可证明分区自动选轴，无需指定算法。明确要求的维度不可替换。"
                         "可分段提出多个相容目标，不支持多组并列拆解或确立因果。",
               "目录": {
        k: [v["name"], v["description"], [d["label"] for d in v["dimensions"].values()],
            {"业务时区": v["calendar"]["zone"], "今天": datetime.now(ZoneInfo(v["calendar"]["zone"])).date().isoformat()}]
        for k, v in options.items()}}
    if previous:
        rel = await authorize(s, p, previous.release_id)
        context["前次"] = title(previous, rel.d.model)

    async def interpret(obj):
        if set(obj) == {"question"} and isinstance(obj["question"], str) and obj["question"].strip():
            return obj["question"][:600]
        reading = Reading.model_validate(obj)
        if sum(c.use == "group" for c in reading.clauses) > 1:
            return "识别出多个分组要求，当前一次只能核验一个分组。请明确此次保留的维度，或拆开问。"
        hits = [v for k, v in options.items() if reading.metric in (v["name"], k)]
        if len(hits) != 1:
            raise agent.Repair(f"请使用本次目录的唯一标识 {list(options)}，歧义时向用户追问。")
        rel = await authorize(s, p, hits[0]["release_id"])
        try:
            return rel, assemble(reading, body, rel, previous), reading
        except Refusal as exc:
            raise agent.Repair(exc.message) from None

    try:
        result, audit = await agent.ask(s, p, body.consent, PROMPT, context, interpret, tokens=1600)
    except Refusal as exc:
        if exc.code != "agent_incomplete":
            raise
        return {"question": "未得到可完整执行的解释。请分开说明本期、对照期和各组条件，明确哪些要同时满足、哪些任选以及排除范围。",
                "diagnostics": exc.details.get("diagnostics", [])}
    if isinstance(result, str):
        return {"question": result, "audit": [audit]}
    rel, q, reading = result
    lines = title(q, rel.d.model)

    async def review(obj):
        if set(obj) == {"verified"} and obj["verified"] is True:
            return None
        if isinstance(obj.get("question"), str) and obj["question"].strip():
            return obj["question"][:600]
        raise agent.Repair("须明确通过或给出具体问题。")

    doubt, check = await agent.ask(s, p, body.consent, AUDIT, {**context, "绑定": lines,
                                    "分段": reading.wire()}, review, steps=2, tokens=1700)
    audit = [audit, check]
    if doubt:
        return {"question": doubt, "audit": audit}
    details = {"schema": 3, "routes": destinations(reading, q, rel.d.model), "prior": previous.wire() if previous else None, "reading": reading.wire(), "summary": lines, "audit": audit, "previous": body.previous,
               "request_hash": digest(q.wire()), "manifest": rel.row.fingerprint}
    s.add(event(p, token(p, q), "bound_question", **details))
    await s.commit()
    return {"request": q.wire(), **details}
