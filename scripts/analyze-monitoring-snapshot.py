#!/usr/bin/env python3
"""离线读取一份或两份 AgentLab 运行状态。只需 Python 3.9+ 标准库。"""
import json
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

# The following block mirrors backend/app/monitoring/snapshot_advice.py.
# Test parity as part of the release. Keep this file independently copyable.
"""Fixed interpretation of support snapshots. Kept independent of application imports."""
# stage, disposition, title, next step. Never interpolate report data into prose.
RULES = {
    "no_tracking": ("watch", "inactive", "当前没有自动跟踪任务", "检查草稿、暂停状态和生效版本。"),
    "tracking": ("watch", "observed", "当前有静默或启用任务", "打开指标跟踪核对版本与排期。"),
    "watch_errors": ("watch", "attention", "当前任务仍有错误记录", "查看本机任务详情中的最后一次错误。"),
    "scheduler_off": ("schedule", "inactive", "此实例调度配置已关闭", "核对是否由独立进程负责调度。"),
    "overdue": ("schedule", "attention", "当前排期已逾期超过五分钟", "核对时间、时区、排期和进程，配置无法证明进程存活。"),
    "no_scheduled": ("schedule", "unknown", "样本没有定时执行记录", "查看排期及服务日志，手动检查不能证明调度正在运行。"),
    "scheduled": ("schedule", "observed", "有定时观察", "核对各任务最近执行时间。"),
    "manual": ("schedule", "observed", "有手动检查", "对比定时检查的时间和范围。"),
    "data_event": ("schedule", "observed", "有数据变更触发的观察", "核对变更时间和补传期。"),
    "gap_backfill": ("schedule", "observed", "有缺口补齐", "查看是否已覆盖遗漏期间。"),
    "cascade_reeval": ("schedule", "observed", "有后续期间重算", "查看修订链和连续期数。"),
    "no_samples": ("coverage", "unknown", "没有有效观察样本", "扩大窗口或查看任务是否已生效。"),
    "no_reports": ("coverage", "unknown", "没有诊断报告样本", "正常观察可能无需归因，核对检查单和触发条件。"),
    "obs_truncated": ("coverage", "unknown", "观察仅覆盖最近一千条", "缩短窗口再导出。"),
    "reports_truncated": ("coverage", "unknown", "报告仅覆盖最近二十次运行", "缩短窗口，手动与重评报告也计入样本。"),
    "unreadable": ("coverage", "unknown", "本机报告不可读", "检查本机工件是否完整。"),
    "size_limit": ("coverage", "unknown", "报告超过四 MiB 读取上限", "在本机打开原始运行核对。"),
    "unknown_state": ("coverage", "unknown", "存在未识别的状态", "对照当前版本查看原始记录。"),
    "conflicts": ("coverage", "attention", "同一范围及期间存在重复有效观察", "核对修订链，暂缓使用聚合数下结论。"),
    "source_unavailable": ("source", "attention", "来源不可用", "现场核对只读连接，不能据此判断 VPN 原因。请勿回传凭据。"),
    "permission_revoked": ("source", "attention", "观察被权限阻断", "核对执行账号及范围授权。"),
    "prior_blocks": ("source", "observed", "历史来源或权限阻断已被替代", "核对同一任务的修订链，替代本身不能证明恢复。"),
    "linked_success": ("source", "observed", "同一期阻断后有直接关联的成功重查", "只说明对应期间可重新读取，不代表全实例恢复。"),
    "normal": ("quality", "observed", "有正常观察", "仅代表此窗口内的有效样本。"),
    "missing_data": ("quality", "attention", "统计期缺数", "核对业务日和补传进度。"),
    "delayed_data": ("quality", "attention", "数据延迟", "核对结算时间与延迟容忍值。"),
    "data_quality_blocked": ("quality", "attention", "观察核验受阻", "核对期间覆盖、分母、明细及独立复算口径。"),
    "insufficient_history": ("quality", "unknown", "历史不足", "检查基准窗口与可比期间。"),
    "report_blocked": ("quality", "attention", "检查单质量门禁未通过", "查阅原检查单中的阻断项，暂缓量化归因。"),
    "verified": ("quality", "observed", "有独立核验记录", "按报告核对核验范围。"),
    "verification_unknown": ("quality", "unknown", "缺少独立核验字段", "回到原检查单核对字段及版本。"),
    "not_verified": ("quality", "unknown", "报告未独立核验", "仅作观察，先补充独立复算依据。"),
    "retried": ("diagnosis", "attention", "有多次尝试", "检查超时、租约和重试记录。"),
    "failed": ("diagnosis", "attention", "诊断执行失败或等待重试", "核对本机服务及最近失败记录。"),
    "report_failed": ("diagnosis", "attention", "报告记录失败", "核对原运行的停止阶段。"),
    "check_only": ("diagnosis", "observed", "仅执行检查", "需要调查时从原检查单发起。"),
    "budget_limited": ("diagnosis", "attention", "取证预算不足", "检查核验、查询与模型调用上限。"),
    "budget_stop": ("diagnosis", "attention", "有调查步骤达到预算上限", "查看停止阶段及已覆盖证据。"),
    "factors_closed": ("evidence", "observed", "因子已闭合", "查看分解路径。"),
    "factors_missing": ("evidence", "unknown", "缺少确认的因子关系", "核对业务建模中的关系和公式。"),
    "factors_restricted": ("evidence", "unknown", "因子范围受限或不明确", "检查对象范围、授权及汇总关系。"),
    "factors_unclosed": ("evidence", "attention", "因子未闭合", "检查缺失值、对冲与残差，不能确认原因。"),
    "factors_not_run": ("evidence", "inactive", "未执行因子分解", "核对检查模式与门禁。"),
    "factors_unknown": ("evidence", "unknown", "缺少因子核验记录", "查看原运行。"),
    "events_unknown": ("evidence", "unknown", "缺少事件覆盖证明", "核对查询窗口和通道，不能断言无事件。"),
    "events_incomplete": ("evidence", "attention", "事件证据不完整", "检查过滤规则、缺失通道和截断。"),
    "events_no_hits": ("evidence", "observed", "已覆盖的事件窗口内未命中", "仅限本次已核查窗口。"),
    "events_not_run": ("evidence", "inactive", "未执行事件核查", "核对事件绑定及取证层级。"),
    "events_observed": ("evidence", "observed", "有同期事件记录", "请现场核实关联，不能直接确认原因。"),
    "deterministic": ("model", "observed", "主动采用确定性模式", "无需模型，核对预算与模式。"),
    "assisted_plan": ("model", "observed", "有辅助规划记录", "核对规划步骤及实际调用记录。"),
    "autonomous_plan": ("model", "observed", "有自主规划记录", "核对调查步骤及预算。"),
    "controlled_model": ("model", "observed", "使用受控测试替身", "不能据此判断实际模型可用性。"),
    "real_call_recorded": ("model", "observed", "报告记录过已完成的真实模型调用", "历史调用不能证明当前可用。"),
    "model_offline": ("model", "attention", "模型离线", "在本机检查模型服务。"),
    "model_unconfigured": ("model", "inactive", "未配置真实模型", "如需模型辅助，请在现场检查配置。"),
    "model_unknown": ("model", "unknown", "无充分的模型调用证据", "不要据此推断模型服务状态。"),
    "planner_fallback": ("model", "attention", "规划已回退至确定性路径", "核对规划器和本地服务。"),
    "narrative_fallback": ("model", "attention", "摘要已回退至事实卡", "查看原报告的校验提示。"),
}


