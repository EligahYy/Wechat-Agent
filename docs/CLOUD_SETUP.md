# 半托头程CRM 云端从 0 到 1 部署与运维文档（`CLOUD_SETUP.md`）

本文档提供 **腾讯云轻量应用服务器（`OpenCloudOS 9` · `锐驰型 2核 2GB / 40GB SSD / 200Mbps 峰值`）** 从选购、初始化环境、上传启动到团队 Mac 接入的完整 0→1 操作手册（同样兼容 Ubuntu 24.04）。后端采用单进程 `--workers 1` + SQLite WAL + Caddy `tls internal` 自动签发公网 IP HTTPS 证书（无需购买域名）。

## 1. 购买服务器与端口防火墙规划（重要）

1. **选购建议（对应腾讯云轻量控制台）**：
   - **镜像**：`基于操作系统镜像 -> OpenCloudOS -> OpenCloudOS 9`（默认管理员登录用户名为 `root`）。
   - **地域与规格**：如 `北京` / `上海` / `广州` 等，套餐选 `锐驰型 2核 2GB / 40GB SSD / 200Mbps 峰值`。
   - **登录方式**：选 **「自定义密码」**（或「SSH 密钥登录」），直接设置好 `root` 密码，开机即用。
2. **中国内地机房免域名 / 未备案 IP 的端口选择**：
   - **中国内地地域（如北京、上海、广州）**：未备案实例的 `80` / `443` 端口可能触发云厂商备案网关拦截，**强烈推荐直接使用自定义 HTTPS 端口 `--https-port 8443`**（通过 `https://<公网IP>:8443` 访问，工作台登录、CSRF 校验、Mac 采集器证书强校验与状态栏跳转均原生支持非标端口）。
   - **中国香港 / 海外地域（或已完成备案）**：使用默认 `443` 端口（`https://<公网IP>`）即可。
3. **腾讯云控制台「防火墙」放行规则**：
   - 进入实例详情页 -> **「防火墙 -> 添加规则」**：
     - 使用 `8443` 端口（内地推荐）：放行 `TCP 22`（SSH）与自定义 `TCP 8443`；
     - 使用默认 `443` 端口：放行 `TCP 22`、`TCP 80`、`TCP 443`；
     - **安全红线**：**严禁**对公网放行内部容器端口 `8000`。

## 2. OpenCloudOS 9 云主机首次环境初始化（仅需 1 次）

在你的本地 Mac 打开「终端」，SSH 登录刚买好的云主机（将 `203.0.113.10` 替换为你的腾讯云公网 IP）：

```zsh
ssh root@203.0.113.10
```

登录进 OpenCloudOS 9 后，整段粘贴以下命令回车，一次性装好 `rsync`、`cronie`（定时备份服务）、Docker CE、Docker Compose v2 以及**腾讯云内网 Docker 镜像加速源**（避免内地拉取基础镜像超时）：

```bash
dnf install -y dnf-plugins-core rsync tar gzip cronie python3
dnf config-manager --add-repo=https://mirrors.cloud.tencent.com/docker-ce/linux/centos/docker-ce.repo
sed -i 's+https://download.docker.com+https://mirrors.cloud.tencent.com/docker-ce+g' /etc/yum.repos.d/docker-ce.repo
dnf install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin --nobest

mkdir -p /etc/docker
cat >/etc/docker/daemon.json <<'JSON'
{
  "registry-mirrors": [
    "https://mirror.ccs.tencentyun.com"
  ],
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "20m",
    "max-file": "3"
  }
}
JSON

systemctl daemon-reload
systemctl enable --now docker crond
docker compose version
exit
```

（注：若你选用的是 Ubuntu 镜像，默认登录用户为 `ubuntu`，只需 `sudo apt-get update && sudo apt-get install -y rsync cron docker.io docker-compose-v2` 并同样写入上方 `/etc/docker/daemon.json` 后 `sudo systemctl restart docker`。）

## 3. 本地 Mac 预构建前端并一键上传部署

