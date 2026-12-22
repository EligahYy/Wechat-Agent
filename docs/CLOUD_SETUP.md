# 半托头程CRM 云端共用版部署与 Mac 采集器接入指南（`CLOUD_SETUP.md`）

本手册面向 **10 人左右欧区 / 美区半托头程团队**，说明如何在 **腾讯云轻量应用服务器（入门型 `2核 2GB / 40GB SSD / 3Mbps / 200GB月流量`）** 上通过 **公网 IP 直连（免域名购买、免备案等待）** 部署云端共用工作台，并在每位同事的 Mac 上部署静默纯文本微信采集器（兼容 macOS 微信 `4.1.7+ ~ 4.2.x+`）。单机版部署说明请参见 [Mac 一键部署与启动手册 (`MAC_SETUP.md`)](MAC_SETUP.md)。

## 1. 资源与成本基线（腾讯云 `2核 2GB` + `deepseek-flash`）

1. **云主机内存与磁盘护栏（`2核 2GB / 40GB SSD`）**：
   - 前端静态文件在本地开发机预先打包为 `frontend/dist`，云端镜像直接拷贝静态产物（**严禁在 `2核 2GB` 云机运行 Node 前端编译**，彻底消除内存峰值溢出）。
   - `scripts/deploy-cloud.sh` 自动创建并挂载 **`2GB /swapfile`**，后端 `uvicorn` 固定 `--workers 1` 单进程结合 SQLite WAL（`busy_timeout=15000`），容器常驻内存稳定在 `320MB ~ 480MB`。
   - 一期仅同步**纯文本消息与文件名称占位符**（如 `[文件: 德国45箱箱单.xlsx]`、`[图片]`），不上传图片/文件二进制。10 人团队全年 SQLite 数据体积约 `1.2GB ~ 2.5GB`，`3Mbps / 200GB月流量` 与 `40GB SSD` 富余充足。
2. **`deepseek-flash` 月度 AI 费用估算**：
   - 云端自动为所有 `deepseek-*flash*` 模型显式注入 `thinking={"type": "disabled"}`（关闭推理思考 Token 消耗），结合每家公司 `< 4.5KB` 的结构化记忆账本（`CompanyMemoryDoc`）与 `noop` 零改写快返机制，85%+ 常规增量在 Step 1 单步完成。
   - 按 10 人团队每日活跃更新 150~250 家公司测算，结合 DeepSeek 前缀缓存命中，**全团队每月 API 总消耗约 `15 ~ 38 元/月`**。

## 2. 腾讯云轻量主机公网 IP 一键部署步骤

### 第一步：腾讯云控制台防火墙放行端口

在腾讯云轻量服务器「防火墙」页面仅放行以下入站端口（**切勿对外开放 `8000` 端口**）：
- `TCP 22`（SSH 运维管理）
- `TCP 80` 与 `TCP 443`（Caddy `tls internal` 公网 IP HTTPS 加密工作台与采集器推送入口）

### 第二步：在本地 Mac 预构建前端并上传至云主机

在本地开发机执行前端编译并将仓库同步至云主机 `/opt/Wechat-Agent`：

```bash
npm --prefix frontend ci
npm --prefix frontend run build
rsync -avz --exclude '.venv' --exclude 'frontend/node_modules' --exclude '.local' \
  ./ ubuntu@<腾讯云公网IP>:/opt/Wechat-Agent/
```

### 第三步：在云主机执行一键部署脚本

SSH 登录腾讯云主机，确保已安装 Docker 与 Docker Compose 插件后执行：

```bash
cd /opt/Wechat-Agent
sudo bash scripts/deploy-cloud.sh --public-ip <腾讯云公网IP>
```

脚本完成后会输出：
- 工作台访问地址：`https://<腾讯云公网IP>`
- 首次随机生成的 `admin` 初始密码（保存于 `deploy/cloud/.env`，权限 `600`）
- 导出的 Caddy 内置 TLS 根证书：`.cloud-data/collector-ca.crt`

> **浏览器与采集端信任公网 IP HTTPS 证书**：Caddy 使用 `tls internal` 为公网 IP 自动签发 TLS 证书。同事首次用浏览器访问 `https://<腾讯云公网IP>` 时可点「高级 -> 继续前往」，或双击导入下载的 `collector-ca.crt` 到 macOS「钥匙串访问 -> 系统」并设为「始终信任」，即可彻底消除浏览器证书提示并供采集端校验证书链。

## 3. 将现有单机版历史档案平滑迁入云端（可选）

若你此前已在单机版沉淀了欧区客户档案（`archive.sqlite3`），可将该文件拷贝至云主机后执行 `seed_from_local` 一键迁入云端共享池，系统会自动以 **0-Token** 为所有存量公司生成初始结构化记忆账本 `CompanyMemoryDoc`：