def findings(doc):
    current, obs, runtime = doc["current"], doc["observations"], doc["runtime"]
    ext = doc.get("diagnostics", {})
    results = []

    def add(reason, count, always=False):
        if count or always:
            stage, status, _, _ = RULES[reason]
            results.append(dict(stage=stage, status=status, reason=reason, count=count))

    active = sum(current["watches"].get(k, 0) for k in ("shadow", "active"))
    add("tracking" if active else "no_tracking", active, True)
    add("watch_errors", sum(current["watch_errors"].values()))
    add("overdue", current["overdue_by_5m"])
    if not runtime["scheduler_configured"]:
        add("scheduler_off", 0, True)
    if active and not obs["trigger"].get("scheduled"):
        add("no_scheduled", 0, True)
    for key in ("scheduled", "manual", "gap_backfill", "cascade_reeval"):
        add(key, obs["trigger"].get(key, 0))
    add("data_event", obs["trigger"].get("event", 0) + obs["trigger"].get("data_event", 0))
    for key in ("source_unavailable", "permission_revoked", "missing_data", "delayed_data",
                "data_quality_blocked", "insufficient_history", "normal"):
        add(key, obs["gate"].get(key, 0))
    add("failed", sum(obs["diagnosis"].get(k, 0) for k in ("failed", "retryable")))
    add("retried", obs["retried"])
    for key in ("prior_blocks", "linked_success", "conflicts"):
        add(key, ext.get("history", {}).get(key, 0))
    for key in sorted(ext.get("report_signals", {})):
        add(key, ext["report_signals"][key])
    if not obs["count"]:
        add("no_samples", 0, True)
    if not doc["recent_reports"]:
        add("no_reports", 0, True)
    if obs["truncated"]:
        add("obs_truncated", obs["count"])
    if doc["reports_truncated"]:
        add("reports_truncated", len(doc["recent_reports"]))
    add("unknown_state", sum(section.get("other", 0) for section in (
        current["watches"], current["incidents"], current["candidate_checks"], obs["gate"], obs["diagnosis"], obs["trigger"]
    )))
    order = ("attention", "unknown", "inactive", "observed")
    return sorted(results, key=lambda row: order.index(row["status"]))


