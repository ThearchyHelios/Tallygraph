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
from ..tsm.identity import execution_coordinates
from ..v2_contracts import AssuranceReceipt, FactAssuranceProof, TemporalJoinProof
from . import aggregate, database, facts, rollup
from .calendar import cut, instant_key, native_boundary, native_instant, native_key
from .planner_v2 import branches, lower_dispatch, schedule_digests, validate_grain
from .projection import boolean_encoding
from .pushdown import SQL, FactSQL, choose, func, lower_verified_plan, validate_pins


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
    obligated: Counter = field(default_factory=Counter)
    proofs: list = field(default_factory=list)
    joins: list[TemporalJoinProof] = field(default_factory=list)
    roster_rows: int = 0
    watermark_types: list[dict[str, str]] = field(default_factory=list)
    missing: int = 0
    extra: int = 0
    duplicates: int = 0


def _validate_inputs(numeric, boolean, reserved):
    require(not numeric, "not_numeric", "数值字段包含非有限值。")
    require(not boolean, "boolean_type", "布尔字段存在非法值。")
    require(not reserved, "reserved_member", "来源成员与缺失成员保留值冲突。")


def _revision_statements(builder):
    """Generate the same ordered obligations for live and offline verification."""
    validate_grain(builder.fact, builder.binding)
    mode = builder.fact.revision_mode
    if builder.fact.moved_day_policy == "reject_moved_day":
        yield "moved", builder.statement(builder.moved_day_query(), builder.binding.source_id, ["assurance"])
    col = builder.binding.cancelled_column
    if mode not in {"latest", "increments"} and not col:
        return
    size = sql.Count(this=sql.Star())
    invalid = []
    if mode in {"latest", "increments"}:
        revision = builder.col(builder.binding.revision_column)
        invalid.append(sql.Count(this=choose(builder.invalid_revision(revision), builder.bind(1))) > builder.bind(0))
    if mode in {"latest", "unique", "effective_view"}:
        invalid.append(size > builder.bind(1))
    if col:
        cancelled = builder.boolean_column(builder.col(col), col)
        flags = [builder.boolean_param(col, value) for value in (False, True)]
        valid = sql.In(this=cancelled, expressions=flags)
        invalid.append(sql.Count(this=choose(valid, builder.bind(1))).neq(size))
    if mode == "increments":
        # A one-based sequence is closed iff it contains n different integer
        # ordinals with endpoints 1 and n. Neither holes nor repeats can pass.
        if builder.dialect != "sqlite":
            not_integer = func("FLOOR", revision).neq(revision)
            invalid.append(sql.Count(this=choose(not_integer, builder.bind(1))) > builder.bind(0))
        invalid.extend([sql.Min(this=revision).neq(builder.bind(1)), sql.Max(this=revision).neq(size),
                        sql.Count(this=sql.Distinct(expressions=[revision])).neq(size)])
    groups = (builder.source(proof=True, before_cancellation=True).select(size.as_("n"))
              .group_by(*builder.revision_keys()).having(sql.or_(*invalid)))
    query = sql.select(size, sql.Sum(this=sql.column("n"))).from_(groups.subquery("conflicts"))
    yield "revisions", builder.statement(query, builder.binding.source_id, ["assurance"])


async def _revisions(dispatch, builder, evidence):
    """Prove revision integrity on visible revisions, before cancellation or P."""
    for kind, statement in _revision_statements(builder):
        async with dispatch.stream(statement) as cursor:
            result = await cursor.one()
        if kind == "moved":
            require(not result[0], "moved_day_revision", "同一事实键的可见修订跨越不同业务日。")
            continue
        conflicts, rows = result
        if builder.fact.revision_mode != "increments":
            evidence.duplicates += int((rows or 0) - conflicts)
            require(not conflicts, "revision_conflict", "最新修订不唯一或修订、撤销标记无效。")
        else:
            require(not conflicts, "revision_sequence", "增量修订必须从 1 开始逐项连续且不重复。")


def _daily_statement(builder):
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
    nums, flags = builder.validation_counts() if not builder.edges else (builder.bind(0),) * 2
    reserved = builder.reserved_count() if not builder.edges else builder.bind(0)
    size = sql.Count(this=sql.Star())
    base = builder.source(proof=True)
    if len(keys) == 1:
        distinct = sql.Count(this=sql.Distinct(expressions=keys))
        query = base.select(day, size, distinct, invalid_count, nums, flags, reserved).group_by(day)
    else:
        rows = base.select(day.as_("d"), size.as_("n"), invalid_count.as_("bad"),
                           nums.as_("nums"), flags.as_("flags"), reserved.as_("reserved")).group_by(day, *keys)
        d = sql.column("d")
        query = sql.select(d, sql.Sum(this=sql.column("n")), size,
                           *(sql.Sum(this=sql.column(c)) for c in ("bad", "nums", "flags", "reserved"))
                           ).from_(rows.subquery("grains")).group_by(d)
    return builder.statement(query, builder.binding.source_id, ["assurance"])


