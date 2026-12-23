"""Typed observation measures. Raw observations are aggregated only at the requested scope."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import Any, Literal, get_args

MetricKind = Literal["ratio", "sum", "count", "distinct_count", "average", "weighted_average", "last", "growth"]
MetricGrain = Literal["day", "week", "month"]

KIND_LABELS = {
    "sum": "合计", "count": "记录数", "distinct_count": "去重计数", "average": "平均值",
    "weighted_average": "加权平均", "last": "期末快照", "growth": "增长率",
}


@dataclass(frozen=True)
class Measure:
    kind: str
    column: str
    auxiliary: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in get_args(MetricKind) or self.kind == "ratio":
            raise ValueError("请选择支持的度量类型")
        for column in (self.column, self.auxiliary):
            if column is not None and (not isinstance(column, str) or not re.fullmatch(r"[a-zA-Z_][a-zA-Z_0-9]*", column)):
                raise ValueError("请选择有效的度量字段")
        if not self.column:
            raise ValueError("请选择数值或计数字段")
        if self.kind in ("weighted_average", "growth"):
            if not self.auxiliary or self.auxiliary == self.column:
                raise ValueError("请选择独立的权重或对照值字段")
        elif self.auxiliary:
            raise ValueError("当前度量不需要权重或对照值字段")

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Measure":
        if not isinstance(data, Mapping) or set(data) - {"kind", "column", "auxiliary"}:
            raise ValueError("度量规则含有未支持的字段")
        return cls(str(data.get("kind") or ""), data.get("column") or "", data.get("auxiliary"))

    @property
    def summary(self) -> str:
        if self.kind == "growth":
            return "本期合计与对照期合计之差，除以对照期合计。对照总量须大于零。"
        if self.kind == "last":
            return "每个对象在统计期内取最后一次快照，再汇总各对象。同一对象同日只能有一条记录。"
        if self.kind == "weighted_average":
            return "将每条数值与权重的乘积相加，再除以权重合计。权重不能为负且合计须大于零。"
        if self.kind == "distinct_count":
            return "在当前统计期和范围内，对非空标识去重后计数。汇总时重新去重。"
        if self.kind == "count":
            return "统计当前范围内所选字段有值的记录数。"
        if self.kind == "average":
            return "按当前范围内全部有效记录计算算术平均值。"
        return "汇总当前范围内全部明细的数值。"
