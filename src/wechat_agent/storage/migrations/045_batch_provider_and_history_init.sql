-- Schema 45: v2.1.17 Batch provider tracking, 0->1 full-history initialization watermarks,
-- and company-level suspected non-merchant role conflict flags.

ALTER TABLE company_shipments ADD COLUMN provider_name TEXT NOT NULL DEFAULT '';

ALTER TABLE companies ADD COLUMN history_initialized INTEGER NOT NULL DEFAULT 0;
ALTER TABLE companies ADD COLUMN history_min_msg_ts TEXT NOT NULL DEFAULT '';
ALTER TABLE companies ADD COLUMN suspected_role TEXT NOT NULL DEFAULT '';
ALTER TABLE companies ADD COLUMN suspected_role_reason TEXT NOT NULL DEFAULT '';
