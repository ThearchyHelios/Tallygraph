"""Proposal-only modeling. Neither a model reply nor a trial can activate a release."""
from __future__ import annotations

from copy import deepcopy
from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, StringConstraints, model_validator
from sqlalchemy import select, update

from app.data.engine import masked_columns
from app.db.base import new_id
from app.db.models import DataSource
from app.db.models_tally import TallyEvent, TallyRelease, TallyStudy
from app.db.portable import json_eq

from ..contracts import Contract, Json, Member, Refusal, digest, require
from ..tse import reader
from ..tsm.binding import FactBinding, Table, TableRef
from ..tsm.knowledge import MetricTag, Proposal, PublishedMetric, composite, metric_catalog
from ..v2_contracts import DefinitionGraph
from ..v2_contracts.phase3_planning import _MAX_METRIC_DAG_DEPTH, _MAX_METRIC_RELEASES
from ..v2_contracts.tsm_ir import _ASSURANCE_RANK
from ..tsm import graph, predicates
from . import agent, learn_completeness, learn_eligibility, learn_registration, learn_signing, learning_turn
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
    observed_only: StrictBool = False
    materials: Annotated[str, StringConstraints(strip_whitespace=False, min_length=5, max_length=24000)]
    zone: str = Field(min_length=1, max_length=80)
    sources: list[Source] = Field(default_factory=list, max_length=12)
    # An ordered selection or an exact previously seen snapshot, never a grant.
    published_metrics: list[Member] | dict[MetricTag, PublishedMetric] = Field(
        default_factory=list, max_length=32, exclude_if=lambda v: not v)

    @model_validator(mode="after")
    def inputs(self):
        if not self.sources and not self.published_metrics:
            raise ValueError("请选择授权表或已发布指标。")
        if isinstance(self.published_metrics, dict):
            metric_catalog(self.published_metrics)
        return self


class ManualStudy(Contract):
    """Author an executable proposal without sending materials to a model."""
    materials: Annotated[str, StringConstraints(strip_whitespace=False, min_length=5, max_length=24000)]
    zone: str = Field(min_length=1, max_length=80)
    sources: list[Source] = Field(min_length=1, max_length=12)
    proposal: Proposal


class Continue(Permission):
    retry_format: StrictBool = False
    revision: StrictInt = Field(ge=1)
    consent: agent.Consent | None = None
    selection: learn_registration.Selection | None = None
    response: str = Field(default="", max_length=6000)
    answer_kind: Literal["unspecified", "decision", "fact", "need_evidence", "correction"] = "unspecified"
    issue_id: str = Field(default="", max_length=128)
    scope: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def one_action(self):
        if self.retry_format:
            if (not self.request_id or not self.consent or self.model_fields_set -
                    {"revision", "retry_format", "request_id", "acknowledge_action", "consent"}):
                raise ValueError("重试只接受新操作编号、原修订和本轮模型授权，不能附加答复或共享数据")
        elif self.selection is not None:
            if (not self.request_id or not self.issue_id or self.model_fields_set -
                    {"revision", "issue_id", "request_id", "selection", "acknowledge_action"}):
                raise ValueError("登记需要原事项、修订及操作编号，且不能与模型补充混发")
        elif not self.response or not self.consent:
            raise ValueError("新材料需要原文和本轮授权")
        return self


class TrialMeter:
    """Local to one bounded modeling turn. Results do not enter the observation ledger."""
    def __init__(self, s, p, turn=None):
        self.session, self.actor, self.turn = s, p, turn
        self.receipts = []

    async def begin(self, coordinate: str, **kw):
        await validate_actor(self.session, self.actor)
        self.receipts.append({"query_id": coordinate, **kw})
        if self.turn:
            read = self.turn.usage["reads"][-1]
            read.update(dispatched=True, trial_queries=self.receipts)
            await self.turn.persist()
            await self.turn.check()

    async def received(self, coordinate: str, **kw):
        require(self.receipts[-1]["query_id"] == coordinate, "trial_receipt", "试算回执与请求不匹配。")
        self.receipts[-1].update(kw)
        if self.turn:
            read = self.turn.usage["reads"][-1]
            read.update(rows=sum(q["rows"] for q in self.receipts), receipts=len(self.receipts),
                        truncated=kw["evidence"].get("truncated", False))
            await self.turn.persist()
            await self.turn.check()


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
        result[f"T{i+1}"] = dict(**choice.wire(), name=src.name, columns=columns, column_order=list(columns),
                                 snapshot_id=src.current_snapshot_id, source=reader.source_identity(src),
                                 domain=reader.domain(src, p))
        labels = {c["name"]: {key: c[key] for key in ("display_name", "codebook") if c.get(key)}
                  for c in meta["columns"] if c["name"] in columns and (c.get("display_name") or c.get("codebook"))}
        if labels:
            result[f"T{i+1}"]["labels"] = labels
        roles = [c["name"] for c in meta.get("columns", ()) if c["name"] in columns
                 and c.get("semantic_role") in ("status", "category")]
        if roles:
            result[f"T{i+1}"]["status_fields"] = roles
    require(len({(t.source_id, t.table) for t in choices}) == len(choices),
            "duplicate_table", "同一张表只能选择一次。")
    return result


