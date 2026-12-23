import pytest

from app.chat.attribution_scope import periods


@pytest.mark.parametrize(("grain", "start", "end", "base", "target"), [
    ("total", "2026-12-21", "2026-12-21", "2026-12-20", "2026-12-21"),
    ("total", "2026-12-20", "2026-12-21", "", ""),
    ("week", "2026-12-01", "2026-12-20", "2026-12-07", "2026-12-14"),
    ("week", "2026-12-01", "2026-12-21", "", ""),
    ("month", "2026-12-01", "2027-01-31", "2026-12", "2027-01"),
    ("total", "2024-02-01", "2024-02-29", "2024-01", "2024-02"),
    ("month", "2026-12-01", "2026-12-21", "", ""),
    ("total", None, None, "", ""),
])
def test_comparison_requires_complete_dates_and_exact_metric(grain, start, end, base, target):
    members = [{"metric_key": k} for k in ("count", "amount")]
    binding = periods(dict(grain=grain, start=start, end=end, metrics=members))
    assert binding.base == base and binding.target == target
    assert binding.choose(None) is None
    assert binding.choose("unknown") is None
    if target:
        assert binding.choose("amount") == members[1]
        assert not binding.reason
    else:
        assert binding.reason and binding.choose("count") is None


@pytest.mark.parametrize("name", ["会员人数", "活动变化率", "问题工单量"])
async def test_cause_preserves_names_and_filters(name):
    from types import SimpleNamespace
    from app.chat import metric_choice

    metric = SimpleNamespace(name=name, aliases=[], key="example", unit="", dimensions=[])
    choice = metric_choice.Choice(metric=metric)
    text = metric_choice.investigation_lookup(f"2026年12月21日{name}为什么会变化？", choice)
    assert text and await metric_choice.segment(None, text, metric) == ({}, "")
    area = metric_choice.investigation_lookup(f"2026年12月21日北区{name}为什么下降？", choice)
    assert (await metric_choice.segment(None, area, metric))[1]
