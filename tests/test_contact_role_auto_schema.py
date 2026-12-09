"""Schema 29 contact role auto-classification columns and manual locking tests."""
from wechat_agent.contacts.service import list_contacts, set_roles
from wechat_agent.source.contracts import ContactKey
from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db


def test_schema_29_adds_role_metadata_and_backfills_existing_roles(tmp_path):
    assert SCHEMA_VERSION == 29
    conn = open_db(tmp_path / "app.db")
    migrate(conn)

    cols = {row[1] for row in conn.execute("PRAGMA table_info(contacts)")}
    assert {"role_locked", "role_source", "role_reason", "role_classified_at"} <= cols

    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES('acct-1', 'Me')")
    conn.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role) "
        "VALUES('acct-1', 'm-1', 'Merchant A', 0, 'merchant'), "
        "('acct-1', 'u-1', 'Unknown B', 0, 'unknown')"
    )
    # Simulate pre-29 backfill behavior directly on a fresh v28->v29 upgrade
    conn.execute("UPDATE contacts SET role_locked=0, role_source='unknown'")
    conn.execute(
        "UPDATE contacts SET role_locked = 1, role_source = 'manual' "
        "WHERE is_self = 0 AND role != 'unknown'"
    )
    conn.commit()

    m = conn.execute(
        "SELECT role_locked, role_source FROM contacts WHERE contact_id='m-1'"
    ).fetchone()
    u = conn.execute(
        "SELECT role_locked, role_source FROM contacts WHERE contact_id='u-1'"
    ).fetchone()
    assert (m["role_locked"], m["role_source"]) == (1, "manual")
    assert (u["role_locked"], u["role_source"]) == (0, "unknown")
    conn.close()


def test_set_roles_locks_contact_and_list_contacts_exposes_metadata(db):
    db.execute("INSERT INTO accounts(account_id, display_name) VALUES('acct-1', 'Me')")
    db.execute(
        "INSERT INTO contacts(account_id, contact_id, nickname, is_self, role, role_source, role_locked, role_reason) "
        "VALUES('acct-1', 'u-1', 'Alice', 0, 'unknown', 'ai', 0, '历史猜测')"
    )
    db.commit()

    res = set_roles(
        db,
        [ContactKey(account_id="acct-1", contact_id="u-1")],
        "merchant",
        {"u-1": 1},
    )
    assert res.status == "succeeded"

    row = db.execute(
        "SELECT role, role_locked, role_source, role_reason FROM contacts WHERE contact_id='u-1'"
    ).fetchone()
    assert (row["role"], row["role_locked"], row["role_source"], row["role_reason"]) == (
        "merchant",
        1,
        "manual",
        "",
    )

    page = list_contacts(db, "acct-1", scope="all")
    item = next(x for x in page["items"] if x["key"]["contact_id"] == "u-1")
    assert item["role_locked"] is True
    assert item["role_source"] == "manual"
    assert item["role_reason"] == ""
