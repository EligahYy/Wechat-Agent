"""Tests for fallback group title synthesis when WeChat group title is empty."""
from wechat_agent.contacts.names import fallback_group_titles
from wechat_agent.contacts.service import list_contacts
from wechat_agent.storage.db import migrate, open_db


def test_empty_group_title_synthesizes_member_names(tmp_path):
    conn = open_db(tmp_path / "groups.db")
    migrate(conn)
    acct = "acct-1"
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES(?, 'Me')", (acct,))
    conn.executemany(
        "INSERT INTO contacts(account_id, contact_id, nickname, remark, is_self, role) VALUES(?, ?, ?, ?, ?, ?)",
        [
            (acct, "self-1", "我方", "", 1, "unknown"),
            (acct, "c-1", "夜风逐马", "", 0, "unknown"),
            (acct, "c-2", "原昵称", "德国收纳王总", 0, "merchant"),
            (acct, "c-3", "李四", "", 0, "provider"),
            (acct, "c-4", "赵六", "", 0, "unknown"),
        ],
    )
    conn.execute(
        "INSERT INTO conversations(account_id, conversation_id, kind, title, title_state) "
        "VALUES(?, 'grp-empty', 'group', '', 'empty')",
        (acct,),
    )
    conn.executemany(
        "INSERT INTO members(account_id, conversation_id, contact_id) VALUES(?, 'grp-empty', ?)",
        [(acct, "self-1"), (acct, "c-1"), (acct, "c-2"), (acct, "c-3"), (acct, "c-4")],
    )
    conn.commit()

    fb = fallback_group_titles(conn, acct, ["grp-empty"])
    assert fb["grp-empty"].endswith("等(5人)")
    assert "夜风逐马" in fb["grp-empty"]
    assert "德国收纳王总" in fb["grp-empty"]

    page = list_contacts(conn, acct, scope="all", q="夜风逐马")
    src = page["items"][0]["sources"][0]
    assert src["title"] == fb["grp-empty"]
    assert "群名称缺失" not in src["title"]
    conn.close()