async def _daily(dispatch, builder, evidence):
    async with dispatch.stream(_daily_statement(builder)) as cursor:
        async for day_value, n, distinct, invalid, numeric, boolean, reserved in cursor:
            _validate_inputs(numeric, boolean, reserved)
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
        if builder is None:
            evidence.roster_rows += 1
        require(previous is None or previous <= key, "key_order", "来源排序与日键顺序不一致。")
        if period.start <= day < period.end:
            if builder is None:
                evidence.obligated[day] += 1
            else:
                evidence.counts[day] += 1
            if previous == key:
                evidence.duplicates += 1
            else:
                yield key
        previous = key


def _roster_statements(builder, roster, dialect, file_digest):
    b = SQL(dialect)
    day = b.day(roster.day_column, roster.day_kind)
    kinds = [builder.graph.glossary.terms[t].value_kind for t in builder.fact.grain_terms]
    expected = [day, *(b.key(b.col(col), kind) for col, kind in zip(roster.key_columns, kinds, strict=True))]
    # The registration digest seals original source spellings. Numeric and
    # boolean normalization can change both the spellings and their sort order.
    original = None
    if {"number", "boolean"}.intersection(kinds) and roster.content_digest != file_digest:
        fields = [day, *(b.text(b.col(col)) for col in roster.key_columns)]
        query = sql.select(*fields).from_(b.table(roster.table)).order_by(*fields)
        original = b.statement(query, roster.source_id, ["assurance"])
    order = [day, *(_numeric_order(c, b.dialect) if kind == "number" else c
                    for c, kind in zip(expected[1:], kinds, strict=True))]
    query = sql.select(*expected).from_(b.table(roster.table)).order_by(*order)
    return original, _fact_key_statement(builder), b.statement(query, roster.source_id, ["assurance"]), kinds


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
    original, observed, control, kinds = _roster_statements(builder, roster, ro.dialect(source), source.expected_sha256)
    content = _RosterDigest() if roster.content_digest != source.expected_sha256 else None
    if original:
        async with dispatch.stream(original) as cursor:
            async for row in cursor:
                content.add((_day(row[0]).isoformat(), *(_key(v) for v in row[1:])))
    period = builder.branch.scan.period
    # Two ordered cursors, not a Python set of every key. Duplicates on either
    # side are counted before set subtraction in either direction.
    async with dispatch.stream(observed) as left, dispatch.stream(control) as right:
        seen = _ordered(left, period=period, evidence=evidence, builder=builder)
        due = _ordered(right, period=period, evidence=evidence, kinds=kinds, content=None if original else content)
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
    evidence.proofs.append([roster.snapshot_id, roster.content_digest, source.expected_sha256, evidence.roster_rows,
                            {d.isoformat(): n for d, n in evidence.obligated.items()}])


def _control_statement(builder, control, dialect):
    b = SQL(dialect)
    day, count = b.col(control.control_day_column), b.col(control.control_count_column)
    query = sql.select(day, count).from_(b.table(control.control_table)).where(b.window(day, builder.branch.scan.period))
    return b.statement(query, control.source_id, ["assurance"])


async def _control(dispatch, builder, control, days, evidence):
    batch = dispatch.batches[control.source_id]
    fact = builder.binding
    require(not await database.same_relation(dispatch.batches[fact.source_id], fact.table, batch, control.control_table),
            "invalid_control", "按日控制数必须来自独立的物理控制表，不能复用事实表本身。")
    cols = [control.control_day_column, control.control_count_column]
    require(all(cols) and len(set(cols)) == 2, "invalid_control", "逐日控制总量缺少日期或总数列。")
    await database.verify_table(batch, control.control_table, set(cols))
    values = {}
    async with dispatch.stream(_control_statement(builder, control, ro.dialect(batch.source))) as cursor:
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
    evidence.proofs.append([control.wire(), sorted([d.isoformat(), n] for d, n in values.items())])


async def _watermark(dispatch, builder, control, evidence):
    batch = dispatch.batches[control.source_id]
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
    evidence.watermark_types.append({c: types[c] for c in columns})
    statement = _watermark_statement(builder, control, ro.dialect(batch.source), types, dispatch.knowledge_cutoff)
    async with dispatch.stream(statement) as cursor:
        best = await cursor.one()
    require(all(v is not None for v in best), "open_watermark", "水位未覆盖期间、迟到窗口或指定知识时点。")
    evidence.proofs.append([control.wire(), *(str(v) for v in best)])


def _knowledge_cutoff(cutoff, scan):
    return min(cutoff, scan.as_of.astimezone(UTC)) if scan.as_of else cutoff