def require(condition):
    if not condition:
        raise ValueError("invalid snapshot")


def fields(obj, names, *, optional=()):
    keys = set(names.split())
    require(isinstance(obj, dict) and keys <= obj.keys() and obj.keys() <= keys.union(optional))


def count(value, cap=10**12):
    require(type(value) is int and 0 <= value <= cap)
    return value


def counts(values, names, cap=10**12):
    require(isinstance(values, dict) and values.keys() <= set(names.split()))
    return sum(count(n, cap) for n in values.values())


def flags(*values):
    require(all(type(v) is bool for v in values))


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def read_snapshot(name):
    path = Path(name)
    require(stat.S_ISREG(path.lstat().st_mode))
    with path.open("rb") as f:
        raw = f.read(256 * 1024 + 1)
    require(len(raw) <= 256 * 1024)
    doc = json.loads(raw.decode("utf8"), object_pairs_hook=unique)
    fields(doc, "format generated_at_utc window_days runtime current observations recent_reports reports_truncated",
           optional=("diagnostics",))
    require(doc["format"] == "agentlab.monitoring.v1" and count(doc["window_days"], 30))
    stamp = doc["generated_at_utc"]
    require(isinstance(stamp, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)", stamp))
    when = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone.utc)
    rt, curr, obs = doc["runtime"], doc["current"], doc["observations"]
    fields(rt, "backend_fingerprint schema_fingerprint application_db scheduler_configured")
    for key in ("backend_fingerprint", "schema_fingerprint"):
        require(re.fullmatch("[a-f0-9]{12}", rt[key]))
    require(rt["application_db"] in ("sqlite", "postgresql", "other"))
    fields(curr, "watches overdue_by_5m watch_errors incidents candidate_checks open_questions")
    counts(curr["watches"], "draft shadow active paused archived other")
    errors = "none timeout access connection definition other"
    counts(curr["watch_errors"], errors)
    counts(curr["incidents"], "detected ongoing escalated pending_review confirmed rejected recovered reopened closed retracted other")
    counts(curr["candidate_checks"], "verified verified_restricted failed unverified blocked pending other")
    count(curr["open_questions"])
    count(curr["overdue_by_5m"])
    fields(obs, "count truncated gate diagnosis trigger retried errors")
    flags(rt["scheduler_configured"], obs["truncated"], doc["reports_truncated"])
    n = count(obs["count"], 1000)
    count(obs["retried"], n)
    require(counts(obs["errors"], errors, n) <= n)
    for key, codes in [
        ("gate", "normal warning breached recovered insufficient_history data_quality_blocked missing_data delayed_data permission_revoked source_unavailable other"),
        ("diagnosis", "not_needed pending claimed running completed failed retryable skipped_budget skipped_quality other"),
        ("trigger", "scheduled manual event data_event gap_backfill cascade_reeval other"),
    ]:
        require(counts(obs[key], codes, n) == n)
    reports = doc["recent_reports"]
    require(isinstance(reports, list) and len(reports) <= 20)
    for row in reports:
        if row.get("status") in ("unreadable", "size_limit"):
            fields(row, "status")
            continue
        fields(row, "status independently_verified factor factor_closed event_count incomplete_trace_count planner real_model reevaluated",
               optional=("incomplete_event_evidence_count",))
        require(row["status"] in ("completed", "failed", "blocked_by_data_quality", "other"))
        require(row["factor"] in "closed missing_factor_values factor_scope_unverified factor_scope_ambiguous_parent factor_scope_restricted factor_rollup_restricted no_factor_links not_applicable unclosed other".split())
        require(row["planner"] in ("deterministic", "autonomous", "ai_assisted", "other"))
        count(row["incomplete_trace_count"], count(row["event_count"]))
        count(row.get("incomplete_event_evidence_count", 0))
        flags(row["factor_closed"], row["independently_verified"], row["real_model"], row["reevaluated"])
    if "diagnostics" in doc:
        ext = doc["diagnostics"]
        fields(ext, "rules_version scope window login_enabled history report_signals findings")
        require(count(ext["rules_version"], 1) == 1 and ext["scope"] == "instance" and ext["window"] == "utc_closed")
        flags(ext["login_enabled"])
        history = ext["history"]
        fields(history, "prior_blocks linked_success conflicts")
        count(history["linked_success"], count(history["prior_blocks"]))
        count(history["conflicts"])
        names = " ".join(list(RULES)[list(RULES).index("report_blocked"):]) + " unreadable size_limit"
        counts(ext["report_signals"], names, len(reports))
        require(isinstance(ext["findings"], list) and len(ext["findings"]) <= len(RULES))
        for row in ext["findings"]:
            count(row["count"], 10**14)
        require(ext["findings"] == findings(doc))
    return doc, when


