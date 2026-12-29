"""Small, task-scoped counterexample searches over the managed trial reader."""
from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError

from app.data.engine import SnapshotTampered
from app.data.table_versions import SnapshotMissing

from ..contracts import Contract, Refusal, digest
from ..editions import active
from ..tse import qualified
from ..tsm import predicates
from ..tsm.knowledge import Test
from . import agent, learning
from .learn_guard_reads import current_read

if TYPE_CHECKING:
    from langchain_core.tools import BaseTool

_LIMIT = "只描述本次可见数据。反例仅针对所查断言，未见反例不能证明完整性、独立性或业务含义。"


async def read_projection(s, p, links, *, meter=None, profile=False, local_read=None):
    """An active learning read always requires its own host reservation."""
    try:
        meter = meter or current_read.get()  # W4 trials.evaluate compatibility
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


def make_tools(s, p, state, turn) -> list[BaseTool]:
    """The actor, snapshot and destination consent never come from tool arguments."""
    from langchain_core.tools import tool
    catalog = state["tables"]
    probes = state.setdefault("probes", [])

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

    async def run(name, args, prepare):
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
        except agent.Repair:
            record["status"] = "rejected"
            raise
        except (TypeError, ValueError, Refusal) as exc:
            record["status"] = "rejected"
            raise agent.Repair("请核对列类型和显式条件（all、any、not 或原子条件）。") from exc
        key = {"version": 1, "method": active("observation", True)["fingerprint"], "tool": name,
               "args": args, "tables": digest({table: catalog[table] for table in links})}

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

    return [profile, check_identity, check_correspondence, check_distribution]
