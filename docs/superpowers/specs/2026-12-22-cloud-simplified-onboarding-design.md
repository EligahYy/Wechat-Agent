# 半托头程CRM 云端共用版极简化改造设计（v2.1：自助绑号 · 昵称选号与物理撤回 · 去公海合并池 · 联系人默认我的微信）

## 1. 背景与目标

基于 `v2.0` 首次实机预览反馈，原有「管理员手动填 `wxid` 签发令牌」以及「负责人指派 / 待指派公海 / 客户移交」链路过重，且多同事接入后全量通讯录上云会造成「联系人身份」页涌入大量陌生联系人，选错私人微信号时也缺乏自助物理撤回手段。

本次 `v2.1`（`Schema 44`）聚焦四项极简化重构：
1. **彻底去掉公海与负责人指派（公司档案合并同一共享池）**：删除全站负责人筛选、客户指派、跨区默认接收人及离职移交；按账号授权大区（欧区 `EU-FH` / 美区 `FH`）全员共享可见、协同跟进，私聊原文仅保留 `私聊（同事名 ↔ 客户名）` 标签区分是谁沟通的。
2. **账号登录 → 免克隆一键安装采集器 → 按微信昵称选号自动绑定**：管理员只负责开账号密码与勾选大区；成员登录后直接下载双击 `.command` 脚本或复制单行 `curl | bash`（云端自包含下发采集运行包，免克隆私有代码库），终端列出本机微信 **`昵称 + 最近 3 个会话名预览`** 供选择，选定后 `wx-cli --account <wxid>` 锁定该微信号并自动回传绑定到当前登录账号。
3. **黑名单 + 不推僵尸通讯录 + 选错微信号一键物理撤回清库**：不做易漏单的关键词白名单过滤，保留工作微信 + 黑名单机制；采集端仅同步近 30 天（及后续）有实际消息往来的活跃会话联系人（绝不上传无对话的历史僵尸好友）；若手滑绑错微信号，本人在网页「设置」或终端 `wechat-collector unbind --purge` 可一键解绑并按 `collector_wxid` 物理粉碎该号上传的全部私聊、独占群消息、联系人、空公司与全文索引。
4. **「联系人身份」默认只看「我的微信」**：云端模式下默认按当前登录账号绑定的工作微信过滤（100% 仅看自己微信里聊过的人），支持一键切换「本区全部」（严格限定当前欧/美大区并标注 `来自：某某微信`），且普通成员可自助拉黑并物理移除本人误同步的私人联系人。

## 2. 非目标与约束

- **非目标**：不做基于业务关键词的采集端消息白名单（防止漏掉刚加好友尚未聊到关键词的新客户）；不上传图片/文件二进制。
- **兼容性约束**：平滑升级已有 `Schema 43` 数据库至 `Schema 44`（无需删库重建）；保留 `CRM_MODE=local` 单机版原有全部行为与测试不变；前端 `v2/` 与 `cloud/` 保持零原生 `<select>`。

## 3. 方案对比与选定决策

- **日常同步范围**：放弃「采集端关键词白名单准入」（易漏新客），选定**「专用工作微信 + 仅同步活跃会话联系人（不推僵尸通讯录）+ 个人/全局黑名单 + 整号物理撤回补救」**。
- **采集器分发与绑号**：放弃「管理员预填 `wxid` + 依赖本机 `git clone`」，选定**「登录态专属 `bind_token` + 云端自包含下发 `bundle.tar.gz` + 终端按昵称（含会话预览）选号后调 `/api/collector/v1/bind` 自动签发席位令牌并绑定账号」**。

## 4. 核心模块设计

### 4.1 Schema 44 与整号溯源物理撤回 (`unbind-purge`)
- 新增表 `cloud_user_bind_tokens(user_id PRIMARY KEY, token_hash UNIQUE, raw_token, created_at, updated_at)`：每个云端登录账号拥有可随时重置的自服务安装绑定令牌。
- `messages` 表新增 `ingested_by_wxid TEXT NOT NULL DEFAULT ''`：记录首次将该消息写入云端的工作微信号 `collector_wxid`。
- **整号撤回清库 `purge_and_unbind_collector(conn, collector_wxid)`**：
  1. 物理删除所有 `priv:<collector_wxid>:*` 私聊会话及其消息、游标、FTS5 索引与 `conversation_collectors` 记录；
  2. 找出仅由该 `collector_wxid` 独占采集的群会话（`conversation_collectors` 中无其他采集器），物理删除这些群会话及其全部消息、`group_members` 与 FTS5 索引；对还有其他同事采集器共在的共享业务群，仅移除该号的 `conversation_collectors` 关联并保留共享群完整消息（避免因首发去重归属导致活跃业务群历史出现空洞，`ingested_by_wxid` 保留用于写入溯源审计）；
  3. 删除该号的 `contact_collector_remarks` 与 `collector_resync_tasks`；
  4. 清理不再有任何剩余消息、其他采集器备注或有效群关联的孤立 `contacts` 及无剩余联系人的孤立 `companies`；
  5. 删除 `collector_accounts` 中该 `collector_wxid` 行，使原采集令牌立即失效。