def _watermark_statement(builder, control, dialect, types, cutoff):
    b = SQL(dialect)
    table = control.table or builder.binding.table
    columns = [control.watermark_column, control.watermark_closed_at_col or control.watermark_column]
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
        require(len(families) == 1 and families <= {"date", "timestamp"}
                and len({native_instant(b.dialect, types[c]) for c in columns}) == 1,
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
            value = native_boundary(value, calendar, b.dialect, types[columns[0]])
            return b.bind(value.isoformat(), "timestamp")

    # Verify both claims on the SAME record before aggregating. A late mark
    # paired with an unrelated earlier closure is not proof of a closed batch.
    cutoff = _knowledge_cutoff(cutoff, scan)
    valid = [mark >= stamp(boundary), closed >= stamp(boundary + lag), closed >= mark,
             closed <= stamp(cutoff, upper=True)]
    query = sql.select(sql.Max(this=mark), sql.Max(this=closed)).from_(b.table(table)).where(*valid)
    return b.statement(query, control.source_id, ["assurance"])


def join_proof(edge, scan, pins, statements, raw_rows, joined, unmatched):
    require(joined == raw_rows, "join_fanout", "实体关联导致事实扇出或丢行。")
    require(edge.unmatched_policy != "reject" or not unmatched, "unmatched_relation", "存在没有有效归属的事实。")
    data = {
        "fact_id": scan.fact_id, "edge_id": edge.edge_id, "role": edge.role, "cardinality": edge.cardinality,
        "temporal_mode": edge.temporal_mode, "temporal_anchor": edge.temporal_anchor,
        "unmatched_policy": edge.unmatched_policy, "to_source_id": edge.to_source_id,
        "to_table": edge.to_table, "to_source_pin": pins[edge.to_source_id], "to_snapshot_id": edge.snapshot_id,
        "as_of_applied": scan.wire()["as_of"] if edge.known_at_col else None, "input_fact_rows": raw_rows,
        "joined_rows": joined, "max_matches_per_fact": int(joined > unmatched), "unmatched_rows": unmatched,
        "overlap_violations": 0, "statement_digests": statements,
    }
    return TemporalJoinProof(**data, proof_digest=digest(data))


def with_lookup_proofs(receipt, local):
    """Complete local cardinality proofs with counts from the unfiltered scan itself."""
    if not local:
        return receipt
    wire = receipt.wire()
    for fid, joins in local.items():
        proof = wire["fact_proofs"][fid]
        proof["join_proofs"] = [jp.wire() for jp in joins]
        # Keep the full ordered control sequence. Only the scan shared by
        # several local roles needs to appear once.
        proof["statement_digests"].extend(dict.fromkeys(d for jp in joins for d in jp.statement_digests))
        require(len(proof["statement_digests"]) <= 16, "statement_budget", "事实核验语句超过上限。")
    return AssuranceReceipt.model_validate(wire)


def _validation_statement(builder):
    # A non-null equality key is present iff this LEFT JOIN matched.
    matches = [sql.Count(this=builder.col(edge.join_keys[0][1], alias)) for alias, edge in builder.edges]
    query = builder.source(joins=True).select(sql.Count(this=sql.Star()), *builder.validation_counts(),
                                              builder.reserved_count(), *matches)
    return builder.statement(query, builder.binding.source_id, ["assurance"])


def _obligations(policy, target, fid):
    if target == "L1":
        return None, []
    roster = next((r for r in policy.effective_rosters() if r.fact_id == fid), None)
    return roster, [c for c in policy.batch_controls if c.fact_id == fid]


async def _verify_fact(dispatch, builder, evidence, target, policy, days, pins):
    fid = builder.fact.fact_id
    roster, controls = _obligations(policy, target, fid)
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
        statement = _validation_statement(builder)
        async with dispatch.stream(statement) as cursor:
            n, numeric, boolean, reserved, *hits = await cursor.one()
            _validate_inputs(numeric, boolean, reserved)
            require(n == dispatch.raw_counts[fid], "join_fanout", "实体关联导致事实扇出。")
            for (_, edge), hit in zip(builder.edges, hits, strict=True):
                evidence.joins.append(join_proof(edge, builder.branch.scan, pins, [statement.statement_digest],
                                                 dispatch.raw_counts[fid], int(n), int(n - hit)))
    for control in controls:
        if control.control_table:
            await _control(dispatch, builder, control, days, evidence)
        if control.watermark_column:
            await _watermark(dispatch, builder, control, evidence)
    return "L3" if roster else "L2" if evidence.proofs else "L1"


def _control_digest(fid, pins, sources, inputs):
    return digest([fid, {sid: pins[sid] for sid in sorted(set(sources))}, inputs["controls"], inputs["daily_counts"]])


async def check_assurance(graph, physical, dispatch, *, builders=None, schedules=None) -> AssuranceReceipt:
    """Keep diagnostics from completed grain reads even when a later control fails."""
    target, policy = physical.logical.assurance_target, graph.assurance
    verified, missing, proofs, levels = None, set(), {}, []
    missing_keys = extra_keys = duplicates = 0
    failure = None
    if builders is None:
        builders = [FactSQL(graph, b, physical.decision.dialect) for b in branches(physical.logical)]
    for builder in builders:
        branch = builder.branch
        period, fid = branch.scan.period, branch.scan.fact_id
        dispatch.fact_id = fid
        days = {period.start + timedelta(days=i) for i in range(period.days)}
        evidence = Evidence()
        start = len(dispatch.reads)
        achieved = "L1"
        current_failure = None
        try:
            achieved = await _verify_fact(dispatch, builder, evidence, target, policy, days, physical.source_pins)
        except Refusal as exc:
            current_failure = exc
            failure = failure or exc
        empty, gaps = set(), set()
        if fid in dispatch.raw_counts:
            empty, gaps = classify_days(days, evidence.counts, evidence.controls,
                                        allow_empty_days=policy.allow_empty_days, obligated=evidence.obligated)
            verified = empty if verified is None else verified & empty
            missing.update(gaps)
        if evidence.missing or evidence.extra or evidence.duplicates or gaps or current_failure:
            achieved = "L1"
        levels.append(achieved)
        missing_keys += evidence.missing
        extra_keys += evidence.extra
        duplicates += evidence.duplicates
        statements = [r["statement_digest"] for r in dispatch.reads[start:]]
        if statements and fid in dispatch.raw_counts:
            require(len(statements) <= 16, "statement_budget", "事实核验语句超过上限。")
            # Bind each control proof to this fact and its actual proof inputs.
            # Another branch's source changing must not alter this proof.
            sources = [r["source_id"] for r in dispatch.reads[start:]]
            inputs = dispatch.proof_inputs[fid] = {
                "daily_counts": {d.isoformat(): evidence.counts[d] for d in sorted(days)},
                "controls": evidence.proofs,
                "fact_types": builder.control_types, "lookup_types": builder.lookup_types,
                "watermark_types": evidence.watermark_types,
                "knowledge_cutoff": _knowledge_cutoff(dispatch.knowledge_cutoff, branch.scan).isoformat()
                if evidence.watermark_types else None,
            }
            proofs[fid] = FactAssuranceProof(
                fact_id=fid, achieved_level=achieved, raw_row_count=dispatch.raw_counts[fid],
                verified_empty_days=sorted(empty), missing_days=sorted(gaps),
                missing_keys_count=evidence.missing, extra_keys_count=evidence.extra,
                duplicate_keys_count=evidence.duplicates, source_pin=physical.source_pins[branch.scan.source_id],
                control_digest=_control_digest(fid, physical.source_pins, sources, inputs) if achieved != "L1" else None,
                statement_digests=statements,
                join_proofs=evidence.joins, rule_schedule_digests=schedule_digests((schedules or {}).get(fid, {})))
        # A dated count mismatch leaves a complete diagnostic for this fact.
        # Keep checking other facts so the report is independent of branch
        # ordering. Stop immediately on failed reads or unsafe inputs.
        if current_failure and current_failure.code != "control_mismatch":
            break
    if proofs.keys() != graph.facts.keys() or (failure and failure.code != "control_mismatch"):
        # An early refusal cannot establish an intersection over unchecked facts.
        verified = set()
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
        allow_empty_days=policy.allow_empty_days, verified_empty_days=sorted((verified or set()) - missing),
        missing_days=sorted(missing), missing_keys_count=missing_keys, extra_keys_count=extra_keys,
        duplicate_keys_count=duplicates, numeric_mode=graph.numeric.mode,
        fact_proofs=proofs,
        control_digest=digest({fid: p.control_digest for fid, p in proofs.items()}) if level != "L1" else None,
    )
    if failure:
        failure.details["assurance"] = receipt.wire()
        raise failure
    require(not invalid and level >= target, "population_gap", "无法证明所需完整度，未把缺报计为零。",
            assurance=receipt.wire())
    return receipt