为防止 `2核 2GB` 云主机跑前端编译耗尽内存，**前端一律在本地 Mac 编译好静态产物后上传**。在你的 **Mac 本地 `Wechat-Agent` 代码目录** 执行：

### 1) 编译前端静态包

```zsh
cd /path/to/Wechat-Agent
npm --prefix frontend ci
npm --prefix frontend run build
```

### 2) 同步代码至云主机 `/opt/Wechat-Agent/`

```zsh
IP=203.0.113.10
rsync -avz --exclude '.git' --exclude '.venv' --exclude 'frontend/node_modules' --exclude '.local' --exclude '.cloud-data' --exclude '*.sqlite3*' --exclude '.env*' --exclude '*.vault' --exclude '*.patch' \
  ./ "root@$IP:/opt/Wechat-Agent/"
```

### 3) 启动云端服务（二选一）

- **方式 A：全新空白库部署（推荐大多数新团队直接采用，后续由各成员采集器自动同步全量微信历史）**
  中国内地机房（使用 `8443` 端口）：
  ```zsh
  ssh -t "root@$IP" "cd /opt/Wechat-Agent && bash scripts/deploy-cloud.sh --public-ip $IP --https-port 8443"
  ```
  （若使用默认 `443` 端口，去掉 `--https-port 8443` 即可。）

- **方式 B：首次携带原 Mac 单机版数据库作为初始底库（底层由 `seed_from_local` 自动完成表结构升级与账号归属；仅限首次空库执行，线上已有数据时严禁传 `--base-db`）**
  ```zsh
  umask 077
  DB="$HOME/Library/Application Support/Wechat-Agent/archive.sqlite3"
  SNAP="$(mktemp -d)"
  sqlite3 -readonly "$DB" ".backup '$SNAP/archive.sqlite3'"
  sqlite3 -readonly "$SNAP/archive.sqlite3" "PRAGMA quick_check;"

  REMOTE="$(ssh "root@$IP" 'mktemp -d')"
  scp "$SNAP/archive.sqlite3" "root@$IP:$REMOTE/archive.sqlite3"
  ssh -t "root@$IP" "cd /opt/Wechat-Agent && bash scripts/deploy-cloud.sh --public-ip $IP --https-port 8443 --base-db '$REMOTE/archive.sqlite3' && rm -rf '$REMOTE'"
  rm -rf "$SNAP"
  ```

脚本执行完毕后会在终端直接打印：
- **工作台访问地址**：`https://<公网IP>:8443`（或 `https://<公网IP>`）
- **初始管理员账号**：`admin`
- **初始管理员随机强密码**（同时保存在云机 `/opt/Wechat-Agent/deploy/cloud/.env`，权限 `0600`）

同时脚本会自动挂载 `2GB /swapfile`、设置 OpenCloudOS 9 SELinux 容器目录标签，并将 Caddy 内置根证书导出至 `/opt/Wechat-Agent/.cloud-data/collector-ca.crt`。

## 4. 首次登录配置与团队 Mac 采集器零门槛接入

1. **浏览器登录与证书确认**：
   - 打开 `https://<公网IP>:8443`，因采用公网 IP 内置自签 CA（`tls internal`），浏览器首次会提示“连接不是私密连接”，点击「高级 -> 继续前往」即可（如需核对证书真实性，可在云机执行 `openssl x509 -in /opt/Wechat-Agent/.cloud-data/collector-ca.crt -noout -fingerprint -sha256` 比对指纹）。
   - 用 `admin` 与终端输出的初始密码登录，先在 **「设置」** 修改管理员密码。
2. **配置 AI 模型与创建团队账号**：
   - 进入左侧 **「应用后台管理」**：
     - 点击「配置云端模型」，填入 `https://api.deepseek.com/v1`、模型 `deepseek-flash` 与 API Key，开启 **AI 自动整理**（推荐 `60分钟`）；
     - 在「团队成员账号」为各位业务同事创建账号并勾选负责大区（`欧区 EU` / `美区 GLO`）。
