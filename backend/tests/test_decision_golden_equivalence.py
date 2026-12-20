"""第 0 阶段重构特征测试：锁定 6 个内置求解方法在黄金样例上的精确数值输出。

重构过程中（统一模型定义、端口适配、瘦身受管引擎）无论模块如何重组，
只要算法本身不变，下表中的所有推荐方案、可行性与预测指标必须保持精确一致。
"""
from __future__ import annotations

import pytest

from agentlab_harness.decision import DecisionEngine

GOLDEN_BASELINE: dict[str, dict] = {
    "sales-promo-pricing@1.0.0": {
        "decision_domain": "commercial.channel_promotion",
        "facts": {
            "base_price_cny": 500,
            "unit_cost_cny": 250,
            "baseline_volume": 1200,
            "available_stock_qty": 1800,
            "promo_budget_cny": 100000,
        },
        "status": "RECOMMENDED",
        "recommended_option_id": "OPT-2",
        "options": {
            "OPT-1": {
                "feasible": False,
                "is_baseline": False,
                "metrics": {
                    "net_contribution_cny": 244000.0,
                    "net_margin_rate": 0.3476,
                    "projected_volume": 1800.0,
                    "promo_budget_used_cny": 206000.0,
                },
            },
            "OPT-2": {
                "feasible": True,
                "is_baseline": False,
                "metrics": {
                    "net_contribution_cny": 304480.0,
                    "net_margin_rate": 0.4448,
                    "projected_volume": 1488.0,
                    "promo_budget_used_cny": 67520.0,
                },
            },
            "OPT-3": {
                "feasible": True,
                "is_baseline": True,
                "metrics": {
                    "net_contribution_cny": 300000.0,
                    "net_margin_rate": 0.5,
                    "projected_volume": 1200.0,
                    "promo_budget_used_cny": 0.0,
                },
            },
        },
    },
    "universal-resource-allocation@1.0.0": {
        "decision_domain": "general.resource_allocation",
        "facts": {
            "total_budget_cny": 1000000,
            "bucket_a_roi": 3.2,
            "bucket_b_roi": 2.6,
            "bucket_c_roi": 2.1,
        },
        "status": "RECOMMENDED",
        "recommended_option_id": "OPT-2",
        "options": {
            "OPT-1": {
                "feasible": False,
                "is_baseline": False,
                "metrics": {
                    "expected_return_cny": 2619870.51,
                    "net_value_cny": 1619870.51,
                    "blended_roi": 2.6199,
                    "max_bucket_share": 0.75,
                    "portfolio_volatility": 0.1588,
                },
            },
            "OPT-2": {
                "feasible": True,
                "is_baseline": False,
                "metrics": {
                    "expected_return_cny": 2684259.13,
                    "net_value_cny": 1684259.13,
                    "blended_roi": 2.6843,
                    "max_bucket_share": 0.5251,
                    "portfolio_volatility": 0.1452,
                },
            },
            "OPT-3": {
                "feasible": True,
                "is_baseline": False,
                "metrics": {
                    "expected_return_cny": 2623870.27,
                    "net_value_cny": 1623870.27,
                    "blended_roi": 2.6239,
                    "max_bucket_share": 0.5072,
                    "portfolio_volatility": 0.1369,
                },
            },
            "OPT-4": {
                "feasible": True,
                "is_baseline": True,
                "metrics": {
                    "expected_return_cny": 2633333.33,
                    "net_value_cny": 1633333.33,
                    "blended_roi": 2.6333,
                    "max_bucket_share": 0.3333,
                    "portfolio_volatility": 0.1567,
                },
            },
        },
    },
    "universal-scenario-decision@1.0.0": {
        "decision_domain": "general.scenario_decision",
        "facts": {
            "base_revenue": 2000000,
            "base_cost": 1350000,
            "investment_cny": 180000,
            "expected_uplift_pct": 0.16,
            "churn_risk_pct": 0.03,
            "cost_delta_pct": 0.04,
        },
        "status": "RECOMMENDED",
        "recommended_option_id": "OPT-2",
        "options": {
            "OPT-1": {
                "feasible": True,
                "is_baseline": False,
                "metrics": {
                    "net_value_cny": 666400.0,
                    "roi_ratio": 0.0911,
                    "margin_rate": 0.2961,
                    "cash_outflow_cny": 180000.0,
                },
            },
            "OPT-2": {
                "feasible": True,
                "is_baseline": False,
                "metrics": {
                    "net_value_cny": 711662.4,
                    "roi_ratio": 0.6229,
                    "margin_rate": 0.3253,
                    "cash_outflow_cny": 99000.0,
                },
            },
            "OPT-3": {
                "feasible": True,
                "is_baseline": True,
                "metrics": {
                    "net_value_cny": 650000.0,
                    "roi_ratio": 0.0,
                    "margin_rate": 0.325,
                    "cash_outflow_cny": 0.0,
                },
            },
        },
    },
    "inv-slow-moving-disposal@1.0.0": {
        "decision_domain": "inventory.slow_moving_disposal",
        "facts": {
            "sku": "SKU-M104",
            "stock_qty": 400,
            "unit_book_cost": 120,
            "salvage_unit_price": 68,
            "internal_substitute_qty": 160,
        },
        "status": "RECOMMENDED",
        "recommended_option_id": "OPT-1",
        "options": {
            "OPT-1": {
                "feasible": True,
                "is_baseline": False,
                "metrics": {
                    "cash_recovered_cny": 33984.0,
                    "recovery_rate": 0.708,
                    "writeoff_value_cny": 14016.0,
                    "carrying_drag_cny": 0.0,
                },
            },
            "OPT-2": {
                "feasible": True,
                "is_baseline": False,
                "metrics": {
                    "cash_recovered_cny": 27200.0,
                    "recovery_rate": 0.5667,
                    "writeoff_value_cny": 20800.0,
                    "carrying_drag_cny": 0.0,
                },
            },
            "OPT-3": {
                "feasible": True,
                "is_baseline": True,
                "metrics": {
                    "cash_recovered_cny": 0.0,
                    "recovery_rate": 0.0,
                    "writeoff_value_cny": 0.0,
                    "carrying_drag_cny": 8640.0,
                },
            },
        },
    },
    "mfg-order-quote-gate@1.0.0": {
        "decision_domain": "manufacturing.order_acceptance",
        "facts": {
            "order_qty": 500,
            "target_unit_price": 420,
            "unit_bom_cost": 300,
            "line_available_hours": 42,
            "hours_per_unit": 0.12,
            "material_safety_stock": 300,
        },
        "status": "RECOMMENDED",
        "recommended_option_id": "OPT-2",
        "options": {
            "OPT-1": {
                "feasible": False,
                "is_baseline": False,
                "metrics": {
                    "gross_margin_rate": 0.112,
                    "net_profit_cny": 23520.0,
                    "revenue_cny": 210000.0,
                    "total_cost_cny": 186480.0,
                    "on_time_delivery_rate": 1.0,
                    "existing_vip_orders_delay_days": 0.0,
                    "vip_delay_days": 0.0,
                    "overtime_hours": 18.0,
                    "expected_profit_after_churn_cny": 23520.0,
                },
            },
            "OPT-2": {
                "feasible": True,
                "is_baseline": False,
                "metrics": {
                    "gross_margin_rate": 0.184,
                    "net_profit_cny": 40020.0,
                    "revenue_cny": 217500.0,
                    "total_cost_cny": 177480.0,
                    "on_time_delivery_rate": 0.88,
                    "existing_vip_orders_delay_days": 0.0,
                    "vip_delay_days": 0.0,
                    "overtime_hours": 0.0,
                    "expected_profit_after_churn_cny": 32016.0,
                },
            },
            "OPT-3": {
                "feasible": True,
                "is_baseline": True,
                "metrics": {
                    "gross_margin_rate": 0.0,
                    "net_profit_cny": 0.0,
                    "revenue_cny": 0.0,
                    "total_cost_cny": 0.0,
                    "on_time_delivery_rate": 1.0,
                    "existing_vip_orders_delay_days": 0.0,
                    "vip_delay_days": 0.0,
                    "overtime_hours": 0.0,
                    "expected_profit_after_churn_cny": 0.0,
                },
            },
        },
    },
    "proc-supplier-allocation@1.0.0": {
        "decision_domain": "procurement.supplier_allocation",
        "facts": {
            "demand_qty": 2000,
            "partner_a_unit_cost": 115,
            "partner_b_unit_cost": 124,
            "partner_a_payment_days": 30,
            "partner_b_payment_days": 60,
            "cash_reserve_cny": 1000000,
        },
        "status": "RECOMMENDED",
        "recommended_option_id": "OPT-2",
        "options": {
            "OPT-1": {
                "feasible": False,
                "is_baseline": False,
                "metrics": {
                    "total_procurement_cost_cny": 231000.0,
                    "avg_unit_cost_cny": 115.5,
                    "weighted_payment_days": 30.0,
                    "cash_buffer_days": 50.9,
                    "max_single_partner_share": 1.0,
                },
            },
            "OPT-2": {
                "feasible": True,
                "is_baseline": False,
                "metrics": {
                    "total_procurement_cost_cny": 236250.0,
                    "avg_unit_cost_cny": 118.12,
                    "weighted_payment_days": 39.0,
                    "cash_buffer_days": 51.3,
                    "max_single_partner_share": 0.7,
                },
            },
            "OPT-3": {
                "feasible": True,
                "is_baseline": True,
                "metrics": {
                    "total_procurement_cost_cny": 239750.0,
                    "avg_unit_cost_cny": 119.88,
                    "weighted_payment_days": 45.0,
                    "cash_buffer_days": 51.5,
                    "max_single_partner_share": 0.5,
                },
            },
        },
    },
}


