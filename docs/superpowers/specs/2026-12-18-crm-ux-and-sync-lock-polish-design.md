# 半托头程CRM — 合并弹窗修复、同步零长锁、侧边栏折叠、Tag 动画与跨天原文交互设计说明

## 1. 背景与目标

基于 Schema 41（`a52fbac`）实机使用反馈，本次集中解决 3 项功能缺陷与 4 项高频交互体验问题：

1. **「合并公司」弹窗排版崩坏**：`CompanySearchCombobox.tsx` DOM 类名与 `v2.css` 选择器不一致，导致搜索框缩成原生窄框、候选列表退化为原生灰色 `<button>` 并排平铺撑高弹窗。
2. **「正在同步微信消息…」期间数据库被锁（`database is locked`），无法修改非业务人员身份**：`source/repository.py:archive_metadata`、`operations/worker.py:refresh_activity` 与 `_complete_source` 在单个 `BEGIN IMMEDIATE` 写事务内执行全库元数据循环与数万条消息活跃度推导，长时占用 SQLite 唯一写锁。
3. **「回到最新」定位偏差**：`MessageBrowser` / `MessageTimeline` 在 `date_latest=true` 时滚到当天群聊最底部（别人更晚发的无关消息），而非当前联系人或该公司主沟通人（`primary_contact_id`）本人的最新一条消息。
4. **聊天原文侧抽屉不自动收起**：切换左侧主导航 Tab、从公司详情返回列表、切换公司详情子 Tab，或点击抽屉外侧空白区域时，浮层抽屉未自动收起。
5. **日期展示不明显 & 跨天看聊天记录繁琐**：聊天流内 `.timeline-day` 仅为浅灰小字，且缺少「上一活跃日 / 下一活跃日」快捷翻页、近期活跃日期胶囊条与「跨天连续滚动」模式。
6. **左侧侧边栏不支持折叠**：窄屏或浏览 6 列公司宽表时无法收起左侧导航栏释放横向空间。
7. **Tag / Tab 切换缺少过渡动画**：跟进待办场景 Tab、公司档案阶段胶囊、公司详情子 Tab 切换生硬，未统一复用 `motion/react` 弹簧指示器。

## 2. 方案选型（Approaches）

- **方案 A（采纳）**：
  - **同步写锁瘦身**：`archive_metadata` 拆分为短事务微批次（联系人批次 + 每 25 个会话一批次 + `executemany`），`refresh_activity` 与 `_complete_source` 先在事务外完成全量只读推导再开启极短写事务落库（`< 30ms`），同时将 `busy_timeout` 提升至 `30000ms` 并在 `transaction` / `atomic_transaction` 中统一加入瞬时 `SQLITE_BUSY` 退避重试。
  - **合并下拉框**：对齐 `.bento-combo-*` 类名并通过 `createPortal` 渲染定宽浮动候选列表（`z-index: 160`），既不撑高弹窗也不被弹窗裁剪。
  - **原文定位与跨天浏览**：`read_calendar` 新增 `active_days`（跨月全量活跃日期升序列表）与 `latest_focus`（公司范围优先主沟通人最新发言 -> 其他绑定沟通人最新发言 -> 私聊最新消息）；前端「回到最新」精准聚焦 `latest_focus.message_id`，顶部升级为「选择日期 + ‹ 上一活跃日 / 醒目日期星期徽章 / 下一活跃日 › + 跨天连续开关 + 近期活跃日期快捷胶囊」，消息流内升级为吸顶胶囊日期分隔横幅。
  - **抽屉生命周期、可折叠侧边栏与 Tag 动画**：主导航切换/返回列表/子 Tab 切换及抽屉外点击（排除日历浮层、下拉菜单、大图预览与原文触发按钮）均自动收起抽屉；侧边栏支持 `232px <-> 68px` 展开收起并持久化到 `localStorage`；全站 Tab/Tag 统一接入 `motion/react` 共享 `layoutId` 弹簧胶囊过渡。
- **方案 B（弃用）**：仅调大 `busy_timeout` 而不拆分 `archive_metadata` / `refresh_activity` 大事务，或强制所有时间线无条件切为无日期模式（前者在数万群成员库上仍会阻塞事件循环与写锁，后者会破坏显式按日核查与现有日历测试契约）。

## 3. 核心架构与接口变更