3. **管理员与团队成员绑定 Mac 采集器（零 SSH、免装 Homebrew）**：
   - **建议管理员先在自己 Mac 上绑定一次**：管理员登录工作台 -> **「设置 -> 我的工作微信采集状态 -> 一键复制安装命令」** -> 在自己 Mac 终端粘贴执行。安装脚本会自动把预编译好的 macOS `wx-cli` 组件同步缓存至云端 `.cloud-data/collector-bins/`；
   - **业务同事零配置 Mac 从 0 到 1 自动接入（免关闭 SIP）**：同事在仅安装官网版微信的全新 Apple Silicon Mac 上，登录网页复制安装命令到终端回车，脚本会自动写入云端 CA 根证书（`~/.wechat-agent-collector/collector-ca.crt`，全程严格 TLS 校验）、自动拉取独立 Python 3.12 与云端预编译 `wx-cli`、引导授权「完全磁盘访问权限」（授权后按 `Command+Q` 重开终端再粘贴一次即可秒续）、自动引导安装 `lldb` 并通过一次性 ad-hoc 重签名 + LLDB 断点捕获微信数据库密钥写入本机 `wx-cli`（全程保持 SIP 开启，密钥不出本机），随后选择工作微信完成绑定。推送满 12 秒静默后云端自动触发 AI 联系人识别与 0→1 全历史建档。
   - 采集器日常启停、卸载与状态栏/Dock 操作详见 [日常使用 SOP (`USER_GUIDE.md`)](USER_GUIDE.md) 第四章（注：网页一键安装版统一使用 `~/.wechat-agent-collector/venv`，无需拉取代码仓库；若开发者在本地代码仓库直接运行 `scripts/install-mac-collector.sh`，其虚拟环境位于仓库 `.venv`）。

## 5. 日常平滑更新、状态巡检与备份恢复运维手册

1. **平滑更新与版本回退（零数据丢失）**：
   - **方式 A（Git 仓库同步，支持一键回退）**：云主机 `/opt/Wechat-Agent` 已关联 Git 仓库时，本地推送分支后在云主机拉取并执行 `deploy-cloud.sh`（**切勿带 `--base-db`**；若本次改动涉及 `frontend/`，需同步上传本地编译好的 `frontend/dist/`）：
     ```bash
     cd /opt/Wechat-Agent
     git pull origin feat/server-edition
     git rev-parse --short HEAD
     sudo bash scripts/deploy-cloud.sh --public-ip 203.0.113.10 --https-port 8443
     ```
     若新版本异常需回退到指定历史提交 `<commit_sha>`：
     ```bash
     cd /opt/Wechat-Agent
     git checkout <commit_sha>
     sudo bash scripts/deploy-cloud.sh --public-ip 203.0.113.10 --https-port 8443
     ```
   - **方式 B（本地预构建前端 + `rsync` 同步）**：
     ```zsh
     IP=203.0.113.10
     npm --prefix frontend run build
     rsync -avz --exclude '.git' --exclude '.venv' --exclude 'frontend/node_modules' --exclude '.local' --exclude '.cloud-data' --exclude '*.sqlite3*' --exclude '.env*' --exclude '*.vault' --exclude '*.patch' \
       ./ "root@$IP:/opt/Wechat-Agent/"
     ssh -t "root@$IP" "cd /opt/Wechat-Agent && bash scripts/deploy-cloud.sh --public-ip $IP --https-port 8443"
     ```

2. **服务状态、健康探针与实时日志巡检**：
   在云主机执行以下命令查看容器运行状态、内存/Swap 水位、API 健康状态与最新日志：
   ```bash
   docker ps --format "table {{.Names}}	{{.Status}}	{{.Ports}}"
   docker stats --no-stream temucrm-api temucrm-caddy
   free -h && df -h /opt/Wechat-Agent
   curl -sk https://127.0.0.1:8443/api/health
   docker logs --tail 100 temucrm-api
   docker logs -f --tail 50 temucrm-api
   docker logs --tail 50 temucrm-caddy
   ```

