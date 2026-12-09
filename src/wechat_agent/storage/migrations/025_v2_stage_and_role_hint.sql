-- Schema 26: 支持 '无效' 阶段（彻底踢出必催队列）与 AI 辅助身份判断字段
CREATE TABLE merchant_cards_new (
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,

    stage TEXT NOT NULL DEFAULT '待破冰'
        CHECK(stage IN ('待破冰', '需求沟通', '询价中', '方案对接', '备货中', '暂缓', '无效')),
    stage_locked INTEGER NOT NULL DEFAULT 0 CHECK(stage_locked IN (0, 1)),

    goods_summary TEXT NOT NULL DEFAULT '',
    route_quote   TEXT NOT NULL DEFAULT '',
    blocker       TEXT NOT NULL DEFAULT '',
    summary       TEXT NOT NULL DEFAULT '',

    evidence_msg_ids TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(evidence_msg_ids)),

    suggested_role TEXT NOT NULL DEFAULT 'merchant'
        CHECK(suggested_role IN ('merchant', 'provider', 'platform', 'unknown')),
    role_reason    TEXT NOT NULL DEFAULT '',

    manual_note      TEXT NOT NULL DEFAULT '',
    tracking_numbers TEXT NOT NULL DEFAULT '',

    last_analyzed_msg_id TEXT,
    last_analyzed_at     TEXT,
    updated_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),

    PRIMARY KEY (account_id, contact_id),
    FOREIGN KEY (account_id, contact_id) REFERENCES contacts(account_id, contact_id) ON DELETE CASCADE
);

INSERT INTO merchant_cards_new (
    account_id, contact_id, stage, stage_locked,
    goods_summary, route_quote, blocker, summary,
    evidence_msg_ids, manual_note, tracking_numbers,
    last_analyzed_msg_id, last_analyzed_at, updated_at
)
SELECT
    account_id, contact_id, stage, stage_locked,
    goods_summary, route_quote, blocker, summary,
    evidence_msg_ids, manual_note, tracking_numbers,
    last_analyzed_msg_id, last_analyzed_at, updated_at
FROM merchant_cards;

DROP TABLE merchant_cards;
ALTER TABLE merchant_cards_new RENAME TO merchant_cards;

CREATE INDEX IF NOT EXISTS idx_merchant_cards_stage
    ON merchant_cards(account_id, stage, updated_at DESC);
