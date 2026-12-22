# 半托头程CRM 云端共用版（Server Edition v2.0）与升级版 Mac 采集器设计蓝本

## 1. 背景、目标与范围边界

### 1.1 建设意图（Why）

当前 `v1.0.1`（`Schema 42`）为单机 macOS 版本，每个工作微信号的数据封闭在本机 SQLite 中，且 AI 引擎受单机低频小规模假设制约（单一时间戳水位、单轮 `60 会话 / 40 公司` 配额、160 字纯文本全量重写记忆、每家公司死卡 `1` 条 AI 待办）。随着头程跟进范围扩展到欧/美双区、多工作微信号汇聚后线索规模成倍增长，且运营工作需从产品团队平滑移交给逐步扩编的商务团队，系统需升级为「每人本机运行轻量只读采集端 + 云端统一存储、结构化公司记忆账本（`CompanyMemoryDoc`）驱动的高吞吐多事项 Agent + 多人协作 Web 工作台」架构。

### 1.2 核心目标（Goals）

1. **一套云端共用底座（公网 IP 免域名免备案上线）**：部署在腾讯云轻量应用服务器（`2核 2GB / 40GB SSD / 3Mbps`）公网 IP 上（Caddy `tls internal` 自签 HTTPS），团队共用同一份底层微信消息与联系人池，消除多人同群重复存储与重复 AI 计费。
2. **欧区 / 美区独立建档与负责人指派**：顶层拆分为 `欧区（eu）` 与 `美区（us）` 两个业务空间；欧美同做的商家在两区各建一份独立档案（各自拥有独立阶段、结构化 JSON 记忆账本、单号、并行待办与主负责人 `owner_user_id`），并自动捕获跨区商机线索。
3. **每家公司确定性 JSON 记忆账本（`CompanyMemoryDoc`）+ 双锚点防乱序引擎 + 无上限去重多待办**：
   - 废除每次全量重写 160 字纯文本的易失真做法，每家公司在 SQLite 内维护一份严格 Schema 校验的确定性 **`memory_doc_json` 记忆账本**（沉淀联系人角色分工、货品特性与提货作业约束、多航线有效报价矩阵、所有在谈活跃业务线程 `active_threads` 及最近 5 条结案/丢单教训），每次增量执行 **读取 → 判断 → `noop`（零改写）或 `patch`（按槽位增量演进）**；
   - 采用 **`ingest_seq`（抓增量防离线补推漏读）+ `sent_at`（排真实发言时间线）双锚点引擎** 与 **常驻公平排空队列（FIFO by `dirty_since`）**，新微信号首次接入正向回扫 **近 30 天** 对话；
   - 取消每家公司仅 1 条 AI 待办的限制（**不设条数硬上限**），待办与 `active_threads[].topic_key` 1:1 绑定（同事项原地演进、跨事项独立并行），并在 `跟进待办` 首页**按公司卡片聚合展示**全部子待办。
4. **两级账号权限与独立后台管理页**：提供 `管理员/产品（admin）` 与 `普通商务（rep）` 两档角色；新增 **`团队与采集`** 一级管理页，统一管理团队账号、客户批量移交、工作微信号绑定、各采集器实时心跳与全局黑名单。
5. **黑名单双向同步与物理清理**：黑名单内的联系人或群聊绝不上云；新增拉黑时云端立即物理清除已上传记录并同步至本机停采；移出黑名单时云端自动下发回补任务，触发本机重置游标补推历史消息。
6. **全新升级 Mac 采集器（兼容微信 `4.1.x ~ 4.2.x+`）**：一期仅推送纯文本与结构化元数据（零二进制图片/语音/文件上传），解除旧版 `wx-cli 0.7.4` 对新机首次提取密钥的版本白名单限制，封装为 macOS `LaunchAgent` 后台开机自启守护进程。

### 1.3 非目标与反目标（Non-Goals & Anti-Goals）

- **一期非目标**：
  - 不上传图片、语音、视频、PDF/Excel 等二进制原文件上云（仅同步 `[图片]` / `[文件: 文件名]` 纯文本占位与元数据）；
  - 一期暂不交付 Windows 采集端（推送协议与 Python 推送层保持平台无关，二期只需替换 Windows 本地读取器即可接入）；
  - 不引入繁琐的“公海抢单池”操作界面。
