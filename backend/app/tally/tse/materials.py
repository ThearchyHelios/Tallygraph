"""Negotiate structural requirements before reading and discharge them on actual endpoints."""
from ..contracts import Refusal, digest, require
from ..tsm.binding import Workflow
from ..tsm.evaluation import comparable_windows
from ..tsm.capabilities import restriction
from . import rollup
from .request import scope


def coordinate(bound):
    q = bound.request
    if getattr(bound, "confirmed_scope", None) is not None:
        q = q.model_copy(update={"logic": bound.confirmed_scope})
    return digest([q.release_id, scope(q), bound.windows, bound.approval, q.wire()["as_of"]])


def supported(need):
    shape = set(need["proofs"])
    known = {"value", "cells", "states", "partition", "merge", "comparison", "actual", "joint"}
    require(shape and shape <= known, "unknown_proof", "当前执行器无法证明所需材料。")
    require("target" in need["sides"] and ("comparison" not in shape or "reference" in need["sides"]),
            "missing_side", "材料缺少必需观测端点。")
    require("states" not in shape or need["states"], "missing_state", "未指定所需基础状态。")
    require(not (shape & {"partition", "merge", "joint"}) or "cells" in shape,
            "missing_grain", "分区核验要求明确分组粒度。")


def offer(bound, path, need, disabled, error):
    model = bound.definition.model
    shape = set(need["proofs"])
    problem = error or restriction(model, need["operation"], disabled) or need["issue"]
    candidates = []
    if not problem:
        try:
            supported(need)
            require(need["scope"] == coordinate(bound), "different_scope", "材料范围与绑定问题不同。")
            require(set(need["sides"]) <= (bound.windows.keys() | ({"reference"} if bound.approval else set())),
                    "missing_side", "缺少本次分析需要的端点。")
            if "comparison" in shape and not bound.approval:
                require(comparable_windows(model.policy.unequal_months, bound.windows["target"],
                                           bound.windows["reference"]),
                        "window", "不等长业务窗须获准按完整自然月或日均值比较。")
            require("actual" not in shape or not bound.approval, "scalar_only", "批准参照没有可证明的实际构成。")
            require(not isinstance(path, Workflow) or not (need["states"] or "cells" in shape),
                    "scalar_only", "固定工作流仅能证明精确总值。")
            for key in need["states"]:
                spec = model.measures.get(key)
                require(spec and spec.fact in path.facts, "missing_state", "缺少所需的基础状态。")
                require("merge" not in shape or spec.state != "latest", "merge", "时点状态不能跨成员合并。")
            if "cells" in shape:
                groups = need["groups"]
                require(not groups or groups == bound.request.groups, "axis", "不能替换已指定的维度。")
                def legal(role):
                    return (role in model.dimensions and all(role in f.roles for f in path.facts.values())
                            and ("partition" not in shape or model.dimensions[role].membership == "exclusive"))
                candidates = [k for k in need["alternatives"] if legal(k)]
                require((groups and all(map(legal, groups))) or (candidates and not bound.request.groups),
                        "missing_role", "缺少共同适用的分组角色或互斥依据。")
                require("joint" not in shape or len(groups) >= 2, "joint", "联合分析需要多个维度。")
        except Refusal as exc:
            problem = exc.message
    return {"need": digest(need), "issue": problem, "alternatives": candidates if not problem else []}


def negotiate(bound, path, needs, disabled, error):
    offers = {}
    for need in needs:
        gap = next((offers[k]["issue"] for k in need["depends"] if offers[k]["issue"]), "")
        offers[need["operation"]] = offer(bound, path, need, disabled, error or gap)
    viable = [n for n in needs if not offers[n["operation"]]["issue"]]
    groups = next((n["groups"] for n in viable if n["groups"]), [])
    axes = next((offers[n["operation"]]["alternatives"] for n in viable if n["rank"]), [])
    return offers, groups, axes


def discharge(model, needs, target, reference, reference_issue, offers=None):
    proofs, receipts = {}, {}
    for need in needs:
        op, shape = need["operation"], need["proofs"]
        offer = offers[op] if offers else None
        evidence = {}
        try:
            if offer:
                require(offer["need"] == digest(need), "contract_drift", "材料需求与预览不符。")
                require(not offer["issue"], "path_materials", offer["issue"])
            require(not need["issue"], "method", need["issue"])
            supported(need)
            for side in need["sides"]:
                point = target if side == "target" else reference
                if side == "reference" and reference_issue:
                    raise Refusal(reference_issue["code"], reference_issue["message"])
                require(point and point["scope"] == target["scope"] and point["release"] == target["release"],
                        "missing_side", "没有同范围的所需观测。")
                require(point["kind"] == "actual" or "actual" not in shape,
                        "scalar_only", "参照只有总值，不能推导构成。")
                require(point["parent"].get("value") is not None, "no_value", "缺少精确原值。")
                if "cells" in shape:
                    roles = point["groups"]
                    possible = offer["alternatives"] if offer else need["alternatives"]
                    problem = point.get("partition_issue", {})
                    require(point["cells"] and roles == target["groups"] and (roles == need["groups"] if
                            need["groups"] else len(roles) == 1 and roles[0] in possible),
                            problem.get("code", "no_cells"), problem.get("message", "未证明所需粒度的分组。"))
                    require("joint" not in shape or len(roles) > 1, "joint", "实收观测没有所需联合粒度。")
                if "partition" in shape:
                    parts = point.get("partition", {})
                    require(set(parts) == set(model.facts) and all(x["complete"] and x["exclusive"]
                            and x["members"] == point["parent"]["proofs"][key]["members"]
                            for key, x in parts.items()), "no_partition", "缺少互斥且完备的计入键分区。")
                for cell in [point["parent"], *(point["cells"] if "cells" in shape else [])]:
                    for key in need["states"]:
                        state = cell.get("states", {}).get(key)
                        require(state and key in model.measures and state["operation"] == model.measures[key].state,
                                "no_state", "端点未提供要求的基础状态。")
                if point["kind"] == "actual" and "comparison" in shape:
                    require(point["coverage"] and all(x["complete"] for x in point["coverage"].values()),
                            "incomplete", "该端点的期间覆盖未获证明。")
                if "merge" in shape:
                    proofs[point["id"]] = rollup.prove(model, point)
                evidence[side] = {"observation": point["id"], "parent": digest(point["parent"]),
                                  "groups": point.get("groups") if "cells" in shape else [],
                                  "coverage": digest(point.get("coverage") or point.get("approval")),
                                  "partition": digest(point.get("partition")) if "partition" in shape else None}
            issue = None
        except Refusal as exc:
            issue = exc.wire()
        receipts[op] = {"need": digest(need), "observed": evidence, "issue": issue}
    return receipts, proofs
