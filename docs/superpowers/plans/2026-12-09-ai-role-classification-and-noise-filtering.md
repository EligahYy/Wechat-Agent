# AI 角色自动识别与整理链路提纯 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 为联系人管理增加「硬规则 + 打包 LLM」AI 自动角色识别与手动锁定机制，同时升级 v2 AI 整理链路的群聊防串台、业务白/黑名单门控与证据原话溯源，彻底消除“闲聊/机器人/无关服务商消息被硬总结成业务卡点”的问题。

**Architecture:** 上游在 `contacts` 表扩展 `role_locked` / `role_source` / `role_reason`（Schema 29），通过 `contacts/classifier.py` 对活跃 `unknown` 联系人按每 20 人一批短连接并发分类、高置信度自动落库且永不覆盖人工修改；下游在 `v2/context_loader.py` 拦截机器人与无关第三方群聊噪声，在 `v2/summarizer.py` 增加 0-Token 短路与 `has_business_update` 硬门控，并在工作台卡片展示 `evidence_msg_ids` 对应的原话证据。

**Tech Stack:** Python 3.11+, FastAPI, SQLite (Schema 29), Pydantic v2, httpx (async), React 19, TypeScript, Vite, pytest

**Spec:** 基于本会话 brainstorming 讨论共识（上游自动落角色 + 手动锁定；下游去噪 + 欧区半托管头程业务门控 + 证据溯源）。

## Global Constraints

- 所有用户可见文案、提示词、错误提示与 UI 标签使用简体中文。
- 严格遵循短连接原则：SQLite 连接不得在等待 LLM HTTP 响应期间持有；批量调用使用 `asyncio.Semaphore(3)` 限流。
- 人工操作永远高于 AI 推断：`role_locked = 1` 的联系人角色、人工写入的 `business_scope_overrides`、`merchant_cards.stage_locked = 1` 以及 `manual_note` / `tracking_numbers` 均不可被 AI 覆盖。
- 遵循 Schema 演进规范：增量 SQL 迁移文件命名为 `028_contact_role_auto.sql`，更新 `SCHEMA_VERSION = 29`，严禁修改已发布的旧迁移文件。
- 前端严格保持零未使用 TypeScript 导入（确保 `npm run build` / `tsc -b` 零报错）。

## Review Focus

1. **已有人工标注角色升级保护**：老库升级到 Schema 29 时，现存 `role != 'unknown'` 的联系人必须自动回填 `role_locked = 1, role_source = 'manual'`，否则首次 AI 批量识别可能误覆盖用户此前辛苦标注的 82 位商家与 78 位服务商（在 Task 1 单元测试固定）。
2. **人工手动移出/加入业务范围保护**：AI 识别出机器人或无关号并尝试自动移出业务范围时，若该联系人已存在 `business_scope_overrides` 记录（如用户手动加入过），必须跳过写入而非覆盖（在 Task 2 单元测试固定）。
3. **LLM 批量返回缺项、非法角色或重复 ID**：20 人打包分类请求中，模型可能漏掉部分 `contact_id`、返回非法 role 字符串或把置信度写错；代码必须按白名单校验、单条容错、跳过异常项而不回滚整批有效结果（在 Task 2 单元测试固定）。
4. **群聊中 `unknown` 路人与其他商家防串台**：大群中目标商家发言后 10 分钟内，若出现 `unknown` 联系人、机器人或 `provider` 发出的面单/售后消息，不得进入目标商家上下文（在 Task 4 单元测试固定）。
5. **模型返回 `has_business_update = false` 时的卡片防清空保护**：近期消息全为寒暄或无关通知时，刷新卡片不得清空或覆盖原有的 `goods_summary`、`route_quote`、`blocker`、`summary` 与 `stage`，仅推进 `last_analyzed_msg_id`（在 Task 5 单元测试固定）。

---

### Task 1: Schema 29 迁移与人工角色自动加锁

**Files:**
- Create: `src/wechat_agent/storage/migrations/028_contact_role_auto.sql`
- Modify: `src/wechat_agent/storage/db.py:9,80-141`
- Modify: `src/wechat_agent/contacts/service.py:145-221`
- Test: `tests/test_contact_role_auto_schema.py`

**Interfaces:**
- Consumes: `open_db`, `migrate_db` (`src/wechat_agent/storage/db.py`), `set_roles`, `list_contacts` (`src/wechat_agent/contacts/service.py`)
- Produces:
  - `contacts` 表新列：`role_locked INTEGER NOT NULL DEFAULT 0`, `role_source TEXT NOT NULL DEFAULT 'unknown'`, `role_reason TEXT NOT NULL DEFAULT ''`, `role_classified_at TEXT`
  - `list_contacts(...)` 每条 item 新增字段：`role_source: str`, `role_locked: bool`, `role_reason: str`
  - `set_roles(...)` 人工保存时强制设置 `role_locked = 1, role_source = 'manual', role_reason = ''`

