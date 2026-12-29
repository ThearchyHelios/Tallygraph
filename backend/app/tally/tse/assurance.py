"""Verify daily obligations on the unfiltered fact grain, in the aggregation transaction."""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction

from sqlglot import exp as sql

from app.data import tally_readonly as ro

from ..contracts import Refusal, digest, number, require
from ..v2_contracts import AssuranceReceipt
from . import database, facts
from .calendar import cut, instant_key
from .planner_v2 import branches
from .projection import boolean_encoding
from .pushdown import FactSQL, SQL, choose, func


def trust_label(level):
    return {"L1": "L1 · 仅探索，未验证完整性", "L2": "L2 · 已核对批次，未验证逐键完整性",
            "L3": "L3 · 已核对独立清单与逐日业务键"}[level]


_LIMITS = {"L1": "仅供探索，不可发布，不能证明应报范围完整。",
           "L2": "批次或控制总量不能证明逐键应报身份。",
           "L3": "仅证明固定清单所列业务日与应报键，不证明清单之外的业务事实。"}


def classify_days(days, observed, controls, *, allow_empty_days, obligated=()):
    """A missing row in both fact and roster is not evidence of a holiday."""
    absent = {d for d in days if not observed.get(d)}
    verified = {d for d in absent if allow_empty_days and controls.get(d) == 0 and d not in obligated}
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
    obligated: set[date] = field(default_factory=set)
    proofs: list = field(default_factory=list)
    missing: int = 0
    extra: int = 0
    duplicates: int = 0


def _validate_inputs(numeric, boolean):
    require(not numeric, "not_numeric", "数值字段包含非有限值。")
    require(not boolean, "boolean_type", "布尔字段存在非法值。")


async def _revisions(dispatch, builder, evidence):
    """Prove revision integrity on visible revisions, before cancellation or P."""
    mode = builder.fact.revision_mode
    if mode not in {"latest", "increments"}:
        return
    day = builder.fields[builder.fact.day_term]
    revision = builder.col(builder.binding.revision_column)
    size = sql.Count(this=sql.Star())
    invalid = [sql.Count(this=revision).neq(size)]
    if mode == "latest":
        invalid.append(size > builder.bind(1))
        col = builder.binding.cancelled_column
        if col:
            cancelled = builder.boolean_column(builder.col(col), col)
            flags = [builder.boolean_param(col, value) for value in (False, True)]
            valid = sql.In(this=cancelled, expressions=flags)
            invalid.append(sql.Count(this=choose(valid, builder.bind(1))).neq(size))
    else:
        # A one-based sequence is closed iff it contains n different integer
        # ordinals with endpoints 1 and n. Neither holes nor repeats can pass.
        not_integer = (func("TYPEOF", revision).neq(builder.bind("integer")) if builder.dialect == "sqlite"
                       else func("FLOOR", revision).neq(revision))
        invalid.extend([sql.Count(this=choose(not_integer, builder.bind(1))) > builder.bind(0),
                        sql.Min(this=revision).neq(builder.bind(1)), sql.Max(this=revision).neq(size),
                        sql.Count(this=sql.Distinct(expressions=[revision])).neq(size)])
    groups = (builder.source(proof=True, before_cancellation=True).select(size.as_("n"))
              .group_by(day, *builder.grain_keys()).having(sql.or_(*invalid)))
    query = sql.select(size, sql.Sum(this=sql.column("n"))).from_(groups.subquery("conflicts"))
    async with dispatch.stream(builder.statement(query, builder.binding.source_id, ["assurance"])) as cursor:
        conflicts, rows = await cursor.one()
    if mode == "latest":
        evidence.duplicates += int((rows or 0) - conflicts)
        require(not conflicts, "revision_conflict", "最新修订不唯一或修订、撤销标记无效。")
    else:
        require(not conflicts, "revision_sequence", "增量修订必须从 1 开始逐项连续且不重复。")


