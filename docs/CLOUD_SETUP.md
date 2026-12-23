# 云端共用版部署与团队使用指南（`CLOUD_SETUP.md`）

适用于 **10 人左右欧区（`EU`）/ 美区（`GLO`）半托头程团队** 在 **腾讯云轻量应用服务器（`2核 2GB / 40GB SSD / 3Mbps`）** 上通过 **公网 IP 直连（免买域名、免备案）** 部署共用工作台，并由成员各自 Mac 后台静默同步工作微信纯文本会话。

## 1. 云主机资源与架构要点

- **低内存稳态运行**：前端在本地开发机预构建为 `frontend/dist`（不在 `2核 2GB` 云机运行 Node 编译）；`deploy-cloud.sh` 自动挂载 `2GB /swapfile`，后端单进程 `--workers 1` + SQLite WAL，常驻内存约 `320MB ~ 480MB`。
- **纯文本轻量同步**：采集器默认每 **3 分钟（`180s`）** 增量推送一次纯文本、引用回复正文与文件名占位符（如 `[文件: 德国箱单.xlsx]`），不上传图片/文件二进制；兼容官网版 macOS 微信 `4.1.7+ ~ 4.2.x+`，首次接入默认全量同步历史会话。
- **低成本 AI 账本**：`deepseek-flash` 自动关闭推理思考 Token 消耗，按公司维护精简结构化记忆账本（`CompanyMemoryDoc`），10 人团队月均 API 费用约 `15 ~ 38 元`。

## 2. 部署到腾讯云与初始化数据

### 第一步：放行防火墙端口
在腾讯云控制台「防火墙」仅放行入站 **`TCP 22`**（SSH）、**`TCP 80`** 与 **`TCP 443`**（Caddy `tls internal` 自动签发公网 IP HTTPS 证书并导出 `.cloud-data/collector-ca.crt`）。**切勿开放 `8000` 端口**。

### 第二步　准备单机版底库

在 Mac 仓库根目录构建前端。若要从已有单机版起步，请在最后一次编辑完成后执行下面的快照步骤。请先确认库中只包含可以交给团队使用的工作微信数据。整库包含原文、历史修订和设置，附件文件和 macOS 钥匙串不会随库上传。

```bash
npm --prefix frontend ci
npm --prefix frontend run build

umask 077
DB="$HOME/Library/Application Support/Wechat-Agent/archive.sqlite3"
SNAP=$(mktemp -d)
sqlite3 -readonly "$DB" ".backup '$SNAP/archive.sqlite3'"
sqlite3 -readonly "$SNAP/archive.sqlite3" 'SELECT account_id,display_name FROM accounts; SELECT count(*) FROM messages; SELECT count(*) FROM companies; PRAGMA quick_check;'
```

确认账号唯一、消息和公司数量符合预期，最后输出 ok。SQLite 在线备份包含 WAL 中已提交的变动。切换后，单机版中继续编辑的备注或公司资料不会再传到云端。

**本机试跑**可以在原来的启动命令中加上下面两项环境变量，替换旧的数据目录。只要目标已有 archive.sqlite3，服务就继续使用原库。不要将单机版目录用作云端数据目录。

```bash
export WECHAT_AGENT_DATA_DIR="$PWD/.local/cloud-base-test"
export CRM_INIT_SEED_DB="$HOME/Library/Application Support/Wechat-Agent/archive.sqlite3"
```

### 第三步　上传并启动

下面示例假定云主机已安装 Docker 和 Docker Compose v2，且 SSH 主机身份已核实。替换示例 IP 后，在上一步同一终端中执行。快照单独通过 SSH 传输，不进入代码仓库或 Docker 构建上下文。

```bash
IP=203.0.113.10
rsync -avz --exclude '.git' --exclude '.venv' --exclude 'frontend/node_modules' --exclude '.local' --exclude '.cloud-data' --exclude '*.sqlite3*' --exclude '.env*' --exclude '*.vault' \
  ./ "ubuntu@$IP:/opt/Wechat-Agent/"
REMOTE=$(ssh "ubuntu@$IP" 'mktemp -d')
scp "$SNAP/archive.sqlite3" "ubuntu@$IP:$REMOTE/archive.sqlite3"
ssh -t "ubuntu@$IP" "cd /opt/Wechat-Agent && sudo bash scripts/deploy-cloud.sh --public-ip $IP --base-db '$REMOTE/archive.sqlite3'"
```

全新空白部署可省略快照、上传快照和 --base-db 参数。部署脚本用 --base-db 显式指定底库，兼容旧参数 --seed-db。若目标已有数据库或待处理快照，指定底库会停止部署。普通升级不要传这两个参数。

首次启动时 seed_from_local 在临时副本上升级表结构，保留原公司 ID、角色锁、备注、店铺、订单、待办和消息。它将单机账号映射到 cloud_shared，私聊按工作微信隔离，原隔离名单绑定到初始管理员，默认区域为欧区。核对记录数量、外键和 SQLite 完整性后，才在 .cloud-data/crm 下生成正式 archive.sqlite3。投放的 init_seed.sqlite3 归档为 init_seed.sqlite3.done。预留足够空间存放快照、正式库及临时 WAL。

