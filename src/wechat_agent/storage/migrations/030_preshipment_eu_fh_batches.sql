-- Schema 31: Pre-shipment EU-FH batch anchor, 3-channel normalization, and Plan-A closure status.
-- Rebuilds merchant_demand_entries to replace Schema 30's rigid 7-category CHECK constraint
-- while preserving all existing rows and foreign keys.

CREATE TABLE merchant_demand_entries_v31 (
    entry_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    event_date TEXT NOT NULL,
    category TEXT NOT NULL,
    summary TEXT NOT NULL,
    evidence_msg_ids TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(evidence_msg_ids)),
    source TEXT NOT NULL DEFAULT 'ai' CHECK(source IN ('ai', 'manual')),
    dedupe_key TEXT NOT NULL,
    order_no TEXT NOT NULL DEFAULT '',
    channel TEXT NOT NULL DEFAULT '' CHECK(channel IN ('', '海运', '班列', '卡航')),
    order_status TEXT NOT NULL DEFAULT 'ordered'
        CHECK(order_status IN ('ordered', 'unverified_intent', 'converted', 'external', 'cancelled')),
    resolution_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE(account_id, contact_id, dedupe_key),
    FOREIGN KEY (account_id, contact_id) REFERENCES contacts(account_id, contact_id) ON DELETE CASCADE
);

INSERT INTO merchant_demand_entries_v31 (
    entry_id, account_id, contact_id, event_date, category, summary,
    evidence_msg_ids, source, dedupe_key, order_no, channel, order_status, resolution_note, created_at
)
SELECT
    entry_id, account_id, contact_id, event_date, category, summary,
    evidence_msg_ids, source, dedupe_key, '', '',
    CASE WHEN category = '发货单号' THEN 'ordered' ELSE 'unverified_intent' END,
    '', created_at
FROM merchant_demand_entries;

DROP TABLE merchant_demand_entries;
ALTER TABLE merchant_demand_entries_v31 RENAME TO merchant_demand_entries;

CREATE INDEX IF NOT EXISTS idx_demand_entries_contact_date
    ON merchant_demand_entries(account_id, contact_id, event_date DESC, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS uq_demand_order_no
    ON merchant_demand_entries(account_id, contact_id, order_no)
    WHERE order_no != '';

CREATE INDEX IF NOT EXISTS idx_demand_entries_status
    ON merchant_demand_entries(account_id, contact_id, order_status, event_date DESC);

UPDATE schema_version SET version = 31 WHERE singleton = 1;