### 3.1 同步期间零长写锁（`source/repository.py`, `contacts/activity.py`, `operations/worker.py`, `storage/db.py`）
- `open_db` / `open_existing_db`：`PRAGMA busy_timeout=30000`（`timeout=30`）。
- `source/repository.py:transaction(conn)` 与 `v2/company_links.py:atomic_transaction(conn)`：顶层 `BEGIN IMMEDIATE` 遇到 `locked` / `busy` 时执行最多 8 次渐进退避重试。
- `archive_metadata`：
  1. 短事务 1：`start_metadata` + 批量归档 `contacts`；
  2. 短事务 2..K：按每批 `25` 个 `conversations` 分段提交群成员与昵称证据（批内使用 `executemany` 替代逐行单条 INSERT）；
  3. 短事务 K+1：`finish_metadata`。
- `refresh_activity(conn, account)`：若外层未开启事务，先在事务外执行只读 `derive_activity(conn, account)`；若 `scope_activity_generation` 已是最新 `generation` 则零写入直接返回，否则仅在 `DELETE + executemany INSERT` 阶段加极短 `transaction(conn)`（`worker.py` 直接调用 `refresh_activity(conn, ...)` 而不再在外层套大事务）。
- `_complete_source`：先在事务外完成 `decisions` 与 `assess_sync` 只读评估，再进入 `with transaction(conn):` 校验 `_owned` 并写入 `operation_items` / `operations`。

### 3.2 原文 `latest_focus` 与跨月 `active_days`（`messages/calendar.py`）
- `GET /api/contacts/{contact_id}/message-calendar` 响应在保留原字段基础上新增：
  - `active_days: list[str]`：该联系人/公司全部有发言（或无发言时私聊有消息）的北京时间日期升序数组（上限最近 240 个活跃日）。
  - `latest_focus: {"day": str, "message_id": str} | None`：
    - 若 `contact_id` 为 `company:<company_id>`，先查 `companies.primary_contact_id` 在 `allowed` 会话中的最新一条非系统/非撤回发言；若无则查该公司任意绑定沟通人的最新发言；仍无则查 `private` 会话最新一条消息。
    - 若为单联系人，先查该联系人在 `allowed` 会话中的最新一条发言；若无则查 `private` 会话最新消息。

### 3.3 前端交互规范
- **合并公司 `CompanySearchCombobox`**：输入框占满 `100%` 宽度（`.bento-combo-input`），展开时通过 `createPortal` 渲染 `.bento-combo-menu`（`position: fixed; z-index: 160`），每项 `.bento-combo-opt` 纵向排列展示主标题、副标题与阶段徽章。
- **聊天原文抽屉自动收起**：
  - `App.tsx`：主导航切换（`setPage`）、公司详情返回（`onBack`）自动关闭抽屉；
  - `CompanyBentoRoom.tsx`：切换 `备货与待办 / 店铺与沟通人` 子 Tab 时调用 `onCloseChat?.()` 自动关闭抽屉；
  - `CompanyChatDrawer.tsx`：监听 `document` `pointerdown`，点击 `.bento-chat-drawer` 外部时关闭抽屉，但排除 `.crm-calendar-popover`、`.select-menu`、`.lightbox-backdrop`、`[role="dialog"]` 以及带 `[data-chat-drawer-trigger]` 属性的打开原文按钮。
- **醒目日期栏与跨天浏览**：
  - 顶部日期栏提供 `选择日期`、`上一活跃日`（`‹`）、醒目日期胶囊（含 `<h3>YYYY / MM / DD</h3>` 与星期提示）、`下一活跃日`（`›`）、`跨天连续` 切换按钮与 `回到最新`；当存在多个活跃日时展示最近 6 个活跃日快捷胶囊，一键跳日或切入 `跨天连续`（`day=undefined`）上下无限跨天滚动。
  - 消息流内 `.timeline-day` 升级为吸顶居中高对比胶囊分隔条（附带星期几展示）。
- **左侧可折叠侧边栏 & Tag 切换动画**：
  - `.app-shell.is-sidebar-collapsed` 宽度平滑收窄至 `68px`（记忆于 `localStorage["eu-desk-sidebar-collapsed"]`），收起态仅展示 Temu 图标、居中导航图标（含 `title` 提示）、在线状态圆点与单按钮明暗切换。
  - `WorkspaceOverviewPage`（4 场景 Tab）、`CompanyArchivePage`（6 阶段 Tab）、`CompanyBentoRoom`（2 详情子 Tab）统一接入 `motion.span` `layoutId` 弹簧滑动胶囊与面板淡入微移过渡。
