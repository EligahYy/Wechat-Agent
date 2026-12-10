from wechat_agent.storage.db import SCHEMA_VERSION, _MIGRATIONS, _run_sql_migration, migrate, open_db


def test_schema_32_marks_preexisting_cards_v1_and_defaults_new_cards_v2(tmp_path):
    assert SCHEMA_VERSION >= 32
    conn = open_db(tmp_path / "s32_upgrade.sqlite3")
    # Simulate a database at Schema 31 with an existing merchant card before upgrading to Schema 32
    from wechat_agent.identities import is_person_identifier
    conn.create_function("wechat_person_id_valid", 1, lambda v: int(is_person_identifier(v)), deterministic=True)
    conn.execute("CREATE TABLE schema_version (singleton INTEGER PRIMARY KEY CHECK(singleton=1), version INTEGER NOT NULL)")
    for ver, mig in _MIGRATIONS:
        if ver >= 32:
            break
        if callable(mig):
            mig(conn)
        else:
            _run_sql_migration(conn, mig)
        conn.execute("INSERT OR REPLACE INTO schema_version(singleton, version) VALUES (1, ?)", (ver,))
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES ('acc1', 'Me')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, role) VALUES ('acc1', 'm_legacy', 'merchant')")
    conn.execute("INSERT INTO contacts(account_id, contact_id, role) VALUES ('acc1', 'm_new', 'merchant')")
    conn.execute("INSERT INTO merchant_cards(account_id, contact_id) VALUES ('acc1', 'm_legacy')")
    conn.commit()

    # Now migrate from 31 -> 32
    migrate(conn)
    legacy_ver = conn.execute(
        "SELECT analysis_version FROM merchant_cards WHERE contact_id='m_legacy'"
    ).fetchone()[0]
    assert legacy_ver == 1

    conn.execute("INSERT INTO merchant_cards(account_id, contact_id) VALUES ('acc1', 'm_new')")
    new_row = conn.execute(
        "SELECT analysis_version, tracking_numbers FROM merchant_cards WHERE contact_id='m_new'"
    ).fetchone()
    assert new_row["analysis_version"] == 2
    assert new_row["tracking_numbers"] == ""
    conn.close()