async def published_metrics(s, p, choices, *, zone, object_id, previous=None) -> Json:
    """Reopen current releases under the actor's exploration grant. Copy only reviewed business metadata."""
    from . import access

    expected = None
    if isinstance(choices, dict):
        try:
            refs = metric_catalog(choices, object_id=object_id, previous=previous)
            expected = {tag: PublishedMetric.model_validate(entry).wire() for tag, entry in choices.items()}
        except ValueError:
            raise Refusal("metric_catalog", "发布指标目录无效。") from None
        selected = {tag: ref.release_id for tag, ref in refs.items()}
    else:
        selected = {f"M{i + 1}": rid for i, rid in enumerate(choices)}
    require(0 < len(selected) <= 32 and len(set(selected.values())) == len(selected),
            "metric_catalog", "请选择至多 32 个不同的已发布指标。")
    resolved = {}

    async def resolve(rid, path, seen):
        # Only the selected roots get tags. Reopen nested pins under the same grant.
        seen.add(rid)
        require(rid not in path and len(path) < _MAX_METRIC_DAG_DEPTH and len(seen) <= _MAX_METRIC_RELEASES,
                "metric_unavailable", "发布指标依赖循环或超出上限。")
        if rid in resolved:
            return resolved[rid]
        # SQLAlchemy may still hold the release from a previous checkpoint.
        row = await s.get(TallyRelease, rid, populate_existing=True)
        try:
            require(row and row.space_id == "workspace" and row.object_id != object_id and rid != previous
                    and row.manifest.get("format") == "tallygraph/2"
                    and row.manifest.get("definition", {}).get("lifecycle") == "published",
                    "metric_unavailable", "指标必须是当前工作区内其他已发布版本。", status=403)
            release = await access.authorize(s, p, rid, purpose="explore")
            definition = DefinitionGraph.model_validate(release.row.manifest["definition"])
            require(definition.object_id == row.object_id and definition.space_id == row.space_id
                    and definition.binding.calendar.zone == zone,
                    "metric_scope", "指标身份、工作区或业务时区与本次授权不一致。", status=403)
            await access.check_release_labels(s, definition, definition)
            children, depth = {}, 1
            floor = _ASSURANCE_RANK[definition.assurance.minimum_publish_level]
            for node in definition.formulas.values():
                if not (ref := node.metric_ref):
                    continue
                child, calendar, height = await resolve(ref.release_id, (*path, rid), seen)
                require((child.object_id, child.version, child.fingerprint) ==
                        (ref.object_id, ref.version, ref.fingerprint) and calendar == definition.binding.calendar
                        and _ASSURANCE_RANK[child.assurance_level] >= floor and height < _MAX_METRIC_DAG_DEPTH,
                        "metric_unavailable", "无法核对依赖指标的固定版本、日历或保障级别。", status=403)
                children[ref.release_id] = child
                depth = max(depth, height + 1)
            metric = PublishedMetric.from_graph(definition, children, release_id=rid, version=row.version,
                                                fingerprint=row.fingerprint)
            resolved[rid] = metric, definition.binding.calendar, depth
            return resolved[rid]
        except (KeyError, TypeError, ValueError, AttributeError):
            raise Refusal("metric_unavailable", "无法核对指标的发布凭据。", status=403) from None

    result = {}
    for tag, rid in selected.items():
        metric, _, _ = await resolve(rid, (), set())
        result[tag] = metric.wire()
    require(expected is None or expected == result, "scope_changed", "已发布指标目录发生变化。", status=409)
    return result