async def _daily(dispatch, builder, evidence):
    """Per-date summary only. A tuple GROUP BY avoids concatenation collisions."""
    day = builder.fields[builder.fact.day_term]
    keys = builder.grain_keys()
    if builder.fact.revision_mode == "increments":
        keys.append(builder.col(builder.binding.revision_column))
    # Preserve native numeric equality for DISTINCT. Only use text to test blanks.
    strings = [builder.text(k) if builder.dialect != "sqlite" else k for k in keys]
    invalid = sql.or_(*(sql.or_(func("TRIM", k).is_(sql.Null()), func("LENGTH", func("TRIM", k)).eq(builder.bind(0)))
                        for k in strings))
    invalid_count = sql.Count(this=choose(invalid, builder.bind(1)))
    # Joined inputs are validated by the fan-out proof, on the full LEFT JOIN.
    nums, flags = builder.validation_counts() if not builder.edges else (builder.bind(0), builder.bind(0))
    size = sql.Count(this=sql.Star())
    base = builder.source(proof=True)
    if len(keys) == 1:
        distinct = sql.Count(this=sql.Distinct(expressions=keys))
        query = base.select(day, size, distinct, invalid_count, nums, flags).group_by(day)
    else:
        rows = base.select(day.as_("d"), size.as_("n"), invalid_count.as_("bad"),
                           nums.as_("nums"), flags.as_("flags")).group_by(day, *keys)
        d = sql.column("d")
        query = sql.select(d, sql.Sum(this=sql.column("n")), size,
                           *(sql.Sum(this=sql.column(c)) for c in ("bad", "nums", "flags"))
                           ).from_(rows.subquery("grains")).group_by(d)
    statement = builder.statement(query, builder.binding.source_id, ["assurance"])
    async with dispatch.stream(statement) as cursor:
        async for day_value, n, distinct, invalid, numeric, boolean in cursor:
            _validate_inputs(numeric, boolean)
            require(not invalid, "null_identity", "计入键缺失。")
            evidence.counts[_day(day_value)] = int(n)
            evidence.duplicates += int(n - distinct)


class _RosterDigest:
    """Hash the complete, ordered source projection, independently of the requested period."""

    def __init__(self):
        self.content = hashlib.sha256(b"[")
        self.separator = b""

    def add(self, key):
        self.content.update(self.separator)
        self.content.update(json.dumps(key, ensure_ascii=False, separators=(",", ":")).encode())
        self.separator = b","

    def finish(self):
        self.content.update(b"]")
        return self.content.hexdigest()


def _numeric_order(field, dialect):
    # A numeric DB and an uploaded SQLite roster must compare 1/4 before 1/2.
    # The latter holds canonical rational strings, without a lossy REAL cast.
    if dialect == "sqlite":
        return sql.Collate(this=field, expression=sql.to_identifier("TG_FRACTION", quoted=True))
    return field


def _fact_key_statement(builder):
    fields = [builder.fields[builder.fact.day_term]]
    order = fields.copy()
    for term in builder.fact.grain_terms:
        kind = builder.graph.glossary.terms[term].value_kind
        if kind == "number":
            field = builder.group_key(term)
            order.append(_numeric_order(field, builder.dialect))
        elif builder.dialect != "sqlite" and kind == "boolean":
            field = builder.source_value(term)
            if boolean_encoding(builder.physical(term)):
                order.append(builder.group_key(term))
            else:
                order.append(builder.text(field))
        else:
            field = builder.group_key(term)
            order.append(field)
        fields.append(field)
    query = builder.source(proof=True).select(*fields).order_by(*order)
    return builder.statement(query, builder.binding.source_id, ["assurance"])


async def _ordered(cursor, *, period, evidence, builder=None, content=None, kinds=()):
    """Stream sorted grain tuples, normalizing native types before the anti-join."""
    if builder:
        kinds = [builder.graph.glossary.terms[t].value_kind for t in builder.fact.grain_terms]
    previous = None
    async for row in cursor:
        day = _day(row[0])
        parts = []
        for kind, raw in zip(kinds, row[1:], strict=True):
            value = _key(raw)
            if kind == "number":
                value = (facts.normalized_value(raw, kind, builder.graph.numeric)
                         if builder and builder.dialect != "sqlite" else Fraction(value))
            elif kind == "boolean" and builder and builder.dialect != "sqlite":
                value = str(facts.boolean_value(raw)).lower()
            parts.append(value)
        key = (day.isoformat(), *parts)
        if content:
            content.add(key)
        require(previous is None or previous <= key, "key_order", "来源排序与日键顺序不一致。")
        if period.start <= day < period.end:
            if builder is None:
                evidence.obligated.add(day)
            else:
                evidence.counts[day] += 1
            if previous == key:
                evidence.duplicates += 1
            else:
                yield key
        previous = key


