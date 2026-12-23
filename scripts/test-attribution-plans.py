#!/usr/bin/env python3
"""Build the production UI and verify attribution plan workflows with a real local OpenAI-compatible model.

Run with the backend's Python. Requires AGENTLAB_PLAN_LIVE_MODEL and an existing local
server on AGENTLAB_PLAN_LIVE_PORT (default 1234). No production settings are modified.
"""
from argparse import ArgumentParser
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="A new directory for logs, screenshots and JUnit reports")
    args = parser.parse_args()
    model = os.getenv("AGENTLAB_PLAN_LIVE_MODEL", "").strip()
    port = os.getenv("AGENTLAB_PLAN_LIVE_PORT", "1234")
    if not model or model == "mock" or not port.isdecimal() or not 0 < int(port) < 65536:
        parser.error("请指定真实本机模型名称和有效端口。")
    out = (args.output or ROOT / "outputs" / f"plans-{os.getpid()}").resolve()
    out.mkdir(parents=True, exist_ok=False)
    print(f"验收目录 {out}", flush=True)
    env = {**os.environ, "AGENTLAB_DISABLE_DOTENV": "1", "PYTEST_ADDOPTS": "",
           "AGENTLAB_PLAN_LIVE_MODEL": model, "AGENTLAB_PLAN_LIVE_PORT": port,
           "AGENTLAB_PLAN_UI_OUT": str(out / "browser")}
    counts = {}

    def run(name, cwd, command):
        print(f"执行 {name}", flush=True)
        log = out / (name + ".log")
        with log.open("w") as f:
            proc = subprocess.run(command, cwd=cwd, env=env, stdout=f, stderr=subprocess.STDOUT)
        if proc.returncode:
            print(log.read_text()[-2000:], file=sys.stderr)
            raise SystemExit(f"未通过 {name}，请查看 {log}")

    def suite(name, paths):
        xml = out / (name + ".xml")
        run(name, BACKEND, [sys.executable, "-m", "pytest", "-o", "addopts=", "-q", "-s", "--tb=short",
                            f"--junitxml={xml}", *paths])
        cases = ElementTree.parse(xml).findall(".//testcase")
        seen = {case.attrib["classname"].split(".")[1] for case in cases}
        missing = {Path(p).stem for p in paths} - seen
        if missing or not cases or any(case.find("skipped") is not None for case in cases):
            raise SystemExit(f"存在缺失或跳过的验收 {name} {sorted(missing)}")
        counts[name] = len(cases)

    with tempfile.TemporaryDirectory(prefix="agentlab-plan-build-") as temp:
        env["AGENTLAB_PLAN_UI_DIST"] = str(Path(temp) / "ui")
        run("copy", ROOT, ["node", "scripts/check-copy.mjs"])
        run("types", FRONTEND, ["node_modules/.bin/tsc", "--noEmit"])
        run("build", FRONTEND, ["node_modules/.bin/vite", "build", "--outDir", env["AGENTLAB_PLAN_UI_DIST"]])
        suite("functional", ["tests/test_attribution_plans.py", "tests/test_measure_names.py",
                             *sorted(str(p.relative_to(BACKEND)) for p in (BACKEND / "tests").glob("test_plan_*.py"))])
        # Run this module alone. It exercises the actual configured application database.
        suite("storage", ["tests/live_plan_storage.py"])
        suite("models", ["tests/live_plan_assistant.py", "tests/live_plan_api.py", "tests/live_plan_sectors.py"])
        suite("journeys", ["tests/live_plans_browser.py"])
    scenes = {}
    for scene in ["retail", "subscription", "support"]:
        result = json.loads((out / "browser" / scene / "result.json").read_text())
        calls = result["models"]
        required = ["extract", "create", "revise", "feedback"] if scene == "retail" else ["revise", "feedback"]
        if ([c["mode"] for c in calls] != required or result["originalVersion"] != 1
                or result["versions"] != [3, 2, 1] or not all(
                    c["is_real_llm"] and c["model_name"] == model and c["provider_kind"] == "real"
                    and c["usage"]["calls"] == 1 and c["usage"]["output_tokens"] > 0 for c in calls)):
            raise SystemExit(f"{scene} 模型调用或版本记录不完整")
        scenes[scene] = required
    summary = {"model": model, "passed": counts, "browser_model_calls": scenes,
               "storage": "PostgreSQL" if env.get("AGENTLAB_TEST_DATABASE_URL") else "SQLite"}
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
