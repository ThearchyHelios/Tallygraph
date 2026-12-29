"""Verify daily obligations on the unfiltered fact grain, in the aggregation transaction."""
from __future__ import annotations

import hashlib
import json
import os
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

from sqlglot import exp as sql

from app.data import tally_readonly as ro

from ..contracts import Refusal, digest, number, require
from ..v2_contracts import AssuranceReceipt
from . import database
from .calendar import cut, instant_key
from .planner_v2 import branches
from .pushdown import FactSQL, SQL, choose, func

_LABELS = {"L1": "L1 探索 · 已核对可见日键", "L2": "L2 已核对批次闭合或逐日控制总数",
           "L3": "L3 已逐键核对独立应报快照"}
_LIMITS = {"L1": "仅供探索，不可发布，不能证明应报范围完整。",
           "L2": "批次或控制总量不能证明逐键应报身份。",
           "L3": "仅证明固定清单所列业务日与应报键，不证明清单之外的业务事实。"}


def classify_days(days, observed, controls, *, allow_empty_days):
    """A missing row in both fact and roster is not evidence of a holiday."""
    absent = {d for d in days if not observed.get(d)}
    verified = {d for d in absent if allow_empty_days and controls.get(d) == 0}
    return verified, absent - verified


def _day(value):
    if type(value) is datetime and value.time() == datetime.min.time():
        return value.date()
    try:
        day = date.fromisoformat(str(value))
        if day.isoformat() == str(value):
            return day
    except ValueError:
        pass
    raise Refusal("bad_business_date", "无法核验业务日。")


def _key(value):
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    require(value is not None and str(value).strip(), "null_identity", "业务键缺失。")
    return str(value)


@dataclass
class Evidence:
    counts: Counter = field(default_factory=Counter)
    controls: dict = field(default_factory=dict)
    proofs: list = field(default_factory=list)
    missing: int = 0
    extra: int = 0
    duplicates: int = 0


def _keys(builder):
    fields = [builder.fields[t] for t in builder.fact.grain_terms]
    if builder.fact.revision_mode == "increments":
        fields.append(builder.col(builder.binding.revision_column))
    return [builder.text(k) for k in fields]


async def _daily(dispatch, builder, evidence):
    """Per-date summary only. A tuple GROUP BY avoids concatenation collisions."""
    day = builder.fields[builder.fact.day_term]
    keys = _keys(builder)
    invalid = sql.or_(*(sql.or_(func("TRIM", k).is_(sql.Null()), func("LENGTH", func("TRIM", k)).eq(builder.bind(0)))
                        for k in keys))
    invalid_count = sql.Count(this=choose(invalid, builder.bind(1)))
    size = sql.Count(this=sql.Star())
    base = builder.source(proof=True)
    if len(keys) == 1:
        query = base.select(day, size, sql.Count(this=sql.Distinct(expressions=keys)), invalid_count).group_by(day)
    else:
        rows = base.select(day.as_("d"), size.as_("n"), invalid_count.as_("bad")).group_by(day, *keys)
        d = sql.column("d")
        query = sql.select(d, sql.Sum(this=sql.column("n")), size,
                           sql.Sum(this=sql.column("bad"))).from_(rows.subquery("grains")).group_by(d)
    statement = builder.statement(query, builder.binding.source_id, ["assurance"])
    async with dispatch.stream(statement) as cursor:
        async for day_value, n, distinct, invalid in cursor:
            require(not invalid, "null_identity", "计入键缺失。")
            evidence.counts[_day(day_value)] = int(n)
            evidence.duplicates += int(n - distinct)


async def _ordered(cursor, *, period, evidence, roster, content=None):
    """Stream sorted grain tuples. Compute the full snapshot digest, even for a sub-period."""
    previous = None
    if content:
        content.update(b"[")
    async for row in cursor:
        day = _day(row[0])
        key = (day.isoformat(), *(_key(v) for v in row[1:]))
        if content:
            if previous is not None:
                content.update(b",")
            content.update(json.dumps(key, ensure_ascii=False, separators=(",", ":")).encode())
        require(previous is None or previous <= key, "key_order", "来源排序与日键顺序不一致。")
        if period.start <= day < period.end:
            if not roster:
                evidence.counts[day] += 1
            if previous == key:
                evidence.duplicates += 1
            else:
                yield key
        previous = key
    if content:
        content.update(b"]")


