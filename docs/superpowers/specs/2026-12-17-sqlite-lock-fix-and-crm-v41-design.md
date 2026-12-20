# 半托头程CRM Schema 41：SQLite 写锁修复、有效沟通补漏与方案 A 四项体验升级设计文档

## 1. 背景与目标

基于用户实机运行反馈与后端日志排查，本次升级集中解决 1 个阻塞性后端并发锁异常、1 个历史私聊漏扫缺陷，以及 3 项高频作业效率痛点：

1. **修复 `POST /api/v2/contacts/roles` 报 `sqlite3.OperationalError: database is locked`（500）**：后台 `AutoPipelineCoordinator` 运行 L1 `scan_incremental_conversations` 时，快路径 `INSERT INTO conversation_watermarks` 未包裹事务提交，导致 Python `sqlite3` 连接处于 `in_transaction=True` 状态并在长达数十秒至数分钟的多次 `await llm_caller(...)` 网络请求期间持续独占 SQLite 写锁，超过前台 `15s` `busy_timeout`。
2. **修复「非业务/未定」数量骤降背后的历史私聊漏扫 + 补齐潜水号开关**：修复 `effective_comm.py` 与 `rolling_engine.py` 对 `conversations.provenance = 'metadata_candidate'` 的一刀切排除（桌面微信左侧会话列表滑掉的历史私聊在有真实非噪音发言时必须正常入围）；同时在「联系人身份」顶栏提供轻量开关 **`含潜水/仅打招呼`**（默认关闭保持清爽，开启后可查看并清理全部 2000+ 潜水/纯寒暄账号）。
3. **「跟进待办」分 Tab 管理与存量待办批量降噪（方案 A）**：解决存量初始化 140+ 条待办纵向无限堆叠、且跨天 `icebreak` 破冰待办因 `is_overdue` 挤占紧急池的问题。按作业场景拆为 4 个独立横向子 Tab（`待回复 / 紧急`、`报价与核单`、`新客破冰`、`全部`），并支持多选与一键批量忽略/批量顺延。
4. **「常用备货信息」标准化 5 字段结构化展示（方案 A · Schema 41）**：告别大段拼接文本与刷屏的“近期无头程相关有效沟通”。在 `companies` 表新增 5 个标准头程字段（`target_markets` 目的国/仓、`preferred_channels` 偏好渠道、`cargo_category` 主营货品、`typical_volume` 常规货量、`latest_quote_summary` 近期报价），列表以结构化双行胶囊+键值槽位呈现，无有效信息时显示干净 `—`，公司详情抬头支持弹窗微调并由 L2 AI 持续结构化更新。
5. **「选择日期」改为按钮旁就近展开浮层（Anchored Popover）**：去掉全屏居中遮罩模态框，点击 `选择日期` 直接在触发按钮正下方左对齐展开紧凑浮层（自动做视口边缘防溢出裁剪，兼容年份/月份下拉选择与 `Esc` / 外部点击收起），大幅缩短鼠标移动距离。

## 2. 方案对比与决策（已锁定方案 A）

- **待办分流**：采用**方案 A（按作业场景拆 `待回复 / 紧急`、`报价与核单`、`新客破冰`、`全部` 四子 Tab + 批量操作栏）**，淘汰按纯日期切分（存量同步待办日期集中会导致单个逾期 Tab 依旧过长）。
- **常用备货信息**：采用**方案 A（保持 6 列黄金比例，列内按固定双行结构化标签+字段槽位渲染，并在数据库层落库 5 个标准字段）**，淘汰拆成 8 列窄表头方案。
- **日历交互**：采用无遮罩就近锚定浮层（Anchored Popover），淘汰全屏居中弹窗与抽屉内纵向挤压折叠面板。

## 3. 详细技术设计

### 3.1 SQLite 短事务隔离（根治 `database is locked`）
- **根因约束**：任何持有 `sqlite3.Connection` 的协程，在执行 `await` 网络 I/O（`llm_caller` 或 `wx-cli`）前，`conn.in_transaction` **必须为 `False`**，且不得在跨多个慢速 LLM 请求的外层长连接上悬挂未提交 DML。
- **改造点**：
  1. `v2/rolling_engine.py`：`scan_incremental_conversations` 内所有快路径水位写入统一包裹 `with atomic_transaction(conn):`，并在调用 `await llm_caller(...)` 前显式校验若 `conn.in_transaction` 则立即 `conn.commit()`；`run_company_rolling_pipeline_short_conn` 在 L2 循环中按「短读连接构造 Payload -> 无连接 `await llm_caller` -> 短写连接落库」三段式执行，数据库写锁持有时间收敛至 `< 5ms`。
  2. `v2/company_links.py`：`atomic_transaction` 在执行 `BEGIN IMMEDIATE` 遇到瞬时 `OperationalError("locked")` 时做短退避重试（最多 3 次），进一步保障前台点击零报错。

