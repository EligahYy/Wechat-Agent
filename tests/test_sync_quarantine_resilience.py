"""Tests for single-message quarantine resilience during WeChat source sync."""
import asyncio

from wechat_agent.operations.contracts import OperationScope
from wechat_agent.source.contracts import (
    CapabilityReport,
    ContactKey,
    ContactRecord,
    ConversationRecord,
    MessageRecord,
    SourceIssue,
    SourcePage,
)
from wechat_agent.source.coverage import QUARANTINABLE_MESSAGE_GAPS, assess_sync
from wechat_agent.source.sync import sync_scope
from wechat_agent.storage.db import migrate, open_db


class _FakeMultiPageSource:
    def __init__(self):
        self.account_id = "acc1"
        self.calls = 0

    async def check(self):
        return CapabilityReport(
            component="source",
            status="passed",
            facts={"account_id": "acc1", "sender_provenance_verified": True},
        )

    async def contacts(self):
        return [
            ContactRecord(
                key=ContactKey(account_id="acc1", contact_id="m1"),
                remark=None,
                nickname="商家A",
                is_self=False,
            ),
        ]

    async def conversations(self):
        return [
            ConversationRecord(
                account_id="acc1",
                conversation_id="room1@chatroom",
                kind="group",
                title="欧区头程群",
                member_ids=["m1"],
                membership_state="known",
            ),
        ]

    async def messages(self, conversation_id, cursor=None, limit=100):
        self.calls += 1
        if cursor is None:
            return SourcePage(
                account_id="acc1",
                conversation_id=conversation_id,
                conversation_kind="group",
                records=[
                    MessageRecord(
                        account_id="acc1",
                        message_id="msg_1",
                        conversation_id=conversation_id,
                        sender_id="m1",
                        sent_at="2026-12-09T01:00:00Z",
                        kind="text",
                        body="第一页正常消息",
                        source_revision="v1",
                        raw={},
                    )
                ],
                next_cursor="page_2",
                complete=False,
                gaps=["message_sender_missing"],
                issues=[
                    SourceIssue(
                        code="message_sender_missing",
                        message_id="wx-cli:room1:999",
                        raw={"talker": conversation_id, "server_id": 999, "msg_type": 10000},
                    )
                ],
            )
        return SourcePage(
            account_id="acc1",
            conversation_id=conversation_id,
            conversation_kind="group",
            records=[
                MessageRecord(
                    account_id="acc1",
                    message_id="msg_2",
                    conversation_id=conversation_id,
                    sender_id="m1",
                    sent_at="2026-12-09T02:00:00Z",
                    kind="text",
                    body="第二页正常消息",
                    source_revision="v1",
                    raw={},
                )
            ],
            next_cursor=None,
            complete=True,
            gaps=[],
            issues=[],
        )


def test_sync_quarantines_missing_sender_and_advances_to_next_page(tmp_path):
    assert "message_sender_missing" in QUARANTINABLE_MESSAGE_GAPS
    assert "source_message_id_unavailable" in QUARANTINABLE_MESSAGE_GAPS

    conn = open_db(tmp_path / "sync.sqlite3")
    migrate(conn)
    source = _FakeMultiPageSource()
    result = asyncio.run(sync_scope(conn, source, OperationScope(account_id="acc1"), None))

    assert source.calls == 2
    assert "room1@chatroom" in result.successful_conversations
    assert result.failed_conversations == []
    assert result.inserted == 2

    # Valid messages from both pages archived; bad row quarantined in source_issues
    msg_ids = {r[0] for r in conn.execute("SELECT message_id FROM messages WHERE account_id='acc1'")}
    assert msg_ids == {"msg_1", "msg_2"}
    issue_codes = [r[0] for r in conn.execute("SELECT code FROM source_issues WHERE account_id='acc1'")]
    assert issue_codes == ["message_sender_missing"]

    assessment = assess_sync(conn, "acc1", {"m1"}, result)
    assert assessment.global_blocked is False
    assert assessment.contacts["m1"].can_analyze is True
    conn.close()