### 4.2 自包含一键安装与按昵称选号
- 云端新增：
  - `GET /api/cloud/me/collector-onboarding`：返回当前登录用户的 `bind_token`、单行终端安装命令、`.command` 脚本下载链接及当前已绑定席位列表。
  - `POST /api/cloud/me/collectors/{collector_wxid}/unbind-purge`：本人（或管理员）一键解绑并物理清空该微信号上云记录。
  - `GET /api/collector/v1/install.sh?token=<bind_token>` 与 `GET /api/collector/v1/install.command?token=<bind_token>`：免仓库自引导安装脚本。
  - `GET /api/collector/v1/bundle.tar.gz?token=<bind_token>`：服务端内存打包轻量采集运行时（`pyproject.toml`、`src/wechat_agent`、`patches/wx-cli`、`scripts/install-wx-cli.py`、`scripts/wx_key_macos_42.py`）。
  - `POST /api/collector/v1/bind`：校验 `bind_token`，将选定的 `collector_wxid` 与微信昵称自动注册到 `collector_accounts`（`owner_user_id = user.user_id`，`default_region = user.allowed_regions[0]`），返回专属 `collector_token`。
- 客户端 `wechat-collector` CLI 新增：
  - `discover-accounts`：探测本机运行中或本地 `xwechat_files` 目录下的微信账号，通过 `wx-cli` 读取每个账号的 **`昵称 + wxid + 最近 3 个会话名预览`**，在 `/dev/tty` 展示编号列表支持输入序号或昵称匹配选择；
  - `bind`：向 `/api/collector/v1/bind` 完成自动绑定并写出 `0600` 权限 `~/.wechat-agent-collector/config.json`（写入 `expected_wxid`）；LaunchAgent `com.temucrm.wx-cli-serve` 显式追加 `--account <collector_wxid>`；
  - `unbind --purge`：本机终端一键调用云端撤回清库并停止卸载 LaunchAgent。

### 4.3 去公海合并池与「联系人身份」默认我的微信
- **公司与待办接口 (`v2_companies.py`, `messages.py`)**：云端模式下去掉 `rep` 的 `owner_user_id == user.user_id` 限制与单人 `403` 墙，仅校验 `region in user.allowed_regions`。同大区所有公司档案与跟进待办合并为单一共享池。
- **采集端去僵尸好友 (`pusher.py`)**：先扫描同步窗口内实际有新消息的私聊与群聊，仅提取实际参与会话的 `peer_wxid` 与群内发言人 `sender_id` 上传 `contacts`，不再全量遍历上传通讯录静默好友。
- **联系人名录 (`GET /api/v2/contacts/directory`)**：新增 `scope: "mine" | "region" = "mine"` 与 `region: "eu" | "us" | None = None`。`scope="mine"` 仅返回当前用户所绑定 `collector_wxid` 关联过的联系人；`scope="region"` 返回当前大区全部活跃联系人并附带 `collector_labels`（如 `["小张微信"]`）。`POST /api/v2/contacts/purge` 允许普通成员对本人采集范围内的联系人自助执行拉黑与物理移除。
- **前端精简**：
  - 移除 `WorkspaceOverviewPage`、`CompanyArchivePage`、`CompanyBentoRoom` 中的 `OwnerPickerMenu`、负责人标签与批量指派按钮；
  - 未绑定采集器时在工作台顶部与「设置」页展示一键下载 `.command` / 复制安装命令引导卡；已绑定时在「设置」页提供「解绑并清除该号全部上云数据」（带二次确认）；
  - 「联系人身份」页顶部在云端模式下增加 `我的微信`（默认）/ `本区全部` 切换胶囊；
  - 管理员「团队与采集」页去掉公海默认接收人、客户移交及手动填 `wxid` 表单，简化为「团队账号管理 + 已绑定采集器状态（含强制解绑清库）+ 全局黑名单与云端模型」。