**验收与回退**　用部署输出的管理员账号登录，先核对重点公司的阶段、备注、订单和待办，再由同一管理员绑定原工作微信。首次全量回放会按会话与微信消息 ID 去重，推送条数可能高于新增条数。后续消息由采集器增量同步。若已有云库，先保留原服务的数据目录、密钥和备份，在独立目录验证底库。验收失败时停止新实例，切回原目录与原配置。切换后新增的云端编辑需要另行保留。确认验收后将各处快照按敏感备份管理，及时清理传输副本，勿公开分享。

### 第四步　核验 HTTPS 根证书

使用 Caddy 内置证书时，管理员通过已核实的 SSH 连接取回公开根证书，核对 SHA-256 指纹，再安全分发给同事。不要分发根私钥。

```bash
mkdir -p "$HOME/.wechat-agent-collector"
ssh "ubuntu@$IP" "sudo cat /opt/Wechat-Agent/.cloud-data/collector-ca.crt" > "$HOME/.wechat-agent-collector/collector-ca.crt"
openssl x509 -in "$HOME/.wechat-agent-collector/collector-ca.crt" -noout -fingerprint -sha256
```

每台 Mac 将已核实的证书保存在上述位置，并在浏览器中信任已核验的根证书。安装命令和采集器都校验证书。使用公开受信任证书时无需此文件。本机开发允许通过回环地址使用 HTTP。

## 3. 管理员首次后台配置

用 `admin` 登录 `https://<腾讯云公网IP>`，进入左侧 **「应用后台管理」**：

1. **云端 AI 模型与自动整理配置**：点击「配置云端模型」，填写接口地址 `https://api.deepseek.com/v1`、模型 ID `deepseek-flash` 与 API Key（加密保存于 `.cloud-data/crm/cloud_credentials.vault`，普通成员不可见）。同卡片内由管理员统一开关 **云端 AI 自动整理** 并选择间隔（`30分钟 / 60分钟 / 2小时 / 4小时 / 8小时 / 12小时 / 每天`，默认每 **60 分钟** 自动整理有新消息的公司档案）；普通成员仅展示自动整理状态并支持手动点击 **「立即整理」**。
2. **开通成员账号**：在「团队成员账号」为同事创建登录名、显示姓名、初始密码，并勾选授权大区（`欧区` / `美区` 或双区）。无需管理员手工查填同事微信 `wxid`。
3. **工作微信在线监控**：同事安装采集器后会自动出现在「已绑定工作微信监控」列表中；如需重拉某席位全量历史，可点击该席位右侧「全量补拉历史」。

## 4. 团队其他人接入与日常使用流程

同事**无需安装代码仓库或开发环境**，只需在自己的办公 Mac 上完成以下操作：

1. **关闭微信自动升级**：确保使用**官网版 macOS 微信**（`4.1.7+ ~ 4.2.x+`）登录**工作微信**，打开微信「设置 -> 通用」取消勾选「有更新时自动升级微信」。
2. **复制专属安装命令到终端运行**：
   - 浏览器打开 `https://<腾讯云公网IP>`（先按上文完成证书核验），用管理员分配的账号密码登录；
   - 进入左侧 **「设置 -> 我的工作微信采集状态」**，点击 **「一键复制安装命令」**（底层与 `scripts/install-mac-collector.sh` 同源）；
   - 打开 Mac「终端（Terminal）」粘贴并回车。
3. **核对昵称选择工作微信号**：
   - 终端会扫描本机微信并展示 `[序号] 微信昵称 (wxid) · 最近会话预览`；
   - 输入对应序号回车后，自动注册独立本机只读数据源守护进程与采集同步守护服务（开机后台静默运行，全量同步工作会话）。
4. **个人同步黑名单与防误绑保护**：
   - **按备注/昵称搜索拉黑**：在 **「设置 -> 我的同步黑名单」** 切换「个人联系人 / 微信群聊」，输入关键字即可按备注名、微信昵称或群名下拉点选对象并点击「添加黑名单」。该黑名单仅对本人微信号生效，添加后立即清除本人已同步的该对象私聊且后续不再采集（按精确 `wxid` 隔离，不会误伤同名其他客户）。
   - **切号自动熔断**：同一台 Mac 临时切到私人微信号时，采集器自动暂停推送。
   - **绑错私人号一键清库**：若不慎绑错私人微信号，在 **「设置」** 点击 **「选错微信号？解绑并清除该号上云数据」**，即可一键吊销令牌并物理删除该微信号已上传的全部私聊与孤立数据，随后重新粘贴安装命令选回工作微信即可。

## 5. 代码更新与每日热备

- **平滑更新版本**：本地 Mac 修改或拉取新代码 -> `npm --prefix frontend run build` -> `rsync` 同步至云机 `/opt/Wechat-Agent/` -> 云机再次执行 `sudo bash scripts/deploy-cloud.sh --public-ip <腾讯云公网IP>`（线上 `.cloud-data/` 数据与登录密钥不受影响）。
- **每日定时热备**：在云主机执行 `crontab -e` 添加：
  ```cron
  30 3 * * * /bin/bash /opt/Wechat-Agent/scripts/backup-cloud-sqlite.sh >> /opt/Wechat-Agent/.cloud-data/backups/backup.log 2>&1
  ```
