"""Proposal-only modeling. Neither a model reply nor a trial can activate a release."""
from __future__ import annotations

from copy import deepcopy
from typing import Literal

from pydantic import Field, StrictBool
from sqlalchemy import update

from app.data.engine import masked_columns
from app.db.base import new_id
from app.db.models import DataSource
from app.db.models_tally import TallyEvent, TallyStudy
from app.ledger.docdraft import verify_quote

from ..contracts import Contract, Json, Member, Refusal, digest, require
from ..tse import reader
from ..tsm.binding import Calendar, FactBinding, Table, TableRef
from ..tsm.knowledge import Proposal
from ..tsm import graph, predicates
from . import agent, learning_turn
from .access import current_sources, identity, manager, validate_actor


class Source(Contract):
    source_id: Member
    table: Table


class Permission(Contract):
    consent: agent.Consent
    request_id: str = Field(default="", max_length=128)
    share_trial: StrictBool = False
    share_values: StrictBool = False
    acknowledge_action: str = Field(default="", max_length=32)


class Begin(Permission):
    materials: str = Field(min_length=5, max_length=24000)
    zone: str = Field(min_length=1, max_length=80)
    sources: list[Source] = Field(min_length=1, max_length=12)


class Continue(Permission):
    revision: int
    response: str = Field(min_length=1, max_length=6000)
    answer_kind: Literal["unspecified", "decision", "fact", "need_evidence", "correction"] = "unspecified"
    issue_id: str = Field(default="", max_length=128)
    scope: str = Field(default="", max_length=500)


class TrialMeter:
    """Local to one bounded modeling turn. Results do not enter the observation ledger."""
    def __init__(self, s, p):
        self.session, self.actor = s, p
        self.receipts = []

    async def begin(self, coordinate: str, **kw):
        await validate_actor(self.session, self.actor)
        self.receipts.append({"query_id": coordinate, **kw})

    async def received(self, coordinate: str, **kw):
        require(self.receipts[-1]["query_id"] == coordinate, "trial_receipt", "试算回执与请求不匹配。")
        self.receipts[-1].update(kw)


async def tables(s, choices: list[Source], p) -> Json:
    result = {}
    for i, choice in enumerate(choices):
        src = await s.get(DataSource, choice.source_id)
        require(src and src.enabled and src.readonly and src.origin in ("upload", "manual"),
                "unknown_source", "请选择已授权的只读表。")
        meta = (src.schema_cache or {}).get("tables", {}).get(choice.table)
        require(meta, "unknown_table", "请同步数据目录并重新选择表。")
        hidden = {k.split(".")[-1].casefold() for k in masked_columns(src.options)}
        columns = {c["name"]: str(c.get("type", "")) for c in meta["columns"]
                   if c["name"].casefold() not in hidden}
        result[f"T{i+1}"] = dict(**choice.wire(), name=src.name, columns=columns,
                                 snapshot_id=src.current_snapshot_id, source=reader.source_identity(src),
                                 domain=reader.domain(src, p))
    require(len({(t.source_id, t.table) for t in choices}) == len(choices),
            "duplicate_table", "同一张表只能选择一次。")
    return result


def projection(asset: Json, names: list[str]) -> FactBinding:
    return FactBinding(**{k: asset[k] for k in TableRef.model_fields}, date_column=names[0],
                       fields={f"c{i}": n for i, n in enumerate(names)})


async def read_trial(s, p, links):
    meter = TrialMeter(s, p)
    meta = await reader.describe_sources(s, links, p)
    raw, receipts = await reader.read(s, links, meta["vector"], p, periods=[], row_budget=50000,
                                      timeout=25, action=new_id(), attempt=1, meter=meter)
    return raw, receipts, meta["vector"]


