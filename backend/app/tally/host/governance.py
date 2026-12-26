"""Model review and binding approval are independent events. Only publication activates a release."""
from __future__ import annotations

from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.cluster.mutex import lock
from app.data.table_versions import pin_lock
from app.data import rls
from app.db.models import DataSource
from app.db.base import new_id
from app.db.models import SemanticMetric
from app.db.models_tally import TallyDraft, TallyEvent, TallyHead, TallyRecord, TallyRelease, TallyStudy, TallyWatch

from ..contracts import FORMAT, Json, digest, require
from ..tse.reader import describe_sources, describe_tables
from ..tsm.binding import Definition, Tables
from ..tsm.importer import signature
from ..tsm import graph
from . import native
from .access import Release, definition, event, manager, signer


def family(d: Definition) -> str:
    return digest([d.binding.space_id, d.model.object_id, d.binding.key])


def pin_metadata(meta: Json) -> Json:
    """Connection and field contracts, independent of the caller's mutable RLS membership."""
    return {"publication_id": meta.get("publication_id"), "manifest": meta.get("manifest"),
            "sources": {k: {"source": v["source"], "schemas": v.get("schemas", {})}
                        for k, v in meta["vector"].items()}}


async def check_native(s: AsyncSession, path: Tables, *, publishing: bool) -> None:
    if origin := path.native_metric:
        metric = await s.get(SemanticMetric, origin.id, populate_existing=True)
        require(metric and metric.status == "enabled", "metric_disabled", "原生指标已停用或不存在。")
        if publishing:
            require(signature(metric) == origin.definition_hash and origin.revision == metric.version,
                    "metric_changed", "原生指标已修订，请重新提取并复核。", status=409)


async def validate_bindings(s: AsyncSession, d: Definition, p: Principal, *, publishing: bool = True) -> Json:
    paths = {}
    for path in d.binding.implementations:
        if isinstance(path, Tables):
            await check_native(s, path, publishing=publishing)
            if isinstance(d, graph.Scoped):
                from ..editions import active
                require(d.program.domains and d.program.control and
                        (not publishing or d.program.evidence.get("method") == active("observation", True)["fingerprint"]), "untyped_release", "旧草稿须按已核对的字段类型重新试算。")
                meta = await describe_sources(s, d.program.links(), p)
                for sid, material in meta["vector"].items():
                    require(material["snapshot"] and not rls.has_rls_policies(await s.get(DataSource, sid)),
                            "control_visibility", "当前版本需使用范围完整、已获准且版本固定的输入。")
                    require(d.program.evidence["pins"].get(sid) == digest([
                        material["snapshot"], material["sha"], material["source"]]),
                        "trial_changed", "来源与试算批次不一致。")
            else:
                meta = await describe_tables(s, path, p)
        else:
            meta = await native.publication(s, path, p, formal=any(u != "explore" for u in d.binding.uses))
        paths[path.key] = pin_metadata(meta)
    evidence = {}
    for key, links in d.binding.evidence.items():
        meta = await describe_sources(s, {str(i): link for i, link in enumerate(links)}, p)
        evidence[key] = pin_metadata(meta)
    return {"paths": paths, "evidence": evidence}


def _changes(old: Json, new: Json, prefix: str = "") -> list[str]:
    paths = []
    for key in sorted(old.keys() | new.keys()):
        if key not in old or key not in new or old[key] != new[key]:
            path = prefix + key
            if isinstance(old.get(key), dict) and isinstance(new.get(key), dict):
                paths.extend(_changes(old[key], new[key], path + "."))
            else:
                paths.append(path)
    return paths


