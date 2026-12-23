# 云端共用版部署与团队使用指南（`CLOUD_SETUP.md`）

适用于 **10 人左右欧区（`EU`）/ 美区（`GLO`）半托头程团队** 在 **腾讯云轻量应用服务器（`2核 2GB / 40GB SSD / 3Mbps`）** 上通过 **公网 IP 直连（免买域名、免备案）** 部署共用工作台，并由成员各自 Mac 后台静默同步工作微信纯文本会话。

## 1. 云主机资源与架构要点

- **低内存稳态运行**：前端在本地开发机预构建为 `frontend/dist`（不在 `2核 2GB` 云机运行 Node 编译）；`deploy-cloud.sh` 自动挂载 `2GB /swapfile`，后端单进程 `--workers 1` + SQLite WAL，常驻内存约 `320MB ~ 480MB`。
- **纯文本轻量同步**：采集器默认每 **3 分钟（`180s`）** 增量推送一次纯文本、引用回复正文与文件名占位符（如 `[文件: 德国箱单.xlsx]`），不上传图片/文件二进制；兼容官网版 macOS 微信 `4.1.7+ ~ 4.2.x+`，首次接入默认全量同步历史会话。
- **低成本 AI 账本**：`deepseek-flash` 自动关闭推理思考 Token 消耗，按公司维护精简结构化记忆账本（`CompanyMemoryDoc`），10 人团队月均 API 费用约 `15 ~ 38 元`。

## 2. 部署到腾讯云与初始化数据

### 第一步：放行防火墙端口
在腾讯云控制台「防火墙」仅放行入站 **`TCP 22`**（SSH）、**`TCP 80`** 与 **`TCP 443`**（Caddy `tls internal` 自动签发公网 IP HTTPS 证书并导出 `.cloud-data/collector-ca.crt`）。**切勿开放 `8000` 端口**。

### 第二步：本地打包前端并放入历史种子库（可选）
在本地开发机 Mac 仓库根目录执行：

```bash
npm --prefix frontend ci
npm --prefix frontend run build

# 【可选】将之前单机版整理好的库作为云端首次启动种子数据
cp "$HOME/Library/Application Support/Wechat-Agent/archive.sqlite3" ./init_seed.sqlite3
```

- **一次性自动初始化机制**：若存在 `init_seed.sqlite3`，`deploy-cloud.sh` 会自动将其拷入 `.cloud-data/crm/init_seed.sqlite3`，云端服务**仅在首次空库启动时自动调用 `seed_from_local` 导入唯一一次**（迁移全部已整理的公司档案、备货记录、联系人角色锁定与隔离黑名单，并以 0-Token 生成初始记忆账本），完成后立即重命名为 `init_seed.sqlite3.done` 并写入 `initial_local_seed_done=1` 永久锁定。后续重启或升级代码绝不会再次触发导入，也不会在界面保留导入按钮，防止误触覆盖线上协作数据。

### 第三步：同步到云主机并一键启动
确保云主机已安装 Docker 与 Docker Compose 插件（Ubuntu 可执行 `curl -fsSL https://get.docker.com | sudo sh`），在本地 Mac 执行：

```bash
rsync -avz --exclude '.git' --exclude '.venv' --exclude 'frontend/node_modules' --exclude '.local' --exclude '.cloud-data' \
  ./ ubuntu@<腾讯云公网IP>:/opt/Wechat-Agent/

ssh ubuntu@<腾讯云公网IP> "cd /opt/Wechat-Agent && sudo bash scripts/deploy-cloud.sh --public-ip <腾讯云公网IP>"
```

启动完成后终端会打印：
- 访问地址：`https://<腾讯云公网IP>`
- 首次生成的管理员账号 `admin` 与随机密码（保存在云机 `deploy/cloud/.env`，首次登录后可在网页「设置」修改密码）。

## 3. 管理员首次后台配置

用 `admin` 登录 `https://<腾讯云公网IP>`，进入左侧 **「应用后台管理」**：

1. **云端 AI 模型与自动整理配置**：点击「配置云端模型」，填写接口地址 `https://api.deepseek.com/v1`、模型 ID `deepseek-flash` 与 API Key（加密保存于 `.cloud-data/crm/cloud_credentials.vault`，普通成员不可见）。同卡片内由管理员统一开关 **云端 AI 自动整理** 并选择间隔（`30分钟 / 60分钟 / 2小时 / 4小时 / 8小时 / 12小时 / 每天`，默认每 **60 分钟** 自动整理有新消息的公司档案）；普通成员仅展示自动整理状态并支持手动点击 **「立即整理」**。
2. **开通成员账号**：在「团队成员账号」为同事创建登录名、显示姓名、初始密码，并勾选授权大区（`欧区` / `美区` 或双区）。无需管理员手工查填同事微信 `wxid`。
3. **工作微信在线监控**：同事安装采集器后会自动出现在「已绑定工作微信监控」列表中；如需重拉某席位全量历史，可点击该席位右侧「全量补拉历史」。

## 4. 团队其他人接入与日常使用流程

同事**无需安装代码仓库或开发环境**，只需在自己的办公 Mac 上完成以下操作：

1. **关闭微信自动升级**：确保使用**官网版 macOS 微信**（`4.1.7+ ~ 4.2.x+`）登录**工作微信**，打开微信「设置 -> 通用」取消勾选「有更新时自动升级微信」。
2. **复制专属安装命令到终端运行**：
   - 浏览器打开 `https://<腾讯云公网IP>`（首次提示自签证书时点「高级 -> 继续前往」），用管理员分配的账号密码登录；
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
