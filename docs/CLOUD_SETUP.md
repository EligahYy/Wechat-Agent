# 半托头程CRM 云端部署与运维文档（`CLOUD_SETUP.md`）

适用于 **腾讯云轻量应用服务器（`2核 2GB / 40GB SSD`）** 公网 IP 直连部署（免买域名、免备案）。后端单进程 `--workers 1` + SQLite WAL + Caddy `tls internal` 自动签发公网 IP HTTPS 证书。

## 1. 防火墙与本地打包

1. **云主机防火墙**：仅放行入站 `TCP 22`、`TCP 80`、`TCP 443`（严禁开放 `8000`）。
2. **本地 Mac 预构建前端**（不在 `2核 2GB` 云机跑 Node 编译以防 OOM）：
   ```bash
   npm --prefix frontend ci
   npm --prefix frontend run build
   ```
3. **（可选）导出单机版底库快照**：若需把原 Mac 单机版数据迁上云作为初始底库，先在本地生成一致性备份：
   ```bash
   umask 077
   DB="$HOME/Library/Application Support/Wechat-Agent/archive.sqlite3"
   SNAP="$(mktemp -d)"
   sqlite3 -readonly "$DB" ".backup '$SNAP/archive.sqlite3'"
   sqlite3 -readonly "$SNAP/archive.sqlite3" "PRAGMA quick_check;"
   ```

## 2. 上传代码与一键启动

确认云主机已安装 Docker 与 Docker Compose v2，在本地终端执行：

```bash
IP=203.0.113.10
rsync -avz --exclude '.git' --exclude '.venv' --exclude 'frontend/node_modules' --exclude '.local' --exclude '.cloud-data' --exclude '*.sqlite3*' --exclude '.env*' --exclude '*.vault' \
  ./ "ubuntu@$IP:/opt/Wechat-Agent/"

# 全新空白部署：
ssh -t "ubuntu@$IP" "cd /opt/Wechat-Agent && sudo bash scripts/deploy-cloud.sh --public-ip $IP"

# 或：首次带单机底库部署（已有线上库时严禁传 --base-db）：
REMOTE="$(ssh "ubuntu@$IP" 'mktemp -d')"
scp "$SNAP/archive.sqlite3" "ubuntu@$IP:$REMOTE/archive.sqlite3"
ssh -t "ubuntu@$IP" "cd /opt/Wechat-Agent && sudo bash scripts/deploy-cloud.sh --public-ip $IP --base-db '$REMOTE/archive.sqlite3'"
```

`deploy-cloud.sh` 自动完成：
- 检查并挂载 `2GB /swapfile` 防内存峰值；
- 生成高强度管理员初始密码与会话密钥写入 `deploy/cloud/.env`；
- 首次若传入 `--base-db`，容器启动时由 `seed_from_local` 自动升级表结构、清洗历史微信 XML、映射至 `cloud_shared` 并归属初始管理员；
- 导出 Caddy 根证书至 `.cloud-data/collector-ca.crt` 与 `.cloud-data/crm/collector-ca.crt`。

## 3. HTTPS 证书校验与 Mac 采集器接入

- **采集器零 SSH 自动强校验**：成员登录网页后在「设置」复制的一键安装命令（底层与 `scripts/install-mac-collector.sh` 同源）会自动将云端公开根证书写入本机 `~/.wechat-agent-collector/collector-ca.crt`（`0600`），全程启用严格 TLS 证书校验，无需向业务同事开放云机 SSH。
- **纯小白 Mac 零环境免编译接入**：管理员首次在自己已编译过 `wx-cli` 的 Mac 上执行一次安装命令，脚本会自动将预编译二进制同步至云端 `.cloud-data/collector-bins/`；团队同事的全新裸机 Mac 无需预装 Homebrew、Python、Xcode 或 Rust，脚本自动拉取独立 Python 3.12 运行时与预编译 `wx-cli` 并完成本地签名。
- **浏览器首次访问指纹核对（可选）**：管理员可通过 SSH 查看根证书 SHA-256 指纹供团队核对：
  ```bash
  ssh "ubuntu@$IP" "sudo openssl x509 -in /opt/Wechat-Agent/.cloud-data/collector-ca.crt -noout -fingerprint -sha256"
  ```
- 登录后前往「应用后台管理」配置 `deepseek-flash` 模型密钥与成员账号，日常操作见 [使用 SOP (`USER_GUIDE.md`)](USER_GUIDE.md)。

## 4. 平滑更新与每日热备

- **更新版本**：本地拉取新代码 -> `npm --prefix frontend run build` -> `rsync` 同步至 `/opt/Wechat-Agent/` -> 云机执行 `sudo bash scripts/deploy-cloud.sh --public-ip $IP`（不带 `--base-db`，`.cloud-data/` 数据与密钥完整保留）。
- **每日自动备份**：云机 `crontab -e` 添加定时热备（默认保留 14 天）：
  ```cron
  30 3 * * * /bin/bash /opt/Wechat-Agent/scripts/backup-cloud-sqlite.sh >> /opt/Wechat-Agent/.cloud-data/backups/backup.log 2>&1
  ```

## 黑名单隐私边界与采集器自启守护

- **黑名单分组脱敏接口**：管理员设置页通过 `GET /api/cloud/admin/blacklist/overview` 查看全局黑名单与各成员分组概况；非本人分组在服务端出网前已完成备注与 `wxid` 脱敏，且 `DELETE` 越权恢复他人个人条目硬性返回 `HTTP 403`。
- **macOS 采集器重开与崩溃自愈**：`LaunchAgent`（`KeepAlive=true`）在后台守护进程异常退出时 5 秒内自动拉起；若手动退出了顶部菜单栏图标，双击「应用程序 → WeChat CRM 采集助手」即可重新显示。
