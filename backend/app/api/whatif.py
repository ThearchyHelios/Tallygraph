"""数字推演与目标倒推求解：在一次运行的基础上改动输入，推演指标及下游级联口径卡会怎样变化，或反推达成目标所需的自变量阈值，不改原运行。

POST /api/runs/{run_id}/evidence/whatif：证据面板里点开口径卡上的一个数，改某个输入的值、或者排除它背后查询结果里的
几行，看这个指标、沿工作流图拓扑级联传播的下游口径卡（cascaded_cards）和报告里引用它的地方会变成多少。推演永远不是出具：
不追加任何事件（last_seq 不变）、不落工件、不改报告，结果只交回给发请求的人。

POST /api/runs/{run_id}/whatif/goal-seek：给定目标口径卡、目标指标 target_metric、期望目标值 target_value 与待反推的自变量路径
variable_path（支持本卡直接输入或上游口径卡级联输入，以及可选搜索上下界），使用确定性受保护割线法 + 二分法（Safeguarded
Secant + Bisection）精确求解自变量阈值，并返回完整的正向重算与级联验算链。

GET /api/runs/{run_id}/evidence/whatif/rows：推演时勾行用，按页取封存范围内一份查询快照的行（遮罩列写「已遮罩」）。
证据面板的查询步骤只给被引用的行前后各 2 行，整份结果作输入（len(vars.res.rows) 这种）时每一行都可能要勾。

只认这次运行封存范围内的工件，和证据接口同一套白名单（api/evidence.py 的 _sealed / _sealed_loader）：口径卡的指标集
从封存的 node.finished 台账找，排除行只认封存范围内交回过的查询快照，nodes.* 的完整值从封存的节点产出工件取，
vars.* 的完整值（value_artifact）只认封存的指标集里写着的。还在运行、停在审批的运行也能推演，结果里 sealed 为假：
数据可能还会变。遮罩列（查询当时记下的加数据源现在设的，SQL 里改了名字的也算）不给值、也不能拿来推演，用到它的指标
原值也不给，见 engine/recompute.py。
"""
from __future__ import annotations

import asyncio
import copy
import heapq
import math
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any

from fastapi import APIRouter, Body

from app.api.coded import CodedHTTPException
from app.api.evidence import (
    MASKED,
    MISSING_QUERY,
    REPORT_NOT_FOUND,
    TAMPERED_QUERY,
    _MEMO,
    _Masks,
    _MaskSets,
    _reports,
    _Sealed,
    _sealed,
    _sealed_cards,
    _sealed_loader,
    _snapshot_secrets,
    copied_inputs,
)
from app.core.artifact_store import load
from app.engine import recompute
from app.engine.merge_query import MERGE_SOURCE

router = APIRouter(prefix="/api/runs", tags=["whatif"])

BAD_REQUEST = "whatif_bad_request"
BAD_INPUT = "whatif_bad_input"
CARD_NOT_FOUND = "whatif_card_not_found"
CARD_TAMPERED = "whatif_card_tampered"
METRIC_NOT_FOUND = "whatif_metric_not_found"

BAD_REQUEST_TEXT = ("请求格式有误：card 应为口径卡节点的 ID；report、metric 可省略，填写时为节点 ID 和指标 ID；"
                    "overrides.inputs 应为「输入路径 → 新值」，overrides.exclude_rows 应为「查询快照的工件 ID → 行号列表」")
GOAL_SEEK_BAD_REQUEST_TEXT = (
    "请求格式有误：须提供目标口径卡 card（或 target_card）、目标指标 target_metric（或 metric）、有限数值 target_value "
    "以及待反推的自变量路径 variable_path；可选提供搜索上下界 lower_bound / upper_bound（或 bounds）"
)
#: 一次最多改几个输入、排除几份快照里的行、每份最多几行：再多就是请求写错了
MAX_INPUTS = 200
MAX_SNAPSHOTS = 50
MAX_ROWS = 10000
#: 勾行时一页给几行、最多几行
ROWS_PAGE = 50
MAX_ROWS_PAGE = 200
OUT_OF_SCOPE = "这份查询快照不属于这次运行，或不在封存范围内，不能用于推演"

DEFAULT_TOLERANCE = 1e-7
DEFAULT_MAX_ITERATIONS = 64


@dataclass(frozen=True)
class _DownstreamSpec:
    node_id: str
    artifact: str
    card: dict[str, Any]
    started: int
    copied: Mapping[int, Mapping[str, Any]]


@dataclass
class _VirtualCardState:
    node_id: str
    artifact: str
    original_card: dict[str, Any]
    virtual_card: dict[str, Any]
    metrics_by_index: list[dict[str, Any]]
    metrics_by_id: dict[str, dict[str, Any]]
    maybe_changed: bool


@router.post("/{run_id}/evidence/whatif")
async def evidence_whatif(run_id: str, payload: Any = Body(None)) -> dict[str, Any]:
    """在一次运行的口径卡上推演：请求体 {report?, card, metric?, overrides: {inputs, exclude_rows}}。

    返回 {sealed, seal, card, metrics, segments, unsupported, affected_cards, cascaded_cards}：每个指标的旧值、新值、
    变化量和输入，报告里引用这些指标的地方会写成什么，不能用于推演的输入和原因，可能受影响的下游口径卡，以及沿工作流图
    拓扑序自动级联重算的下游口径卡结果（cascaded_cards）。
    """
    report, card_node, metric, changes = _request(payload)
    sealed = await _sealed(run_id)
    reports = _reports(sealed)
    if report is not None and not any(r.node_id == report for r in reports):
        raise CodedHTTPException(404, "本次运行中没有所选报告撰写节点的文档", REPORT_NOT_FOUND)
    cards = _sealed_cards(sealed)
    artifact, card, started = _card_of(sealed, cards, card_node, reports, report)
    if metric is not None and not any(isinstance(m, dict) and str(m.get("id")) == metric
                                      for m in card.get("metrics") or []):
        raise CodedHTTPException(404, f"口径卡中没有指标「{metric}」", METRIC_NOT_FOUND)

    loop = asyncio.get_running_loop()
    # 转抄上游口径卡的输入给不给值：和证据面板同一张指标依赖图（copied_inputs → recompute.masked_closure），在事件循环里
    # 认好交进去，重算的线程里不再查库
    copied = await copied_inputs(sealed, card_node, artifact, card)
    edges = [(e.get("source"), e.get("target")) for e in sealed.graph.get("edges") or [] if isinstance(e, dict)]
    downstream_specs = await _prepare_downstream_specs(sealed, cards, card_node, started, reports, report, edges)

    sources = _sources(sealed, cards, started, loop, copied=copied, card_node=card_node)
    down_sources_map = {
        spec.node_id: _sources(sealed, cards, spec.started, loop, copied=spec.copied, card_node=spec.node_id)
        for spec in downstream_specs
    }
    docs = [(r.node_id, r.doc) for r in reports
            if r.doc is not None and r.hash_ok is True and (report is None or r.node_id == report)]
    try:
        # 重算连同读工件（快照、完整值、节点产出）与下游拓扑级联传播都在线程里完成
        result, segments, cascaded_cards = await asyncio.to_thread(
            _compute_with_cascade,
            card,
            changes,
            sources,
            metric,
            docs,
            card_node,
            artifact,
            downstream_specs,
            down_sources_map,
            edges,
        )
    except recompute.WhatIfError as e:
        raise CodedHTTPException(422, str(e), BAD_INPUT) from None

    maybe = result["maybe_changed"]
    return {
        "run_id": run_id,
        "card": {"node_id": card_node, "artifact": artifact, "caliber": card.get("caliber") or "",
                 "version": card.get("caliber_version") or ""},
        "report": report,
        # 封存了、而且封存核对通过：推演依据的数据不会再变。没封存（还在运行、停在审批）或封存核对没过的照样能推演
        "sealed": sealed.trusted,
        "seal": {"sealed": sealed.sealed, "ok": sealed.seal["ok"]},
        "metrics": result["metrics"],
        "segments": segments,
        "unsupported": result["unsupported"],
        # 什么都没变，下游也不会变；顺着画布的边找，经中间节点用到卡上值的下游卡也标
        "affected_cards": recompute.downstream_cards(cards, card_node, edges=edges) if maybe else [],
        "cascaded_cards": cascaded_cards,
    }


