import pytest

from wechat_agent.storage import db as storage
from tests.test_storage import insert_message, seed_identity


@pytest.mark.parametrize("version", [20, 22])
def test_rebuild_indexes_originals_without_importing_old_work(tmp_path, monkeypatch, version):
    with storage.open_db(tmp_path / "data.sqlite") as conn:
        migrations = storage._MIGRATIONS
        monkeypatch.setattr(storage, "_MIGRATIONS", tuple(m for m in migrations if m[0] <= version))
        storage.migrate(conn)
        seed_identity(conn)
        insert_message(conn)
        conn.execute("INSERT INTO profile_heads VALUES('account-a','merchant-a',1,1)")
        conn.execute("INSERT INTO snapshots(account_id,contact_id,snapshot_id,manifest_json,payload_json) VALUES('account-a','merchant-a','old','{}','{}')")
        conn.execute("INSERT INTO profile_versions(account_id,contact_id,version,snapshot_id,candidate_json,result_json,issues_json,complete,pending) VALUES('account-a','merchant-a',1,'old','{}','{}','[]',1,0)")
        conn.execute("INSERT INTO shipments(account_id,contact_id,shipment_id,stage,payload_json) VALUES('account-a','merchant-a','old-batch','备货','{}')")
        conn.execute('''INSERT INTO shipments(account_id,contact_id,shipment_id,stage,payload_json,numbers_origin,numbers_json)
            VALUES('account-a','merchant-a','manual-batch','已走货','{"old":"auto"}','manual','["USER-123"]')''')
        conn.execute("INSERT INTO profile_manual VALUES('account-a','merchant-a','{}')")
        conn.commit()
        monkeypatch.setattr(storage, "_MIGRATIONS", migrations)
        storage.migrate(conn)
        storage.migrate(conn)
        assert conn.execute("SELECT message_id,revision FROM archive_changes").fetchone()[:] == ("message-1", 1)
        assert not conn.execute("SELECT 1 FROM agent_receipts").fetchall()
        assert tuple(conn.execute("SELECT version,manual_version FROM profile_heads").fetchone()) == (0,1)
        assert conn.execute("SELECT count(*) FROM profile_manual").fetchone()[0] == 1
        manual = conn.execute("SELECT shipment_id,numbers_json,payload_json FROM shipments").fetchall()
        assert len(manual)==1 and manual[0][:2]==('manual-batch','["USER-123"]') and 'auto' not in manual[0][2]
        for table in ('profile_versions',):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_archive_events_follow_transaction(db):
    with db:
        seed_identity(db)
        insert_message(db)
    with pytest.raises(RuntimeError), db:
        db.execute("UPDATE messages SET revision=2,body='changed'")
        raise RuntimeError()
    assert [r[0] for r in db.execute("SELECT revision FROM archive_changes")] == [1]
