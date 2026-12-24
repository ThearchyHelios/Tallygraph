"""C10. Every coordinate is supplied by a governed evaluation, never user input."""
from __future__ import annotations

from ..contracts import Json, exact, number, require
from ..tsm.evaluation import delta_scale, delta_unit
from ..tsm.model import ModelRevision


def allocate(model: ModelRevision, cells: Json, mode: str) -> Json:
    require(model.policy.compare != "relative", "version_quantity", "跨版分配需要绝对量或百分点。")
    scale = delta_scale(model)
    v = {k: number(row["value"]) * scale for k, row in cells.items()}
    result = {"mode": mode, "unit": delta_unit(model), "cells": cells}
    if mode == "restate":
        change = v["11"] - v["10"]
        return {**result, "method": "version.restate/1", "restated": exact(change)}
    delta = v["11"] - v["00"]
    if mode == "ordered":
        inputs, rules = v["01"] - v["00"], v["11"] - v["01"]
        method = "version.ordered/1"
    else:
        require(mode == "symmetric", "version_method", "未登记的跨版分配方法。")
        inputs = ((v["01"] - v["00"]) + (v["11"] - v["10"])) / 2
        rules = ((v["10"] - v["00"]) + (v["11"] - v["01"])) / 2
        method = "version.symmetric/1"
    require(inputs + rules == delta, "version_residual", "跨版分配未能还原原报差额。")
    return {**result, "method": method, "delta": exact(delta), "inputs": exact(inputs), "rules": exact(rules)}