def projection(asset: Json, names: list[str]) -> FactBinding:
    return FactBinding(**{k: asset[k] for k in TableRef.model_fields}, date_column=names[0],
                       fields={f"c{i}": n for i, n in enumerate(names)})


async def read_trial(s, p, links, *, period=None, turn=None):
    """Read the authorized projections once, bounded to the requested business window."""
    from app.data.engine import SnapshotTampered
    from app.data.table_versions import SnapshotMissing
    from sqlalchemy.exc import SQLAlchemyError
    meter = TrialMeter(s, p, turn)
    meta = await reader.describe_sources(s, links, p, windowed=bool(period))
    try:
        raw, receipts = await reader.read(
            s, links, meta["vector"], p, periods=[period] if period else [], row_budget=250000,
            timeout=25, action=turn.action_id if turn else new_id(), attempt=turn.usage["attempt"] if turn else 1,
            meter=meter)
    except (SnapshotMissing, SnapshotTampered):
        raise Refusal("snapshot_expired", "无法核对已选快照，请重新选择来源批次。", status=409) from None
    except (OSError, ValueError, SQLAlchemyError):
        raise Refusal("trial_read_failed", "读取未完成，请核对来源和访问权限。") from None
    require(len(receipts) == len(meter.receipts) == len(meta["vector"]) and all(
        r["query_id"] == q["query_id"] and r["row_count"] == q["rows"]
        and r["snapshot"] == q["evidence"]["snapshot"] and not r["truncated"]
        and r["statement_hash"] == q["evidence"]["statement_hash"]
        for r, q in zip(receipts, meter.receipts)), "trial_receipt", "查询与原始回执不一致。")
    return raw, receipts, meta["vector"]


def boolean(value):
    if value is None or value == []:
        return []
    try:
        return predicates.normalize(value)
    except Refusal as exc:
        rule = {"logic_limit": "逻辑组合超过可核验范围，请拆分条件。",
                "logic_op": "请使用可否定的原子条件运算。"}.get(
                    exc.code, "请显式标明 all、any、not 或原子条件，all 和 any 须带非空条件数组。")
        raise agent.Repair(rule) from None


def _type_repair(index, item, code):
    """Compiler errors may name physical inputs. Only return protocol paths and fixed constraints."""
    prefix = f"variants[{index}]"
    if code == "measure_type":
        paths = "、".join(f"{prefix}.{role}.field" for role, term in item.inputs().items() if term.field)
        return f"{paths} 求和必须使用数值列。十进制文本须经核对后在 types.* 声明 number。"
    if code == "unordered_type":
        return f"{prefix} 的 population 或 where 中，gt/ge/lt/le 仅适用于已确认的数值或日期列。"
    rule = {
        "unsafe_cast": "types.* 与列的物理类型不兼容。",
        "physical_type": "types.* 需要可无损绑定的列类型。",
        "binary_precision": "求和与比较须用精确数值。",
        "clock_required": "核对 fact.day、fact.date_kind 和业务时区。",
        "invalid_date": "日期常量必须是有效的 ISO 年月日。",
        "boolean_type": "布尔常量须为 true/false 或经确认的整数 0/1。",
        "text_type": "文本比较必须使用文本常量。",
        "invalid_code": "身份和编码只接受整数或文本常量。",
    }.get(code, "核对 types.* 与 population、where 中的值类型。")
    return f"{prefix} {rule} 请保留全部业务条件。"


def validate_proposal(obj, tables, text, *, metric_refs=None):
    catalog = tables
    obj = deepcopy(obj)
    # Explicit quantifiers on the model wire, normalized DNF on the compiler wire.
    variants = obj.get("variants")
    for index, variant in enumerate(variants if isinstance(variants, list) else []):
        if isinstance(variant, dict):
            for field, node, key in [("", variant, "population"), ("left.", variant.get("left"), "where"),
                                     ("right.", variant.get("right"), "where")]:
                if isinstance(node, dict):
                    try:
                        node[key] = boolean(node.get(key))
                    except agent.Repair as exc:
                        raise agent.Repair(f"variants[{index}].{field}{key} {exc}") from None
    normalized = []
    for kind in ("fact", "roster"):
        link = obj.get(kind)
        if isinstance(link, dict) and isinstance(link.get("keys"), list) and link.get("day") in link["keys"]:
            # Day is always in the composite identity. Idempotently factor it out.
            link["keys"] = [col for col in link["keys"] if col != link["day"]]
            normalized.append(kind)
    proposal = Proposal.model_validate(obj, context={"metric_refs": metric_refs or {}})
    return _validate_rules(proposal, catalog, text, normalized)