- **反目标（即使技术跑通也视为失败的情况）**：
  - 严禁向微信客户端注入写操作或自动代发任何消息；
  - 严禁在磁盘散落数千个独立 `.json` 小文件导致与 SQLite 事务撕裂（记忆文档必须作为 SQLite 列与待办/发货单同事务原子读写）；
  - 严禁因 `memory_doc_json` 引入而破坏现有人工字段锁（`cargo_locks_json`）、公司合并、联系人解绑或价卡推进池的一致性；
  - 严禁因使用 `ingest_seq` 找增量而打乱喂给 Agent 或前端抽屉的真实聊天时间线（必须始终按 `sent_at` 真实时间重排）；
  - 严禁放开多待办后为同一票货裂变出多条近义词重复待办；
  - 严禁在 `2核 2GB` 主机上触发 OOM 宕机，或默认开启 `deepseek-flash` 思考链导致每月 Token 账单翻倍。

## 2. 技术路线选型记录（Approaches）

| 候选路线 | 核心架构 | 取舍评估 | 结论 |
| --- | --- | --- | --- |
| **方案一（已选定）** | 同仓双模式（FastAPI + SQLite WAL 单库多区）+ 解耦式 Mac 守护采集端（升级 `wx-cli` + Python `LaunchAgent` 推送器） | 常驻内存 `< 1GB`，完美契合 `2核 2GB`；最大程度复用现有 584 条测试覆盖的 SQLite / FTS5 / 防幻觉校验逻辑；Python 推送与黑名单状态机二期可 80% 复用到 Windows 端；适合 30~40 个工作微信号以内规模 | **采用** |
| **方案二** | 云端一步到位 PostgreSQL（`pg_trgm`）多容器 + 解耦式 Mac 采集端 | 百人以上高并发写无需再迁库，但需重写全量 SQLite/FTS5 SQL 层，一期工期增加约 40%~50%，且在 `2核 2GB` 上内存余量偏紧 | 放弃（留作未来超 40 席位后的演进方向） |
| **方案三** | 纯 Rust 单二进制采集端（把云端推送与黑名单对账写进 `wx-cli` 补丁）+ 方案一云端 | Mac 单文件分发极简，但会导致 `wx-cli` 补丁重度分叉难维护，且推送逻辑无法复用到二期 Windows 端 | 放弃（方案一可通过一键安装脚本达到同等装机体验） |

## 3. 全局架构与关键实现细节

### 3.1 多微信号汇聚、去重与会话主键重构

1. **团队工作微信号注册表（`collector_accounts`）与“我方”身份统一**：
   - 注册所有接入采集的工作微信号：`collector_wxid`、`display_name`、`owner_user_id`、`default_region`（`'eu' | 'us'`）、`token_hash`、`enabled`。
   - 凡 `sender_id` 命中 `collector_accounts` 的微信号，在消息渲染、L1 路由和 L2 Agent 中**一律识别为内部“我方（同事姓名）”**，绝不创建为外部商家公司或进入同群合并推荐。
2. **群聊全局去重 vs 私聊按席位隔离**：
   - **群聊（`kind = 'group'`）**：`conversation_id` 使用微信原生 `123456@chatroom`，`message_id` 为 `wx-cli:123456%40chatroom:<server_id>`，多人同群推送 `ON CONFLICT DO NOTHING` 天然幂等去重。
   - **私聊（`kind = 'private'`）**：`conversation_id` 规范化为 **`priv:<collector_wxid>:<peer_wxid>`**，并在公司 `聊天原文` 抽屉按真实 `sent_at` 聚合呈现（来源标签显示 **`私聊（张同事 ↔ 王总）`**、**`群：欧区-蓝禾对接群`**）。
3. **多人微信备注防覆盖合并策略**：
   - `contact_collector_remarks(collector_wxid, contact_id, remark, updated_at)` 独立存各采集号备注，空备注绝不冲掉非空备注；展示名优先级：**云端手工 `custom_remark` > 当前档案负责人微信号非空 `remark` > 团队其他微信号最新非空 `remark` > `nickname` > `contact_id`**。

### 3.2 欧区 / 美区双档案隔离、跨区线索流转与极简指派

