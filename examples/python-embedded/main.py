"""Example 1: Embed AgentLab Full Harness directly inside any Python project.

Run from the repository root:
    PYTHONPATH=packages/harness/src:packages/sdk-py/src:backend python examples/python-embedded/main.py
"""
from __future__ import annotations

import asyncio
import sqlite3
import tempfile
from pathlib import Path

from agentlab_harness import Harness


def _seed_sample_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE orders (
            id INTEGER PRIMARY KEY,
            order_date TEXT NOT NULL,
            region TEXT NOT NULL,
            status TEXT NOT NULL,
            amount REAL NOT NULL
        )
        """
    )
    conn.executemany(
        "INSERT INTO orders (order_date, region, status, amount) VALUES (?, ?, ?, ?)",
        [
            ("2026-11-01", "East", "paid", 1200.0),
            ("2026-11-01", "West", "paid", 850.0),
            ("2026-11-02", "East", "paid", 1450.0),
            ("2026-11-02", "North", "cancelled", 999.0),
        ],
    )
    conn.commit()
    conn.close()


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="agentlab-embed-") as tmp:
        root = Path(tmp)
        sales_db = root / "sales.sqlite"
        _seed_sample_db(sales_db)

        async with Harness(
            workspace=root,
            data_dir=root / ".harness_data",
            model={"kind": "mock"},
        ) as harness:
            # 1. Register an external project's database & governed semantic metric
            await harness.register_sqlite("sales", sales_db, description="Embedded demo sales DB")
            await harness.register_metric(
                "paid_gmv",
                "Paid GMV",
                datasource="sales",
                table_name="orders",
                sql_expression="SUM(amount)",
                date_column="order_date",
                default_filters=[{"column": "status", "op": "=", "value": "paid"}],
                unit="USD",
            )

            # 2. Register a custom Python business tool + lifecycle hook
            @harness.tool(description="Look up target SLA budget for a business region", record_evidence=True)
            def region_budget(region: str) -> dict[str, object]:
                budgets = {"East": 2500.0, "West": 1500.0, "North": 1000.0}
                return {"region": region, "budget_usd": budgets.get(region, 0.0)}

            hook_log: list[str] = []

            @harness.hook("on_seal")
            def record_seal(payload: dict[str, object]) -> None:
                seal = payload.get("seal") or {}
                hook_log.append(str(seal.get("manifest_hash", ""))[:16])

            # 3. Ask a governed question (automatically queries DB, binds citations, seals SHA-256 chain)
            turn = await harness.ask("What is paid_gmv across sales orders?", mode="governed")
            sid = turn["session_id"]

            # 4. Invoke the custom tool directly inside the same session
            tool_out = await harness.invoke_tool("region_budget", {"region": "East"}, session_id=sid)

            # 5. Cryptographically verify the sealed run & export standalone artifacts
            verify = await harness.verify(sid)
            proof = await harness.export_proof_json(sid)
            bundle_html = await harness.export_bundle_html(sid)

            print("=== Governed Answer ===")
            print(f"Session : {sid}")
            print(f"Tier    : {turn['tier']}")
            print(turn["answer"])
            print("\n=== Custom Tool Output ===")
            print(tool_out["output"], "| evidence:", tool_out["evidence_added"])
            print("\n=== Cryptographic Verification ===")
            print(
                f"ok={verify['ok']} | artifacts={verify['artifacts_total']} | "
                f"proof_manifest={str(proof['manifest_hash'])[:16]} | "
                f"hook_seals={hook_log} | bundle_bytes={len(bundle_html)}"
            )


if __name__ == "__main__":
    asyncio.run(main())