def _validate_rules(prop, catalog, text, normalized, *, calendar=None):
    from . import learn_tasks

    locations = []
    for role, link in (("fact", prop.fact), ("roster", prop.roster)):
        if link:
            learn_tasks.check_link(role, link, catalog)
    if prop.extended():
        for extra in prop.extra_facts:
            learn_tasks.check_link("extra_facts", extra, catalog)
        for i, item in enumerate(prop.variants):
            learn_tasks._check_edges(prop.relations + item.relations, prop.facts(), prop.fact, catalog)
            learn_tasks._check_layer_terms(prop, item, catalog)
            at = text.find(item.quote)
            if at < 0:
                raise agent.Repair(f"variants[{i}].quote 候选依据未在原文定位，请逐字引用连续原文。")
            locations.append([at, at + len(item.quote)])
        if not prop.fact:
            return dict(proposal=prop.wire(), locations=locations, question=prop.question, factored_day=normalized)
        if prop.extra_facts:
            # The normalized manual wire already has typed DNF. Check every
            # input against its own table instead of widening the base scope.
            for item in prop.variants:
                for op in item.inputs().values():
                    parent = prop.facts()[op.fact_id] if op.fact_id else prop.fact
                    term = op.model_copy(update={"fact_id": None})
                    local = item.model_copy(update={"left": term, "right": None})
                    basis = prop.model_copy(update={"fact": parent, "axes": {}, "types": {}, "roster": None}
                                            if parent is not prop.fact else {})
                    if not local.columns() <= catalog[parent.table]["columns"].keys():
                        raise agent.Repair("计算项只能引用所选事实列。")
                    graph.type_rule(basis, local, catalog, calendar=calendar)
            return dict(proposal=prop.wire(), locations=locations, question=prop.question, factored_day=normalized)
        locations.clear()
    columns = catalog[prop.fact.table]["columns"]
    learn_tasks.check_fields(prop.axes, prop.types, columns, prop.fact.day, prop.fact.keys)
    for index, item in enumerate(prop.variants):
        for role, term in item.inputs().items():
            if term.field and term.field not in columns:
                raise agent.Repair(f"variants[{index}].{role}.field 只能引用事实列，非比率必须 right=null。")
        clauses = [("population", item.population), *((k + ".where", v.where) for k, v in item.inputs().items())]
        for name, groups in clauses:
            for i, group in enumerate(groups):
                for j, atom in enumerate(group):
                    if atom.field not in columns:
                        raise agent.Repair(f"variants[{index}].{name}[{i}][{j}].field 只能引用事实列。")
        if item.population and any(term.where == item.population for term in item.inputs().values()):
            raise agent.Repair(f"variants[{index}].population 和输入 where 完全重复。请核对共同总体和局部条件。")
        try:
            graph.type_rule(prop, item, catalog, calendar=calendar)
        except Refusal as exc:
            raise agent.Repair(_type_repair(index, item, exc.code)) from None
        at = text.find(item.quote)
        if at < 0:
            raise agent.Repair(f"variants[{index}].quote 候选依据未在原文定位，请逐字引用连续原文。")
        locations.append([at, at + len(item.quote)])
    return {"proposal": prop.wire(), "locations": locations, "question": prop.question,
            "factored_day": normalized}

async def check_scope(s, p, state):
    """Private drafts may contain previously visible values and investigation summaries."""
    from app.data.rls import has_rls_policies
    if state.get("previous"):
        from .access import authorize
        await authorize(s, p, state["previous"])
    if snapshot := state.get("published_metrics"):
        current = await published_metrics(s, p, snapshot, zone=state["zone"], object_id=state["object"],
                                          previous=state.get("previous"))
        require(snapshot == current, "scope_changed", "已发布指标目录发生变化。", status=409)
    if state.get("proposal"):
        from .learn_inventory import checked_refs
        checked_refs(state, state["proposal"])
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


