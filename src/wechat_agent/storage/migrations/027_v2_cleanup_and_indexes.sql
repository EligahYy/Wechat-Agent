-- 027_v2_cleanup_and_indexes.sql
-- 移除已废弃的 v1 同步触发器（避免每次消息/附件写入向 archive_changes 写放大），并补充跟进排期索引

DROP TRIGGER IF EXISTS agent_message_created;
DROP TRIGGER IF EXISTS agent_message_changed;
DROP TRIGGER IF EXISTS agent_message_deleted;
DROP TRIGGER IF EXISTS agent_attachment_created;

CREATE INDEX IF NOT EXISTS idx_merchant_cards_follow_up
    ON merchant_cards(account_id, next_follow_up_at);
