"""v2 上下文加载器：私聊全取 + 单商专群全量带入服务商/平台同事回复（含跨夜）+ 多商大群防串台 + 私聊/群聊待回信号拆分。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
import re
import sqlite3

from ..contacts.classifier import is_bot_name
from ..contacts.conversations import CONTACT_CONVERSATIONS_SQL, conversation_params
from ..contacts.names import fallback_group_titles
from ..source.contracts import ContactKey
from .company_links import (
    load_company_link_maps,
    resolve_cluster_conversations,
    resolve_company_cluster_ids,
)

# 多商家共用大群（>=2 位商家）内的回复窗口（4 小时），单商家专群不受此时间窗限制
GROUP_REPLY_WINDOW_SECONDS = 14400

# 明显属于尾程/面单机器播报的发货后杂项（群内服务商自动通知过滤）
POST_SHIPMENT_PROVIDER_NOISE_RE = re.compile(
    r"(?:尾程退件|退件面单|面单已处理|面单已生成)",
    re.IGNORECASE,
)

# 商家最后一句只是礼貌收尾/确认词时，不判定为“待回复”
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
    sender_label: str  # "商家" | "我方" | "服务商" | "平台同事" | "同事/服务方"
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


def _count_merchants_by_group(conn: sqlite3.Connection, account_id: str, group_ids: set[str]) -> dict[str, int]:
    """统计每个群聊中已知 role='merchant' 的独立商家主体数（同公司关联联系人归并为 1 家），用于区分单商专群与多商大群。"""
    if not group_ids:
        return {}
    member_to_primary, _ = load_company_link_maps(conn, account_id)
    placeholders = ",".join("?" for _ in group_ids)
    merchants_per_room: dict[str, set[str]] = {gid: set() for gid in group_ids}
    for room, cid in conn.execute(
        f"""
        SELECT s.conversation_id, s.contact_id
        FROM members s
        JOIN contacts c
          ON c.account_id = s.account_id AND c.contact_id = s.contact_id
        WHERE s.account_id = ?
          AND s.conversation_id IN ({placeholders})
          AND c.role = 'merchant' AND c.is_self = 0
        """,
        [account_id, *group_ids],
    ):
        merchants_per_room.setdefault(room, set()).add(member_to_primary.get(cid, cid))

    for room, cid in conn.execute(
        f"""
        SELECT DISTINCT m.conversation_id, m.sender_id
        FROM messages m
        JOIN contacts c
          ON c.account_id = m.account_id AND c.contact_id = m.sender_id
        WHERE m.account_id = ?
          AND m.conversation_id IN ({placeholders})
          AND c.role = 'merchant' AND c.is_self = 0
        """,
        [account_id, *group_ids],
    ):
        if cid:
            merchants_per_room.setdefault(room, set()).add(member_to_primary.get(cid, cid))
    return {room: len(cids) for room, cids in merchants_per_room.items()}


def load_merchant_context(
    conn: sqlite3.Connection,
    key: ContactKey,
    *,
    limit: int = 80,
    now: datetime | None = None,
    include_provider_freight: bool = True,
) -> MerchantContext:
    """加载单个商家近期有效沟通（专群完整保留服务商与平台同事跨夜回复，多商大群防串台）。"""
    primary_id, cluster_ids = resolve_company_cluster_ids(conn, key.account_id, key.contact_id)
    cluster_set = set(cluster_ids)
    contact = conn.execute(
        "SELECT COALESCE(NULLIF(trim(custom_remark),''), NULLIF(trim(remark),''), NULLIF(trim(nickname),''), contact_id) "
        "FROM contacts WHERE account_id=? AND contact_id=?",
        (key.account_id, primary_id),
    ).fetchone()
    merchant_name = contact[0] if contact else primary_id

    conv_ids = sorted(resolve_cluster_conversations(conn, key.account_id, cluster_ids))
    if conv_ids:
        conv_ph = ",".join("?" for _ in conv_ids)
        rows = conn.execute(
            f"""
            SELECT
                m.message_id, m.conversation_id, m.sender_id, m.sent_at,
                m.kind, m.body, m.reply_to,
                conv.kind AS room_kind, COALESCE(conv.title, '') AS room_title,
                COALESCE(c.is_self, 0) AS is_self,
                COALESCE(c.role, 'unknown') AS sender_role,
                COALESCE(NULLIF(trim(c.custom_remark),''), NULLIF(trim(c.remark),''), NULLIF(trim(c.nickname),''), '') AS sender_name,
                a.mime AS att_mime, a.local_path AS att_path
            FROM messages m
            JOIN conversations conv
              ON conv.account_id = m.account_id AND conv.conversation_id = m.conversation_id
            LEFT JOIN contacts c
              ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            LEFT JOIN attachments a
              ON a.account_id = m.account_id AND a.message_id = m.message_id
            WHERE m.account_id = ?
              AND m.conversation_id IN ({conv_ph})
              AND m.kind != 'system'
            ORDER BY m.sent_at ASC, m.message_id ASC
            """,
            [key.account_id, *conv_ids],
        ).fetchall()
    else:
        rows = []

    group_ids = {r["conversation_id"] for r in rows if r["room_kind"] == "group"}
    merchant_count_by_room = _count_merchants_by_group(conn, key.account_id, group_ids)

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
        is_target_merchant = (r["sender_id"] in cluster_set)
        is_self = bool(r["is_self"])
        sender_role = r["sender_role"]
        is_other_merchant = (sender_role == "merchant") and not is_target_merchant
        sent_dt = _parse_iso(r["sent_at"])

        if not is_target_merchant and not is_self and is_bot_name(r["sender_name"]):
            continue

        text = _format_body(r["kind"], r["body"], r["att_mime"], r["att_path"])
        if not text:
            continue

        is_dedicated_group = merchant_count_by_room.get(room, 0) <= 1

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
            if is_dedicated_group:
                include = True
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
        elif include_provider_freight and sender_role in {"provider", "platform"}:
            if POST_SHIPMENT_PROVIDER_NOISE_RE.search(text):
                include = False
            elif is_dedicated_group:
                include = True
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
        else:
            # 群聊中其他 unknown 发言一律隔离，避免串台
            include = False

        if not include:
            continue

        kept_ids_by_room.setdefault(room, set()).add(mid)
        if is_target_merchant:
            label = f"商家({r['sender_name']})" if (len(cluster_set) > 1 and r["sender_name"]) else "商家"
        elif is_self:
            label = "我方"
        elif sender_role == "provider":
            label = "服务商"
        elif sender_role == "platform":
            label = "平台同事"
        else:
            label = "同事/服务方"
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

    awaiting = bool(last and last.sender_label.startswith("商家") and not is_closing_ack(last.text))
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
    private_awaiting_reply: bool = False


def batch_merchant_signals(
    conn: sqlite3.Connection,
    account_id: str,
    contact_ids: set[str],
    *,
    now: datetime | None = None,
) -> dict[str, MerchantSignal]:
    """批量计算多个商家的最近互动时间、总待回与私聊待回信号。"""
    if not contact_ids:
        return {}

    ref_now = now or datetime.now(timezone.utc)
    member_to_primary, primary_to_members = load_company_link_maps(conn, account_id)
    expanded_ids: set[str] = set(contact_ids)
    cluster_by_owner: dict[str, set[str]] = {}
    for cid in contact_ids:
        owner = member_to_primary.get(cid, cid)
        cluster = {owner, *primary_to_members.get(owner, [])}
        cluster_by_owner[cid] = cluster if cid == owner else {cid}
        if cid == owner:
            expanded_ids |= cluster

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
        if cid not in expanded_ids:
            continue
        owner_cid = member_to_primary.get(cid, cid) if cid not in contact_ids else cid
        if owner_cid not in contact_ids:
            continue
        if r["kind"] == "private":
            private_rooms.append((r["conversation_id"], owner_cid))
        elif r["kind"] == "group":
            owners_in_room = group_members.setdefault(r["conversation_id"], [])
            if owner_cid not in owners_in_room:
                owners_in_room.append(owner_cid)

    # 同时兼容私聊会话 conversation_id == contact_id 但尚未写入 members 的场景
    seen_priv = {(conv_id, ocid) for conv_id, ocid in private_rooms}
    for r in conn.execute(
        "SELECT conversation_id FROM conversations WHERE account_id=? AND kind='private'",
        (account_id,),
    ):
        cid = r["conversation_id"]
        if cid not in expanded_ids:
            continue
        owner_cid = member_to_primary.get(cid, cid) if cid not in contact_ids else cid
        if owner_cid in contact_ids and (cid, owner_cid) not in seen_priv:
            private_rooms.append((cid, owner_cid))
            seen_priv.add((cid, owner_cid))

    best: dict[str, tuple[str, str, bool, str]] = {}
    private_best: dict[str, tuple[str, str, bool, str]] = {}

    def _consider(cid: str, sent_at: str, mid: str, is_target: bool, text: str, *, is_private: bool = False) -> None:
        if not text:
            return
        cur = best.get(cid)
        if cur is None or (sent_at, mid) > (cur[0], cur[1]):
            best[cid] = (sent_at, mid, is_target, text)
        if is_private:
            pcur = private_best.get(cid)
            if pcur is None or (sent_at, mid) > (pcur[0], pcur[1]):
                private_best[cid] = (sent_at, mid, is_target, text)

    # 1. 私聊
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
            owner_cluster = cluster_by_owner.get(cid, {cid})
            _consider(cid, r["sent_at"], r["message_id"], r["sender_id"] in owner_cluster, text, is_private=True)

    # 2. 群聊
    if group_members:
        merchant_count_by_room = _count_merchants_by_group(conn, account_id, set(group_members.keys()))
        merchant_ids: set[str] = set()
        responder_ids: set[str] = set()
        bot_ids: set[str] = set()
        for r in conn.execute(
            """
            SELECT contact_id, is_self, role,
                   COALESCE(NULLIF(trim(remark),''), NULLIF(trim(nickname),''), '') AS display_name
            FROM contacts
            WHERE account_id = ?
            """,
            (account_id,),
        ):
            cid = r["contact_id"]
            if r["is_self"]:
                responder_ids.add(cid)
            elif is_bot_name(r["display_name"]):
                bot_ids.add(cid)
            elif r["role"] == "merchant":
                merchant_ids.add(cid)
            elif r["role"] in {"provider", "platform"}:
                responder_ids.add(cid)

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

        target_in_groups = {
            mcid
            for members in group_members.values()
            for ocid in members
            for mcid in cluster_by_owner.get(ocid, {ocid})
        }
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
            is_dedicated_group = merchant_count_by_room.get(room, 0) <= 1
            rows = sorted(room_map.values(), key=lambda x: (x["sent_at"], x["message_id"]))
            for cid in group_members.get(room, []):
                owner_cluster = cluster_by_owner.get(cid, {cid})
                kept_ids: set[str] = set()
                last_m_dt: datetime | None = None
                other_spoke = False
                for r in rows:
                    sender = r["sender_id"]
                    if sender in bot_ids and sender not in owner_cluster:
                        continue
                    text = _format_body(r["kind"], r["body"], r["att_mime"], r["att_path"])
                    if not text:
                        continue
                    is_target = sender in owner_cluster
                    is_other_merchant = (sender in merchant_ids) and not is_target
                    sent_dt = _parse_iso(r["sent_at"])
                    if is_target:
                        include = True
                        last_m_dt = sent_dt
                        other_spoke = False
                    elif is_other_merchant:
                        other_spoke = True
                        include = False
                    elif sender in responder_ids:
                        if POST_SHIPMENT_PROVIDER_NOISE_RE.search(text):
                            include = False
                        elif is_dedicated_group:
                            include = True
                        else:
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
                    kept_ids.add(r["message_id"])
                    _consider(cid, r["sent_at"], r["message_id"], is_target, text, is_private=False)

    signals: dict[str, MerchantSignal] = {}
    for cid in contact_ids:
        item = best.get(cid)
        p_item = private_best.get(cid)
        priv_awaiting = bool(p_item and p_item[2] and not is_closing_ack(p_item[3]))
        if not item:
            signals[cid] = MerchantSignal(
                last_message_at=None,
                awaiting_reply=False,
                silent_hours=None,
                private_awaiting_reply=False,
            )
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
            private_awaiting_reply=priv_awaiting,
        )
    return signals
