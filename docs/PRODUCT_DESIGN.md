# 产品设计（半托头程CRM v1.0.1 · Schema 41 公司维度全量记忆版）

工作台服务于跨境电商**欧区半托管头程备货**一线建联与促单，以**独立公司档案（`Company`）**为唯一主跟进单元，围绕四大核心业务能力展开：**管理公司下联系人（单一主要物流沟通人）、管理公司下店铺、管理公司下备货记录、AI 全量会话智能推荐待办**。

## 1. 公司生命周期与标准 5 阶段转化模型（Schema 41）

- **独立唯一 `company_id`（`cmp_<12hex>`）**：与微信 `contact_id`、平台 `shop_id` 及微信群 `conversation_id` 彻底解耦，天然支持改名、跨微信号多对一归并以及防复活删除。
- **种子平滑收敛（Seed-to-Merge）**：每位真实需求方商家初始自动建立一张种子公司卡（`name_confirmed = 0`）；当 AI 从全量聊天中识别出真实企业抬头时，仅写入 `ai_suggested_name` + 原文证据供一键「采纳」，绝不静默篡改人工命名的公司标题。
- **标准 5 阶段流转**：

| 阶段名称 | 业务含义 | AI 推进与跟进规则 |
| --- | --- | --- |
| **`新建联`** | 新加私聊好友、对接专群识别出需求方联系人或手动设为商家 | 自动建种子公司卡并生成破冰待办；人工锁定阶段后 AI 不越权覆盖 |
| **`需求沟通`** | 已明确做欧区业务，正在沟通主营品类、目的仓与出货节奏 | L2 滚动记忆持续沉淀品类、常走渠道与时效偏好 |
| **`报价促单`** | 正在询价、已报海运/班列/卡航/空派价格或核对装箱截单细节 | 自动捕捉未回询价、报价回访与备货意向，附带 1 句话推荐理由与原文引用 |
| **`已下单`** | 名下至少存在 1 笔 `ordered` 状态（或含 `EU-FH` 单号）的备货记录 | 达成 `ordered` 备货记录时若阶段未人工加锁，自动推进至 `已下单` |
| **`暂缓`** | 明确不做欧区、误建归档或暂缓打扰 | 默认静默；删除误建公司时可同步将联系人锁定为 `服务商` 或 `非业务` 防止同步复活 |

## 2. 全量微信会话两级上下文引擎（L1 → L2 Rolling Memory）

彻底废除旧版 `direct_comm` 视野门槛，通过水位驱动增量扫描本机全部私聊与群聊：

1. **L1 全量会话增量路由（`scan_incremental_conversations`）**：
   - 按 `conversation_watermarks` 仅读取水位之后的新消息，严禁拿微信群名建公司；
   - 严格区分**需求方商家**（询问头程报价/船期、发箱单与 `EU-FH` 单号）与**供给方货代/同行/平台同事**（发布舱位广告、报收货价），头程同行交流群自动静默过滤；
   - 同一对接专群内新识别出的商家同事自动进入 `company_merge_suggestions`（「发现同群对接人 → 一键并入本公司」），避免多建散卡。
2. **L2 公司级滚动记忆与增量状态机（`refresh_company_rolling_state`）**：
   - 以 `[≤400字滚动货盘记忆 + 名下店铺 + 活跃备货 + 未完结 AI 待办] + [跨私聊/多群新消息 Delta]` 为紧凑输入，Token 消耗恒定 $O(|\Delta M|)$；
   - 自动提炼/演进 `company_shipments`（意向 → `EU-FH` 成交单，遵守 `field_locks_json` 人工字段锁）与 `company_todos`，并在检测到已回复或已出单时自动消解过期的 `source='ai'` 待办（绝不误关人工待办）。

## 3. 核心数据模型（Schema 41）

- `companies`：独立公司主表（`company_id`、`company_name`、`name_confirmed`、`ai_suggested_name`、`primary_contact_id` 主要物流沟通人、`stage`、`rolling_memory`、`manual_note`、`last_analyzed_at`）。
- `company_contacts`：公司与微信联系人绑定表（全局唯一归属约束，零冗余内部职位字段）。
- `company_shops`：公司名下店铺表（`shop_id`、`shop_name`、扁平选填 `merchant_entity_id`、`route_note`）。
- `company_shipments`：公司备货与发货台账（选填 `shop_id`、`status`、`order_no`、`channel`、`cargo_summary`、`target_warehouse`、`quote_note`、`evidence_msg_ids`、`field_locks_json`）。
- `company_todos`：AI 智能推荐与人工跟进待办（附 `reason`、`evidence_msg_id` 及仅针对 `open` 态生效的幂等去重索引）。
- `company_merge_suggestions` / `conversation_watermarks`：同群同事归并建议表与全量会话增量水位/排除表。
- `contacts` / `purged_contacts`：微信名录身份锁（`role_locked`）、CRM 备注名与强口令永久隐私物理隔离墓碑表。
