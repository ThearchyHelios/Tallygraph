"""One bounded scheduler for execution and replay. Only observations cross the I/O boundary."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from uuid import UUID

from app.data.engine import masked_columns
from app.data.rls import has_rls_policies
from app.db.models import DataSource, SourceSnapshot

from ..contracts import digest, require
from ..tae import probes
from ..tsm import predicates
from ..tsm.identity import predicate
from . import learning
from .access import current_sources

MAX_ROUNDS = 8
MAX_STEPS = 4
READ_METADATA = {"attempt", "source_id", "node", "row_count", "truncated", "snapshot", "domain",
                 "statement_hash", "compiled_hash", "columns", "content", "layout"}
READ_INSTANCE = {"query_id", "execution_id", "started", "ended", "elapsed_ms"}


async def fixed(s, p, rel, asset):
    """Check the original catalog even for a round that chose no projection."""
    sid, snapshot = asset["source_id"], asset["snapshot_id"]
    await current_sources(s, p, {sid: asset})
    src = await s.get(DataSource, sid)
    require(snapshot and src.origin == "upload" and not has_rls_policies(src),
            "evidence_scope", "请使用范围可核实的固定版本资料。")
    require(not any(sid == t.source_id and asset["table"] == t.table for t in rel.d.program.sources.values()),
            "circular_evidence", "不能用计算原表作为独立取证来源。")
    snap = await s.get(SourceSnapshot, snapshot, populate_existing=True)
    require(snap and not snap.retired_at and snap.source_id == sid and snap.db_sha256,
            "snapshot_expired", "指定的来源快照不存在或留存已到期。")
    meta = (snap.schema_cache or {}).get("tables", {}).get(asset["table"])
    hidden = {k.split(".")[-1].casefold() for k in masked_columns(src.options)}
    require(meta and asset["columns"] == {c["name"]: str(c.get("type", "")) for c in meta["columns"]
                                         if c["name"].casefold() not in hidden},
            "source_drift", "取证表或字段类型与固定版本不同。")
    return {sid: {"snapshot": snapshot, "sha": snap.db_sha256, "kind": src.kind, "schemas": {},
                  "source": asset["source"], "domain": asset["domain"]}}


def same_snapshot(vector, fixed_vector):
    return {k: {**v, "schemas": {}} for k, v in vector.items()} == fixed_vector


def evidence(scope, asset, check, lineage, vector):
    """Physical observation and source lineage, independent of approved implication."""
    col = check.condition.field
    spec = predicates.domain(asset["columns"][col])
    source = asset["source_id"]
    projection = [source, asset["table"], check.relation.keys, check.relation.day,
                  predicate(check.condition, spec, col)]
    return {"observation": digest([scope, asset["snapshot_id"], projection]),
            "origin": digest(["lineage", lineage]),
            "lineage": [digest(["source", source]), digest(["snapshot", asset["snapshot_id"]]),
                        digest(["content", vector[source]["sha"]])]}


def projection_fields(test):
    return (test.relation.day, *test.relation.keys, test.condition.field)


def read_id(value):
    # Both learning.read_trial and reader.read allocate db.base.new_id().
    if not isinstance(value, str) or len(value) != 32:
        return False
    try:
        uid = UUID(value)
    except ValueError:
        return False
    return uid.version == 4 and uid.hex == value


def read_receipt(receipts):
    require(isinstance(receipts, list) and len(receipts) == 1 and isinstance(receipts[0], dict)
            and (READ_METADATA | READ_INSTANCE) <= receipts[0].keys(),
            "observation_drift", "每个取证投影必须有一份完整查询回执。")
    receipt = receipts[0]
    require(read_id(receipt["query_id"]) and read_id(receipt["execution_id"]),
            "observation_drift", "取证执行或查询编号缺失、格式不符。")
    require(receipt["node"] == "projection" and receipt["attempt"] == 1 and receipt["truncated"] is False
            and type(receipt["row_count"]) is int and receipt["row_count"] >= 0,
            "observation_drift", "取证投影回执不完整。")
    return receipt


def verify_reads(prefix, steps, authorized, closed):
    """Validate the original physical reads, counting each round-local cache entry just once."""
    ids = ("execution_id", "query_id")
    seen = {step["receipts"][0][key] for step in prefix for key in ids}
    cache = {}
    last_end = authorized
    for step in steps:
        receipt = read_receipt(step["receipts"])
        require(receipt["snapshot"] == step["snapshot"]
                and step["vector"][receipt["source_id"]]["domain"] == receipt["domain"],
                "observation_drift", "取证回执与投影、快照或可见范围不一致。")
        require(bool(step["coordinates"]) == bool(step["matched"]) and all(
            qid == receipt["query_id"] and type(i) is int and 0 <= i < receipt["row_count"]
            for qid, i in step["coordinates"]), "probe_drift", "命中行的查询编号或坐标与回执不符。")
        fields = projection_fields(probes.Probe.model_validate(step["probe"]))
        if fields in cache:
            require(cache[fields] == digest(receipt), "observation_drift", "重复使用同一投影时必须沿用完整原回执。")
            continue
        cache[fields] = digest(receipt)
        for key in ids:
            require(receipt[key] not in seen, "observation_drift", "不同取证读取共用了执行或查询编号。")
            seen.add(receipt[key])
        start, end = (datetime.fromisoformat(receipt[k]) for k in ("started", "ended"))
        require(start.tzinfo and end.tzinfo and authorized <= start <= end <= closed,
                "approval_drift", "观察不在提案或确认之后、本轮登记之前。")
        require(last_end <= start, "sequence_drift", "不同取证投影的读取次序倒置或时间重叠。")
        elapsed = receipt["elapsed_ms"]
        require(type(elapsed) is int and 0 <= elapsed <= (end - start) // timedelta(milliseconds=1),
                "observation_drift", "回执中的查询耗时缺失或与起止时间不符。")
        last_end = end


def projection_signature(receipt):
    return digest({k: v for k, v in receipt.items() if k not in READ_INSTANCE})


def original_receipts(fresh, recorded):
    # Match all stable fields before translating fresh query coordinates.
    require(len(recorded) == 1 and recorded[0]["query_id"]
            and projection_signature(fresh) == projection_signature(recorded[0]),
            "observation_drift", "固定快照的投影、内容或查询回执与原记录不符。")
    return recorded


async def execute(s, p, source, scope, focus, number, plan, ids, review, history, fixed_vector,
                  *, recorded=None, original=True):
    """Rebuild from a verified prefix. Never consume recorded choices in a versioned replay."""
    asset, approval = source["asset"], source["approval"]
    links, required = probes.obligations(plan, review, approval, ids)
    cache, steps = {}, []
    vector = fixed_vector

    async def observe(index):
        nonlocal vector
        if recorded is not None:
            require(len(steps) < len(recorded) and recorded[len(steps)]["index"] == index,
                    "sequence_drift", "按原候选重新选择的下一项与执行次序不符，或有遗漏。")
        test = plan.tests[index]
        col = test.condition.field
        fields = projection_fields(test)
        if fields not in cache:
            raw, receipts, vec = await learning.read_trial(s, p, {"probe": learning.projection(asset, list(fields))})
            # Normalize integer layout keys and tuple slots to their event wire format.
            receipts = json.loads(json.dumps(receipts))
            fresh = read_receipt(receipts)
            require(fresh["row_count"] == len(raw["probe"])
                    and all(item["query_id"] == fresh["query_id"] and type(item["index"]) is int
                            and item["index"] == i for i, item in enumerate(raw["probe"])),
                    "observation_drift", "读取的证据行与查询回执无法一一对应。")
            if recorded is not None:
                receipts = original_receipts(fresh, recorded[len(steps)]["receipts"])
            cache[fields] = raw["probe"], receipts, vec, fresh["query_id"]
        rows, receipts, vector, query_id = cache[fields]
        require(same_snapshot(vector, fixed_vector),
                "source_drift", "取证快照或可见范围在执行时发生了变化。")
        spec = predicates.domain(asset["columns"][col])
        result = probes.check(test, focus, rows, exhaustive=source["exhaustive"], spec=spec)
        for coordinate in result["coordinates"]:
            require(coordinate[0] == query_id, "observation_drift", "命中行未引用本次读取的查询。")
            coordinate[0] = receipts[0]["query_id"]
        step = {**result, **evidence(scope, asset, test, source["lineage"], vector),
                "approval": approval, "links": links[index], "required": required, "test_id": ids[index],
                "index": index, "domain": spec.wire(), "probe": test.wire(), "round": number,
                "snapshot": asset["snapshot_id"], "receipts": receipts, "vector": vector}
        if recorded is not None:
            old = recorded[len(steps)]
            require(all(old[k] == step[k] for k in ("approval", "links", "required", "test_id", "probe")),
                    "link_drift", "预测、依赖或推论方向发生变化。")
            require(all(old[k] == step[k] for k in ("observation", "origin", "lineage")),
                    "observation_drift", "命题观察和来源不一致。")
            require(all(digest(old[k]) == digest(v) for k, v in step.items()
                        if k != "vector" or k in old or original),
                    "probe_drift", "取证记录与复查结果不同。")
        steps.append(step)
        return step

    if not original:
        # A historical record can still identify physical observations. Do not
        # apply today's ranking or adjudication to a missing original edition.
        # Old editions may lack execution or timing data, but a citation still
        # cannot resolve the same query id to two different projections.
        queries = {}
        for step in (*history, *recorded):
            receipt = step["receipts"][0]
            signature = projection_signature(receipt)
            require(queries.setdefault(receipt["query_id"], signature) == signature,
                    "observation_drift", "同一历史查询编号指向不同的投影或内容。")
        used = set()
        for old in recorded:
            index = old["index"]
            require(type(index) is int and 0 <= index < len(plan.tests) and index not in used,
                    "link_drift", "检查与原候选不符或发生重复。")
            used.add(index)
            await observe(index)
        require(source["vector"] == vector or not steps and not source["vector"],
                "source_drift", "原始数据版本与登记不符。")
        history.extend(steps)
        return None

    tests = plan.tests
    queue = list(range(len(tests)))
    committed = {j for j, roles in enumerate(links) if any(r not in ("lead", "association") for r in roles)}
    positions = {id(test): i for i, test in enumerate(tests)}
    verdicts = [probes.assess(plan.hypotheses, history)]
    while True:
        before = verdicts[-1]
        reset = not steps and all(v["status"] == "contradicted" for v in before)
        ranking = probes.assess(plan.hypotheses, []) if reset else before
        choice = {"queue": queue.copy(), "remaining": MAX_STEPS - len(steps), "reset": reset}
        action = probes.next_probe([tests[j] for j in queue], ranking, [tests[j] for j in queue if j in committed],
                                   lambda test: ids[positions[id(test)]], trace=choice)
        if len(steps) == MAX_STEPS or not action:
            stop = ("step_limit" if len(steps) == MAX_STEPS else "no_eligible" if queue else
                    "completed" if tests else "empty_plan")
            break
        test, live, contrasts = action
        index = positions[id(test)]
        queue.remove(index)
        step = await observe(index)
        history.append(step)
        verdicts.append(probes.assess(plan.hypotheses, history))
        step.update(selection=choice, live_before=live, contrasts=contrasts,
                    before=[v["status"] for v in before], after=[v["status"] for v in verdicts[-1]])
        if recorded is not None:
            require(digest(recorded[len(steps)-1]) == digest(step),
                    "probe_drift", "选择条件、检查结果或前后裁决不符。")
    trace = {"budget": {"steps": MAX_STEPS, "rounds": MAX_ROUNDS, "round": number},
             "test_ids": ids, "links": links, "required": required, "order": [h["index"] for h in steps],
             "unexecuted": queue, "stop": {"reason": stop, "round_limit": number == MAX_ROUNDS, **choice},
             "verdicts": verdicts, "history_hash": digest(history)}
    if recorded is None:
        source.update(vector=vector, trace=trace)
    else:
        require(source["vector"] == vector, "source_drift", "原始数据版本与登记不符。")
        require(len(steps) == len(recorded) and digest(trace) == digest(source["trace"]),
                "sequence_drift", "执行顺序、预算、各步裁决、未执行项或停止条件不符。")
    return verdicts[-1]
