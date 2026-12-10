# 欧区半托CRM（WeChat Agent）

在 Mac 本机归档微信私聊与群聊，面向跨境电商**欧区半托管头程备货**业务，将碎片化沟通沉淀为**按时间排期的跟进日程、单点转化阶段、EU-FH 备货档案与可溯源沟通原文**。

## 核心能力

- **轻量桌面工作台（Apple × Antigravity 极简风）**：
  - 左侧按时间轴聚合的**可折叠跟进日程**（`今日与尽快` / `明天` / `近 7 天` / `后续排期`），一眼明确今天与近几天要跟进谁、做什么。
  - 右侧常驻商家详情顶栏内置**单点阶段流转条**（`新建联 › 聊需求 › 已报价 › 待下单 › 已下单`），支持一键推进、`暂缓（静默）` 与 `恢复跟进`。
  - 顶部 4 态切换（`待跟进` / `待确认` / `全部商家` / `已暂缓`），配合实时搜索、阶段筛选与后台自动同步状态胶囊。
- **增量 AI 整理与自动流水线**：
  - `src/wechat_agent/v2/auto_pipeline.py` 与 `src/wechat_agent/v2/summarizer.py` 按消息增量触发，1 个商家 = 1 次 LLM 调用，自动提取待确认跟进建议（`merchant_todos`）、货品/报价/卡点摘要及 AI 身份辅助判断。
  - `src/wechat_agent/v2/shipment_scanner.py` 自动识别 `EU-FH` 头程单号并沉淀时间线备货档案（`merchant_demand_entries`）；`已暂缓` 商家默认静默，仅在人工恢复或出现新 `EU-FH` 单据时自动唤醒。
- **统一联系人身份管理**：
  - 独立「联系人身份」名录页集中维护 `商家` / `服务商/货代` / `平台运营` / `非业务` 四类身份，支持人工锁身份（`role_locked`）、忽略 AI 误报与一键移回工作台。
- **本机优先与群聊溯源**：
  - 基于本地 SQLite（**Schema 34**）与本机 `wx-cli` 数据源，设置页提供 `wx-cli` 实时连通探测（`GET /api/v2/source/status`）与 DeepSeek / OpenAI 预设模型配置（API Key 存入本机 Keychain）。
  - `src/wechat_agent/v2/context_loader.py` 自动关联目标商家的私聊与群聊 10 分钟窗口上下文，支持从待办与档案一键定位微信原文。

## 本地开发与启动

```bash
# 1. 运行后端测试
.venv/bin/pytest -q

# 2. 运行前端单元测试并构建
cd frontend && npx vitest run src/features/v2/workspaceState.test.ts && npm run build && cd ..

# 3. 启动本地服务（默认 http://127.0.0.1:8766）
.venv/bin/python -m uvicorn wechat_agent.api.app:app_factory --factory --host 127.0.0.1 --port 8766
```

更多说明见 [docs/README.md](docs/README.md)。
