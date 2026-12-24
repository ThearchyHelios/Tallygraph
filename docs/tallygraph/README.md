# TallyGraph 1.0 语义与归因设计总览

**设计评审稿 · 2026 年 12 月 24 日**　以 `main@e388d9c2` 为工程基线，参考 `feat/business-operations@b025838e` 已实现的能力。本文档集说明拟议的设计及取舍，不代表代码已经迁入或功能已发布。

## 三套规范

| 顺序 | 要解决的问题 | 主规范与配套手册 | 离线阅读 |
|---|---|---|---|
| 1 · TSM | 一个业务量是什么，允许怎样比较，哪些证据能支持进一步分析 | [语义模型](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.md) · [建模手册](../../outputs/tallygraph-semantic-model-1.0/TSM-1.0-Design-Workbook.md) | [合订 HTML](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.html) · [ZIP](../../outputs/tallygraph-semantic-model-1.0/TallyGraph-Semantic-Model-1.0.zip) |
| 2 · TSE | 如何把业务请求编译为获准的执行，保存原始观测及可用构成 | [语义执行引擎](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.md) · [编译适配与执行](../../outputs/tallygraph-semantic-engine-1.0/TSE-1.0-Adapters-and-Execution.md) | [合订 HTML](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.html) · [ZIP](../../outputs/tallygraph-semantic-engine-1.0/TallyGraph-Semantic-Engine-1.0.zip) |
| 3 · TAE | 如何从同一笔差额生成计划、核算贡献、调查竞争解释和复核结论 | [归因分析引擎](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.md) · [适配与调查手册](../../outputs/tallygraph-attribution-engine-1.0/TAE-1.0-Adapters-and-Investigation.md) | [合订 HTML](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.html) · [ZIP](../../outputs/tallygraph-attribution-engine-1.0/TallyGraph-Attribution-Engine-1.0.zip) |

Markdown 是可审阅的正文。HTML 把各自的两本合订，包含图解和章节导航，可下载后在浏览器中打开。每个 ZIP 都含对应的两份 Markdown 和一份 HTML。后续改动正文时同步更新配套阅读件。

## 从同一个问题读通三个模块

1050 工厂的 TEEP 比上周同日下降 10 个百分点，本期比目标低 4 个百分点。两条线各自的效率都上升，现场应该先查什么？

| 评审问题 | 到哪里看 | 应当一致的决定 |
|---|---|---|
| 哪两个数能比 | TSM 手册的 K1、K2，TSE 第 14 章，TAE 第 2 章 | 实际变化与目标缺口分别固定。没有分项目标时，缺口只能核对总数 |
| 每个数从哪来 | TSM 的 F1–F3、G1、B1、B2，TSE 第 10、14 章 | 原生标量仍可使用，分解需要同一端点的构成依据。不得借同名查询补造 |
| 如何解释变化 | TAE 第 4–7、13 章 | 全厂按线分解为组内 +2 和结构 −12 个百分点。换视角单独核算，组合重叠须去重 |
| 为什么可以继续查 | TSM 的 H1/V1、H2/V2，TSE 的 C09，TAE 第 8、14 章 | 核查配置、设备映射、有效排产和反证。记录重合时长不能直接推断损失 |
| 哪句话可以交付 | TAE 第 9、10、14 章 | 按声明注明方法、适用范围、原件与限制。证据更正时只更新受影响的结果 |
| 从哪开始实施 | TSM 设计手册末章、TSE 和 TAE 第 15 章 | 先贯通发布、观测、比较和确定性分解。按客户需求开放联合维度、调查和外部算法 |

TSM 与 TSE 的原例使用 `release-31`。TAE 第 13 章增加的班次联合状态用独立的合成发布 `release-32` 演示，保留原例实际交付的粒度。算例全部为设计示意。

## 前期架构与研究资料

以下文件保留了产品定位、方法研究、早期方案和分支取舍的来由。评审 1.0 的接口、名称与边界时优先参考上面三套规范，早期阶段划分供追溯。

| 主题 | 文档 |
|---|---|
| 平台定位与总体架构 | [正文](../../outputs/agentlab-main-architecture/AgentLab-Architecture.md) · [HTML](../../outputs/agentlab-main-architecture/AgentLab-Architecture.html) |
| 语义与归因方法研究 | [正文](../../outputs/agentlab-main-architecture/AgentLab-Semantics-Attribution-Research.md) · [HTML](../../outputs/agentlab-main-architecture/AgentLab-Semantics-Attribution-Research.html) |
| 语义与归因架构初稿 | [正文](../../outputs/agentlab-main-architecture/AgentLab-Semantics-Attribution-Design.md) · [HTML](../../outputs/agentlab-main-architecture/AgentLab-Semantics-Attribution-Design.html) |
| 三模块协同与工程取舍 | [架构](../../outputs/agentlab-main-architecture/AgentLab-Three-Core-Architecture.md) · [实施](../../outputs/agentlab-main-architecture/AgentLab-Three-Core-Implementation.md) · [HTML](../../outputs/agentlab-main-architecture/AgentLab-Three-Core-Architecture.html) · [ZIP](../../outputs/agentlab-main-architecture/AgentLab-Three-Core-Design.zip) |
