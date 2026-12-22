"""An immutable ratio card built from an authorized M07 observation, never from raw rows."""
from __future__ import annotations

import ast
from decimal import Decimal, InvalidOperation
from graphlib import TopologicalSorter
import os

from agentlab_harness.decision.model import DecisionModel, FactDef, UiMetricSpec

from sqlalchemy import select

from app.core.coded import CodedHTTPException
from app.db.models import DataSource
from app.monitoring.projection import resolve_report
from app.monitoring.quality import _canonical_sha256 as fingerprint, _round_dec, reconcile_ratio_values

# The generic what-if API needs a sealed graph card and accepts row exclusions. A monitoring
# Run has a different seal. Bind exactly one predeclared count model to its period card.
MODEL = DecisionModel(
    model_id="monitoring.fixed_denominator", version="1.0.0", title="固定总量下的可回收数量",
    decision_domain="monitoring", source="builtin", ranking_mode="lexicographic",
    facts=[
        FactDef(key=key, label=label, unit="unit_count", dimension="count", value_type="integer", role=role)
        for key, label, role in [
            ("numerator", "已核验净数量", "historical_fact"),
            ("denominator", "固定总量", "historical_fact"),
            ("increment", "可回收净数量", "effect_assumption"),
        ]
    ],
    formulas={"projected": "100 * (numerator + increment) / denominator"},
    hard_constraints=["increment >= 0", "numerator + increment <= denominator"],
    ui_metrics=[UiMetricSpec(key="projected", label="条件试算", unit="%", format="percent")],
)
MODEL_REF = {"id": MODEL.model_id, "version": MODEL.version}
MAX_COUNT = 10**12


def validate_model(model: DecisionModel) -> None:
    """Only the reviewed single-lever graph can use this solver. Never evaluate user expressions."""
    facts = {item.key: item for item in model.facts}
    graph = {k: {node.id for node in ast.walk(ast.parse(expression, mode="eval")) if isinstance(node, ast.Name)}
             for k, expression in model.formulas.items()}
    tuple(TopologicalSorter(graph).static_order())
    if (len(model.facts) != 3 or set(facts) != {"numerator", "denominator", "increment"}
            or any(f.dimension != "count" or f.unit != "unit_count" for f in model.facts)
            or {f.key for f in model.facts if f.role == "effect_assumption"} != {"increment"}
            or model.formulas != {"projected": "100 * (numerator + increment) / denominator"}):
        raise ValueError("推演模型的依赖、量纲或可控变量已发生变化。")


validate_model(MODEL)


def enabled() -> bool:
    return os.getenv("AGENTLAB_MONITORING_SCENARIOS") == "1"


def identity(principal):
    if not principal.at_least("builder"):
        raise CodedHTTPException(403, "仅有推演权限的搭建者可用。", "forbidden")
    if principal.mode == "off":
        return "local"
    if not principal.verified or not principal.user_id or principal.via != "session":
        raise CodedHTTPException(403, "请先以授权人员身份登录。", "forbidden")
    return "account:" + principal.user_id


def count(value) -> int:
    n = Decimal(str(value))
    if not n.is_finite() or n != n.to_integral_value() or not 0 <= n <= MAX_COUNT:
        raise ValueError
    return int(n)


def baseline(report: dict, bundle: dict | None) -> tuple[dict | None, list[str]]:
    if not report["supersession"]["current"]:
        return None, ["来源修订已变更或缺少逐项证据，请重新检查。"]
    if not bundle or report.get("evidence_status") != "verified":
        return None, ["缺少核验通过的证据卡，摘要或观察值无法直接推演。"]
    if not (report.get("verification_context") or {}).get("reconcile_spec"):
        return None, ["缺少封存的计件复算规则，请补齐受管映射。"]
    ctx, fact = bundle["context"], bundle["facts"].get("target", {})
    rec = report.get("reconciliation") or {}
    target, definition = rec.get("target") or {}, rec.get("definition_snapshot") or {}
    gaps = []
    if not (fact.get("operator") == "period.v1" and target.get("reconciled") is True
            and rec.get("independently_verified") and not rec.get("blocks_attribution")
            and rec.get("comparability_verdict") != "incomparable"
            and target.get("independent_value") is not None):
        gaps.append("缺少可复算的独立核验卡，请补齐目标期取数与复算映射。")
    if (not ctx.get("definition_hash") or not ctx.get("metric_version")
            or any(definition.get(key) != ctx[key] for key in ("metric_key", "metric_version", "definition_hash", "source_id"))
            or any(rec.get(key) != ctx[key] for key in ("metric_key", "target_period", "time_grain", "scope", "timezone"))
            or fact.get("period") != ctx["target_period"] or target.get("period") != ctx["target_period"]):
        gaps.append("口径版本、统计范围或期间不一致。")
    if fact.get("unit") != "percent" or target.get("unit") not in ("%", "百分比", "percent"):
        gaps.append("当前模型只支持按件数复算的百分数，请确认单位。")
    try:
        n, d = count(target["numerator"]), count(target["denominator"])
        if not 0 <= n <= d or not d:
            raise ValueError
        ratio = reconcile_ratio_values(n, d).value
        # Published model SQL rounds to 2 places; independent reconciliation stores
        # 4. Require exact matches at both declared precisions, never a user tolerance.
        exact = Decimal(_round_dec(ratio, "0.0001"))
        primary = {exact}
        if ctx.get("workspace_id") and report["verification_context"].get("reconcile_spec_source") == "published_model":
            primary.add(Decimal(_round_dec(ratio)))
        if (Decimal(str(target["independent_value"])) != exact or Decimal(str(target["value"])) not in primary
                or Decimal(str(fact["value"])) != Decimal(str(target["value"]))):
            gaps.append("零干预回代与封存值不符，请复核原口径。")
    except (KeyError, InvalidOperation, ValueError):
        gaps.append("需映射整数净数量和固定总量，分母必须为正且不小于分子。")
    if gaps:
        return None, gaps
    result = {k: ctx[k] for k in (
        "report_revision", "metric_key", "metric_version", "definition_hash", "scope", "time_grain",
        "target_period", "base_period", "timezone", "calendar_revision", "as_of_utc", "data_revision",
        "observation_id", "watch_version", "workspace_id", "boundary_id",
    )}
    result.update(verification_hash=fingerprint(report["verification_context"]),
                  run_id=ctx["source_run_id"], report_artifact=report["report_artifact"],
                  fact_bundle=report["fact_bundle"], model_ref=MODEL_REF, fact_id=fact["fact_id"],
                  numerator=n, denominator=d, value=str(ratio), display=_round_dec(ratio), unit="percent")
    result["fingerprint"] = fingerprint(result)
    return result, []


async def read_basis(session, run_id, principal):
    identity(principal)
    report, bundle = await resolve_report(session, run_id=run_id, principal=principal)
    card, gaps = baseline(report, bundle)
    if card:
        # A changed connection, schema, or access configuration requires new confirmation.
        # Data content is sealed by the observation revision in resolve_report.
        ctx = bundle["context"]
        ids = ctx.get("source_ids") or [ctx["source_id"]]
        versions = await session.execute(select(DataSource.id, DataSource.updated_at)
                                         .where(DataSource.id.in_(ids)).order_by(DataSource.id))
        card["source_versions"] = fingerprint([(key, at.isoformat()) for key, at in versions])
        card["fingerprint"] = fingerprint({k: v for k, v in card.items() if k != "fingerprint"})
    return card, gaps