def proof_material(receipt, schedules, reads):
    return {
        "statement_digests": [r["statement_digest"] for r in reads],
        "fact_proofs": receipt.wire()["fact_proofs"],
        "join_proofs": {fid: [p.wire() for p in fp.join_proofs] for fid, fp in receipt.fact_proofs.items()},
        "rule_schedules": {fid: {scope: s.wire() for scope, s in compiled.items()}
                           for fid, compiled in schedules.items()},
        "rule_schedule_digests": {fid: schedule_digests(compiled) for fid, compiled in schedules.items()},
    }


class _Phase2ReplaySQL(FactSQL):
    """Reconstruct 3951213c COALESCE(raw, 0) for digest verification only."""

    def _typed_zero(self, op):
        return False


def _legacy_reductions(replay):
    # Phase 2 predates all three fields. Early Phase 3 receipts have the
    # parent seal and reduction states but no explicit version.
    return not {"reduction_version", "parent_digest", "reduction_states"}.intersection(replay)


def _phase2_zero_candidate(graph, replay):
    decision = replay["decision"]
    return (decision["engine"] == "sql_pushdown" and decision["dialect"] != "sqlite"
            and _legacy_reductions(replay)
            and any(op.op in {"count", "distinct"} and op.missing == "zero" and op.measure_term
                    and graph.glossary.terms[op.measure_term].value_kind != "number"
                    for op in graph.operands.values()))