async def impact(s: AsyncSession, d: Definition, p: Principal) -> Json:
    manager(p)
    key = family(d)
    head = await s.get(TallyHead, key, populate_existing=True)
    old = (await s.get(TallyRelease, head.release_id)) if head else None
    require(not old or isinstance(d, graph.Scoped) == ("program" in old.manifest["definition"]),
            "format_change", "学习发布只能从原知识与绑定发起修订。")
    paths = _changes(definition(old).wire() if old else {}, d.wire())
    count, watches = 0, []
    if old:
        count = await s.scalar(select(func.count()).select_from(TallyRecord).where(TallyRecord.release_id == old.id))
        watches = list(await s.scalars(select(TallyWatch.id).where(TallyWatch.release_id == old.id)))
    risk = "new" if not old else "binding"
    if old and any(path.startswith(("model.", "program.")) for path in paths):
        risk = "presentation" if set(paths) <= {"model.aliases", "model.digits", "model.name"} else "definition"
    if not paths:
        risk = "republish"
    checked = await validate_bindings(s, d, p)
    identities = {}
    if isinstance(d, graph.Scoped):
        from ..tsm.identity import projections
        before = projections(definition(old), old.manifest["contracts"]) if old else {}
        after = projections(d, checked)
        identities = {k: digest(v) for k, v in after.items()}
        paths = _changes(before, after)
        if old:
            risk = next((k for k in after if before[k] != after[k]), "republish")
    return {"identities": identities, "family": key, "previous": head.release_id if head else None, "generation": head.generation if head else 0,
            "risk": risk, "changed": paths, "preserved_records": count, "pinned_watches": watches,
            "contracts": checked, "definition_hash": digest(d.wire())}


async def _current_learning(s, d):
    """Tie a *pending* learned draft to the study actually submitted, never to a newer answer.

    A published definition is immutable. Historical read/replay paths do not
    depend on the continued availability of the original private workspace.
    """
    if not isinstance(d, graph.Scoped):
        return
    program = d.program
    task = await s.scalar(select(TallyStudy).where(TallyStudy.id == program.study)
                          .execution_options(populate_existing=True).with_for_update())
    require(task and task.revision == program.revision, "stale_learning",
            "学习依据已有更新，请按当前业务决定重新核对候选和试算。", status=409)
    state = task.state
    trial = state.get("trial") or {}
    evidence = program.evidence
    require(trial and trial["rule"] == digest(state.get("proposal"))
            and digest(state["materials"]) == evidence.get("material")
            and trial.get("method") == evidence.get("method")
            and digest(trial.get("receipts")) == evidence.get("receipts")
            and trial.get("feedback") == evidence.get("feedback")
            and ("progress" not in state or state["progress"].get("can_submit") is True),
            "stale_learning", "试算、业务决定或审核条件已失效。", status=409)


async def submit(s: AsyncSession, d: Definition, p: Principal, *, expected: str | None) -> TallyDraft:
    await _current_learning(s, d)
    report = await impact(s, d, p)
    require(report["previous"] == expected, "stale_head", "当前生效版本已改变，请重新预览影响。", status=409)
    old = (await s.get(TallyRelease, expected)).manifest if expected else {}
    data = d.wire()
    same_model = old.get("definition", {}).get("model") == data["model"]
    same_binding = (old.get("definition", {}).get("binding") == data["binding"]
                    and old.get("contracts") == report["contracts"])
    if isinstance(d, graph.Scoped):
        previous = old.get("identities", {})
        same_model = previous.get("definition") == report["identities"]["definition"]
        same_binding = previous.get("binding") == report["identities"]["binding"]
    row = TallyDraft(**signer(p), family=family(d), previous_id=expected, definition=data, impact=report,
                     fingerprint=digest(data),
                     model_revision=old["model_revision"] if same_model else new_id(),
                     binding_revision=old["binding_revision"] if same_binding else new_id())
    s.add(row)
    await s.commit()
    return row


async def reviews(s: AsyncSession, draft_id: str) -> Json:
    events = await s.scalars(select(TallyEvent).where(TallyEvent.subject_id == draft_id)
                             .order_by(TallyEvent.created_at, TallyEvent.id))
    return {e.kind: {"id": e.id, "actor": e.actor, "verified": e.verified, "reason": e.reason,
                     "details": e.details, "at": e.created_at.isoformat()} for e in events}


async def review(s: AsyncSession, p: Principal, draft_id: str, *, step: Literal["model", "binding", "reject"],
                 reason: str, fingerprint: str) -> Json:
    manager(p, admin=step == "binding")
    async with lock("tally-review:" + draft_id):
        row = await s.get(TallyDraft, draft_id)
        require(row and row.fingerprint == fingerprint == digest(row.definition), "draft_changed",
                "草案不存在或审核内容不一致。", status=409)
        history = await reviews(s, draft_id)
        require(not {"published", "reject", step} & history.keys(), "review_closed", "该审核步骤已经完成。", status=409)
        if step != "reject":
            await _current_learning(s, graph.decode(row.definition))
        if step == "binding":
            current = await validate_bindings(s, graph.decode(row.definition), p)
            require(current == row.impact["contracts"], "binding_changed", "来源环境已改变，请重新审阅。", status=409)
        s.add(event(p, row.id, step, reason, definition=fingerprint, contracts=digest(row.impact["contracts"])))
        await s.commit()
        return await reviews(s, row.id)


