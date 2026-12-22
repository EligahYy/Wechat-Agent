-- Schema 44: Cloud v2.1 self-service collector bind tokens and per-message collector provenance
-- enabling 1-click self-onboarding by WeChat nickname and surgical wrong-WeChat physical purge.

CREATE TABLE IF NOT EXISTS cloud_user_bind_tokens (
    user_id     TEXT PRIMARY KEY REFERENCES cloud_users(user_id) ON DELETE CASCADE,
    token_hash  TEXT NOT NULL UNIQUE,
    raw_token   TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

ALTER TABLE messages ADD COLUMN ingested_by_wxid TEXT NOT NULL DEFAULT '';

UPDATE messages
SET ingested_by_wxid = COALESCE(json_extract(raw_json, '$.collector_wxid'), '')
WHERE ingested_by_wxid = ''
  AND json_valid(raw_json) = 1
  AND json_extract(raw_json, '$.collector_wxid') IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_messages_ingested_by_wxid
    ON messages(account_id, ingested_by_wxid)
    WHERE ingested_by_wxid != '';
