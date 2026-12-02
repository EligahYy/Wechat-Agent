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