async def _refresh(s, row, p):
    from .learn_effort import measure
    await learn_eligibility.load_activity(s, row)
    await learn_signing.authenticate(s, row, p)
    row.recorded_effort = await measure(s, row)


async def study(s, p, uid, revision=None):
    manager(p)
    row = await s.get(TallyStudy, uid, populate_existing=True)
    require(row and row.actor_id == identity(p), "study_missing", "找不到可访问的建模任务。", status=404)
    require(revision is None or row.revision == revision, "stale_study", "任务已有更新，请刷新。", status=409)
    await learning_turn.scope(s, p, row.state)
    await _refresh(s, row, p)
    if row.journal:
        from sqlalchemy.orm.attributes import set_committed_value
        from .learning_events import StudyState
        set_committed_value(row, "state", StudyState(row.state, row.journal))
    return row


def _visible(state):
    return {k: deepcopy(v) for k, v in state.items()
            if k not in ("learning_events", "mandate", "review_basis", "knowledge")}


_READ_ONLY = {
    "prior_method": "学习方法已变更，原记录仅供复核。",
    "missing_evidence": "未找到试算的原始读取凭据。",
    "invalid_evidence": "原始读取凭据与试算回执不一致。",
    "invalid_trial": "无法核对本次试算的唯一读取回执。",
    "invalid_history": "当前修订无法与原始事件或派发记录核对。",
}


def _read_only_code(row):
    if learning_turn.prior_method(row.state):
        return "prior_method"
    gap = getattr(row, "learning_gap", None)
    return gap if gap in _READ_ONLY else "invalid_history"


def _require_current(row):
    if (not getattr(row, "learning_head", None) or row.learning_head != row.state.get("review_basis")
            or learning_turn.prior_method(row.state)):
        code = _read_only_code(row)
        raise Refusal(code, _READ_ONLY[code], status=409)


def view(row):
    result = {"id": row.id, "revision": row.revision, **_visible(row.state)}
    result.setdefault("resources", {"history": "unknown"})
    submit, check = learn_eligibility.projection(row)
    progress = result["progress"] = dict(can_submit=submit, verification=check,
                                         effort=getattr(row, "recorded_effort", None))
    if getattr(row, "learning_head", None):
        current = learn_signing.projection(row)
        facts = current["current"]
        progress.update(issue_id=learn_signing.issue_of(current))
        if current["kind"] == "trial":
            progress.update(status="data", reason="当前证据或授权不足。", resume="请核对登记、来源与试算回执。")
        elif current["kind"] in ("register", "restore"):
            progress.update(status="trial", needs_window=True, reason="本版登记需要重新试算。", resume="按登记期间试算。")
        elif current["kind"] in ("withdraw", "defer"):
            progress.update(status="material", reason="本次操作不授予送审资格。", resume="请核对待决项及原登记。")
        elif facts.get("question") and facts.get("interview_open"):
            progress.update(status="interview", reason="存在未决事项。", resume="请核对待决项。")
        elif facts.get("proposal_failed"):
            progress.update(status="error", reason="未取得完整的结构化提议。", resume="核实剩余额度和接入后补充材料。")
        else:
            progress.update(status="material", reason="尚未取得独立登记。", resume="请核对候选和适用范围。")
        enabled = bool(not row.in_flight and row.registration_grant)
        # The legacy registration view compiles a local-only graph. Never offer that
        # projection (or a local observation) as approval of a composite definition.
        if composite(facts.get("proposal")):
            check.update(trial_basis=False, probe_basis=bool(facts["tables"]) and check["probe_basis"])
            registration = None
        else:
            registration = learn_registration.present(facts, current, enabled)
        if registration:
            if active := getattr(row, "registration", None):
                registration.update(lifecycle=active.status, assurance_level=active.assurance_level,
                                    sealed_trial_id=active.sealed_trial_id, re_review_required=active.re_review_required)
                result["trust_label"] = learn_completeness.label(active.assurance_level if submit else "L1")
                if active.re_review_required:
                    progress.update(reason="本次试算出现了新的差异。", resume="请重新生成审核包，核对差异后再登记。",
                                    trial_readonly=True)
            pending = learn_completeness.observation_scope(facts)
            progress.update(registration=registration, issue_id=registration["issue_id"],
                            observation_allowed=bool(enabled and pending is not None and not facts.get("question")),
                            retained=pending or [],
                            reusable=bool(submit and enabled and facts.get("based_on") is None))
    else:
        code = _read_only_code(row)
        progress.update(trial_readonly=True, issue_id="", status="history",
                        reason=_READ_ONLY[code], resume="请以当前原件另行建模。" if code == "prior_method"
                        else "本版只读。请先复核原操作记录和读取凭据。")
    if getattr(row, "in_flight", False):
        progress.update(status="error", reason="另有操作进行中或结果未明。",
                        resume="核对操作记录，待操作结束或明确恢复后继续。")
    elif submit:
        progress.update(status="review", reason="已核对本版结构登记、来源和指定期间试算。",
                        resume="请核对登记及试算后选择送审。", needs_window=False)
    check["resume"] = progress["resume"]
    if progress["status"] != "interview":
        result["question"] = ""
        result["interview_open"] = False
    return result


