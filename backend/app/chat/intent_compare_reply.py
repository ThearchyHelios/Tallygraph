"""Verify a relative comparison against the last authorized, completed observation."""
from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import re
import unicodedata

from app.chat import intent, intent_comparison, meaning, metric_choice
from app.chat.attribution_scope import periods
from app.chat.period import Period
from app.semantics.windows import period_days


_MISSING = "请先查询一个指标在某一天、完整一周或完整一个月的数值，再指定比较期间。"
_UNCLEAR = "请确认比较期间和条件。可以沿用刚才的对象和口径，单独问「和前一期比较」或「和去年同期比较」。"
_UNALIGNED = "无法确定两个可比的完整期间，请分别写明要比较的日期、完整周或完整月。"
_PERIOD = re.compile(
    r"去年的?同(?:期|一?[天日月周])|(?:前|上)(?:一|1)[天日]|"
    r"(?:前|上)(?:一|1)?个?(?:周|星期|礼拜)(?:同期|同一天)?|(?:前|上)(?:一|1)?个?月|"
    r"(?:前|上|下)(?:一|1)?期"
)
_PAIR = re.compile(
    rf"(?P<prefix>对比|比较|比|较|和|跟|与)?(?:一下|下)?(?P<period>{_PERIOD.pattern})"
    r"(?P<suffix>相比较|相比|相较|对比|比较|比一比|比|较)?(?:一下|一比|下|看看)?"
    r"(?:怎么样|如何|(?:相差|差|多|少|涨|跌|增加|减少|变化|变动)了?多少)?"
)


def _words(text: str) -> str:
    words = intent.wording(unicodedata.normalize("NFKC", text))
    return re.sub(r"^(?:那(?:么)?|再|也|拿|还)+", "", re.sub(r"\s+", "", words))


def candidate(text: str) -> bool:
    """Reserve even uncertain short comparisons for clarification, never a fresh total."""
    if not text or len(text) > 100:
        return False
    words = _words(text)
    return bool(re.match(rf"(?:对比|比较|比|较|和|跟|与)?(?:一下|下)?(?:{_PERIOD.pattern}|环比|同比)", words)
                and re.search(r"[比较]|相差", words))


def plan(subject) -> intent_comparison.Plan | None:
    """Recompute from the saved target, including on retries after a business-day rollover."""
    match = _PAIR.fullmatch(_words(subject.comparison_reply))
    if not match or not (match["prefix"] in {"对比", "比较", "比", "较"} or match["suffix"]):
        return None
    p = subject.period
    pair = periods(meaning.bounds(p))
    if pair.reason or period_days(pair.target, pair.grain) != (p.start, p.end):
        return None
    term = match["period"]
    kind = ""
    if term.startswith("去年"):
        if not term.endswith("同期") and term[-1] not in {"day": "日天", "week": "周", "month": "月"}[pair.grain]:
            return None
        kind = "year_over_year"
    elif any(word in term for word in ("周", "星期", "礼拜")):
        if pair.grain == "day":
            kind = "previous_week"
        elif pair.grain != "week" or term.endswith("同一天"):
            return None
    elif ((term[-1] in "天日" and pair.grain != "day")
          or (term.endswith("月") and pair.grain != "month")):
        return None

    scope = {"comparison": {"base": pair.base, "target": pair.target}}
    end = p.end
    if term.startswith("下"):
        # A direct "前天比昨天" subtracts the later bucket. Preserve this
        # direction on object changes and calendar edits, including across months.
        try:
            following = (p.end + timedelta(days=1)).isoformat()
            base = following[:7] if pair.grain == "month" else following
            _, end = period_days(base, pair.grain)
        except (ValueError, OverflowError):
            return None
        start = p.start
        scope["comparison"]["base"] = base
    elif kind:
        start = intent_comparison.reference(p.start, pair.grain, kind)
        if not start:
            return None
        scope["comparison_kind"] = kind
        scope["comparison"]["base"] = start.isoformat()[:7] if pair.grain == "month" else start.isoformat()
    else:
        start, _ = period_days(pair.base, pair.grain)
    return intent_comparison.Plan(Period(start, end, pair.grain), metric_choice.lookup_text(subject), scope)


def amend(prior, question: str, reading):
    if not prior:
        # A fully specified new query may also begin with “上周比…”.
        return (None, _MISSING) if _PAIR.fullmatch(_words(question)) else (None, "")
    scope = prior.scope
    original = prior.subject
    if (not original.calendar_day or original.selected != (scope.get("metric_id"), scope.get("metric_version"))
            or tuple(scope.get("metric_exclusions") or ()) != original.exclusions
            or scope.get("metrics") or scope.get("comparison") or scope.get("metric_group")
            or meaning.bounds(original.period) != {key: scope.get(key) for key in ("start", "end", "grain")}):
        return None, _MISSING
    if reading and (reading.kind not in {"compare", "reply"} or reading.group or reading.filters
                    or any(name != scope.get("metric_name") for name in reading.metrics)):
        return None, _UNCLEAR
    amended = replace(original, intent_kind="compare", comparison_reply=question,
                      comparison_filters=tuple((scope.get("metric_filters") or {}).items()))
    if not plan(amended):
        return None, _UNALIGNED
    return amended, ""