async def publish(s: AsyncSession, p: Principal, draft_id: str) -> Release:
    manager(p, admin=True)
    draft = await s.get(TallyDraft, draft_id)
    require(draft, "draft_missing", "未找到此草案。", status=404)
    async with lock("tally-release:" + draft.family), lock("tally-review:" + draft_id), pin_lock():
        history = await reviews(s, draft_id)
        require({"model", "binding"} <= history.keys() and not {"reject", "published"} & history.keys(),
                "unapproved", "请先分别确认业务定义与本地绑定。", status=409)
        d = graph.decode(draft.definition)
        await _current_learning(s, d)
        head = await s.get(TallyHead, draft.family, populate_existing=True)
        require((head.release_id if head else None) == draft.previous_id
                and (head.generation if head else 0) == draft.impact["generation"],
                "stale_approval", "审批期间生效版本发生变化，请重新审阅。", status=409)
        checked = await validate_bindings(s, d, p)
        require(checked == draft.impact["contracts"] and digest(draft.definition) == draft.fingerprint
                and all(h["details"] == {"definition": draft.fingerprint, "contracts": digest(checked)}
                        for h in history.values()), "approval_drift", "审批后来源或内容发生变化。", status=409)
        version = (await s.scalar(select(func.max(TallyRelease.version)).where(
            TallyRelease.family == draft.family)) or 0) + 1
        uid = new_id()
        manifest = {"format": graph.FORMAT if isinstance(d, graph.Scoped) else FORMAT, "release_id": uid, "family": draft.family, "version": version,
                    "model_revision": draft.model_revision, "binding_revision": draft.binding_revision,
                    "definition": draft.definition, "contracts": checked, "approvals": history,
                    "previous": draft.previous_id, "published_by": signer(p)}
        if isinstance(d, graph.Scoped):
            from ..tsm.identity import projections
            ids = {k: digest(v) for k, v in projections(d, checked).items()}
            require(ids == draft.impact.get("identities"), "identity_drift", "语义或映射已变更，请重新预览。")
            manifest.update(identities=ids, evidence_revision=digest([ids["evidence"], history]))
        release = TallyRelease(**signer(p), id=uid, family=draft.family, space_id=d.binding.space_id,
                               object_id=d.model.object_id, binding_key=d.binding.key, version=version,
                               manifest=manifest, fingerprint=digest(manifest), draft_id=draft_id)
        if head:
            head.release_id = uid
            head.generation += 1
        else:
            head = TallyHead(family=draft.family, release_id=uid)
            s.add(head)
        s.add_all([release, event(p, draft_id, "published", release_id=uid),
                   event(p, uid, "activated", previous=draft.previous_id)])
        await s.commit()
        return Release(release, head, d)


async def activate(s: AsyncSession, p: Principal, release_id: str, *, generation: int, reason: str,
                   paused: bool, disabled: list[str]) -> Release:
    manager(p, admin=True)
    row = await s.get(TallyRelease, release_id)
    require(row, "release_missing", "发布不存在。", status=404)
    d = definition(row)
    async with lock("tally-release:" + row.family), pin_lock():
        head = await s.get(TallyHead, row.family, populate_existing=True)
        require(head and head.generation == generation, "stale_head", "启用配置已变化，请刷新。", status=409)
        if not paused:
            require(await validate_bindings(s, d, p, publishing=False) == row.manifest["contracts"],
                    "binding_changed", "原始来源已改变，不能直接恢复该发布。", status=409)
        s.add(event(p, row.id, "paused" if paused else "activated", reason, previous=head.release_id,
                    disabled=disabled, generation=generation + 1))
        head.release_id, head.paused, head.disabled = row.id, paused, disabled
        head.generation += 1
        await s.commit()
        return Release(row, head, d)