- [ ] **Step 1: Write the failing test**

创建 `tests/test_contact_role_auto_schema.py`，验证：
1. `migrate_db` 升级到 `SCHEMA_VERSION == 29` 后，`contacts` 表包含 `role_locked`, `role_source`, `role_reason`, `role_classified_at`；
2. 已有 `role = 'merchant'` 的老数据迁移后自动获得 `role_locked = 1, role_source = 'manual'`，而 `role = 'unknown'` 保持 `role_locked = 0, role_source = 'unknown'`；
3. 调用 `set_roles` 修改某位 `unknown` 联系人后，其 `role_locked == 1, role_source == 'manual'`，且 `list_contacts` 返回对应字段。

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_contact_role_auto_schema.py -v`
Expected: FAIL (`SCHEMA_VERSION` 仍为 28 / 缺少 `role_locked` 列)

- [ ] **Step 3: Implement Schema 29 migration and `contacts/service.py` locking**

1. 新建 `src/wechat_agent/storage/migrations/028_contact_role_auto.sql`：
   - `ALTER TABLE contacts ADD COLUMN role_locked INTEGER NOT NULL DEFAULT 0;`
   - `ALTER TABLE contacts ADD COLUMN role_source TEXT NOT NULL DEFAULT 'unknown';`
   - `ALTER TABLE contacts ADD COLUMN role_reason TEXT NOT NULL DEFAULT '';`
   - `ALTER TABLE contacts ADD COLUMN role_classified_at TEXT;`
   - `UPDATE contacts SET role_locked = 1, role_source = 'manual' WHERE is_self = 0 AND role != 'unknown';`
   - `CREATE INDEX IF NOT EXISTS idx_contacts_unclassified ON contacts(account_id, role_locked, role) WHERE is_self = 0 AND identity_state = 'active';`
2. 在 `src/wechat_agent/storage/db.py` 将 `SCHEMA_VERSION` 升至 `29`，并在迁移序列末尾挂载 `028_contact_role_auto.sql`。
3. 在 `src/wechat_agent/contacts/service.py`：
   - `set_roles` 的 `UPDATE contacts` 语句同步更新 `role_locked=1, role_source='manual', role_reason=''`（即使 `changed` 为 `False`，只要人工显式确认当前角色也应加锁）。
   - `list_contacts` 返回项增加 `"role_source": row["role_source"], "role_locked": bool(row["role_locked"]), "role_reason": row["role_reason"] or ""`。

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_contact_role_auto_schema.py tests/test_business_scope.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/storage/migrations/028_contact_role_auto.sql src/wechat_agent/storage/db.py src/wechat_agent/contacts/service.py tests/test_contact_role_auto_schema.py
git commit -m "feat(contacts): add Schema 29 role_locked/role_source columns and lock manual role edits"
```

---

### Task 2: AI 辅助联系人角色自动识别引擎（硬规则 + 20 人打包短连接 LLM）

**Files:**
- Create: `src/wechat_agent/contacts/classifier.py`
- Test: `tests/test_contact_classifier.py`

**Interfaces:**
- Consumes: `open_existing_db`, `CredentialStore`, `_load_model_request_config`, `_post_chat_json` (`src/wechat_agent/v2/summarizer.py`)
- Produces:
  - `is_bot_name(name: str) -> bool`（供 Task 4 复用）
  - `classify_by_rules(display_name: str, recent_texts: list[str]) -> RuleDecision | None`
  - `async def classify_unknown_contacts_short_conn(db_path: Path, account_id: str, credentials: CredentialStore, *, limit: int = 100, batch_size: int = 20, auto_exclude_bots: bool = True, caller=None) -> dict`
    - 返回：`{"scanned": int, "rule_updated": int, "ai_updated": int, "auto_excluded": int, "skipped": int, "failed_batches": int}`

- [ ] **Step 1: Write the failing test**