def render(doc, when):
    print(f"全实例 · UTC {when.isoformat()} 截止 · 最近 {doc['window_days']} 天（含起止时刻）")
    print(f"有效观察样本 {doc['observations']['count']} 条，报告样本 {len(doc['recent_reports'])} 份。两类样本独立统计。")
    if "diagnostics" not in doc:
        print("旧版快照缺少核验依据。无法判断历史恢复、模型调用或事件覆盖。")
    elif not doc["diagnostics"]["login_enabled"]:
        print("导出时登录已关闭，任何能访问实例的人都能查看统计。建议仅本机访问。")
    for item in findings(doc):
        _, status, title, action = RULES[item["reason"]]
        state = {"attention": "需检查", "observed": "有记录", "unknown": "证据不足", "inactive": "未启用或未运行"}[status]
        print(f"【{state}】{title}（{item['count']}）。{action}")
    print("只解释已覆盖的样本，不能证明系统整体健康。统计也可能敏感，请仅在授权范围内使用。")


def compare(first, second):
    a, start = first
    b, end = second
    compatible = (
        start < end and a["window_days"] == b["window_days"]
        and "diagnostics" in a and "diagnostics" in b
        and all(a["runtime"][k] == b["runtime"][k] for k in ("backend_fingerprint", "schema_fingerprint", "application_db"))
        and all(not (d["observations"]["truncated"] or d["reports_truncated"]
                     or d["diagnostics"]["history"]["conflicts"]
                     or any(x.get("status") in ("unreadable", "size_limit") for x in d["recent_reports"])) for d in (a, b))
    )
    if not compatible:
        print("不可直接比较。请核对生成顺序、窗口、版本、范围、覆盖和冲突。")
        return
    print("同口径匿名计数对照，无法确认两份文件来自同一实例。计数差异不能证明特定任务已恢复。")
    for key, label in [("source_unavailable", "来源阻断"), ("permission_revoked", "权限阻断"),
                       ("data_quality_blocked", "质量阻断")]:
        print(f"{label} {a['observations']['gate'].get(key,0)} → {b['observations']['gate'].get(key,0)}")


def main(args):
    if args in (["-h"], ["--help"]):
        print("python3 analyze-monitoring-snapshot.py 运行状态.json [稍后导出的运行状态.json]  # 本机只读，单份上限 256 KiB")
        return 0
    try:
        require(len(args) in (1, 2))
        snapshots = [read_snapshot(arg) for arg in args]
    except (OSError, ValueError, TypeError, RecursionError, KeyError, AttributeError, OverflowError):
        print("无法解读。请检查文件是否完整、格式是否兼容、大小是否超过 256 KiB。", file=sys.stderr)
        return 2
    for snap in snapshots:
        render(*snap)
    if len(snapshots) == 2:
        compare(*snapshots)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
