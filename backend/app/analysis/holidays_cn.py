"""中国法定节假日、调休补班与核心电商大促日历（2024–2027）。

为确定性区间预测（forecast）与月度/季度目标达成流速（pacing）算子提供无外部依赖的日历分类与权重计算：
- `day_kind(d)`：判定工作日、普通周末、法定节假日或调休补班日；
- `promo_tag(d)`：识别核心电商大促节点（618、双11）；
- `month_pacing_progress(as_of, weekend_weight=...)`：结合当月法定节假日与调休补班日，计算截至某日的加权时间进度。
"""
from __future__ import annotations

import calendar
import math
from datetime import date, datetime, timedelta
from fractions import Fraction
from typing import Any, Literal

from app.analysis.numbers import to_fraction

DayKind = Literal["workday", "weekend", "holiday", "makeup_workday"]


def _span(start_iso: str, end_iso: str, name: str) -> dict[date, str]:
    start = date.fromisoformat(start_iso)
    end = date.fromisoformat(end_iso)
    days = (end - start).days
    return {start + timedelta(days=i): name for i in range(days + 1)}


def _build_holidays() -> dict[date, str]:
    table: dict[date, str] = {}
    spans = (
        # 2024
        ("2024-01-01", "2024-01-01", "元旦"),
        ("2024-02-10", "2024-02-17", "春节"),
        ("2024-04-04", "2024-04-06", "清明节"),
        ("2024-05-01", "2024-05-05", "劳动节"),
        ("2024-06-08", "2024-06-10", "端午节"),
        ("2024-09-15", "2024-09-17", "中秋节"),
        ("2024-10-01", "2024-10-07", "国庆节"),
        # 2025
        ("2025-01-01", "2025-01-01", "元旦"),
        ("2025-01-28", "2025-02-04", "春节"),
        ("2025-04-04", "2025-04-06", "清明节"),
        ("2025-05-01", "2025-05-05", "劳动节"),
        ("2025-05-31", "2025-06-02", "端午节"),
        ("2025-10-01", "2025-10-08", "国庆中秋"),
        # 2026
        ("2026-01-01", "2026-01-03", "元旦"),
        ("2026-02-15", "2026-02-23", "春节"),
        ("2026-04-04", "2026-04-06", "清明节"),
        ("2026-05-01", "2026-05-05", "劳动节"),
        ("2026-06-19", "2026-06-21", "端午节"),
        ("2026-09-25", "2026-09-27", "中秋节"),
        ("2026-10-01", "2026-10-07", "国庆节"),
        # 2027
        ("2027-01-01", "2027-01-03", "元旦"),
        ("2027-02-05", "2027-02-12", "春节"),
        ("2027-04-03", "2027-04-05", "清明节"),
        ("2027-05-01", "2027-05-05", "劳动节"),
        ("2027-06-09", "2027-06-11", "端午节"),
        ("2027-09-15", "2027-09-17", "中秋节"),
        ("2027-10-01", "2027-10-07", "国庆节"),
    )
    for s, e, name in spans:
        table.update(_span(s, e, name))
    return table


HOLIDAYS_CN: dict[date, str] = _build_holidays()

MAKEUP_WORKDAYS_CN: frozenset[date] = frozenset(
    date.fromisoformat(s)
    for s in (
        # 2024
        "2024-02-04",
        "2024-02-18",
        "2024-04-07",
        "2024-04-28",
        "2024-05-11",
        "2024-09-14",
        "2024-09-29",
        "2024-10-12",
        # 2025
        "2025-01-26",
        "2025-02-08",
        "2025-04-27",
        "2025-09-28",
        "2025-10-11",
        # 2026
        "2026-01-04",
        "2026-02-14",
        "2026-02-28",
        "2026-05-09",
        "2026-09-20",
        "2026-10-10",
        # 2027
        "2027-01-31",
        "2027-02-13",
        "2027-05-08",
        "2027-06-06",
        "2027-09-12",
        "2027-09-26",
        "2027-10-09",
    )
)

_BUILT_YEARS = frozenset({2024, 2025, 2026, 2027})


def _coerce_date(d: date | datetime) -> date:
    if isinstance(d, datetime):
        return d.date()
    if isinstance(d, date):
        return d
    raise TypeError(f"需要 date 对象，实际收到：{type(d).__name__}")


