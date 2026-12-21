# Mac 一键部署与启动手册（半托头程CRM 本地版 `v1.0.1`）

本指南面向新 Mac 或新团队成员，提供从环境准备、一键初始化（SQLite `Schema 42`）到日常一键启动的完整操作说明。

## 1. 硬件与系统前置要求

- **操作系统**：macOS 14（Sonoma）及以上（推荐 Apple Silicon `arm64`），已安装并登录 **Mac 桌面微信**（默认路径 `/Applications/WeChat.app`）。
- **基础工具链**：
  - Xcode Command Line Tools：`xcode-select --install`
  - **Python 3.11 ~ 3.13**（推荐 `brew install python@3.12`）
  - **Node.js `>= 24.14.1`**（推荐 `brew install node`）
  - **Rust 工具链**（用于本机首次编译只读采集器 `wx-cli`）：`brew install rustup && rustup-init -y`
  - **ffmpeg（推荐）**：`brew install ffmpeg`（用于微信 `WXGF` 高清图片与 `SILK` 语音消息的本地转码预览）

## 2. 首次部署：一键初始化（`deploy-local.sh`）

克隆仓库并进入项目根目录后，执行一键部署脚本：

```bash
bash scripts/deploy-local.sh
```

脚本按幂等流程自动完成以下全部工作（重复执行安全，不会清空或覆盖已有客户档案）：

1. 检查 macOS 平台、Python `3.11~3.13`、Node.js `>= 24.14.1`、`cargo` 与 `ffmpeg` 状态；
2. 创建 `.venv` 虚拟环境并校验安装锁定的 Python 依赖（支持 `--pypi-mirror` 国内镜像加速，依赖哈希未变时自动跳过重装）；
3. 执行 `npm --prefix frontend ci --engine-strict` 与 `npm --prefix frontend run build`，产出最新生产前端静态包 `frontend/dist/`；
4. 拉取并打补丁编译固定版本的本机只读采集器 `wx-cli`（`0.7.4+wechat-agent.2`）至 `.local/tools/wx-cli/`；
5. 自动探测当前已登录桌面微信的底层 `wxid`（按回车即可一键确认绑定，写入 `.local/config/source.json`）；
6. 在 `~/Library/Application Support/WeChatAgent/` 初始化或平滑升级本地 SQLite 数据库 `archive.sqlite3` 至最新 **`Schema 42`**。

常用可选参数：
- 非交互自动绑定当前已登录微信：`bash scripts/deploy-local.sh --auto-account`
- 指定或更换绑定工作微信号：`bash scripts/deploy-local.sh --account wxid_xxxxxx --overwrite-account`
- 使用国内 PyPI 镜像加速首次安装：`bash scripts/deploy-local.sh --pypi-mirror https://pypi.tuna.tsinghua.edu.cn/simple`

## 3. 日常使用：一键启动（`start-local.sh`）

日常办公只需先登录 Mac 桌面微信，然后在项目根目录运行：

```bash
bash scripts/start-local.sh
```

- 自动在后台拉起本机 `wx-cli` 只读采集服务（`http://127.0.0.1:9100`）并等待健康就绪；若首次部署时未登录微信，此时会自动识别当前登录 `wxid` 并完成绑定；
- 若检测到 `frontend/src/` 比 `frontend/dist/index.html` 更新，自动重新构建前端静态资源；
- 启动 **半托头程CRM** 本地服务（默认 `http://127.0.0.1:8765`，端口占用时可通过 `PORT=8766 bash scripts/start-local.sh` 指定）并自动打开浏览器；
- 在终端按 `Ctrl + C` 即可优雅关闭 Web 服务与后台托管的 `wx-cli` 进程。

## 4. 首次进入后的模型配置

1. 浏览器打开 `http://127.0.0.1:8765` 后，点击左侧 **`设置`** -> **`修改模型配置`**；
2. 选择 **`DeepSeek 官方`** 或 **`OpenAI 兼容`** 预设，填入 API Key（密钥仅加密保存在本机 macOS Keychain，支持随时点击眼睛图标查看或一键复制），点击 **`保存配置`** 并执行 **`测试连接`**；
3. 点击顶栏右侧 **`立即同步`**，即可自动拉取微信消息并构建客户公司档案与跟进待办（日常跟进流程详见 [运营使用手册](USER_GUIDE.md)）。

## 5. 环境自检与常见故障排查

- **一键健康诊断**：
  ```bash
  .venv/bin/wechat-agent doctor
  curl -s http://127.0.0.1:8765/api/health
  ```
  确认返回 `{"status":"ok","schema_version":42}`。
- **提示“微信尚未就绪 / 数据库未解锁”**：确认 Mac 桌面微信已扫码登录且能正常收发消息，随后重新运行 `bash scripts/start-local.sh`。
- **顶栏提示“当前登录微信与已绑定工作账号不一致”**：切回工作微信号，或执行 `bash scripts/deploy-local.sh --account 新wxid --overwrite-account` 更新绑定。
- **聊天原文图片提示需安装 ffmpeg**：执行 `brew install ffmpeg` 后按 `Ctrl + C` 重启一次 `bash scripts/start-local.sh`。
