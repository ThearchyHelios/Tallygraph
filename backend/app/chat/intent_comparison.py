"""Compare two verified periods of one metric without inferring a missing observation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import localcontext
import re
import unicodedata

from app.chat import period
from app.chat.attribution_scope import periods
from app.semantics.windows import period_days


@dataclass(frozen=True)
class Plan:
    period: period.Period
    lookup_text: str
    scope: dict


_DAY = timedelta(days=1)
_CHANGE = re.compile(
    r"对比(?:一下)?|比较(?:一下)?|相(?:比|较)|差异|差额|相差|变化了?|变动了?|"
    r"(?:增加|减少|增长|上升|下降|涨|跌|多|少|高|低|差)了?(?=多少|几[个点])"
)
_UNSUPPORTED = re.compile(
    r"同比|同期|增长率|变化率|增幅|涨幅|降幅|跌幅|百分之|翻倍|几倍|多少倍|为什么|原因|预测|"
    r"不含|不要|不用|无需|排除|剔除|除了|以外|除外|不是|截至|截止|以来|至今|累计|分别按"
)


def _grain(hit, window):
    if hit["week"] and not hit["weekday"]:
        return "week"
    if (hit["relative"] and hit["kind"] == "月" and not hit["relative_day"]
            or hit["month"] and not hit["dom"] or hit["iso"] and len(re.split("[-/]", hit["iso"])) == 2):
        return "month"
    if (hit["day"] or hit["weekday"] or hit["relative_day"] or hit["dom"] or hit["iso"]
            or hit["day_only"]) and window.start == window.end:
        return "day"
    return ""


def _axes(scope: dict) -> tuple[str, str] | None:
    """Use the same aligned period identifiers as the follow-up investigation."""
    if scope.get("grain") not in ("day", "week", "month"):
        return None
    if kind := scope.get("comparison_kind"):
        try:
            end = date.fromisoformat(scope["end"])
            grain = scope["grain"]
            target = end.replace(day=1) if grain == "month" else end - 6 * _DAY if grain == "week" else end
            base = reference(target, grain, kind)
            if base is None or base.isoformat() != scope.get("start"):
                return None
            width = 7 if grain == "month" else 10
            axes = base.isoformat()[:width], target.isoformat()[:width]
            if period_days(axes[1], grain)[1] != end:
                return None
            return axes
        except (KeyError, ValueError, TypeError, OverflowError):
            return None
    pair = periods({k: scope[k] for k in ("grain", "start", "end") if k in scope})
    if not pair.base or not pair.target:
        return None
    first = pair.base + "-01" if pair.grain == "month" else pair.base
    if first != scope.get("start"):
        return None
    return pair.base, pair.target


def reference(target: date, grain: str, kind: str) -> date | None:
    """Shift a whole bucket. A leap day or ISO week 53 need not have a counterpart."""
    try:
        if kind == "previous_week" and grain == "day":
            return target - timedelta(weeks=1)
        if kind == "year_over_year":
            if grain == "week":
                year, week, _ = target.isocalendar()
                return date.fromisocalendar(year - 1, week, 1)
            if grain in ("day", "month"):
                return target.replace(year=target.year - 1)
    except (ValueError, OverflowError):
        return None
    return None


def read(question: str, today: date) -> Plan | None:
    """Verify the two calendar mentions. The caller still checks all remaining words."""
    text = unicodedata.normalize("NFKC", question)
    if _UNSUPPORTED.search(text) or period._GROUP.search(text):
        return None
    # A short day followed immediately by a comparison also has a clear boundary.
    text = re.sub(r"(月\d{1,2})(?=\s*(?:比|较|和|跟|与|对比|相比|相较))", r"\1日", text)
    text = re.sub(r"(?<=[比较])\s*上(?:一|1)([日天])", r"前一\1", text)
    hits = list(period._TOKEN.finditer(text))
    if len(hits) != 2:
        return None
    a, b = hits
    middle = text[a.end():b.start()]
    direct = re.search(r"(?<![相对占])(?:比|较)\s*$", middle)
    if not direct and not _CHANGE.search(text):
        return None
    left = period.resolve_period(a[0], today)
    right = period.resolve_period(b[0], today)
    if left.reason or not left.start or not left.end:
        return None
    grain = _grain(a, left)
    if direct and b[0] in {"前一天", "前一日", "前1天", "前1日"} and grain == "day":
        if left.start == date.min:
            return None
        right = period.Period(left.start - _DAY, left.start - _DAY)
    elif right.reason or not right.start or not right.end or _grain(b, right) != grain:
        return None
    older, newer = sorted((left, right), key=lambda p: p.start)
    if older.end + _DAY != newer.start:
        return None
    combined = period.Period(older.start, newer.end, grain)
    axes = _axes(dict(start=older.start.isoformat(), end=newer.end.isoformat(), grain=grain))
    if not axes:
        return None
    # “周一比周二多多少” asks for Monday minus Tuesday. Neutral comparisons
    # always show the later period minus the earlier one and name both sides.
    base, target = reversed(axes) if direct and left == older else axes
    if direct:
        middle = middle[:direct.start()]
    elif middle.strip() in {"和", "与", "跟", "、"}:
        middle = ""
    remainder = " ".join((text[:a.start()], middle, text[b.end():]))
    remaining = _CHANGE.sub(" ", remainder)
    return Plan(combined, remaining, {"comparison": {"base": base, "target": target}})


def _pair(scope: dict) -> tuple[str, str] | None:
    pair = scope.get("comparison") or {}
    axes = _axes(scope)
    if not axes or not scope.get("metric_id") or scope.get("metrics"):
        return None
    if pair == {"base": axes[0], "target": axes[1]}:
        return axes
    if not scope.get("comparison_kind") and pair == {"base": axes[1], "target": axes[0]}:
        return axes[1], axes[0]
    return None


def windows(scope: dict) -> tuple[tuple[date, date], ...]:
    """Only read the two named buckets. Never scan all intervening observations."""
    pair = _pair(scope)
    return tuple(period_days(axis, scope["grain"]) for axis in pair) if pair else ()


def statement(sql: str, scope: dict, kind: str, *, target_sql: str | None = None) -> str | None:
    """Wrap a checked grouped metric, retaining a citable delta in its query snapshot."""
    from sqlglot import exp

    from app.data import coverage
    from app.data.semantic_metrics import _quote_ident

    pair = _pair(scope)
    if not pair or bool(scope.get("comparison_kind")) != bool(target_sql):
        return None
    names = []
    for query in (sql, target_sql) if target_sql else (sql,):
        parsed = coverage._parse(query, coverage._read(kind))
        if not isinstance(parsed, exp.Select) or len(parsed.expressions) != 2 or not parsed.args.get("group"):
            return None
        aliases = [item.alias_or_name for item in parsed.expressions]
        if names and aliases != names:
            return None
        names = aliases
    if (not all(re.fullmatch(r"\w+", name) for name in names)
            or len({n.casefold() for n in (*names, "period_delta")}) != 3):
        return None
    quoted = [_quote_ident(n, kind, is_alias=True) for n in names]
    if target_sql:
        columns = ", ".join(quoted)
        sql = (f"SELECT {columns} FROM ({sql}) baseline_bucket UNION ALL "
               f"SELECT {columns} FROM ({target_sql}) target_bucket")
    axis, value = (f"measured.{n}" for n in quoted)
    base, target = pair
    # Both axis literals were regenerated from the calendar. A missing base
    # yields NULL, even if a different observation happens to precede the target.
    return (
        f"SELECT {axis}, {value}, CASE WHEN {axis} = '{target}' THEN {value} - "
        f"MAX(CASE WHEN {axis} = '{base}' THEN {value} END) OVER () END AS period_delta "
        f"FROM ({sql}) measured ORDER BY 1 ASC"
    )


def answer(scope, info, gaps, header, unit, conversion) -> str:
    """Require two distinct verified bucket cells and their actual query difference."""
    from app.chat.direct_evidence import _to_decimal
    from app.engine.evidence import RenderError, render_cell

    missing = header + "两期数据不完整，无法核对差额。"
    pair = _pair(scope)
    if scope.get("comparison_kind") and gaps:
        gaps = [(lo, hi) for lo, hi in gaps if any(lo <= end and hi >= start for start, end in windows(scope))]
    if (not pair or gaps or len(info.rows) != 2 or any(len(row) != 3 for row in info.rows)
            or info.columns[-1].casefold() != "period_delta"):
        return missing
    base, target = pair
    rows = {str(row[0]): i for i, row in enumerate(info.rows)}
    if set(rows) != set(pair) or info.rows[rows[base]][2] is not None:
        return missing
    before = _to_decimal(info.rows[rows[base]][1])
    after = _to_decimal(info.rows[rows[target]][1])
    delta = _to_decimal(info.rows[rows[target]][2])
    if before is None or after is None or delta is None:
        return missing
    with localcontext() as context:
        context.prec = 80
        expected = after - before
        if delta != expected and not (
            any(isinstance(v, float) for row in info.rows for v in row[1:])
            and abs(delta - expected) <= abs(expected).scaleb(-12)
        ):
            return missing

    def cell(axis, col, conv, suffix):
        index = rows[axis]
        render_cell(info.rows[index][col], conv.lstrip("|") or None, kind=info.kinds[col])
        return f"[[v:{info.alias}.r{index}.{info.columns[col]}{conv}]]{suffix}"

    def label(axis):
        if scope["grain"] == "week":
            return axis + " 至 " + (date.fromisoformat(axis) + 6 * _DAY).isoformat()
        return axis

    try:
        previous = cell(base, 1, conversion, unit)
        current = cell(target, 1, conversion, unit)
        points = "个百分点" if unit == "%" else unit
        difference = cell(target, 2, "|pp" if conversion else "", points)
    except RenderError:
        return header + "数值精度不足，无法可靠展示两期差额。"
    return (f"{header}\n\n{label(target)} 为 {current}，{label(base)} 为 {previous}。"
            f"差额（前者减后者）为 {difference}。")
