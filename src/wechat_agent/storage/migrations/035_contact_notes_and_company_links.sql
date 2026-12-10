-- Schema 36: Sync-proof contact custom remark & contact note + same-company merchant linking.

ALTER TABLE contacts ADD COLUMN custom_remark TEXT NOT NULL DEFAULT '';
ALTER TABLE contacts ADD COLUMN contact_note TEXT NOT NULL DEFAULT '';

UPDATE contacts
SET contact_note = COALESCE(
    (
        SELECT mc.manual_note
        FROM merchant_cards mc
        WHERE mc.account_id = contacts.account_id
          AND mc.contact_id = contacts.contact_id
    ),
    ''
)
WHERE contact_note = '';

CREATE TABLE IF NOT EXISTS merchant_company_links (
    account_id          TEXT NOT NULL,
    member_contact_id   TEXT NOT NULL,
    primary_contact_id  TEXT NOT NULL,
    role_label          TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (account_id, member_contact_id),
    CHECK (member_contact_id != primary_contact_id),
    FOREIGN KEY (account_id, member_contact_id) REFERENCES contacts(account_id, contact_id) ON DELETE CASCADE,
    FOREIGN KEY (account_id, primary_contact_id) REFERENCES contacts(account_id, contact_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_company_links_primary
    ON merchant_company_links(account_id, primary_contact_id);
