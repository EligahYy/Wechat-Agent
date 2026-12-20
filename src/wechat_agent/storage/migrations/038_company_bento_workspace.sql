-- Schema 39: Company-centric Bento Workspace with independent cmp_<12hex> company_id,
-- single primary_contact_id (no internal company role titles), flat company_shops,
-- company_shipments, company_todos, company_logs, conversation_watermarks, and lossless backfill.

CREATE TABLE IF NOT EXISTS companies (
    account_id           TEXT NOT NULL,
    company_id           TEXT NOT NULL,
    company_name         TEXT NOT NULL,
    name_confirmed       INTEGER NOT NULL DEFAULT 0 CHECK(name_confirmed IN (0, 1)),
    ai_suggested_name    TEXT NOT NULL DEFAULT '',
    name_evidence_msg_id TEXT DEFAULT NULL,
    primary_contact_id   TEXT DEFAULT NULL,
    stage                TEXT NOT NULL DEFAULT '新建联'
        CHECK(stage IN ('新建联', '需求沟通', '报价促单', '已下单', '暂缓')),
    stage_locked         INTEGER NOT NULL DEFAULT 0 CHECK(stage_locked IN (0, 1)),
    rolling_memory       TEXT NOT NULL DEFAULT '',
    manual_note          TEXT NOT NULL DEFAULT '',
    last_message_at      TEXT DEFAULT NULL,
    last_analyzed_at     TEXT DEFAULT NULL,
    created_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (account_id, company_id),
    FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_companies_stage_updated
    ON companies(account_id, stage, updated_at DESC);

CREATE TABLE IF NOT EXISTS company_contacts (
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    company_id TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (account_id, contact_id),
    FOREIGN KEY (account_id, company_id) REFERENCES companies(account_id, company_id) ON DELETE CASCADE,
    FOREIGN KEY (account_id, contact_id) REFERENCES contacts(account_id, contact_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_company_contacts_company
    ON company_contacts(account_id, company_id, created_at ASC);

CREATE TABLE IF NOT EXISTS company_shops (
    account_id         TEXT NOT NULL,
    shop_id            TEXT NOT NULL,
    company_id         TEXT NOT NULL,
    shop_name          TEXT NOT NULL DEFAULT '',
    merchant_entity_id TEXT NOT NULL DEFAULT '',
    route_note         TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (account_id, shop_id),
    FOREIGN KEY (account_id, company_id) REFERENCES companies(account_id, company_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_company_shops_company
    ON company_shops(account_id, company_id, created_at ASC);

CREATE TABLE IF NOT EXISTS company_shipments (
    shipment_id      TEXT PRIMARY KEY,
    account_id       TEXT NOT NULL,
    company_id       TEXT NOT NULL,
    shop_id          TEXT NOT NULL DEFAULT '',
    event_date       TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'intent'
        CHECK(status IN ('intent', 'ordered', 'external', 'cancelled')),
    order_no         TEXT NOT NULL DEFAULT '',
    channel          TEXT NOT NULL DEFAULT ''
        CHECK(channel IN ('', '海运', '班列', '卡航', '空派')),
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

CREATE UNIQUE INDEX IF NOT EXISTS uq_company_shipments_order_no
    ON company_shipments(account_id, company_id, order_no)
    WHERE order_no != '';

CREATE INDEX IF NOT EXISTS idx_company_shipments_company_date
    ON company_shipments(account_id, company_id, event_date DESC, created_at DESC);

CREATE TABLE IF NOT EXISTS company_todos (
    todo_id         TEXT PRIMARY KEY,
    account_id      TEXT NOT NULL,
    company_id      TEXT NOT NULL,
    contact_id      TEXT DEFAULT NULL,
    kind            TEXT NOT NULL DEFAULT 'manual'
        CHECK(kind IN ('icebreak', 'reply_inquiry', 'chase_provider', 'follow_quote', 'verify_intent', 'campaign', 'manual')),
    title           TEXT NOT NULL,
    reason          TEXT NOT NULL DEFAULT '',
    due_date        TEXT DEFAULT NULL,
    status          TEXT NOT NULL DEFAULT 'open'
        CHECK(status IN ('open', 'done', 'dismissed')),
    source          TEXT NOT NULL DEFAULT 'manual' CHECK(source IN ('ai', 'manual')),
    evidence_msg_id TEXT DEFAULT NULL,
    completion_note TEXT NOT NULL DEFAULT '',
    dedupe_key      TEXT DEFAULT NULL,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    completed_at    TEXT DEFAULT NULL,
    FOREIGN KEY (account_id, company_id) REFERENCES companies(account_id, company_id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_company_todos_dedupe
    ON company_todos(account_id, company_id, dedupe_key)
    WHERE dedupe_key IS NOT NULL AND status = 'open';

CREATE INDEX IF NOT EXISTS idx_company_todos_status_due
    ON company_todos(account_id, status, due_date ASC);

CREATE INDEX IF NOT EXISTS idx_company_todos_company
    ON company_todos(account_id, company_id, status, due_date ASC);

CREATE TABLE IF NOT EXISTS company_logs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id        TEXT NOT NULL,
    company_id        TEXT NOT NULL,
    contact_id        TEXT DEFAULT NULL,
    action_type       TEXT NOT NULL CHECK(action_type IN ('check_in', 'stage_change', 'note', 'merge')),
    stage_before      TEXT NOT NULL DEFAULT '',
    stage_after       TEXT NOT NULL DEFAULT '',
    note              TEXT NOT NULL DEFAULT '',
    next_follow_up_at TEXT DEFAULT NULL,
    created_at        TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY (account_id, company_id) REFERENCES companies(account_id, company_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_company_logs_company
    ON company_logs(account_id, company_id, created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS conversation_watermarks (
    account_id          TEXT NOT NULL,
    conversation_id     TEXT NOT NULL,
    scene_type          TEXT NOT NULL DEFAULT 'unknown'
        CHECK(scene_type IN ('unknown', 'merchant_chat', 'dedicated_group', 'multi_merchant_group', 'provider_group', 'internal_group', 'noise')),
    scene_locked        INTEGER NOT NULL DEFAULT 0 CHECK(scene_locked IN (0, 1)),
    excluded            INTEGER NOT NULL DEFAULT 0 CHECK(excluded IN (0, 1)),
    last_scanned_msg_id TEXT DEFAULT NULL,
    last_scanned_at     TEXT DEFAULT NULL,
    topic_hint          TEXT NOT NULL DEFAULT '',
    updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (account_id, conversation_id),
    FOREIGN KEY (account_id, conversation_id) REFERENCES conversations(account_id, conversation_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS company_merge_suggestions (
    account_id             TEXT NOT NULL,
    company_id             TEXT NOT NULL,
    candidate_contact_id   TEXT NOT NULL,
    shared_conversation_id TEXT NOT NULL DEFAULT '',
    status                 TEXT NOT NULL DEFAULT 'pending'
        CHECK(status IN ('pending', 'accepted', 'dismissed')),
    created_at             TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (account_id, company_id, candidate_contact_id),
    FOREIGN KEY (account_id, company_id) REFERENCES companies(account_id, company_id) ON DELETE CASCADE
);

-- Lossless Backfill from Schema 38 contact-centric tables into independent cmp_<12hex> companies
CREATE TEMP TABLE _s39_cluster_map (
    account_id         TEXT NOT NULL,
    primary_contact_id TEXT NOT NULL,
    company_id         TEXT NOT NULL,
    PRIMARY KEY (account_id, primary_contact_id)
);

INSERT OR IGNORE INTO _s39_cluster_map (account_id, primary_contact_id, company_id)
SELECT
    c.account_id,
    c.contact_id,
    'cmp_' || lower(hex(randomblob(6)))
FROM contacts c
LEFT JOIN merchant_cards mc
  ON mc.account_id = c.account_id AND mc.contact_id = c.contact_id
LEFT JOIN merchant_company_links cl_mem
  ON cl_mem.account_id = c.account_id AND cl_mem.member_contact_id = c.contact_id
WHERE c.is_self = 0
  AND c.identity_state = 'active'
  AND (cl_mem.primary_contact_id IS NULL OR NOT EXISTS (SELECT 1 FROM contacts cp WHERE cp.account_id = c.account_id AND cp.contact_id = cl_mem.primary_contact_id AND cp.is_self = 0 AND cp.identity_state = 'active'))
  AND (
      c.role = 'merchant'
      OR mc.contact_id IS NOT NULL
      OR EXISTS (
          SELECT 1 FROM merchant_company_links cl_p
          WHERE cl_p.account_id = c.account_id AND cl_p.primary_contact_id = c.contact_id
      )
  );

INSERT OR IGNORE INTO companies (
    account_id,
    company_id,
    company_name,
    name_confirmed,
    primary_contact_id,
    stage,
    stage_locked,
    rolling_memory,
    manual_note,
    last_analyzed_at,
    created_at,
    updated_at
)
SELECT
    m.account_id,
    m.company_id,
    COALESCE(
        NULLIF(trim(c.custom_remark), ''),
        NULLIF(trim(c.remark), ''),
        NULLIF(trim(c.nickname), ''),
        c.contact_id
    ),
    CASE WHEN trim(COALESCE(c.custom_remark, '')) != '' THEN 1 ELSE 0 END,
    m.primary_contact_id,
    COALESCE(mc.stage, '新建联'),
    COALESCE(mc.stage_locked, 0),
    substr(
        trim(
            CASE WHEN trim(COALESCE(mc.goods_summary, '')) != '' THEN '货盘: ' || trim(mc.goods_summary) || ' ' ELSE '' END ||
            CASE WHEN trim(COALESCE(mc.route_quote, '')) != '' THEN '航线报价: ' || trim(mc.route_quote) || ' ' ELSE '' END ||
            CASE WHEN trim(COALESCE(mc.summary, '')) != '' THEN trim(mc.summary) ELSE '' END
        ),
        1,
        400
    ),
    CASE
        WHEN trim(COALESCE(mc.manual_note, '')) != '' AND trim(COALESCE(c.contact_note, '')) != '' AND trim(mc.manual_note) != trim(c.contact_note)
            THEN trim(mc.manual_note) || char(10) || trim(c.contact_note)
        WHEN trim(COALESCE(mc.manual_note, '')) != ''
            THEN trim(mc.manual_note)
        ELSE trim(COALESCE(c.contact_note, ''))
    END,
    mc.last_analyzed_at,
    COALESCE(mc.updated_at, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    COALESCE(mc.updated_at, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
FROM _s39_cluster_map m
JOIN contacts c
  ON c.account_id = m.account_id AND c.contact_id = m.primary_contact_id
LEFT JOIN merchant_cards mc
  ON mc.account_id = m.account_id AND mc.contact_id = m.primary_contact_id;

INSERT OR IGNORE INTO company_contacts (account_id, contact_id, company_id)
SELECT account_id, primary_contact_id, company_id
FROM _s39_cluster_map;

INSERT OR IGNORE INTO company_contacts (account_id, contact_id, company_id, created_at)
SELECT
    cl.account_id,
    cl.member_contact_id,
    m.company_id,
    cl.created_at
FROM merchant_company_links cl
JOIN _s39_cluster_map m
  ON m.account_id = cl.account_id AND m.primary_contact_id = cl.primary_contact_id
JOIN contacts c
  ON c.account_id = cl.account_id AND c.contact_id = cl.member_contact_id AND c.is_self = 0;

INSERT OR IGNORE INTO company_shipments (
    shipment_id,
    account_id,
    company_id,
    shop_id,
    event_date,
    status,
    order_no,
    channel,
    cargo_summary,
    quote_note,
    evidence_msg_ids,
    source,
    dedupe_key,
    created_at,
    updated_at
)
SELECT
    d.entry_id,
    d.account_id,
    cc.company_id,
    '',
    d.event_date,
    CASE d.order_status
        WHEN 'ordered' THEN 'ordered'
        WHEN 'converted' THEN 'ordered'
        WHEN 'unverified_intent' THEN 'intent'
        WHEN 'external' THEN 'external'
        WHEN 'cancelled' THEN 'cancelled'
        ELSE 'intent'
    END,
    COALESCE(d.order_no, ''),
    COALESCE(d.channel, ''),
    COALESCE(d.summary, ''),
    COALESCE(d.resolution_note, ''),
    COALESCE(d.evidence_msg_ids, '[]'),
    COALESCE(d.source, 'ai'),
    d.dedupe_key || ':' || d.contact_id,
    d.created_at,
    d.created_at
FROM merchant_demand_entries d
JOIN company_contacts cc
  ON cc.account_id = d.account_id AND cc.contact_id = d.contact_id;

INSERT OR IGNORE INTO company_todos (
    todo_id,
    account_id,
    company_id,
    contact_id,
    kind,
    title,
    reason,
    due_date,
    status,
    source,
    evidence_msg_id,
    completion_note,
    dedupe_key,
    created_at,
    updated_at,
    completed_at
)
SELECT
    t.todo_id,
    t.account_id,
    cc.company_id,
    t.contact_id,
    CASE
        WHEN COALESCE(t.dedupe_key, '') LIKE 'icebreak:%' THEN 'icebreak'
        WHEN COALESCE(t.dedupe_key, '') LIKE 'wave:%' THEN 'campaign'
        WHEN COALESCE(t.dedupe_key, '') LIKE 'provider_timeout:%' THEN 'chase_provider'
        WHEN COALESCE(t.dedupe_key, '') LIKE 'verify_intent%' THEN 'verify_intent'
        WHEN t.source = 'ai' THEN 'follow_quote'
        ELSE 'manual'
    END,
    t.title,
    '',
    t.due_date,
    CASE
        WHEN t.status IN ('open', 'suggested') THEN 'open'
        WHEN t.status = 'done' THEN 'done'
        ELSE 'dismissed'
    END,
    t.source,
    t.evidence_msg_id,
    COALESCE(t.completion_note, ''),
    CASE WHEN t.dedupe_key IS NOT NULL THEN t.dedupe_key || ':' || t.contact_id ELSE NULL END,
    t.created_at,
    t.updated_at,
    t.completed_at
FROM merchant_todos t
JOIN company_contacts cc
  ON cc.account_id = t.account_id AND cc.contact_id = t.contact_id;

INSERT INTO company_logs (
    account_id,
    company_id,
    contact_id,
    action_type,
    stage_before,
    stage_after,
    note,
    next_follow_up_at,
    created_at
)
SELECT
    l.account_id,
    cc.company_id,
    l.contact_id,
    l.action_type,
    l.stage_before,
    l.stage_after,
    l.note,
    l.next_follow_up_at,
    l.created_at
FROM follow_up_logs l
JOIN company_contacts cc
  ON cc.account_id = l.account_id AND cc.contact_id = l.contact_id;

DROP TABLE _s39_cluster_map;
