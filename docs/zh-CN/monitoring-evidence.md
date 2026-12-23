# 从检查单复核归因

[查看 M06 至 M10 的验收范围和已知限制](monitoring-validation.md)

在「指标监控」选择指标、完整的对象范围和两个期间。先做口径检查，确认分子、分母、扣减、业务日历和独立复算结果，再打开归因。重评会按所选口径建立新运行，保留原报告。没有稳定数据版本时，重评读取当时可访问的数据，后续补录可能改变结果。

每个完成的运行有自己的报告修订、事实包和输入快照。事实包按父对象、维度、成员和算法区分。百分点表示两个百分数的差，正向项可以抵消负向项。不同维度或因子拆解分别对照同一个总变化，不能相加。未分配扣减和剩余项单列。

开发复核可在隔离测试库运行 `python -m pytest tests/test_monitoring_facts.py tests/test_monitoring_check_sheet.py tests/test_diagnosis_handoff.py`。服务端只从授权的报告开始解析。先校验工件在该运行下的归属和内容，再按其中的字段及数组下标定位具体项目。旧报告缺少这一层证据时仅供历史查阅。新报告丢失工件时应先恢复对应版本的本地工件，或发起新检查。

## 判断一句话能否作为依据

- **观察**对应两个期间的读数及其核验状态。只观察时会说明缺口，不能把拆解写成核准的业务解释。
- **贡献与排名**限于同一组闭合结果。以总变化的方向比较，反方向的贡献表示对冲。相同首位会并列。存在未分配项、截断或其余合计时不发布全组排名。
- **同期事件**仅表明在对应窗口和对象上有记录。只有完整检查的范围能支持零命中。现场确认依赖后续人工复核，模型不能代填。

摘要模型可选择有证据的短引用。错误对象、错误单位、错用期间、引用断开时系统使用确定性事实卡。若怀疑模型异常，可选择确定性模式重新检查。用 `python -m pytest tests/test_monitoring_claim_policy.py tests/test_monitoring_bound_summary.py` 复测。

## 在不同入口核对

从归因详情的「逐条核对依据」用回车或空格展开一行。先检查对象、期间、时区和口径，再核对算法与证据项。完整用户能看到本次运行下的快照及项目路径，受限用户只看到允许的摘要。事件未查、覆盖不全与完整查询未命中是三个不同结果。日历版本与来源数据版本分别列出，缺数据版本时无法保证补录后的源数据不变。

简报取前三项，周报按统计期列举观察及异常，不跨日期累加百分点。追问默认使用原检查，允许新增只读探索后才会另存新增引用。重评在原检查之外创建运行，可用原运行编号对照两个版本。现场确认需要复核及证据，指标恢复单独记录。角色、来源授权或字段策略变化后，刷新页面重新校验，原有链接、聊天、任务和下载均须重新授权。报告证据不全时重新检查，不要复制旧报告修补。

`python -m pytest tests/test_monitoring_projection.py tests/test_monitoring_check_sheet_regressions.py` 可复测直接查询、历史、追问、撤权和周报。回退时关闭模型呈现，保留质量阻断和确定性检查。旧排障导出协议保持 v1。

## 历史报告和权限变化

重评后在详情选择「对照原检查」，可以同时看到两次运行的范围、期间、读数和口径。对照时会按当前身份重新读取原报告。当前来源无权访问时停止对照。失效报告不能用于创建跟踪、继续调查或采纳方案。切换身份、角色或用户组后重新加载页面，离开后切回窗口也会重验。

- M06 历史库保留原件。业务页面显示历史提示，可按原规则发起重评。原来的核验条件不完整时重评会阻断。
- 早期 V2 开发版事实包缺少连接版本，无法证明其所属来源时需重新检查。上传批次改变只保留旧版查看能力。换连接、撤销授权、停用来源或者原监控执行人失效时不能继续使用旧结果。
- 新监控版本冻结来源和读取范围。行级规则、字段遮罩或连接改变后，不能再从列表、周报、复核、后台任务或观察历史获取旧范围的数据。版本间读取范围发生冲突时整条跟踪停止展示，避免历史记录跨越权限边界。需要按新的授权重新建立跟踪。
- 新增的调查、案例与推演能力有独立开关。关闭后保留历史版本及审核日志。详见[受控调查](investigations.md)、[复核和经验](monitoring-cases.md)及[条件推演](monitoring-scenarios.md)。

