#!/usr/bin/env python3
"""Run the cross-industry API and upgrade suite, rejecting silent skips.

Use the backend Python environment. Pass --workers 6 for parallel execution.
AGENTLAB_TEST_DATABASE_URL opts into temporary PostgreSQL databases via conftest.
The live browser checks are separate in test-monitoring-journeys.sh.
"""
from argparse import ArgumentParser
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from xml.etree import ElementTree

BACKEND = Path(__file__).resolve().parents[1] / "backend"
GROUPS = (
    "attribution", "business_windows", "domain_", "full_harness_attribution", "investigation",
    "ledger", "measure", "modeling", "monitoring", "observation", "period", "ratio_windows",
    "semantic", "sql_semantics", "watch", "ask_data_optimization", "auto_route_source_scope",
    "batch7_ask_data_and_semantics", "catalog_semantics", "copilot_entity_guide", "entity_agent",
)
REQUIRED = {
    "test_domain_upgrade", "test_domain_journeys", "test_domain_entrypoints", "test_measure_journeys",
    "test_business_windows", "test_ratio_windows", "test_domain_monitoring", "test_ledger_trial",
}


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    if args.workers < 1:
        parser.error("--workers must be positive")
    files = sorted(p.relative_to(BACKEND) for p in (BACKEND / "tests").glob("test_*.py")
                   if p.stem.removeprefix("test_").startswith(GROUPS) and not p.stem.endswith("_browser"))
    missing = REQUIRED - {p.stem for p in files}
    if missing:
        raise SystemExit(f"缺少专项验收文件 {sorted(missing)}")
    output = Path(tempfile.mkdtemp(prefix="domain-acceptance-")) / "results.xml"
    env = {**os.environ, "PYTEST_ADDOPTS": "", "AGENTLAB_DISABLE_DOTENV": "1"}
    parallel = ["-n", str(args.workers), "--dist", "loadfile"] if args.workers > 1 else []
    print(f"选择 {len(files)} 个测试文件，验收报告 {output}", flush=True)
    result = subprocess.run([sys.executable, "-m", "pytest", "-o", "addopts=", "-q", "-rs", "--tb=short",
                             f"--junitxml={output}", *parallel, *files], cwd=BACKEND, env=env)
    if result.returncode:
        return result.returncode
    cases = ElementTree.parse(output).findall(".//testcase")
    postgres = bool(env.get("AGENTLAB_TEST_DATABASE_URL", "").strip())
    seen = set()
    for case in cases:
        module = case.get("classname", "").removeprefix("tests.").split(".")[0]
        if case.find("skipped") is not None:
            if postgres and module == "test_modeling_sqlite_contention":
                continue
            raise SystemExit(f"验收用例未执行 {module}.{case.get('name')}")
        seen.add(module)
    if REQUIRED - seen:
        raise SystemExit(f"未执行专项验收 {sorted(REQUIRED - seen)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
