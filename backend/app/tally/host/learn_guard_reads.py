"""Durable learning receipts at the existing TSE Meter boundary.

The meter sees the call into the managed engine and its returned rows. It
cannot observe rows buffered inside a driver that never returned a result.
Keep both the known prefix and the unresolved dispatch in that case.
"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar

from app.data.engine import SnapshotTampered
from app.data.guard import SqlRejected
from app.db.base import utcnow

from ..contracts import digest, require
from ..tse import reader

current_read: ContextVar[ReadMeter | None] = ContextVar("learning_read", default=None)


class ReadMeter:
    def __init__(self, turn, item):
        from .learning import TrialMeter
        self.turn, self.item = turn, item
        self.meter = TrialMeter(turn.s, turn.p)
        self.task = asyncio.current_task()
        self.vector = None
        self.result = None

    async def project(self, s, p, links):
        turn, item = self.turn, self.item
        require(self.task is asyncio.current_task() and s is turn.s and p is turn.p
                and "queries" not in item and links,
                "trial_receipt", "取证操作必须对应本次唯一的授权投影。")
        item.update(queries=[], rows=0, receipts=0)
        require(item["kind"] == "trial" or turn.share_values is True,
                "permission", "未授权模型探查实际取值。", status=403)
        await turn.check()
        for link in links.values():
            require(any(asset["source_id"] == link.source_id and asset["table"] == link.table
                        and asset.get("snapshot_id") == link.snapshot_id
                        and set(reader.columns(link)) <= asset["columns"].keys()
                        for asset in turn.state["tables"].values()),
                    "scope_changed", "取证投影超出已选来源、批次或字段。", status=403)
        self.vector = (await reader.describe_sources(s, links, p))["vector"]
        item.update(planned=len(self.vector), vector=digest(self.vector))
        try:
            raw, receipts = await reader.read(
                s, links, self.vector, p, periods=[], row_budget=50000, timeout=25,
                action=turn.action_id, attempt=turn.usage["attempt"], meter=self)
        except (SnapshotTampered, SqlRejected):
            # These are pre-execution engine guards. Do not invent an empty SQL result.
            if self.pending:
                item["queries"][-1].update(status="refused", complete=False)
            raise
        queries = item["queries"]
        require(len(queries) == len(receipts) == len(self.vector)
                and set(raw) == links.keys() and sum(map(len, raw.values())) == item["rows"]
                and all(q["status"] == "received" and q["complete"]
                        and r.get("query_id") == q["query_id"] and r.get("row_count") == q["rows"]
                        and r.get("statement_hash") == q["statement_hash"] and r.get("truncated") is False
                        and r.get("source_id") == q["source_id"] and r.get("snapshot") == q["snapshot"]
                        and r.get("domain") == self.vector[q["source_id"]]["domain"]
                        and r.get("execution_id") == turn.action_id
                        for q, r in zip(queries, receipts)),
                "trial_receipt", "取证回执与实际读取不符。")
        self.result = digest([receipts, self.vector])
        item["complete"] = True
        return raw, receipts, self.vector

    @property
    def pending(self):
        return any(q["status"] == "dispatched" for q in self.item.get("queries", ()))

    async def begin(self, coordinate, *, queries, request_hash):
        item = self.item
        prior = item["queries"]
        require(queries == 1 and not self.pending and len(prior) < len(self.vector)
                and not any(q["query_id"] == coordinate for q in prior),
                "trial_receipt", "查询与计划不一致。")
        await self.meter.begin(coordinate, queries=queries, request_hash=request_hash)
        sid = list(self.vector)[len(prior)]
        request = dict(query_id=coordinate, source_id=sid, request_hash=request_hash,
                       snapshot=self.vector[sid]["snapshot"], at=utcnow().isoformat(), status="reserved")
        prior.append(request)
        if len(prior) == 1:
            item["dispatched"] = None
        # After the checkpoint, revalidate before reader.read can call the engine.
        try:
            await self.turn.persist()
            await self.turn.check()
        except BaseException:
            request["status"] = "not_sent"
            item["dispatched"] = len(prior) > 1
            raise
        request["status"] = "dispatched"
        item["dispatched"] = True

    async def received(self, coordinate, *, queries, rows, evidence):
        item = self.item
        require(queries == 1 and self.pending and type(rows) is int and rows >= 0
                and type(evidence.get("truncated")) is bool, "trial_receipt", "查询返回用量无效。")
        await self.meter.received(coordinate, queries=queries, rows=rows, evidence=evidence)
        request = item["queries"][-1]
        request.update(status="received", rows=rows, complete=not evidence["truncated"],
                       truncated=evidence["truncated"], statement_hash=evidence["statement_hash"],
                       ms=evidence["elapsed_ms"])
        item["rows"] += rows
        item["receipts"] += 1
        item["truncated"] = evidence["truncated"]
        # Do this before TSE's truncation/shape checks, summaries or any later query.
        await self.turn.persist()
        await self.turn.check()
        require(item["rows"] <= 50000 and evidence["snapshot"] == request["snapshot"],
                "trial_receipt", "返回批次或行数超出本次计划。")

    def verify(self, value):
        receipts = value.get("receipts") or []
        if "queries" in self.item:
            require(self.result and self.result == digest([receipts, value.get("vector")]),
                    "trial_receipt", "取证结果缺少原始查询回执。")
        else:
            # Existing host callbacks can supply already collected, local receipts.
            counts = [r.get("row_count", r.get("rows")) for r in receipts]
            require(all(type(n) is int and n >= 0 for n in counts),
                    "trial_receipt", "读取用量无效。")
            truncated = any(r.get("truncated") for r in receipts)
            self.item.update(receipts=len(receipts), rows=sum(counts), dispatched=bool(receipts),
                             truncated=truncated, complete=not truncated)
            require(not truncated, "truncated", "受管查询结果被截断，无法采用。")
