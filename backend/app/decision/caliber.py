"""Read one scoped, issued figure through the same evidence boundary as QueryCore."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentlab_harness.decision.schema import parse_utc_iso
from app.api import deps
from app.apps.access import caliber_role
from app.apps.versions import is_published
from app.core.artifact_store import graph_hash
from app.db.models import Run, Workflow, WorkflowVersion
from app.engine.evidence_reader import metric_cards, open_masks, read_sealed, resolve_metric_masks
from app.engine.validation import metric_quality


async def _issued_run(db: AsyncSession, wf: Workflow, actor: Any, *, version: int, run_id: str | None,
                      inputs: dict[str, str], cutoff: datetime) -> str:
    snapshot = await db.scalar(select(WorkflowVersion).filter_by(workflow_id=wf.id, version=version))
    if (not snapshot or not is_published(snapshot, current=wf.published_version)
            or (actor.mode != "off" and not actor.at_least("builder")
                and not await caliber_role(db, actor, wf.id, version))):
        raise ValueError("没有可用的已发布版本")
    stmt = select(Run.id, Run.input).where(
        Run.workflow_id == wf.id, Run.version == version, Run.status == "succeeded",
        Run.version_hash == (snapshot.graph_hash or graph_hash(snapshot.graph)),
        Run.run_class == "formal", Run.finished_at <= cutoff,
    ).order_by(Run.finished_at.desc(), Run.created_at.desc(), Run.id.desc())
    if run_id:
        stmt = stmt.where(Run.id == run_id)
    # Scan only input metadata until the newest exact scope matches. Do not
    # substitute an older result when the selected statement cannot be read.
    stream = await db.stream(stmt.execution_options(yield_per=64))
    try:
        async for selected_id, scope in stream:
            if run_id and not inputs:
                return selected_id
            if scope.keys() == inputs.keys() and all(
                str(scope[k]) == v and isinstance(scope[k], (str, int, float))
                for k, v in inputs.items()
            ):
                return selected_id
    finally:
        await stream.close()
    raise ValueError("未找到匹配的正式运行，请指定完整的报表参数或运行编号")


async def issued_metric(db: AsyncSession, actor: Any, wf_id: str, query: str, as_of: str
                        ) -> tuple[Workflow, Run, dict[str, Any], str]:
    """Query keys other than the selectors are the complete statement inputs."""
    fields = parse_qs(query, keep_blank_values=True, strict_parsing=True)
    selectors = {"run_id", "version", "card", "metric", "fact"}
    if any(len(values) != 1 or (key in selectors and not values[0].strip()) for key, values in fields.items()):
        raise ValueError("参数重复或缺少口径标识")
    params = {k: vs[0] for k, vs in fields.items()}
    params.pop("fact", None)
    metric_id = params.pop("metric", None)
    card_id = params.pop("card", None)
    run_id = params.pop("run_id", None)
    cutoff = parse_utc_iso(as_of)
    if cutoff is None:
        raise ValueError("无效的取证截止时间")
    # The decision clock records whole seconds.
    if "." not in as_of:
        cutoff += timedelta(microseconds=999999)
    wf = await db.get(Workflow, wf_id)
    if not wf or not wf.published_version or not await deps.can_read_workflow(actor, wf_id):
        raise ValueError("工作流未发布或当前账号无权使用")
    version = int(params.pop("version", wf.published_version))
    selected_id = await _issued_run(db, wf, actor, version=version, run_id=run_id, inputs=params, cutoff=cutoff)
    # Authorization can inspect ownership and monitoring metadata outside the input projection.
    run = await db.get(Run, selected_id)
    if run is None or not await deps.can_read_run(actor, run):
        raise ValueError("当前账号无权读取这次正式运行")
    sealed = await read_sealed(run.id)
    if not sealed.trusted:
        raise ValueError("正式运行证据未封存或核对失败")
    cards = {node: (artifact, card) for node, artifact, card in metric_cards(sealed)}
    matches = [(node, artifact, card, metric)
               for node, (artifact, card) in cards.items() if not card_id or node == card_id
               for metric in card["metrics"] if isinstance(metric, dict) and metric.get("id")
               and (not metric_id or metric["id"] == metric_id)]
    if len(matches) != 1:
        raise ValueError("没有唯一匹配的已出具指标，请核对口径卡和指标标识")
    node, artifact, card, metric = matches[0]
    _, hidden = await resolve_metric_masks(metric, node, artifact, sealed, open_masks(sealed), card=card)
    if hidden or metric_quality(metric)["status"] != "pass" or isinstance(metric.get("value"), (list, dict)):
        raise ValueError("该指标受遮罩保护或未通过取值质量检查")
    return wf, run, metric, artifact
