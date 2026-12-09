-- 026_follow_up_management.sql
-- 为 v2 商家卡片增加下次跟进时间、下一步动作、最近跟进时间，并新增跟进记录流水表

ALTER TABLE merchant_cards ADD COLUMN next_follow_up_at TEXT DEFAULT NULL;
ALTER TABLE merchant_cards ADD COLUMN next_action TEXT NOT NULL DEFAULT '';
ALTER TABLE merchant_cards ADD COLUMN last_followed_at TEXT DEFAULT NULL;

CREATE TABLE IF NOT EXISTS follow_up_logs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id        TEXT NOT NULL,
    contact_id        TEXT NOT NULL,
    action_type       TEXT NOT NULL CHECK(action_type IN ('check_in', 'stage_change', 'note')),
    stage_before      TEXT NOT NULL DEFAULT '',
    stage_after       TEXT NOT NULL DEFAULT '',
    note              TEXT NOT NULL DEFAULT '',
    next_follow_up_at TEXT DEFAULT NULL,
    created_at        TEXT NOT NULL,
    FOREIGN KEY(account_id, contact_id) REFERENCES contacts(account_id, contact_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_follow_up_logs_merchant
    ON follow_up_logs(account_id, contact_id, created_at DESC, id DESC);