1. **分大区公司与关联主键**：
   - `companies` 按 `region IN ('eu', 'us')` 与 `owner_user_id` 分区；`company_contacts` 主键 `(account_id, region, contact_id)`，`company_shops` 主键 `(account_id, region, shop_id)`。同一卖家同时做欧美时，在欧区和美区各有一份完全独立的档案与 `memory_doc_json`。
2. **分大区单号防串单与渠道字典**：
   - **欧区（`eu`）**：单号正则 `EU-FH[A-Z0-9-]+`，渠道 `海运 / 班列 / 卡航 / 空派`。
   - **美区（`us`）**：单号正则 **`(?<![A-Z0-9-])FH\d{6,}[A-Z0-9-]*`**（负向断言严格排除 `EU-FH`），渠道 `美森 / 以星 / 普船 / 海卡 / 空派`。
3. **自动指派、跨区线索落档与两级权限**：
   - 同区新客自动归入采集号绑定的 `(default_region, owner_user_id)`；跨区询盘自动在目标大区创建 `lead_source='cross_region'` 档案指派给该区默认接收人。
   - 普通商务（`rep`）无多余筛选器，仅见本人名下客户（服务端越权返回 `403`）；管理员（`admin`）可切换欧/美大区、按负责人筛选并单条或批量指派客户。

### 3.3 核心升级：公司确定性 JSON 记忆账本（`CompanyMemoryDoc`）与全链路适配设计

#### 3.3.1 存储定位与单一真相源分工（杜绝双账本撕裂）

- **单事务 SQLite 存储**：在 `companies` 表新增 `memory_doc_json TEXT NOT NULL DEFAULT '{}'` 与 `memory_doc_version INTEGER NOT NULL DEFAULT 1`（不在磁盘散落独立 `.json` 文件，确保与 `company_todos`、`company_shipments`、黑名单物理删除处于同一个 SQLite WAL 原子事务中；前端支持在公司详情页查看/微调/导出 JSON）。
- **关系表与 JSON 账本的明确边界**：
  - **关系表权威域**：历史完整发货单（`company_shipments`）、绑定店铺（`company_shops`）、绑定联系人列表（`company_contacts`）、人工跟进流水（`company_logs`）、人工锁定标记（`stage_locked`、`cargo_locks_json`）。`memory_doc_json` **不重复堆砌**历史已完结发货单明细。
  - **JSON 记忆账本权威域**：跨周期结构化语义记忆（联系人分工、货品敏感属性、提货/清关作业硬约束、多航线有效报价矩阵、所有在谈活跃业务线程 `active_threads`、最近 5 条丢单/搁置教训 `recent_outcomes`）。
  - **单向投影兼容列**：每次 `memory_doc_json` 变更（无论 AI `patch` 还是人工操作 Hook），由 `memory_ledger.py` 在同一事务内确定性投影回 `companies` 表的 `rolling_memory`（取 3 行 `ui_digest`）、5 个 `cargo_profile` 索引列（跳过 `cargo_locks_json` 已锁定列）、公司主卡点（取当前最紧迫活跃线程的 `blocker`）及 `followup_mode / next_review_at`。现有列表页 SQL 检索、漏斗统计和价卡筛选 **100% 原生兼容零改造损耗**。

#### 3.3.2 `CompanyMemoryDoc` 标准 JSON 结构与容量护栏（恒定 `1.5KB ~ 4.5KB`）

