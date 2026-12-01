# 文档索引

2026-12-01（北京时间），下一阶段优先重建客户资料整理执行器。[CRM 源码比较](superpowers/specs/2026-12-01-crm-architecture-reference.md)、[产品设计](superpowers/specs/2026-12-01-profile-agent-design.md)和[技术实施计划](superpowers/plans/2026-12-01-profile-agent-rebuild.md)已完成设计，开发与实机验收待执行。

更新：2026-11-23（北京时间）。当前M2与M3文本长历史／恢复子阶段云端完成；真实商家质量待Mac核对，文本相关性筛选已进入单客户试用。当前实现、目标方案和历史证据分开；只使用仓库重建后讨论及用户最新确认的方案。

| 阅读目的 | 入口 |
| --- | --- |
| 当前做到哪里、下一步和Mac边界 | [实施状态](STATUS.md) |
| 产品范围与业务规则 | [产品方案](PRODUCT_DESIGN.md) |
| 当前界面及后续资料交互 | [交互方案](INTERACTION_DESIGN.md) |
| 架构、阶段和验收 | [实施方案](IMPLEMENTATION_PLAN.md) |
| 模型请求、上下文、版本与升级 | [模型执行方案](MODEL_EXECUTION.md) |
| Mac更新、启动与验证 | [Mac指南](MAC_SETUP.md) |
| 云端开发与技能恢复 | [开发工作流](DEVELOPMENT_WORKFLOW.md) |
| M2验收与M3后续阶段 | [开发计划索引](superpowers/plans/README.md) |

最新输出修复：[截断恢复与多次组装](verification/output-recovery.md)。

最新M3文本交付：[分段、归纳与恢复验收](verification/m3-text-history.md)、[实施计划](superpowers/plans/2026-11-16-m3-text-history.md)。

最新界面维护：[整理记录缓存与结果卡片](verification/operation-history-cache-report.md)。

最新已实施维护：[整理准入、发布保护与记录反馈](superpowers/specs/2026-11-16-organize-outcomes-design.md)，[执行计划](superpowers/plans/2026-11-16-organize-outcomes.md)及45个已执行合成场景；[架构及验收报告](verification/organize-outcomes-report.md)记录整体CR、结果和实机边界。

当前有效补充设计：[原文查询优化与影响审查](superpowers/specs/2026-11-15-message-query-optimization-design.md)、[业务范围](superpowers/specs/2026-11-13-business-contacts-design.md)、[日历双栏消息](superpowers/specs/2026-11-15-timeline-calendar-design.md)。

有效证据：[来源刷新链路审查](verification/source-refresh-review.md)、[M2资料与生产链路](verification/m2-profile-review.md)、[M2任务6](verification/m2-task6-report.md)、[整理记录交互排查](verification/operation-history-report.md)、[M2任务5](verification/m2-task5-report.md)、[M2任务4](verification/m2-task4-report.md)、[原文查询性能](verification/message-query-optimization-report.md)、[M2任务3](verification/m2-task3-report.md)、[日历消息浏览](verification/calendar-message-browser-report.md)、[Mac回传记录](verification/mac-validation.md)、[来源能力](verification/source-capabilities.md)、[模型能力](verification/model-capabilities.md)。阶段报告里的数字是当时结果，最新基线统一看STATUS。

[归档索引](archive/README.md)保存已完成计划、过时原型和阶段记录。归档不作为当前实现指令；当前源码、测试、迁移和安装工具保持在原目录。用户新确认优先，涉及变化同步当前方案与后续计划，避免追加互相冲突的“最新调整”段落。

[仓库收敛及原文反馈验收](verification/repository-consolidation-report.md)记录本轮归档、链接审查、来源与默认布局修复。