async def _roster(dispatch, builder, roster, evidence):
    binding = builder.binding
    fact = dispatch.batches[binding.source_id]
    actual = fact.source
    batch = dispatch.batches[roster.source_id]
    source = batch.source
    require(not await database.same_relation(fact, binding.table, batch, roster.table),
            "invalid_control", "应报清单不能复用事实表本身。")
    require(roster.independent_attested and source.id != actual.id and source.origin == "upload"
            and source.immutable and source.snapshot_id == roster.snapshot_id
            and source.snapshot_id != getattr(actual, "snapshot_id", None)
            and source.expected_sha256 != getattr(actual, "expected_sha256", None)
            and (actual.kind not in ro.LOCAL or batch.file_identity != fact.file_identity),
            "no_control", "应报清单必须来自经确认的独立固定快照。")
    await database.verify_table(batch, roster.table, {roster.day_column, *roster.key_columns},
                                numeric=builder.graph.numeric)
    b = SQL(ro.dialect(source))
    day = b.day(roster.day_column, roster.day_kind)
    kinds = [builder.graph.glossary.terms[t].value_kind for t in builder.fact.grain_terms]
    expected = [day, *(b.key(b.col(col), kind) for col, kind in zip(roster.key_columns, kinds, strict=True))]
    # The registration digest seals original source spellings. Numeric and
    # boolean normalization can change both the spellings and their sort order.
    content = _RosterDigest() if roster.content_digest != source.expected_sha256 else None
    normalize = bool({"number", "boolean"}.intersection(kinds))
    if normalize and content:
        original = [day, *(b.text(b.col(col)) for col in roster.key_columns)]
        query = sql.select(*original).from_(b.table(roster.table)).order_by(*original)
        async with dispatch.stream(b.statement(query, source.id, ["assurance"])) as cursor:
            async for row in cursor:
                content.add((_day(row[0]).isoformat(), *(_key(v) for v in row[1:])))
    order = [day, *(_numeric_order(c, b.dialect) if kind == "number" else c
                    for c, kind in zip(expected[1:], kinds, strict=True))]
    query = sql.select(*expected).from_(b.table(roster.table)).order_by(*order)
    control = b.statement(query, source.id, ["assurance"])
    observed = _fact_key_statement(builder)
    period = builder.branch.scan.period
    # Two ordered cursors, not a Python set of every key. Duplicates on either
    # side are counted before set subtraction in either direction.
    async with dispatch.stream(observed) as left, dispatch.stream(control) as right:
        seen = _ordered(left, period=period, evidence=evidence, builder=builder)
        due = _ordered(right, period=period, evidence=evidence, kinds=kinds, content=None if normalize else content)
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
    if content:
        require(roster.content_digest == content.finish(), "roster_digest", "应报清单内容摘要不符。")
    evidence.proofs.append([roster.snapshot_id, roster.content_digest])


async def _control(dispatch, builder, control, days, evidence):
    batch = dispatch.batches[control.source_id]
    fact = builder.binding
    require(not await database.same_relation(dispatch.batches[fact.source_id], fact.table, batch, control.control_table),
            "invalid_control", "按日控制数必须来自独立的物理控制表，不能复用事实表本身。")
    b = SQL(ro.dialect(batch.source))
    cols = [control.control_day_column, control.control_count_column]
    require(all(cols) and len(set(cols)) == 2, "invalid_control", "逐日控制总量缺少日期或总数列。")
    await database.verify_table(batch, control.control_table, set(cols))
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
    evidence.controls.update(values)
    require(values.keys() == days and all(n == evidence.counts[d] for d, n in values.items()),
            "control_mismatch", "逐日总数或日期覆盖与实收不符。")
    evidence.proofs.append([control.wire(), sorted((d.isoformat(), n) for d, n in values.items())])


async def _watermark(dispatch, builder, control, evidence):
    batch = dispatch.batches[control.source_id]
    b = SQL(ro.dialect(batch.source))
    table = control.table or builder.binding.table
    columns = [control.watermark_column]
    if control.watermark_closed_at_col:
        columns.append(control.watermark_closed_at_col)
    fact = builder.binding
    same = await database.same_relation(dispatch.batches[fact.source_id], fact.table, batch, table)
    # A separate closure column on the base fact is valid. An overlapping
    # effective view may rename the business day and cannot use this exception.
    if same:
        require(table.split(".")[-1].casefold() == fact.table.split(".")[-1].casefold()
                and fact.day_column.casefold() not in {c.casefold() for c in columns},
                "invalid_control", "事实业务日或重叠视图不能证明批次已闭合。")
    types = await database.verify_table(batch, table, set(columns))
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
    cutoff = dispatch.knowledge_cutoff
    if scan.as_of:
        cutoff = min(cutoff, scan.as_of.astimezone(UTC))
    valid = [mark >= stamp(boundary), closed >= stamp(boundary + lag), closed >= mark,
             closed <= stamp(cutoff, upper=True)]
    query = sql.select(sql.Max(this=mark), sql.Max(this=closed)).from_(b.table(table)).where(*valid)
    async with dispatch.stream(b.statement(query, control.source_id, ["assurance"])) as cursor:
        best = await cursor.one()
    require(all(v is not None for v in best), "open_watermark", "水位未覆盖期间、迟到窗口或指定知识时点。")
    evidence.proofs.append([control.wire(), *(str(v) for v in best)])