def _replay_plan(graph, logical, replay, *, compiler=FactSQL):
    """Recompile from the projected types that were checked in the read transaction."""
    dialects, decision = replay["source_dialects"], replay["decision"]
    pins, inputs = replay["source_pins"], replay["proof_inputs"]
    validate_pins(graph, pins)
    require(dialects.keys() == pins.keys() and set(dialects.values()) <= {"sqlite", "postgres", "mysql", "oracle"}
            and inputs.keys() == graph.facts.keys(), "replay_proof", "来源方言或事实证明范围不符。")
    builders = []
    for branch in branches(logical):
        scan = branch.scan
        evidence = inputs[scan.fact_id]
        require(dialects[scan.source_id] == decision["dialect"], "replay_proof", "事实来源方言不符。")
        builder = compiler(graph, branch, decision["dialect"])
        builder.control_types = evidence["fact_types"]
        builder.lookup_types = evidence["lookup_types"]
        if "sqlite_scaled_bits" in evidence:
            bound = database.SQLiteNumericRange(evidence["sqlite_scaled_bits"])
            require(builder.dialect == "sqlite" and decision["engine"] == "hybrid_streaming"
                    and bound.needs_stream(replay["raw_counts"][scan.fact_id]),
                    "replay_proof", "SQLite 精确归并范围与下推决策不一致。")
            builder.sqlite_range_guard = True
        database.validate_fact_types(builder, builder.control_types)
        for join in branch.joins:
            edge = graph.binding.relations[join.edge_id]
            database.validate_relation_types(builder, edge, builder.lookup_types[join.edge_id],
                                             dialects[edge.to_source_id])
        builders.append(builder)
    plan = lower_verified_plan(graph, logical, builders, pins, replay["actor_domain"],
                               decision["engine"] == "python_exact_ref", source_dialects=dialects)
    require(plan.decision.wire() == decision, "replay_proof", "执行引擎或下推节点不符。")
    return plan, builders


def _control_instant(value, calendar, dialect, physical):
    # A native date certifies closure at the next business cut. SQLite
    # TG_CLOSURE has already converted it to an absolute UTC timestamp.
    if dialect != "sqlite" and database.storage(physical) == "date":
        value = cut(_day(value) + timedelta(days=1), calendar)
    elif dialect != "sqlite":
        return native_key(datetime.fromisoformat(value), calendar, dialect, physical)
    return instant_key(value, calendar, offset=True)


def latest_closed_watermark(graph, result):
    """Earliest proven local closure. Neither as_of nor a dated count is a watermark."""
    if result.assurance.requested_level == "L1":
        return None
    material = result.replay_material
    closed = []
    for fid in graph.facts:
        inputs = material["proof_inputs"][fid]
        marks = [entry for entry in inputs["controls"]
                 if len(entry) == 3 and isinstance(entry[0], dict) and entry[0].get("watermark_column")]
        if not marks:
            return None
        for (control, _, value), types in zip(marks, inputs["watermark_types"], strict=True):
            column = control["watermark_closed_at_col"] or control["watermark_column"]
            dialect = material["source_dialects"][control["source_id"]]
            closed.append(_control_instant(value, graph.binding.calendar, dialect, types[column]))
    # Compare all nine fractional digits before flooring to the UTC datetime wire precision.
    return datetime.fromisoformat(min(closed)) if closed else None


def _verify_watermark(builder, control, types, dialect, cutoff, values):
    scan, calendar = builder.branch.scan, builder.graph.binding.calendar

    boundary = cut(scan.period.end, calendar).astimezone(UTC)
    deadline = boundary + timedelta(minutes=control.max_lateness_minutes)
    cutoff = _knowledge_cutoff(cutoff, scan)
    columns = (control.watermark_column, control.watermark_closed_at_col or control.watermark_column)
    mark, closed = (_control_instant(value, calendar, dialect, types[column])
                    for value, column in zip(values, columns, strict=True))
    require(instant_key(boundary, calendar) <= mark <= closed <= instant_key(cutoff, calendar)
            and closed >= instant_key(deadline, calendar), "replay_proof", "水位未证明批次已闭合。")


