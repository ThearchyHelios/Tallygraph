"""Evaluate the saved rule on the last settled period without creating incidents."""
from __future__ import annotations

from sqlalchemy import select

from app.core.artifact_store import canonical_json, content_hash
from app.db.models_monitoring import MetricWatch, MetricWatchVersion
from app.monitoring.execution import bind_watch
from app.notify.monitoring import managed, require_manager, selected
from app.monitoring.replay import run_watch_replay
from app.monitoring.schedule_coverage import settled_period


async def assess_activation(session, watch_id, version, principal, now):
    from app.monitoring.worker import _resolve_watch_principal

    watch = await session.get(MetricWatch, watch_id)
    row = await session.scalar(select(MetricWatchVersion).where(
        MetricWatchVersion.watch_id == watch_id, MetricWatchVersion.version == version))
    if not watch or not row:
        raise ValueError("请选择已保存的监控版本。")
    # The operator and scheduled actor must both be able to read the original scope.
    await bind_watch(session, row, principal)
    actor = await _resolve_watch_principal(session, row)
    await bind_watch(session, row, actor, require_actor=True)
    outgoing = managed(row.notifications)
    if outgoing:
        require_manager(principal)
        require_manager(actor)
    period, skipped = settled_period(row, now)
    result = await run_watch_replay(session, watch_id=watch_id, version=version,
                                    start_period=period, end_period=period, principal=principal)
    evidence = result["evidence"]
    decision = evidence["assessment"]
    verified = decision["independently_verified"]
    # Internal tracking can continue at observation level. Neither a strict
    # watch nor an exception permitting unverified delivery may rely on it.
    requires_proof = row.require_verified_trust or outgoing or (
        bool(row.notifications) and bool((row.rule_config or {}).get("allow_unverified_alerts")))
    allowed = decision["may_activate"] and (verified or not requires_proof)
    channels = await selected(session, row.notifications) if outgoing else []
    external = allowed and verified and bool(channels)
    if outgoing and not channels:
        allowed = False
        message = "通知渠道未授权、已停用或已变更。请重新选择，或移除渠道后仅在系统内跟踪。"
    elif not allowed:
        message = evidence["advice"] if evidence["status"] != "observed" else "该规则要求独立复算，请先完成核验。"
    elif not verified:
        message = "本期仅有观测结果。启用后可在系统内跟踪，未经独立核验的结果不能发送正式通知。"
    elif not external:
        message = "已独立核验。当前没有可用的外发设置，启用后只在系统内跟踪。"
    else:
        message = "已独立核验。启用后满足触发和发送条件时，会向配置的接收人发送通知。"
    assessment = dict(allowed=allowed, period=period, skipped_periods=skipped, evidence=evidence,
                      version=version, revision=watch.revision, message=message,
                      recipients=len(row.notifications or []), notification_eligible=external,
                      eligible_channels=[channel.name for channel in channels] if external else [],
                      triggered=result["breach_count"])
    # Compare the checked values too. A late correction need not change the watch revision.
    values = [[item["scope_hash"], item["daily_details"]] for item in result["by_subject"]]
    assessment["receipt"] = content_hash(canonical_json([
        watch_id, getattr(principal, "user_id", None), assessment, values, result["daily_details"]]))
    return assessment
