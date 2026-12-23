"""New business metric drafts, historical lookups, and names are industry-neutral."""
import json
import sqlite3

import pytest

from app.data.semantic_metrics import SUGGEST_SYSTEM_PROMPT, compile_metric_sql
from app.db.models import DataSource
from app.ledger import draftplan, migration, nlchange
from tests.ledger_samples import caliber_graph


def test_suggested_multitable_example_handles_split_rows_and_excess_attainment():
    sql_example = SUGGEST_SYSTEM_PROMPT.split("多表 / 参数化 SQL 模板指标示例：")[-1]
    metric = json.loads(sql_example)
    source = DataSource(kind="sqlite", name="team_metrics")
    sql, _ = compile_metric_sql(metric, source=source, date_from="2026-04-01", date_to="2026-04-30",
                                group_by=["group_id"])
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            CREATE TABLE activity(group_id TEXT, stat_date TEXT, amount INTEGER);
            CREATE TABLE goals(group_id TEXT, stat_date TEXT, goal INTEGER);
            INSERT INTO activity VALUES ('X','2026-04-01',70), ('X','2026-04-01',50),
                                        ('Y','2026-04-01',10), ('X','2026-05-01',100);
            INSERT INTO goals VALUES ('X','2026-04-01',80), ('X','2026-04-01',20),
                                     ('Y','2026-04-01',20), ('X','2026-05-01',100);
        """)
        assert dict(db.execute(sql).fetchall()) == {"X": 120, "Y": 50}
    for example in ("TEEP", "OEE", "产线", "工厂", "班次"):
        assert example not in draftplan._SYSTEM + SUGGEST_SYSTEM_PROMPT


def test_display_name_does_not_turn_cost_into_a_ratio():
    graph = caliber_graph()
    metric = next(n for n in graph["nodes"] if n["type"] == "metrics")["data"]["config"]["metrics"][0]
    for label in ("OEE 服务费", "SLA 服务费", "会员费"):
        metric["name"] = label
        guide = migration.audit(graph, workflow_id="legacy", version=1, sources={"shop"})["metrics"][0]
        assert "分母" not in guide["guidance"]


@pytest.mark.parametrize("entity", ["一号产线", "中心门店", "在线客服组", "研究团队"])
def test_legacy_object_lookup_requests_a_binding_before_querying(entity):
    cards = [{"workflow_id": "legacy", "version": 1, "caliber": "结算",
              "metrics": [{"name": "本期支出", "id": "fees"}]}]
    answer = nlchange._legacy_clarification(cards, f"{entity}的本期支出", {("legacy", 1)})
    assert answer and answer.mode == nlchange.ROUTE_CLARIFY
    assert not answer.options and not answer.request
    bound = nlchange._legacy_clarification([{**cards[0], "card_id": "cost"}], f"{entity}的本期支出", {("legacy", 1)})
    assert bound and bound.mode == nlchange.ROUTE_CLARIFY and not bound.request
    assert len(bound.options) == 1 and "结算" in bound.options[0].label
    refused = nlchange._legacy_clarification(cards, f"{entity}的本期支出", set())
    assert refused and refused.mode == nlchange.ROUTE_REFUSED and not refused.options
    assert nlchange._legacy_clarification(cards, "本期支出的计算方法", None) is None