def _replay_checks(builder, replay, fp, target):
    """Reconstruct every pre-population read, including the exact static join query."""
    policy, scan = builder.graph.assurance, builder.branch.scan
    fid = scan.fact_id
    inputs, dialects = replay["proof_inputs"][fid], replay["source_dialects"]
    daily = inputs["daily_counts"]
    days = [scan.period.start + timedelta(days=i) for i in range(scan.period.days)]
    require(set(daily) == {d.isoformat() for d in days} and all(type(n) is int and n >= 0 for n in daily.values())
            and sum(daily.values()) == fp.raw_row_count, "replay_proof", "逐日实收计数与事实范围不符。")
    observed = {d: daily[d.isoformat()] for d in days}
    roster, controls = _obligations(policy, target, fid)
    checks = [(stmt, 1) for _, stmt in _revision_statements(builder)]
    records, dated = [], {}
    stream_keys = builder.needs_key_stream()
    if roster:
        file_digest, roster_rows = inputs["controls"][0][2:4]
        require(roster.independent_attested and roster.source_id != scan.source_id and file_digest
                and type(roster_rows) is int and roster_rows >= fp.raw_row_count,
                "replay_proof", "独立清单依据缺失。")
        original, left, right, _ = _roster_statements(builder, roster, dialects[roster.source_id], file_digest)
        if original:
            checks.append((original, roster_rows))
        checks.extend([(left, fp.raw_row_count), (right, roster_rows)])
        records.append([roster.snapshot_id, roster.content_digest, file_digest, roster_rows,
                        {d: n for d, n in daily.items() if n}])
    elif stream_keys:
        checks.append((_fact_key_statement(builder), fp.raw_row_count))
    else:
        checks.append((_daily_statement(builder), sum(n > 0 for n in daily.values())))
    validation = None
    if builder.edges or roster or stream_keys:
        validation = _validation_statement(builder)
        checks.append((validation, 1))
    watermarks = iter(inputs["watermark_types"])
    for control in controls:
        dialect = dialects[control.source_id]
        if control.control_table:
            checks.append((_control_statement(builder, control, dialect), len(days)))
            dated = observed
            records.append([control.wire(), [[d.isoformat(), observed[d]] for d in days]])
        if control.watermark_column:
            types = next(watermarks)
            cutoff = datetime.fromisoformat(inputs["knowledge_cutoff"])
            require(cutoff.utcoffset() is not None, "replay_proof", "水位知识时点无偏移。")
            checks.append((_watermark_statement(builder, control, dialect, types, cutoff), 1))
            values = inputs["controls"][len(records)][1:]
            _verify_watermark(builder, control, types, dialect, cutoff, values)
            records.append([control.wire(), *values])
    require(not list(watermarks) and digest(records) == digest(inputs["controls"]),
            "replay_proof", "独立清单或批次控制与事实逐日计数不符。")
    # A successful roster anti-join has exactly the same in-period keys.
    empty, gaps = classify_days(days, observed, dated, allow_empty_days=policy.allow_empty_days,
                                obligated={d for d in days if roster and observed[d]})
    level = "L3" if roster else "L2" if controls else "L1"
    sources = [s.source_id for s, _ in checks]
    control_digest = _control_digest(fid, replay["source_pins"], sources, inputs) if records else None
    require(fp.achieved_level == level >= target and fp.control_digest == control_digest
            and not (fp.missing_keys_count or fp.extra_keys_count or fp.duplicate_keys_count)
            and fp.verified_empty_days == sorted(empty) and fp.missing_days == sorted(gaps)
            and (not gaps or target == "L1"), "replay_proof", "事实控制摘要、等级或日覆盖不符。")
    return checks, validation


def _verify_support(builder, result, fp):
    branch, graph = builder.branch, builder.graph
    fid, raw = fp.fact_id, fp.raw_row_count
    replay = result.replay_material
    n = replay["parent_support"][fid]
    require(type(n) is int and type(replay["raw_counts"][fid]) is int and raw == replay["raw_counts"][fid]
            and (graph.policy.min_group_size <= n <= raw or n == raw == 0)
            and (branch.population or n == raw), "replay_proof", "事实父量支持度与实收不符。")
    def zero_operands(values):
        return all(a.op in {"sum", "count", "distinct"} and values[a.operand_id] == "0"
                   for a in branch.aggregate.accumulators)

    if not raw:
        require(len(fp.verified_empty_days) == branch.scan.period.days and zero_operands(result.parent_operands),
                "replay_proof", "零父量缺少该事实自己的逐日零控制。")
    sizes = []
    structural = graph.facts[fid].missing_group == "structural_zero"
    for row in result.full_partitions:
        size = row["support"][fid]
        require(type(size) is int and (size >= graph.policy.min_group_size
                or size == 0 and structural and zero_operands(row["operands"])),
                "replay_proof", "分区支持度或结构性零值不符。")
        sizes.append(size)
    require(sum(sizes) == n if branch.aggregate.group_terms else not sizes,
            "replay_proof", "分区支持度无法还原事实父量。")
    return sum(v > 0 for v in sizes)


def _verify_reads(reads, expected):
    counts = {}
    for read, (fid, stmt, count) in zip(reads, expected, strict=True):
        require(read.keys() == {"fact_id", "source_id", "nodes", "statement_digest", "rows"}
                and read["fact_id"] == fid and read["source_id"] == stmt.source_id and read["nodes"] == stmt.node_ids
                and read["statement_digest"] == stmt.statement_digest and type(read["rows"]) is int
                and read["rows"] >= 0 and (count is None or read["rows"] == count),
                "replay_proof", "执行读取顺序、摘要、来源或行数不符。")
        counts[stmt.statement_digest] = read["rows"]
    return counts