@pytest.mark.asyncio
@pytest.mark.parametrize("method_id", list(GOLDEN_BASELINE.keys()))
async def test_builtin_decision_method_golden_numeric_equivalence(method_id: str, tmp_path):
    """重构前后的数值等价性守卫：同一输入必须产出相同的推荐、可行性与全部指标数值。"""
    expected = GOLDEN_BASELINE[method_id]
    eng = DecisionEngine(storage_dir=tmp_path)
    out = (
        await eng.evaluate(
            {
                "method_id": method_id,
                "decision_domain": expected["decision_domain"],
                "trigger_event": f"golden-equivalence:{method_id}",
                "facts": dict(expected["facts"]),
                "run_simulation": False,
                "mc_trials": 0,
                "assumptions_attested": True,
            },
            persist=False,
            seal=False,
        )
    ).model_dump(mode="json")

    assert out["status"] == expected["status"]
    assert out["recommended_option_id"] == expected["recommended_option_id"]
    actual_opts = {o["option_id"]: o for o in out["options"]}
    assert set(actual_opts.keys()) == set(expected["options"].keys())
    for oid, exp_opt in expected["options"].items():
        act = actual_opts[oid]
        assert act["feasible"] is exp_opt["feasible"], (method_id, oid)
        assert bool(act.get("is_baseline")) is exp_opt["is_baseline"], (method_id, oid)
        for mk, mv in exp_opt["metrics"].items():
            assert act["projected_metrics"][mk] == pytest.approx(mv, abs=1e-4), (method_id, oid, mk)