```json
{
  "schema_version": 1,
  "profile": {
    "contact_roles": [
      {"contact_id": "wxid_a", "name": "王总", "role_note": "物流负责人，拍板运价"}
    ],
    "cargo_traits": ["除湿器(带弱磁需磁检)", "常规单批30~50箱/700kg"],
    "operation_constraints": ["东莞大朗上门提货，厂区限进40HQ大柜车"],
    "target_markets": "德国 DTM2 / 英国 BHX4",
    "preferred_channels": "卡航包税 / 海运整柜"
  },
  "quote_matrix": [
    {
      "route_key": "DE-DTM2:卡航",
      "quote_text": "16.5/kg含税（满500kg特批15.8/kg）",
      "quoted_at": "2026-12-10",
      "status": "valid",
      "evidence_msg_id": "wx-cli:..."
    }
  ],
  "active_threads": [
    {
      "topic_key": "batch:DE-DTM2:卡航",
      "contact_id": "wxid_b",
      "shop_id": "",
      "status": "awaiting_booking",
      "context": "45箱除湿器720kg走德国DTM2卡航，已按15.8/kg锁舱，约定周五发箱单建EU-FH单",
      "blocker_type": "waiting_cargo",
      "blocker_note": "等小张周五中午前发终版箱单建单",
      "next_review_at": null,
      "silence_chase_count": 0,
      "operator_gate": {
        "last_action": "",
        "acted_at_ingest_seq": 0,
        "acted_on_date": ""
      },
      "todo": {
        "needed": true,
        "kind": "verify_intent",
        "title": "找小张回收45箱德国DTM2卡航箱单并盯建EU-FH单",
        "reason": "已按满500kg特批15.8/kg确认锁舱，约定周五出箱单",
        "due_date": "2026-12-25",
        "evidence_msg_id": "wx-cli:..."
      }
    }
  ],
  "recent_outcomes": [
    {
      "closed_at": "2026-12-05",
      "topic_key": "batch:FR-CDG:空派",
      "outcome": "external",
      "lesson": "法国120kg带电急货因我方空派报36/kg高于同行33/kg外走"
    }
  ],
  "ui_digest": "【最新动态】德国45箱卡航15.8/kg已锁舱等周五箱单；另新询英国BHX4月初20GP整柜\n【报价基准】德卡航15.8/kg(>500kg) · 英海运6.2+1/kg\n【跟进重点】今日催出英国20GP整柜价，周五盯小张出德国EU-FH单"
}
```

- **确定性防膨胀裁剪（Compaction Rules）**：
  - `contact_roles` 仅保留当前绑定在本公司的联系人（`<= 15` 条）；
  - `cargo_traits` 与 `operation_constraints` 去重各保留 `<= 8` 条（每条 `<= 60` 字）；
  - `quote_matrix` 按规范化 `route_key` 原地更新覆盖同航线旧报价，最多保留最近 `12` 条有效报价；
  - `active_threads` **不设条数上限**（有几件真实未完结的并行事项就保留几条线程与待办），但一旦线程状态变为 `ordered / external / cancelled / polite_hold` 或沉默追问满 3 次，服务端自动将其移出 `active_threads`、压缩为一行摘要推入 `recent_outcomes`，并核销对应 `topic_key` 的 AI 待办；
  - `recent_outcomes` 严格 FIFO 保留最近 **`5` 条**（每条 `<= 80` 字）。

#### 3.3.3 Agent 增量决策协议：`noop` / `patch` / 低频查证兜底

1. **常规 1 步闭环（95%+ 增量仅 1 次 `deepseek-flash` 非思考调用）**：
   - 输入：`CompanyMemoryDoc` 全文 + 人工锁定状态 + 最近 8 条人工跟进流水 + 按 `sent_at ASC` 重组好的新增对话时间线（含该时间段前 12 条背景）。
   - **无实质业务变化 → 输出 `{"action": "noop", "resolve_todo_ids": [...]}`**：纯表情、礼貌寒暄、买手核价链接或已有待办无新变化时，输出不到 25 个 tokens，**原 `memory_doc_json` 一字不改**，彻底消除多轮重写导致的记忆漂移。
   - **有业务变化 → 输出 `{"action": "patch", ...}`**：仅提交变更增量（`profile_patch`、`quote_upserts`、`upsert_threads`、`close_threads`、`shipments`、`recommended_stage`、`ui_digest`）。
2. **低频只读查证兜底（Step 1~2 按需调用，常规上限 3 步，手动深挖 4 步）**：
   - 保留 `search_company_messages` 与 `get_message_context_window`：仅当客户提及当前 `memory_doc_json` 中未记载的更早期历史原话细则，或人工点击【AI 刷新记忆】强制深挖校准时调用，查实后通过 `patch` 写入 `memory_doc_json` 永久沉淀。
3. **Python 合并层防幻觉硬护栏**：
   - 原有 Schema 42 全部确定性护栏无缝迁移至 `apply_memory_patch`：`EU-FH` / `FH` 单号必须在可见消息原文真实出现、`cargo_category` / `cargo_traits` 品类词必须通过原文二元词核验、买手 SKU/外站参考链接事项强行拦截不入 `active_threads`、无具体货盘询盘严禁将阶段从 `新建联` 推入 `需求沟通`。

#### 3.3.4 与现有 7 大业务模块的全链路适配矩阵

