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


@pytest.mark.parametrize("layout", ["legacy", "main", "mixed", "interrupted"])
def test_version_23_collision(tmp_path, monkeypatch, layout):
    import sqlite3
    from contextlib import closing
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import create_app
    from wechat_agent.config import Settings
    from wechat_agent.profiles.manual import save_manual
    from wechat_agent.services import Services
    from tests.factories import seed_case
    from tests.profile_seed import seed_profile

    with closing(storage.open_db(tmp_path / "archive.sqlite3")) as conn:
        limit = 23 if layout == "main" else 22
        with monkeypatch.context() as patch:
            patch.setattr(storage, "_MIGRATIONS", tuple(m for m in storage._MIGRATIONS if m[0] <= limit))
            storage.migrate(conn)
        seed_case(conn)
        seed_profile(conn)
        save_manual(conn, {"account_id": "acct-1", "contact_id": "merchant-a"},
                    {"fields": {"goods.volume": "15方"}, "notes": {"goods": "需拍照"}}, 0)
        conn.execute("UPDATE schema_version SET version=23")
        if layout == "mixed":
            conn.execute("CREATE TABLE agent_receipts(marker INTEGER)")
        if layout == "interrupted":
            conn.execute("""CREATE TRIGGER simulate_failure BEFORE DELETE ON profile_versions
                            BEGIN SELECT RAISE(ABORT,'simulated failure'); END""")
        conn.commit()
        protected = ("messages", "message_revisions", "operations", "profile_manual", "profile_manual_events")
        def rows(table):
            return list(conn.execute(f"SELECT * FROM {table} ORDER BY rowid"))
        before = {table: rows(table) for table in protected}
        versions = rows("profile_versions")
        assert all(before.values()) and versions

        if layout in ("mixed", "interrupted"):
            error, pattern = ((RuntimeError, "schema_23") if layout == "mixed"
                              else (sqlite3.IntegrityError, "simulated failure"))
            with pytest.raises(error, match=pattern):
                storage.migrate(conn)
            assert rows("profile_versions") == versions
            assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == 23
            assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='archive_changes'").fetchone()
            if layout == "mixed":
                return
            conn.execute("DROP TRIGGER simulate_failure")
            conn.commit()

        with TestClient(create_app(Settings(data_dir=tmp_path), Services(auto_run=False))) as client:
            assert client.get("/api/health").json() == {"status": "ok", "schema_version": 24}
            response = client.get("/api/contacts?account_id=acct-1&scope=business&role=merchant")
            assert response.status_code == 200
            assert response.json()["items"] and response.json()["total"] > 0
        changes = rows("archive_changes")
        assert changes
        storage.migrate(conn)
        assert rows("archive_changes") == changes
        assert {table: rows(table) for table in protected} == before
        assert rows("profile_versions") == (versions if layout == "main" else [])
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
