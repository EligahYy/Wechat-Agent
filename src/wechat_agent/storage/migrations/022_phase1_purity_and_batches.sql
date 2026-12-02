-- Schema 22: Phase 1 data purity (per-contact excluded group chats).

CREATE TABLE contact_conversation_exclusions (
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT 'manual_exclude',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY(account_id, contact_id, conversation_id)
);
CREATE INDEX contact_conv_exclusions_contact ON contact_conversation_exclusions(account_id, contact_id);