@router.post("/{run_id}/whatif/goal-seek")
async def whatif_goal_seek(run_id: str, payload: Any = Body(None)) -> dict[str, Any]:
    """目标倒推求解器（Goal-Seek）：给定目标口径卡、目标指标、期望目标值与待反推自变量路径，使用确定性受保护割线法 + 二分法
    （Safeguarded Secant + Bisection）求解达成目标所需的自变量阈值，并返回完整的正向重算与级联验算链。
    """
    req = _parse_goal_seek_request(payload)
    sealed = await _sealed(run_id)
    reports = _reports(sealed)
    report = req["report"]
    if report is not None and not any(r.node_id == report for r in reports):
        raise CodedHTTPException(404, "本次运行中没有所选报告撰写节点的文档", REPORT_NOT_FOUND)

    cards = _sealed_cards(sealed)
    target_card_node = req["target_card"]
    target_metric = req["target_metric"]
    target_artifact, target_card, target_started = _card_of(sealed, cards, target_card_node, reports, report)
    if not any(isinstance(m, dict) and str(m.get("id")) == target_metric for m in target_card.get("metrics") or []):
        raise CodedHTTPException(404, f"目标口径卡「{target_card_node}」中没有指标「{target_metric}」", METRIC_NOT_FOUND)

    edges = [(e.get("source"), e.get("target")) for e in sealed.graph.get("edges") or [] if isinstance(e, dict)]
    var_path = req["variable_path"]
    explicit_var_card = req["variable_card"]

    # 定位自变量所在的起点口径卡：可在本卡，也可在级联到达目标卡的上游口径卡
    if explicit_var_card is not None:
        source_card_node = explicit_var_card
        source_artifact, source_card, source_started = _card_of(sealed, cards, source_card_node, reports, report)
    elif _card_mentions_path(target_card, var_path):
        source_card_node, source_artifact, source_card, source_started = (
            target_card_node,
            target_artifact,
            target_card,
            target_started,
        )
    else:
        found_up = _find_upstream_card_with_path(sealed, cards, target_card_node, target_started, var_path, reports, report, edges)
        if found_up is not None:
            source_card_node, source_artifact, source_card, source_started = found_up
        else:
            source_card_node, source_artifact, source_card, source_started = (
                target_card_node,
                target_artifact,
                target_card,
                target_started,
            )

    loop = asyncio.get_running_loop()
    source_copied = await copied_inputs(sealed, source_card_node, source_artifact, source_card)
    downstream_specs = await _prepare_downstream_specs(
        sealed, cards, source_card_node, source_started, reports, report, edges
    )
    if source_card_node != target_card_node and not any(s.node_id == target_card_node for s in downstream_specs):
        raise CodedHTTPException(
            422,
            f"自变量所在的口径卡「{source_card_node}」不在目标口径卡「{target_card_node}」的上游因果链上，无法倒推求解",
            BAD_INPUT,
        )

    source_sources = _sources(sealed, cards, source_started, loop, copied=source_copied, card_node=source_card_node)
    down_sources_map = {
        spec.node_id: _sources(sealed, cards, spec.started, loop, copied=spec.copied, card_node=spec.node_id)
        for spec in downstream_specs
    }
    docs = [(r.node_id, r.doc) for r in reports
            if r.doc is not None and r.hash_ok is True and (report is None or r.node_id == report)]

    try:
        outcome = await asyncio.to_thread(
            _solve_goal_seek_sync,
            req=req,
            source_card_node=source_card_node,
            source_artifact=source_artifact,
            source_card=source_card,
            source_sources=source_sources,
            target_card_node=target_card_node,
            target_artifact=target_artifact,
            target_metric=target_metric,
            downstream_specs=downstream_specs,
            down_sources_map=down_sources_map,
            edges=edges,
            docs=docs,
        )
    except recompute.WhatIfError as e:
        raise CodedHTTPException(422, str(e), BAD_INPUT) from None

    return {
        "run_id": run_id,
        "sealed": sealed.trusted,
        "seal": {"sealed": sealed.sealed, "ok": sealed.seal["ok"]},
        "report": report,
        **outcome,
    }


@router.get("/{run_id}/evidence/whatif/rows")
async def evidence_whatif_rows(run_id: str, artifact: str | None = None, offset: str | None = None,
                               limit: str | None = None) -> dict[str, Any]:
    """一页查询快照的行：{artifact, columns, rows, row_offset, row_index, total_rows, masked, hash_ok, sealed, note?}。

    形状和证据面板的查询步骤一致（界面用同一个函数读）。只认这次运行封存范围内交回过的快照；遮罩列（查询当时记下的
    加数据源现在设的，SQL 里改了名字的也算）写「已遮罩」；读不出来、与哈希不一致的不给行，note 照实说。只读：不追加
    事件、不落工件。
    """
    if not artifact or not artifact.strip():
        raise CodedHTTPException(422, "请求格式有误：artifact 应为查询快照的工件 ID", BAD_REQUEST)
    artifact = artifact.strip()
    start, size = _count(offset, "offset", 0), min(_count(limit, "limit", ROWS_PAGE), MAX_ROWS_PAGE)
    sealed = await _sealed(run_id)
    info = sealed.queries.get(artifact)
    if info is None:
        raise CodedHTTPException(422, OUT_OF_SCOPE, BAD_INPUT)
    try:
        snap = await asyncio.to_thread(load, artifact)
        hash_ok: bool | None = True if snap is not None else None
    except ValueError:
        snap, hash_ok = None, False
    page: dict[str, Any] = {
        "run_id": run_id, "artifact": artifact, "node_id": info.get("node_id"), "tool": info.get("tool"),
        "source": info.get("source") or (snap.get("source") if isinstance(snap, dict) else None),
        "columns": [], "rows": [], "row_offset": start, "row_index": [], "total_rows": None, "truncated": None,
        "masked": [], "hash_ok": hash_ok, "sealed": sealed.trusted,
    }
    if not isinstance(snap, dict) or not isinstance(snap.get("rows"), list):
        return {**page, "note": TAMPERED_QUERY if hash_ok is False else MISSING_QUERY}
    hidden = await _mask_of(snap, info, _Masks())
    columns = [str(c) for c in snap.get("columns") or []]
    masked = {i for i, c in enumerate(columns) if c.lower() in hidden}
    rows = snap["rows"]
    picked = range(start, min(start + size, len(rows)))
    return {**page, "columns": columns, "total_rows": len(rows), "truncated": bool(snap.get("truncated")),
            "masked": [columns[i] for i in sorted(masked)],
            "column_types": snap.get("column_types") if isinstance(snap.get("column_types"), dict) else {},
            "row_index": list(picked),
            "rows": [[MASKED if i in masked else v for i, v in enumerate(rows[r])] if isinstance(rows[r], list)
                     else rows[r] for r in picked]}


# --------------------------------------------------------------------------
# 拓扑级联因果传播（Cascading Counterfactual What-if）
# --------------------------------------------------------------------------


def _direct_card_refs(card: dict[str, Any]) -> set[str]:
    """一张口径卡里各指标输入直接引用的上游节点 ID 集合。"""
    refs: set[str] = set()
    for metric in card.get("metrics") or []:
        if not isinstance(metric, dict):
            continue
        for item in metric.get("inputs") or []:
            if not isinstance(item, dict):
                continue
            if item.get("node_id"):
                refs.add(str(item["node_id"]))
            head = recompute._REF_HEAD.match(str(item.get("path") or ""))
            if head and head.group(1) == "nodes":
                refs.add(head.group(2))
    return refs


