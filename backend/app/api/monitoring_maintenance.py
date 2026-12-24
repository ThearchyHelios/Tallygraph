"""Organization preferences and reversible edits to existing watch drafts."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import deps
from app.api.monitoring import _preview_watch_config, _saved_watch_edits
from app.api.monitoring_plans import no_store
from app.auth.audit import record
from app.core.artifact_store import canonical_json, content_hash
from app.db.base import get_session, utcnow
from app.db.models import AuditEvent, Setting
from app.db.models_monitoring import MetricWatch
from app.monitoring.evaluator import opt_int
from app.monitoring.store import get_watches_health, list_watches
from app.monitoring.watch_access import visible_watch_ids
from app.monitoring.watch_context import merge_watch_config
from app.scheduler import cron

router = APIRouter(prefix="/api/monitoring/maintenance", tags=["monitoring"], dependencies=[Depends(no_store)])
KEY = "watch_preferences"
FIELDS = ("cron", "timezone", "max_queries", "max_seconds", "max_llm_calls")
STALE = "设置或监控已发生变化，请刷新后重新预览。"


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Preferences(Strict):
    cron: str | None = Field(default=None, min_length=1, max_length=128)
    timezone: str | None = Field(default=None, min_length=1, max_length=100)
    max_queries: int | None = Field(default=None, ge=1)
    max_seconds: int | None = Field(default=None, ge=5, le=300)
    max_llm_calls: int | None = Field(default=None, ge=0)

    @field_validator("cron", "timezone")
    @classmethod
    def validate_schedule(cls, value, info):
        if value is not None:
            if info.field_name == "cron":
                cron.parse(value)
            else:
                cron.zone(value)
        return value


class ChangeDefaults(Strict):
    revision: int = Field(ge=0)
    settings: Preferences


@router.get("/defaults")
async def defaults(session: AsyncSession = Depends(get_session)):
    item = await session.get(Setting, KEY, populate_existing=True)
    return item.value if item else {"settings": {}, "revision": 0}


@router.post("/defaults")
async def change_defaults(body: ChangeDefaults, session: AsyncSession = Depends(get_session)):
    deps.ensure_role("admin")
    prior = await defaults(session)
    if prior["revision"] != body.revision:
        raise HTTPException(409, STALE)
    value = dict(settings=body.settings.model_dump(exclude_none=True), revision=body.revision + 1,
                 updated_by=deps.current_principal().username or "本地管理员")
    if body.revision == 0:
        session.add(Setting(key=KEY, value=value))
    else:
        changed = await session.execute(update(Setting).where(
            Setting.key == KEY, Setting.value["revision"].as_integer() == body.revision,
        ).values(value=value).execution_options(synchronize_session=False))
        if changed.rowcount != 1:
            raise HTTPException(409, STALE)
    await record(session, "watch.defaults", "monitoring", KEY, data={"before": prior, "after": value})
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, STALE) from None
    return value


def selected_fields(config: dict) -> dict:
    result = {**(config.get("budget") or {}), "timezone": config.get("timezone"),
              "cron": (config.get("schedule") or {}).get("cron")}
    return {k: result[k] for k in FIELDS if result.get(k) is not None}


async def maintenance_items(session, principal, *, cursor, limit, q, issues):
    # Authorization includes every pinned version. Apply it in bounded windows,
    # then evaluate drift, coverage and incidents using the same health as detail.
    if cursor and not await visible_watch_ids(session, principal, watch_id=cursor):
        return [], None
    needle = q.strip().casefold()
    items, candidates = [], {}
    while True:
        window = await list_watches(session, cursor=cursor, limit=100)
        cursor = window["next_cursor"]
        matches = {w["id"]: w for w in window["items"] if needle in (w["name"] + " " + w["owner"]).casefold()}
        visible = set(await visible_watch_ids(session, principal, candidate_ids=list(matches)))
        candidates.update((wid, watch) for wid, watch in matches.items() if wid in visible)
        # Without a health filter only evaluate the displayed page. Gather enough
        # authorized rows for pagination before reading observations or coverage.
        if not issues and cursor and len(candidates) <= limit:
            continue
        ids = list(candidates) if issues else list(candidates)[:limit]
        statuses = await get_watches_health(session, ids)
        if len(statuses) != len(ids):
            raise HTTPException(409, STALE)
        for wid in ids:
            watch, health = candidates[wid], statuses[wid]
            if issues and health["healthy"] and not health["followup_count"] and watch["state"] != "paused":
                continue
            if len(items) == limit:
                return items, items[-1]["id"]
            items.append({
                **{key: watch[key] for key in ("id", "name", "owner", "state", "revision", "active_version",
                                                "latest_version", "last_checked_at")},
                **{key: health[key] for key in ("healthy", "definition_drifted", "followup_count",
                                                "quality_blocked_count", "schedule_coverage")},
                "draft": selected_fields(watch["draft_config"]),
                "notifications": len(watch["draft_config"].get("notifications") or []),
            })
        if not issues and len(candidates) > limit:
            return items, items[-1]["id"]
        if not cursor:
            return items, None
        candidates.clear()


@router.get("/overview")
async def overview(cursor: str | None = Query(None, max_length=32), limit: int = Query(20, ge=1, le=50),
                   q: str = Query("", max_length=320), issues: bool = False,
                   session: AsyncSession = Depends(get_session)):
    deps.ensure_role("builder")
    items, next_cursor = await maintenance_items(
        session, deps.current_principal(), cursor=cursor, limit=limit, q=q, issues=issues)
    events = await session.scalars(select(AuditEvent).filter_by(
        subject_kind="watch_batch", actor=deps.current_principal().username,
        action="watch.drafts",
    ).order_by(AuditEvent.at.desc()).limit(10))
    rows = list(events)
    refs = {i["id"] for e in rows for i in e.data["items"]}
    if not refs:
        return dict(items=items, next_cursor=next_cursor, receipts=[])
    ids = set(await visible_watch_ids(session, deps.current_principal(), candidate_ids=refs))
    revisions = dict((await session.execute(select(MetricWatch.id, MetricWatch.revision).where(
        MetricWatch.id.in_(refs.intersection(ids)), MetricWatch.state != "archived"))).all())
    receipts = [dict(id=e.id, at=e.at, count=sum(i["changed"] for i in e.data["items"]),
                     available=all(revisions.get(i["id"]) == i["revision"] + 1
                                   for i in e.data["items"] if i["changed"])) for e in rows
                if all(i["id"] in ids for i in e.data["items"])]
    return dict(items=items, next_cursor=next_cursor, receipts=receipts)


class Target(Strict):
    id: str = Field(min_length=1, max_length=32)
    revision: int = Field(ge=1)


class Batch(Strict):
    targets: list[Target] = Field(default_factory=list, max_length=50)
    settings: Preferences = Field(default_factory=Preferences)
    defaults_revision: int | None = None
    undo: str | None = None
    confirm: str | None = None


def _keep_model_budget(config: dict, patch: dict) -> bool:
    # With no explicit mode the watch validator infers AI assistance from a
    # positive limit. Raising a limit must never opt a rules-only watch in.
    budget = config.get("budget") or {}
    mode = budget.get("investigation_mode") or config.get("investigation_mode")
    return bool(patch.get("max_llm_calls")) and (
        str(mode).strip().lower() == "deterministic" or opt_int(budget, "max_llm_calls", 3) <= 0
    )


def revise(config: dict, patch: dict, *, replace: bool = False) -> dict:
    result = dict(config)
    for child, keys in (("schedule", ("cron",)), ("budget", FIELDS[2:])):
        old = dict(config.get(child) or {})
        for key in keys:
            if key in patch:
                old[key] = patch[key]
            elif replace:
                old.pop(key, None)
        if old or child in result:
            result[child] = old
    if "timezone" in patch:
        result["timezone"] = patch["timezone"]
    elif replace:
        result.pop("timezone", None)
    return result


@router.post("/drafts")
async def drafts(body: Batch, session: AsyncSession = Depends(get_session)):
    deps.ensure_role("builder")
    principal = deps.current_principal()
    ids = set(await visible_watch_ids(session, principal))
    settings = body.settings.model_dump(exclude_none=True)
    if body.undo:
        receipt = await session.get(AuditEvent, body.undo)
        if (not receipt or receipt.action != "watch.drafts" or receipt.subject_kind != "watch_batch"
                or receipt.actor != principal.username or settings or body.targets or body.defaults_revision is not None):
            raise HTTPException(409, STALE)
        targets = [(i["id"], i["revision"] + 1, i["before"]) for i in receipt.data["items"] if i["changed"]]
    else:
        if body.defaults_revision is not None:
            current = await defaults(session)
            if body.defaults_revision != current["revision"]:
                raise HTTPException(409, STALE)
            settings = {**current["settings"], **settings}
        if not settings:
            raise HTTPException(422, "请选择要调整的设置。")
        targets = [(i.id, i.revision, settings) for i in body.targets]
    if not targets or len({item[0] for item in targets}) != len(targets):
        raise HTTPException(422, "请选择不同的监控。")

    staged, proposals = [], []
    missing_sections = {}
    if body.undo:
        missing_sections = {i["id"]: i.get("missing_sections", []) for i in receipt.data["items"]}
    for wid, revision, changes in sorted(targets):
        watch = await session.get(MetricWatch, wid) if wid in ids else None
        if not watch or watch.state == "archived" or watch.revision != revision:
            raise HTTPException(409, STALE)
        original = watch.draft_config or {}
        kept = not body.undo and _keep_model_budget(original, changes)
        if kept:
            changes = {k: v for k, v in changes.items() if k != "max_llm_calls"}
        proposed = revise(original, changes, replace=bool(body.undo))
        if body.undo:
            for section in missing_sections[wid]:
                if section in {"schedule", "budget"} and not proposed.get(section):
                    proposed.pop(section, None)
        else:
            missing_sections[wid] = [key for key in ("schedule", "budget") if key not in original]
        edits = await _saved_watch_edits(session, {"draft_config": proposed}, {})
        checked = await _preview_watch_config(session, merge_watch_config(proposed, edits))
        if not checked.get("valid"):
            raise HTTPException(422, f"请先在「{watch.name}」中解决规则或数据范围问题。")
        changed = original != proposed
        if changed:
            staged.append((watch, proposed))
        proposals.append(dict(id=wid, revision=revision, name=watch.name, changed=changed,
                              kept_model_budget=kept,
                              before=selected_fields(original), after=selected_fields(proposed),
                              checks=checked["target_preview"]["estimated_checks_per_run"],
                              scope=checked["scope_label"], active_version=watch.active_version,
                              notifications=len(original.get("notifications") or [])))
    digest = content_hash(canonical_json([principal.username, body.undo, body.defaults_revision, settings, proposals]))
    if body.confirm is None:
        return dict(items=proposals, confirm=digest)
    if not staged or body.confirm != digest:
        raise HTTPException(409, STALE)
    if body.defaults_revision is not None:
        # Catch changes made during the potentially slow object checks.
        locked = await session.scalar(select(Setting).where(Setting.key == KEY).with_for_update()
                                      .execution_options(populate_existing=True))
        if (locked.value["revision"] if locked else 0) != body.defaults_revision:
            raise HTTPException(409, STALE)
    for watch, proposed in staged:
        # Only these non-sensitive settings change. Leave the scope, frozen access and active versions untouched.
        result = await session.execute(update(MetricWatch).where(
            MetricWatch.id == watch.id, MetricWatch.revision == watch.revision,
            MetricWatch.state != "archived",
        ).values(revision=watch.revision + 1, draft_config=proposed, updated_at=utcnow())
          .execution_options(synchronize_session=False))
        if result.rowcount != 1:
            await session.rollback()
            raise HTTPException(409, STALE)
    entries = [{k: item[k] for k in ("id", "revision", "before", "after", "changed")} for item in proposals]
    for item in entries:
        item["missing_sections"] = missing_sections[item["id"]]
    await record(session, "watch.undo" if body.undo else "watch.drafts", "watch_batch", digest[:32],
                 data=dict(items=entries, undo=body.undo))
    await session.commit()
    return dict(items=proposals, saved=len(staged))