## 复跑公开合成评测

以下命令在配置好项目依赖的隔离测试环境运行。从仓库根目录执行，输出目录必须是新建的临时目录。测试配置会接管应用数据库和数据目录。

```bash
cd backend
unset AGENTLAB_TEST_DATABASE_URL AGENTLAB_DATABASE_URL AGENTLAB_DATABASE_DIRECT_URL AGENTLAB_CHECKPOINT_URL
unset OPENAI_API_KEY OPENAI_BASE_URL ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL
export AGENTLAB_DISABLE_DOTENV=1 AGENTLAB_SCHEDULER=0
export PYTHONPATH="$PWD:$PWD/../packages/harness/src:$PWD/../packages/sdk-py/src"
work=$(mktemp -d)
export MONITORING_SYNTHETIC_PACKET="$work/fixtures"
export MONITORING_BENCHMARK_OUT="$work/comparison.json"
python -m pytest tests/test_monitoring_three_mode_eval.py tests/test_monitoring_projection_scoring.py tests/test_final_summary_scoring.py
python ../scripts/score-monitoring-projections.py "$work/fixtures/candidates.json" "$work/fixtures/references.json" "$work/fixtures/labels.json" > "$work/scores.json"
```

两个行业分别跑确定性、受控辅助、自主、对抗和模型不可用。先封存候选，另一个会话读取同一身份的正式结果，再由单独进程评分。评分器核对正文和每条声明，身份、修订、统计截止、确认记录和费用也需要一致。查询快照、业务来源请求、模型调用是不同的计数。缺失报价或未完成的模型请求标成未知。没有适用题目时比率为空。评分程序对缺答、错答或多余运行返回非零退出码。

这是公开回归集。独立盲测时，按客户、对象族和时间划分题目，同一事件的修订放在同一组。冻结授权、统计截止、口径、受管模型、日历、提示、预算和输入快照。执行环境仅加载题目及允许数据。审核人员另行保管登记表、答案、反例和确认标签。收齐所有候选和授权视图后，在无业务库连接的独立环境计算分数。开放式原因交由现场人员复核，保留分歧与缺失项。替身结果不能作为真实模型、真实成本或现场效果数据。

浏览器回归先构建前端，将 `AGENTLAB_EVIDENCE_DIST` 指向构建目录的绝对路径，运行 `python -m pytest tests/test_monitoring_evidence_browser.py`。覆盖旧版最小报告、逐条展开、正文与评分器逐字比对、重评和撤权清屏。

## 从 M06 试用版演练升级

仅使用测试库。在仓库根目录将 `git archive e01852fc backend packages` 解包到新的临时目录，设置 `MONITORING_M06_TREE` 为其绝对路径。在上述隔离测试环境的 backend 目录运行 `python -m pytest tests/monitoring_upgrade_check.py -s`。安装了本地 PostgreSQL 16 测试镜像时，另用 `bash ../scripts/test-postgres.sh tests/monitoring_upgrade_check.py -s`。该演练分别用旧程序新建合成库、用新程序升级并重评、在另一个进程重启复读。检查八张新增表、原件内容、两次运行的对应关系和报告总数。真实实例的升级与回退需要同一时间点的库、工件、配置副本，先在独立目标恢复验证。

## 周报的统计范围

选择「近 7 期」时，持续监控按有记录的最近七个不同统计期汇总。缺数保留为质量问题，不用更早的读数填空。对比均值取前七期同一对象的有效读数。单次检查按近七天的封存时间列出。跨期未闭环的异常仍会提示，现场确认后尚未恢复的异常也会保留。已恢复和已确认是两个独立状态。

通过接口复查指定区间时，同时传入 `start_period` 和 `end_period`，如 `GET /api/monitoring/reports/weekly?start_period=2026-11-23&end_period=2026-11-30`。两端日期都包含，最多 90 天，此时忽略 `days`。单次检查按目标日期筛选，持续监控的事件按最近统计期归入区间，复核状态为当前状态。切换跟踪版本后，有效观察只统计当前版本。追加 `&format=markdown` 可下载相同范围的报告。
