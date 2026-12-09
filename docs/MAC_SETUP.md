# 在 Mac 上运行

应用使用 Python 3.12、Node 24.14.1 或更高的 24.x 版本。以下命令均在项目根目录执行。应用监听 `127.0.0.1:8766`，wx-cli 来源服务监听 `127.0.0.1:9100`。

## 更新已有安装

在运行应用的终端按 `Ctrl+C` 停止服务，检查工作区并同步最新代码：

```sh
git status --short --branch
git switch main && git pull --ff-only origin main
```

已有安装可沿用来源服务和配置，直接执行下方构建与启动步骤。应用启动时会自动将本地 SQLite 数据库升级至 **Schema 28**（保留全部历史原文、人工备注与单号，自动补齐 `merchant_cards` 跟进排期字段与 `follow_up_logs` 流水表）。

## 首次安装

```sh
git clone https://github.com/EligahYy/Wechat-Agent.git
cd Wechat-Agent
python3.12 -m venv .venv
```

私有仓库需使用已授权的 GitHub 账号克隆。编译 `wx-cli` 需要 Git、Rust/Cargo 和 C 编译器：

```sh
bash scripts/install-wx-cli.sh
.local/tools/wx-cli/0.7.4+wechat-agent.2/bin/wx-cli --version
```

启动 `wx-cli` 来源服务并检查健康状态（将账号替换为你的实际微信账号 ID）：

```sh
.local/tools/wx-cli/0.7.4+wechat-agent.2/bin/wx-cli server run \
  --host 127.0.0.1 --port 9100 --account wxid_your_account
curl -fsS http://127.0.0.1:9100/api/v1/health
```

在项目根目录创建 `.local/config/source.json`：

```json
{
  "base_url": "http://127.0.0.1:9100",
  "expected_account_id": "wxid_your_account"
}
```

若来源启用了 Bearer 鉴权，可添加 `"token_env": "WX_CLI_TOKEN"` 并在启动终端设置对应环境变量。详见 [wx-cli 补丁说明](../patches/wx-cli/README.md)。

## 构建、测试与启动

```sh
(
  set -e
  .venv/bin/python -m pip install --require-hashes -r requirements-dev.lock
  .venv/bin/python -m pip install --no-deps --no-build-isolation -e .
  .venv/bin/pytest tests/test_v2_workspace.py -q
  npm --prefix frontend ci --engine-strict
  npm --prefix frontend run build
)
```

启动本地服务：

```sh
.venv/bin/python -m uvicorn wechat_agent.api.app:app_factory --factory \
  --host 127.0.0.1 --port 8766
```

浏览器打开 <http://127.0.0.1:8766>。在另一终端执行 `curl -fsS http://127.0.0.1:8766/api/health`，确认返回 `status=ok` 且 `schema_version=28`。默认数据库位于 `~/Library/Application Support/Wechat-Agent/archive.sqlite3`（若设置了 `WECHAT_AGENT_DATA_DIR` 则使用指定目录）。

## 配置模型与日常验证

1. 在**设置页**的「本机数据与模型」卡片中点击**配置模型**，填写兼容 OpenAI/DeepSeek 的接口地址、模型 ID 与 API Key（保存在本机 Keychain）。
2. 返回**工作台**，点击任意商家右侧的**AI 刷新**或顶部**批量刷新 Top10**，核对卡点、报价提取与 AI 身份辅助判断。
3. 使用 5 步转化进度条推进阶段，设定下次跟进日期并点击**完成本次跟进**，确认跟进时间轴与「今日必跟」队列排序准确更新。
4. 若需重读单个历史会话，可执行：

```sh
.venv/bin/python -m wechat_agent.source.sync \
  --source-account '工作账号ID' --conversation '会话ID' \
  --from-start --page-size 200 --max-pages 1000
```
