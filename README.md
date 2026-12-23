# 半托头程CRM

面向 **欧区（`EU`）/ 美区（`GLO`）半托头程团队** 的微信客户跟进工作台（支持 **云端团队共用版 `v2.1`** 与 **macOS 单机版 `v1.0.1`**，SQLite `Schema 44`）。只读采集工作微信纯文本会话，以**客户公司**为核心聚合多沟通人、多店铺、`EU-FH` / `FH` 备货批次、结构化记忆账本与每日跟进待办；**绝不代发任何微信消息**。

## 一、部署到云端与历史数据初始化（腾讯云轻量 `2核 2GB`，免域名）

1. **放行云主机端口**：在腾讯云防火墙仅开放 `TCP 22`、`TCP 80`、`TCP 443`（**切勿开放 `8000`**）。
2. **在本地 Mac 编译前端并（可选）放入历史初始化数据**：
   - 前端必须在本地预先打包（`frontend/dist` 不进 Git 仓库，也不在 `2核 2GB` 云机上编译以防内存溢出）：
     ```bash
     npm --prefix frontend ci
     npm --prefix frontend run build
     ```
   - **初始化单机版历史数据（自动一次性）**：若需把单机版已整理好的公司、联系人身份与黑名单作为云端初始底表，只需在首次上传前把本机库拷为项目根目录的 `init_seed.sqlite3`：
     ```bash
     cp "$HOME/Library/Application Support/Wechat-Agent/archive.sqlite3" ./init_seed.sqlite3
     ```
     > 云端**仅在首次启动时自动导入唯一一次**，导入完成后立即归档为 `init_seed.sqlite3.done` 并写入永久锁定标记；后续无论重启或更新代码重部署多少次，均不会覆盖团队线上维护的数据。
3. **同步至云主机并一键拉起服务**：
   ```bash
   # 本地 Mac 上传代码、预构建前端与可选的 init_seed.sqlite3
   rsync -avz --exclude '.git' --exclude '.venv' --exclude 'frontend/node_modules' --exclude '.local' --exclude '.cloud-data' \
     ./ ubuntu@<腾讯云公网IP>:/opt/Wechat-Agent/

   # SSH 登录云主机（需已装好 Docker 与 Docker Compose 插件）一键启动
   ssh ubuntu@<腾讯云公网IP> "cd /opt/Wechat-Agent && sudo bash scripts/deploy-cloud.sh --public-ip <腾讯云公网IP>"
   ```
   终端会输出访问地址 `https://<腾讯云公网IP>` 与首次随机生成的 `admin` 初始密码（保存在云机 `deploy/cloud/.env`）。
4. **管理员首次登录后台（仅 2 步）**：
   - 浏览器打开 `https://<腾讯云公网IP>`（公网 IP 自签 HTTPS 证书首次点「高级 -> 继续前往」），用 `admin` 登录后进入左侧 **「应用后台管理」**：
     1. **配置云端 AI 模型与自动整理**：点击「配置云端模型」填入 `https://api.deepseek.com/v1`、`deepseek-flash` 与 API Key；管理员可在该卡片统一管理 **云端 AI 自动整理** 开关与间隔（默认开启、每 **60 分钟** 自动整理一次，支持 `30分钟 ~ 每天` 7 档），普通成员顶部仅显示运行状态并可随时点击 **「立即整理」**。
     2. **创建团队成员账号**：在「团队成员账号」为每位同事添加用户名、姓名、初始密码与可访问大区（`欧区 EU` / `美区 GLO`）。

## 二、团队其他人怎么使用（无需拉代码，1 分钟接入）

1. **桌面微信准备**：同事在各自 Mac 安装**官网版微信**（兼容 `4.1.7+ ~ 4.2.x+`，勿用 App Store 版），登录**工作微信**，并在微信「设置 -> 通用」**取消勾选「有更新时自动升级微信」**。
2. **一键绑定工作微信采集器**：
   - 同事用自己账号登录 `https://<腾讯云公网IP>`，进入 **「设置 -> 我的工作微信采集状态」** 点击 **「一键复制安装命令」**；
   - 打开 Mac「终端」粘贴回车，按终端列出的**微信昵称与最近会话预览**输入序号确认工作微信，即自动完成绑定、后台开机自启（默认每 **3 分钟** 增量推送一次纯文本新消息）与全量历史文本同步。
3. **日常隐私保护与自救机制**：
   - **个人同步黑名单**：在 **「设置 -> 我的同步黑名单」** 可直接按**备注名、微信昵称或群名称**实时搜索私人好友或非业务群加入黑名单（仅作用于本人微信，立即清理已传私聊且后续永不上传）。
   - **切号自动熔断**：同一台 Mac 临时切换登录私人微信时，采集器自动识别微信号不匹配并暂停推送。
   - **选错微信号一键清库**：若安装时误绑了私人微信，在「设置」页点击 **「选错微信号？解绑并清除该号上云数据」** 即可物理清空该号上传的全部私聊与孤立档案，随后重新复制命令绑定工作号即可。
4. **团队日常跟进协同**：
   - 同大区同事共享统一的 **`跟进待办`**（`待响应 / 破冰与触达 / 报价攻坚 / 核单与老客 / 全部`）与 **`公司档案`**；跨区聊出对侧明确需求（如欧区号出现明确美国仓/美森询价，或美区号出现 `EU-FH` 需求）自动在对侧生成 `跨区线索`。
   - **`联系人身份`** 默认只显示「我的微信」联系人，右上角可随时切换「本区全部」。

## 三、后续更新与日常备份

- **更新云端代码**：在本地 Mac 拉取最新代码执行 `npm --prefix frontend run build` 后，重新运行上面的 `rsync` 与 `sudo bash scripts/deploy-cloud.sh --public-ip <腾讯云公网IP>` 即可平滑滚动重启（`.cloud-data/` 下线上数据库与密钥完整保留）。
- **每日自动热备**：在云主机 `crontab -e` 添加一行，每日凌晨无锁备份 SQLite 并保留近 14 天归档：
  ```cron
  30 3 * * * /bin/bash /opt/Wechat-Agent/scripts/backup-cloud-sqlite.sh >> /opt/Wechat-Agent/.cloud-data/backups/backup.log 2>&1
  ```
- **macOS 单机版启动**（仅个人本机独立使用时）：
  ```bash
  bash scripts/deploy-local.sh   # 首次初始化本机环境
  bash scripts/start-local.sh    # 日常一键启动本机工作台 (127.0.0.1:8765)
  ```

## 四、文档与开发自检

- 详细说明：[云端部署与采集详情 (`docs/CLOUD_SETUP.md`)](docs/CLOUD_SETUP.md) · [运营使用手册 (`docs/USER_GUIDE.md`)](docs/USER_GUIDE.md) · [Mac 单机版手册 (`docs/MAC_SETUP.md`)](docs/MAC_SETUP.md) · [功能与架构索引 (`docs/README.md`)](docs/README.md)
- 本地测试与构建：
  ```bash
  .venv/bin/python -m pytest -q
  npm --prefix frontend run test:unit -- --run
  npm --prefix frontend run build
  ```