PROMPT = """
你负责从原文和授权目录学习一个新业务量。先理解所求、总体、身份、时间、计算与例外。
每轮只能有一个动作，直接给出 JSON，不得有前导说明、多个指令或虚构工具。已有原文且含义明确时直接交付候选。
需要时可读取上下文或检查列值。只有原文支持多种口径时才给出不同计算候选并且必须追问最小差异。
一个输出只给一套完整计算规则，不把规则中的子条件、分组方式、条件的反例或数据质量检查拆成额外候选。
修订时只改最新业务决定涉及的部分，其他规则、身份、角色、名称、单位沿用已批准版本，调查假设不得作为正式依据。业务方明确裁决后只保留裁定的含义。已具备候选时不将可选展示方式或需要取数检查的事项作为未决条件。缺报永远交给系统独立核验，禁止当作零。区分一次性查询和长期规则。具体代码必须有资料或探查依据。
最终对象字段如下，所有引用只用目录中的表标识和原列名。
name 业务名称，unit 单位（百分数统一写 "%"），fact 和 roster 均为 {table:表标识,keys:[唯一键列],day:业务日期列}。
roster 是独立逐日应报清单，与事实键位置对应，缺少时填 null 并说明。day 已计入身份，keys 中不要重复 day。
axes 是字典 {可分析的分类列:业务角色名称}，不能用列表。variants 是数组，每项包含 meaning 业务含义、quote 连续原文引句、
population 只表示业务资料明确规定的统计总体条件，不能从某项局部条件猜测总体。没有总体限制用 null。
left 第一输入、right 分母输入或 null。每个输入 where 只写适用该项的条件。
顶层 types 可声明事实列的业务类型 {列名:"number"或"text"或"code"或"boolean"或"date"}。日期和身份键由角色决定，不填。默认沿用物理类型。文本列需要数值运算时，仅按业务依据声明 number，不能确定则追问。布尔量不等于编码。输入为 {op:"sum"或"count",field:数值列或计数时null,where:局部条件}。
条件用 {"all":[原子,原子]} 表示同时满足，用 {"any":[{"all":[原子]},{"all":[原子]}]} 表示选择，允许嵌套组合和 {"not":子条件}，禁止隐式逻辑，无限制用 null。每个原子 {field:列,op:eq/ne/gt/ge/lt/le/in/not_in/is_null/present之一,values:[原值]}。
每个 variants 元素的五个字段平级，right 不可置于 left 内。结构为 {"meaning":"…","quote":"…","population":null,"left":{"op":"…","field":null,"where":null},"right":null}，条件为非空时在对应位置替换 null。
总体和资格严格分层，population 已经限制过的条件不要写在 where，局部计入条件不能写进 population。quote 只摘原文的一段，不拼接。question 为需要业务确认的问题，无则空字符串。
unresolved 是其他仍缺少的必要条件字符串数组。不可表达的条件必须在此列出。确实缺少必要信息无法建模时仅返回 {question:问题}。
可选工具如下。
"""


def boolean(value):
    if value is None or value == []:
        return []
    try:
        return predicates.normalize(value)
    except Refusal as exc:
        raise agent.Repair(exc.message) from None


def validate_proposal(obj, tables, text):
    catalog = tables
    obj = deepcopy(obj)
    # Explicit quantifiers on the model wire, normalized DNF on the compiler wire.
    variants = obj.get("variants")
    for variant in variants if isinstance(variants, list) else []:
        if isinstance(variant, dict):
            for node, key in [(variant, "population"), (variant.get("left"), "where"),
                              (variant.get("right"), "where")]:
                if isinstance(node, dict):
                    node[key] = boolean(node.get(key))
    normalized = []
    for kind in ("fact", "roster"):
        link = obj.get(kind)
        if isinstance(link, dict) and isinstance(link.get("keys"), list) and link.get("day") in link["keys"]:
            # Day is always in the composite identity. Idempotently factor it out.
            link["keys"] = [col for col in link["keys"] if col != link["day"]]
            normalized.append(kind)
    prop = Proposal.model_validate(obj)
    locations = []
    for link in (prop.fact, prop.roster):
        if link:
            if link.table not in catalog or not {link.day, *link.keys} <= catalog[link.table]["columns"].keys():
                raise agent.Repair(f"映射 {link.wire()} 无效。table 只能填 {list(catalog)} 之一，day 和 keys 使用对应的原列名。")
    for item in prop.variants:
        extra = (item.columns() | prop.axes.keys()) - catalog[prop.fact.table]["columns"].keys()
        if extra:
            raise agent.Repair("未授权或不存在的事实列 " + str(sorted(extra)))
        if item.population and any(term.where == item.population for term in item.inputs().values()):
            raise agent.Repair("总体条件和输入条件完全重复。请按业务原文分别核对总体和每项局部计入资格。")
        try:
            graph.type_rule(prop, item, catalog)
        except Refusal as exc:
            raise agent.Repair(exc.message + " 请核对类型和业务依据，不能丢弃条件。") from None
        loc = verify_quote(text, item.quote)
        if not loc:
            raise agent.Repair("候选依据未在原文定位，请逐字引用连续原文。")
        locations.append(list(loc))
    return {"proposal": prop.wire(), "locations": locations, "question": prop.question,
            "factored_day": normalized}

async def check_scope(s, p, state):
    """Private drafts may contain previously visible values and investigation summaries."""
    from app.data.rls import has_rls_policies
    if state.get("previous"):
        from .access import authorize
        await authorize(s, p, state["previous"])
    for asset in state["tables"].values():
        src = await s.get(DataSource, asset["source_id"], populate_existing=True)
        require(src and src.enabled and src.readonly and reader.source_identity(src) == asset["source"]
                and (reader.domain(src, p) == asset["domain"] if "domain" in asset else not has_rls_policies(src)),
                "scope_changed", "资料的可见范围已变化，请按当前权限重新选取。", status=403)
    feedback = state.get("feedback") or {}
    if feedback.get("probe"):
        prior = await s.get(TallyEvent, feedback["probe"])
        require(prior and prior.actor_id == identity(p) and prior.subject_id == feedback["record"]
                and prior.kind == "probe_round", "missing_probe", "无法核对调查来源。", status=403)
        for source in prior.details["sources"]:
            await current_sources(s, p, source["vector"])


