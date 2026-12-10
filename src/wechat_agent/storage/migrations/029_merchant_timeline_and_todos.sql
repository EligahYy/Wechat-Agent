-- Schema 30: 双时间线条例化沉淀（备货需求时间线 + AI 辅助跟进待办清单）

CREATE TABLE IF NOT EXISTS merchant_demand_entries (
    entry_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    event_date TEXT NOT NULL,
    category TEXT NOT NULL CHECK(category IN (
        '备货计划', '询价报价', '渠道时效', '异常卡点', '合规资质', '发货单号', '其他'
    )),
    summary TEXT NOT NULL,
    evidence_msg_ids TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(evidence_msg_ids)),
    source TEXT NOT NULL DEFAULT 'ai' CHECK(source IN ('ai', 'manual')),
    dedupe_key TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(account_id, contact_id, dedupe_key),
    FOREIGN KEY (account_id, contact_id) REFERENCES contacts(account_id, contact_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_demand_entries_contact_date
    ON merchant_demand_entries(account_id, contact_id, event_date DESC, created_at DESC);

CREATE TABLE IF NOT EXISTS merchant_todos (
    todo_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    title TEXT NOT NULL,
    due_date TEXT,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK(status IN ('suggested', 'open', 'done', 'dismissed')),
    source TEXT NOT NULL DEFAULT 'manual' CHECK(source IN ('ai', 'manual')),
    evidence_msg_id TEXT,
    completion_note TEXT NOT NULL DEFAULT '',
    dedupe_key TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    completed_at TEXT,
    FOREIGN KEY (account_id, contact_id) REFERENCES contacts(account_id, contact_id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_merchant_todos_ai_dedupe
    ON merchant_todos(account_id, contact_id, dedupe_key)
    WHERE dedupe_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_merchant_todos_contact_status
    ON merchant_todos(account_id, contact_id, status, due_date);

-- 回填已有 merchant_cards 中的 next_action / next_follow_up_at 到 merchant_todos
INSERT OR IGNORE INTO merchant_todos (
    todo_id, account_id, contact_id, title, due_date, status, source, dedupe_key
)
SELECT
    'legacy-' || lower(hex(randomblob(8))),
    account_id,
    contact_id,
    CASE
        WHEN TRIM(COALESCE(next_action, '')) <> '' THEN TRIM(next_action)
        ELSE '按期跟进该商家'
    END,
    NULLIF(TRIM(COALESCE(next_follow_up_at, '')), ''),
    'open',
    'manual',
    'legacy-migrated'
FROM merchant_cards
WHERE TRIM(COALESCE(next_action, '')) <> ''
   OR TRIM(COALESCE(next_follow_up_at, '')) <> '';