def prior_delta(prior, current):
    # Reconstruct backwards from the live study. Shared text remains in one copy.
    delta = {k: v for k, v in prior.items() if k != "materials" and (k not in current or v != current[k])}
    require(current["materials"] == prior["materials"], "lost_material", "学习修订必须保留原文。")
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


async def replay(s, p, action):
    """Return a prior action only to its current authorized reader, without reviving a stale offer."""
    row = await study(s, p, action.study_id)
    if row.revision == action.revision:
        return view(row)
    require(row.revision > action.revision, "study_history", "操作早于可复核的修订。", status=409)
    events = await s.scalars(select(TallyEvent.details).where(
        TallyEvent.subject_id == row.id, TallyEvent.actor_id == identity(p),
        TallyEvent.kind == "study_revision"))
    history = {}
    for entry in events:
        revision = entry["revision"]
        require(revision not in history, "study_history", "修订记录不唯一。", status=409)
        history[revision] = entry
    state = row.state
    for revision in range(row.revision - 1, action.revision - 1, -1):
        require(revision in history, "study_history", "修订记录不完整。", status=409)
        state = restore_prior(state, history[revision])
    require(state.get("resources", {}).get("action") == action.id,
            "study_history", "无法对应原操作。", status=409)
    await learning_turn.scope(s, p, state)
    progress = dict(state.get("progress", {}), can_submit=False, status="history", issue_id="",
                    reason="这是先前操作的只读回执。", resume="请刷新当前修订后再继续。")
    for key in ("offer", "registration", "verification"):
        progress.pop(key, None)
    return {**_visible(state), "id": row.id, "revision": action.revision, "historical": True, "progress": progress}


async def save(s, p, row, state, *, turn=None, reuse_id=None):
    await validate_actor(s, p)
    await check_scope(s, p, state)
    if not row:
        if turn is None:
            state = {**state, "origin": "revision"}
            if state.get("previous") and not state.get("source_log"):
                from .access import authorize
                original = await authorize(s, p, state["previous"])
                state["source_log"] = [dict(kind="release", release=state["previous"],
                                           digest=digest(state["materials"]), base=digest(state["base"]),
                                           fingerprint=original.row.fingerprint, start=0,
                                           end=len(state["materials"]), revision=1, actor=identity(p))]
        uid = turn.uid if turn else (reuse_id or new_id())
        await learn_signing.seal(s, p, state, uid, 1, turn)
        row = TallyStudy(id=uid, actor_id=identity(p), revision=1, state=state)
        s.add(row)
    else:
        from .access import event
        require(row.revision + 1 == turn.revision and row.learning_head == row.state.get("review_basis"),
                "stale_study", "任务已有更新，请刷新。", status=409)
        state["review_basis"] = row.learning_head
        with s.no_autoflush:
            if turn.kind == "trial":
                await learn_registration.stage_trial(s, row, state, turn)
            last = await learn_signing.seal(s, p, state, row.id, row.revision + 1, turn)
            res = await s.execute(update(TallyStudy).where(
                TallyStudy.id == row.id, TallyStudy.actor_id == identity(p), TallyStudy.revision == row.revision,
                json_eq(TallyStudy.state, "review_basis", row.learning_head),
            ).values(state=state, revision=row.revision+1).execution_options(synchronize_session=False))
        require(res.rowcount == 1, "stale_study", "任务已有更新，请刷新。", status=409)
        if last["kind"] != "trial":
            await learn_registration.persist(s, row, state, last)
        s.add(event(p, row.id, "study_revision", delta=prior_delta(row.state, state), revision=row.revision))
    await s.commit()
    await s.refresh(row)
    await _refresh(s, row, p)
    return view(row)


