-- Schema 43: Cloud Server Edition v2.0 dual-region architecture, collector registry,
-- bidirectional sync blacklist & resync queue, monotonic messages.ingest_seq,
-- CompanyMemoryDoc JSON ledger columns, and unlimited slot-keyed company_todos.

CREATE TABLE IF NOT EXISTS cloud_meta (
    meta_key   TEXT PRIMARY KEY,
    int_value  INTEGER NOT NULL DEFAULT 0,
    text_value TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS cloud_users (
    user_id              TEXT PRIMARY KEY,
    username             TEXT NOT NULL UNIQUE,
    password_hash        TEXT NOT NULL,
    display_name         TEXT NOT NULL,
    role                 TEXT NOT NULL DEFAULT 'rep' CHECK(role IN ('admin', 'rep')),
    allowed_regions_json TEXT NOT NULL DEFAULT '["eu"]' CHECK(json_valid(allowed_regions_json)),
    active               INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)),
    created_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS cloud_sessions (
    session_hash TEXT PRIMARY KEY,
    user_id      TEXT NOT NULL REFERENCES cloud_users(user_id) ON DELETE CASCADE,
    expires_at   TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    last_seen_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_cloud_sessions_user
    ON cloud_sessions(user_id, expires_at);

CREATE TABLE IF NOT EXISTS region_configs (
    region                   TEXT PRIMARY KEY CHECK(region IN ('eu', 'us')),
    label                    TEXT NOT NULL,
    default_receiver_user_id TEXT DEFAULT NULL REFERENCES cloud_users(user_id) ON DELETE SET NULL,
    channels_json            TEXT NOT NULL CHECK(json_valid(channels_json)),
    order_prefix             TEXT NOT NULL,
    updated_at               TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

INSERT OR IGNORE INTO region_configs (region, label, channels_json, order_prefix)
VALUES
    ('eu', '欧区', '["海运","班列","卡航","空派"]', 'EU-FH'),
    ('us', '美区', '["美森","以星","普船","海卡","空派"]', 'FH');

CREATE TABLE IF NOT EXISTS collector_accounts (
    collector_wxid     TEXT PRIMARY KEY,
    display_name       TEXT NOT NULL DEFAULT '',
    owner_user_id      TEXT DEFAULT NULL REFERENCES cloud_users(user_id) ON DELETE SET NULL,
    default_region     TEXT NOT NULL DEFAULT 'eu' CHECK(default_region IN ('eu', 'us')),
    token_hash         TEXT NOT NULL DEFAULT '',
    token_hint         TEXT NOT NULL DEFAULT '',
    enabled            INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
    status             TEXT NOT NULL DEFAULT 'offline'
        CHECK(status IN ('online', 'offline', 'account_mismatch', 'wechat_locked')),
    active_wechat_wxid TEXT NOT NULL DEFAULT '',
    wechat_version     TEXT NOT NULL DEFAULT '',
    collector_version  TEXT NOT NULL DEFAULT '',
    last_heartbeat_at  TEXT DEFAULT NULL,
    last_push_at       TEXT DEFAULT NULL,
    pushed_today_count INTEGER NOT NULL DEFAULT 0,
    pushed_today_date  TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS conversation_collectors (
    account_id      TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    collector_wxid  TEXT NOT NULL,
    first_seen_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    last_seen_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (account_id, conversation_id, collector_wxid),
    FOREIGN KEY (account_id, conversation_id) REFERENCES conversations(account_id, conversation_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS contact_collector_remarks (
    collector_wxid TEXT NOT NULL,
    contact_id     TEXT NOT NULL,
    remark         TEXT NOT NULL DEFAULT '',
    nickname       TEXT NOT NULL DEFAULT '',
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (collector_wxid, contact_id)
);

CREATE INDEX IF NOT EXISTS idx_contact_collector_remarks_cid
    ON contact_collector_remarks(contact_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS sync_blacklist (
    entry_id             TEXT PRIMARY KEY,
    target_type          TEXT NOT NULL CHECK(target_type IN ('contact', 'group')),
    target_id            TEXT NOT NULL DEFAULT '',
    match_name           TEXT NOT NULL DEFAULT '',
    scope_collector_wxid TEXT NOT NULL DEFAULT '*',
    active               INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0, 1)),
    reason               TEXT NOT NULL DEFAULT '',
    updated_by           TEXT NOT NULL DEFAULT '',
    created_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_sync_blacklist_active_target
    ON sync_blacklist(active, target_type, target_id);

INSERT OR IGNORE INTO cloud_meta (meta_key, int_value, text_value)
VALUES ('blacklist_policy_version', 1, '');

CREATE TABLE IF NOT EXISTS collector_resync_tasks (
    task_id        TEXT PRIMARY KEY,
    collector_wxid TEXT NOT NULL,
    target_type    TEXT NOT NULL CHECK(target_type IN ('contact', 'group')),
    target_id      TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'acked')),
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    acked_at       TEXT DEFAULT NULL
);

CREATE INDEX IF NOT EXISTS idx_collector_resync_pending
    ON collector_resync_tasks(collector_wxid, status, created_at ASC);

-- Conversations: record collector_wxid and peer_contact_id for priv:<collector>:<peer>
ALTER TABLE conversations ADD COLUMN collector_wxid TEXT NOT NULL DEFAULT '';
ALTER TABLE conversations ADD COLUMN peer_contact_id TEXT DEFAULT NULL;

-- Messages: monotonic arrival sequence `ingest_seq` decoupled from `sent_at`
ALTER TABLE messages ADD COLUMN ingest_seq INTEGER DEFAULT NULL;

UPDATE messages SET ingest_seq = rowid WHERE ingest_seq IS NULL;

INSERT INTO cloud_meta (meta_key, int_value, text_value)
VALUES ('messages_ingest_seq', COALESCE((SELECT MAX(ingest_seq) FROM messages), 0), '')
ON CONFLICT(meta_key) DO UPDATE SET
    int_value = MAX(cloud_meta.int_value, excluded.int_value);

CREATE INDEX IF NOT EXISTS idx_messages_conv_ingest_seq
    ON messages(account_id, conversation_id, ingest_seq ASC);

CREATE INDEX IF NOT EXISTS idx_messages_account_ingest_seq
    ON messages(account_id, ingest_seq ASC);

CREATE TRIGGER IF NOT EXISTS trg_messages_assign_ingest_seq
AFTER INSERT ON messages
WHEN NEW.ingest_seq IS NULL
BEGIN
    INSERT INTO cloud_meta (meta_key, int_value, text_value, updated_at)
    VALUES ('messages_ingest_seq', 1, '', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    ON CONFLICT(meta_key) DO UPDATE SET
        int_value = cloud_meta.int_value + 1,
        updated_at = excluded.updated_at;
    UPDATE messages
    SET ingest_seq = (SELECT int_value FROM cloud_meta WHERE meta_key = 'messages_ingest_seq')
    WHERE account_id = NEW.account_id AND message_id = NEW.message_id;
END;

-- Conversation watermarks: track last_scanned_ingest_seq alongside last_scanned_msg_id
ALTER TABLE conversation_watermarks ADD COLUMN last_scanned_ingest_seq INTEGER NOT NULL DEFAULT 0;

-- Companies: region ('eu'|'us'), owner_user_id, lead_source, dual-anchor ingest watermark, dirty_since, and CompanyMemoryDoc JSON
ALTER TABLE companies ADD COLUMN region TEXT NOT NULL DEFAULT 'eu' CHECK(region IN ('eu', 'us'));
ALTER TABLE companies ADD COLUMN owner_user_id TEXT DEFAULT NULL;
ALTER TABLE companies ADD COLUMN lead_source TEXT NOT NULL DEFAULT 'native' CHECK(lead_source IN ('native', 'cross_region', 'manual'));
ALTER TABLE companies ADD COLUMN last_analyzed_ingest_seq INTEGER NOT NULL DEFAULT 0;
ALTER TABLE companies ADD COLUMN dirty_since TEXT DEFAULT NULL;
ALTER TABLE companies ADD COLUMN memory_doc_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(memory_doc_json));
ALTER TABLE companies ADD COLUMN memory_doc_version INTEGER NOT NULL DEFAULT 1;

CREATE INDEX IF NOT EXISTS idx_companies_region_owner_stage
    ON companies(account_id, region, owner_user_id, stage, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_companies_dirty_queue
    ON companies(account_id, dirty_since ASC)
    WHERE dirty_since IS NOT NULL;

-- Company todos: add topic_key for unlimited non-duplicate parallel AI todos
ALTER TABLE company_todos ADD COLUMN topic_key TEXT NOT NULL DEFAULT '';

CREATE UNIQUE INDEX IF NOT EXISTS uq_company_todos_ai_topic
    ON company_todos(account_id, company_id, topic_key)
    WHERE status = 'open' AND source = 'ai' AND topic_key != '';

-- Rebuild company_contacts with PRIMARY KEY (account_id, region, contact_id)
CREATE TABLE company_contacts_v43 (
    account_id TEXT NOT NULL,
    region     TEXT NOT NULL DEFAULT 'eu' CHECK(region IN ('eu', 'us')),
    contact_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (account_id, region, contact_id),
    FOREIGN KEY (account_id, company_id) REFERENCES companies(account_id, company_id) ON DELETE CASCADE,
    FOREIGN KEY (account_id, contact_id) REFERENCES contacts(account_id, contact_id) ON DELETE CASCADE
);

INSERT INTO company_contacts_v43 (account_id, region, contact_id, company_id, created_at)
SELECT
    cc.account_id,
    COALESCE((SELECT c.region FROM companies c WHERE c.account_id = cc.account_id AND c.company_id = cc.company_id), 'eu'),
    cc.contact_id,
    cc.company_id,
    cc.created_at
FROM company_contacts cc;

DROP TABLE company_contacts;
ALTER TABLE company_contacts_v43 RENAME TO company_contacts;

CREATE INDEX IF NOT EXISTS idx_company_contacts_company
    ON company_contacts(account_id, company_id, created_at ASC);

CREATE INDEX IF NOT EXISTS idx_company_contacts_region_contact
    ON company_contacts(account_id, region, contact_id);

-- Rebuild company_shops with PRIMARY KEY (account_id, region, shop_id)
CREATE TABLE company_shops_v43 (
    account_id         TEXT NOT NULL,
    region             TEXT NOT NULL DEFAULT 'eu' CHECK(region IN ('eu', 'us')),
    shop_id            TEXT NOT NULL,
    company_id         TEXT NOT NULL,
    shop_name          TEXT NOT NULL DEFAULT '',
    merchant_entity_id TEXT NOT NULL DEFAULT '',
    route_note         TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (account_id, region, shop_id),
    FOREIGN KEY (account_id, company_id) REFERENCES companies(account_id, company_id) ON DELETE CASCADE
);

INSERT INTO company_shops_v43 (account_id, region, shop_id, company_id, shop_name, merchant_entity_id, route_note, created_at)
SELECT
    cs.account_id,
    COALESCE((SELECT c.region FROM companies c WHERE c.account_id = cs.account_id AND c.company_id = cs.company_id), 'eu'),
    cs.shop_id,
    cs.company_id,
    cs.shop_name,
    cs.merchant_entity_id,
    cs.route_note,
    cs.created_at
FROM company_shops cs;

DROP TABLE company_shops;
ALTER TABLE company_shops_v43 RENAME TO company_shops;

CREATE INDEX IF NOT EXISTS idx_company_shops_company
    ON company_shops(account_id, company_id, created_at ASC);

-- Rebuild company_shipments so both EU and US channels are supported
CREATE TABLE company_shipments_v43 (
    shipment_id      TEXT PRIMARY KEY,
    account_id       TEXT NOT NULL,
    company_id       TEXT NOT NULL,
    shop_id          TEXT NOT NULL DEFAULT '',
    event_date       TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'intent'
        CHECK(status IN ('intent', 'ordered', 'external', 'cancelled')),
    order_no         TEXT NOT NULL DEFAULT '',
    channel          TEXT NOT NULL DEFAULT ''
        CHECK(channel IN ('', '海运', '班列', '卡航', '空派', '美森', '以星', '普船', '海卡')),
    cargo_summary    TEXT NOT NULL DEFAULT '',
    target_warehouse TEXT NOT NULL DEFAULT '',
    quote_note       TEXT NOT NULL DEFAULT '',
    evidence_msg_ids TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(evidence_msg_ids)),
    source           TEXT NOT NULL DEFAULT 'manual' CHECK(source IN ('ai', 'manual')),
    dedupe_key       TEXT NOT NULL,
    field_locks_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(field_locks_json)),
    created_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(account_id, company_id, dedupe_key),
    FOREIGN KEY (account_id, company_id) REFERENCES companies(account_id, company_id) ON DELETE CASCADE
);

INSERT INTO company_shipments_v43 (
    shipment_id, account_id, company_id, shop_id, event_date, status, order_no,
    channel, cargo_summary, target_warehouse, quote_note, evidence_msg_ids,
    source, dedupe_key, field_locks_json, created_at, updated_at
)
SELECT
    shipment_id, account_id, company_id, shop_id, event_date, status, order_no,
    channel, cargo_summary, target_warehouse, quote_note, evidence_msg_ids,
    source, dedupe_key, field_locks_json, created_at, updated_at
FROM company_shipments;

DROP TABLE company_shipments;
ALTER TABLE company_shipments_v43 RENAME TO company_shipments;

CREATE UNIQUE INDEX IF NOT EXISTS uq_company_shipments_order_no
    ON company_shipments(account_id, company_id, order_no)
    WHERE order_no != '';

CREATE INDEX IF NOT EXISTS idx_company_shipments_company_date
    ON company_shipments(account_id, company_id, event_date DESC, created_at DESC);

-- Rebuild company_logs to include 'handover' action_type for team ownership transfers
CREATE TABLE company_logs_v43 (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id        TEXT NOT NULL,
    company_id        TEXT NOT NULL,
    contact_id        TEXT DEFAULT NULL,
    action_type       TEXT NOT NULL CHECK(action_type IN ('check_in', 'stage_change', 'note', 'merge', 'handover')),
    stage_before      TEXT NOT NULL DEFAULT '',
    stage_after       TEXT NOT NULL DEFAULT '',
    note              TEXT NOT NULL DEFAULT '',
    next_follow_up_at TEXT DEFAULT NULL,
    created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY (account_id, company_id) REFERENCES companies(account_id, company_id) ON DELETE CASCADE
);

INSERT INTO company_logs_v43 (id, account_id, company_id, contact_id, action_type, stage_before, stage_after, note, next_follow_up_at, created_at)
SELECT id, account_id, company_id, contact_id, action_type, stage_before, stage_after, note, next_follow_up_at, created_at
FROM company_logs;

DROP TABLE company_logs;
ALTER TABLE company_logs_v43 RENAME TO company_logs;

CREATE INDEX IF NOT EXISTS idx_company_logs_company
    ON company_logs(account_id, company_id, created_at DESC, id DESC);