async def _verify_fact(dispatch, builder, evidence, target, policy, days):
    fid = builder.fact.fact_id
    roster = next((r for r in policy.effective_rosters() if r.fact_id == fid and target != "L1"), None)
    stream_keys = builder.needs_key_stream()
    await _revisions(dispatch, builder, evidence)
    if roster:
        await _roster(dispatch, builder, roster, evidence)
    elif stream_keys:
        # Opaque decimal spellings and bounded decimals must use reference
        # ingest even when the request only asks for a uniqueness check.
        async with dispatch.stream(_fact_key_statement(builder)) as cursor:
            keys = _ordered(cursor, period=builder.branch.scan.period, evidence=evidence, builder=builder)
            async for _ in keys:
                pass  # consuming the cursor verifies order and counts adjacent duplicates
    else:
        await _daily(dispatch, builder, evidence)
    dispatch.raw_counts[fid] = sum(evidence.counts.values())
    if builder.edges or roster or stream_keys:
        # Joined values require the full LEFT JOIN. Roster cursors stream only
        # identity columns, so validate the other inputs in an aggregate as well.
        query = builder.source(joins=True).select(sql.Count(this=sql.Star()), *builder.validation_counts())
        statement = builder.statement(query, builder.binding.source_id, ["assurance"])
        async with dispatch.stream(statement) as cursor:
            n, numeric, boolean = await cursor.one()
            _validate_inputs(numeric, boolean)
            require(n == dispatch.raw_counts[fid], "join_fanout", "实体关联导致事实扇出。")
    if target != "L1":
        for control in policy.batch_controls:
            if control.fact_id != fid:
                continue
            if control.control_table:
                await _control(dispatch, builder, control, days, evidence)
            if control.watermark_column:
                await _watermark(dispatch, builder, control, evidence)
    return "L3" if roster else "L2" if evidence.proofs else "L1"


async def check_assurance(graph, physical, dispatch, *, builders=None) -> AssuranceReceipt:
    """Keep diagnostics from completed grain reads even when a later control fails."""
    target, policy = physical.logical.assurance_target, graph.assurance
    verified, missing, proofs, levels = set(), set(), {}, []
    missing_keys = extra_keys = duplicates = 0
    failure = None
    if builders is None:
        builders = [FactSQL(graph, b, physical.decision.dialect) for b in branches(physical.logical)]
    for builder in builders:
        branch = builder.branch
        period, fid = branch.scan.period, branch.scan.fact_id
        days = {period.start + timedelta(days=i) for i in range(period.days)}
        evidence = Evidence()
        try:
            levels.append(await _verify_fact(dispatch, builder, evidence, target, policy, days))
        except Refusal as exc:
            failure = exc
        if fid in dispatch.raw_counts:
            empty, gaps = classify_days(days, evidence.counts, evidence.controls,
                                        allow_empty_days=policy.allow_empty_days, obligated=evidence.obligated)
            verified.update(empty)
            missing.update(gaps)
        missing_keys += evidence.missing
        extra_keys += evidence.extra
        duplicates += evidence.duplicates
        if failure:
            break
        proofs[fid] = [evidence.proofs, sorted((d.isoformat(), n) for d, n in evidence.counts.items())]
    invalid = (failure or duplicates or missing_keys or extra_keys or (missing and target != "L1")
               or target == "L1" and not all(dispatch.raw_counts.values()))
    level = "L1" if invalid else min(levels)
    limits = [_LIMITS[level]]
    if failure:
        limits.append(failure.message)
    if graph.numeric.mode == "bounded_decimal":
        limits.append(f"明细在筛选前按 {graph.numeric.rounding} 保留 {graph.numeric.decimal_scale} 位小数。")
    receipt = AssuranceReceipt(
        achieved_level=level, requested_level=target, claim_limits=limits,
        trust_label="L1 核验未通过 · 不可发布" if invalid else trust_label(level),
        allow_empty_days=policy.allow_empty_days, verified_empty_days=sorted(verified - missing),
        missing_days=sorted(missing), missing_keys_count=missing_keys, extra_keys_count=extra_keys,
        duplicate_keys_count=duplicates, numeric_mode=graph.numeric.mode,
        control_digest=digest([physical.source_pins, proofs]) if level != "L1" else None,
    )
    if failure:
        failure.details["assurance"] = receipt.wire()
        raise failure
    require(not invalid and level >= target, "population_gap", "无法证明所需完整度，未把缺报计为零。",
            assurance=receipt.wire())
    return receipt