1. **与无上限并行多待办（`company_todos.topic_key`）及 `跟进待办` 公司聚合页的适配**：
   - `active_threads` 中的每条 `todo.needed == true` 线程通过规范化 `topic_key` 1:1 映射到 `company_todos`（辅以同证据消息与标题高相似度兜底合并）：同一票货进展演进原地更新同一 `todo_id`，多票货/多沟通人并行时创建多条独立待办，无数量上限。
   - 前端 `跟进待办` 页按 `company_id` 聚合为**一家公司一张卡片**（按其最紧急的一条子待办参与全局排序；头部展示一次公司名、阶段、主联系人复制、负责人与主卡点，内部逐行平铺全部子待办并支持单条独立完成/顺延/忽略）。
2. **与人工办结/顺延防复活锁（`update_company_todo`）的适配**：
   - 防复活与顺延锁定从“公司级一刀切”下沉到**线程槽位级（`topic_key`）**：人工点掉线程 A 的待办 `✓ 完成` 时，在 `active_threads[A].operator_gate` 记录当时的 `max_ingest_seq` 与日期——当日及无客户针对该线程的新入站消息前，即使线程 B 来了新消息触发 Agent 重跑，Python 合并层也严格阻止线程 A 待办原地复活，而线程 B 的新询盘待办正常创建更新。
   - 若人工办结时填写了 `completion_note`（或新增 `company_logs` 记流水），触发 `operator_note` 让 Agent 将人工跟进结论吸收进对应线程与报价矩阵。
3. **与人工字段锁（`update_company` & `cargo_locks_json`）及详情页展示的适配**：
   - 商务在 `CompanyBentoRoom` 手工修改并锁定的任何画像字段、阶段或卡点，0-Token 同步写入 `memory_doc_json` 并在每次 AI `patch` 合并时由代码强制覆盖保护；
   - `CompanyBentoRoom` 顶部继续展示清爽的 3 行 `ui_digest` 与 5 字段画像标签，同时新增 **「记忆账本」轻量抽屉**，直观展示分航线历史有效报价表、联系人分工、提货/带电约束与近期丢单教训，支持人工直接删改某条记忆条目（方便商务交接客户时一眼掌握全貌）。
4. **与 `followup_mode`（`active / price_card_pool / dormant`）及「价卡更新推进」的适配**：
   - 公司级 `followup_mode` 由 `active_threads` 自下而上派生：只要存在 `>= 1` 条活跃在谈线程或未完结业务待办，公司即为 `'active'`（批量发新价卡时自动跳过，不打扰在谈客户）；当单条待办办结但同公司仍有其他未完结待办时，公司保持 `'active'`；仅当全部在谈线程均结案（0 条未完结待办）时，已出单老客转 `'dormant'`，未成单客户转 `'price_card_pool'`（保留 `quote_matrix` 与 `recent_outcomes` 供下次价卡触达生成精准推荐理由）。
5. **与公司合并（`merge_companies`）的适配**：
   - 合并两家公司时，先在 SQL 事务内执行 **0-Token `merge_memory_docs(target_doc, source_doc)`**（无损合并两边的联系人分工、提货约束、`quote_matrix` 历史报价与 `recent_outcomes`，避免重扫最后 60 条丢失早期报价记忆），再挂起 `pending_agent_trigger = 'company_merge'` 由后台 Agent 将双方重叠的在谈批次去重归并。
6. **与联系人解绑 / 移出公司 / 黑名单物理清理（`unbind` & `blacklist`）的适配**：
   - 当某误绑联系人 `contact_X` 从公司移出或被加入黑名单时，代码按 `contact_id == contact_X` 及失效 `evidence_msg_id` 从原公司 `memory_doc_json` 中精准剥离属于该联系人的角色与线程（若拆分为独立新公司则直接迁入新公司 JSON；若拉黑则物理抹除），彻底杜绝误绑人员残留货盘污染原公司记忆。
7. **与现有单机 `Schema 42` 存量数据迁云（`cloud-seed` / 本地升级）的 0-Token 冷启动适配**：
   - 对尚无 `memory_doc_json` 的存量公司，提供确定性 `bootstrap_company_memory_doc`：从现有 5 字段画像、卡点、最近有报价的 `company_shipments` 和当前未完结 `company_todos` 自动构建初始 v1 JSON，无需消耗任何历史重跑 Token 即可平滑衔接增量 `noop / patch`。