def _trial_response(result):
    # The observation and its revocation have committed. Do not send a completed
    # turn back through abort(), which rolls back and releases failed requests.
    failure = (result.get("trial") or {}).get("review_failure")
    if failure and failure["code"] not in ("exception_coverage", "exception_limit"):
        raise Refusal(**failure, revision=result["revision"], action=result["resources"]["action"],
                      re_review_required=True)
    return result


async def _advance(s, p, row, state, request, *, evaluate=None):
    learn_signing.event_store()
    # A saved request from an older revision must still reach idempotent replay.
    # Refuse fresh work on a broken head before allocating a revision slot.
    if row is not None and row.revision == request.revision:
        _require_current(row)
        if evaluate or request.selection:
            require(not composite(state.get("proposal")),
                    "composite_proposal", "组合提议不能按本地事实口径试算或登记。")
    if row is not None and not evaluate and not request.selection:
        # The model receives only a transient consent index and the current facts.
        state["learning_events"] = await learn_signing.event_store().extraction_history(s, row)
    kind = "trial" if evaluate else ("begin" if row is None else "answer")
    turn = learning_turn.Turn(s, p, state, row, request, kind)
    async with learn_eligibility.reservation(row.id if row is not None else None):
        replay = await turn.reserve()
    if replay:
        return _trial_response(replay) if evaluate else replay
    try:
        if row is not None:
            _require_current(row)
        choice = getattr(request, "selection", None)
        if evaluate:
            require(state.get("proposal") and bool(state.get("control") or state["proposal"].get("roster")) != bool(request.observation),
                    "no_proposal", "需提供应报来源，或在无应报来源时单独确认探索范围。")
            if request.observation:
                from .learn_completeness import record
                control = {"tag": request.observation.batch.table} if request.observation.batch else None
                record(state, turn, request, await learn_signing.authority(s, p, state, control))
                require(state["observation"]["authority"] == await learn_signing.authority(s, p, state),
                        "batch_scope", "批次控制依据与数据来源重复或不可核实。")
            signed = learn_registration.confirmed(state)
            from . import learn_omissions
            if request.additional_status is not None:
                require(not signed and not request.observation, "status_frozen",
                        "已登记后的额外状态字段需重新核对。")
                learn_omissions.fields(state, request.additional_status)
                state["additional_status"] = sorted(request.additional_status)
            if request.reported is not None:
                state["reported"] = request.reported.wire()
            period = request.period
            if signed:
                from ..contracts import Period
                require(signed["authority"] == await learn_signing.authority(s, p, state),
                        "grant_changed", "原登记授权已失效，请重新登记。", status=403)
                require(not getattr(row.registration, "re_review_required", False), "exception_coverage",
                        "试算发现新的差异，请重新生成审核包并处理。")
                registered = Period.model_validate(signed["agreement"]["period"])
                require(period is None or period == registered, "period_changed", "期间变更需要重新登记。")
                period = registered
            state["trial"] = await evaluate(s, p, state, turn, period)
            if signed:
                # The approved option resolves earlier contrasts. Re-running the model's
                # diagnostic inquiry would look up its pre-registration cache key.
                from .learn_consequences import compare
                decisions = compare(state["mandate"]["original"]["variants"], scope=state["mandate"]["scope"],
                                    fingerprint=state["trial"]["binding"], feedback=None)
                for item in decisions:
                    item.update(status="eliminated", reason="verified_registration", evidence=signed["registration_id"])
                state["inquiry"] = dict(ask=False, decisions=decisions)
            elif state["trial"]["feedback"].get("graph_trial"):
                # TSE aggregate proofs do not assert member-level equivalence.
                state["inquiry"] = dict(ask=False, decisions=[])
            else:
                from .learn_inquiry import inspect
                report = await inspect(state, turn)
                state["inquiry"] = {k: v for k, v in report.items() if k != "actions"}
        elif choice:
            verified = (await learn_registration.verify_packet(s, p, row, choice.registration)
                        if choice.action == "register" else None)
            state.pop("inquiry", None)
            state["interview_open"] = False
            if choice.action == "withdraw" and getattr(row.registration, "re_review_required", False):
                state["mandate"]["re_review_required"] = True
            control = verified["control"] if verified else None
            authority_state = state
            if control and control.get("by_fact"):
                # During registration state still contains the prior offer. Pass
                # the actual pending selection to the same check used at replay.
                selected, _ = learn_registration.selected(
                    state["mandate"], {"index": choice.registration.variant_index}, control)
                authority_state = dict(state, proposal=selected)
            learn_registration.apply_selection(
                state, request.issue_id, choice, task_id=turn.uid, revision=turn.revision,
                action_id=turn.action_id, actor=identity(p), verified=verified,
                authority=await learn_signing.authority(s, p, authority_state, control))
        else:
            from . import active_learning
            if row is not None:
                prior = learn_signing.projection(row)
                state.pop("retry_of", None)
                if request.retry_format:
                    require(prior["kind"] == "propose" and prior["current"].get("proposal_failed") is True
                            and not prior["current"].get("proposal") and not prior["current"].get("mandate"),
                            "no_failed_proposal", "只能在未形成候选的失败版本上重试。", status=409)
                    state["retry_of"] = turn.usage["retry_of"] = prior["head"]
                else:
                    turn.attach_answer(state, prior)
            from .learn_inventory import pin
            # These inputs belong to the last proposal, not to the raw materials.
            for field in ("additional_status", "reported", "reconciliation", "control"):
                state.pop(field, None)
            pin(turn.uid, state)
            with turn.model_scope():
                state = await active_learning.run(s, p, state, request.consent, turn)
        state.pop("reconciliation", None)
        if state.get("reported") and state.get("trial"):
            from .learn_omissions import discrepancy
            state["reconciliation"] = discrepancy(state["reported"], state["trial"], state["proposal"]["unit"])
        state = await turn.finish(state)
        result = await save(s, p, row, state, turn=turn)
    except BaseException as exc:
        await turn.abort(exc)
        raise
    return _trial_response(result) if evaluate else result