def holiday_name(d: date) -> str | None:
    """返回指定日期所属的法定节假日名称；非法定节假日返回 None。"""
    day = _coerce_date(d)
    if day in HOLIDAYS_CN:
        return HOLIDAYS_CN[day]
    if day.year not in _BUILT_YEARS:
        md = (day.month, day.day)
        if md == (1, 1):
            return "元旦"
        if md in ((5, 1), (5, 2)):
            return "劳动节"
        if md in ((10, 1), (10, 2), (10, 3)):
            return "国庆节"
    return None


def day_kind(d: date) -> DayKind:
    """判定指定日期在中国日历中的类型：workday / weekend / holiday / makeup_workday。"""
    day = _coerce_date(d)
    if holiday_name(day) is not None:
        return "holiday"
    if day in MAKEUP_WORKDAYS_CN:
        return "makeup_workday"
    if day.weekday() >= 5:
        return "weekend"
    return "workday"


def promo_tag(d: date) -> str | None:
    """识别核心电商大促节点（618、双11）；常规日期返回 None。"""
    day = _coerce_date(d)
    md = (day.month, day.day)
    # 618 大促核心节点：开门红（5.31–6.3）与高潮爆发期（6.15–6.18）
    if md == (5, 31) or (6, 1) <= md <= (6, 3) or (6, 15) <= md <= (6, 18):
        return "618"
    # 双11 大促核心节点：开门红（10.31–11.3）与高潮爆发期（11.9–11.11）
    if md == (10, 31) or (11, 1) <= md <= (11, 3) or (11, 9) <= md <= (11, 11):
        return "双11"
    return None


def calendar_tags_in_span(start: date, end: date) -> list[str]:
    """汇总日期闭区间 [start, end] 内涉及的法定节假日、调休补班及电商大促标签（去重保序）。"""
    s = _coerce_date(start)
    e = _coerce_date(end)
    if e < s:
        return []
    tags: list[str] = []
    has_makeup = False
    cur = s
    while cur <= e:
        h_name = holiday_name(cur)
        if h_name and h_name not in tags:
            tags.append(h_name)
        if cur in MAKEUP_WORKDAYS_CN:
            has_makeup = True
        p_tag = promo_tag(cur)
        if p_tag:
            label = f"{p_tag}大促"
            if label not in tags:
                tags.append(label)
        cur += timedelta(days=1)
    if has_makeup and "调休补班" not in tags:
        tags.append("调休补班")
    return tags


class PacingProgress(float):
    """兼容 float 的加权时间进度值，同时携带精确有理数与日历计数明细。"""

    fraction: Fraction
    elapsed_days: int
    total_days: int
    remaining_days: int
    elapsed_weight: Fraction
    total_weight: Fraction
    workdays_elapsed: int
    workdays_total: int
    rest_days_elapsed: int
    rest_days_total: int
    holidays_elapsed: int
    holidays_total: int
    makeup_workdays_elapsed: int
    makeup_workdays_total: int

    def __new__(cls, value: float, **meta: Any) -> PacingProgress:
        obj = super().__new__(cls, value)
        for k, v in meta.items():
            setattr(obj, k, v)
        return obj

    def __repr__(self) -> str:
        return float.__repr__(self)

    @property
    def progress(self) -> float:
        return float(self)

    def __getitem__(self, key: str) -> Any:
        if key == "progress":
            return float(self)
        if hasattr(self, key):
            return getattr(self, key)
        raise KeyError(key)

    def as_dict(self) -> dict[str, Any]:
        return {
            "progress": float(self),
            "elapsed_days": self.elapsed_days,
            "total_days": self.total_days,
            "remaining_days": self.remaining_days,
            "elapsed_weight": float(self.elapsed_weight),
            "total_weight": float(self.total_weight),
            "workdays_elapsed": self.workdays_elapsed,
            "workdays_total": self.workdays_total,
            "rest_days_elapsed": self.rest_days_elapsed,
            "rest_days_total": self.rest_days_total,
            "holidays_elapsed": self.holidays_elapsed,
            "holidays_total": self.holidays_total,
            "makeup_workdays_elapsed": self.makeup_workdays_elapsed,
            "makeup_workdays_total": self.makeup_workdays_total,
        }


