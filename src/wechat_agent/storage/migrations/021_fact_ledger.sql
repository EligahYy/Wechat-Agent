-- Schema 21: Incremental watermarks, window-level execution ledger, atomic fact ledger, and field-level conflicts.

CREATE TABLE analysis_watermarks (
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    last_sent_at TEXT NOT NULL,
    last_message_id TEXT NOT NULL,
    last_revision INTEGER NOT NULL CHECK(last_revision > 0),
    strategy_version TEXT NOT NULL,
    config_version TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY(account_id, contact_id, conversation_id)
);

CREATE TABLE analysis_windows (
    account_id TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    window_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK(ordinal >= 0),
    state TEXT NOT NULL CHECK(state IN ('pending','running','succeeded','failed')),
    primary_refs_json TEXT NOT NULL CHECK(json_valid(primary_refs_json)),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
    facts_extracted INTEGER NOT NULL DEFAULT 0 CHECK(facts_extracted >= 0),
    dropped_items INTEGER NOT NULL DEFAULT 0 CHECK(dropped_items >= 0),
    error_code TEXT,
    error_detail TEXT,
    elapsed_ms INTEGER NOT NULL DEFAULT 0 CHECK(elapsed_ms >= 0),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY(account_id, operation_id, window_id),
    FOREIGN KEY(account_id, operation_id) REFERENCES operations(account_id, id),
    FOREIGN KEY(account_id, snapshot_id) REFERENCES snapshots(account_id, snapshot_id)
);
CREATE INDEX analysis_windows_contact_state ON analysis_windows(account_id, contact_id, state);

CREATE TABLE customer_fact_ledger (
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    fact_key TEXT NOT NULL,
    field_path TEXT NOT NULL,
    value TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('known','uncertain')),
    sources_json TEXT NOT NULL CHECK(json_valid(sources_json)),
    event_time TEXT,
    batch_hint TEXT,
    window_id TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','superseded','conflict_pending','resolved')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY(account_id, contact_id, fact_key)
);
CREATE INDEX customer_fact_ledger_field ON customer_fact_ledger(account_id, contact_id, field_path, status);

CREATE TABLE fact_conflicts (
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    field_path TEXT NOT NULL,
    candidates_json TEXT NOT NULL CHECK(json_valid(candidates_json)),
    status TEXT NOT NULL DEFAULT 'open' CHECK(status IN ('open','resolved')),
    resolved_value TEXT,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY(account_id, contact_id, field_path)
);
