ALTER TABLE contacts ADD COLUMN role_locked INTEGER NOT NULL DEFAULT 0;
ALTER TABLE contacts ADD COLUMN role_source TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE contacts ADD COLUMN role_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE contacts ADD COLUMN role_classified_at TEXT;

UPDATE contacts
SET role_locked = 1,
    role_source = 'manual'
WHERE is_self = 0 AND role != 'unknown';

CREATE INDEX IF NOT EXISTS idx_contacts_unclassified
ON contacts(account_id, role_locked, role)
WHERE is_self = 0 AND identity_state = 'active';