def _topological_sort_specs(
    specs: list[_DownstreamSpec],
    edges: list[tuple[Any, Any]],
) -> list[_DownstreamSpec]:
    """结合工作流画布边与指标直接数据依赖对下游口径卡做确定性拓扑排序（同层按实际执行序号 started 升序）。"""
    if len(specs) <= 1:
        return list(specs)
    by_id = {s.node_id: s for s in specs}
    candidate_ids = set(by_id)
    adj: dict[str, set[str]] = {nid: set() for nid in candidate_ids}
    indeg: dict[str, int] = {nid: 0 for nid in candidate_ids}

    for nid, spec in by_id.items():
        # 1. 画布边可达的候选下游卡
        for r in recompute._reach(edges, nid):
            if r in candidate_ids and r != nid and r not in adj[nid]:
                adj[nid].add(r)
                indeg[r] += 1
        # 2. 指标输入直接引用的候选上游卡
        for up in _direct_card_refs(spec.card):
            if up in candidate_ids and up != nid and nid not in adj[up]:
                adj[up].add(nid)
                indeg[nid] += 1

    heap: list[tuple[int, str]] = [(by_id[nid].started, nid) for nid, d in indeg.items() if d == 0]
    heapq.heapify(heap)
    ordered: list[_DownstreamSpec] = []
    visited: set[str] = set()

    while heap:
        _, curr = heapq.heappop(heap)
        if curr in visited:
            continue
        visited.add(curr)
        ordered.append(by_id[curr])
        for nxt in sorted(adj[curr]):
            indeg[nxt] -= 1
            if indeg[nxt] == 0 and nxt not in visited:
                heapq.heappush(heap, (by_id[nxt].started, nxt))

    # 若工作流存在循环回边，剩余节点按实际执行序号保底追加
    if len(ordered) < len(specs):
        remaining = sorted((s for s in specs if s.node_id not in visited), key=lambda s: (s.started, s.node_id))
        ordered.extend(remaining)
    return ordered


async def _prepare_downstream_specs(
    sealed: _Sealed,
    cards: list[tuple[str, str, dict[str, Any]]],
    root_node: str,
    root_started: int,
    reports: list[Any],
    report: str | None,
    edges: list[tuple[Any, Any]],
) -> list[_DownstreamSpec]:
    affected = recompute.downstream_cards(cards, root_node, edges=edges)
    if not affected:
        return []
    raw_specs: list[_DownstreamSpec] = []
    for item in affected:
        nid = str(item["node_id"])
        try:
            art, down_card, down_started = _card_of(sealed, cards, nid, reports, report)
        except CodedHTTPException:
            continue
        if down_started < root_started:
            continue
        copied = await copied_inputs(sealed, nid, art, down_card)
        raw_specs.append(_DownstreamSpec(nid, art, down_card, down_started, copied))
    return _topological_sort_specs(raw_specs, edges)


def _build_virtual_card(card: dict[str, Any], metrics_results: list[dict[str, Any]]) -> dict[str, Any]:
    """在内存中构造更新后的虚拟口径卡快照（不写盘、不改原字典），供下游整卡/列表引用读取最新值。"""
    cloned = copy.deepcopy(card)
    raw_metrics = cloned.get("metrics")
    if isinstance(raw_metrics, list):
        for idx, res in enumerate(metrics_results):
            if idx < len(raw_metrics) and isinstance(raw_metrics[idx], dict):
                if res.get("status") == "ok" and res.get("changed") is True:
                    raw_metrics[idx]["value"] = res.get("new")
                    if res.get("rendered_new") is not None:
                        raw_metrics[idx]["rendered"] = res.get("rendered_new")
    return cloned


def _wrap_virtual_sources(
    base_sources: recompute.Sources,
    virtual_states: Mapping[str, _VirtualCardState],
    container_overrides: Mapping[str, Any],
) -> recompute.Sources:
    artifact_overrides: dict[str, Any] = dict(container_overrides)
    for uid, st in virtual_states.items():
        if base_sources.outputs.get(uid) == st.artifact:
            artifact_overrides[st.artifact] = st.virtual_card

    if not artifact_overrides:
        return base_sources

    base_load = base_sources.load

    def virtual_load(artifact: str) -> Any:
        key = str(artifact)
        if key in artifact_overrides:
            return artifact_overrides[key]
        return base_load(key)

    return replace(base_sources, load=virtual_load)


def _build_plans(card: dict[str, Any], store: Any, sources: recompute.Sources) -> list[Any]:
    return [
        recompute._plan(m, store, copied=sources.copied.get(i))
        for i, m in enumerate(card.get("metrics") or [])
        if isinstance(m, dict) and m.get("id") is not None
    ]


def _cascade_single_card(
    spec: _DownstreamSpec,
    base_sources: recompute.Sources,
    root_exclude: Mapping[str, frozenset[int]],
    virtual_states: Mapping[str, _VirtualCardState],
    docs: list[tuple[str, dict[str, Any]]],
    *,
    unrounded_card_metric: tuple[str, str] | None = None,
    force_cascade: bool = False,
) -> tuple[dict[str, Any] | None, _VirtualCardState | None]:
    """对单张下游口径卡执行级联输入注入与重算。"""
    work_card = spec.card
    if unrounded_card_metric is not None and unrounded_card_metric[0] == spec.node_id:
        target_mid = unrounded_card_metric[1]
        work_card = {
            **spec.card,
            "metrics": [
                ({**m, "decimals": None} if isinstance(m, dict) and str(m.get("id")) == target_mid else m)
                for m in (spec.card.get("metrics") or [])
            ],
        }
    elif unrounded_card_metric is not None:
        # 目标倒推连续求根阶段：上游中间卡也不做截断取整，避免目标函数退化为阶梯函数
        work_card = {
            **spec.card,
            "metrics": [
                ({**m, "decimals": None} if isinstance(m, dict) else m)
                for m in (spec.card.get("metrics") or [])
            ],
        }

    # 先按原数据源建一次计划，识别哪些路径可安全作为标量覆盖、哪些直接引用了排除行的查询快照
    probe_store = recompute._Store(base_sources)
    probe_plans = _build_plans(work_card, probe_store, base_sources)
    editable_paths: dict[str, recompute._Input] = {}
    direct_snapshots: set[str] = set()
    for pl in probe_plans:
        for path, inp in pl.inputs.items():
            if inp.snapshot:
                direct_snapshots.add(inp.snapshot)
            if (
                inp.shape == "scalar"
                and not inp.masked
                and not inp.unreadable
                and not inp.selector
                and (inp.value is None or recompute._number(inp.value))
            ):
                editable_paths.setdefault(path, inp)

    def lookup_upstream_card(uid: str) -> dict[str, Any] | None:
        if uid in virtual_states:
            return virtual_states[uid].original_card
        out_art = base_sources.outputs.get(uid)
        if out_art:
            loaded = base_sources.load(out_art)
            if isinstance(loaded, dict):
                return loaded
        return None

    propagated_inputs: dict[str, Any] = {}
    container_overrides: dict[str, Any] = {}
    used_upstreams: list[str] = []
    container_touched = False

    for m in work_card.get("metrics") or []:
        if not isinstance(m, dict):
            continue
        for item in m.get("inputs") or []:
            if not isinstance(item, dict) or not isinstance(item.get("path"), str):
                continue
            path = item["path"]
            ci = recompute.card_input(item, lookup_upstream_card)
            if ci is None or ci.node_id not in virtual_states:
                continue
            up_state = virtual_states[ci.node_id]
            if not up_state.maybe_changed and not force_cascade:
                continue

            if not ci.whole and len(ci.picked) == 1:
                idx = ci.picked[0]
                if 0 <= idx < len(up_state.metrics_by_index):
                    up_m = up_state.metrics_by_index[idx]
                    if (
                        up_m.get("status") in ("ok", "unchanged")
                        and (up_m.get("changed") is True or force_cascade)
                        and recompute._number(up_m.get("new"))
                        and path in editable_paths
                    ):
                        propagated_inputs[path] = up_m["new"]
                        if ci.node_id not in used_upstreams:
                            used_upstreams.append(ci.node_id)
            elif ci.whole:
                any_ok_change = any(
                    um.get("status") in ("ok", "unchanged") and (um.get("changed") is True or force_cascade)
                    for um in up_state.metrics_by_index
                )
                if any_ok_change:
                    container_touched = True
                    if ci.node_id not in used_upstreams:
                        used_upstreams.append(ci.node_id)
                    val_art = item.get("value_artifact")
                    if isinstance(val_art, str) and val_art:
                        orig_val = base_sources.load(val_art)
                        if isinstance(orig_val, list):
                            container_overrides[val_art] = copy.deepcopy(up_state.virtual_card.get("metrics") or [])
                        elif isinstance(orig_val, dict) and orig_val.get("kind") == "metric_set":
                            container_overrides[val_art] = up_state.virtual_card

    filtered_exclude = {a: r for a, r in root_exclude.items() if a in direct_snapshots}
    if not propagated_inputs and not container_touched and not filtered_exclude:
        return None, None

    eff_sources = _wrap_virtual_sources(base_sources, virtual_states, container_overrides)
    down_changes = recompute.Changes(inputs=propagated_inputs, exclude=filtered_exclude)

    if container_touched and not propagated_inputs and not filtered_exclude:
        # 整卡容器（如 vars.m1.metrics）更新：强制按虚拟容器重算引用了它的指标
        store = recompute._Store(eff_sources)
        plans = _build_plans(work_card, store, eff_sources)
        outcomes = [recompute._outcome(p, down_changes, eff_sources, force=True) for p in plans]
        metrics_res = [r for r, _ in outcomes]
        down_res = {
            "metrics": metrics_res,
            "unsupported": recompute._unsupported(plans),
            "maybe_changed": any(mc for _, mc in outcomes) or any(r.get("changed") is True for r in metrics_res),
        }
    else:
        down_res = recompute.whatif(work_card, down_changes, eff_sources, metric=None)

    down_segments = recompute.report_segments(
        docs, card_node=spec.node_id, card_artifact=spec.artifact, results=down_res["metrics"]
    )
    virt_card = _build_virtual_card(work_card, down_res["metrics"])
    st = _VirtualCardState(
        node_id=spec.node_id,
        artifact=spec.artifact,
        original_card=work_card,
        virtual_card=virt_card,
        metrics_by_index=down_res["metrics"],
        metrics_by_id={str(r.get("id")): r for r in down_res["metrics"]},
        maybe_changed=bool(down_res["maybe_changed"]),
    )
    entry = {
        "card": {
            "node_id": spec.node_id,
            "artifact": spec.artifact,
            "caliber": spec.card.get("caliber") or "",
            "version": spec.card.get("caliber_version") or "",
        },
        "upstream_cards": used_upstreams,
        "propagated_inputs": propagated_inputs,
        "metrics": down_res["metrics"],
        "segments": down_segments,
        "unsupported": down_res["unsupported"],
        "changed": any(m.get("changed") is True for m in down_res["metrics"]),
    }
    return entry, st