创建 `tests/test_contact_classifier.py`，覆盖：
1. `is_bot_name` 与 `classify_by_rules`：匹配 `荣达AI客服（发面单）`、`荣达机器人001` 等直接判为机器人（`role='provider', exclude=True, source='rule'`），不调用 LLM；
2. 人工已加锁（`role_locked=1`）的联系人绝不被规则或 AI 修改；
3. 人工已有 `business_scope_overrides(included=1)` 的机器人不被自动移出业务范围；
4. 20 人打包调用 stub LLM：高置信度 `merchant`/`provider`/`platform` 自动落库并写入 `role_source='ai'`、`role_reason`、`role_classified_at`；低置信度保持 `unknown`；
5. LLM 返回缺失某 ID、非法 role 或多余脏数据时单条跳过、其余有效项正常落库。

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_contact_classifier.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'wechat_agent.contacts.classifier'`)

- [ ] **Step 3: Implement `src/wechat_agent/contacts/classifier.py`**

实现：
- `BOT_NAME_RE`（匹配 `机器人|AI客服|发面单|小助手|自动通知|系统消息|群助手|播报` 等）；
- 候选人挑选 SQL：仅选 `is_self=0 AND identity_state='active' AND role='unknown' AND role_locked=0`，优先按最近发言时间倒序取前 `limit` 位（走 `messages_sender` 索引）；
- 第一阶段规则预筛：命中机器人的直接写入 `role='provider', role_source='rule', role_reason='自动识别：机器人/客服通知'`；若 `auto_exclude_bots=True` 且该联系人在 `business_scope_overrides` 中无记录，则插入 `included=0, version=1`；
- 第二阶段打包 LLM 分类：为每位剩余候选人拼装紧凑画像（`contact_id`、备注/昵称、最多 3 个所在群名、本人最近 5 条非空发言各截断至 80 字），按 `batch_size=20` 分批，释放 DB 连接后以 `asyncio.Semaphore(3)` 并发调用 `_post_chat_json`（或测试注入的 `caller`）；
- 落库阶段：仅当 `confidence == "high"` 且 `role in {"merchant", "provider", "platform"}` 时短连接 `UPDATE contacts SET role=?, role_source='ai', role_reason=?, role_classified_at=?, role_version=role_version+1 WHERE account_id=? AND contact_id=? AND role_locked=0`。

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_contact_classifier.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/contacts/classifier.py tests/test_contact_classifier.py
git commit -m "feat(contacts): add rule + batched LLM auto role classifier with manual lock protection"
```

---

### Task 3: 联系人 AI 自动识别 API 与前端入口

**Files:**
- Modify: `src/wechat_agent/api/contacts.py:90-108`
- Modify: `frontend/src/api/types.ts`
- Modify: `frontend/src/features/contacts/ContactsPage.tsx`
- Test: `tests/test_contacts_classify_api.py`

**Interfaces:**
- Consumes: `classify_unknown_contacts_short_conn` (`src/wechat_agent/contacts/classifier.py`)
- Produces:
  - `POST /api/contacts/classify-auto`：请求体 `{account_id: str, limit: int = 100, auto_exclude_bots: bool = True}`，返回分类统计 JSON
  - `Contact` 前端类型新增可选字段：`role_source?: "manual" | "ai" | "rule" | "unknown"`, `role_locked?: boolean`, `role_reason?: string`

- [ ] **Step 1: Write the failing test**

创建 `tests/test_contacts_classify_api.py`（使用 FastAPI `TestClient` + stubbed classifier），验证：
1. `POST /api/contacts/classify-auto` 校验 `account_id` 授权并返回 `scanned/rule_updated/ai_updated/auto_excluded`；
2. 未配置模型时返回 502 及清晰中文错误消息。

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_contacts_classify_api.py -v`
Expected: FAIL (404 Not Found)

- [ ] **Step 3: Implement endpoint and ContactsPage button + AI badge**

1. 在 `src/wechat_agent/api/contacts.py` 新增 `ClassifyAutoRequest` 与 `async def classify_contacts_auto(...)`，短连接鉴权后调用 `classify_unknown_contacts_short_conn`。
2. 在 `frontend/src/api/types.ts` 为 `Contact` 补充 `role_source`、`role_locked`、`role_reason`。
3. 在 `frontend/src/features/contacts/ContactsPage.tsx`：
   - 管理视图工具栏增加「AI 自动识别身份」按钮（调用 `POST /api/contacts/classify-auto`，完成后 Toast 汇报识别数量并刷新列表与工作台 `onScopeChanged?.()`）；
   - 身份列在 `role_source === "ai" || role_source === "rule"` 时展示轻量提示（如 `AI 识别 · {role_reason}`），人工修改身份后自动消失并锁定。

- [ ] **Step 4: Run test & frontend type check**

Run: `pytest tests/test_contacts_classify_api.py -v && cd frontend && npm run build`
Expected: PASS & build succeeds with 0 TS errors

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/api/contacts.py frontend/src/api/types.ts frontend/src/features/contacts/ContactsPage.tsx tests/test_contacts_classify_api.py
git commit -m "feat(contacts): expose AI auto role classification API and management UI trigger"
```

