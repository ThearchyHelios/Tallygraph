"""Interaction between published metrics, independent cards and their consumers."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping, Sequence

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.artifact_store import canonical_json, content_hash
from app.data.semantic_metrics import MetricConflict, MetricInvalid, confirmed_metric_links, preview_metric
from app.db.models_metrics import SemanticMetric
from app.db.models_modeling import ModelingCandidate
from app.db.models_monitoring import MetricWatch, MetricWatchVersion
from app.db.models_plans import AttributionPlan, PlanVersion, PlanWatch
from app.monitoring.plan_types import PlanDocument


@dataclass
class MetricConsumers:
    workspace_id: str | None
    watches: dict[str, int] = field(default_factory=dict)
    plans: dict[str, int] = field(default_factory=dict)
    pinned_versions: dict[str, int] = field(default_factory=dict)
    metrics: dict[str, int] = field(default_factory=dict)

    @property
    def in_use(self) -> bool:
        return bool(self.watches or self.plans or self.metrics)

    def summary(self) -> dict[str, Any]:
        # Users who can maintain definitions do not necessarily own the dependent assets.
        return {"workspace_id": self.workspace_id, "watches": len(self.watches),
                "plans": len(self.plans), "metrics": len(self.metrics)}

    def require_independent(self) -> None:
        if self.workspace_id:
            raise MetricConflict("该指标由业务建模发布，请回到原建模工作区修改、核验并发布，或回退发布记录。")

    def require_unused(self) -> None:
        self.require_independent()
        if self.in_use:
            raise MetricConflict(
                f"该指标被 {len(self.watches)} 个监控、{len(self.plans)} 个归因方案、"
                f"{len(self.metrics)} 个指标引用。修改前请试算并确认影响，停用或删除前请先解除引用。"
            )

    def require_link_edit(self) -> None:
        # A factor can have upstream drivers of its own. Editing those links does
        # not alter the value read by its parent. Plans and watches pin versions.
        self.require_independent()
        if self.watches or self.plans:
            self.require_unused()


async def metric_workspaces(
    session: AsyncSession, rows: Sequence[SemanticMetric]
) -> dict[str, str | None]:
    """Resolve ownership without loading any monitoring, plan or dependency records."""
    owners = {row.key: row.owner_workspace_id for row in rows}
    # Older, shared publications may lack ownership, but the published target is still live.
    sources = {row.key: row.source_id for row in rows if not row.owner_workspace_id}
    if sources:
        published = select(ModelingCandidate).where(
            ModelingCandidate.kind == "metric", ModelingCandidate.status == "published",
            ModelingCandidate.target_ref.in_(sources.keys()),
        ).order_by(ModelingCandidate.updated_at.desc(), ModelingCandidate.id.desc())
        for candidate in await session.scalars(published):
            payload = candidate.baseline_payload or candidate.payload or {}
            source = (payload.get("technical") or {}).get("source_id") or payload.get("source_id")
            if not owners[candidate.target_ref] and (not source or source == sources[candidate.target_ref]):
                owners[candidate.target_ref] = candidate.workspace_id
    return owners


async def collect_watch_references(session: AsyncSession, impact: dict[str, MetricConsumers]) -> None:
    """Include both the draft and active metric without scanning unrelated plans or links."""
    watch, version = MetricWatch, MetricWatchVersion
    watches = select(watch.id, watch.revision, watch.metric_key, version.metric_key).outerjoin(
        version, and_(version.watch_id == watch.id, version.version == watch.active_version),
    ).where(watch.state != "archived", or_(watch.metric_key.in_(impact.keys()), version.metric_key.in_(impact.keys())))
    for wid, revision, draft, active in await session.execute(watches):
        for key in {draft, active} & impact.keys():
            impact[key].watches[wid] = revision


async def metric_consumers(
    session: AsyncSession, rows: Sequence[SemanticMetric]
) -> dict[str, MetricConsumers]:
    """Find current dependants in batches, including drafts and still-pinned older releases."""
    owners = await metric_workspaces(session, rows)
    impact = {key: MetricConsumers(workspace) for key, workspace in owners.items()}
    if not impact:
        return impact

    await collect_watch_references(session, impact)

    plan, release, pin = AttributionPlan, PlanVersion, PlanWatch
    for pid, revision, root, draft in await session.execute(select(plan.id, plan.revision, plan.metric_key, plan.draft)):
        for key in PlanDocument.model_validate(draft).references(root) & impact.keys():
            impact[key].plans[pid] = revision
    releases = select(release.plan_id, plan.revision, release.bindings, pin.watch_id, release.version).join(
        plan, plan.id == release.plan_id,
    ).outerjoin(pin, and_(pin.plan_id == release.plan_id, pin.version == release.version)).where(
        or_(release.version == plan.active_version, pin.watch_id.is_not(None))
    )
    for pid, revision, bindings, wid, number in await session.execute(releases):
        for key in bindings.keys() & impact.keys():
            impact[key].plans[pid] = revision
            if wid:
                impact[key].pinned_versions[f"{pid}/{wid}"] = number

    for mid, version_num, links in await session.execute(
        select(SemanticMetric.id, SemanticMetric.version, SemanticMetric.links).where(SemanticMetric.status == "enabled")
    ):
        for link in confirmed_metric_links({"links": links}):
            key = link.get("target_metric_key")
            if key in impact:
                impact[key].metrics[mid] = version_num
    return impact


def _number(value: Any) -> Decimal:
    try:
        num = Decimal(str(value))
        if num.is_finite():
            return num
    except InvalidOperation:
        pass
    raise MetricInvalid("核对值必须是有效数字，请确认所选期间有数据。", field="expected_value")


async def review_change(
    session: AsyncSession, row: SemanticMetric, fields: Mapping[str, Any], payload: Mapping[str, Any],
    trial: Mapping[str, Any], impact: MetricConsumers, *, include_unused: bool = False,
) -> dict[str, Any]:
    """Recompute both values on save. A receipt only identifies exactly what was reviewed."""
    impact.require_independent()
    if (not impact.in_use and not include_unused) or payload.get("expected_version") != row.version:
        raise MetricConflict("指标版本或使用情况有变化，请刷新后重新核对。")
    if (fields["key"] != row.key or fields["source_id"] != row.source_id
            or fields["status"] != "enabled" or fields["owner_workspace_id"] != row.owner_workspace_id):
        raise MetricConflict("被引用的指标不能更换标识、数据源或停用，请先解除引用。")
    if fields["default_time_grain"] != row.default_time_grain or (row.date_column and not fields["date_column"]):
        raise MetricConflict("已有引用依赖此指标的时间粒度和日期字段，请新建指标并迁移引用。")
    if {d["key"] for d in row.dimensions} - {d["key"] for d in fields["dimensions"]}:
        raise MetricConflict("已有引用可能依赖被移除的维度，请先迁移引用。")

    start, end = trial.get("date_from"), trial.get("date_to")
    if row.date_column or fields["date_column"]:
        try:
            if date.fromisoformat(start) > date.fromisoformat(end):
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise MetricInvalid("请填写要核对的完整起止日期，结束日期不能早于开始日期。") from exc
    elif start or end:
        raise MetricInvalid("此指标不含日期字段，请使用全量台账核对。")

    expected = _number(trial.get("expected_value"))

    async def scalar(**kwargs: Any) -> Any:
        result = await preview_metric(session, **kwargs, date_from=start, date_to=end, limit=2)
        rows = result["rows"]
        if result["truncated"] or len(rows) != 1 or len(rows[0]) != 1:
            raise MetricInvalid("核对期间必须只返回一个汇总数值。")
        _number(rows[0][0])
        return rows[0][0]

    previous = await scalar(metric_id=row.id)
    current = await scalar(definition=fields)
    if _number(current) != expected:
        raise MetricInvalid("新口径试算与业务台账不一致，请检查口径或核对期间。", field="expected_value")

    # New links get fresh server-generated IDs and timestamps at normalization time.
    reviewed = {**fields, "links": payload.get("links", row.links)}
    receipt = content_hash(canonical_json([
        row.id, row.version, reviewed, asdict(impact), start, end, str(expected), previous, current,
    ]))
    return {"previous_value": previous, "new_value": current, "change_impact": impact.summary(), "review_id": receipt}
