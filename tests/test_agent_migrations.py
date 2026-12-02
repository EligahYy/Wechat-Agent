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
        conn.commit()
        monkeypatch.setattr(storage, "_MIGRATIONS", migrations)
        storage.migrate(conn)
        storage.migrate(conn)
        assert conn.execute("SELECT message_id,revision FROM archive_changes").fetchone()[:] == ("message-1", 1)
        assert not conn.execute("SELECT 1 FROM agent_receipts").fetchall()
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


def test_archive_events_follow_transaction(db):
    with db:
        seed_identity(db)
        insert_message(db)
    with pytest.raises(RuntimeError), db:
        db.execute("UPDATE messages SET revision=2,body='changed'")
        raise RuntimeError()
    assert [r[0] for r in db.execute("SELECT revision FROM archive_changes")] == [1]