### 3.4 双锚点防乱序水位引擎与常驻公平排空队列

1. **`ingest_seq` 抓增量 + `sent_at` 还原真实时间线**：
   - `messages.ingest_seq` 仅用于捕获未读增量（含离线笔记本延迟补推与移出黑名单回补）；组装 L2 上下文与 `聊天原文` 抽屉时，取未读消息最早 `T_min = MIN(unseen.sent_at)`，**严格按 `ORDER BY sent_at ASC, message_id ASC` 重组 `T_min` 前 12 条背景至最新消息的完整因果时间线**，绝不乱序。
2. **近 30 天正向首扫 + 常驻公平排空（FIFO by `dirty_since`）**：
   - 新微信号/新群首次接入对 **`sent_at >= now - 30 天`** 的消息从旧到新分页正向扫完；后台 Worker 按 `P0 人工即时操作 -> P1 脏公司 dirty_since ASC -> P2 30天新群首扫 -> P3 到期沉默复盘` 持续并发排空，不再卡死在单轮 40 家。

### 3.5 黑名单双向同步、全新 Mac 采集器 `v2` 与腾讯云 `2核 2GB` 公网 IP 部署

1. **黑名单双向同步与移出回补**：支持首次上云前 `local_blacklist.txt` 预注册（一字节不上云）、运行期新增拉黑单事务物理清理并递增 `policy_version` 停采、移出黑名单下发 `collector_resync_tasks` 触发本机重置游标回补历史纯文本。
2. **全新 Mac 采集器（兼容微信 `4.1.x ~ 4.2.x+`）**：升级 `wx-cli` 解除 `4.1.7/4.1.8` 硬白名单 + 新增 `4.2.x` 新机 `CCKeyDerivationPBKDF` 登录期密钥提取器；一期仅推纯文本与 `[文件: 文件名]` 元数据；封装 `LaunchAgent` 开机自启守护进程 + 切私人微信号 `account_mismatch` 硬熔断。
3. **腾讯云轻量 `2核 2GB` 公网 IP 部署**：直接采用 **公网 IP + Caddy `tls internal` 自签 HTTPS**（0 域名费、免 ICP 备案等待）+ `uvicorn --workers 1` + SQLite WAL + `2GB /swapfile` + 前端本地预构建 + `deepseek-flash` 显式关闭思考模式 + 每日凌晨 `sqlite3 .backup` 自动热备。

## 4. 分阶段实施里程碑（M1 ~ M4）

1. **M1（云端双区数据底座、鉴权、采集入库与黑名单同步）**：`Schema 43`（含 `messages.ingest_seq`、`companies.memory_doc_json`、`company_todos.topic_key`、双区主键）、`EU-FH` vs `FH` 提取器、0-Token 存量记忆冷启动与单机迁云工具、账号登录与 RBAC、采集器幂等入库与备注防覆盖、黑名单同步与回补协议。
2. **M2（`CompanyMemoryDoc` 结构化记忆账本、双锚点 Agent 2.0、无上限多待办与双区 API）**：`memory_ledger.py`（JSON Schema、防膨胀裁剪、人工锁/合并/解绑/待办办结 0-Token 双向同步器）、`ingest_seq + sent_at` 时间线重组、近 30 天首扫与公平排空队列、`noop / patch` Agent 循环、无上限 `topic_key` 多待办与按公司聚合待办 Feed API、跨区线索自动落档与 `deepseek-flash` 非思考护栏。
3. **M3（云端多角色前端：按公司聚合待办台、记忆账本抽屉、大区切换、指派与 `团队与采集` 页）**：改造 `WorkspaceOverviewPage` 为按公司聚合多待办卡片，`CompanyBentoRoom` 增加结构化「记忆账本」查看/微调抽屉与负责人指派，交付登录页、欧/美切换、瘦身 `设置` 页及管理员 `团队与采集` 页。
4. **M4（全新 Mac 采集器 `v2` + 腾讯云 `2核 2GB` 公网 IP 一键部署包）**：升级 `wx-cli` 4.2+ 兼容补丁与密钥工具、交付 `LaunchAgent` 后台推送守护端及腾讯云公网 IP 一键部署脚本。