def _verify_join_counts(graph, proofs, group_terms, partitions, read_counts):
    """Cross-check pre-filter match claims against independent evidence."""
    for fid, fp in proofs.items():
        for jp in fp.join_proofs:
            edge = graph.binding.relations[jp.edge_id]
            matched = jp.input_fact_rows - jp.unmatched_rows
            require(jp.max_matches_per_fact == int(matched > 0)
                    and (edge.unmatched_policy != "reject" or jp.unmatched_rows == 0),
                    "replay_proof", "关联命中数与基数或未匹配策略不符。")
            # The statement sequence was reconstructed for this exact role:
            # a dedicated lookup follows the scan, SQL joins have one proof read.
            if len(jp.statement_digests) == 2:
                require(not matched or read_counts[jp.statement_digests[1]] > 0,
                        "replay_proof", "空关联查询无法证明事实命中。")
            terms = edge.exposed_terms.keys() & set(group_terms)
            if not terms:
                continue
            # A partition with several exposed terms witnesses the same facts
            # only once. NULL attributes and population filters can hide hits.
            support = 0
            for row in partitions:
                if any(row["groups"][t] not in (None, facts.UNKNOWN_MEMBER) for t in terms):
                    support += row["support"][fid]
                    require(support <= matched, "replay_proof", "关联分区支持度超过已命中事实数。")


def _verify_fact_replay(builder, plan, result, statements, expected_schedules):
    branch, graph = builder.branch, builder.graph
    scan = branch.scan
    fp = result.assurance.fact_proofs[scan.fact_id]
    checks, validation = _replay_checks(builder, result.replay_material, fp, plan.logical.assurance_target)
    # Hash the complete received schedule, including the piecewise mode and
    # every identity gap. A null lowered predicate alone is not an identity.
    received = result.replay_material["rule_schedules"][scan.fact_id]
    require(fp.source_pin == plan.source_pins[scan.source_id]
            and fp.rule_schedule_digests == expected_schedules == {scope: digest(s) for scope, s in received.items()}
            and len(fp.join_proofs) == len(branch.joins), "replay_proof", "事实来源、规则或关联证明缺失。")
    groups = _verify_support(builder, result, fp)
    fact = statements[scan.node_id]
    lookups = [statements[node.node_id] for node in branch.lookups]
    scan_rows = fp.raw_row_count
    if plan.decision.engine == "sql_pushdown":
        scan_rows = groups + int(bool(scan_rows) or not branch.aggregate.group_terms)
    # Lookup indexes are populated before the scan. The proof lists the
    # shared scan once, followed by the individual lookup statements.
    reads = [(scan.fact_id, s, count) for s, count in checks]
    inputs = [(scan.fact_id, s, None) for s in lookups] + [(scan.fact_id, fact, scan_rows)]
    digests = [s.statement_digest for s, _ in checks]
    if lookups:
        digests.extend(s.statement_digest for s in [fact, *lookups])
    require(fp.statement_digests == digests, "replay_proof", "事实核验读取摘要不符。")
    for join, jp in zip(branch.joins, fp.join_proofs, strict=True):
        edge = graph.binding.relations[join.edge_id]
        actual = ([fact.statement_digest, statements[join.right_id].statement_digest] if join.right_id
                  else [validation.statement_digest])
        require(jp == join_proof(edge, scan, plan.source_pins, actual, fp.raw_row_count,
                                 jp.joined_rows, jp.unmatched_rows), "replay_proof", "关联证明与实际角色或读取不符。")
    return reads, inputs, groups + 1


def _verify_latest_days(op, state, daily):
    # Every winning cell needs at least one fact on its final day. All of
    # its included rows must fit within the observed prefix ending that day.
    ends, included = Counter(), Counter()
    weight = "valid" if op.missing == "skip" else "qualified"
    for cell in state["groups"] or [state["parent"]]:
        ends[cell["at"]] += 1
        included[cell["at"]] += cell[weight]
    require(ends.keys() <= daily.keys(), "replay_proof", "最新时点超出事实证明期间。")
    remaining = 0
    for day, count in sorted(daily.items()):
        remaining += count - included[day]
        require(ends[day] <= count and remaining >= 0, "replay_proof", "最新时点与逐日实收计数不符。")


