# Mac 单机版部署与启动（本地版 `v1.0.1` · `Schema 44`）

仅用于个人在单台 Mac 本机独立运行 **半托头程CRM**（团队共用请看 [云端部署文档 (`CLOUD_SETUP.md`)](CLOUD_SETUP.md)）。

## 1. 环境要求

- macOS 14+（推荐 Apple Silicon），已安装并登录**官网版 Mac 微信**（`/Applications/WeChat.app`）。
- 基础工具：`xcode-select --install`，并通过 Homebrew 安装 Python `3.11 ~ 3.13`（`brew install python@3.12`）、Node.js `>= 24.14.1`（`brew install node`）、Rust（`brew install rustup && rustup-init -y`）及可选 `brew install ffmpeg`。

## 2. 首次初始化与日常启动

```bash
# 首次初始化（建虚拟环境、构建前端、编译只读 wx-cli、绑定当前登录 wxid、升级 SQLite 至 Schema 44）
bash scripts/deploy-local.sh

# 日常一键启动（拉起本机 wx-cli 与 http://127.0.0.1:8765 工作台，按 Ctrl+C 退出）
bash scripts/start-local.sh
```

可选参数：
- 自动绑定当前登录微信：`bash scripts/deploy-local.sh --auto-account`
- 切换绑定微信号：`bash scripts/deploy-local.sh --account wxid_xxx --overwrite-account`

## 3. 模型配置与自检

1. 打开 `http://127.0.0.1:8765` -> 左侧「设置 -> 修改模型配置」，填入 DeepSeek 或 OpenAI 兼容 API Key（仅存本机 macOS Keychain），保存并测试连接后点击顶栏「立即同步」。日常跟进流程见 [使用 SOP (`USER_GUIDE.md`)](USER_GUIDE.md)。
2. 健康自检：
   ```bash
   .venv/bin/wechat-agent doctor
   curl -s http://127.0.0.1:8765/api/health
   ```
   正常返回 `{"status":"ok","schema_version":44}`。
