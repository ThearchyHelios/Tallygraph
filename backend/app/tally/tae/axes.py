"""Compare eligible disjoint partitions of one fixed observation pair."""
from __future__ import annotations

from ..contracts import Refusal, exact, number, require
from ..tse import qualified
from .contributions import contributions


def select_axis(d, materials, endpoints, candidates):
    ranking, rejected, best = [], [], None
    for key in candidates:
        dim = d.model.dimensions[key]
        try:
            require(set(materials) == {"target", "reference"}, "no_pair", "缺少一侧完整的实际观测。")
            points = {}
            for side, data in materials.items():
                proof = endpoints[side]["coverage"]["base"]["obligation"]
                rows = data["facts"]["base"]
                point = qualified.reduce(d, data["clock"], rows, proof, [key])
                if problem := point.get("partition_issue"):
                    raise Refusal(problem["code"], problem["message"])
                points[side] = point
            table = contributions(d.model, points["reference"], points["target"], ratio=bool(d.model.ratio))
            values = [abs(number(r["net"])) for r in table["rows"]]
            require(len(values) > 1 and sum(values), "no_contrast", "无可区分的成员贡献。")
            # Share of absolute movement concentrated in the leading member. No causal interpretation.
            score = max(values) / sum(values)
            ranking.append({"axis": key, "label": dim.label, "members": len(values),
                            "concentration": exact(score), "method": table["method"]})
            if not best or score > best[0]:
                best = (score, key, points)
        except Refusal as exc:
            rejected.append({"axis": key, "label": dim.label, "reason": exc.message})
    return {"selected": best[1] if best else None, "candidates": ranking, "rejected": rejected,
            "criterion": "两期均可还原，按最大成员占绝对贡献总量的比例排序，仅用作调查线索。"}, best[2] if best else {}