def _verify_reductions(graph, groups, result, schedules, period, *, fact_proofs=None):
    replay = result.replay_material
    legacy = _legacy_reductions(replay)
    if "reduction_version" in replay:
        require(replay["reduction_version"] == rollup.REDUCTION_VERSION, "replay_proof", "归并回执版本不符。")
    require(legacy or "parent_digest" in replay, "replay_proof", "含有归并状态的回执缺少 parent_digest。")
    states = None if legacy else replay.get("reduction_states", {})
    require(legacy or isinstance(states, dict), "replay_proof", "reduction_states 格式不符。")
    mismatch = not legacy and replay["parent_digest"] != digest(
        [result.parent_total, result.parent_operands, result.displayed_rows, result.hidden_net])
    message = "parent_digest 与父值或展示输出摘要不一致。" if mismatch else ""
    try:
        require(result.parent_operands.keys() == graph.operands.keys(), "replay_proof", "父操作数范围不符。")
        rollup.verify_reductions(graph, groups, result.parent_operands, replay["parent_support"],
                                 result.full_partitions, states, period=period, rule_schedules=replay["rule_schedules"],
                                 fact_proofs=fact_proofs)
        operands = {oid: number(result.parent_operands[oid]) for oid in graph.operands}
        for oid, op in graph.operands.items():
            value = operands[oid]
            if op.op == "latest" and states is not None:
                _verify_latest_days(op, states[oid], replay["proof_inputs"][op.fact_id]["daily_counts"])
            if op.domain == "nonnegative":
                require(value >= 0, "replay_proof", f"非负操作数 {oid} 违反适用域。")
            elif op.domain == "positive":
                schedule = schedules[op.fact_id].get(oid)
                filtered = op.where or (schedule and any(s.effective_predicate for s in schedule.slices))
                empty = not replay["parent_support"][op.fact_id] or filtered
                require(value > 0 or value == 0 and empty and op.op in {"sum", "count", "distinct"},
                        "replay_proof", f"正值操作数 {oid} 违反适用域。")
        _, total = aggregate.evaluate_v2(graph, operands, parent=True)
        require(total == number(result.parent_total), "replay_proof", "父操作数无法还原父值。")
    except Refusal as exc:
        raise Refusal("replay_proof", message + exc.message) from None
    require(not mismatch, "replay_proof", message)


def verify_replay_proofs(graph, request, result, *, side="target", release_fingerprint=None, rule_compiler=None):
    """Rebind a sealed observation to its request without a live connection.

    Host verifies the committed result and read receipts. Here we additionally
    check that those receipts prove this plan, each fact and each selected role.
    """
    logical, schedules = lower_dispatch(graph, request, release_fingerprint, side, rule_compiler)
    try:
        replay = result.replay_material.copy()
        seal = replay.pop("proof_digest")
        receipt = AssuranceReceipt.model_validate(result.assurance.wire())
        reads = replay["queries"]
        expected = {**execution_coordinates(graph, request, side), **proof_material(receipt, schedules, reads),
                    "release_fingerprint": logical.release_fingerprint, "partition_digest": digest(result.full_partitions)}
        proofs = receipt.fact_proofs
        require(seal == digest([result.plan_id, replay, receipt.wire()])
                and digest({k: replay[k] for k in expected}) == digest(expected)
                and proofs.keys() == graph.facts.keys() == replay["raw_counts"].keys() == replay["parent_support"].keys()
                and receipt.achieved_level >= receipt.requested_level == logical.assurance_target,
                "replay_proof", "执行坐标、规则计划或完整性证明摘要不符。")
        plan, builders = _replay_plan(graph, logical, replay)
        if result.plan_id != plan.plan_id and _phase2_zero_candidate(graph, replay):
            # Never dispatch this compiler. All original plan, statement, read
            # and proof checks below still apply to the reconstructed SQL.
            plan, builders = _replay_plan(graph, logical, replay, compiler=_Phase2ReplaySQL)
        require(result.plan_id == plan.plan_id, "replay_proof", "执行计划摘要不符。")
        statements = {nid: stmt for stmt in plan.statements for nid in stmt.node_ids}
        checks, data, aggregate_rows = [], [], 0
        for builder in builders:
            fid = builder.fact.fact_id
            proof_reads, inputs, rows = _verify_fact_replay(builder, plan, result, statements,
                                                           expected["rule_schedule_digests"][fid])
            checks.extend(proof_reads)
            data.extend(inputs)
            aggregate_rows += rows
        read_counts = _verify_reads(reads, checks + data)
        _verify_reductions(graph, request.groups, result, schedules, builders[0].branch.scan.period,
                           fact_proofs=proofs)
        _verify_join_counts(graph, proofs, request.groups, result.full_partitions, read_counts)
        controls = {fid: proof.control_digest for fid, proof in proofs.items()}
        minimum = min(p.achieved_level for p in proofs.values())
        empty = set.intersection(*(set(p.verified_empty_days) for p in proofs.values()))
        gaps = set.union(*(set(p.missing_days) for p in proofs.values()))
        require(receipt.control_digest == (digest(controls) if minimum != "L1" else None)
                and receipt.achieved_level == minimum and receipt.trust_label == trust_label(minimum)
                and receipt.allow_empty_days == graph.assurance.allow_empty_days
                and receipt.numeric_mode == graph.numeric.mode
                and not (receipt.missing_keys_count or receipt.extra_keys_count or receipt.duplicate_keys_count)
                and receipt.verified_empty_days == sorted(empty - gaps) and receipt.missing_days == sorted(gaps)
                and replay["aggregate_rows"] == aggregate_rows, "replay_proof", "事实完整性依据与汇总回执不符。")
    except Refusal as exc:
        if exc.code == "replay_proof":
            raise
        raise Refusal("replay_proof", "封存的来源、读取或核验依据无效。") from None
    except (KeyError, TypeError, IndexError, ValueError, AttributeError, StopIteration, OverflowError):
        raise Refusal("replay_proof", "封存的核验依据缺失或无效。") from None
    return receipt