```bash
docker exec -i temucrm-api python3 -m wechat_agent.cloud.seed_from_local \
  --local-db /data/crm/local_backup.sqlite3 \
  --cloud-db /data/crm/archive.sqlite3 \
  --source-account <原单机绑定的工作微信wxid> \
  --owner-user-id <归属云端成员user_id> \
  --region eu
```

## 4. 管理员后台初始化（`应用后台管理` 极简账号开通）

使用 `admin` 登录 `https://<腾讯云公网IP>` 后，点击左侧 **「应用后台管理」**：

1. **配置云端 `deepseek-flash` 模型**：
   - 在独立的「云端 AI 模型配置」一栏点击 **「配置云端模型」**，接口地址填 `https://api.deepseek.com/v1`，模型 ID 填 `deepseek-flash`，粘贴 API Key 保存（密钥采用 PBKDF2 + HMAC 认证加密存储在云端 `.cloud-data/crm/cloud_credentials.vault`，普通业务员无权查看或修改）。
2. **仅需创建同事登录账号与授权大区（无需手工查填 `wxid`、无公海/指派负责人流程）**：
   - 在「团队成员账号」填写 `登录账号 + 显示姓名 + 初始密码` 并选择授权大区（`欧区` / `美区` 或双区）。
   - 同区同事共享统一的 **大区公司档案池与跟进待办池**（无需分配公海或指派负责人）；当美区工作号聊出欧区 `EU-FH` 需求时，系统自动在欧区池生成带 `跨区线索` 标签的公司档案。

## 5. 同事自助一键安装 Mac 采集器、按昵称绑定与选错微信号一键清库

### 第一步：微信客户端版本与防自动升级设置

1. 采集器全面兼容 **官网版 macOS 微信 `4.1.7+ ~ 4.2.x+`**（包括 `4.2.1.12` 等新版本；请勿使用 App Store 沙盒版微信），请提醒团队成员使用工作微信登录。
2. 安装后**务必打开桌面微信「设置 -> 通用」，取消勾选「有更新时自动升级微信」**，避免大版本静默升级破坏本地只读解密。

### 第二步：同事登录网页一键下载安装并按微信昵称自动绑定

同事无需拉取 GitHub 代码仓库：
1. 用管理员分配的账号密码登录 `https://<腾讯云公网IP>`；
2. 点击页面顶部引导条的 **「下载一键安装脚本」**（`.command` 文件，或复制备用终端一键命令粘贴到 Mac「终端」运行；底层同样支持在已有仓库下运行 `scripts/install-mac-collector.sh --server https://<腾讯云公网IP> --bind-token <绑定口令>`）；
3. 脚本自动从云主机拉取运行包、探测本机已登录微信，并列出 **`[序号] 微信昵称 (wxid) · 最近3条会话名称预览`**；
4. 同事输入序号或昵称确认工作微信后，脚本自动将该 `wxid` 与当前登录账号完成绑定并注册 `LaunchAgent`（`com.temucrm.wx-cli-serve --account <wxid>` 与 `com.temucrm.wechat-collector`）开机静默运行。

### 第三步：隐私防呆、选错号一键解绑清库与联系人管理

- **仅同步活跃沟通联系人（零僵尸通讯录）**：采集器仅同步近 30 天（或增量游标内）有实际消息往来的联系人与群发言人，绝不把微信通讯录里几百个零沟通历史好友或群潜水员推上云端。
- **「联系人身份」默认只看「我的微信」**：每位同事打开「联系人身份」默认仅展示自己工作微信同步的联系人（不会混入没见过的同事联系人），右上角可随时切换 `我的微信 / 本区全部`，发现个别私人好友可直接点击「永久移除」拉黑清库。
- **选错私人微信一键补救清库**：若同事安装时误选了个人微信，只需在网页 **「设置 -> 我的工作微信采集状态」** 点击 **「选错微信号？解绑并清除该号上云数据」**（或在 Mac 终端执行 `~/.wechat-agent-collector/venv/bin/wechat-collector unbind --purge`），云端立即吊销采集令牌并**物理删除该微信号上传的全部私聊、专属群聊、全文检索索引与孤立联系人/空壳公司**（多人共有的业务群不受影响），随后重新运行安装脚本选回工作微信即可。
- **切号自动熔断**：平时在同一台 Mac 临时切换登录个人微信时，本机守护进程与云端双重校验 `expected_wxid` 立即熔断暂停同步，私人聊天一条也不会上云。

## 6. 每日 SQLite 在线热备定时任务

在腾讯云主机配置 `crontab -e`，每天凌晨 03:30 对 WAL 模式下的 `archive.sqlite3` 执行无锁在线热备并保留最近 14 天压缩归档：

```cron
30 3 * * * /bin/bash /opt/Wechat-Agent/scripts/backup-cloud-sqlite.sh >> /opt/Wechat-Agent/.cloud-data/backups/backup.log 2>&1
```