---

### Task 4: `v2/context_loader.py` 上下文提纯与群聊防串台

**Files:**
- Modify: `src/wechat_agent/v2/context_loader.py:1-205`
- Test: `tests/test_v2_context_filtering.py`

**Interfaces:**
- Consumes: `is_bot_name` (`src/wechat_agent/contacts/classifier.py`)
- Produces:
  - `MerchantContext` 新增字段：`has_substantive_content: bool`（是否至少包含 1 条非寒暄/非机器人实质消息）
  - `load_merchant_context(..., include_provider_freight: bool = False)`：
    - 群聊默认只保留「目标商家本人 + 我方(`is_self=1`)引用或 10 分钟窗口回复」；
    - 屏蔽机器人发言人（`is_bot_name`）及 `unknown` / 无关 `provider` 在群里的发言；
    - 若 `include_provider_freight=True`，仅放行命中欧区头程白名单正则且处于目标商家 10 分钟窗口内的 `provider` 发言。
  - `format_transcript(lines, *, today: date | None = None)`：顶部注明当前日期并区分 `[私聊]` / `[群:群名]`。

- [ ] **Step 1: Write the failing test**

创建 `tests/test_v2_context_filtering.py`，覆盖：
1. 群里目标商家发问后 2 分钟内，机器人账号（`荣达AI客服（发面单）`）、`unknown` 路人、以及 `provider` 发出的“面单已出/退件处理”消息**全部被过滤**，只有我方(`is_self=1`)回复被保留；
2. 仅有“好的/收到/🙏”等寒暄消息时，`has_substantive_content` 为 `False`；
3. 私聊消息（非机器人、非系统/撤回）全部保留，且含业务文字时 `has_substantive_content` 为 `True`；
4. `format_transcript` 正确输出当前日期锚点。

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_v2_context_filtering.py -v`
Expected: FAIL (`unknown` / 机器人消息仍被纳入，且无 `has_substantive_content` 字段)

- [ ] **Step 3: Implement context purification in `src/wechat_agent/v2/context_loader.py`**

1. SQL 查询同时选出 `COALESCE(NULLIF(trim(c.remark),''), NULLIF(trim(c.nickname),''), '') AS sender_name`。
2. 过滤 `is_bot_name(sender_name)` 发出的消息；群聊中将原先宽泛的 `else:` 拆分为：
   - `is_self`：保留（引用目标商家消息或在 10 分钟窗口内且无其他商家插话）；
   - `provider`：默认跳过（仅当 `include_provider_freight=True` 且命中 `FREIGHT_SIGNAL_RE` 且在 10 分钟窗口内时放行）；
   - 其他 `unknown` / `platform` / 其他 `merchant`：在群聊中一律不作为目标商家上下文（其他 `merchant` 依然置位 `other_merchant_spoke[room] = True`）。
3. 计算 `has_substantive_content = any(not is_closing_ack(line.text) for line in recent)`。
4. `format_transcript` 顶部增加 `当前日期：YYYY-MM-DD`。

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_v2_context_filtering.py tests/test_v2_workspace.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/v2/context_loader.py tests/test_v2_context_filtering.py
git commit -m "feat(v2): filter bots and unrelated group speakers out of merchant context"
```

---

### Task 5: `v2/summarizer.py` 0-Token 短路与业务门控（宁缺毋滥）

**Files:**
- Modify: `src/wechat_agent/v2/summarizer.py:31-283`
- Test: `tests/test_v2_summarizer_gating.py`

**Interfaces:**
- Consumes: `MerchantContext.has_substantive_content` (`src/wechat_agent/v2/context_loader.py`)
- Produces:
  - `CardUpdate` 新增 `has_business_update: bool = True`
  - `_prepare_refresh`：当 `not ctx.lines` 或 `not ctx.has_substantive_content` 时短路跳过 LLM（0 Token）
  - `_persist_refresh`：当 `parsed.has_business_update is False` 时，禁止覆盖原 `stage` / `goods_summary` / `route_quote` / `blocker` / `summary`，仅更新 `last_analyzed_msg_id` 与 `last_analyzed_at`

- [ ] **Step 1: Write the failing test**

