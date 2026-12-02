-- Sequence is archive arrival order, independent of the business timestamp.
CREATE TABLE archive_changes (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, conversation_id TEXT NOT NULL,
 message_id TEXT NOT NULL, revision INTEGER NOT NULL, kind TEXT NOT NULL
);
CREATE INDEX archive_changes_scope ON archive_changes(account_id,conversation_id,seq);
INSERT INTO archive_changes(account_id,conversation_id,message_id,revision,kind)
 SELECT account_id,conversation_id,message_id,revision,'indexed' FROM messages;
CREATE TRIGGER agent_message_created AFTER INSERT ON messages BEGIN
 INSERT INTO archive_changes(account_id,conversation_id,message_id,revision,kind)
 VALUES(NEW.account_id,NEW.conversation_id,NEW.message_id,NEW.revision,'created');
END;
CREATE TRIGGER agent_message_changed AFTER UPDATE OF revision ON messages WHEN NEW.revision<>OLD.revision BEGIN
 INSERT INTO archive_changes(account_id,conversation_id,message_id,revision,kind)
 VALUES(NEW.account_id,NEW.conversation_id,NEW.message_id,NEW.revision,'revised');
END;
CREATE TRIGGER agent_message_deleted AFTER DELETE ON messages BEGIN
 INSERT INTO archive_changes(account_id,conversation_id,message_id,revision,kind)
 VALUES(OLD.account_id,OLD.conversation_id,OLD.message_id,OLD.revision,'removed');
END;
CREATE TRIGGER agent_attachment_created AFTER INSERT ON attachments BEGIN
 INSERT INTO archive_changes(account_id,conversation_id,message_id,revision,kind)
 SELECT account_id,conversation_id,message_id,revision,'attachment' FROM messages
 WHERE account_id=NEW.account_id AND message_id=NEW.message_id;
END;
CREATE TABLE agent_receipts (
 account_id TEXT NOT NULL, contact_id TEXT NOT NULL, input_key TEXT NOT NULL,
 message_id TEXT NOT NULL, revision INTEGER NOT NULL, disposition TEXT NOT NULL
 CHECK(disposition IN ('extracted','no_fact','irrelevant')),
 facts_json TEXT NOT NULL CHECK(json_valid(facts_json)), operation_id TEXT NOT NULL,
 PRIMARY KEY(account_id,contact_id,input_key)
);
CREATE TABLE agent_work (
 account_id TEXT NOT NULL, contact_id TEXT NOT NULL, work_key TEXT NOT NULL,
 manifest TEXT NOT NULL CHECK(json_valid(manifest)), operation_id TEXT NOT NULL,
 generation INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('running','failed','complete','partial')),
 reason TEXT, PRIMARY KEY(account_id,contact_id,work_key)
);
CREATE TABLE agent_outcomes (
 account_id TEXT NOT NULL, contact_id TEXT NOT NULL, snapshot_id TEXT NOT NULL,
 operation_id TEXT NOT NULL, outcome TEXT NOT NULL, PRIMARY KEY(account_id,contact_id),
 FOREIGN KEY(account_id,snapshot_id) REFERENCES snapshots(account_id,snapshot_id)
);
CREATE TABLE agent_runs (
 account_id TEXT NOT NULL, contact_id TEXT NOT NULL, operation_id TEXT NOT NULL,
 snapshot_id TEXT NOT NULL, material_keys TEXT NOT NULL CHECK(json_valid(material_keys)),
 PRIMARY KEY(account_id,operation_id,contact_id),
 FOREIGN KEY(account_id,operation_id) REFERENCES operations(account_id,id)
);
CREATE TABLE agent_attempts (
 account_id TEXT NOT NULL, contact_id TEXT NOT NULL, operation_id TEXT NOT NULL,
 work_key TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
 PRIMARY KEY(account_id,contact_id,operation_id,work_key)
);
CREATE INDEX agent_attempts_retry ON agent_attempts(account_id,contact_id,work_key,status);
ALTER TABLE agent_receipts ADD COLUMN lookup_json TEXT CHECK(lookup_json IS NULL OR json_valid(lookup_json));
CREATE INDEX archive_changes_material ON archive_changes(account_id,message_id,seq);
CREATE INDEX archive_revoke_target ON messages(account_id,conversation_id,reply_to) WHERE kind='revoke';

-- Start the rebuilt organizer with an empty generated profile for every customer.
-- Keep archived originals, manual contributions, account settings and operation history.
DELETE FROM shipment_anchors;
DELETE FROM shipment_keys;
DELETE FROM shipments WHERE numbers_origin='model';
-- A hand-entered waybill is a source input. Detach it from all old model conclusions.
UPDATE shipments SET stage='沟通',payload_json=json_object(
 'existing_id',shipment_id,'candidate_key','manual-only:'||shipment_id,'goods',json('[]'),
 'logistics',json('[]'),'sources',json('[]'),'stage','沟通')
 WHERE numbers_origin='manual';
DELETE FROM profile_versions;
UPDATE profile_heads SET version=0;
DELETE FROM relevance_receipts;
DELETE FROM customer_fact_ledger;
DELETE FROM fact_conflicts;
DELETE FROM analysis_watermarks;

-- Each publication has its own manifest, but shares its run's immutable message payload.
CREATE TABLE agent_snapshot_sources (
 account_id TEXT NOT NULL, snapshot_id TEXT NOT NULL, source_id TEXT NOT NULL,
 PRIMARY KEY(account_id,snapshot_id),
 FOREIGN KEY(account_id,snapshot_id) REFERENCES snapshots(account_id,snapshot_id),
 FOREIGN KEY(account_id,source_id) REFERENCES snapshots(account_id,snapshot_id)
);
CREATE VIEW resolved_snapshots AS
 SELECT s.account_id,s.contact_id,s.snapshot_id,s.manifest_json,
 COALESCE(original.payload_json,s.payload_json) AS payload_json
 FROM snapshots s LEFT JOIN agent_snapshot_sources link
 ON link.account_id=s.account_id AND link.snapshot_id=s.snapshot_id
 LEFT JOIN snapshots original ON original.account_id=link.account_id AND original.snapshot_id=link.source_id
 AND original.contact_id=s.contact_id;
CREATE TABLE agent_provider_backoff (
 account_id TEXT NOT NULL, config_version TEXT NOT NULL, retry_at REAL NOT NULL,
 PRIMARY KEY(account_id,config_version)
);
CREATE TABLE agent_field_changes (
 account_id TEXT NOT NULL, contact_id TEXT NOT NULL, path TEXT NOT NULL, version INTEGER NOT NULL,
 manual_version INTEGER NOT NULL, before_json TEXT NOT NULL CHECK(json_valid(before_json)),
 after_json TEXT NOT NULL CHECK(json_valid(after_json)), reverted INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(account_id,contact_id,path,version),
 FOREIGN KEY(account_id,contact_id,version) REFERENCES profile_versions(account_id,contact_id,version)
);
