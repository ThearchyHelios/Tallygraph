"""New domains supply hints. They can never install operations, tables or code."""
import pytest

from app.domain_packs.registry import select_pack, validate_selection
from app.modeling.analyzer import normalize_business_settings


def test_unseen_domain_pack_is_local_to_one_workspace():
    custom = {"id": "archive", "version": 2, "title": "档案整理",
              "roles": {"numerator": ["indexed"]}, "metric_names": {"入库率": "档案入库率"},
              "period_terms": {"interval_start": ["装箱日"]}}
    settings = normalize_business_settings({"domain_pack": custom})
    selected = select_pack(settings["domain_pack"])
    assert selected.metadata() == {"id": "archive", "title": "档案整理", "version": 2}
    assert selected.metric_label("本期入库率", "") == "档案入库率"
    assert "indexed" in selected.terms("numerator")
    assert "indexed" not in select_pack().terms("numerator")
    assert "装箱日" in selected.terms("interval_start", "period_terms")
    assert "开班日" not in selected.terms("interval_start", "period_terms")


@pytest.mark.parametrize("override", [
    {"roles": {"join": ["x"]}}, {"period_terms": {"arbitrary": ["day"]}}, {"sql": "SELECT 1"},
    {"table": "x"}, {"id": "manufacturing"}, {"version": True}, {"id": "../abc"},
])
def test_invalid_pack_rejected(override):
    with pytest.raises(ValueError):
        validate_selection({"id": "demo", "version": 1, "title": "示例", **override})


def test_default_generic_and_unambiguous_pack_detection():
    assert select_pack(text="未识别行业").metadata()["id"] == "generic"
    assert select_pack(text="生产 订单").metadata()["id"] == "generic"
    assert select_pack(text="履约率").metadata()["id"] == "logistics"
    assert select_pack(text="夜班按开班日核算").metadata()["id"] == "manufacturing"
    assert select_pack("generic", text="产线 TEEP").metadata()["id"] == "generic"
