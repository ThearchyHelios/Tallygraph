"""决策内核边界守卫测试（Phase 1 + Phase 5 铁律）：

1. 静态 AST 扫描 `packages/harness/src/agentlab_harness/decision/` 下的全部 `.py` 文件，
   强制断言零 `import app` / `from app...` 依赖；
2. 零演示数据集硬编码扫描：内核、平台适配器与重构前端禁止出现演示专有关键词；
3. 独立子进程屏蔽 `app` 包（通过 `sys.meta_path` 阻止导入任何 `app.*`），
   验证决策内核可在零主平台依赖下完整跑通 `intake → explore → governed → approval → outcome`。
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
DECISION_PKG_DIR = REPO_ROOT / "packages" / "harness" / "src" / "agentlab_harness" / "decision"
PLATFORM_DECISION_DIR = REPO_ROOT / "backend" / "app" / "decision"
FRONTEND_DECISION_DIRS = [
    REPO_ROOT / "frontend" / "src" / "pages" / "decisions",
    REPO_ROOT / "frontend" / "src" / "decision",
    REPO_ROOT / "frontend" / "src" / "api" / "decisions.ts",
]

_DEMO_KEYWORD_RE = re.compile(r"张园|zy_total|月报ai总结|narrative_audit|publish_count", re.IGNORECASE)


def _find_app_imports(py_file: Path) -> list[tuple[int, str]]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "app" or alias.name.startswith("app."):
                    hits.append((node.lineno, f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "app" or mod.startswith("app."):
                hits.append((node.lineno, f"from {mod} import ..."))
    return hits


def test_decision_kernel_has_zero_app_imports() -> None:
    """AST 强约束：纯决策内核目录内禁止任何 `app` 或 `app.*` 导入。"""
    assert DECISION_PKG_DIR.is_dir(), f"未找到决策内核目录：{DECISION_PKG_DIR}"
    py_files = sorted(DECISION_PKG_DIR.rglob("*.py"))
    assert py_files, "决策内核目录不应为空"

    violations: list[str] = []
    for path in py_files:
        for lineno, stmt in _find_app_imports(path):
            rel = path.relative_to(REPO_ROOT)
            violations.append(f"{rel}:{lineno}: {stmt}")

    assert not violations, "检测到决策内核存在平台耦合导入（违反零 app 依赖约束）：\n" + "\n".join(violations)


def test_decision_subsystems_have_zero_demo_hardcoding() -> None:
    """内核、平台适配器与前端决策目录内不得硬编码演示数据集专有词。"""
    targets: list[Path] = []
    targets.extend(sorted(DECISION_PKG_DIR.rglob("*.py")))
    if PLATFORM_DECISION_DIR.is_dir():
        targets.extend(sorted(PLATFORM_DECISION_DIR.rglob("*.py")))
    for p in FRONTEND_DECISION_DIRS:
        if p.is_file():
            targets.append(p)
        elif p.is_dir():
            targets.extend(sorted(p.rglob("*.ts")))
            targets.extend(sorted(p.rglob("*.tsx")))

    hits: list[str] = []
    for path in targets:
        text = path.read_text(encoding="utf-8")
        m = _DEMO_KEYWORD_RE.search(text)
        if m:
            hits.append(f"{path.relative_to(REPO_ROOT)}: matched {m.group(0)!r}")

    assert not hits, "检测到演示数据集专有硬编码：\n" + "\n".join(hits)


def test_decision_kernel_runs_standalone_without_app_package(tmp_path: Path) -> None:
    """在完全屏蔽 `app` 包的独立 Python 进程中完整跑通 intake -> explore -> governed -> approval -> outcome。"""
    harness_src = str(REPO_ROOT / "packages" / "harness" / "src")
    script = f"""
import asyncio
import importlib.abc
import sys
from pathlib import Path

class _BlockAppFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "app" or fullname.startswith("app."):
            raise ImportError(f"Blocked host package in standalone kernel test: {{fullname}}")
        return None

sys.meta_path.insert(0, _BlockAppFinder())
sys.path.insert(0, {harness_src!r})

from agentlab_harness.decision import (
    GovernedDecisionEngine,
    build_local_ports,
    create_worksheet,
    evaluate_worksheet,
    promote_worksheet_to_model,
    run_intake,
)
from agentlab_harness.decision.ports import set_default_decision_ports

async def main():
    data_dir = Path({str(tmp_path / "standalone_decisions")!r})
    ports = build_local_ports(storage_dir=data_dir)
    set_default_decision_ports(ports)

    # 1. Intake fallback (zero regex blocking)
    intake = await run_intake("如何提升下季度复购率？", ports=ports, use_llm=False)
    assert intake.intent == "open_goal", intake.intent

    # 2. Path A Explore worksheet (offline template blocks promote; non-template promotes cleanly)
    ws = await create_worksheet("如何提升下季度复购率？", ports=ports, use_llm=False)
    assert ws.template_mode is True
    ev = evaluate_worksheet(ws)
    assert ev.best_option_id is not None
    assert len(ev.tornado) >= 1
    try:
        promote_worksheet_to_model(ws, title="复购提升模型")
        raise AssertionError("template_mode worksheet should not promote directly")
    except ValueError:
        pass
    draft_model = promote_worksheet_to_model(ws.model_copy(update={{"template_mode": False}}), title="复购提升模型")
    assert draft_model.status == "draft"

    # 3. Path B Governed evaluate -> submit approval -> complete approval -> outcome
    engine = GovernedDecisionEngine(ports=ports)
    out = await engine.evaluate(
        {{
            "request_id": "standalone-kernel-check",
            "decision_domain": "manufacturing.order_acceptance",
            "autonomy_level": "L2",
            "trigger_event": "独立包零平台依赖验收测试",
            "facts": {{
                "order_qty": 500,
                "target_unit_price": 420,
                "unit_bom_cost": 300,
                "line_available_hours": 42,
                "hours_per_unit": 0.12,
                "material_safety_stock": 300,
            }},
            "as_of_timestamp": "2026-12-18T08:00:00Z",
        }}
    )
    assert out.status == "RECOMMENDED", out.status
    assert out.recommended_option_id == "OPT-2", out.recommended_option_id
    assert out.manifest_hash, "独立模式下应生成确定性证据摘要哈希"

    sub = await engine.submit_approval(out.decision_id, option_id="OPT-2", actor="tester")
    assert sub["approval_status"] == "pending"
    approved = await engine.complete_approval(out.decision_id, approved=True, actor="vp", chosen_option_id="OPT-2")
    assert approved["approval_status"] == "approved"
    _, drift = await engine.record_outcome(out.decision_id, {{"actual_metrics": {{"gross_margin_rate": 0.16}}}})
    assert drift.decision_id == out.decision_id

    assert "app" not in sys.modules, "独立运行不得加载任何 app 模块"
    print("STANDALONE_KERNEL_OK", out.decision_id, out.recommended_option_id)

asyncio.run(main())
"""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["AGENTLAB_DATA_DIR"] = str(tmp_path / "env_data")
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"独立内核运行失败：\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "STANDALONE_KERNEL_OK" in proc.stdout
