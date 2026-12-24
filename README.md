# 半托头程CRM

面向 **欧区（`EU`）/ 美区（`GLO`）半托头程团队** 的微信客户跟进系统（云端团队共用版 `v2.1` / macOS 单机版 `v1.0.1`，SQLite `Schema 45`）。只读同步工作微信纯文本会话，按**客户公司**聚合多沟通人、多店铺、`EU-FH` / `FH` 备货批次、记忆账本与多线并行跟进待办；**绝不代发任何微信消息**。

## 一、云端快速部署（腾讯云轻量 `OpenCloudOS 9` / `Ubuntu` · `2核 2GB`，公网 IP 直连免域名）

完整 0→1 初始化（含 OpenCloudOS 9 安装 Docker 与腾讯云镜像加速）详见 **[云端部署文档 (`docs/CLOUD_SETUP.md`)](docs/CLOUD_SETUP.md)**：

1. **放行端口**：腾讯云防火墙放行 `TCP 22`；中国内地未备案公网 IP 推荐放行自定义 `TCP 8443`（配合 `--https-port 8443`），港澳/海外或已备案放行 `TCP 80`、`TCP 443`（严禁开放 `8000`）。
2. **本地预编译前端**：`2核 2GB` 云机不跑前端编译，先在本地 Mac 打包：
   ```bash
   npm --prefix frontend ci
   npm --prefix frontend run build
   ```
3. **上传并一键启动**（OpenCloudOS 9 默认用户为 `root`，Ubuntu 为 `ubuntu`）：
   ```bash
   rsync -avz --exclude '.git' --exclude '.venv' --exclude 'frontend/node_modules' --exclude '.local' --exclude '.cloud-data' --exclude '*.sqlite3*' --exclude '.env*' --exclude '*.vault' --exclude '*.patch' \
     ./ root@<公网IP>:/opt/Wechat-Agent/

   ssh -t root@<公网IP> "cd /opt/Wechat-Agent && bash scripts/deploy-cloud.sh --public-ip <公网IP> --https-port 8443"
   ```
   脚本输出 `https://<公网IP>:8443` 与初始 `admin` 随机密码（存于 `deploy/cloud/.env`）。
4. **管理员首次配置**：登录后台进入 **「应用后台管理」**：
   - 配置云端模型（如 `https://api.deepseek.com/v1` + `deepseek-flash`）及 **AI 自动整理** 开关与间隔（`30分钟 ~ 每天`，默认 `60分钟`）；
   - 在「团队成员账号」为同事开通账号并勾选负责大区（`欧区 EU` / `美区 GLO`）。

## 二、团队成员接入（1 分钟绑定，无需拉代码或开 SSH）

1. Mac 安装**官网版微信**（`4.1.7+ ~ 4.2.x+`），登录工作微信，并在微信「设置 -> 通用」关闭自动升级。
2. 登录云端工作台，进入 **「设置 -> 我的工作微信采集状态」** 点击 **「一键复制安装命令」**（内嵌云端 CA 根证书自动落盘强校验），粘贴到 Mac「终端」回车，按昵称选定工作微信即可后台常驻（每 `180s` 增量推送纯文本）。
3. 日常在 **「跟进待办」**（`待响应` / `破冰与触达` / `报价攻坚` / `核单与老客` / `全部`）与 **「公司档案」** 协同推进；私人好友可在 **「联系人身份 -> 永久移除」** 一键清理并加入同步黑名单（误删可在「设置」移出恢复）。

## 三、本地单机运行与开发自检

- **macOS 单机版**：
  ```bash
  bash scripts/deploy-local.sh
  bash scripts/start-local.sh
  ```
- **测试与构建**：
  ```bash
  .venv/bin/python -m pytest -q
  npm --prefix frontend run test:unit -- --run
  npm --prefix frontend run build
  ```

## 四、核心文档

- [文档目录](docs/README.md) · [功能设计 (`docs/FEATURES.md`)](docs/FEATURES.md) · [使用 SOP (`docs/USER_GUIDE.md`)](docs/USER_GUIDE.md) · [云端部署 (`docs/CLOUD_SETUP.md`)](docs/CLOUD_SETUP.md) · [Mac 单机部署 (`docs/MAC_SETUP.md`)](docs/MAC_SETUP.md)