def _compute(card: dict[str, Any], changes: recompute.Changes, sources: recompute.Sources, metric: str | None,
             docs: list[tuple[str, dict[str, Any]]], card_node: str, artifact: str
             ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    result = recompute.whatif(card, changes, sources, metric=metric)
    segments = recompute.report_segments(docs, card_node=card_node, card_artifact=artifact, results=result["metrics"])
    return result, segments


def _compute_with_cascade(
    card: dict[str, Any],
    changes: recompute.Changes,
    sources: recompute.Sources,
    metric: str | None,
    docs: list[tuple[str, dict[str, Any]]],
    card_node: str,
    artifact: str,
    downstream_specs: list[_DownstreamSpec],
    down_sources_map: Mapping[str, recompute.Sources],
    edges: list[tuple[Any, Any]],
    *,
    unrounded_card_metric: tuple[str, str] | None = None,
    force_cascade: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    work_root_card = card
    if unrounded_card_metric is not None:
        if unrounded_card_metric[0] == card_node:
            t_mid = unrounded_card_metric[1]
            work_root_card = {
                **card,
                "metrics": [
                    ({**m, "decimals": None} if isinstance(m, dict) and str(m.get("id")) == t_mid else m)
                    for m in (card.get("metrics") or [])
                ],
            }
        else:
            work_root_card = {
                **card,
                "metrics": [({**m, "decimals": None} if isinstance(m, dict) else m) for m in (card.get("metrics") or [])],
            }

    # 若指定了单指标 metric 且仍需向下游级联，根卡全量重算一次用于完备传播，返回时仅保留请求的指标视图
    result = recompute.whatif(work_root_card, changes, sources, metric=metric)
    segments = recompute.report_segments(docs, card_node=card_node, card_artifact=artifact, results=result["metrics"])
    if (not result["maybe_changed"] and not force_cascade) or not downstream_specs:
        return result, segments, []

    full_root = recompute.whatif(work_root_card, changes, sources, metric=None) if metric is not None else result
    root_virt = _build_virtual_card(work_root_card, full_root["metrics"])
    virtual_states: dict[str, _VirtualCardState] = {
        card_node: _VirtualCardState(
            node_id=card_node,
            artifact=artifact,
            original_card=work_root_card,
            virtual_card=root_virt,
            metrics_by_index=full_root["metrics"],
            metrics_by_id={str(r.get("id")): r for r in full_root["metrics"]},
            maybe_changed=bool(full_root["maybe_changed"]),
        )
    }

    cascaded_cards: list[dict[str, Any]] = []
    for spec in downstream_specs:
        d_sources = down_sources_map.get(spec.node_id)
        if d_sources is None:
            continue
        entry, st = _cascade_single_card(
            spec,
            d_sources,
            changes.exclude,
            virtual_states,
            docs,
            unrounded_card_metric=unrounded_card_metric,
            force_cascade=force_cascade,
        )
        if entry is not None and st is not None:
            virtual_states[spec.node_id] = st
            cascaded_cards.append(entry)

    return result, segments, cascaded_cards


# --------------------------------------------------------------------------
# Goal-Seek 目标倒推求解器（Safeguarded Secant + Bisection）
# --------------------------------------------------------------------------


def _card_mentions_path(card: dict[str, Any], path: str) -> bool:
    for m in card.get("metrics") or []:
        if not isinstance(m, dict):
            continue
        for item in m.get("inputs") or []:
            if isinstance(item, dict) and item.get("path") == path:
                return True
    return False


def _find_upstream_card_with_path(
    sealed: _Sealed,
    cards: list[tuple[str, str, dict[str, Any]]],
    target_card_node: str,
    target_started: int,
    var_path: str,
    reports: list[Any],
    report: str | None,
    edges: list[tuple[Any, Any]],
) -> tuple[str, str, dict[str, Any], int] | None:
    seen_nids: list[str] = []
    for nid, _, _ in cards:
        s_nid = str(nid)
        if s_nid != target_card_node and s_nid not in seen_nids:
            seen_nids.append(s_nid)
    candidates: list[tuple[int, str, str, dict[str, Any]]] = []
    for nid in seen_nids:
        try:
            art, c_dict, st_seq = _card_of(sealed, cards, nid, reports, report)
        except CodedHTTPException:
            continue
        if st_seq > target_started or not _card_mentions_path(c_dict, var_path):
            continue
        down_ids = {d["node_id"] for d in recompute.downstream_cards(cards, nid, edges=edges)}
        if target_card_node in down_ids:
            candidates.append((st_seq, nid, art, c_dict))
    if not candidates:
        return None
    # 选距离目标卡最近的（最后执行的）上游口径卡
    candidates.sort(key=lambda t: t[0], reverse=True)
    st_seq, nid, art, c_dict = candidates[0]
    return nid, art, c_dict, st_seq


def _parse_goal_seek_request(payload: Any) -> dict[str, Any]:
    def bad(detail: str = GOAL_SEEK_BAD_REQUEST_TEXT) -> CodedHTTPException:
        return CodedHTTPException(422, detail, BAD_REQUEST)

    if not isinstance(payload, dict):
        raise bad()

    target_card = payload.get("card") if payload.get("card") is not None else payload.get("target_card")
    target_metric = (
        payload.get("target_metric") if payload.get("target_metric") is not None else payload.get("metric")
    )
    target_value = payload.get("target_value")
    variable_path = payload.get("variable_path")
    variable_card = (
        payload.get("variable_card") if payload.get("variable_card") is not None else payload.get("source_card")
    )
    report = payload.get("report")

    if not isinstance(target_card, str) or not target_card.strip():
        raise bad()
    if not isinstance(target_metric, str) or not target_metric.strip():
        raise bad()
    if not isinstance(variable_path, str) or not variable_path.strip():
        raise bad()
    if not recompute._number(target_value):
        raise bad("请求格式有误：目标值须为有限数值")
    if variable_card is not None and (not isinstance(variable_card, str) or not variable_card.strip()):
        raise bad()
    if report is not None and (not isinstance(report, str) or not report.strip()):
        raise bad()

    # 支持 lower_bound / upper_bound，也支持 bounds: [low, high] 或 bounds: {low/min, high/max}
    low_raw = payload.get("lower_bound") if payload.get("lower_bound") is not None else payload.get("min_value")
    high_raw = payload.get("upper_bound") if payload.get("upper_bound") is not None else payload.get("max_value")
    bounds_obj = payload.get("bounds")
    if bounds_obj is not None:
        if isinstance(bounds_obj, (list, tuple)) and len(bounds_obj) == 2:
            if low_raw is None:
                low_raw = bounds_obj[0]
            if high_raw is None:
                high_raw = bounds_obj[1]
        elif isinstance(bounds_obj, Mapping):
            if low_raw is None:
                low_raw = bounds_obj.get("low") if bounds_obj.get("low") is not None else bounds_obj.get("min")
            if high_raw is None:
                high_raw = bounds_obj.get("high") if bounds_obj.get("high") is not None else bounds_obj.get("max")
        else:
            raise bad("请求格式有误：搜索范围须为包含下界与上界的二元数组或对象")

    lower_bound: float | None = None
    upper_bound: float | None = None
    if low_raw is not None:
        if not recompute._number(low_raw):
            raise bad("请求格式有误：搜索下界须为有限数值")
        lower_bound = float(low_raw)
    if high_raw is not None:
        if not recompute._number(high_raw):
            raise bad("请求格式有误：搜索上界须为有限数值")
        upper_bound = float(high_raw)
    if lower_bound is not None and upper_bound is not None and lower_bound > upper_bound:
        raise bad("请求格式有误：搜索下界不能大于搜索上界")

    tol_raw = payload.get("tolerance")
    if tol_raw is None:
        tolerance = DEFAULT_TOLERANCE
    else:
        if not recompute._number(tol_raw) or float(tol_raw) <= 0:
            raise bad("请求格式有误：收敛容差须为大于 0 的有限数值")
        tolerance = min(max(float(tol_raw), 1e-12), 1.0)

    max_iter_raw = payload.get("max_iterations")
    if max_iter_raw is None:
        max_iterations = DEFAULT_MAX_ITERATIONS
    else:
        if isinstance(max_iter_raw, bool) or not isinstance(max_iter_raw, int) or not (5 <= max_iter_raw <= 200):
            raise bad("请求格式有误：最大迭代步数须为 5 到 200 之间的整数")
        max_iterations = max_iter_raw

    overrides_raw = payload.get("overrides")
    if overrides_raw is None:
        fixed_changes = recompute.Changes()
    else:
        _, _, _, fixed_changes = _request({"card": target_card, "overrides": overrides_raw})

    return {
        "target_card": target_card.strip(),
        "target_metric": target_metric.strip(),
        "target_value": float(target_value),
        "variable_path": variable_path.strip(),
        "variable_card": variable_card.strip() if isinstance(variable_card, str) else None,
        "lower_bound": lower_bound,
        "upper_bound": upper_bound,
        "tolerance": tolerance,
        "max_iterations": max_iterations,
        "fixed_changes": fixed_changes,
        "report": report.strip() if isinstance(report, str) else None,
    }


def _extract_baseline_variable(
    card: dict[str, Any],
    sources: recompute.Sources,
    var_path: str,
) -> tuple[float, bool]:
    """读取自变量的基线数值并验证其可参与推演；返回 (baseline_float, was_int)。"""
    store = recompute._Store(sources)
    plans = _build_plans(card, store, sources)
    # 借助 recompute._check 统一执行遮罩列、按值遮罩、选择器、非标量等全部安全校验
    probe_val = 0.0
    for pl in plans:
        if var_path in pl.inputs:
            raw_v = pl.inputs[var_path].value
            if recompute._number(raw_v):
                probe_val = float(raw_v)
                break
    recompute._check(recompute.Changes(inputs={var_path: probe_val}), plans, store, metric=None)

    for pl in plans:
        if var_path in pl.inputs:
            orig_v = pl.inputs[var_path].value
            was_int = isinstance(orig_v, int) and not isinstance(orig_v, bool)
            base_f = float(orig_v) if recompute._number(orig_v) else 0.0
            return base_f, was_int
    return 0.0, False


def _solve_goal_seek_sync(
    *,
    req: dict[str, Any],
    source_card_node: str,
    source_artifact: str,
    source_card: dict[str, Any],
    source_sources: recompute.Sources,
    target_card_node: str,
    target_artifact: str,
    target_metric: str,
    downstream_specs: list[_DownstreamSpec],
    down_sources_map: Mapping[str, recompute.Sources],
    edges: list[tuple[Any, Any]],
    docs: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    var_path: str = req["variable_path"]
    target_val: float = req["target_value"]
    tol: float = req["tolerance"]
    max_iter: int = req["max_iterations"]
    fixed_changes: recompute.Changes = req["fixed_changes"]
    lo_given: float | None = req["lower_bound"]
    hi_given: float | None = req["upper_bound"]

    baseline_x, _ = _extract_baseline_variable(source_card, source_sources, var_path)

    cross_card = source_card_node != target_card_node
    # 先验证目标指标在基线点是否可推演（非遮罩、非损坏）
    base_inputs = {**fixed_changes.inputs, var_path: baseline_x}
    base_res, _, base_cascaded = _compute_with_cascade(
        source_card,
        recompute.Changes(inputs=base_inputs, exclude=fixed_changes.exclude),
        source_sources,
        target_metric if not cross_card else None,
        [],
        source_card_node,
        source_artifact,
        downstream_specs,
        down_sources_map,
        edges,
        unrounded_card_metric=(target_card_node, target_metric),
        force_cascade=cross_card,
    )
    base_metric_entry = _locate_target_metric(
        source_card_node, target_card_node, target_metric, base_res, base_cascaded
    )
    if base_metric_entry is None:
        raise recompute.WhatIfError(
            f"在自变量「{var_path}」变动时未能关联重算目标口径卡「{target_card_node}」的指标「{target_metric}」"
        )
    if base_metric_entry.get("status") in ("masked", "unsupported"):
        reason = base_metric_entry.get("reason") or "目标指标受遮罩或不支持推演限制"
        raise recompute.WhatIfError(f"目标指标「{target_metric}」无法倒推求解：{reason}")

    eval_cache: dict[float, float | None] = {}

    def eval_continuous(x: float) -> float | None:
        if not math.isfinite(x):
            return None
        if x in eval_cache:
            return eval_cache[x]
        merged_in = {**fixed_changes.inputs, var_path: x}
        res_x, _, casc_x = _compute_with_cascade(
            source_card,
            recompute.Changes(inputs=merged_in, exclude=fixed_changes.exclude),
            source_sources,
            target_metric if not cross_card else None,
            [],
            source_card_node,
            source_artifact,
            downstream_specs,
            down_sources_map,
            edges,
            unrounded_card_metric=(target_card_node, target_metric),
            force_cascade=cross_card,
        )
        m_entry = _locate_target_metric(source_card_node, target_card_node, target_metric, res_x, casc_x)
        if m_entry is None:
            eval_cache[x] = None
            return None
        val = m_entry.get("new") if m_entry.get("status") in ("ok", "unchanged") else None
        if not recompute._number(val):
            eval_cache[x] = None
            return None
        f_val = float(val) - target_val
        eval_cache[x] = f_val
        return f_val

    baseline_achieved_raw = base_metric_entry.get("old")
    baseline_achieved = float(baseline_achieved_raw) if recompute._number(baseline_achieved_raw) else None

    trace: list[dict[str, Any]] = []

    def record_step(step_no: int, method_name: str, x_val: float, f_val: float) -> None:
        trace.append(
            {
                "iteration": step_no,
                "method": method_name,
                "variable_value": round(x_val, 10),
                "achieved_value": round(f_val + target_val, 10),
                "error": round(f_val, 10),
            }
        )

    # 确定初始搜索区间与符号反转括号 [a, b]
    x_start = baseline_x
    if lo_given is not None and x_start < lo_given:
        x_start = lo_given
    if hi_given is not None and x_start > hi_given:
        x_start = hi_given

    f_start = eval_continuous(x_start)
    if f_start is not None:
        record_step(0, "initial", x_start, f_start)
        if abs(f_start) <= tol:
            return _finalize_goal_seek(
                solved_x=x_start,
                converged=True,
                solver_method="initial",
                trace=trace,
                search_bounds=(lo_given if lo_given is not None else x_start, hi_given if hi_given is not None else x_start),
                baseline_x=baseline_x,
                baseline_achieved=baseline_achieved,
                eval_continuous=eval_continuous,
                req=req,
                source_card_node=source_card_node,
                source_artifact=source_artifact,
                source_card=source_card,
                source_sources=source_sources,
                target_card_node=target_card_node,
                target_artifact=target_artifact,
                target_metric=target_metric,
                downstream_specs=downstream_specs,
                down_sources_map=down_sources_map,
                edges=edges,
                docs=docs,
            )

    bracket, EffectiveBounds = _find_bracket(
        x_start=x_start,
        lo_given=lo_given,
        hi_given=hi_given,
        eval_fn=eval_continuous,
        tol=tol,
    )

    best_x = x_start
    best_abs = abs(f_start) if f_start is not None else math.inf
    for cand_x, cand_f in eval_cache.items():
        if cand_f is not None:
            if (lo_given is None or cand_x >= lo_given - 1e-12) and (hi_given is None or cand_x <= hi_given + 1e-12):
                if abs(cand_f) < best_abs:
                    best_abs = abs(cand_f)
                    best_x = cand_x

    converged = best_abs <= tol
    used_methods: set[str] = set()

    if not converged and bracket is not None:
        a, fa, b, fb = bracket
        # 受保护割线法 + 二分法（Safeguarded Secant + Bisection）混合迭代
        x_prev, f_prev = a, fa
        x_curr, f_curr = b, fb
        if abs(fa) < abs(fb):
            x_prev, f_prev, x_curr, f_curr = b, fb, a, fa

        for it in range(1, max_iter + 1):
            if abs(f_curr) <= tol:
                best_x = x_curr
                best_abs = abs(f_curr)
                converged = True
                break
            width = abs(b - a)
            if width <= 1e-12 * max(1.0, abs(x_curr)):
                best_x = x_curr
                best_abs = abs(f_curr)
                converged = best_abs <= max(tol * 10.0, 1e-5)
                break

            lo_b, hi_b = (a, b) if a <= b else (b, a)
            margin = 0.05 * (hi_b - lo_b)
            secant_ok = False
            x_next = 0.5 * (a + b)

            denom = f_curr - f_prev
            if abs(denom) > 1e-15:
                cand_sec = x_curr - f_curr * (x_curr - x_prev) / denom
                if (lo_b + margin) <= cand_sec <= (hi_b - margin):
                    x_next = cand_sec
                    secant_ok = True

            # 每逢误差缩减不足时强制穿插一步二分法，确保超线性收敛与全局括号单调收缩兼具
            if secant_ok and it > 2 and abs(f_curr) > 0.85 * abs(f_prev):
                x_next = 0.5 * (a + b)
                secant_ok = False

            step_method = "secant" if secant_ok else "bisection"
            used_methods.add(step_method)
            f_next = eval_continuous(x_next)
            if f_next is None:
                # 若试验点触发除零或定义域洞，退回二分中点微移
                x_next = 0.5 * (a + b)
                step_method = "bisection"
                used_methods.add(step_method)
                f_next = eval_continuous(x_next)
                if f_next is None:
                    break

            record_step(it, step_method, x_next, f_next)
            if abs(f_next) < best_abs:
                best_abs = abs(f_next)
                best_x = x_next

            if abs(f_next) <= tol:
                best_x = x_next
                best_abs = abs(f_next)
                converged = True
                break

            # 更新符号反转括号 [a, b]
            if (fa > 0 and f_next < 0) or (fa < 0 and f_next > 0):
                b, fb = x_next, f_next
            else:
                a, fa = x_next, f_next

            x_prev, f_prev = x_curr, f_curr
            x_curr, f_curr = x_next, f_next

    elif not converged:
        # 未找到变号括号（如偶次切点根或紧界外不可达）：在可行域内做受限阻尼割线探查
        lo_c, hi_c = EffectiveBounds
        scale = max(abs(best_x), 1.0) * 1e-3
        x0 = min(max(best_x - scale, lo_c), hi_c)
        x1 = min(max(best_x + scale, lo_c), hi_c)
        if x0 == x1 and hi_c > lo_c:
            x0, x1 = lo_c, min(lo_c + 0.1 * (hi_c - lo_c), hi_c)
        f0, f1 = eval_continuous(x0), eval_continuous(x1)
        if f0 is not None and f1 is not None:
            for it in range(1, min(max_iter, 24) + 1):
                denom = f1 - f0
                if abs(denom) <= 1e-15:
                    break
                raw_step = x1 - f1 * (x1 - x0) / denom
                cand = min(max(raw_step, lo_c), hi_c)
                if abs(cand - x1) <= 1e-12 * max(1.0, abs(x1)):
                    break
                fc = eval_continuous(cand)
                if fc is None:
                    break
                used_methods.add("secant")
                record_step(it, "secant", cand, fc)
                if abs(fc) < best_abs:
                    best_abs = abs(fc)
                    best_x = cand
                if abs(fc) <= tol:
                    converged = True
                    break
                x0, f0 = x1, f1
                x1, f1 = cand, fc

    if "secant" in used_methods and "bisection" in used_methods:
        solver_label = "secant_bisection"
    elif "secant" in used_methods:
        solver_label = "secant"
    elif "bisection" in used_methods:
        solver_label = "bisection"
    else:
        solver_label = "grid_bracket"

    return _finalize_goal_seek(
        solved_x=best_x,
        converged=converged,
        solver_method=solver_label,
        trace=trace,
        search_bounds=EffectiveBounds,
        baseline_x=baseline_x,
        baseline_achieved=baseline_achieved,
        eval_continuous=eval_continuous,
        req=req,
        source_card_node=source_card_node,
        source_artifact=source_artifact,
        source_card=source_card,
        source_sources=source_sources,
        target_card_node=target_card_node,
        target_artifact=target_artifact,
        target_metric=target_metric,
        downstream_specs=downstream_specs,
        down_sources_map=down_sources_map,
        edges=edges,
        docs=docs,
    )


def _find_bracket(
    *,
    x_start: float,
    lo_given: float | None,
    hi_given: float | None,
    eval_fn: Callable[[float], float | None],
    tol: float,
) -> tuple[tuple[float, float, float, float] | None, tuple[float, float]]:
    """确定性地寻找满足 f(a) * f(b) <= 0 的初始变号区间 [a, b]。"""
    scale = max(abs(x_start), 1.0)

    if lo_given is not None and hi_given is not None:
        grid_n = 24
        pts = [lo_given + (hi_given - lo_given) * i / grid_n for i in range(grid_n + 1)]
        if lo_given <= 0.0 <= hi_given:
            pts.append(0.0)
        if lo_given <= x_start <= hi_given:
            pts.append(x_start)
        ordered = sorted(set(pts))
        evals: list[tuple[float, float]] = []
        for x in ordered:
            fx = eval_fn(x)
            if fx is not None:
                if abs(fx) <= tol:
                    return (x, fx, x, fx), (lo_given, hi_given)
                evals.append((x, fx))
        for (x1, f1), (x2, f2) in zip(evals, evals[1:]):
            if (f1 <= 0.0 <= f2) or (f2 <= 0.0 <= f1):
                return (x1, f1, x2, f2), (lo_given, hi_given)
        return None, (lo_given, hi_given)

    # 未完全给定上下界时，从基线附近向外几何级数扩展搜索窗口（上限 10^7 倍基线尺度）
    lo_curr = lo_given if lo_given is not None else x_start - scale
    hi_curr = hi_given if hi_given is not None else x_start + scale

    probed: dict[float, float] = {}

    def probe_point(pt: float) -> float | None:
        if lo_given is not None and pt < lo_given:
            return None
        if hi_given is not None and pt > hi_given:
            return None
        if pt in probed:
            return probed[pt]
        val = eval_fn(pt)
        if val is not None:
            probed[pt] = val
        return val

    probe_point(x_start)
    if (lo_given is None or lo_given <= 0.0) and (hi_given is None or 0.0 <= hi_given):
        probe_point(0.0)
        probe_point(1e-6)

    for power in range(0, 8):
        radius = scale * (10.0 ** power)
        c_lo = lo_given if lo_given is not None else (x_start - radius)
        c_hi = hi_given if hi_given is not None else (x_start + radius)
        lo_curr = min(lo_curr, c_lo)
        hi_curr = max(hi_curr, c_hi)
        sub_pts = [c_lo + (c_hi - c_lo) * k / 8 for k in range(9)]
        if c_lo < 0.0 < c_hi:
            # 补充正半轴密集探针（单价、转化率、销量等非负物理量常见定义域）
            sub_pts.extend([scale * (0.1 ** j) for j in range(1, 5)])
        for p in sub_pts:
            fp = probe_point(p)
            if fp is not None and abs(fp) <= tol:
                return (p, fp, p, fp), (lo_curr, hi_curr)

        ordered_pairs = sorted(probed.items(), key=lambda kv: kv[0])
        for (x1, f1), (x2, f2) in zip(ordered_pairs, ordered_pairs[1:]):
            if (f1 <= 0.0 <= f2) or (f2 <= 0.0 <= f1):
                return (x1, f1, x2, f2), (lo_curr, hi_curr)

    return None, (lo_curr, hi_curr)


def _locate_target_metric(
    source_card_node: str,
    target_card_node: str,
    target_metric: str,
    root_result: dict[str, Any],
    cascaded_cards: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if source_card_node == target_card_node:
        for m in root_result.get("metrics") or []:
            if str(m.get("id")) == target_metric:
                return m
        return None
    for c_entry in cascaded_cards:
        if (c_entry.get("card") or {}).get("node_id") == target_card_node:
            for m in c_entry.get("metrics") or []:
                if str(m.get("id")) == target_metric:
                    return m
    return None


def _finalize_goal_seek(
    *,
    solved_x: float,
    converged: bool,
    solver_method: str,
    trace: list[dict[str, Any]],
    search_bounds: tuple[float, float],
    baseline_x: float,
    baseline_achieved: float | None,
    eval_continuous: Callable[[float], float | None],
    req: dict[str, Any],
    source_card_node: str,
    source_artifact: str,
    source_card: dict[str, Any],
    source_sources: recompute.Sources,
    target_card_node: str,
    target_artifact: str,
    target_metric: str,
    downstream_specs: list[_DownstreamSpec],
    down_sources_map: Mapping[str, recompute.Sources],
    edges: list[tuple[Any, Any]],
    docs: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    tol: float = req["tolerance"]
    target_val: float = req["target_value"]
    var_path: str = req["variable_path"]
    fixed_changes: recompute.Changes = req["fixed_changes"]

    # 对浮点尾差做干净对齐（如 199.9999999997 → 200.0），对齐后若仍满足收敛精度则采用整洁值
    snapped = round(solved_x, 8)
    if abs(solved_x - snapped) <= 1e-7:
        f_snap = eval_continuous(snapped)
        if f_snap is not None and abs(f_snap) <= tol:
            solved_x = snapped

    continuous_err = eval_continuous(solved_x)
    continuous_achieved = (continuous_err + target_val) if continuous_err is not None else None

    # 执行完整原口径（保留 decimals 四舍五入规则与报告片段渲染）正向验算链
    verify_inputs = {**fixed_changes.inputs, var_path: solved_x}
    verify_changes = recompute.Changes(inputs=verify_inputs, exclude=fixed_changes.exclude)
    root_verify, root_segments, cascaded_verify = _compute_with_cascade(
        source_card,
        verify_changes,
        source_sources,
        target_metric if source_card_node == target_card_node else None,
        docs,
        source_card_node,
        source_artifact,
        downstream_specs,
        down_sources_map,
        edges,
        unrounded_card_metric=None,
        force_cascade=(source_card_node != target_card_node),
    )
    verified_metric = _locate_target_metric(
        source_card_node, target_card_node, target_metric, root_verify, cascaded_verify
    )
    verified_new = verified_metric.get("new") if verified_metric else None
    verified_error = (float(verified_new) - target_val) if recompute._number(verified_new) else continuous_err

    status_code = "converged" if converged else "infeasible"
    return {
        "status": status_code,
        "converged": converged,
        "method": solver_method,
        "card": {
            "node_id": target_card_node,
            "artifact": target_artifact,
        },
        "variable_card": {
            "node_id": source_card_node,
            "artifact": source_artifact,
            "caliber": source_card.get("caliber") or "",
            "version": source_card.get("caliber_version") or "",
        },
        "target_metric": target_metric,
        "target_value": target_val,
        "variable_path": var_path,
        "baseline_variable_value": baseline_x,
        "solved_value": solved_x,
        "variable_delta": solved_x - baseline_x,
        "baseline_metric_value": baseline_achieved,
        "achieved_value": verified_new if recompute._number(verified_new) else continuous_achieved,
        "continuous_achieved_value": continuous_achieved,
        "residual_error": continuous_err,
        "rounded_residual_error": verified_error,
        "tolerance": tol,
        "iterations": len(trace),
        "search_bounds": {"low": search_bounds[0], "high": search_bounds[1]},
        "trace": trace,
        "verification": {
            "source_card": {
                "node_id": source_card_node,
                "artifact": source_artifact,
                "metrics": root_verify["metrics"],
                "segments": root_segments,
                "unsupported": root_verify["unsupported"],
            },
            "cascaded_cards": cascaded_verify,
            "target_metric_result": verified_metric,
        },
    }


# --------------------------------------------------------------------------
# 共用辅助函数
# --------------------------------------------------------------------------


def _count(raw: str | None, name: str, default: int) -> int:
    """查询参数里的非负整数；没给用默认值。写错了 422，说清是哪一个。"""
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        raise CodedHTTPException(422, f"请求格式有误：{name} 应为不小于 0 的整数", BAD_REQUEST)
    return value


def _request(payload: Any) -> tuple[str | None, str, str | None, recompute.Changes]:
    """(report, card, metric, 改动)。形状不对一律 422 whatif_bad_request；值对不对（路径在不在、行号越没越界）由重算时核对。"""
    def bad() -> CodedHTTPException:
        return CodedHTTPException(422, BAD_REQUEST_TEXT, BAD_REQUEST)

    if not isinstance(payload, dict):
        raise bad()
    card, report, metric = payload.get("card"), payload.get("report"), payload.get("metric")
    if not isinstance(card, str) or not card.strip():
        raise bad()
    if any(v is not None and (not isinstance(v, str) or not v.strip()) for v in (report, metric)):
        raise bad()
    overrides = payload.get("overrides")
    overrides = {} if overrides is None else overrides
    if not isinstance(overrides, dict):
        raise bad()
    inputs = {} if overrides.get("inputs") is None else overrides["inputs"]
    exclude = {} if overrides.get("exclude_rows") is None else overrides["exclude_rows"]
    if not isinstance(inputs, dict) or not isinstance(exclude, dict) \
            or len(inputs) > MAX_INPUTS or len(exclude) > MAX_SNAPSHOTS:
        raise bad()
    rows: dict[str, frozenset[int]] = {}
    for artifact, picked in exclude.items():
        if not isinstance(picked, list) or len(picked) > MAX_ROWS \
                or not all(isinstance(r, int) and not isinstance(r, bool) for r in picked):
            raise bad()
        if picked:
            rows[str(artifact)] = frozenset(picked)
    return (report.strip() if report else None, card.strip(), metric.strip() if metric else None,
            recompute.Changes(inputs={str(k): v for k, v in inputs.items()}, exclude=rows))


def _card_of(sealed: _Sealed, cards: list[tuple[str, str, dict[str, Any]]], node_id: str, reports: list[Any],
             report: str | None) -> tuple[str, dict[str, Any], int]:
    """要推演的那份指标集：(工件 id, 内容, 那次执行的 node.started 序号)。

    哪些 node.finished 算这张卡的执行，和 _sealed_cards 一样认：台账里的 metric_set 条目；一期以前没有台账的，画布上确实
    是口径卡的节点，产出本身就是指标集。同一张卡在循环里算过几次时，选报告引用的那一份（指定了 report 看那份报告，
    没指定看任意一份），都没引用就取最后一次。内容只认 _sealed_cards 取回、复验过哈希的：执行记录里有、内容却对不上
    哈希的说清是被改过，不说「没有这张卡」。
    """
    calibers = set(sealed.nodes_of("metrics"))
    runs: list[tuple[int, str]] = []
    for seq, etype, nid, data in sealed.events:
        if etype != "node.finished" or nid != node_id or not isinstance(data, dict):
            continue
        arts = [str(e["artifact"]) for e in data.get("evidence") or []
                if isinstance(e, dict) and e.get("kind") == "metric_set" and e.get("artifact")]
        if not arts and nid in calibers and data.get("artifact"):
            arts = [str(data["artifact"])]
        runs.extend((seq, art) for art in arts)
    if not runs:
        raise CodedHTTPException(404, "这次运行中没有这张口径卡的结果：节点不存在、不是口径卡、尚未执行或执行失败",
                                 CARD_NOT_FOUND)
    cited = {e.get("artifact") for r in reports if r.doc is not None and (report is None or r.node_id == report)
             for e in (r.doc.get("catalog") or {}).values()
             if isinstance(e, dict) and e.get("kind") == "metric" and e.get("node_id") == node_id}
    seq, artifact = next(((s, a) for s, a in reversed(runs) if a in cited), runs[-1])
    good = {art: card for nid, art, card in cards if nid == node_id}
    if artifact not in good:
        raise CodedHTTPException(409, "口径卡的指标集与哈希不一致或无法读取，疑似被修改，不能推演", CARD_TAMPERED)
    started = max((s for s, etype, nid, _ in sealed.events if etype == "node.started" and nid == node_id and s < seq),
                  default=seq)
    return artifact, good[artifact], started


def _sources(sealed: _Sealed, cards: list[tuple[str, str, dict[str, Any]]], started: int,
             loop: asyncio.AbstractEventLoop, *, copied: Mapping[int, Mapping[str, Any]] | None = None,
             card_node: str = "") -> recompute.Sources:
    """重算要用的东西（recompute.Sources）：封存范围内的工件、口径卡那次执行之前的节点产出和执行完的时刻、快照交回的
    时刻、用到哪份才算哪份的遮罩、转抄上游口径卡的输入给不给值（copied）。拿到的 Sources 要在工作线程里用（_Hidden
    在线程里等事件循环查库）。

    节点产出、执行完的时刻按口径卡所在那一层的 id 交进去（engine/lineage.in_scope）：子工作流里的卡（card_node「子工作流
    节点 id/卡」）的取值链写的是子图里的 id，只看同一张子图里的节点，父图里同名的不算。"""
    from app.engine.lineage import in_scope

    loader = _loader(sealed, cards)
    hidden = _Hidden(sealed, loader, loop)
    return recompute.Sources(load=loader, queries=tuple(sealed.queries),
                             outputs=in_scope(_outputs_before(sealed, started), card_node),
                             masked=hidden, returned=_returned(sealed),
                             finished=in_scope(_finished_before(sealed, started), card_node),
                             secrets=hidden.secrets, copied=dict(copied or {}))


def _outputs_before(sealed: _Sealed, started: int) -> dict[str, str]:
    """口径卡那次执行开始之前，每个节点最后一次的产出工件：口径卡当时读到的 nodes.* 就是它们。"""
    out: dict[str, str] = {}
    for seq, etype, node_id, data in sealed.events:
        if seq >= started:
            break
        if etype == "node.finished" and node_id and isinstance(data, dict) and data.get("artifact"):
            out[node_id] = str(data["artifact"])
    return out


def _finished_before(sealed: _Sealed, started: int) -> dict[str, int]:
    """口径卡那次执行开始之前，每个节点最后一次执行完的事件序号：口径卡读到的 vars.*、nodes.* 是那一刻写下的。"""
    out: dict[str, int] = {}
    for seq, etype, node_id, _ in sealed.events:
        if seq >= started:
            break
        if etype == "node.finished" and node_id:
            out[node_id] = seq
    return out


def _returned(sealed: _Sealed) -> dict[str, int]:
    """封存范围内每份查询快照第一次交回的事件序号：tool.end 的 query_artifact，或者 node.finished 台账里的 query
    条目（合并查询只有后者）。排除这份快照里的行，只可能影响在这之后才算出来的值。"""
    out: dict[str, int] = {}
    for seq, etype, _, data in sealed.events:
        if not isinstance(data, dict):
            continue
        if etype == "tool.end" and data.get("query_artifact"):
            out.setdefault(str(data["query_artifact"]), seq)
        elif etype == "node.finished":
            for entry in data.get("evidence") or []:
                if isinstance(entry, dict) and entry.get("kind") == "query" and entry.get("artifact"):
                    out.setdefault(str(entry["artifact"]), seq)
    return out


def _loader(sealed: _Sealed, cards: list[tuple[str, str, dict[str, Any]]]) -> Any:
    """只认这次运行封存范围内的工件：证据接口的白名单（查询、表结构、检索快照和台账记过的），加上封存的节点产出工件，
    以及封存的指标集里写着的完整值（value_artifact——写在内容寻址、又在封存范围内的指标集里，属于封存链的延伸）。

    未封存、封存核对没过的运行也能推演（结果里 sealed 为假）：白名单按同一套规则算，只是不要求封存完好。
    取回时照旧复验哈希，对不上抛 ValueError（artifact_store.load 的约定），由重算照实说。
    """
    base = _sealed_loader(replace(sealed, seal={**sealed.seal, "sealed": True, "ok": True}))
    extra = {str(data["artifact"]) for _, etype, _, data in sealed.events
             if etype == "node.finished" and isinstance(data, dict) and data.get("artifact")}
    extra |= {str(item["value_artifact"]) for _, _, card in cards
              for metric in card.get("metrics") or [] if isinstance(metric, dict)
              for item in metric.get("inputs") or [] if isinstance(item, dict) and item.get("value_artifact")}
    memo: dict[str, Any] = {}

    def loader(artifact: str) -> Any:
        key = str(artifact)
        if key not in memo:
            memo[key] = load(key) if key in extra else base(key)
        return memo[key]
    return loader


class _Hidden(Mapping[str, frozenset[str]]):
    """封存范围内的查询快照 → 要遮的列（小写），推演用到哪份才算哪份。"""

    def __init__(self, sealed: _Sealed, loader: Any, loop: asyncio.AbstractEventLoop) -> None:
        self._sealed, self._loader, self._loop = sealed, loader, loop
        self._masks = _Masks()
        self._memo: dict[str, _MaskSets] = {}
        self._secrets: Any = None
        self._collected = False

    def __getitem__(self, artifact: str) -> frozenset[str]:
        return frozenset(self._sets(artifact)[1].hidden)

    def _sets(self, artifact: str) -> tuple[Any, _MaskSets]:
        """(读出来的快照，读不出来为 None；它的遮罩)。"""
        key = str(artifact)
        if key not in self._sealed.queries:
            raise KeyError(key)
        try:
            snap = self._loader(key)
        except ValueError:
            snap = None
        snap = snap if isinstance(snap, dict) else None
        if key not in self._memo:
            found = _mask_sets_of(snap, self._sealed.queries[key], self._masks, key)
            self._memo[key] = self._wait(found)
        return snap, self._memo[key]

    def secrets(self) -> Any:
        if not self._collected:
            self._collected = True
            parts = []
            for artifact, _source, key in self._wait(self._masks.value_keys(self._sealed.queries)):
                known, got = _MEMO.values(key)
                if not known:
                    snap, sets = self._sets(artifact)
                    if snap is None or snap.get("source") == MERGE_SOURCE:
                        continue
                    got = _MEMO.keep_values(key, _snapshot_secrets(snap, sets))
                parts.append((key, got))
            self._secrets = _MEMO.pooled(parts)
        return self._secrets

    def _wait(self, coro: Any) -> Any:
        """在工作线程里等事件循环执行完 coro（查库）。在事件循环里同步等会卡死，直接报错。"""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            coro.close()
            raise RuntimeError("遮罩只能在工作线程里取：在事件循环里同步等它查库会卡死")
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()

    def __iter__(self) -> Iterator[str]:
        return iter(self._sealed.queries)

    def __len__(self) -> int:
        return len(self._sealed.queries)


async def _mask_sets_of(snap: dict[str, Any] | None, info: dict[str, Any], masks: _Masks,
                        artifact: str | None = None) -> _MaskSets:
    return await masks.sets(artifact, info.get("source"), snap)


async def _mask_of(snap: dict[str, Any] | None, info: dict[str, Any], masks: _Masks) -> set[str]:
    """一份查询快照要遮的列（小写，_mask_sets_of 的 hidden）。运行对比（api/compare.py）按这个名字调用。"""
    return (await _mask_sets_of(snap, info, masks)).hidden
