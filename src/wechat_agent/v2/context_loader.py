"""v2 极简上下文加载器：私聊全取 + 群聊 10 分钟窗口关联 + 附件占位 + 必催信号（过滤礼貌结束语）。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
import sqlite3

from ..contacts.conversations import CONTACT_CONVERSATIONS_SQL, conversation_params
from ..source.contracts import ContactKey

GROUP_REPLY_WINDOW_SECONDS = 600

# 商家最后一句只是礼貌收尾/确认词时，不判定为“紧急待回复”
CLOSING_ACK_RE = re.compile(
    r"^(?:好的|好|好嘞|好的呢|收到|谢谢|多谢|感谢|辛苦|辛苦了|嗯|嗯嗯|哦|行|可以|明白|了解|ok|okay|thx|thanks|\[.+\]|[🙏👌👍🤝😊😄]+)[。！!~.～\s]*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ChatLine:
    message_id: str
    conversation_id: str
    room_kind: str
    room_title: str
    sender_id: str
    sender_label: str  # "商家" | "我方" | "同事/服务方"
    is_self: bool
    sent_at: str
    text: str


@dataclass(frozen=True)
class MerchantContext:
    merchant_name: str
    lines: list[ChatLine]
    last_message_id: str | None
    last_message_at: str | None
    awaiting_reply: bool
    silent_hours: float | None


def _parse_iso(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _format_body(kind: str, body: str, mime: str | None, local_path: str | None) -> str:
    text = (body or "").strip()
    if kind in {"text", "quote"} and text:
        return text
    hint = local_path.rsplit("/", 1)[-1] if local_path else (mime or kind)
    return f"[发送了{kind}附件: {hint}]" + (f" {text}" if text else "")


def is_closing_ack(text: str) -> bool:
    cleaned = (text or "").strip()
    if not cleaned or len(cleaned) > 16:
        return False
    return bool(CLOSING_ACK_RE.match(cleaned))


def load_merchant_context(
    conn: sqlite3.Connection,
    key: ContactKey,
    *,
    limit: int = 80,
    now: datetime | None = None,
) -> MerchantContext:
    """加载单个商家近期有效沟通，并计算跟进/催单状态信号。"""
    contact = conn.execute(
        "SELECT COALESCE(NULLIF(trim(remark),''), NULLIF(trim(nickname),''), contact_id) "
        "FROM contacts WHERE account_id=? AND contact_id=?",
        (key.account_id, key.contact_id),
    ).fetchone()
    merchant_name = contact[0] if contact else key.contact_id

    rows = conn.execute(
        f"""
        SELECT
            m.message_id, m.conversation_id, m.sender_id, m.sent_at,
            m.kind, m.body, m.reply_to,
            conv.kind AS room_kind, COALESCE(conv.title, '') AS room_title,
            COALESCE(c.is_self, 0) AS is_self,
            COALESCE(c.role, 'unknown') AS sender_role,
            a.mime AS att_mime, a.local_path AS att_path
        FROM messages m
        JOIN conversations conv
          ON conv.account_id = m.account_id AND conv.conversation_id = m.conversation_id
        LEFT JOIN contacts c
          ON c.account_id = m.account_id AND c.contact_id = m.sender_id
        LEFT JOIN attachments a
          ON a.account_id = m.account_id AND a.message_id = m.message_id
        WHERE m.account_id = ?
          AND m.conversation_id IN ({CONTACT_CONVERSATIONS_SQL})
          AND m.kind != 'system'
        ORDER BY m.sent_at ASC, m.message_id ASC
        """,
        (key.account_id, *conversation_params(key)),
    ).fetchall()

    revoked_ids = {r["reply_to"] for r in rows if r["kind"] == "revoke" and r["reply_to"]}

    kept_ids_by_room: dict[str, set[str]] = {}
    last_merchant_dt_by_room: dict[str, datetime | None] = {}
    other_merchant_spoke: dict[str, bool] = {}

    lines: list[ChatLine] = []
    seen_msg_ids: set[str] = set()

    for r in rows:
        mid = r["message_id"]
        if mid in seen_msg_ids or r["kind"] == "revoke" or mid in revoked_ids:
            continue
        seen_msg_ids.add(mid)

        room = r["conversation_id"]
        is_private = r["room_kind"] == "private"
        is_target_merchant = r["sender_id"] == key.contact_id
        is_self = bool(r["is_self"])
        is_other_merchant = (r["sender_role"] == "merchant") and not is_target_merchant
        sent_dt = _parse_iso(r["sent_at"])

        if is_private:
            include = True
        elif is_target_merchant:
            include = True
            last_merchant_dt_by_room[room] = sent_dt
            other_merchant_spoke[room] = False
        elif is_other_merchant:
            other_merchant_spoke[room] = True
            include = False
        else:
            replied_to_target = r["reply_to"] in kept_ids_by_room.get(room, set())
            prev_dt = last_merchant_dt_by_room.get(room)
            in_window = (
                prev_dt is not None
                and sent_dt is not None
                and not other_merchant_spoke.get(room, False)
                and 0 <= (sent_dt - prev_dt).total_seconds() <= GROUP_REPLY_WINDOW_SECONDS
            )
            include = replied_to_target or in_window

        if not include:
            continue

        text = _format_body(r["kind"], r["body"], r["att_mime"], r["att_path"])
        if not text:
            continue

        kept_ids_by_room.setdefault(room, set()).add(mid)
        label = "商家" if is_target_merchant else ("我方" if is_self else "同事/服务方")
        lines.append(
            ChatLine(
                message_id=mid,
                conversation_id=room,
                room_kind=r["room_kind"],
                room_title=r["room_title"],
                sender_id=r["sender_id"] or "",
                sender_label=label,
                is_self=is_self,
                sent_at=r["sent_at"],
                text=text,
            )
        )

    recent = lines[-limit:] if limit > 0 else lines
    last = recent[-1] if recent else None
    silent_hours: float | None = None
    ref_now = now or datetime.now(timezone.utc)
    if last and (last_dt := _parse_iso(last.sent_at)):
        silent_hours = round(max(0.0, (ref_now - last_dt).total_seconds()) / 3600, 1)

    awaiting = bool(last and last.sender_label == "商家" and not is_closing_ack(last.text))

    return MerchantContext(
        merchant_name=merchant_name,
        lines=recent,
        last_message_id=last.message_id if last else None,
        last_message_at=last.sent_at if last else None,
        awaiting_reply=awaiting,
        silent_hours=silent_hours,
    )


def format_transcript(lines: list[ChatLine]) -> str:
    """将聊天记录格式化为省 Token 且模型易读的紧凑文本。"""
    out = []
    for line in lines:
        room_tag = "私聊" if line.room_kind == "private" else f"群:{line.room_title or '未命名'}"
        ts = line.sent_at[:16].replace("T", " ")
        out.append(f"[{line.message_id}] {ts} ({room_tag}) {line.sender_label}: {line.text}")
    return "\n".join(out)
