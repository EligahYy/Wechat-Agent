# WeChat Agent (v2 极简跟进工作台)

在 Mac 本机归档微信私聊和群聊，面向欧区半托管头程备货业务，将沟通记录转化为**转化漏斗、今日必跟队列、核心卡点摘要与闭环跟进状态管理**。

## v2 核心升级

- **产品定位升级**：聚焦**“半托商家转化漏斗 + 今日必跟队列 + 跟进排期与流水时间轴”**，移除冗余功能，专注一线日常推进。
- **单次调用不卡死**：`src/wechat_agent/v2/summarizer.py` 中 1 个商家 = 1 次 LLM 调用，宽松容错不连坐，支持人工阶段锁定（`stage_locked`）与 AI 身份辅助判断。
- **极简数据模型**：数据库 Schema 28，`merchant_cards` 记录漏斗阶段、卡点、报价、下次跟进日期与下一步动作，`follow_up_logs` 沉淀完整的跟进打卡与阶段推进时间轴。
- **群聊不丢上下文**：`src/wechat_agent/v2/context_loader.py` 自动拉取目标商家的私聊、群内发言及 10 分钟窗口内我方直接回复，并将图片/文件/表格附件映射为带文件名的占位文本。

## 本地开发与启动

```bash
# 1. 运行 v2 单元测试
.venv/bin/pytest tests/test_v2_workspace.py -q

# 2. 构建前端
cd frontend && npm run build && cd ..

# 3. 启动本地服务
.venv/bin/python -m uvicorn wechat_agent.api.app:app_factory --factory --host 127.0.0.1 --port 8766
```

详见 [docs/README.md](docs/README.md)。