创建 `tests/test_v2_summarizer_gating.py`，覆盖：
1. 仅有寒暄消息时，调用 `refresh_merchant_card` 不会触发 `caller`（调用次数 == 0），原有卡片字段保持不变；
2. 模型返回 `{"has_business_update": false, "blocker": "闲聊无进展", "summary": "双方寒暄"}` 时，数据库中原有 `stage="询价中"`、`goods_summary="家居收纳 3CBM"`、`blocker="等德国海派报价"` 保持原封不动，仅更新 `last_analyzed_at`；
3. 模型返回 `{"has_business_update": true, ...}` 时正常更新对应字段。

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_v2_summarizer_gating.py -v`
Expected: FAIL (`has_business_update` 未处理，原有 `blocker` 被覆盖)

- [ ] **Step 3: Implement gating & prompt hardening in `src/wechat_agent/v2/summarizer.py`**

1. 重写 `SUMMARIZE_PROMPT`：
   - 明确**白名单**（欧区半托管头程备货：货品/货量、目的国/海外仓、海卡/海派/空派/铁派报价与时效、下单决策卡点）与**黑名单**（日常寒暄、机器人播报、发面单/打单、尾程派送、售后退件、非头程杂项）；
   - 要求先判断 `has_business_update`（布尔值）：无头程相关新进展时必须返回 `false`，不得硬凑卡点或摘要；
   - 强调以最新日期为准，不得把数月前的过期报价当成当前报价。
2. 在 `_prepare_refresh` 中对 `not ctx.has_substantive_content` 做 0-Token 短路。
3. 在 `_persist_refresh` 中对 `not parsed.has_business_update` 走仅更新 `last_analyzed_msg_id` / `last_analyzed_at` / `updated_at` 的轻量分支（若无历史行则初始化 `待破冰` + `"近期无头程相关有效沟通"`）。

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_v2_summarizer_gating.py tests/test_v2_workspace.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/v2/summarizer.py tests/test_v2_summarizer_gating.py
git commit -m "feat(v2): add 0-token short-circuit and has_business_update gating to summarizer"
```

---

### Task 6: 证据原话溯源（后端批量解析 + 工作台气泡展示）

**Files:**
- Modify: `src/wechat_agent/api/v2_workspace.py:200-327`
- Modify: `frontend/src/api/types.ts`
- Modify: `frontend/src/features/v2/V2WorkspacePage.tsx`
- Modify: `frontend/src/styles/v2.css`
- Test: `tests/test_v2_workspace.py`

**Interfaces:**
- Consumes: `merchant_cards.evidence_msg_ids`
- Produces:
  - `GET /api/v2/merchants` 每条 item 新增 `evidence_snippets: list[{message_id: str, sent_at: str, sender_label: str, text: str}]`
  - 工作台「近期沟通摘要」卡片下方展示 1~3 条紧凑原话证据条（时间 + 发言方 + 原文截断），一眼可核验

- [ ] **Step 1: Write the failing test**

在 `tests/test_v2_workspace.py` 新增 `test_v2_merchants_returns_evidence_snippets`，验证：
1. `merchant_cards.evidence_msg_ids` 存在有效 `message_id` 时，`GET /api/v2/merchants` 返回对应的 `evidence_snippets`（含 `sent_at`、`sender_label`、`text`）；
2. 无证据或 `message_id` 已被撤回/删除时返回空列表 `[]`，不报错。

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_v2_workspace.py::test_v2_merchants_returns_evidence_snippets -v`
Expected: FAIL (`evidence_snippets` 字段不存在)

- [ ] **Step 3: Implement batched evidence lookup & UI snippet strip**

1. 在 `src/wechat_agent/api/v2_workspace.py` 中收集所有 `included_rows` 的 `evidence_msg_ids` 去重集合，用**单条** `SELECT m.message_id, m.sent_at, m.sender_id, m.kind, m.body, COALESCE(c.is_self, 0) AS is_self FROM messages m LEFT JOIN contacts c ... WHERE m.account_id=? AND m.message_id IN (...)` 批量查出并组装 `evidence_snippets`（单次主键查找 < 2ms，无 N+1）。
2. 更新 `frontend/src/api/types.ts` 添加 `V2EvidenceSnippet` 与 `evidence_snippets`。
3. 在 `frontend/src/features/v2/V2WorkspacePage.tsx` 的「近期沟通摘要」下方渲染紧凑的「AI 判断依据」原话条，并在 `frontend/src/styles/v2.css` 补充简洁样式。

- [ ] **Step 4: Run full test suite & frontend build**

Run: `pytest -q && cd frontend && npm run build`
Expected: 全部测试通过，前端构建 0 报错

- [ ] **Step 5: Commit**

```bash
git add src/wechat_agent/api/v2_workspace.py frontend/src/api/types.ts frontend/src/features/v2/V2WorkspacePage.tsx frontend/src/styles/v2.css tests/test_v2_workspace.py
git commit -m "feat(v2): surface evidence message snippets on merchant cards for AI traceability"
```
