-- Schema 38: Converge 7 legacy stages into 5 canonical stages ('新建联', '需求沟通', '报价促单', '已下单', '暂缓')
-- and introduce campaign_waves table for bi-weekly price-card / poster batch activation.

CREATE TABLE merchant_cards_v38 (
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,

    stage TEXT NOT NULL DEFAULT '新建联'
        CHECK(stage IN ('新建联', '需求沟通', '报价促单', '已下单', '暂缓')),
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

    next_follow_up_at TEXT DEFAULT NULL,
    next_action       TEXT NOT NULL DEFAULT '',
    last_followed_at  TEXT DEFAULT NULL,
    analysis_version  INTEGER NOT NULL DEFAULT 2,

    PRIMARY KEY (account_id, contact_id),
    FOREIGN KEY (account_id, contact_id) REFERENCES contacts(account_id, contact_id) ON DELETE CASCADE
);

INSERT INTO merchant_cards_v38 (
    account_id, contact_id, stage, stage_locked,
    goods_summary, route_quote, blocker, summary,
    evidence_msg_ids, suggested_role, role_reason,
    manual_note, tracking_numbers,
    last_analyzed_msg_id, last_analyzed_at, updated_at,
    next_follow_up_at, next_action, last_followed_at, analysis_version
)
SELECT
    account_id,
    contact_id,
    CASE stage
        WHEN '待破冰' THEN '新建联'
        WHEN '需求沟通' THEN '需求沟通'
        WHEN '询价中' THEN '报价促单'
        WHEN '方案对接' THEN '报价促单'
        WHEN '备货中' THEN '已下单'
        WHEN '暂缓' THEN '暂缓'
        WHEN '无效' THEN '暂缓'
        ELSE '新建联'
    END,
    CASE WHEN stage = '无效' THEN 1 ELSE stage_locked END,
    goods_summary, route_quote, blocker, summary,
    evidence_msg_ids, suggested_role, role_reason,
    manual_note, tracking_numbers,
    last_analyzed_msg_id, last_analyzed_at, updated_at,
    next_follow_up_at, next_action, last_followed_at, analysis_version
FROM merchant_cards;

DROP TABLE merchant_cards;
ALTER TABLE merchant_cards_v38 RENAME TO merchant_cards;

CREATE INDEX IF NOT EXISTS idx_merchant_cards_stage
    ON merchant_cards(account_id, stage, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_merchant_cards_follow_up
    ON merchant_cards(account_id, next_follow_up_at);

UPDATE follow_up_logs
SET stage_before = CASE stage_before
        WHEN '待破冰' THEN '新建联'
        WHEN '询价中' THEN '报价促单'
        WHEN '方案对接' THEN '报价促单'
        WHEN '备货中' THEN '已下单'
        WHEN '无效' THEN '暂缓'
        ELSE stage_before
    END,
    stage_after = CASE stage_after
        WHEN '待破冰' THEN '新建联'
        WHEN '询价中' THEN '报价促单'
        WHEN '方案对接' THEN '报价促单'
        WHEN '备货中' THEN '已下单'
        WHEN '无效' THEN '暂缓'
        ELSE stage_after
    END
WHERE stage_before IN ('待破冰', '询价中', '方案对接', '备货中', '无效')
   OR stage_after IN ('待破冰', '询价中', '方案对接', '备货中', '无效');

CREATE TABLE IF NOT EXISTS campaign_waves (
    wave_id         TEXT PRIMARY KEY,
    account_id      TEXT NOT NULL,
    title           TEXT NOT NULL,
    stages_json     TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(stages_json)),
    min_silent_days INTEGER NOT NULL DEFAULT 10,
    target_count    INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    FOREIGN KEY (account_id) REFERENCES accounts(account_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_campaign_waves_account_created
    ON campaign_waves(account_id, created_at DESC);
