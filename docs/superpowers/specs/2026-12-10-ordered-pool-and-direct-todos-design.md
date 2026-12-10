# 「已下单」独立分池与 AI 待办直入单列表设计说明

## 1. 背景与目标（Intent & Why）

在 V2 工作台上线自动巡检与 LLM 待办提取后，真实日常促单中暴露出两类核心摩擦：

1. **已转化老客与未转化新客混池干扰**：处于 `已下单`（数据库枚举 `备货中`）的商家已完成首单转化，业务上属于低频复购跟进对象（只需定期看其有无继续出单或新批次意向是否落单），但当前 `follow_up_rules.py`、`auto_patrol.py` 与 `summarizer.py` 将 `备货中` 视作普通售前活跃阶段，继续触发 `48h 核实平台未下单`、`6h 群询价未回` 与 LLM 售前待办，混入顶部 `待跟进 / 待确认 / 全部商家` 抢占促单注意力。
2. **二段式 `suggested -> open` 确认漏斗造成积压**：所有规则巡检与 LLM 产出的事项均先进入 `status = 'suggested'` 并撑起独立的顶部 `待确认` Tab，同一商家多条未核实意向还会拆出多条 `核实平台未下单`，要求人工逐条点击“确认执行”才能进入待办列表，操作链路冗长。

### 目标（Goals）

- **「已下单」独立分池与低频出单追踪**：
  - 数据库保持 `merchant_cards.stage = '备货中'` 向后兼容；`compute_follow_up_status` 为 `备货中` 商家固定返回 `"ordered"`，对应顶栏独立的 **「已下单」** Tab，永不混入售前 `待跟进` 与 `未转化商家` 队列。
  - `备货中` 商家退出售前 6h 群询价超时巡检、48h 未下单待办生成与 LLM 待办生成；进入 `备货中` 时自动清理遗留的未完成 `source = 'ai'` 待办（保留人工 `manual` 待办及已完成/已忽略历史）。
  - 保留 `shipment_scanner.py` 与 `summarizer.py` 对 `EU-FH` 发货单号和 `备货意向` 的静默沉淀；在「已下单」队列内按 **`有人工复购待办 -> 有新意向未见单 -> 距上次下单天数由远及近`** 排序，卡片徽章直观展示 `复购待跟进`、`新意向 N批未见单` 或 `上次下单 X天前 · 共Y单`。
- **取消【待确认】中转池，规则收紧后 AI 待办直入待办列表（走法一）**：
  - 顶栏 4 态胶囊重构为：**`待跟进` | `未转化商家` | `已下单` | `已暂缓`**（其中 `未转化商家` 严格聚焦 `待破冰 / 需求沟通 / 询价中 / 方案对接` 前 4 个转化阶段）。
  - 收紧 AI 与 0-Token 巡检待办生成门槛后，产出的待办直接以 `status = 'open'`、`source = 'ai'` 落库进入统一「待办列表」：
    1. **新客破冰**（`icebreak:{contact_id}`）：仅对 `待破冰` 新客直入 `open`；一旦阶段推进离开 `待破冰`，自动清理未完成的 `icebreak:*` AI 待办。
    2. **6h 群询价未回**（`provider_timeout:{message_id}`）：仅对前 4 个未转化阶段生效，直入 `open`；后续群内有 `我方 / 服务商 / 平台同事` 实质回复时，自动撤回仍处于 `open`（或遗留 `suggested`）的该条 AI 待办。
    3. **48h 核实平台未下单**（`verify_intent:{latest_dedupe_key}`）：仅对未转化的 **`询价中`（已报价）与 `方案对接`（待下单）** 阶段触发，且**同一商家多条满 48h 未核实意向合并为最多 1 条 `open` 待办**（多批时原地更新标题为 `核实平台未下单（共N批）：...`）；在备货档案核销/取消或扫入新单消解意向后自动撤回。
    4. **LLM 平台侧卡点待办**（`ai|{ev_mid}|{hash}`）：仅对前 4 个未转化阶段生效，单商家每次上限从 2 条收紧为 **1 条**；新消息重刷时先清理上一轮未完成的 `ai|*` 待办实现动态收敛。
  - **单列表人工接受/拒绝交互**：移除右栏独立的「待确认建议」框，统一在「待办列表」展示；AI 待办带 `AI` 标签与 `看原文` 入口，人工认可则正常跟进打勾完成（沉淀至 `follow_up_logs`）或调整排期，不认可直接点 **`×` 拒绝**（置为 `status = 'dismissed'`，锁定 `dedupe_key` 与 `evidence_msg_id` 防止重复生成）。
  - **「今日与尽快」内部防抢位排序**：无截止日期的纯 AI 待办商家归入 `待跟进 -> 今日与尽快`，但排序严格排在 **`已逾期 -> 今日到期 -> 人工尽快待办 -> 72h 内私聊待回`** 之后。