async def _roster(dispatch, builder, roster, evidence):
    binding = builder.binding
    actual = dispatch.batches[binding.source_id].source
    batch = dispatch.batches[roster.source_id]
    source = batch.source
    require(roster.independent_attested and source.id != actual.id and source.origin == "upload"
            and source.immutable and source.snapshot_id == roster.snapshot_id
            and source.snapshot_id != getattr(actual, "snapshot_id", None)
            and source.expected_sha256 != getattr(actual, "expected_sha256", None)
            and (actual.kind not in ro.LOCAL or not os.path.samefile(source.database, actual.database)),
            "no_control", "应报清单必须来自经确认的独立固定快照。")
    await database.verify_table(batch, roster.table, {roster.day_column, *roster.key_columns})
    b = SQL(ro.dialect(source))
    day = b.day(roster.day_column, roster.day_kind)
    expected = [day, *(b.text(b.col(col)) for col in roster.key_columns)]
    query = sql.select(*expected).from_(b.table(roster.table)).order_by(*expected)
    control = b.statement(query, source.id, ["assurance"])
    fields = [builder.fields[builder.fact.day_term], *_keys(builder)]
    require(len(fields) == len(expected), "roster_grain", "应报清单与事实粒度不一致。")
    facts = builder.statement(builder.source(proof=True).select(*fields).order_by(*fields), actual.id, ["assurance"])
    content = hashlib.sha256()
    period = builder.branch.scan.period
    # Two ordered cursors, not a Python set of every key. Duplicates on either
    # side are counted before set subtraction in either direction.
    async with dispatch.stream(facts) as left, dispatch.stream(control) as right:
        seen = _ordered(left, period=period, evidence=evidence, roster=False)
        due = _ordered(right, period=period, evidence=evidence, roster=True, content=content)
        a, b_key = await anext(seen, None), await anext(due, None)
        while a is not None or b_key is not None:
            if a is None or b_key is not None and b_key < a:
                evidence.missing += 1
                b_key = await anext(due, None)
            elif b_key is None or a < b_key:
                evidence.extra += 1
                a = await anext(seen, None)
            else:
                a, b_key = await anext(seen, None), await anext(due, None)
    # The upload channel verifies expected_sha256 and holds the file fingerprint.
    # Registrations may instead seal the ordered (day, *keys) projection itself.
    require(roster.content_digest in {content.hexdigest(), source.expected_sha256},
            "roster_digest", "应报清单内容摘要不符。")
    evidence.proofs.append([roster.snapshot_id, content.hexdigest()])


async def _control(dispatch, builder, control, days, evidence):
    batch = dispatch.batches[control.source_id]
    b = SQL(ro.dialect(batch.source))
    cols = [control.control_day_column, control.control_count_column]
    require(all(cols) and len(set(cols)) == 2, "invalid_control", "逐日控制总量缺少日期或总数列。")
    await database.verify_table(batch, control.control_table, set(cols), allow_views=True)
    day, count = (b.col(c) for c in cols)
    query = sql.select(day, count).from_(b.table(control.control_table)).where(b.window(day, builder.branch.scan.period))
    values = {}
    async with dispatch.stream(b.statement(query, control.source_id, ["assurance"])) as cursor:
        async for raw_date, raw_value in cursor:
            day_value = _day(raw_date)
            require(type(raw_value) is not float, "invalid_control", "控制总数必须是精确整数。")
            value = number(raw_value)
            require(day_value in days and day_value not in values and value >= 0 and value.denominator == 1,
                    "invalid_control", "控制表每天应有唯一非负整数。")
            values[day_value] = int(value)
    require(values.keys() == days and all(n == evidence.counts[d] for d, n in values.items()),
            "control_mismatch", "逐日总数或日期覆盖与实收不符。")
    evidence.controls.update(values)
    evidence.proofs.append([control.wire(), sorted((d.isoformat(), n) for d, n in values.items())])


async def _watermark(dispatch, builder, control, evidence):
    batch = dispatch.batches[control.source_id]
    b = SQL(ro.dialect(batch.source))
    table = control.table or builder.binding.table
    columns = [control.watermark_column]
    if control.watermark_closed_at_col:
        columns.append(control.watermark_closed_at_col)
    types = await database.verify_table(batch, table, set(columns), allow_views=True)
    scan, calendar = builder.branch.scan, builder.graph.binding.calendar
    boundary = cut(scan.period.end, calendar).astimezone(UTC)
    lag = timedelta(minutes=control.max_lateness_minutes)
    mark, closed = b.col(columns[0]), b.col(columns[-1])

    if b.dialect == "sqlite":
        # Normalize offsets and fractions before MAX. Date-only watermarks denote
        # the last fully closed business day, so the next cut is the boundary.
        mark, closed = func("TG_CLOSURE", mark), func("TG_CLOSURE", closed)
        def stamp(value, *, upper=False):
            return b.bind(instant_key(value, calendar), "timestamp")
    else:
        families = {database.storage(types[c]) for c in columns}
        require(len(families) == 1 and families <= {"date", "timestamp"},
                "invalid_control", "水位必须使用一致的原生日期或时刻。")

        def stamp(value, *, upper=False):
            if families == {"date"}:
                day = value.astimezone(cut(scan.period.end, calendar).tzinfo).date()
                # Dates represent the *next* cut. Round in the conservative
                # direction when the late/knowledge deadline falls inside a day.
                edge = cut(day, calendar).astimezone(UTC)
                if upper and value < edge:
                    day -= timedelta(days=1)
                elif not upper and value > edge:
                    day += timedelta(days=1)
                return b.bind((day - timedelta(days=1)).isoformat(), "date")
            declared = types[columns[0]].upper()
            if b.dialect != "postgres" or not ("WITH TIME ZONE" in declared or declared.startswith("TIMESTAMPTZ")):
                value = value.replace(tzinfo=None)
            return b.bind(value.isoformat(), "timestamp")

    # Verify both claims on the SAME record before aggregating. A late mark
    # paired with an unrelated earlier closure is not proof of a closed batch.
    valid = [mark >= stamp(boundary), closed >= stamp(boundary + lag), closed >= mark]
    if scan.as_of:
        valid.append(closed <= stamp(scan.as_of.astimezone(UTC), upper=True))
    query = sql.select(sql.Max(this=mark), sql.Max(this=closed)).from_(b.table(table)).where(*valid)
    async with dispatch.stream(b.statement(query, control.source_id, ["assurance"])) as cursor:
        best = await cursor.one()
    require(all(v is not None for v in best), "open_watermark", "水位未覆盖期间、迟到窗口或指定知识时点。")
    evidence.proofs.append([control.wire(), *(str(v) for v in best)])


