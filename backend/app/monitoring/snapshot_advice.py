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
