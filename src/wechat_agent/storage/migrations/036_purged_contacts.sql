-- Schema 37: Permanent contact purge tombstone ('确认永久移除')
CREATE TABLE IF NOT EXISTS purged_contacts (
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    purged_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (account_id, contact_id)
);

CREATE INDEX IF NOT EXISTS idx_purged_contacts_account
    ON purged_contacts(account_id);
