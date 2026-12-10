-- Schema 33: Revert group strangers erroneously admitted into '待破冰' via 0-message metadata_candidate private rooms.
-- Uses indexed temp-table materialization (~20ms on 2,000+ contacts & 100k+ messages) instead of correlated OR subqueries.

CREATE TEMP TABLE IF NOT EXISTS _s33_valid_private_convs (
    account_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    PRIMARY KEY (account_id, conversation_id)
);
DELETE FROM _s33_valid_private_convs;

INSERT OR IGNORE INTO _s33_valid_private_convs(account_id, conversation_id)
SELECT pv.account_id, pv.conversation_id
FROM conversations pv
WHERE pv.kind = 'private'
  AND EXISTS (
      SELECT 1 FROM messages m
      WHERE m.account_id = pv.account_id
        AND m.conversation_id = pv.conversation_id
        AND m.kind != 'revoke'
        AND (m.kind != 'system' OR COALESCE(pv.provenance, '') != 'metadata_candidate')
  );

CREATE TEMP TABLE IF NOT EXISTS _s33_valid_private_cids (
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    PRIMARY KEY (account_id, contact_id)
);
DELETE FROM _s33_valid_private_cids;

INSERT OR IGNORE INTO _s33_valid_private_cids(account_id, contact_id)
SELECT account_id, conversation_id FROM _s33_valid_private_convs;

INSERT OR IGNORE INTO _s33_valid_private_cids(account_id, contact_id)
SELECT s.account_id, s.contact_id
FROM _s33_valid_private_convs v
JOIN members s
  ON s.account_id = v.account_id AND s.conversation_id = v.conversation_id;

CREATE TEMP TABLE IF NOT EXISTS _s33_polluted_cids (
    account_id TEXT NOT NULL,
    contact_id TEXT NOT NULL,
    PRIMARY KEY (account_id, contact_id)
);
DELETE FROM _s33_polluted_cids;

INSERT OR IGNORE INTO _s33_polluted_cids(account_id, contact_id)
SELECT c.account_id, c.contact_id
FROM contacts c
WHERE c.role = 'merchant'
  AND c.role_source = 'rule'
  AND c.role_reason = '私聊新好友待破冰'
  AND c.role_locked = 0
  AND NOT EXISTS (
      SELECT 1 FROM _s33_valid_private_cids vp
      WHERE vp.account_id = c.account_id AND vp.contact_id = c.contact_id
  );

DELETE FROM merchant_todos
WHERE status = 'suggested'
  AND dedupe_key = 'icebreak:' || contact_id
  AND EXISTS (
      SELECT 1 FROM _s33_polluted_cids p
      WHERE p.account_id = merchant_todos.account_id
        AND p.contact_id = merchant_todos.contact_id
  );

DELETE FROM merchant_cards
WHERE summary = '新添加私聊好友，待破冰了解欧区头程需求'
  AND trim(COALESCE(manual_note, '')) = ''
  AND EXISTS (
      SELECT 1 FROM _s33_polluted_cids p
      WHERE p.account_id = merchant_cards.account_id
        AND p.contact_id = merchant_cards.contact_id
  )
  AND NOT EXISTS (
      SELECT 1 FROM merchant_todos td
      WHERE td.account_id = merchant_cards.account_id
        AND td.contact_id = merchant_cards.contact_id
        AND td.source = 'manual'
  );

UPDATE contacts
SET role = 'unknown',
    role_source = 'unknown',
    role_reason = '',
    role_classified_at = NULL,
    role_version = role_version + 1
WHERE EXISTS (
      SELECT 1 FROM _s33_polluted_cids p
      WHERE p.account_id = contacts.account_id
        AND p.contact_id = contacts.contact_id
  )
  AND NOT EXISTS (
      SELECT 1 FROM merchant_cards mc
      WHERE mc.account_id = contacts.account_id
        AND mc.contact_id = contacts.contact_id
  );

DROP TABLE _s33_polluted_cids;
DROP TABLE _s33_valid_private_cids;
DROP TABLE _s33_valid_private_convs;