async def study(s, p, uid, revision=None):
    manager(p)
    row = await s.get(TallyStudy, uid, populate_existing=True)
    require(row and row.actor_id == identity(p), "study_missing", "找不到可访问的建模任务。", status=404)
    require(revision is None or row.revision == revision, "stale_study", "任务已有更新，请刷新。", status=409)
    await learning_turn.scope(s, p, row.state)
    return row


def view(row):
    result = {"id": row.id, "revision": row.revision, **row.state}
    result.setdefault("resources", {"history": "unknown"})
    return result


def prior_delta(prior, current):
    # Reconstruct backwards from the live study. Shared text remains in one copy.
    delta = {k: v for k, v in prior.items() if k != "materials" and (k not in current or v != current[k])}
    require(current["materials"].startswith(prior["materials"]), "lost_material", "学习修订必须保留原文。")
    prefix = {}
    for key in list(delta):
        if isinstance(delta[key], list) and isinstance(current.get(key), list):
            size = len(delta[key])
            if current[key][:size] == delta[key]:
                prefix[key] = size
                del delta[key]
    return dict(version=1, before=digest(prior), after=digest(current), prefix=prefix,
                characters=len(prior["materials"]), replaced=delta, added=sorted(current.keys() - prior.keys()))


def restore_prior(current, details):
    if "prior" in details:  # Original full revision event
        return deepcopy(details["prior"])
    change = details["delta"]
    require(change["version"] == 1 and change["after"] == digest(current),
            "study_history", "学习修订版本不对应。")
    result = {k: v for k, v in current.items() if k not in change["added"]}
    result.update(change["replaced"])
    for key, size in change.get("prefix", {}).items():
        result[key] = current[key][:size]
    result["materials"] = result["materials"][:change["characters"]]
    require(change["before"] == digest(result), "study_history", "无法复原原修订依据。")
    return deepcopy(result)


async def save(s, p, row, state, *, turn=None):
    await validate_actor(s, p)
    await check_scope(s, p, state)
    if not row:
        if turn is None:
            state = {**state, "origin": "revision"}
        row = TallyStudy(id=turn.uid if turn else new_id(), actor_id=identity(p), revision=1, state=state)
        s.add(row)
    else:
        from .access import event
        s.add(event(p, row.id, "study_revision", delta=prior_delta(row.state, state), revision=row.revision))
        res = await s.execute(update(TallyStudy).where(TallyStudy.id == row.id, TallyStudy.revision == row.revision)
                              .values(state=state, revision=row.revision+1))
        require(res.rowcount == 1, "stale_study", "任务已有更新，请刷新。", status=409)
    await s.commit()
    await s.refresh(row)
    return view(row)


async def _advance(s, p, row, state, request, *, evaluate=None):
    from agentlab_harness.agent.structured import invocation_meter
    kind = "trial" if evaluate else ("begin" if row is None else "answer")
    turn = learning_turn.Turn(s, p, state, row, request, kind)
    replay = await turn.reserve()
    if replay:
        return replay
    token = invocation_meter.set(turn.invoke)
    try:
        if evaluate:
            require(state.get("proposal"), "no_proposal", "请先补充业务材料。")
            state["trial"] = await evaluate(s, p, state, turn, request.period)
        else:
            from . import active_learning
            state = await active_learning.run(s, p, state, request.consent, turn)
        state = await turn.finish(state)
        return await save(s, p, row, state, turn=turn)
    except BaseException as exc:
        await turn.abort(exc)
        raise
    finally:
        invocation_meter.reset(token)


async def begin(s, p, request: Begin):
    manager(p)
    try:
        calendar = Calendar(zone=request.zone)
    except ValueError:
        raise Refusal("unknown_zone", "请选择业务日历使用的 IANA 时区。") from None
    state = {"object": "m_" + new_id(), "tables": await tables(s, request.sources, p),
             "zone": calendar.zone, "materials": request.materials}
    return await _advance(s, p, None, state, request)


async def respond(s, p, uid, request: Continue):
    row = await study(s, p, uid)
    state = deepcopy(row.state)
    if row.revision == request.revision:
        issue = state.get("progress", {}).get("issue_id")
        require(not request.issue_id or request.issue_id == issue, "stale_issue",
                "答复必须对应当前待决事项。", status=409)
        text = state["materials"] + "\n业务方补充或纠正（最新）：" + request.response
        require(len(text) <= 26000, "material_limit", "请拆分过长材料。")
        state["materials"] = text
    return await _advance(s, p, row, state, request)


async def manual_trial(s, p, uid, body, evaluate):
    row = await study(s, p, uid)
    return await _advance(s, p, row, deepcopy(row.state), body, evaluate=evaluate)
