-- v2 极简商家促单卡片表：1 个商家 = 1 行记录，替代多版本快照与部分发布
CREATE TABLE IF NOT EXISTS merchant_cards (
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,

    -- 转化漏斗阶段与人工锁（人工改过阶段后 stage_locked=1，AI 刷新不再覆盖）
    stage TEXT NOT NULL DEFAULT '待破冰'
        CHECK(stage IN ('待破冰', '需求沟通', '询价中', '方案对接', '备货中', '暂缓')),
    stage_locked INTEGER NOT NULL DEFAULT 0 CHECK(stage_locked IN (0, 1)),

    -- 4 个核心促单字段（允许为空，缺失不阻塞发布）
    goods_summary TEXT NOT NULL DEFAULT '',
    route_quote   TEXT NOT NULL DEFAULT '',
    blocker       TEXT NOT NULL DEFAULT '',
    summary       TEXT NOT NULL DEFAULT '',

    -- 轻量化证据引用：仅存 1~3 条关键 message_id 的 JSON 数组，点击可直接跳原文
    evidence_msg_ids TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(evidence_msg_ids)),

    -- 人工维护区（AI 永不覆盖）
    manual_note      TEXT NOT NULL DEFAULT '',
    tracking_numbers TEXT NOT NULL DEFAULT '',

    -- 增量刷新水位
    last_analyzed_msg_id TEXT,
    last_analyzed_at     TEXT,
    updated_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),

    PRIMARY KEY (account_id, contact_id),
    FOREIGN KEY (account_id, contact_id) REFERENCES contacts(account_id, contact_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_merchant_cards_stage
    ON merchant_cards(account_id, stage, updated_at DESC);
