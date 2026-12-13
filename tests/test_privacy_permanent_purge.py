"""Tests for permanent contact purge ('确认永久移除') and dual-end wx-cli exclusion."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.operations.contracts import OperationScope
from wechat_agent.services import Services
from wechat_agent.source.adapter import SourceError
from wechat_agent.source.contracts import (
    CapabilityReport,
    ContactKey,
    ContactRecord,
    ConversationRecord,
    MessageRecord,
    NameEvidence,
    SourcePage,
)
from wechat_agent.source.repository import archive_metadata, archive_page
from wechat_agent.source.sync import sync_scope
from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db

ACCOUNT = "wxid_owner_01"


class _TrackingFakeSource:
    def __init__(self, account_id: str) -> None:
        self.account_id = account_id
        self.metadata_gaps: list[str] = []
        self.requested_message_conversations: list[str] = []

    async def refresh_metadata(self) -> None:
        return None

    async def check(self) -> CapabilityReport:
        return CapabilityReport(
            component="source",
            status="passed",
            facts={
                "ready": True,
                "cli_version": "0.7.4+wechat-agent.2",
                "sender_provenance_verified": True,
                "metadata": {
                    "contract": "wechat-agent-source-v1",
                    "patch_id": "wechat-agent.2",
                    "mode": "sqlcipher",
                    "generation": 1,
                    "resolver_generation": 1,
                    "refreshed_at": "2026-12-11T00:00:00Z",
                    "refresh_state": "ready",
                },
            },
        )

    async def contacts(self) -> list[ContactRecord]:
        return [
            ContactRecord(
                key=ContactKey(account_id=self.account_id, contact_id=self.account_id),
                remark=None,
                nickname="我",
                is_self=True,
                nickname_state="known",
            ),
            ContactRecord(
                key=ContactKey(account_id=self.account_id, contact_id="wxid_private_friend"),
                remark="家人私聊",
                nickname="小红",
                is_self=False,
                remark_state="known",
                nickname_state="known",
            ),
            ContactRecord(
                key=ContactKey(account_id=self.account_id, contact_id="wxid_active_merchant"),
                remark="德国灯具王总",
                nickname="王总",
                is_self=False,
                remark_state="known",
                nickname_state="known",
            ),
        ]

    async def conversations(self) -> list[ConversationRecord]:
        return [
            ConversationRecord(
                account_id=self.account_id,
                conversation_id="wxid_private_friend",
                kind="private",
                title="家人私聊",
                title_state="known",
                member_ids=[self.account_id, "wxid_private_friend"],
                membership_state="known",
            ),
            ConversationRecord(
                account_id=self.account_id,
                conversation_id="wxid_active_merchant",
                kind="private",
                title="德国灯具王总",
                title_state="known",
                member_ids=[self.account_id, "wxid_active_merchant"],
                membership_state="known",
            ),
            ConversationRecord(
                account_id=self.account_id,
                conversation_id="biz_group_1@chatroom",
                kind="group",
                title="欧区头程对接群",
                title_state="known",
                member_ids=[self.account_id, "wxid_private_friend", "wxid_active_merchant"],
                membership_state="known",
                name_evidence=[
                    NameEvidence(
                        contact_id="wxid_private_friend",
                        conversation_id="biz_group_1@chatroom",
                        value="小红群名片",
                        state="known",
                        origin="group_member",
                    )
                ],
            ),
        ]

    async def messages(self, conversation_id: str, cursor: str | None, limit: int) -> SourcePage:
        self.requested_message_conversations.append(conversation_id)
        ts = datetime(2026, 12, 11, 6, 0, tzinfo=timezone.utc)
        if conversation_id == "wxid_private_friend":
            recs = [
                MessageRecord(
                    account_id=self.account_id,
                    conversation_id=conversation_id,
                    message_id="msg_priv_new_1",
                    sender_id="wxid_private_friend",
                    sent_at=ts,
                    kind="text",
                    body="今晚回家吃饭吗",
                    source_revision="rev1",
                    raw={"server_id": 901},
                )
            ]
            kind = "private"
        elif conversation_id == "wxid_active_merchant":
            recs = [
                MessageRecord(
                    account_id=self.account_id,
                    conversation_id=conversation_id,
                    message_id="msg_merch_new_1",
                    sender_id="wxid_active_merchant",
                    sent_at=ts,
                    kind="text",
                    body="下周发10箱德国卡航",
                    source_revision="rev1",
                    raw={"server_id": 902},
                )
            ]
            kind = "private"
        else:
            recs = [
                MessageRecord(
                    account_id=self.account_id,
                    conversation_id=conversation_id,
                    message_id="msg_grp_priv_speaker",
                    sender_id="wxid_private_friend",
                    sent_at=ts,
                    kind="text",
                    body="路过发个表情",
                    source_revision="rev1",
                    raw={"server_id": 903},
                ),
                MessageRecord(
                    account_id=self.account_id,
                    conversation_id=conversation_id,
                    message_id="msg_grp_merch_speaker",
                    sender_id="wxid_active_merchant",
                    sent_at=ts,
                    kind="text",
                    body="收到海运报价",
                    source_revision="rev1",
                    raw={"server_id": 904},
                ),
            ]
            kind = "group"
        return SourcePage(
            account_id=self.account_id,
            conversation_id=conversation_id,
            conversation_kind=kind,
            records=recs,
            next_cursor=None,
            complete=True,
        )


def _setup_app(tmp_path: Path) -> tuple[Path, TestClient]:
    db_path = tmp_path / "archive.sqlite3"
    with closing(open_db(db_path)) as conn:
        migrate(conn)
        conn.execute("INSERT INTO accounts(account_id) VALUES (?)", (ACCOUNT,))
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, nickname, is_self, identity_state) VALUES (?, ?, '我', 1, 'active')",
            (ACCOUNT, ACCOUNT),
        )
        conn.commit()
    app = create_app(Settings(data_dir=tmp_path), Services(auto_run=False))
    return db_path, TestClient(app)


def test_purge_rejects_wrong_phrase_and_protects_self_or_chatroom(tmp_path: Path):
    db_path, client = _setup_app(tmp_path)
    assert SCHEMA_VERSION >= 37
    with closing(open_db(db_path)) as conn:
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, remark, role, is_self, identity_state) VALUES (?, 'wxid_friend', '老同学', 'unknown', 0, 'active')",
            (ACCOUNT,),
        )
        conn.commit()

    # Wrong phrase
    resp_bad = client.post(
        "/api/v2/contacts/purge",
        json={"account_id": ACCOUNT, "contact_ids": ["wxid_friend"], "confirm_phrase": "确认删除"},
    )
    assert resp_bad.status_code == 422

    # Self account rejected
    resp_self = client.post(
        "/api/v2/contacts/purge",
        json={"account_id": ACCOUNT, "contact_ids": [ACCOUNT], "confirm_phrase": "确认永久移除"},
    )
    assert resp_self.status_code == 422

    # Chatroom ID rejected
    resp_room = client.post(
        "/api/v2/contacts/purge",
        json={"account_id": ACCOUNT, "contact_ids": ["room_abc@chatroom"], "confirm_phrase": "确认永久移除"},
    )
    assert resp_room.status_code == 422

    with closing(open_db(db_path)) as conn:
        still_there = conn.execute(
            "SELECT COUNT(*) FROM contacts WHERE account_id = ? AND contact_id = 'wxid_friend'",
            (ACCOUNT,),
        ).fetchone()[0]
        assert still_there == 1


def test_purge_physically_wipes_private_chats_fts_company_links_and_anonymizes_group_speech(tmp_path: Path):
    db_path, client = _setup_app(tmp_path)
    ts = datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
    with closing(open_db(db_path)) as conn:
        archive_metadata(
            conn,
            ACCOUNT,
            [
                ContactRecord(
                    key=ContactKey(account_id=ACCOUNT, contact_id=ACCOUNT),
                    remark=None,
                    nickname="我",
                    is_self=True,
                ),
                ContactRecord(
                    key=ContactKey(account_id=ACCOUNT, contact_id="wxid_private_friend"),
                    remark="私人好友",
                    nickname="小红",
                    is_self=False,
                    remark_state="known",
                    nickname_state="known",
                ),
                ContactRecord(
                    key=ContactKey(account_id=ACCOUNT, contact_id="wxid_company_partner"),
                    remark="同公司运营小李",
                    nickname="小李",
                    is_self=False,
                    remark_state="known",
                    nickname_state="known",
                ),
            ],
            [
                ConversationRecord(
                    account_id=ACCOUNT,
                    conversation_id="wxid_private_friend",
                    kind="private",
                    title="私人好友",
                    member_ids=[ACCOUNT, "wxid_private_friend"],
                ),
                ConversationRecord(
                    account_id=ACCOUNT,
                    conversation_id="biz_group_1@chatroom",
                    kind="group",
                    title="业务群",
                    member_ids=[ACCOUNT, "wxid_private_friend", "wxid_company_partner"],
                    membership_state="known",
                ),
            ],
        )
        archive_page(
            conn,
            SourcePage(
                account_id=ACCOUNT,
                conversation_id="wxid_private_friend",
                conversation_kind="private",
                records=[
                    MessageRecord(
                        account_id=ACCOUNT,
                        conversation_id="wxid_private_friend",
                        message_id="m_secret_1",
                        sender_id="wxid_private_friend",
                        sent_at=ts,
                        kind="text",
                        body="周末家庭聚餐秘密地址在花园路88号",
                        attachment_ids=["att_priv_1"],
                        source_revision="r1",
                        raw={"id": 1},
                    )
                ],
                next_cursor=None,
                complete=True,
            ),
        )
        archive_page(
            conn,
            SourcePage(
                account_id=ACCOUNT,
                conversation_id="biz_group_1@chatroom",
                conversation_kind="group",
                records=[
                    MessageRecord(
                        account_id=ACCOUNT,
                        conversation_id="biz_group_1@chatroom",
                        message_id="m_grp_1",
                        sender_id="wxid_private_friend",
                        sent_at=ts,
                        kind="text",
                        body="群内历史发言",
                        source_revision="r1",
                        raw={"id": 2},
                    ),
                    MessageRecord(
                        account_id=ACCOUNT,
                        conversation_id="biz_group_1@chatroom",
                        message_id="m_grp_2",
                        sender_id="wxid_company_partner",
                        sent_at=ts,
                        kind="text",
                        body="请问海运报价多少",
                        source_revision="r1",
                        raw={"id": 3},
                    ),
                ],
                next_cursor=None,
                complete=True,
            ),
        )
        # Set both as merchant and link wxid_company_partner under primary wxid_private_friend
        conn.execute(
            "UPDATE contacts SET role = 'merchant', role_locked = 1 WHERE account_id = ? AND contact_id IN ('wxid_private_friend', 'wxid_company_partner')",
            (ACCOUNT,),
        )
        conn.execute(
            "INSERT INTO merchant_cards(account_id, contact_id, stage, summary, manual_note, updated_at) VALUES (?, 'wxid_private_friend', '报价促单', '摘要', '重要备注', '2026-12-10T10:00:00Z')",
            (ACCOUNT,),
        )
        from wechat_agent.v2.company_links import link_company_member
        link_company_member(conn, ACCOUNT, "wxid_private_friend", "wxid_company_partner", now="2026-12-10T10:00:00Z")
        conn.commit()

    resp = client.post(
        "/api/v2/contacts/purge",
        json={
            "account_id": ACCOUNT,
            "contact_ids": ["wxid_private_friend"],
            "confirm_phrase": "确认永久移除",
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["purged_count"] == 1
    assert body["purged_contact_ids"] == ["wxid_private_friend"]
    assert "wxid_company_partner" in body["promoted_primary_ids"]

    with closing(open_db(db_path)) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM contacts WHERE account_id = ? AND contact_id = 'wxid_private_friend'",
            (ACCOUNT,),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM messages WHERE account_id = ? AND conversation_id = 'wxid_private_friend'",
            (ACCOUNT,),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE account_id = ? AND conversation_id = 'wxid_private_friend'",
            (ACCOUNT,),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM archive_changes WHERE account_id = ? AND conversation_id = 'wxid_private_friend'",
            (ACCOUNT,),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM message_search WHERE message_search MATCH '花园路88号'",
        ).fetchone()[0] == 0
        # Purged contact's group speech is erased while partner's business group message survives
        assert conn.execute(
            "SELECT COUNT(*) FROM messages WHERE account_id = ? AND message_id = 'm_grp_1'",
            (ACCOUNT,),
        ).fetchone()[0] == 0
        surviving_grp = conn.execute(
            "SELECT sender_id, body FROM messages WHERE account_id = ? AND message_id = 'm_grp_2'",
            (ACCOUNT,),
        ).fetchone()
        assert surviving_grp is not None
        assert surviving_grp["sender_id"] == "wxid_company_partner"
        # Tombstone recorded
        assert conn.execute(
            "SELECT COUNT(*) FROM purged_contacts WHERE account_id = ? AND contact_id = 'wxid_private_friend'",
            (ACCOUNT,),
        ).fetchone()[0] == 1

    # Directory and workspace no longer show purged contact, while promoted partner survives
    dir_resp = client.get(f"/api/v2/contacts/directory?account_id={ACCOUNT}&direct_only=false")
    assert dir_resp.status_code == 200
    dir_ids = {item["contact_id"] for item in dir_resp.json()["items"]}
    assert "wxid_private_friend" not in dir_ids
    assert "wxid_company_partner" in dir_ids


@pytest.mark.asyncio
async def test_sync_scope_skips_wx_cli_messages_for_purged_contacts_and_blocks_reingestion(tmp_path: Path):
    db_path, client = _setup_app(tmp_path)
    with closing(open_db(db_path)) as conn:
        conn.execute(
            "INSERT INTO contacts(account_id, contact_id, remark, is_self, identity_state) VALUES (?, 'wxid_private_friend', '家人私聊', 0, 'active')",
            (ACCOUNT,),
        )
        conn.commit()

    resp = client.post(
        "/api/v2/contacts/purge",
        json={
            "account_id": ACCOUNT,
            "contact_ids": ["wxid_private_friend"],
            "confirm_phrase": "确认永久移除",
        },
    )
    assert resp.status_code == 200

    source = _TrackingFakeSource(ACCOUNT)
    with closing(open_db(db_path)) as conn:
        result = await sync_scope(conn, source, OperationScope(account_id=ACCOUNT), None)
        assert result.stopped is False
        # Crucial guarantee: wx-cli messages endpoint was NEVER queried for purged contact!
        assert "wxid_private_friend" not in source.requested_message_conversations
        assert "wxid_active_merchant" in source.requested_message_conversations
        assert "biz_group_1@chatroom" in source.requested_message_conversations

        # Purged contact was NOT recreated in contacts, private conversations, or private messages
        assert conn.execute(
            "SELECT COUNT(*) FROM contacts WHERE account_id = ? AND contact_id = 'wxid_private_friend'",
            (ACCOUNT,),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM conversations WHERE account_id = ? AND conversation_id = 'wxid_private_friend'",
            (ACCOUNT,),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM messages WHERE account_id = ? AND conversation_id = 'wxid_private_friend'",
            (ACCOUNT,),
        ).fetchone()[0] == 0
        # Group speech from purged contact is dropped without creating contact record, while merchant group speech is stored
        assert conn.execute(
            "SELECT COUNT(*) FROM messages WHERE account_id = ? AND message_id = 'msg_grp_priv_speaker'",
            (ACCOUNT,),
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM messages WHERE account_id = ? AND message_id = 'msg_grp_merch_speaker'",
            (ACCOUNT,),
        ).fetchone()[0] == 1

        # Explicit single-contact sync for a purged contact is immediately rejected
        with pytest.raises(SourceError, match="source_contact_unavailable"):
            await sync_scope(
                conn,
                source,
                OperationScope(account_id=ACCOUNT, contact_id="wxid_private_friend"),
                None,
            )