async def begin_manual(s, p, request: ManualStudy):
    """Manual authors use the same packet, sealed trial and two reviews as other studies."""
    from . import learn_preflight
    manager(p)
    calendar = learn_preflight.start(request)
    catalog = await tables(s, request.sources, p)
    try:
        rules = _validate_rules(request.proposal, catalog, request.materials, [], calendar=calendar)
    except agent.Repair as exc:
        raise Refusal("invalid_mapping", str(exc)) from None
    state = dict(object="m_" + new_id(), tables=catalog, zone=calendar.zone, materials=request.materials,
                 authorship="manual", **rules)
    return await save(s, p, None, state)


async def begin(s, p, request: Begin):
    from . import learn_preflight

    manager(p)
    calendar = learn_preflight.start(request)
    state = {"object": "m_" + new_id(), "tables": await tables(s, request.sources, p),
             "zone": calendar.zone, "materials": request.materials}
    if request.published_metrics:
        state["published_metrics"] = await published_metrics(
            s, p, request.published_metrics, zone=calendar.zone, object_id=state["object"])
    if request.observed_only:
        state["observed_only"] = True
    return await _advance(s, p, None, state, request)


async def respond(s, p, uid, request: Continue):
    row = await study(s, p, uid)
    state = deepcopy(row.state)
    if row.revision == request.revision and not request.selection:
        _require_current(row)
        issue = learn_signing.issue_of(learn_signing.projection(row))
        require(not request.issue_id or request.issue_id == issue, "stale_issue",
                "答复必须对应当前待决事项。", status=409)
        used = len(state["materials"]) + sum(len(a["response"]) + len(a["scope"]) for a in state.get("answers", []))
        require(used + len(request.response) + len(request.scope) <= 26000, "material_limit", "请拆分过长材料。")
    return await _advance(s, p, row, state, request)


async def manual_trial(s, p, uid, body, evaluate):
    row = await study(s, p, uid)
    if composite(row.state.get("proposal")):
        from .trials import composite_turn
        return await composite_turn(s, p, row, body)
    return await _advance(s, p, row, deepcopy(row.state), body, evaluate=evaluate)