3. **服务日常启停与重启（不重建镜像）**：
   ```bash
   cd /opt/Wechat-Agent/deploy/cloud
   sudo docker compose --env-file .env restart crm-api
   sudo docker compose --env-file .env restart caddy
   sudo docker compose --env-file .env stop
   sudo docker compose --env-file .env start
   ```

4. **配置每日凌晨 SQLite WAL 在线热备与手动备份恢复（保留 14 天）**：
   - 配置 `root` 定时热备任务（每天 03:30 自动在线备份至 `.cloud-data/backups/`）：
     ```bash
     sudo bash -c '(crontab -l 2>/dev/null | grep -v "backup-cloud-sqlite.sh"; echo "30 3 * * * /bin/bash /opt/Wechat-Agent/scripts/backup-cloud-sqlite.sh >> /opt/Wechat-Agent/.cloud-data/backups/backup.log 2>&1") | crontab - && crontab -l'
     ```
   - 手动立即热备并检查备份列表与主库完整性：
     ```bash
     sudo bash /opt/Wechat-Agent/scripts/backup-cloud-sqlite.sh
     sudo ls -lh /opt/Wechat-Agent/.cloud-data/backups/
     sudo python3 -c 'import sqlite3; c=sqlite3.connect("file:/opt/Wechat-Agent/.cloud-data/crm/archive.sqlite3?mode=ro", uri=True); print("quick_check:", c.execute("PRAGMA quick_check;").fetchone()[0])'
     ```
   - 从历史热备包恢复数据库（恢复前必须先停 `crm-api` 并清理残留 `-wal`/`-shm`）：
     ```bash
     cd /opt/Wechat-Agent/deploy/cloud
     sudo docker compose --env-file .env stop crm-api
     sudo cp /opt/Wechat-Agent/.cloud-data/crm/archive.sqlite3 /opt/Wechat-Agent/.cloud-data/backups/pre-restore-$(date +%Y%m%d-%H%M%S).sqlite3
     sudo rm -f /opt/Wechat-Agent/.cloud-data/crm/archive.sqlite3-wal /opt/Wechat-Agent/.cloud-data/crm/archive.sqlite3-shm
     sudo gunzip -c /opt/Wechat-Agent/.cloud-data/backups/<要恢复的备份文件名>.sqlite3.gz > /tmp/restored.sqlite3
     sudo mv /tmp/restored.sqlite3 /opt/Wechat-Agent/.cloud-data/crm/archive.sqlite3
     sudo chown 10001:10001 /opt/Wechat-Agent/.cloud-data/crm/archive.sqlite3
     sudo chmod 600 /opt/Wechat-Agent/.cloud-data/crm/archive.sqlite3
     sudo docker compose --env-file .env start crm-api
     ```

5. **安全释放 Docker 历史构建缓存（不影响业务数据）**：
   ```bash
   sudo docker image prune -f
   sudo docker builder prune -f
   ```

## 6. 隐私边界与采集器守护说明

- **黑名单按账号分组与脱敏硬边界**：管理员在「设置」页通过 `GET /api/cloud/admin/blacklist/overview` 查看 `全局黑名单` 与各成员账号分组概况；非管理员本人的个人条目在服务端出网前已强制脱敏备注与 `wxid`，且 `DELETE` 越权恢复他人个人条目硬性返回 `HTTP 403`。
- **macOS 采集器崩溃自愈与状态栏重开**：`LaunchAgent`（`KeepAlive=true`）在后台采集守护进程异常退出后自动拉起；若在 Mac 上手动退出了右上角 `🟢 头程采集` 图标，在 Mac 终端执行 `launchctl load -w ~/Library/LaunchAgents/com.temucrm.wechat-collector-menubar.plist 2>/dev/null || true; launchctl kickstart -k "gui/$(id -u)/com.temucrm.wechat-collector-menubar"` 即可立即恢复显示。
