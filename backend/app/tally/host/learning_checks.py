"""Small, task-scoped counterexample searches over the managed trial reader."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter, OrderedDict, defaultdict
from datetime import date, timedelta
from typing import TYPE_CHECKING

from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError

from app.data import tally_readonly
from app.data.engine import SnapshotTampered
from app.data.table_versions import SnapshotMissing
from app.db.models import DataSource

from ..contracts import Contract, Refusal, digest, number, require
from ..editions import active
from ..tse import calendar, qualified
from ..tse.projection import ProbeBinding
from ..tsm import predicates
from ..tsm.binding import Calendar
from ..tsm.knowledge import Test
from ..v2_contracts import ConsequenceContrast, ProbeContrastSummary, RelationProbeSpec, TemporalProbeSpec
from . import agent, learning

if TYPE_CHECKING:
    from langchain_core.tools import BaseTool

_LIMIT = "只描述本次可见数据。反例仅针对所查断言，未见反例不能证明完整性、独立性或业务含义。"


async def read_projection(s, p, links, *, meter=None, profile=False, local_read=None):
    """An active learning read always requires its own host reservation."""
    try:
        if meter is None and local_read:
            return await local_read(s, p, links)
        if meter is None:
            raise Refusal("trial_receipt", "学习取证需要已登记的读取操作。")
        return await meter.project(s, p, links, profile=profile)
    except (SnapshotMissing, SnapshotTampered):
        raise Refusal("snapshot_expired", "无法核对已选快照，请重新选择来源批次。", status=409) from None
    except (OSError, ValueError, SQLAlchemyError):
        raise Refusal("trial_read_failed", "受管读取未完成，请核对来源可用性和访问范围。") from None


class _Profile(Contract):
    table: str
    columns: list[str] = Field(min_length=1, max_length=8)


class _Keys(Contract):
    table: str
    keys: list[str] = Field(min_length=1, max_length=8)
    day: str | None = None


class _Identity(_Keys):
    dependent: str | None = None


class _Correspondence(_Keys):
    other_table: str
    other_keys: list[str] = Field(min_length=1, max_length=8)
    other_day: str | None = None


class _Distribution(Contract):
    table: str
    columns: list[str] = Field(min_length=1, max_length=4)
    where: dict | None = None
    against: dict | None = None
    types: dict[str, predicates.Kind] = Field(default_factory=dict)


def _check(ok, message):
    if not ok:
        raise agent.Repair(message)


def _examples(keys):
    # Never truncate two distinct identifiers into the same visible prefix.
    visible = (k for k in keys if all(v is None or len(v) <= 90 for v in k))
    return [list(k) for k in sorted(visible, key=repr)[:3]]


def _common(counts, limit=8):
    return [[list(key) if isinstance(key, tuple) else key, n] for key, n in counts.most_common(limit)
            if all(v is None or len(v) <= 90 for v in (key if isinstance(key, tuple) else (key,)))]


def _profile(items, domains):
    result = {}
    for name, spec in domains.items():
        counts = Counter(spec.key(item["row"][name]) for item in items)
        result[name] = {"distinct": len(counts), "nulls": counts[None], "common": _common(counts)}
    return result


def _index(items, names, domains, dependent=None):
    keys, values, conflicts = Counter(), {}, {}
    missing = unknown = 0
    for item in items:
        row = item["row"]
        key = tuple(domains[k].key(row[k]) for k in names)
        if not all(v is not None and v.strip() for v in key):
            missing += 1
            continue
        keys[key] += 1
        if dependent:
            value = domains[dependent].key(row[dependent])
            if value is None:
                unknown += 1
            elif values.setdefault(key, value) != value:
                conflicts.setdefault(key, [values[key], value])
    repeated = [k for k, n in keys.items() if n > 1]
    summary = {"rows": len(items), "incomplete": missing, "distinct": len(keys),
               "duplicate_keys": len(repeated), "duplicate_examples": _examples(repeated)}
    if dependent:
        examples = _examples(k for k, pair in conflicts.items() if all(len(v) <= 90 for v in pair))
        summary.update(conflicts=len(conflicts), conflict_examples=examples,
                       conflicting_values=[conflicts[tuple(k)] for k in examples], unknown=unknown)
    return keys, summary


def _identity(items, names, domains, dependent):
    keys, summary = _index(items, names, domains, dependent)
    summary["uniqueness"] = ("counterexample" if summary["duplicate_keys"] else
                             "insufficient" if not keys or summary["incomplete"] else "no_counterexample")
    if dependent:
        summary["dependency"] = ("counterexample" if summary["conflicts"] else "insufficient"
                                 if not keys or summary["unknown"] or summary["incomplete"] else "no_counterexample")
    return summary


def _direction(source, target, aligned):
    """Evaluate a directed equality join on the full visible composite keys.

    Excess matches and unmatched rows are measured separately. They may
    cancel in a total row count. No joined rows or sampled estimates needed.
    """
    a, first = source
    b, second = target
    matched = sum(n for k, n in a.items() if k in b)
    expanded = sum(n * b.get(k, 0) for k, n in a.items())
    unknown = not a or not b or first["incomplete"] or second["incomplete"]

    def verdict(counterexample):
        if not aligned:
            return "incomparable"
        if counterexample:
            return "counterexample"
        return "insufficient" if unknown else "no_counterexample"

    return {
        "containment": verdict(bool(a.keys() - b.keys()) and not unknown),
        "target_unique": verdict(bool(second["duplicate_keys"])),
        "no_inflation": verdict(expanded > matched),
        "matched_rows": matched if aligned else None,
        "unmatched_nonnull_rows": sum(a.values()) - matched if aligned else None,
        "inner_rows": expanded if aligned else None,
        "excess_rows": expanded - matched if aligned else None,
    }


def _correspondence(left, right, aligned):
    a, first = left
    b, second = right
    only_a, only_b = a.keys() - b.keys(), b.keys() - a.keys()
    gaps = not a or not b or first["incomplete"] or second["incomplete"]
    sets = "insufficient" if gaps else "counterexample" if only_a or only_b else "no_counterexample"
    one_to_one = "counterexample" if not gaps and (first["duplicate_keys"] or second["duplicate_keys"]) else sets
    return {"left": first, "right": second, "matched": len(a.keys() & b.keys()),
            "left_to_right": _direction(left, right, aligned),
            "right_to_left": _direction(right, left, aligned),
            "left_only": len(only_a), "right_only": len(only_b),
            "left_examples": _examples(only_a), "right_examples": _examples(only_b),
            "key_sets": sets if aligned else "incomparable",
            "one_to_one": one_to_one if aligned else "incomparable"}


def _expression(expr):
    groups = predicates.normalize(expr) if expr is not None else []
    _check(sum(map(len, groups)) <= 16, "请把条件缩小到至多 16 个原子。")
    root, atoms = predicates.expression([[Test.model_validate(t) for t in group] for group in groups])
    _check(sum(len(t.values) for t in atoms) <= 64, "每个条件最多核对 64 个常量。")
    return root, atoms


def _distribution(items, columns, domains, first, second):
    def verdict(expr, row):
        root, atoms = expr
        return predicates.evaluate(root, lambda i: qualified.test(
            atoms[i], row[atoms[i].field], domains[atoms[i].field]))

    counts, common, contrasts = Counter(), Counter(), Counter()
    examples = {"where_only": set(), "against_only": set()}
    witness_columns = [*columns, *(k for k in domains if k not in columns)]
    for item in items:
        row = item["row"]
        key = tuple(domains[k].key(row[k]) for k in columns)
        a = verdict(first, row)
        counts[a] += 1
        if a is True:
            common[key] += 1
        if second:
            b = verdict(second, row)
            if a is None or b is None:
                contrasts["unknown"] += 1
            elif a == b:
                contrasts["both" if a else "neither"] += 1
            else:
                name = "where_only" if a else "against_only"
                contrasts[name] += 1
                examples[name].add(tuple(domains[k].key(row[k]) for k in witness_columns))
    result = {"matched": counts[True], "excluded": counts[False], "unknown": counts[None],
              "distinct": len(common), "common": _common(common)}
    if second:
        result["contrast"] = {k: contrasts[k] for k in ("where_only", "against_only", "both", "neither", "unknown")}
        result["witness_columns"] = witness_columns
        result["examples"] = {k: _examples(v) for k, v in examples.items()}
    return result


def _key(row, domains):
    values = tuple(spec.key(row[name]) for name, spec in domains.items())
    return values if all(v is not None and v.strip() for v in values) else None


def _day(value, cal):
    if type(value) is date or isinstance(value, str) and len(value) == 10:
        return calendar.locate(value, "business_date", cal)[0]
    return calendar.locate(calendar.instant(value, cal), "instant", cal)[0]


def _contrast(name, summary, affected, **values):
    # Only host labels and aggregate counts cross the boundary, including for small groups.
    return ConsequenceContrast(contrast_id=name, summary=summary, affected_row_count=affected,
                               variant_values={k: str(v) for k, v in values.items()})


def _timeline(events):
    """Count all overlapping pairs once and index matches without materializing a join."""
    # Removing a long prefix of expired intervals must not make finding the sole
    # remaining match scan all the empty slots of a large sparse hash table.
    active, days, matches = OrderedDict(), [], []
    overlap = 0
    # Ends sort before starts, including on a shared boundary.
    for day, start, index, value in sorted(events):
        if start:
            overlap += len(active)
            active[index] = value
        else:
            del active[index]
        days.append(day)
        matches.append((len(active), next(iter(active.values())) if len(active) == 1 else None))
    return days, matches, overlap


def _visible_rows(items, known_at, cutoff, cal, counts):
    """A future revision must not supersede or cancel a row visible at the cutoff."""
    for item in items:
        row = item["row"]
        known = row.get(known_at)
        if known_at and known is None:
            counts["nulls"] += 1
        if cutoff and (known is None or calendar.instant_key(known, cal) > cutoff):
            continue
        yield row


def _revision_rows(rows, mode, revision, cal):
    """Resolve versions of (identity, business day or interval start) before cancellation."""
    if not mode:
        return rows
    if mode == "increments":
        sequences = defaultdict(set)
        selected = []
        for key, day, row in rows:
            sequence = sequences[key, day]
            rank = number(row[revision])
            require(rank.denominator == 1 and 1 <= rank <= 2**63 - 1 and rank not in sequence,
                    "revision_sequence", "增量修订必须是从 1 开始且不重复的连续整数。")
            sequence.add(rank)
            selected.append((key, day, row))
        require(all(max(s) == len(s) for s in sequences.values()),
                "revision_sequence", "增量修订序号不连续。")
        return selected

    winners = {}
    for key, day, row in rows:
        grain = key, day
        rank = (calendar.instant_key(row[revision], cal) if mode == "as_of"
                else number(row[revision]) if mode == "latest" else 1)
        prior = winners.get(grain)
        if prior is None or rank > prior[0]:
            winners[grain] = rank, row
        elif rank == prior[0]:
            if mode == "scd2_interval":
                # Several versions of one interval but no dim_revision_col.
                # Known time is a visibility bound, not an implicit ordering.
                return None
            winners[grain] = rank, None
    require(all(row is not None for _, row in winners.values()),
            "revision_conflict", "事实或维度版本不唯一，不能还原归属。")
    return ((key, day, row) for (key, day), (_, row) in winners.items())


def _uncancelled(rows, cancelled):
    for key, day, row in rows:
        if cancelled:
            flag = str(row[cancelled]).lower()
            require(flag in ("0", "1", "true", "false"), "invalid_cancellation", "撤销标记含未知值。")
            if flag in ("1", "true"):
                continue
        yield key, day, row


def _relation_summary(spec, raw, left, right, grain, cal):
    intervals = spec.temporal_mode == "scd2_interval"
    cutoff = calendar.instant_key(spec.as_of, cal) if spec.as_of else None
    historical = bool(cutoff or intervals and spec.period and
                      (spec.exposed_field or spec.temporal_anchor == "period_end"))

    def raw_only():
        # No joined counts or anchor comparisons without an identifiable effective population.
        return ProbeContrastSummary(probe_kind="relation_cardinality", table=spec.table,
                                    diagnostic_mode="raw_only", input_rows=len(raw[spec.table])).wire()

    needs_grain = historical or grain or spec.fact_revision_mode or spec.fact_cancelled_col
    if ((cutoff and not (spec.fact_known_at_col and spec.known_at_col))
            or (needs_grain and not (spec.fact_day_col and grain and spec.fact_revision_mode))
            or (spec.fact_revision_mode == "unique" and spec.fact_revision_col)):
        return raw_only()

    counts = Counter()
    days = {}
    facts = []
    for row in _visible_rows(raw[spec.table], spec.fact_known_at_col, cutoff, cal, counts):
        day = _day(row[spec.fact_day_col], cal) if spec.fact_day_col else None
        key = _key(row, grain) if grain else None
        if grain:
            require(key is not None, "missing_identity", "事实键缺失，不能还原归属。")
            # The wire cannot distinguish day_scoped from reject_moved_day.
            # Check all visible days before revisions, cancellation or windowing.
            if days.setdefault(key, day) != day:
                return raw_only()
        facts.append((key, day, row))

    versions = _revision_rows(facts, spec.fact_revision_mode, spec.fact_revision_col, cal)
    facts = list(_uncancelled(versions, spec.fact_cancelled_col))

    def dim_rows():
        for row in _visible_rows(raw[spec.dimension_table], spec.known_at_col, cutoff, cal, counts):
            key = _key(row, right)
            if key is not None:
                yield key, _day(row[spec.valid_from_col], cal) if intervals else None, row

    dim_mode, order = None, None
    if spec.dim_revision_col:
        dim_mode, order = "latest", spec.dim_revision_col
    elif spec.temporal_mode == "as_of":
        dim_mode, order = "as_of", spec.known_at_col
    elif intervals:
        dim_mode = "scd2_interval"
    versions = _revision_rows(dim_rows(), dim_mode, order, cal)
    if versions is None:
        return raw_only()
    dimension = _uncancelled(versions, spec.dim_cancelled_col)

    anchors = {}
    if intervals and spec.period:
        anchors["period_end"] = spec.period.end - timedelta(days=1)
    if intervals and spec.as_of:
        anchors["as_of_date"] = calendar.locate(spec.as_of, "instant", cal)[0]

    events, direct = defaultdict(list), {}
    for index, (key, start, row) in enumerate(dimension):
        value = row.get(spec.exposed_field)
        if intervals:
            end = row[spec.valid_to_col]
            events[key].append((start, True, index, value))
            if end is not None:
                end = _day(end, cal)
                require(start < end, "invalid_interval", "维度有效区间须为非空的左闭右开区间。")
                events[key].append((end, False, index, None))
        else:
            direct[key] = (direct.get(key, (0, None))[0] + 1, value)

    timelines = {key: _timeline(rows) for key, rows in events.items()}

    def lookup(key, day):
        if not intervals:
            return direct.get(key, (0, None))
        if key in timelines:
            days, matches, _ = timelines[key]
            i = bisect_right(days, day)
            if i:
                return matches[i - 1]
        return 0, None

    fact_keys, fanout = set(), set()
    changes = {name: Counter() for name in anchors} if spec.exposed_field else {}
    for _, day, row in facts:
        if spec.period and not spec.period.start <= day < spec.period.end:
            continue
        key = _key(row, left)
        counts["rows"] += 1
        if key is not None:
            fact_keys.add(key)
            counts["keys"] += 1
        n, _ = lookup(key, anchors.get(spec.temporal_anchor, day))
        counts["matched"] += n > 0
        counts["joined"] += n
        if n > 1:
            fanout.add(key)
            counts["multiplied"] += 1
        if changes:
            base = lookup(key, day)
            for name, stats in changes.items():
                other = lookup(key, anchors[name])
                if max(base[0], other[0]) > 1:
                    stats["ambiguous"] += 1
                    continue
                if base[0] == other[0] == 0:
                    continue
                stats["changed"] += base != other
                stats["comparable"] += 1
    contrasts = [
        _contrast(f"anchor.fact_day.{name}",
                  f"维持原归属的行数。改用 {name} 后变化 {stats['changed']} 行，另有 {stats['ambiguous']} 行多匹配未比较。",
                  stats["changed"], fact_day=stats["comparable"], **{name: stats["comparable"] - stats["changed"]})
        for name, stats in changes.items()
    ]
    kind = "扇出" if fanout else "N:1" if len(fact_keys) < counts["keys"] else "1:1"
    if not counts["matched"]:
        kind = "无匹配"
    contrasts.append(_contrast("cardinality", f"可见键关联基数 {kind}，比较已匹配事实行数与展开行数。",
                               counts["multiplied"], matched=counts["matched"], joined=counts["joined"]))
    return ProbeContrastSummary(
        probe_kind="relation_cardinality", table=spec.table, input_rows=counts["rows"],
        matched_rows=counts["matched"], unmatched_rows=counts["rows"] - counts["matched"],
        fanout_keys_count=len(fanout), overlap_count=sum(t[2] for t in timelines.values()),
        null_known_at_count=counts["nulls"], contrasts=contrasts,
    ).wire()


def _temporal_summary(spec, items, domains, cal):
    """Day-grain ties occupy fanout_keys_count. Cross-day identities occupy overlap_count.

    Report both by name in contrasts too. A gap, invalid revision or latest tie
    is never counted as successfully closed evidence.
    """
    cutoff = calendar.instant_key(spec.as_of, cal) if spec.as_of else None
    groups, days, invalid = defaultdict(dict), defaultdict(set), set()
    counts = Counter()
    for item in items:
        row = item["row"]
        known = row.get(spec.known_at_col)
        if cutoff and known is not None and calendar.instant_key(known, cal) > cutoff:
            continue
        day = _day(row[spec.day_col], cal)
        key = _key(row, domains)
        if key and (not cutoff or known is not None):
            days[key].add(day)
        if spec.period and not spec.period.start <= day < spec.period.end:
            continue
        counts["rows"] += 1
        if spec.known_at_col and known is None:
            counts["nulls"] += 1
            if cutoff:
                continue
        if key is None:
            counts["missing_key"] += 1
            continue
        versions = groups[day, key]
        try:
            rev = 1 if spec.revision_mode == "unique" else number(row[spec.revision_col])
        except Refusal:
            rev = None
        cancelled = row.get(spec.cancelled_col, False)
        if (rev is None or (spec.revision_mode == "increments" and
                            (rev.denominator != 1 or not 1 <= rev <= 2**63 - 1))
                or cancelled not in (0, 1, "0", "1", "true", "false")):
            invalid.add((day, key))
            counts["invalid"] += 1
            continue
        if rev in versions:
            counts["duplicates"] += 1
            versions[rev] = None  # Never choose an arbitrary winner for tied revisions.
        else:
            versions[rev] = cancelled in (1, "1", "true")

    for grain, versions in groups.items():
        if not versions:
            continue
        tied = None in versions.values()
        counts["ties"] += tied
        if spec.revision_mode == "increments":
            missing = int(max(versions)) - len(versions)  # No expansion of large sparse sequences.
            counts["missing"] += missing
            if missing or tied or grain in invalid:
                continue
            effective = versions.values()
        else:
            if grain in invalid:
                continue
            effective = [versions[max(versions)]]
        counts["cancelled"] += sum(c is True for c in effective)
        counts["effective"] += sum(c is False for c in effective)
    keys = {key for _, key in groups}
    moved = sum(len(days[k]) > 1 for k in keys)
    contrasts = [
        _contrast("revision_ties", "按业务日与键核对重复行或同序修订。", counts["duplicates"],
                  tied_keys=counts["ties"], duplicate_rows=counts["duplicates"], incomplete_keys=counts["missing_key"]),
        _contrast("moved_day", "按日与跨日身份核对，统计跨多个业务日的键（含跨窗口）。", moved,
                  day_scoped=len(groups), reject_moved_day=moved),
        _contrast("lifecycle", "可见输入、闭合后有效行与有效版本中的撤销行。", counts["rows"] - counts["effective"],
                  input=counts["rows"], effective=counts["effective"], cancelled=counts["cancelled"],
                  invalid_controls=counts["invalid"]),
    ]
    return ProbeContrastSummary(
        probe_kind="temporal_coverage", table=spec.table, input_rows=counts["rows"],
        matched_rows=counts["effective"], unmatched_rows=counts["rows"] - counts["effective"],
        fanout_keys_count=counts["ties"], overlap_count=moved, missing_sequence_count=counts["missing"],
        null_known_at_count=counts["nulls"], contrasts=contrasts,
    ).wire()


def probe_key(state, method, name, args, tables):
    """The inquiry handle and actual metered read must bind identical evidence."""
    key = dict(version=1, method=method, tool=name, args=args,
               tables=digest({tag: state["tables"][tag] for tag in tables}))
    if name == "check_relation_cardinality":
        # Invalidate pre-guard receipts. Bind the host's policies here because
        # RelationProbeSpec cannot carry them in the model's arguments.
        proposal = state.get("proposal") or {}
        facts = (proposal.get("fact"), *proposal.get("extra_facts", ()))
        policies = {fact.get("fact_id") or (fact["table"] if i else "base"):
                    fact.get("moved_day_policy") or "day_scoped"
                    for i, fact in enumerate(facts) if fact and fact["table"] == args["table"]}
        key.update(version=3, zone=state.get("zone") or Calendar().zone, moved_day_policies=policies)
    return key


async def _bind_probe_clocks(s, link, columns, zone, clocks):
    """Give the unwindowed probe reader the same native clocks as graph execution."""
    native = {col: columns[col] for col in clocks
              if col and predicates.storage(columns[col]) == "timestamp"}
    if not native:
        return link
    source = await s.get(DataSource, link.source_id)
    require(source and source.kind in tally_readonly.SUPPORTED, "unknown_source", "来源已不可用。")
    dialect = tally_readonly.dialect(source)
    modes = {col: "instant" if calendar.native_instant(dialect, physical) else "local_time"
             for col, physical in native.items()}
    bound = ProbeBinding(**link.wire(), clocks=modes)
    bound._calendar = Calendar(zone=zone)
    return bound


def make_tools(s, p, state, turn) -> list[BaseTool]:
    """The actor, snapshot and destination consent never come from tool arguments."""
    from langchain_core.tools import tool
    catalog = state["tables"]
    probes = state.setdefault("probes", [])
    if not catalog:
        # Published metric tags grant no access to the underlying physical sources.
        return []

    def domains(table, columns, kinds):
        _check(table in catalog and 0 < len(columns) <= 10 and len(set(columns)) == len(columns)
               and set(columns) <= catalog[table]["columns"].keys() and kinds.keys() <= set(columns),
               "请只用授权目录中的表标识和原列名，列不可重复。")
        return {k: predicates.domain(catalog[table]["columns"][k], kinds.get(k)) for k in columns}

    def key_columns(table, keys, day, dependent=None):
        names = ([day] if day is not None else []) + keys
        kinds = {k: "identity" for k in keys}
        if day is not None:
            kinds[day] = "date"
        return names, domains(table, names + ([dependent] if dependent is not None else []), kinds)

    async def run(name, args, prepare, *, clocks=()):
        record = {"tool": name, "table": args["table"], "args": args}
        probes.append(record)
        if getattr(turn, "share_values", False) is not True:
            record["status"] = "permission"
            if hasattr(turn, "denied"):
                await turn.denied(name, args, "permission")
            return {"status": "permission", "need": "share_values", "message": "未授权模型使用实际取值和统计摘要。"}
        try:
            projection, summarize = prepare()
            links = {table: learning.projection(catalog[table], sorted(cols)) for table, cols in projection.items()}
            # A self-join reads the union of the roles' columns exactly once.
            by_table = defaultdict(set)
            for table, *names in clocks:
                by_table[table].update(names)
            for table, names in by_table.items():
                links[table] = await _bind_probe_clocks(
                    s, links[table], catalog[table]["columns"], state.get("zone") or Calendar().zone, names)
        except agent.Repair:
            record["status"] = "rejected"
            raise
        except (TypeError, ValueError, Refusal) as exc:
            record["status"] = "rejected"
            raise agent.Repair("请核对列类型和显式条件（all、any、not 或原子条件）。") from exc
        key = probe_key(state, active("observation", True)["fingerprint"], name, args, links)

        async def read():
            # Standalone local diagnostics have no model turn or reservation.
            raw, receipts, vector = await read_projection(
                s, p, links, meter=getattr(turn, "read_meter", None), profile=name == "profile",
                local_read=None if hasattr(turn, "read_meter") else learning.read_trial)
            return {"summary": summarize(raw), "receipts": receipts, "vector": vector}

        try:
            evidence = await turn.evidence("probe", key, read)
        except Refusal as exc:
            if exc.code == "read_timeout":
                record.update(status="deferred", code=exc.code)
                # Never continue past an unacknowledged dispatch. The meter
                # independently keeps the first failure, including prior reads.
                if any(r.get("status") == "unknown" for r in getattr(turn, "usage", {}).get("reads", ())):
                    raise
                return {"status": "deferred", "reason": exc.code, "limit": _LIMIT}
            record.update(status="refused", code=exc.code)
            raise
        if name == "profile" and any(r["truncated"] for r in evidence["receipts"]):
            record.update(status="sampled", **evidence)
            return {"summary": evidence["summary"], "status": "sampled",
                    "sample_rows": evidence["receipts"][0]["row_count"],
                    "limit": "仅为有界前缀样本，不能推断总体数量或分布。" + _LIMIT}
        record.update(status="observed", **evidence)
        if evidence["summary"].get("diagnostic_mode") == "raw_only":
            return {"summary": evidence["summary"], "limit": "生命周期依据不足，仅列原始行数，无法比较历史归属。" + _LIMIT}
        return {"summary": evidence["summary"], "limit": _LIMIT}

    @tool(args_schema=_Profile)
    async def profile(table: str, columns: list[str]) -> dict:
        """检查一张授权表的 1 至 8 列。逐列返回去重数、空值数和至多八个常见值，仅供寻找编码依据。"""
        def prepare():
            specs = domains(table, sorted(columns), {})
            return {table: specs}, lambda raw: _profile(raw[table], specs)
        return await run("profile", {"table": table, "columns": sorted(columns)}, prepare)

    @tool(args_schema=_Identity)
    async def check_identity(table: str, keys: list[str], day=None, dependent=None) -> dict:
        """核对单列或复合键的缺失、重复反例。可另给 day 加入日期，给 dependent 查同键对应不同列值的反例。"""
        def prepare():
            names, specs = key_columns(table, keys, day, dependent)
            return {table: specs}, lambda raw: _identity(raw[table], names, specs, dependent)
        return await run("check_identity", {"table": table, "keys": keys, "day": day, "dependent": dependent}, prepare)

    @tool(args_schema=_Correspondence)
    async def check_correspondence(table: str, keys: list[str], other_table: str, other_keys: list[str],
                                   day=None, other_day=None) -> dict:
        """按顺序双向核对取值包含、目标键唯一和关联膨胀。日期另填 day 和 other_day，须同时给或同时省略。"""
        def prepare():
            _check(table != other_table and len(keys) == len(other_keys) and (day is None) == (other_day is None),
                   "请指定两张不同表和一一对应的键，业务日期另行成对指定。")
            first, left = key_columns(table, keys, day)
            second, right = key_columns(other_table, other_keys, other_day)
            aligned = all(catalog[table].get(k) == catalog[other_table].get(k) for k in ("source_id", "snapshot_id"))
            return {table: left, other_table: right}, lambda raw: _correspondence(
                _index(raw[table], first, left), _index(raw[other_table], second, right), aligned)
        args = {"table": table, "keys": keys, "day": day, "other_table": other_table,
                "other_keys": other_keys, "other_day": other_day}
        return await run("check_correspondence", args, prepare)

    @tool(args_schema=_Distribution)
    async def check_distribution(table: str, columns: list[str], where=None, against=None, types=None) -> dict:
        """按 where 看 1 至 4 列联合分布。可另给 against 查两条件不同的样件。条件沿用规则的原子或 all/any/not，空值未知单列。"""
        def prepare():
            _check(len(set(columns)) == len(columns), "分布列不可重复。")
            first = _expression(where)
            second = _expression(against) if against is not None else None
            atoms = first[1] + (second[1] if second else [])
            names = sorted(set(columns) | {t.field for t in atoms})
            _check(len(names) <= 8, "分布列与条件合计最多读八列。")
            specs = domains(table, names, types or {})
            for atom in atoms:
                predicates.literals(atom, specs[atom.field])
            return {table: specs}, lambda raw: _distribution(raw[table], columns, specs, first, second)
        args = {"table": table, "columns": columns, "where": where, "against": against, "types": types or {}}
        return await run("check_distribution", args, prepare)

    def visible(table, names):
        columns = {name for name in names if name is not None}
        _check(table in catalog and columns <= catalog[table]["columns"].keys(),
               "请只使用当前授权目录的 T 编号与对应表的可见原列名。")
        return columns

    @tool(args_schema=RelationProbeSpec)
    async def check_relation_cardinality(**kwargs) -> dict:
        """核对关联基数、失配与区间重叠。时态比较给 exposed_field、fact_day_col、fact_key_cols、fact_revision_mode 及 period 或 as_of。as_of 须同时给 fact_known_at_col 与 known_at_col。"""
        spec = RelationProbeSpec.model_validate(kwargs)

        def prepare():
            facts = [pair.fact_col for pair in spec.join_keys]
            dims = [pair.dim_col for pair in spec.join_keys]
            fact_controls = [c for c in (spec.fact_day_col, spec.fact_known_at_col, spec.fact_revision_col,
                                         spec.fact_cancelled_col) if c]
            dim_controls = [c for c in (spec.valid_from_col, spec.valid_to_col, spec.known_at_col,
                                        spec.dim_revision_col, spec.dim_cancelled_col) if c]
            _check(all(len(cols) == len(set(cols)) for cols in (fact_controls, dim_controls)),
                   "同一来源的时态、修订和撤销控制列不得重复。")
            projection = {spec.table: visible(spec.table, [*facts, *spec.fact_key_cols, *fact_controls])}
            columns = visible(spec.dimension_table, [*dims, *dim_controls, spec.exposed_field])
            projection.setdefault(spec.dimension_table, set()).update(columns)
            identity = ("source_id", "table", "snapshot_id")
            same = all(catalog[spec.table].get(k) == catalog[spec.dimension_table].get(k) for k in identity)
            _check(not same or spec.allow_self_join, "同一张表的自关联须显式设置 allow_self_join。")
            _check(not spec.period or spec.fact_day_col, "限定 period 时须指定 fact_day_col。")
            _check(spec.temporal_anchor != "period_end" or spec.period, "period_end 须指定左闭右开的 period。")
            _check((spec.temporal_anchor != "as_of_date" and spec.temporal_mode != "as_of") or spec.as_of,
                   "知识时点查询须指定带时区的 as_of。")
            cal = Calendar(zone=state.get("zone") or Calendar().zone)
            left = domains(spec.table, facts, dict.fromkeys(facts, "identity"))
            right = domains(spec.dimension_table, dims, dict.fromkeys(dims, "identity"))
            keys = spec.fact_key_cols
            grain = domains(spec.table, keys, dict.fromkeys(keys, "identity")) if keys else {}
            return projection, lambda raw: _relation_summary(spec, raw, left, right, grain, cal)

        return await run("check_relation_cardinality", spec.wire(), prepare, clocks=(
            (spec.table, spec.fact_day_col, spec.fact_known_at_col),
            (spec.dimension_table, spec.known_at_col),
        ))

    @tool(args_schema=TemporalProbeSpec)
    async def check_temporal_coverage(**kwargs) -> dict:
        """按 table、day_col、key_cols 查重复、修订并列、增量缺号、撤销、未知时点和跨业务日移键。仅返回计数。"""
        spec = TemporalProbeSpec.model_validate(kwargs)

        def prepare():
            columns = visible(spec.table, [spec.day_col, *spec.key_cols, spec.revision_col,
                                           spec.cancelled_col, spec.known_at_col])
            keys = domains(spec.table, spec.key_cols, dict.fromkeys(spec.key_cols, "identity"))
            cal = Calendar(zone=state.get("zone") or Calendar().zone)
            return {spec.table: columns}, lambda raw: _temporal_summary(spec, raw[spec.table], keys, cal)

        return await run("check_temporal_coverage", spec.wire(), prepare,
                         clocks=[(spec.table, spec.day_col, spec.known_at_col)])

    return [profile, check_identity, check_correspondence, check_distribution,
            check_relation_cardinality, check_temporal_coverage]