### 非目标与反目标（Non-Goals & Anti-Goals）

- **Non-Goal**：不修改 SQLite `merchant_cards.stage` 与 `merchant_todos.status` 的底层列定义与 `CHECK` 约束，保持历史数据与备份零破坏兼容。
- **Anti-Goal 1（严禁时间窗静默丢弃）**：继承项目既有原则，不对未转化商家的未闭环线索设 7 天/14 天过期丢弃。
- **Anti-Goal 2（严禁误删人工待办与完成历史）**：阶段切入 `备货中 / 暂缓` 或自动撤回/动态收敛时，仅允许清理未完成的 `source = 'ai'` 待办，严禁删除 `source = 'manual'` 或 `status IN ('done', 'dismissed')` 记录。

## 2. 方案选型记录（Approaches）

| 方案 | 机制概述 | 取舍结论 |
| --- | --- | --- |
| **走法一：去中转池单列表流（选定）** | 取消顶栏 `待确认` 与右栏 `待确认建议` 区块，收紧并合并规则后 AI 待办直接以 `open` 入列，人工完成即接受、点 `×` 即拒绝防复活，纯 AI 尽快待办排在人工待办与私聊待回下方 | **选定**。彻底消除 50+ 条二段式确认积压，顶栏与转化生命周期（待跟进 / 未转化 / 已下单 / 已暂缓）一一对应 |
| **走法二：按把握度双层分流** | 破冰与 6h 超时直入 `open`，`48h 核实未下单` 与 LLM 推测保留页内 `suggested` 接受/拒绝横条 | 未选。仍保留隐性 `suggested` 状态分支，未核实意向不进队列容易被长期忽略 |
| **走法三：保留待确认池 + 左栏快捷按钮** | 保留 `待确认` Tab，仅在左侧卡片加行内接受/拒绝按钮 | 未选。未解决每条 AI 待办都必须前置点一次确认的根本负担 |

## 3. 核心数据与接口变更（Schema 35）

1. **迁移 `034_ordered_pool_and_direct_todos.sql`（`SCHEMA_VERSION = 35`）**：
   - 删除 `stage IN ('备货中', '暂缓', '无效')` 商家名下 `status IN ('open', 'suggested') AND source = 'ai'` 的售前自动待办。
   - 删除未转化商家名下旧版按单条意向拆分的 `status = 'suggested' AND dedupe_key LIKE 'verify_intent:%'` 记录（由下一轮 `run_preshipment_patrol` 按单商家合并规则重新生成 1 条）。
   - 将未转化商家剩余的 `status = 'suggested'` 待办平滑升级为 `status = 'open'`（若同一商家存在多条 `ai|*` 仅保留最新 1 条，其余删除），确保零漏跟。
2. **卡片聚合字段与计数扩展（`GET /api/v2/merchants`）**：
   - 单卡新增：`last_order_date: str | None`、`manual_open_todo_count: int`、`ai_open_todo_count: int`。
   - `status_counts` 返回：`{"todo": int, "scheduled": int, "unconverted": int, "ordered": int, "active": int, "archived": int, "pending_confirm": 0}`（其中 `unconverted` 统计前 4 阶段商家总数，`ordered` 统计 `备货中` 商家总数，保留 `active` 与 `pending_confirm: 0` 兼容旧字段读取）。
3. **顶栏 4 态映射规则**：
   - `待跟进`（`statusFilter = "todo"`）：前 4 阶段中 `follow_up_status in ("todo", "scheduled")` 的商家，按 `今日与尽快 / 明天 / 近 7 天 / 后续排期` 分组。
   - `未转化商家`（`statusFilter = "unconverted"`）：所有 `stage in ("待破冰", "需求沟通", "询价中", "方案对接")` 的商家，支持按这 4 个阶段下拉过滤。
   - `已下单`（`statusFilter = "ordered"`）：所有 `stage == "备货中"`（即 `follow_up_status == "ordered"`）的商家。
   - `已暂缓`（`statusFilter = "archived"`）：所有 `stage in ("暂缓", "无效")`（即 `follow_up_status == "archived"`）的商家。
