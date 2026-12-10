-- Schema 32: add analysis_version on merchant_cards.
-- Pre-existing cards from <= Schema 31 are marked 1 so auto-pipeline upgrades them once to v2;
-- newly created cards default to 2.
ALTER TABLE merchant_cards ADD COLUMN analysis_version INTEGER NOT NULL DEFAULT 2;
UPDATE merchant_cards SET analysis_version = 1;
