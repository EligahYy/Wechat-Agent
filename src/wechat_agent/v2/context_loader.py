"""v2 极简上下文加载器：私聊全取 + 群聊 10 分钟窗口关联 + 附件占位 + 必催信号（过滤礼貌结束语）。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import re
import sqlite3

from ..contacts.classifier import is_bot_name
from ..contacts.conversations import CONTACT_CONVERSATIONS_SQL, conversation_params
from ..contacts.names import fallback_group_titles
from ..source.contracts import ContactKey

GROUP_REPLY_WINDOW_SECONDS = 600

# 可选放行三方群服务商消息时的欧区头程业务白名单关键词
FREIGHT_SIGNAL_RE = re.compile(
    r"(?:欧区|德国|法国|英国|意大利|西班牙|波兰|荷兰|欧洲|海外仓|头程|备货|海卡|海派|空派|铁派|截单|入仓|清关|报价|运费|cbm|立方|公斤|kg|箱|托盘)",
    re.IGNORECASE,
)

# 商家最后一句只是礼貌收尾/确认词时，不判定为“紧急待回复”
CLOSING_ACK_RE = re.compile(
    r"^(?:(?:好的|好|好嘞|好的呢|收到|谢谢|多谢|感谢|辛苦|辛苦了|嗯|嗯嗯|哦|行|可以|明白|了解|没问题|ok|okay|thx|thanks|\[[^\]]+\]|[🙏👌👍🤝😊😄]+)[，,。！!~.～\s]*)+$",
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
    has_substantive_content: bool = False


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
    include_provider_freight: bool = False,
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
            COALESCE(NULLIF(trim(c.remark),''), NULLIF(trim(c.nickname),''), '') AS sender_name,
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

        if not is_target_merchant and not is_self and is_bot_name(r["sender_name"]):
            continue

        text = _format_body(r["kind"], r["body"], r["att_mime"], r["att_path"])
        if not text:
            continue

        if is_private:
            include = True
        elif is_target_merchant:
            include = True
            last_merchant_dt_by_room[room] = sent_dt
            other_merchant_spoke[room] = False
        elif is_other_merchant:
            other_merchant_spoke[room] = True
            include = False
        elif is_self:
            replied_to_target = r["reply_to"] in kept_ids_by_room.get(room, set())
            prev_dt = last_merchant_dt_by_room.get(room)
            in_window = (
                prev_dt is not None
                and sent_dt is not None
                and not other_merchant_spoke.get(room, False)
                and 0 <= (sent_dt - prev_dt).total_seconds() <= GROUP_REPLY_WINDOW_SECONDS
            )
            include = replied_to_target or in_window
        elif include_provider_freight and r["sender_role"] == "provider":
            replied_to_target = r["reply_to"] in kept_ids_by_room.get(room, set())
            prev_dt = last_merchant_dt_by_room.get(room)
            in_window = (
                prev_dt is not None
                and sent_dt is not None
                and not other_merchant_spoke.get(room, False)
                and 0 <= (sent_dt - prev_dt).total_seconds() <= GROUP_REPLY_WINDOW_SECONDS
            )
            include = (replied_to_target or in_window) and bool(FREIGHT_SIGNAL_RE.search(text))
        else:
            # 群聊中其他 unknown / 无关 provider / platform 发言一律隔离，避免串台
            include = False

        if not include:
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
    missing_rooms = {line.conversation_id for line in recent if line.room_kind == "group" and not line.room_title.strip()}
    if missing_rooms:
        fb_rooms = fallback_group_titles(conn, key.account_id, missing_rooms)
        if fb_rooms:
            recent = [
                ChatLine(
                    message_id=line.message_id,
                    conversation_id=line.conversation_id,
                    room_kind=line.room_kind,
                    room_title=fb_rooms.get(line.conversation_id, line.room_title),
                    sender_id=line.sender_id,
                    sender_label=line.sender_label,
                    is_self=line.is_self,
                    sent_at=line.sent_at,
                    text=line.text,
                )
                if line.room_kind == "group" and not line.room_title.strip()
                else line
                for line in recent
            ]
    last = recent[-1] if recent else None
    silent_hours: float | None = None
    ref_now = now or datetime.now(timezone.utc)
    if last and (last_dt := _parse_iso(last.sent_at)):
        silent_hours = round(max(0.0, (ref_now - last_dt).total_seconds()) / 3600, 1)

    awaiting = bool(last and last.sender_label == "商家" and not is_closing_ack(last.text))
    has_substantive = any(not is_closing_ack(line.text) for line in recent)

    return MerchantContext(
        merchant_name=merchant_name,
        lines=recent,
        last_message_id=last.message_id if last else None,
        last_message_at=last.sent_at if last else None,
        awaiting_reply=awaiting,
        silent_hours=silent_hours,
        has_substantive_content=has_substantive,
    )


def format_transcript(lines: list[ChatLine], *, today: date | None = None) -> str:
    """将聊天记录格式化为省 Token 且模型易读的紧凑文本，并附带当前日期锚点。"""
    if not lines:
        return ""
    ref_day = (today or datetime.now().date()).isoformat()
    out = [f"当前日期：{ref_day}"]
    for line in lines:
        room_tag = "私聊" if line.room_kind == "private" else f"群:{line.room_title or '未命名'}"
        ts = line.sent_at[:16].replace("T", " ")
        out.append(f"[{line.message_id}] {ts} ({room_tag}) {line.sender_label}: {line.text}")
    return "\n".join(out)


@dataclass(frozen=True)
class MerchantSignal:
    last_message_at: str | None
    awaiting_reply: bool
    silent_hours: float | None


def batch_merchant_signals(
    conn: sqlite3.Connection,
    account_id: str,
    contact_ids: set[str],
    *,
    now: datetime | None = None,
) -> dict[str, MerchantSignal]:
    """批量计算多个商家的最近互动时间与待回复信号（走索引倒序 LIMIT，避免全表窗口排序）。"""
    if not contact_ids:
        return {}

    ref_now = now or datetime.now(timezone.utc)
    revoked_ids = {
        r[0]
        for r in conn.execute(
            "SELECT reply_to FROM messages WHERE account_id=? AND kind='revoke' AND reply_to IS NOT NULL",
            (account_id,),
        )
    }

    private_rooms: list[tuple[str, str]] = []
    group_members: dict[str, list[str]] = {}
    for r in conn.execute(
        """
        SELECT s.conversation_id, s.contact_id, conv.kind
        FROM members s
        JOIN conversations conv
          ON conv.account_id = s.account_id AND conv.conversation_id = s.conversation_id
        WHERE s.account_id = ?
        """,
        (account_id,),
    ):
        cid = r["contact_id"]
        if cid not in contact_ids:
            continue
        if r["kind"] == "private":
            private_rooms.append((r["conversation_id"], cid))
        elif r["kind"] == "group":
            group_members.setdefault(r["conversation_id"], []).append(cid)

    # 每个商家记录 (sent_at, message_id, is_target_merchant, text)
    best: dict[str, tuple[str, str, bool, str]] = {}

    def _consider(cid: str, sent_at: str, mid: str, is_target: bool, text: str) -> None:
        if not text:
            return
        cur = best.get(cid)
        if cur is None or (sent_at, mid) > (cur[0], cur[1]):
            best[cid] = (sent_at, mid, is_target, text)

    # 1. 私聊：走 messages_chronology(account_id, conversation_id, sent_at, message_id) 倒序 LIMIT 5
    for conv_id, cid in private_rooms:
        for r in conn.execute(
            """
            SELECT m.message_id, m.sender_id, m.sent_at, m.kind, m.body,
                   a.mime AS att_mime, a.local_path AS att_path
            FROM messages m
            LEFT JOIN attachments a
              ON a.account_id = m.account_id AND a.message_id = m.message_id
            WHERE m.account_id = ? AND m.conversation_id = ?
              AND m.kind NOT IN ('system', 'revoke')
            ORDER BY m.sent_at DESC, m.message_id DESC
            LIMIT 5
            """,
            (account_id, conv_id),
        ):
            if r["message_id"] in revoked_ids:
                continue
            text = _format_body(r["kind"], r["body"], r["att_mime"], r["att_path"])
            _consider(cid, r["sent_at"], r["message_id"], r["sender_id"] == cid, text)

    # 2. 群聊：每个含目标商家的群走 messages_chronology 倒序取最新 30 条，
    #    并补充每个目标商家走 messages_sender 倒序的最新 5 条消息，合并后按时间判断窗口回复。
    if group_members:
        merchant_ids = {
            r[0]
            for r in conn.execute(
                "SELECT contact_id FROM contacts WHERE account_id=? AND role='merchant'",
                (account_id,),
            )
        }
        self_ids = {
            r[0]
            for r in conn.execute(
                "SELECT contact_id FROM contacts WHERE account_id=? AND is_self=1",
                (account_id,),
            )
        }
        by_room: dict[str, dict[str, sqlite3.Row]] = {}
        for room in group_members:
            room_map: dict[str, sqlite3.Row] = {}
            for r in conn.execute(
                """
                SELECT m.conversation_id, m.message_id, m.sender_id, m.sent_at,
                       m.kind, m.body, m.reply_to,
                       a.mime AS att_mime, a.local_path AS att_path
                FROM messages m
                LEFT JOIN attachments a
                  ON a.account_id = m.account_id AND a.message_id = m.message_id
                WHERE m.account_id = ? AND m.conversation_id = ?
                  AND m.kind NOT IN ('system', 'revoke')
                ORDER BY m.sent_at DESC, m.message_id DESC
                LIMIT 30
                """,
                (account_id, room),
            ):
                mid = r["message_id"]
                if mid not in revoked_ids and mid not in room_map:
                    room_map[mid] = r
            by_room[room] = room_map

        target_in_groups = {cid for members in group_members.values() for cid in members}
        for cid in target_in_groups:
            for r in conn.execute(
                """
                SELECT m.conversation_id, m.message_id, m.sender_id, m.sent_at,
                       m.kind, m.body, m.reply_to,
                       a.mime AS att_mime, a.local_path AS att_path
                FROM messages m
                LEFT JOIN attachments a
                  ON a.account_id = m.account_id AND a.message_id = m.message_id
                WHERE m.account_id = ? AND m.sender_id = ?
                  AND m.kind NOT IN ('system', 'revoke')
                ORDER BY m.sent_at DESC, m.message_id DESC
                LIMIT 5
                """,
                (account_id, cid),
            ):
                room = r["conversation_id"]
                mid = r["message_id"]
                if room in by_room and mid not in revoked_ids and mid not in by_room[room]:
                    by_room[room][mid] = r

        for room, room_map in by_room.items():
            if not room_map:
                continue
            rows = sorted(room_map.values(), key=lambda x: (x["sent_at"], x["message_id"]))
            for cid in group_members.get(room, []):
                kept_ids: set[str] = set()
                last_m_dt: datetime | None = None
                other_spoke = False
                for r in rows:
                    sender = r["sender_id"]
                    is_target = sender == cid
                    is_other_merchant = (sender in merchant_ids) and not is_target
                    sent_dt = _parse_iso(r["sent_at"])
                    if is_target:
                        include = True
                        last_m_dt = sent_dt
                        other_spoke = False
                    elif is_other_merchant:
                        other_spoke = True
                        include = False
                    elif sender in self_ids:
                        replied = r["reply_to"] in kept_ids
                        in_window = (
                            last_m_dt is not None
                            and sent_dt is not None
                            and not other_spoke
                            and 0 <= (sent_dt - last_m_dt).total_seconds() <= GROUP_REPLY_WINDOW_SECONDS
                        )
                        include = replied or in_window
                    else:
                        include = False
                    if not include:
                        continue
                    text = _format_body(r["kind"], r["body"], r["att_mime"], r["att_path"])
                    if not text:
                        continue
                    kept_ids.add(r["message_id"])
                    _consider(cid, r["sent_at"], r["message_id"], is_target, text)

    signals: dict[str, MerchantSignal] = {}
    for cid in contact_ids:
        item = best.get(cid)
        if not item:
            signals[cid] = MerchantSignal(last_message_at=None, awaiting_reply=False, silent_hours=None)
            continue
        sent_at, _mid, is_target, text = item
        silent_hours: float | None = None
        if dt := _parse_iso(sent_at):
            silent_hours = round(max(0.0, (ref_now - dt).total_seconds()) / 3600, 1)
        awaiting = bool(is_target and not is_closing_ack(text))
        signals[cid] = MerchantSignal(
            last_message_at=sent_at,
            awaiting_reply=awaiting,
            silent_hours=silent_hours,
        )
    return signals
