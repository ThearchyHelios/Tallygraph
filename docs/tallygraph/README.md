# TallyGraph 1.0 统一开发基线

[打开本地 HTML 总览，可从 19 项裁决跳转到各卷条款](index.html)

**已确立 · 2026 年 12 月 24 日 · feat/TSM1.0**　业务定义、执行与归因共用 19 项裁决、10 类操作和 8 个交付阶段。基线固定开发契约及交付条件。具体能力在相应阶段完成并满足条件后开放。

工程起点为 `main@e388d9c2`。能力取舍参考 `feat/business-operations@b025838e`。评审引用的原稿为 `6ba1b4b9`，仅用于追溯裁决前的差异和原始行号。

## 当前开发依据

**第一阶段首次验收未通过，修正后待复验。** [验收修正记录](core/phase-1-corrections.md) · [复验运行证据](core/phase-1-correction-evidence.json)

[首次交付与自审记录](core/phase-1-delivery.md) · [隔离环境的运行证据摘录](core/phase-1-evidence.json)

**已批准的核心纠偏**以[核心技术设计与重构实施方案](core/implementation.md)与[核心架构复审](core/review.md)为准。两份文档保留评审时的措辞，引用按受审版本定位。本阶段从 `70a19e98` 开始，实施技术方案 7.1–7.3 的五个增量。完成后须独立评审再进入第二阶段。

冲突处按新技术决策执行。范围按求值实例传播，业务覆盖由独立材料核对，AI 只提议，证据逐条裁决，旧格式不补认新证明。旧路线图、归档 HTML 与压缩包保留历史含义。以下未冲突的约定继续适用。

## 原开发依据

- **业务契约**以本文索引的三套 Markdown 规范及手册为准。涉及多个模块的共同要求按 R01–R19 解读。各卷的第 15 章使用同一份联合阶段表，并列出本模块的责任、依赖与回退办法。
- **联合裁决**见[评审记录与裁决正文](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.md)。第 2 章记录原稿差异与已生效规则，第 4 章按 C01–C10 分工，第 5–9 章约定调用顺序、交接材料、数学处理、授权及出具。
- **实施安排**见[能力取舍与实施路线](joint-review-1.0/TallyGraph-Implementation-Roadmap-1.0.md)。第 11–12 章定位 main 和原业务分支，第 13–14 章规定联合分期及迁移，第 15 章给出首批八项工程变更和各项准入责任。旧阶段编号只用于历史对照。

