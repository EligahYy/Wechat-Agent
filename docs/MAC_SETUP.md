# 在 Mac 上运行

应用使用 Python 3.12、Node 24.14.1 或更高的 24.x 版本。下面的命令均在项目根目录执行。应用监听 `127.0.0.1:8766`，wx-cli 来源服务监听 `127.0.0.1:9100`。

## 更新已有安装

在运行应用的终端按 Ctrl+C，然后检查工作区。

```sh
git status --short --branch
```

如果列出未提交改动，先用 `git stash push -u -m "切换 main 前的本地改动"` 保存在本机。随后更新：

```sh
git switch main && git pull --ff-only origin main
```

已有安装可以沿用来源服务和配置，直接执行下面的构建和启动步骤。应用启动时自动升级到 schema 24。此前有两种数据库结构都标记为 23。如果商家列表曾返回 503，且日志显示缺少 `agent_outcomes`，本次启动会识别旧结构，补全 Agent 表并为已有原文建立索引。

从旧整理流程升级时，原文、修订、人工备注、人工字段、人工单号和整理记录都会保留，旧流程生成的档案和批次会清空。更新后可以从原文重新整理。已经使用 Agent 的数据库保留现有档案。若检测到两种结构混合，应用会中止升级并报告 `database_schema_23_unrecognized`。

## 首次安装

```sh
git clone https://github.com/EligahYy/Wechat-Agent.git
cd Wechat-Agent
python3.12 -m venv .venv
```

私有仓库使用已获授权的 GitHub 账号克隆。编译 wx-cli 需要 Git、Rust/Cargo 和 C 编译器。安装器把固定版本安装在项目内。

```sh
bash scripts/install-wx-cli.sh
.local/tools/wx-cli/0.7.4+wechat-agent.2/bin/wx-cli --version
```

首次接入前，确认 wx-cli 已能读取目标工作账号。若旧来源服务已占用端口，先用启动它的 wx-cli 执行 `server stop`。将下例中的账号替换为你的来源账号，再启动项目版本：

```sh
.local/tools/wx-cli/0.7.4+wechat-agent.2/bin/wx-cli server run \
  --host 127.0.0.1 --port 9100 --account wxid_your_account
curl -fsS http://127.0.0.1:9100/api/v1/health
```

核对返回的 `current_account.wxid`、`ready`、`metadata.refresh_state` 和 `metadata.patch_id`。来源就绪时应分别对应实际账号、`true`、`ready` 和 `wechat-agent.2`。

在项目根目录创建 `.local/config/source.json`（可先执行 `mkdir -p .local/config`），填写 health 返回的完整账号：

```json
{
  "base_url": "http://127.0.0.1:9100",
  "expected_account_id": "wxid_your_account"
}
```

若来源启用了 Bearer 鉴权，配置中添加 `"token_env": "WX_CLI_TOKEN"`，在启动应用的终端设置对应环境变量。已有安装保留自己的鉴权参数。[来源补丁说明](../patches/wx-cli/README.md)

## 构建与启动

```sh
(
  set -e
  .venv/bin/python -m pip install --require-hashes -r requirements-dev.lock
  .venv/bin/python -m pip install --no-deps --no-build-isolation -e .
  npm --prefix frontend ci --engine-strict
  npm --prefix frontend run build
)
```

构建成功后，从项目根目录启动：

```sh
.venv/bin/python -m uvicorn wechat_agent.api.app:app_factory --factory \
  --host 127.0.0.1 --port 8766
```

浏览器打开 <http://127.0.0.1:8766>。在另一终端执行 `curl -fsS http://127.0.0.1:8766/api/health`，当前版本返回 `status=ok` 和 `schema_version=24`。默认数据库位于 `~/Library/Application Support/Wechat-Agent/archive.sqlite3`；设置过 `WECHAT_AGENT_DATA_DIR` 时使用指定目录。

## 配置模型与验证整理

1. 在设置页打开模型配置，填写供应商的完整 chat-completions 地址、模型 ID、响应格式及发布的上下文与最大输出额度。密钥保存在本机 Keychain。
2. 点击“检查连接”会发送一次最小请求。根据供应商文档核对文本预算，两项通过后再发起整理。
3. 选一位商家执行“同步并整理此客户”，打开“查看同步详情”，分别核对消息同步和资料发布结果。点字段来源检查引用。中断后若提供“继续整理”，可复用已验证的原文。
4. 若来源未就绪，先检查 9100 的 health、对应账号和 wx-cli 日志。若需要重读某个已知会话，可执行下面的消息同步命令，替换两个占位符。

```sh
.venv/bin/python -m wechat_agent.source.sync \
  --source-account '工作账号ID' --conversation '会话ID' \
  --from-start --page-size 200 --max-pages 1000
```

排查模型失败时记录脱敏错误码、请求数和阶段耗时。实际模型覆盖范围、字段质量及耗时的验收方法见[整理链路与验证](verification/profile-agent.md)。
