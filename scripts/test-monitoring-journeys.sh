#!/usr/bin/env bash
# 与 CI 共用。先安装 backend/requirements.lock 和工作区 pnpm-lock.yaml 的依赖。
# PYTHON=/path/to/python CHROME_BIN=/path/to/chrome scripts/test-monitoring-journeys.sh
# AGENTLAB_JOURNEYS_OUT 可指定输出父目录。每次创建独立目录，保留构建、截图与 JUnit 报告。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PY="${PYTHON:-python}"
if (( $# )); then echo "此脚本始终执行全部监控浏览器用例，不接受筛选参数" >&2; exit 2; fi
for bin in "$PY" node; do
  command -v "$bin" >/dev/null || { echo "缺少可执行程序 $bin" >&2; exit 1; }
done

# 旧版场景脚本读取 CHROME_BIN，其他脚本通过 resolveChrome 读取 CHROME_PATH。
chrome="${CHROME_BIN:-${CHROME_PATH:-}}"
if [[ -z "$chrome" ]]; then
  chrome="$(node --input-type=module -e "import {resolveChrome} from './scripts/lib/env.mjs'; console.log(resolveChrome())")"
fi
if [[ ! -f "$chrome" || ! -x "$chrome" ]]; then
  echo "找不到可执行的 Chrome，请设置 CHROME_BIN 为浏览器绝对路径，当前值为 $chrome" >&2
  exit 1
fi
export CHROME_BIN="$chrome" CHROME_PATH="$chrome"
node --input-type=module -e "import './frontend/node_modules/playwright-core/index.mjs'"

parent="${AGENTLAB_JOURNEYS_OUT:-${RUNNER_TEMP:-${TMPDIR:-/tmp}}}"
mkdir -p "$parent"
run="$(mktemp -d "$(cd "$parent" && pwd)/monitoring-journeys.XXXXXXXX")"
dist="$run/dist"
reports="$run/results"
mkdir "$reports"
echo "监控浏览器验收目录 $run"

# 只使用已安装的工具，避免 pnpm run 在本地自动改装工作区依赖。
(
  cd frontend
  ./node_modules/.bin/tsc --noEmit
  ./node_modules/.bin/vite build --outDir "$dist"
)
[[ -s "$dist/index.html" ]] || { echo "本次构建缺少 $dist/index.html" >&2; exit 1; }

export AGENTLAB_MODELING_DIST="$dist" AGENTLAB_MODELING_OUT="$reports/modeling"
export AGENTLAB_WEEKLY_DIST="$dist" AGENTLAB_WEEKLY_OUT="$reports/weekly"
export AGENTLAB_INVESTIGATION_DIST="$dist" AGENTLAB_INVESTIGATION_OUT="$reports/investigations"
export AGENTLAB_SCENARIO_DIST="$dist" AGENTLAB_SCENARIO_OUT="$reports/scenarios"
export AGENTLAB_CASES_BROWSER_DIST="$dist" AGENTLAB_CASES_BROWSER_OUT="$reports/cases"
export AGENTLAB_EVIDENCE_DIST="$dist" AGENTLAB_EVIDENCE_OUT="$reports/evidence"

# tests/conftest.py 负责临时应用库及本地身份。避免宿主机的测试筛选、并行参数或外部测试库介入。
unset PYTEST_ADDOPTS AGENTLAB_TEST_DATABASE_URL
export AGENTLAB_SCHEDULER=0 AGENTLAB_DISABLE_DOTENV=1
cd backend
"$PY" -m pytest -o addopts= -v --tb=short -rs --junitxml="$reports/junit.xml" \
  tests/test_modeling_sources_browser.py tests/test_domain_ui_browser.py \
  tests/test_modeling_metric_target.py::test_card_to_model_and_watch_in_browser \
  tests/test_watch_roster_browser.py tests/test_watch_list_browser.py::test_watch_list_in_browser \
  tests/test_watch_maintenance.py::test_watch_maintenance_browser \
  tests/test_definition_requests_browser.py::test_business_request_in_browser \
  tests/test_chat_dialogue_browser.py tests/test_chat_answer_definitions_browser.py \
  tests/test_chat_watch_question_browser.py tests/test_chat_attribution_objects.py::test_reader_opens_existing_answer_and_runs_bound_comparison \
  tests/test_chat_actions_browser.py::test_chat_task_handoff \
  tests/test_object_lookup_browser.py tests/test_dashboard_questions_browser.py \
  tests/test_plan_definition.py::test_plan_entry_choice_in_browser \
  tests/test_work_page_browser.py::test_role_work_page_in_browser \
  tests/test_metric_tree_browser.py tests/test_metric_directory_browser.py tests/test_definition_watch_trial_browser.py \
  tests/test_definition_guide.py::test_reader_compares_definitions_in_browser \
  tests/test_investigations_browser.py tests/test_monitoring_*_browser.py

# pytest 默认将跳过视为成功。再验证本次运行各关键路径的输出，防止改名、删除或少收集一个参数组仍然通过。
"$PY" - "$reports" <<'PY'
from pathlib import Path
import sys
from xml.etree import ElementTree

root = Path(sys.argv[1])
tests = ElementTree.parse(root / "junit.xml").findall(".//testcase")
if not tests:
    raise SystemExit("没有执行监控浏览器验收")
skipped = [test.get("name") for test in tests if test.find("skipped") is not None]
if skipped:
    raise SystemExit(f"监控浏览器验收存在跳过项 {skipped}")
required = [
    *(f"modeling/{journey}/{label}/{view}.png"
      for label in ("工厂", "门店", "网点")
      for journey, views in {
          "question-state": ("action", "changed", "restored"),
          "question-attribution": ("scope", "comparison"),
          "watch-question": ("answer", "selection", "preview", "saved"),
          "answer-definitions": ("suggestion", "review", "undo"),
      }.items() for view in views),
    *(f"modeling/dashboard-questions/{label}/{view}.png"
      for label in ("工厂", "门店", "网点") for view in ("inline", "choice", "answer")),
    *(f"modeling/object-lookup/{view}.png" for view in ("choice", "plant", "line", "direct")),
    "modeling/modeling.json",
    "modeling/onboarding.png",
    "modeling/synced.png",
    "modeling/retail/result.json",
    "modeling/subscriptions/result.json",
    "modeling/support/result.json",
    *(f"modeling/{industry}/{view}.png"
      for industry in ("retail", "subscriptions", "support")
      for view in ("definition", "compare", "mobile", "modeling-watch", "modeling-review",
                   "modeling-review-mobile", "publish-impact", "saved-changes", "watch-questions",
                   "watch-mobile", "watch-recipients", "version-comparison")),
    *(f"modeling/directory/{industry}/{file}"
      for industry in ("retail", "subscriptions", "support")
      for file in ("directory.png", "assessment.png", "review.png", "source.png", "watch.png", "watch-draft.png", "result.json")),
    *(f"modeling/tree/{industry}/{view}.png"
      for industry in ("retail", "subscriptions", "support")
      for view in ("management", "trial", "small-management", "directory", "shared", "mobile")),
    *(f"modeling/uses/{industry}/{file}"
      for industry in ("retail", "subscriptions", "support")
      for file in ("reader.png", "editor.png")),
    *(f"modeling/effects/{industry}/trial.png"
      for industry in ("retail", "subscriptions", "support")),
    *(f"modeling/work/{industry}/{file}"
      for industry in ("retail", "subscriptions", "support")
      for file in ("daily.png", "professional.png", "management.png", "partial.png", "result.json")),
    *(f"modeling/maintenance/{industry}/{file}"
      for industry in ("retail", "subscriptions", "support")
      for file in ("preview.png", "saved.png", "restored.png", "defaults.png", "result.json")),
    *(f"modeling/requests/{industry}/{file}"
      for industry in ("retail", "subscriptions", "support")
      for file in ("request.png", "review.png", "execution.png", "recovery.png", "result.json")),
    *(f"modeling/watch-roster/{industry}/{view}.png"
      for industry in ("retail", "subscriptions", "support")
      for view in ("roster", "changed")),
    *(f"modeling/watch-list/{industry}/{view}.png"
      for industry in ("retail", "subscriptions", "support")
      for view in ("older-watch", "no-metrics", "retry-metrics", "retry-health", "pending-period", "admin-selection")),
    *(f"modeling/actions/{industry}/{file}"
      for industry in ("retail", "subscriptions", "support")
      for file in ("scope-check.png", "choose.png", "owner.png", "disable.png", "delete.png", "modeling.png",
                   "watch.png", "adjust.png", "plan.png", "result.json")),
    *(f"modeling/plans/{industry}/{view}.png"
      for industry in ("retail", "subscription", "support")
      for view in ("choices", "edit")),
    "weekly/weekly.md",
    "weekly/retry.png",
    "weekly/continued.png",
    "investigations/browser.json",
    "investigations/builder/browser.json",
    "scenarios/mfg8/receipt.json",
    "scenarios/logistics/receipt.json",
    "scenarios/mfg_scrap8/deduction.png",
    "cases/review-browser.json",
    "evidence/display.json",
]
missing = [p for p in required if not (root / p).is_file() or not (root / p).stat().st_size]
if missing:
    raise SystemExit(f"本次验收缺少输出 {missing}")
print(f"监控专项通过 {len(tests)} 项，无跳过，已核对 {len(required)} 份浏览器产物")
PY
