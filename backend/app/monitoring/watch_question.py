"""Start a watch from a sealed answer. Only the server resolves object identities."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.api.coded import CodedHTTPException
from app.api.conversations import turn_access
from app.chat import intent_breakdown, meaning, object_filters
from app.chat.attribution_scope import comparison
from app.chat.direct_evidence import _to_decimal
from app.core.artifact_store import canonical_json, content_hash, load
from app.data.engine import masked_columns
from app.data.entities import list_entities
from app.data.names import name_key
from app.data.semantic_metrics import MetricInvalid, compile_metric_sql
from app.db.models import Run
from app.db.models_chat import ChatTurnJob
from app.db.models_monitoring import MetricWatch
from app.monitoring.watch_access import visible_watch_ids
from app.monitoring.watch_definition import watch_definition
from app.monitoring.subjects import extract_monitoring_target
from app.semantics.execution import BINDINGS, RECEIPT
from app.semantics.publication import ZONE


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    turn_id: str = Field(min_length=1, max_length=64)
    objects: list[str] = Field(default_factory=list, max_length=intent_breakdown.MAX_GROUPS)
    confirm_all: bool = False


def _refuse(message="原口径、数据授权或查询证据已变化，请重新问数后再建立监控。"):
    raise CodedHTTPException(409, message, "watch_question_changed")


@dataclass
class Question:
    public: dict[str, Any]
    scope: dict[str, str]
    group: str
    codes: dict[str, str]
    filter_names: dict[str, str]

    def resolve(self, pick: Selection) -> dict:
        if len(set(pick.objects)) != len(pick.objects) or not set(pick.objects) <= self.codes.keys():
            _refuse("请选择本次问数结果中列出的对象。")
        if self.group and not pick.objects:
            _refuse("请至少选择一个要持续检查的对象。")
        if pick.confirm_all != (not self.group and not self.scope):
            _refuse("请核对本次问数的业务范围，跟踪全部已授权对象需要单独确认。")
        target = {"mode": "overall", "split_by": []}
        if self.group:
            target = dict(mode="per_object", split_by=[self.group], include_parent_dims=False,
                          new_object_policy="require_approval", object_snapshot=[
                              {**self.scope, self.group: self.codes[ref]} for ref in pick.objects])
        return dict(metric_key=self.public["metric_key"], timezone=self.public["timezone"],
                    grain=self.public["grain"], scope=self.scope, explicit_all_scope=pick.confirm_all,
                    monitoring_target=extract_monitoring_target({"monitoring_target": target}))

    def labels(self, pick: Selection) -> list[dict[str, str]]:
        labels = [dict(dimension=k, value=v, name=self.filter_names[k]) for k, v in self.scope.items()]
        labels.extend(dict(dimension=self.group, value=self.codes[item["ref"]], name=item["label"])
                      for item in self.public["objects"] if item["ref"] in pick.objects)
        return labels


def _filters(binding, item, checked, entities):
    # A monitoring target must survive a second translation without changing.
    scope = checked.local_filters.get(binding.metric.key, {})
    if scope:
        params = meaning.metric_parameters(item)
        params.pop("metric")
        try:
            _, remapped = compile_metric_sql(binding.metric, source=binding.source, entities=entities,
                                             **{**params, "filters": scope})
        except MetricInvalid:
            _refuse()
        if remapped:
            _refuse()
    return scope


def _objects(turn_id, snap):
    # comparison() verified the labels against the current mapping and mask policy.
    origin = load(snap["group_origin"])
    labels, codes = origin["labels"], origin["codes"]
    options, values = [], {}
    for code, label in zip(codes, labels, strict=True):
        ref = content_hash(canonical_json([turn_id, label, code]))
        values[ref] = str(code)
        options.append(dict(ref=ref, label=label))
    return options, values


async def question(session: AsyncSession, turn_id: str) -> Question:
    if deps.restricted() and not deps.user_can_chat():
        raise CodedHTTPException(403, "当前账户无法使用问数。", "monitoring_forbidden")
    conversation, turn = await turn_access(session, turn_id)
    job = await session.get(ChatTurnJob, turn_id)
    if (conversation.kind != "chat" or conversation.archived or not job or job.status != "succeeded"
            or turn.status != "done" or not job.run_id or not job.request.get(BINDINGS)):
        _refuse()
    run = await session.get(Run, job.run_id)
    if not run or run.status != "succeeded" or (run.options or {}).get(BINDINGS) != job.request[BINDINGS]:
        _refuse()
    checked = await comparison(session, turn)
    if not checked or not checked.snapshots:
        _refuse()
    if any(s[meaning.OPTION].get("metric_exclusions") for s in checked.snapshots):
        _refuse("这次问数有排除条件，目前无法安全沿用。请写明要保留的业务对象，重新问数后再建立监控。")
    if any(s[meaning.OPTION].get("comparison_kind") for s in checked.snapshots):
        _refuse("本次比较的两个期间不相邻，无法沿用为连续监控。请单独查询要跟踪的指标。")
    if checked.reason or len(checked.metrics) != 1 or len(checked.snapshots) != 1:
        _refuse("请选择一个已核对的指标，按单日、完整周或完整月重新问数。")
    item, snap = checked.metrics[0], checked.snapshots[0]
    binding = checked.bindings[item["metric_key"]]
    if (snap.get(RECEIPT) != binding.receipt() or snap.get("no_data") or snap.get("group_issue")
            or not snap.get("rows") or not binding.metric.date_column or not item.get("grain")):
        _refuse()
    measure = 1 if item.get("comparison") else -1
    if any(not isinstance(row, list) or len(row) <= measure or not row or _to_decimal(row[measure]) is None
           for row in snap["rows"]) or (item.get("comparison") and len(snap["rows"]) != 2):
        _refuse("这次查询没有完整的指标值，请核实数据后再建立监控。")
    selection = await watch_definition(session, binding.definition_ref, key=binding.metric.key)
    entities = await list_entities(session)
    scope = _filters(binding, item, checked, entities)
    masked = {name_key(c) for c in masked_columns(binding.source.options)}
    if any(d["key"] in scope and name_key(d["column"].split(".")[-1]) in masked
           for d in binding.metric.dimensions or []):
        _refuse()
    group = item.get("metric_group") or ""
    choices, codes = [], {}
    if group:
        if group in scope:
            _refuse()
        choices, codes = _objects(turn_id, snap)
    names = object_filters.filter_names(item)
    if names.keys() != scope.keys():
        _refuse()
    public = dict(**selection, ref=binding.definition_ref, turn_id=turn_id,
                  grain=checked.grain, start=item["start"], end=item["end"],
                  timezone=binding.context.get("timezone") or ZONE.key,
                  filters=list(names.values()), objects=choices)
    return Question(public, scope, group, codes, names)


async def draft(session: AsyncSession, turn_id: str) -> dict:
    offer = await question(session, turn_id)
    matches = list(await session.scalars(select(MetricWatch).where(
        MetricWatch.draft_config["_question_origin"]["turn_id"].as_string() == turn_id,
    ).order_by(MetricWatch.created_at.desc())))
    allowed = set(await visible_watch_ids(session, deps.current_principal(), candidate_ids=[w.id for w in matches]))
    return {**offer.public, "watches": [dict(id=w.id, name=w.name, state=w.state) for w in matches if w.id in allowed]}


async def apply_selection(session, config, *, key, selection, existing=None):
    """Only a draft with the same verified scope can become the first immutable version."""
    try:
        pick = Selection.model_validate(selection)
    except ValidationError:
        _refuse("请从问数结果重新选择监控对象。")
    offer = await question(session, pick.turn_id)
    inherited = offer.resolve(pick)
    # The published calendar will be merged by watch validation. A form cannot
    # change the business cutoff or scope while claiming to inherit this answer.
    calendar_rules = {"skip_weekends", "non_working_days", "non_working_dates", "skip_calendar_tags",
                      "business_day_cutoff_hour", "shift_mode", "monitoring_target"}
    rule = config.get("rule", {})
    if (not isinstance(rule, dict) or calendar_rules.intersection(rule)
            or {"calendar_ref", "calendar_tags", "calendar"}.intersection(config)
            or config.pop("definition_ref", offer.public["ref"]) != offer.public["ref"]):
        _refuse("请沿用本次问数的口径、业务日历和跟踪范围。")
    if ((key and key != inherited["metric_key"])
            or any(k in config and config[k] != v for k, v in inherited.items())
            or existing and (existing.get("_question_origin") != pick.model_dump()
                             or any(existing.get(k) != v for k, v in inherited.items()))):
        _refuse("监控范围与原问数不一致，请从结果重新选择。")
    return {**config, **inherited, "_question_origin": pick.model_dump(),
            "question_labels": offer.labels(pick)}
