# 在 Mac 上部署与运行（EU Desk 本地版）

应用（**EU Desk**）运行在 macOS 本机，环境要求为 **Python 3.12+**、**Node.js 24.14.1+**（首次编译 `wx-cli` 需 Rust/Cargo；推荐安装 `ffmpeg` 以支持微信 `WXGF/HEVC` 高清图与语音转码）。以下命令均在项目根目录执行。EU Desk 默认监听 `127.0.0.1:8766`，`wx-cli` 来源服务监听 `127.0.0.1:9100`。

> **防自动升级建议**：若本机安装的是官网版微信（非 App Store 版），建议在桌面微信「设置 → 通用」中关闭「有更新时自动升级微信」，避免微信静默跨大版本升级影响本地数据库读取。

---

## 方式一：一键部署与一键启动（推荐）

### 1. 基础工具准备（首次）

```sh
brew install python@3.12 node ffmpeg rust
```

### 2. 一键部署安装（幂等可重复执行）

自动创建 `.venv`、安装锁定 Python 依赖、编译校验 `wx-cli 0.7.4+wechat-agent.2`（若已安装则秒级跳过重编）、打包前端静态资源、写入 `.local/config/source.json` 并平滑迁移本地 SQLite 数据库至 **Schema 37**：

```sh
# 首次部署并绑定工作微信号（若省略 --account，交互终端会提示输入，已有配置会自动保留）
bash scripts/deploy-local.sh --account wxid_your_account

# 可选：部署同时跑完前后端全量自动化测试
bash scripts/deploy-local.sh --account wxid_your_account --run-tests
```

### 3. 日常一键联启（自动管理 `wx-cli` + `EU Desk`）

```sh
bash scripts/start-local.sh
```

- 自动将 `/opt/homebrew/bin` 与 `FFMPEG_PATH` 注入环境，后台拉起（或复用已运行的）`wx-cli` 来源服务，随后启动 `EU Desk` 并自动打开浏览器 <http://127.0.0.1:8766>；
- 支持 `--no-open`（不自动弹窗浏览器）、`--port 8777`（自定义端口）、`--account wxid_xxx`（换绑账号）；
- 在终端按 `Ctrl+C` 即可同时干净关闭 Web 服务与随脚本拉起的 `wx-cli` 进程。

---

## 方式二：手动分步部署与调试

### 1. 更新已有仓库

```sh
git status --short --branch
git switch main && git pull --ff-only origin main
```

### 2. 编译 `wx-cli` 与配置 `source.json`

```sh
python3.12 -m venv .venv
bash scripts/install-wx-cli.sh
.local/tools/wx-cli/0.7.4+wechat-agent.2/bin/wx-cli --version
```

创建 `.local/config/source.json`（若来源启用了 Bearer 鉴权，可添加 `"token_env": "WX_CLI_TOKEN"`，详见 [wx-cli 补丁说明](../patches/wx-cli/README.md)）：

```json
{
  "base_url": "http://127.0.0.1:9100",
  "expected_account_id": "wxid_your_account"
}
```

### 3. 安装依赖、测试与构建前端

```sh
(
  set -e
  .venv/bin/python -m pip install --require-hashes -r requirements-dev.lock
  .venv/bin/python -m pip install --no-deps --no-build-isolation -e .
  .venv/bin/pytest -q
  npm --prefix frontend ci --engine-strict
  npm --prefix frontend run test:unit -- --run
  npm --prefix frontend run build
)
```

### 4. 分终端启动服务

```sh
# 终端 1：启动只读 wx-cli 来源服务
.local/tools/wx-cli/0.7.4+wechat-agent.2/bin/wx-cli server run \
  --host 127.0.0.1 --port 9100 --account wxid_your_account

# 终端 2：启动 EU Desk 工作台
.venv/bin/python -m uvicorn wechat_agent.api.app:app_factory --factory \
  --host 127.0.0.1 --port 8766
```

在另一终端执行 `curl -fsS http://127.0.0.1:8766/api/health`，确认返回 `{"status":"ok","schema_version":37}`。默认数据库位于 `~/Library/Application Support/Wechat-Agent/archive.sqlite3`（可通过 `WECHAT_AGENT_DATA_DIR` 覆盖）。

完整日常操作步骤与故障排查表请查阅 **[日常操作手册（USER_GUIDE.md）](USER_GUIDE.md)**。
