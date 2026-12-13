# Mac 安装、环境初始化与运维指南（EU Desk v1.0.1）

本文档唯一负责 **macOS 环境依赖准备、首次一键初始化、版本升级、手动调试启动与数据库备份迁移**。完成部署后的日常促单业务操作请直接阅读 **[日常操作手册（USER_GUIDE.md）](USER_GUIDE.md)**。

运行基线：**macOS**、**Python 3.11 ~ 3.13**（`>=3.11,<3.14`，推荐 3.12 以启用 `requirements-dev.lock` SHA-256 哈希强校验）、**Node.js 24.14.1+**（首次编译 `wx-cli` 需 Rust/Cargo；推荐安装 `ffmpeg` 以支持微信 `WXGF/HEVC` 高清图与语音 MP3 实时转码）。EU Desk 默认监听 `127.0.0.1:8766`，`wx-cli` 来源服务监听 `127.0.0.1:9100`。

> **防自动升级建议**：若本机安装的是**官网版微信**（非 App Store 版），请在桌面微信「设置 → 通用」中取消勾选「有更新时自动升级微信」，避免微信静默跨大版本升级中断本地只读采集。

---

## 方式一：自动化脚本一键部署与日常联启（推荐）

### 1. 基础环境依赖安装（首次装机）

```sh
brew install python@3.12 node ffmpeg rust
```

### 2. 一键初始化与升级部署（`scripts/deploy-local.sh`，幂等可重复执行）

自动创建 `.venv`、实时展示进度安装 SHA-256 哈希锁定的 Python 依赖（默认源缓慢时自动回退至清华 TUNA 镜像并全程保留哈希防篡改校验；二次运行通过指纹秒级跳过）、拉取并编译固定身份补丁版 `wx-cli 0.7.4+wechat-agent.2`、构建前端生产静态包、**自动探测当前已登录桌面微信的真实底层 `wxid`（按回车直接绑定，无需人工查询）**，并将本地 SQLite 平滑迁移至 **Schema 38**：

```sh
# 1) 推荐：桌面微信已登录工作号，直接一键自动识别 wxid 并部署（提示确认时直接回车即可）
bash scripts/deploy-local.sh

# 2) 国内网络加速：直接指定清华 TUNA / 阿里云 PyPI 镜像（全程强制校验 SHA-256 哈希）
bash scripts/deploy-local.sh --pypi-mirror tuna

# 3) 可选参数组合：
#   --account wxid_xxx   显式指定绑定的底层 wxid（注意不可填修改后的自定义微信号）
#   --auto-account       非交互终端自动绑定探测到的当前登录微信
#   --overwrite-account  强制更新已绑定的工作微信号
#   --run-tests          部署完成后跑完前后端全量自动化回归测试
#   --start              部署完成后立即拉起服务并打开浏览器
#   --rebuild-wx-cli     强制重新编译补丁版 wx-cli
#   --reinstall-deps     强制重新校验安装 Python 虚拟环境依赖
bash scripts/deploy-local.sh --pypi-mirror tuna --run-tests
```

### 3. 日常一键联启与平滑热更新（`scripts/start-local.sh`）

```sh
bash scripts/start-local.sh
```

`start-local.sh` 内置四项自动化保障：
- **环境与进程托管**：自动注入 `/opt/homebrew/bin` 与 `FFMPEG_PATH`、绕过本机系统代理访问回环端口，拉起（或复用已在运行的）`wx-cli` 服务，随后启动 `EU Desk v1.0.1` 并自动打开浏览器 <http://127.0.0.1:8766>；按 `Ctrl+C` 同时安全关闭 Web 服务与随脚本拉起的 `wx-cli`；
- **首次启动自动识别绑定**：若部署时桌面微信尚未登录跳过了账号绑定，首次登录微信后运行 `start-local.sh` 会自动读取当前微信底层 `wxid` 写入 `.local/config/source.json` 并初始化账户记录；若桌面微信切到了其他号，终端会即时打印真实 `wxid` 与一键换绑命令；
- **前端源码变更自动重编**：`git pull` 更新代码后直接运行 `start-local.sh` 时，若检测到 `frontend/src` 或 `package.json` 比 `frontend/dist` 更新，会自动重新执行 `npm run build`，杜绝前后端版本错位；
- **启动前幂等数据库迁移**：每次启动自动核验并平滑升级本地 `archive.sqlite3` 至最新 **Schema 38**。
- 支持 `--no-open`（不自动弹浏览器）、`--port 8777`（自定义端口）、`--account wxid_xxx`（换绑微信号）、`--backend-only`（仅启动 Web 后端，适合离线浏览归档库）。

---

## 方式二：手动分步部署与开发调试

```sh
# 1. 创建 Python 3.12 虚拟环境并编译固定补丁版 wx-cli
python3.12 -m venv .venv
bash scripts/install-wx-cli.sh

# 2. 写入 .local/config/source.json（如启用 Bearer 鉴权可加 "token_env": "WX_CLI_TOKEN"）
mkdir -p .local/config
cat > .local/config/source.json << 'JSON'
{
  "base_url": "http://127.0.0.1:9100",
  "expected_account_id": "wxid_your_account"
}
JSON

# 3. 安装锁定依赖、执行全量测试并打包前端
.venv/bin/python -m pip install --require-hashes -r requirements-dev.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
PYTHONPATH=src .venv/bin/python -m pytest -q
npm --prefix frontend ci --engine-strict
npm --prefix frontend run test:unit -- --run
npm --prefix frontend run build

# 4. 分终端启动 wx-cli 与 EU Desk
.local/tools/wx-cli/0.7.4+wechat-agent.2/bin/wx-cli server run --host 127.0.0.1 --port 9100 --account wxid_your_account
.venv/bin/python -m uvicorn wechat_agent.api.app:app_factory --factory --host 127.0.0.1 --port 8766
```

健康检查：执行 `curl --noproxy '*' -fsS http://127.0.0.1:8766/api/health`，确认返回 `{"status":"ok","schema_version":38}`。

---

## 本地数据库备份与跨机迁移

- 默认数据库路径：`~/Library/Application Support/Wechat-Agent/archive.sqlite3`（可通过环境变量 `WECHAT_AGENT_DATA_DIR` 自定义目录；本机演练全新空库时可设 `export WECHAT_AGENT_DATA_DIR=/tmp/eu-desk-test-data` 与正式数据物理隔离）。
- **无损备份/换机步骤**：先在终端按 `Ctrl+C` 停止 `EU Desk` 服务（确保 SQLite `-wal` 日志完整归并落盘），再复制 `archive.sqlite3` 与仓库下 `.local/config/` 至新机器对应路径即可。
