"""Edit an authorized, evidenced business question. Never replay a transcript as state."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
import re

from app.chat import attribution_scope, clarification, intent, intent_breakdown, meaning, metric_choice, object_filters, period
from app.db.base import SessionLocal
from app.db.models import ConversationTurn, Run
from app.db.models_chat import ChatTurnJob
from app.semantics.execution import BINDINGS, receipts

_UNCERTAIN = "还不能确认要改哪些条件，已保留上一次查询。请说明要换的对象、时间或分组。"
_EXPIRED = "上次的查询范围无法继续使用，请重新写明指标、对象和日期。"
_PREFIX = re.compile(r"^(?:那(?:么)?|请|再|我想|帮我|换(?:成|到)|改(?:成|为)|只看|看(?:看|一下)?|查(?:一下)?|如果是|用|[，,\s])+")
_SUFFIX = re.compile(r"(?:的话|呢|怎么样|如何|是多少|多少|吧|啊|呀|了|[？?。，,！!\s])+$")
_UNDO = re.compile(r"(?:请|帮我)?(?:再)?(?:撤销|撤回|取消)(?:上一次|上次|这次|刚才的?|一次)?(?:修改|改动|操作)?|回到(?:上一次|上次|上一问|之前)(?:的条件)?")
_RESET = re.compile(r"(?:请|帮我)?(?:重新开始|换个话题|清空(?:对话)?上下文|开始新问题|不再沿用(?:上次)?条件)")
_CLEAR = re.compile(r"(?:取消|移除|清除|清空|不限(?:制)?|所有|全部)(.*?)(?:的?筛选(?:条件)?|的?限制)?")
_ALL = {"所有筛选", "全部筛选", "全部筛选条件", "所有筛选条件", "筛选条件", "筛选"}
_EXCLUDE = re.compile(r"(?:去掉|不含|不包含|排除|剔除|不算|不计入|不包括)(.+)")
_TOTAL = re.compile(r"合起来(?:看|算)?|合计|汇总|总计|不分组|取消分组")


@dataclass(frozen=True)
class Prior:
    subject: clarification.Subject
    context: dict
    scope: dict
    request: dict
    metric: object
    turn_id: str
    labels: dict
    undo: bool = False
    today: date | None = None
    run_id: str = ""
    terms: tuple[str, ...] = ()

    @property
    def label(self):
        return self.context.get("可更换对象", "")


def reset(text):
    return bool(_RESET.fullmatch(_SUFFIX.sub("", text.strip())))


def undo(text):
    return bool(_UNDO.fullmatch(_SUFFIX.sub("", text.strip())))


def _eligible(job, execution, sources):
    from app.api.deps import current_principal

    return (job and (job.principal or {}).get("user_id") == current_principal().user_id
            and job.actor == execution.actor and job.conversation_id == execution.conversation_id
            and job.status == "succeeded" and job.run_id and job.request.get("business")
            and job.request.get(BINDINGS)
            and {item["id"] for item in job.request.get("scope") or []} == set(sources))


async def previous(execution, sources, text):
    previous_id = execution.request.get("previous_turn")
    if not previous_id or reset(text) or not text or len(text) > 512:
        return None
    async with SessionLocal() as session:
        job = await session.get(ChatTurnJob, previous_id)
        if not _eligible(job, execution, sources):
            return None
        if undo(text):
            parent = job.request.get("business_parent")
            if not parent:
                return None
            job = await session.get(ChatTurnJob, parent)
            if not _eligible(job, execution, sources):
                return None
        subject = clarification.Subject.load(job.request["business"])
        if not (subject.selected or subject.members) or subject.published_selected or subject.options:
            return None
        run = await session.get(Run, job.run_id)
        if not run or run.status != "succeeded":
            return None
        scope = (run.options or {}).get(meaning.OPTION) or {}
        row = await session.get(ConversationTurn, job.id)
        verified = await attribution_scope.comparison(session, row)
        if not verified or not verified.bindings or receipts(verified.bindings) != job.request[BINDINGS]:
            return None
        items = scope.get("metrics") or [scope]
        revisions = tuple((item["metric_id"], item["metric_version"]) for item in items)
        if (tuple(scope.get("metric_exclusions") or ()) != subject.exclusions
                or revisions != (subject.members or (subject.selected,))):
            return None
        metric = verified.bindings[items[0]["metric_key"]].metric
        labels = object_filters.spoken_labels([d for d in metric.dimensions or [] if not d.get("contribution_only")])
        filters = scope.get("metric_filters") or {}
        if not all(labels.get(k) for k in filters):
            return None
        context = {"指标": "、".join(item["metric_name"] for item in items),
                   "起止": [scope.get("start"), scope.get("end")], "粒度": meaning.GRAINS.get(scope.get("grain")),
                   "筛选": object_filters.display_names(scope), "分组": scope.get("group_label", ""),
                   "可用维度": list(filter(None, labels.values()))[:16]}
        if len(filters) == 1:
            context["可更换对象"] = labels[next(iter(filters))]
        calendar = verified.bindings[metric.key].context or {}
        today = meaning.calendar_day(execution.request.get("anchor_ms"), calendar)
        terms = ()
        if subject.members:
            # A spoken alias can distinguish a metric from an equally named workflow.
            # Preserve that distinction when reconstructing a shared question.
            terms = tuple(_spoken_term(verified.bindings[item["metric_key"]].metric, subject.question)
                          for item in items)
            if not all(terms):
                return None
        return Prior(subject, context, scope, job.request, metric, job.id, labels, undo(text), today, job.run_id, terms)


def _spoken_term(metric, question):
    text = metric_choice._normalize(question)
    return next((t for t in sorted([metric.name, metric.key, *(metric.aliases or [])], key=len, reverse=True)
                 if next(metric_choice._occurrences(text, t), None)), "")


def _compose(prior, p, filters, group):
    """Reconstruct only verified operands. The normal planner checks each member again."""
    items = prior.scope.get("metrics") or [prior.scope]
    words = [v if prior.labels[k] in v else f"{prior.labels[k]} {v}" for k, v in filters.items()]
    if len(words) > 1:
        # Keep adjacent open dimensions from qualifying the same code twice.
        words = ["，".join(words)]
    if group:
        words.append(f"按{prior.labels[group]}分组")
    words.append("和".join(prior.terms or tuple(m["metric_name"] for m in items)))
    values = tuple((prior.labels[k] if prior.subject.members else k, v) for k, v in filters.items())
    return replace(prior.subject, question=" ".join(words), period=p, object_values=values,
                   exclusions=tuple(k for k in prior.subject.exclusions if k in filters),
                   object_date_text="", intent_kind="breakdown" if group else "lookup")


def _clear(text, prior, filters):
    if not (match := _CLEAR.fullmatch(text)):
        return False
    term = match[1]
    if term in _ALL or text in ("清空筛选", "清除筛选", "取消全部筛选", "取消所有筛选"):
        filters.clear()
        return True
    keys = [k for k in filters if term in (prior.labels[k], filters[k])]
    if len(keys) != 1:
        return False
    del filters[keys[0]]
    return True


async def amend(prior: Prior | None, question, reading, sources):
    from app.chat import intent_compare_edit, intent_compare_reply

    if reset(question):
        return None, "已清空沿用条件。请告诉我新的指标和时间范围。"
    if undo(question):
        return (prior.subject, "") if prior else (None, "没有可撤销的已核实修改，请重新说明指标和范围。")
    if not prior:
        return intent_compare_reply.amend(None, question, reading) if intent_compare_reply.candidate(question) else (None, "")
    async with SessionLocal() as session:
        named = await metric_choice.choose(session, question, sources)
        if named.metric or named.multiple or named.question:
            rest = _repeated_measure(prior, named, question, reading)
            if not rest:
                return await _switch(session, prior, named, question)
            question = rest
        if prior.scope.get("comparison"):
            single = intent_compare_edit.for_edit(prior)
            if not single:
                return None, _UNCERTAIN
            if intent_compare_edit.cancel(question):
                return single.subject, ""
            if intent_compare_reply.candidate(question):
                return intent_compare_reply.amend(single, question, reading)
            edited, issue = await _edit(session, single, question, reading)
            return intent_compare_edit.resume(prior, edited) if edited else (None, issue or _UNCERTAIN)
        if intent_compare_reply.candidate(question):
            return intent_compare_reply.amend(prior, question, reading)
        return await _edit(session, prior, question, reading)


def _repeated_measure(prior, named, text, reading):
    # “12月21日实收金额呢” repeats the metric but still refers to the same store.
    # A complete, standalone question starts a separate chain.
    if (not named.metric or named.metric.id != prior.metric.id or prior.subject.members
            or named.explicit_source):
        return ""
    explicit = re.match(r"那|改成|换成|还是|继续", text) or text.rstrip("？?。 ").endswith("呢")
    if not explicit and not (reading and reading.kind == "reply"):
        return ""
    for term in sorted([prior.metric.name, *(prior.metric.aliases or [])], key=len, reverse=True):
        hits = list(metric_choice._occurrences(text.casefold(), term))
        if len(hits) == 1:
            hit = hits[0]
            # Resolve a standalone total before stripping “的”. It can be
            # the only boundary marking a short date such as “12月22的”.
            if not explicit:
                dated = period.resolve_period(text, prior.today or meaning.business_day())
                if dated.start and dated.end and dated.grain == "total":
                    return ""
            rest = text[:hit.start()].rstrip().removesuffix("的") + " " + text[hit.end():]
            rest = _SUFFIX.sub("", _PREFIX.sub("", rest.strip())).strip()
            if rest and not period._multi_period(rest):
                return rest
    return ""


async def _switch(session, prior, choice, question):
    """A metric-only follow-up must not borrow a similarly named but unrelated dimension."""
    from app.semantics.publication import CalendarIssue, comparable_contexts
    from app.semantics.metric_access import _normalize

    metric = choice.metric
    if not metric or not re.match(r"那|只看|换(?:成|到)|改(?:成|为)|再看", question):
        return None, ""
    term = _SUFFIX.sub("", _PREFIX.sub("", question)).strip()
    if _normalize(term) not in {_normalize(t) for t in [metric.name, *(metric.aliases or [])]}:
        return None, ""
    if prior.scope.get("comparison") or prior.scope.get("metric_exclusions"):
        return None, "请先取消比较或排除条件，再更换指标。"
    original = prior.metric
    issue = "两个指标的业务日期或对象范围无法对应，请写明新指标的时间和对象。"
    if metric.source_id != original.source_id or not metric.date_column or not original.date_column:
        return None, issue
    try:
        await comparable_contexts(session, [original, metric])
    except CalendarIssue:
        return None, issue
    dims = [d for d in metric.dimensions or [] if not d.get("contribution_only")]
    labels = object_filters.spoken_labels(dims)
    def identity(m, d):
        return d.get("entity_key") or (m.table_name, d["column"], m.sql_template)
    keys = {}
    filters = prior.scope.get("metric_filters") or {}
    group = prior.scope.get("metric_group")
    for old in original.dimensions or []:
        key = old["key"]
        if key in filters or key == group:
            mapped = [d["key"] for d in dims if labels[d["key"]] == prior.labels[key]
                      and identity(metric, d) == identity(original, old)]
            if len(mapped) != 1:
                return None, issue
            keys[key] = mapped[0]
    subject = replace(prior.subject, members=(), selected=(metric.id, metric.version))
    updated = replace(prior, metric=metric, scope=metric_choice.bind({}, metric), labels=labels, subject=subject, terms=())
    return _compose(updated, subject.period, {keys[k]: v for k, v in filters.items()}, keys.get(group)), ""


async def _edit(session, prior, question, reading):
    original = prior.subject
    day = prior.today or meaning.business_day()
    p = original.period
    filters = dict(prior.scope.get("metric_filters") or {})
    group = prior.scope.get("metric_group")
    text = _SUFFIX.sub("", _PREFIX.sub("", question)).strip()
    if _TOTAL.fullmatch(text):
        return _compose(prior, replace(p, grain="total"), filters, None), ""
    if _clear(text, prior, filters):
        return _compose(prior, p, filters, group), ""
    exclude = _EXCLUDE.fullmatch(text)
    if exclude:
        text = exclude[1]
        if original.members or prior.metric.calc_mode != "expression":
            return None, "排除对象需要使用单个支持维度筛选的指标。"
    selected, issue = intent_breakdown._group(text, prior.metric, reading)
    if issue:
        return None, issue
    if selected:
        if original.members:
            return None, "请先选择一个指标，再按业务维度分组。"
        dim, _, text = selected
        group = dim["key"]
        text = text.strip()
    edit = period.resolve_period(text, day)
    if edit.reason:
        return None, edit.reason
    has_window = bool(edit.start and edit.end)
    if bool(edit.start) != bool(edit.end):
        return None, _UNCERTAIN
    if has_window:
        prior = replace(prior, subject=replace(original, calendar_day=day.isoformat()))
        p = replace(p, start=edit.start, end=edit.end)
    if edit.grain:
        p = replace(p, grain=edit.grain)
    if group and p.grain != "total":
        return None, "要改成按业务对象分组，还是继续按时间看趋势？请先汇总再切换分组。"
    if has_window or edit.grain:
        text = period.without_period(text).strip()
        text = _PREFIX.sub("", text).strip()
    if not text:
        if exclude:
            return None, _UNCERTAIN
        if not (selected or has_window or edit.grain):
            return None, _UNCERTAIN
    else:
        values = dict(intent.object_values(reading, replace(original, question=question), prior.metric)) if reading else {}
        changed, error = await metric_choice.segment(session, text, prior.metric, grain=p.grain, proposed=values)
        if error or not changed:
            if (exclude or has_window or edit.grain or selected or unbound_reply(question, reading)
                    or values or re.match(r"那|换成|改成|只看|排除|去掉|不含|取消|不限", question)):
                return None, error or _UNCERTAIN
            return None, ""
        if exclude:
            if len(changed) != 1 or set(changed).intersection(filters):
                return None, "该维度已有筛选，请先取消对应筛选再指定要排除的对象。"
            key = next(iter(changed))
            if not await _registered(session, prior.metric, key):
                return None, "排除对象需要核实业务名单，请先确认该对象的业务名称和编号。"
        filters.update(changed)
        result = _compose(prior, p, filters, group)
        excluded = (original.exclusions + (key,)) if exclude else tuple(k for k in original.exclusions if k not in changed)
        return replace(result, exclusions=excluded), ""
    return _compose(prior, p, filters, group), ""


async def _registered(session, metric, key):
    from app.data.entities import list_entities
    from app.db.models import DataSource

    source = await session.get(DataSource, metric.source_id)
    dim = next(d for d in metric.dimensions if d["key"] == key)
    matches = list(object_filters._entities(metric, dim, await list_entities(session), source))
    return bool(len(matches) == 1 and matches[0].members)


def unbound_reply(text, reading):
    raw = _SUFFIX.sub("", _PREFIX.sub("", text)).strip()
    return bool((reading and reading.kind == "reply")
                or re.match(r"(?:那(?:么)?)?(?:换成|改成|改为|去掉|排除|不含|剔除|只看|不限|取消|按.+(?:分组|拆开))", text)
                or (text.rstrip("？?。 ").endswith("呢") and not (reading and reading.metric_text))
                or object_filters._CODE.fullmatch(raw.casefold())
                or (raw and period.period_reply(text)))


def changes(prior, updated):
    """Name changed fields only. Their confirmed business values are already in questionScope."""
    before = prior.subject
    changes = []
    if before.selected != updated.selected or before.members != updated.members:
        changes.append("指标")
    if (before.period.start, before.period.end) != (updated.period.start, updated.period.end):
        changes.append("日期")
    if before.period.grain != updated.period.grain:
        changes.append("粒度")
    old = prior.scope.get("metric_filters") or {}
    if before.members:
        old = {prior.labels[k]: v for k, v in old.items()}
    if dict(updated.object_values) != old or before.exclusions != updated.exclusions:
        changes.append("筛选")
    if prior.scope.get("group_label") or updated.intent_kind == "breakdown":
        if (updated.intent_kind != "breakdown" or not prior.scope.get("group_label")
                or f"按{prior.scope['group_label']}分组" not in updated.question):
            changes.append("分组")
    if before.comparison_reply != updated.comparison_reply or (
            bool(prior.scope.get("comparison")) != (updated.intent_kind == "compare")):
        changes.append("比较期间")
    return changes