[打开联合裁决与实施路线 HTML](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html) · [首批工程任务](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#s15) · [联合资料包 ZIP](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.zip)

## 三套规范

| 顺序 | 要解决的问题 | 主规范与配套手册 | 离线阅读 |
|---|---|---|---|
| 1 · TSM | 一个业务量是什么，允许怎样比较，哪些证据能支持进一步分析 | [语义模型](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.md) · [建模手册](../../outputs/tallygraph-semantic-model-1.0/TSM-1.0-Design-Workbook.md) | [合订 HTML](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html) · [ZIP](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.zip) |
| 2 · TSE | 如何把业务请求编译为获准的执行，保存原始观测及可用构成 | [语义执行引擎](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.md) · [编译适配与执行](../../outputs/tallygraph-semantic-engine-1.0/TSE-1.0-Adapters-and-Execution.md) | [合订 HTML](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html) · [ZIP](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.zip) |
| 3 · TAE | 如何从同一笔差额生成计划、核算贡献、调查竞争解释和复核结论 | [归因分析引擎](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.md) · [适配与调查手册](../../outputs/tallygraph-attribution-engine-1.0/TAE-1.0-Adapters-and-Investigation.md) | [合订 HTML](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html) · [ZIP](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.zip) |

Markdown 是可审阅的正文。HTML 把各自的两本合订，包含图解和章节导航，可下载后在浏览器中打开。每个 ZIP 都含对应的两份 Markdown 和一份 HTML。后续改动正文时同步更新配套阅读件。

## R01–R19 跨模块对照

点击编号查看原稿分歧和统一裁决。点击模块名直接打开该卷的对应条款。跳转使用仓库内的 HTML，可从本地总览进入。最后一列标出首次需要落实或继续扩展的阶段，全部裁决自本基线起生效。

| 裁决 | 统一约定 | 对应条款 | 工程节点 |
|---|---|---|---|
| [R01](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R01) 标量比较 | 两端原值、业务身份、范围、期间、单位与可比依据齐全即可比较。分解另核构成。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R01) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R01) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R01) | S2 |
| [R02](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R02) 参照类型 | 实际观测、批准目标、统计基线、预测与情景各有依据。不能给目标伪造查询格。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R02) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R02) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R02) | S2 |
| [R03](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R03) 调查起点 | 差额分析必须绑定比较。单点调查可始于观测或受权对象及时窗，无需贡献行。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R03) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R03) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R03) | S5b |
| [R04](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R04) 成员进退 | 合法进退默认按中点法全入结构，标签不重复计数。进退单列需独立方法版本。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R04) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R04) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R04) | S3 |
| [R05](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R05) 首问顺序 | 宿主在 TSE 逻辑绑定后、物理规划前，向 TAE 请求只读的 `requirements`。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R05) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R05) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R05) | S1 |
| [R06](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R06) 能力判定 | TSM 定条件，TSE 记实证，TAE 判方法和声明，宿主决定交付。逐项保留未知与依据。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R06) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R06) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R06) | S1 起 |
| [R07](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R07) 取证类型 | 同版构成补充、调查取证、重述使用不同的时间与版本约束，分别记录动作。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R07) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R07) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R07) | S2 起 |
| [R08](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R08) 动作归属 | 宿主统一控制审批、额度、派发、租约、重试与清算。TAE 与 TSE 提供需求及实际消耗。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R08) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R08) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R08) | S2 起 |
| [R09](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R09) 父量证明 | 保留原报、同源重构和独立对照的区别。单看合计不能证明计入身份与完整覆盖。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R09) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R09) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R09) | S3 |
| [R10](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R10) 更正与投影 | 在不可变修订上追加更正，按依赖定位受影响的声明，固定实际交付的点集与投影。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R10) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R10) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R10) | S2 起 |
| [R11](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R11) 原生发布 | 按具体批准事件、工作流版、清单和输出定位。同版重发不改变历史依据。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R11) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R11) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R11) | S1–S2 |
| [R12](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R12) 精确读权 | 锁定各来源运行、执行尝试、工件及坐标。逐来源、逐用途复权，不按相同内容回退。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R12) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R12) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R12) | S2 |
| [R13](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R13) 两层封存 | 观测提交后限图内受控使用。运行成功、终态封存且复权后才可正式跨运行引用或交付。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R13) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R13) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R13) | S2、S6 |
| [R14](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R14) 报告分级 | 先约束每条声明，再按宿主必需项、期望项与验证结果完整出具、降档或暂缓。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R14) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R14) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R14) | S2 起 |
| [R15](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R15) 日历与计算 | 用业务日历对齐期间，以规范状态求值。旧行偏移和汇总路径须先证明等价。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R15) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R15) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R15) | S1–S2 |
| [R16](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R16) 跨版方法 | 两格同规则重述、历史三格顺序法和四格对称分摊各自命名，保留身份及适用域。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R16) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R16) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R16) | S2 识别断点，S7 完整交付 |
| [R17](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R17) 原版复算 | 冻结方法制品、依赖、原输入、参数、精度与必要轨迹，连同证据和限制逐项复核。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R17) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R17) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R17) | S3 起 |
| [R18](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R18) 修订链权限 | 使用获准的有效事实视图，或证明本次授权域覆盖必要修订，否则停止该路径。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R18) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R18) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R18) | S1–S2 |
| [R19](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#R19) 材料留存 | 宿主管理依赖保留和到期。分别判定是否可以回看原值、用已存状态复算、按原版重取数据。 | [TSM](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html#R19) · [TSE](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html#R19) · [TAE](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html#R19) | S2 |

## S0–S7 开发与交付

| 交付阶段 | 可验证的业务结果 |
|---|---|
| [S0 联合契约](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#stage-S0) | 各方对同一输出给出相同的身份、必要材料、可用操作和拒绝依据 |
| [S1 定义与只读计划](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#stage-S1) | 不读业务行即可解释角色、时间、条件去向、所需构成和候选实现 |
| [S2 原报与单笔比较](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#stage-S2) | 从原格可核对读数。实际变化与目标缺口各自成立，口径断点不混比 |
| [S3 单源确定性分解](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#stage-S3) | C05、C06 可逐行复算。缺报不能按进退处理，分区不全时保留合法总差 |
| [S4 多事实与公式](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#stage-S4) | 同版补证可追溯。工厂场景按线用 C06、按公式用 C07 独立核算，原生日报只保留获准能力 |
| [S5 多维与调查](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#stage-S5) | 重叠可复核，调查可保留冲突或未知。单点核查无需先有完整分解 |
| [S6 产品与运行迁移](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#stage-S6) | 问数、应用、画布、监控和报告共用同一组引用。受权旧稿可查，回退不重复外发 |
| [S7 跨版与扩展](joint-review-1.0/TallyGraph-Joint-Architecture-Review-1.0.html#stage-S7) | C10 区分两格重述和四格分摊。第二客户重新绑定，外部适配可独立关闭 |

首批从一项可加量、一项比率和一项固定工作流标量开始。S0–S4 是工厂场景的主路径。S5a 多维排查和 S5b 调查遵循各自前提。S6 的读取、动作和更正基础提前建设，监控按业务窗口移交。S7 按实际需要并行，S2 就要识别跨版断点。

## 从同一个问题读通三个模块

1050 工厂的 TEEP 比上周同日下降 10 个百分点，本期比目标低 4 个百分点。两条线各自的效率都上升，现场应该先查什么？

| 业务问题 | 到哪里看 | 基线规定 |
|---|---|---|
| 哪两个数能比 | TSM 手册的 K1、K2，TSE 第 14 章，TAE 第 2 章 | 实际变化与目标缺口分别固定。没有分项目标时，缺口只能核对总数 |
| 每个数从哪来 | TSM 的 F1–F3、G1、B1、B2，TSE 第 10、14 章 | 原生标量仍可使用，分解需要同一端点的构成依据。不得借同名查询补造 |
| 如何解释变化 | TAE 第 4–7、13 章 | 全厂按线分解为组内 +2 和结构 −12 个百分点。换视角单独核算，组合重叠须去重 |
| 为什么可以继续查 | TSM 的 H1/V1、H2/V2，TSE 的 C09，TAE 第 8、14 章 | 核查配置、设备映射、有效排产和反证。记录重合时长不能直接推断损失 |
| 哪句话可以交付 | TAE 第 9、10、14 章 | 按声明注明方法、适用范围、原件与限制。证据更正时只更新受影响的结果 |
| 从哪开始实施 | TSM 设计手册末章、TSE 和 TAE 第 15 章 | 先贯通发布、观测、比较和确定性分解。按客户需求开放联合维度、调查和外部算法 |

TSM 与 TSE 的原例使用 `release-31`。TAE 第 13 章增加的班次联合状态用独立的合成发布 `release-32` 演示，保留原例实际交付的粒度。算例全部为设计示意。

## 后续修订

对会改变业务结果、读取范围、证据要求或出具决定的变更，记录受影响的裁决、操作、方法版本、旧资产兼容性与回退方式。先更新相应主规范和手册，再同步联合裁决、阶段表、总索引及阅读件。历史批准、观测、声明和已交付内容按原修订保留。示例中的发布和数据均为合成设定。

## 前期架构与研究资料

以下文件保留了产品定位、方法研究、早期方案和分支取舍的来由。以下材料供历史追溯。开发契约与实施顺序使用本页上方列出的基线文件。

| 主题 | 文档 |
|---|---|
| 平台定位与总体架构 | [正文](../../outputs/agentlab-main-architecture/AgentLab-Architecture.md) · [HTML](../../outputs/agentlab-main-architecture/AgentLab-Architecture.html) |
| 语义与归因方法研究 | [正文](../../outputs/agentlab-main-architecture/AgentLab-Semantics-Attribution-Research.md) · [HTML](../../outputs/agentlab-main-architecture/AgentLab-Semantics-Attribution-Research.html) |
| 语义与归因架构初稿 | [正文](../../outputs/agentlab-main-architecture/AgentLab-Semantics-Attribution-Design.md) · [HTML](../../outputs/agentlab-main-architecture/AgentLab-Semantics-Attribution-Design.html) |
| 三模块协同与工程取舍 | [架构](../../outputs/agentlab-main-architecture/AgentLab-Three-Core-Architecture.md) · [实施](../../outputs/agentlab-main-architecture/AgentLab-Three-Core-Implementation.md) · [HTML](../../outputs/agentlab-main-architecture/AgentLab-Three-Core-Architecture.html) · [ZIP](../../outputs/agentlab-main-architecture/AgentLab-Three-Core-Design.zip) |