async def check_assurance(graph, physical, dispatch) -> AssuranceReceipt:
    """A failed proof never returns an observation or a publishable receipt."""
    try:
        return await _verify(graph, physical, dispatch)
    except Refusal as error:
        if "assurance" not in error.details:
            error.details["assurance"] = AssuranceReceipt(
                achieved_level="L1", requested_level=physical.logical.assurance_target,
                trust_label="L1 核验未通过 · 不可发布", claim_limits=[_LIMITS["L1"], error.message],
                allow_empty_days=graph.assurance.allow_empty_days, numeric_mode=graph.numeric.mode,
            ).wire()
        raise


async def _verify(graph, physical, dispatch) -> AssuranceReceipt:
    target, policy = physical.logical.assurance_target, graph.assurance
    rosters = {r.fact_id: r for r in policy.effective_rosters()}
    verified, missing, proofs, levels = set(), set(), {}, []
    missing_keys = extra_keys = duplicates = 0
    for branch in branches(physical.logical):
        builder = FactSQL(graph, branch, physical.decision.dialect)
        period, fid = branch.scan.period, branch.scan.fact_id
        days = {period.start + timedelta(days=i) for i in range(period.days)}
        roster = rosters.get(fid) if target != "L1" else None
        evidence = Evidence()
        if roster:
            await _roster(dispatch, builder, roster, evidence)
        else:
            await _daily(dispatch, builder, evidence)
        dispatch.raw_counts[fid] = sum(evidence.counts.values())
        if builder.edges:
            # The planner allows LEFT lookups only. Their cardinality cannot drop,
            # so equality proves the actual join (including DB coercions) is lossless.
            query = builder.source(joins=True).select(sql.Count(this=sql.Star()))
            statement = builder.statement(query, builder.binding.source_id, ["assurance"])
            async with dispatch.stream(statement) as cursor:
                require(await cursor.scalar_one() == dispatch.raw_counts[fid], "join_fanout", "实体关联导致事实扇出。")
        if target != "L1":
            for control in policy.batch_controls:
                if control.fact_id != fid:
                    continue
                if control.control_table:
                    await _control(dispatch, builder, control, days, evidence)
                if control.watermark_column:
                    await _watermark(dispatch, builder, control, evidence)
        empty, gaps = classify_days(days, evidence.counts, evidence.controls, allow_empty_days=policy.allow_empty_days)
        verified.update(empty)
        missing.update(gaps)
        missing_keys += evidence.missing
        extra_keys += evidence.extra
        duplicates += evidence.duplicates
        proofs[fid] = [evidence.proofs, sorted((d.isoformat(), n) for d, n in evidence.counts.items())]
        levels.append("L3" if roster else "L2" if evidence.proofs else "L1")
    level = min(levels)
    invalid = (duplicates or missing_keys or extra_keys or (missing and target != "L1")
               or target == "L1" and not all(dispatch.raw_counts.values()))
    if invalid:
        level = "L1"
    limits = [_LIMITS[level]]
    if graph.numeric.mode == "bounded_decimal":
        limits.append(f"明细在筛选前按 {graph.numeric.rounding} 保留 {graph.numeric.decimal_scale} 位小数。")
    receipt = AssuranceReceipt(
        achieved_level=level, requested_level=target, claim_limits=limits,
        trust_label="L1 核验未通过 · 不可发布" if invalid else _LABELS[level],
        allow_empty_days=policy.allow_empty_days, verified_empty_days=sorted(verified - missing),
        missing_days=sorted(missing), missing_keys_count=missing_keys, extra_keys_count=extra_keys,
        duplicate_keys_count=duplicates, numeric_mode=graph.numeric.mode,
        control_digest=digest([physical.source_pins, proofs]) if level != "L1" else None,
    )
    require(not invalid and level >= target, "population_gap", "无法证明所需完整度，未把缺报计为零。",
            assurance=receipt.wire())
    return receipt