def period_pacing_progress(
    start: date,
    end: date,
    as_of: date,
    *,
    weekend_weight: float = 1.0,
    holiday_weight: float | None = None,
) -> PacingProgress:
    """计算任意日历闭区间 [start, end] 截至 as_of（含当天）的工作日/周末/节假日加权进度。"""
    s = _coerce_date(start)
    e = _coerce_date(end)
    cur_as_of = _coerce_date(as_of)
    if e < s:
        raise ValueError("区间结束日期不能早于开始日期")
    if isinstance(weekend_weight, bool) or not isinstance(weekend_weight, (int, float)) or not math.isfinite(weekend_weight) or weekend_weight < 0:
        raise ValueError("周末权重（weekend_weight）须为不小于 0 的有限数字")
    w_weekend = to_fraction(weekend_weight)
    assert w_weekend is not None
    if holiday_weight is None:
        w_holiday = w_weekend
    else:
        if isinstance(holiday_weight, bool) or not isinstance(holiday_weight, (int, float)) or not math.isfinite(holiday_weight) or holiday_weight < 0:
            raise ValueError("节假日权重（holiday_weight）须为不小于 0 的有限数字")
        w_holiday = to_fraction(holiday_weight)
        assert w_holiday is not None

    total_days = (e - s).days + 1
    if cur_as_of < s:
        elapsed_days = 0
    elif cur_as_of >= e:
        elapsed_days = total_days
    else:
        elapsed_days = (cur_as_of - s).days + 1

    elapsed_weight = Fraction(0)
    total_weight = Fraction(0)
    workdays_elapsed = workdays_total = 0
    rest_days_elapsed = rest_days_total = 0
    holidays_elapsed = holidays_total = 0
    makeup_elapsed = makeup_total = 0

    for offset in range(total_days):
        d = s + timedelta(days=offset)
        kind = day_kind(d)
        is_elapsed = offset < elapsed_days
        if kind in ("workday", "makeup_workday"):
            w = Fraction(1)
            workdays_total += 1
            if is_elapsed:
                workdays_elapsed += 1
            if kind == "makeup_workday":
                makeup_total += 1
                if is_elapsed:
                    makeup_elapsed += 1
        elif kind == "holiday":
            w = w_holiday
            rest_days_total += 1
            holidays_total += 1
            if is_elapsed:
                rest_days_elapsed += 1
                holidays_elapsed += 1
        else:
            w = w_weekend
            rest_days_total += 1
            if is_elapsed:
                rest_days_elapsed += 1
        total_weight += w
        if is_elapsed:
            elapsed_weight += w

    frac = (elapsed_weight / total_weight) if total_weight > 0 else Fraction(elapsed_days, total_days)
    return PacingProgress(
        float(frac),
        fraction=frac,
        elapsed_days=elapsed_days,
        total_days=total_days,
        remaining_days=total_days - elapsed_days,
        elapsed_weight=elapsed_weight,
        total_weight=total_weight,
        workdays_elapsed=workdays_elapsed,
        workdays_total=workdays_total,
        rest_days_elapsed=rest_days_elapsed,
        rest_days_total=rest_days_total,
        holidays_elapsed=holidays_elapsed,
        holidays_total=holidays_total,
        makeup_workdays_elapsed=makeup_elapsed,
        makeup_workdays_total=makeup_total,
    )


def month_pacing_progress(
    as_of: date,
    *,
    weekend_weight: float = 1.0,
    holiday_weight: float | None = None,
) -> PacingProgress:
    """计算 as_of 所在自然月截至当天（含当天）的工作日/节假日/周末加权时间进度（0..1）。"""
    d = _coerce_date(as_of)
    month_start = d.replace(day=1)
    month_end = d.replace(day=calendar.monthrange(d.year, d.month)[1])
    return period_pacing_progress(
        month_start,
        month_end,
        d,
        weekend_weight=weekend_weight,
        holiday_weight=holiday_weight,
    )


__all__ = [
    "HOLIDAYS_CN",
    "MAKEUP_WORKDAYS_CN",
    "DayKind",
    "PacingProgress",
    "calendar_tags_in_span",
    "day_kind",
    "holiday_name",
    "month_pacing_progress",
    "period_pacing_progress",
    "promo_tag",
]
