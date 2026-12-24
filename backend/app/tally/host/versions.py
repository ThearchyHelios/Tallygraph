"""Approved rule replay on retained primitive facts in a certified common domain."""
from __future__ import annotations

from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal
from app.db.base import new_id

from .. import editions
from ..contracts import Contract, Json, Member, digest, require
from ..tae.version import allocate
from ..tse.aggregate import aggregate
from ..tse.planning import scope
from ..tsm.binding import Tables
from . import actions, records
from .access import Release, authorize, identity
from .service import check_enabled


class VersionRequest(Contract):
    old: Member
    new: Member
    mode: Literal["restate", "ordered", "symmetric"]


def common_domain(rel: Release, body: Json) -> Json:
    d = rel.d
    path = next(p for p in d.binding.implementations if p.key == body["path"])
    require(isinstance(path, Tables), "scalar_rules", "固定标量缺少交叉求值所需的基础量。")
    model = d.model.wire()
    # In 1.0 only formula revisions may vary on the rule axis. Changing population,
    # mappings, units or calendar needs fresh, separately authorized source reads.
    return {"space": d.binding.space_id, "object": d.model.object_id, "binding": d.binding.key,
            "model": {k: model[k] for k in ("unit", "format", "population", "facts", "dimensions", "measures")},
            "compare": model["policy"]["compare"], "float": d.model.policy.allow_binary_float,
            "calendar": d.binding.calendar.wire(),
            "physical": {name: link.model_dump(mode="json", exclude={"snapshot_id"})
                         for name, link in path.facts.items()},
            "scope": body["endpoint"]["window"]["days"],
            "access": {k: v["domain"] for k, v in body["vector"].items()},
            "filters": sorted((item["dimension"], item["op"], sorted(item["members"]))
                              for item in body["request"]["filters"])}


async def evaluate(s: AsyncSession, p: Principal, q: VersionRequest, *, replay: bool = False) -> tuple[Release, Json]:
    sources, releases, facts = [], [], []
    for uid in (q.old, q.new):
        graph = await records.load(s, p, uid)
        row = graph[uid]
        require(row.kind == "observation" and (replay or row.actor_id == identity(p)),
                "wrong_coordinate", "请选择两次实际观测的精确坐标。")
        require(replay or not any(n["kind"] != "reviewed" for n in await records.notices(s, graph)),
                "withdrawn", "不能基于已被撤回或更正的观测分配。")
        rel = await authorize(s, p, row.release_id, historical=replay, purpose="restate")
        if not replay:
            check_enabled(rel, {"C10"})
            require("C10" in rel.d.model.policy.allowed, "not_approved", "该版本未获准执行跨版对照。")
        sources.append(row)
        releases.append(rel)
        facts.append((await records.materials(s, row))["facts"])
    old, new = releases
    require(old.row.id != new.row.id and common_domain(old, sources[0].body) == common_domain(new, sources[1].body),
            "no_common_domain", "缺少两端共同的事实、角色、日历或可见范围，不能交叉应用公式。")
    axes = {"restate": ["10", "11"], "ordered": ["00", "01", "11"],
            "symmetric": ["00", "01", "10", "11"]}[q.mode]
    cells = {}
    for key in axes:
        i, j = map(int, key)
        source = sources[j]
        endpoint = source.body["endpoint"]
        material = aggregate(releases[i].d.model, facts[j], endpoint["window"], [])
        if i == j:
            require(material["parent"] == endpoint["parent"], "diagonal_mismatch", "输入无法还原原报。")
        cells[key] = {"rules": releases[i].row.id, "input": source.id, "window": endpoint["window"],
                      "value": material["parent"]["value"], "formula": material["parent"]["formula"],
                      "evidence": source.body["material_hash"]}
    return new, allocate(new.d.model, cells, q.mode)


async def run(s: AsyncSession, p: Principal, q: VersionRequest, key: str) -> str:
    intent = digest(q.wire())
    if prior := await actions.existing(s, p, "version", key, intent):
        return prior
    rel, result = await evaluate(s, p, q)
    action = await actions.reserve(s, p, rel, kind="version", purpose="restate", key=key, intent=intent,
                                   vector={}, budget={"queries": 0, "evaluations": len(result["cells"])})
    async with actions.dispatch(s, p, action) as work:
        record = actions.seal(s, p, rel, action, kind="version", parents=[q.old, q.new],
                              body={"request": q.wire(), "version_analysis": result})
        work.finish(record, queries=0, evaluations=len(result["cells"]))
    return record.id


async def verify(s: AsyncSession, p: Principal, uid: str) -> Json:
    row = (await records.load(s, p, uid))[uid]
    require(row.kind == "version", "wrong_type", "请选择跨版分析。")
    editions.check(row.body)
    _, result = await evaluate(s, p, VersionRequest.model_validate(row.body["request"]), replay=True)
    require(result == row.body["version_analysis"], "changed_result", "原始交叉求值结果无法还原。")
    return {"id": uid, "verified": True, "edition": result["method"], "scope": "common_domain",
            "method_fingerprint": row.body["method_manifest"]["fingerprint"],
            "checks": ["identity", "common_domain", "inputs", "rules", "values"]}