### 3.2 `metadata_candidate` 历史私聊修复与「含潜水/仅打招呼」开关
- `v2/effective_comm.py` & `v2/rolling_engine.py`：去掉对私聊 `COALESCE(v.provenance, '') != 'metadata_candidate'` 的硬过滤——只要私聊会话在 `messages` 表中存在至少 1 条非 `is_trivial_noise_message` 的真实消息，即视为有效沟通；0 消息或仅有系统验证语的 `metadata_candidate` 空壳仍自动过滤。
- `GET /api/v2/contacts/directory`：保留默认 `direct_only=true`（仅展示有有效沟通或已归类/加锁身份的联系人），同时返回 `hidden_silent_count`（被隐藏的 0 发言潜水/纯打招呼 `unknown` 人数）；前端 `V2IdentityDirectoryPage.tsx` 顶栏新增轻量开关按钮 **`含潜水/仅打招呼 (<N>)`**，开启时传 `direct_only=false` 即可检索或批量永久移除任意潜水私人号。

### 3.3 Schema 41：标准化 5 字段备货画像（`companies`）
- `storage/db.py` 升级 `SCHEMA_VERSION = 41`，新增 `_migrate_v41_structured_cargo_profile`：
  - 为 `companies` 幂等新增 5 列：`target_markets`、`preferred_channels`、`cargo_category`、`typical_volume`、`latest_quote_summary`（均为 `TEXT NOT NULL DEFAULT ''`），以及 `cargo_locks_json TEXT NOT NULL DEFAULT '{}'`（记录人工修改过的字段名，防止 L2 AI 覆盖人工精修值）。
  - 存量自动回填：从最新非 `cancelled` 的 `company_shipments`（提取 `target_warehouse`、`channel`、`cargo_summary`、`quote_note`）、`company_shops.route_note` 及 `rolling_memory`（正则识别国家/仓库、海运/卡航/班列/空派+包税/自税、货盘品名、货量方数/箱数/公斤、单价 `/kg` `/cbm`）回填初始值；同时将 `rolling_memory` 中纯占位废话（如 `近期无头程相关有效沟通`、`暂无有效头程沟通`）清洗为空串 `''`。
- **L2 引擎与 API**：
  - `L2CompanyRefreshOutput` 新增上述 5 个可选结构化字段，L2 落库时自动跳过 `cargo_locks_json` 中已人工锁定的字段，并拒绝写入“无有效沟通/未知/暂无”等无意义占位词。
  - `PATCH /api/v2/companies/{company_id}` 支持更新这 5 个字段并自动打上对应字段锁；`list_companies` 与 `get_company_summary` 输出 `cargo_profile` 结构对象并纳入搜索索引。
- **前端展示（方案 A）**：
  - `CompanyArchivePage.tsx` `常用备货信息` 列：有结构化字段时，第 1 行渲染目的国胶囊（蓝灰底）、渠道胶囊（琥珀/青色底）+ 品名与货量（`除湿器(带磁) · 5方/批`）；第 2 行渲染 `报价 6.3+1/kg`（若 5 字段暂空但有真实非废话 `rolling_memory`，精简降级显示；若全空或仅为“无有效沟通”，统一显示 `—`）。
  - `CompanyBentoRoom.tsx` 抬头摘要区展示这组结构化备货标签，并提供 **`备货画像`** 弹窗按钮可手工编辑 5 个标准字段。

### 3.4 「跟进待办」4 子 Tab 与批量清理
- **后端分桶修正 (`list_todos_feed`)**：
  - `immediate`（**`待回复 / 紧急`**）：`kind in ('reply_inquiry', 'chase_provider')`，或 `kind == 'manual'` 且到期日 `<= today`（**不再把跨天的 `icebreak` / `campaign` 塞入紧急池**）。
  - `quoting`（**`报价与核单`**）：`kind in ('follow_quote', 'verify_intent')`，或未到期的 `kind == 'manual'`（按逾期/今日优先排序）。
  - `planned`（**`新客破冰`**）：`kind in ('icebreak', 'campaign')`。
  - 新增 `POST /api/v2/company-todos/batch`：支持对选中 `todo_ids` 批量执行 `dismiss`（批量忽略）、`done`（批量完成）或 `snooze`（批量顺延至指定 `due_date`）。
- **前端交互 (`WorkspaceOverviewPage.tsx`)**：
  - 顶部渲染 4 个带实时计数的横向子 Tab：**`待回复 / 紧急` | `报价与核单` | `新客破冰` | `全部`**（首次进入自动定位首个非空 Tab，默认优先 `待回复 / 紧急` -> `报价与核单` -> `新客破冰`）。
  - 右侧增加 **`批量管理`** 开关：开启后可一键「全选当前 Tab」或「勾选 7 天前存量 AI 待办」，一键 **`批量忽略`** 或 **`批量顺延下周`**。

### 3.5 「选择日期」就近锚定浮层（Anchored Popover）
- `MessageBrowser.tsx`（`compact` 模式）：移除全屏居中 `.bento-modal-backdrop.crm-calendar-backdrop`，改为通过 `createPortal` 渲染无全屏遮罩的就近浮层 `.crm-calendar-popover`：
  - 基于 `calendarToggleRef.current.getBoundingClientRect()` 计算 `top = rect.bottom + 6`（若底部空间不足 `< 360px` 则自动向上翻转或贴底裁剪 `Math.min(rect.bottom + 6, window.innerHeight - 376)`）、`left = Math.min(Math.max(12, rect.left), window.innerWidth - 384)`。
  - 点击浮层外部（排除 `.select-menu` 年月下拉菜单内部点击）自动关闭；按 `Esc` 优先收起展开的年月下拉框，再按 `Esc` 收起日历浮层并归还焦点，绝不误关背后的聊天侧抽屉。
