"""Direct-communication (`直接沟通`) discovery across private chats and docking groups.

A contact has direct communication with `is_self` iff at least one holds:
1) Real Private Chat: `kind = 'private'` with >= 1 non-system message, OR an active non-`metadata_candidate`
   private session with a friend-verification notice. (Synthetic 0-message `metadata_candidate` rooms
   created for every group member are strictly excluded.)
2) Small Docking Group (`<= 15` members, e.g., platform colleague / buyer-pulled 3-party group):
   The group has actual messages AND (`is_self` participated / was `@mentioned`, OR a `platform`/`provider`
   colleague spoke, OR group title/messages match cross-border head-haul hints), AND the contact
   either spoke in that group OR was `@mentioned` in that group.
3) Explicit Direct Interaction in Any Group (even 200+ member large groups):
   Direct quote-reply (`reply_to`) between `is_self` and the contact, OR explicit `@mention` between
   `is_self` and the contact.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
import sqlite3

SMALL_DOCKING_GROUP_MAX_MEMBERS = 15

FRIEND_VERIFY_SYSTEM_RE = re.compile(
    r"(?:通过了你的(?:好友|朋友)验证|你已添加了|对方通过了你的|现在我们可以开始聊天了|以上是打招呼的内容)",
    re.IGNORECASE,
)

DOCKING_GROUP_HINT_RE = re.compile(
    r"(?:欧区|欧洲|半托|全托|头程|备货|海运|班列|卡航|海卡|海派|铁派|铁路|报价|运费|时效|清关|海外仓|入仓|发货|跨境|EU-FH|对接|拉群)",
    re.IGNORECASE,
)

_ASCII_NAME_RE = re.compile(r"^[\x00-\x7F]+$")


@dataclass
class DirectCommProfile:
    contact_id: str
    last_activity_at: str = ""
    has_real_private_chat: bool = False
    private_human_msg_count: int = 0
    has_group_direct_comm: bool = False
    interaction_snippets: list[str] = field(default_factory=list)

    def touch(self, sent_at: str | None) -> None:
        if sent_at and sent_at > self.last_activity_at:
            self.last_activity_at = sent_at

    def add_snippet(self, snippet: str) -> None:
        cleaned = snippet.strip()
        if cleaned and cleaned not in self.interaction_snippets and len(self.interaction_snippets) < 4:
            self.interaction_snippets.append(cleaned)


def _compile_mention_pattern(name: str) -> re.Pattern[str] | None:
    cleaned = (name or "").strip()
    if not cleaned:
        return None
    escaped = re.escape(cleaned)
    # Prevent email addresses like test@L.com from matching `@L`
    if _ASCII_NAME_RE.match(cleaned):
        return re.compile(rf"(?<![A-Za-z0-9._%+-])@{escaped}(?=$|[\s\u2005,，。！!？?：:；;、）)】\]])")
    return re.compile(rf"(?<![A-Za-z0-9._%+-])@{escaped}")


def _body_mentions_any(body: str, patterns: list[re.Pattern[str]]) -> bool:
    if not body or "@" not in body or not patterns:
        return False
    return any(p.search(body) is not None for p in patterns)


def collect_direct_communications(
    conn: sqlite3.Connection,
    account_id: str,
) -> dict[str, DirectCommProfile]:
    """Batch-discover all active non-self contacts who have real direct communication with `is_self`."""
    self_ids: set[str] = set()
    self_names: set[str] = set()
    active_cids: set[str] = set()
    role_by_cid: dict[str, str] = {}
    display_by_cid: dict[str, str] = {}
    aliases_by_cid: dict[str, set[str]] = {}

    acc_row = conn.execute(
        "SELECT COALESCE(display_name, '') FROM accounts WHERE account_id = ?",
        (account_id,),
    ).fetchone()
    if acc_row and acc_row[0].strip():
        self_names.add(acc_row[0].strip())

    for r in conn.execute(
        """
        SELECT contact_id, is_self, identity_state, COALESCE(role, 'unknown') AS role,
               COALESCE(trim(custom_remark), '') AS custom_remark,
               COALESCE(trim(remark), '') AS remark,
               COALESCE(trim(nickname), '') AS nickname
        FROM contacts
        WHERE account_id = ?
        """,
        (account_id,),
    ):
        cid = r["contact_id"]
        custom_rem = r["custom_remark"]
        rem = r["remark"]
        nick = r["nickname"]
        disp = custom_rem or rem or nick or cid
        display_by_cid[cid] = disp
        role_by_cid[cid] = r["role"]
        if r["is_self"]:
            self_ids.add(cid)
            if rem:
                self_names.add(rem)
            if nick:
                self_names.add(nick)
        elif r["identity_state"] == "active":
            active_cids.add(cid)
            names = aliases_by_cid.setdefault(cid, set())
            if rem:
                names.add(rem)
            if nick:
                names.add(nick)

    # Also load current in-group display names from contact_names if present
    room_aliases: dict[tuple[str, str], set[str]] = {}
    try:
        for r in conn.execute(
            """
            SELECT contact_id, COALESCE(conversation_id, '') AS conv_id, COALESCE(trim(value), '') AS val
            FROM contact_names
            WHERE account_id = ? AND current = 1 AND value IS NOT NULL AND trim(value) != ''
            """,
            (account_id,),
        ):
            cid, conv_id, val = r["contact_id"], r["conv_id"], r["val"]
            if cid in self_ids:
                self_names.add(val)
            elif cid in active_cids:
                if conv_id:
                    room_aliases.setdefault((conv_id, cid), set()).add(val)
                else:
                    aliases_by_cid.setdefault(cid, set()).add(val)
    except sqlite3.OperationalError:
        pass

    self_patterns = [p for n in self_names if (p := _compile_mention_pattern(n)) is not None]
    base_patterns_by_cid: dict[str, list[re.Pattern[str]]] = {
        cid: [p for n in names if (p := _compile_mention_pattern(n)) is not None]
        for cid, names in aliases_by_cid.items()
    }

    def _patterns_for_member(conv_id: str, cid: str) -> list[re.Pattern[str]]:
        pats = list(base_patterns_by_cid.get(cid, ()))
        for extra in room_aliases.get((conv_id, cid), ()):
            if (p := _compile_mention_pattern(extra)) is not None:
                pats.append(p)
        return pats

    profiles: dict[str, DirectCommProfile] = {}

    def _ensure_profile(cid: str) -> DirectCommProfile:
        prof = profiles.get(cid)
        if prof is None:
            prof = DirectCommProfile(contact_id=cid)
            profiles[cid] = prof
        return prof

    # --- 1. Real Private Conversations (ONLY rooms that actually have >= 1 non-revoke message) ---
    priv_convs = conn.execute(
        """
        SELECT DISTINCT conv.conversation_id, COALESCE(conv.provenance, '') AS provenance
        FROM conversations conv
        JOIN messages m
          ON m.account_id = conv.account_id AND m.conversation_id = conv.conversation_id
        WHERE conv.account_id = ?
          AND conv.kind = 'private'
          AND m.kind != 'revoke'
        """,
        (account_id,),
    ).fetchall()

    for pr in priv_convs:
        conv_id = pr["conversation_id"]
        provenance = pr["provenance"]
        peer_cid: str | None = conv_id if conv_id in active_cids else None
        if peer_cid is None:
            mem_row = conn.execute(
                """
                SELECT contact_id FROM members
                WHERE account_id = ? AND conversation_id = ?
                """,
                (account_id, conv_id),
            ).fetchall()
            for mr in mem_row:
                if mr[0] in active_cids:
                    peer_cid = mr[0]
                    break
        if peer_cid is None:
            continue

        msg_rows = conn.execute(
            """
            SELECT sender_id, sent_at, kind, COALESCE(body, '') AS body
            FROM messages
            WHERE account_id = ? AND conversation_id = ? AND kind != 'revoke'
            ORDER BY sent_at DESC, message_id DESC
            LIMIT 8
            """,
            (account_id, conv_id),
        ).fetchall()
        if not msg_rows:
            continue

        human_rows = [m for m in msg_rows if m["kind"] != "system"]
        sys_rows = [m for m in msg_rows if m["kind"] == "system"]

        if human_rows:
            cnt_row = conn.execute(
                """
                SELECT COUNT(*) FROM messages
                WHERE account_id = ? AND conversation_id = ? AND kind NOT IN ('system', 'revoke')
                """,
                (account_id, conv_id),
            ).fetchone()
            prof = _ensure_profile(peer_cid)
            prof.has_real_private_chat = True
            prof.private_human_msg_count = max(prof.private_human_msg_count, int(cnt_row[0] if cnt_row else len(human_rows)))
            prof.touch(human_rows[0]["sent_at"])
            for m in reversed(human_rows[:3]):
                who = "我方" if (m["sender_id"] in self_ids) else display_by_cid.get(peer_cid, "对方")
                txt = m["body"].strip().replace("\n", " ") or f"[{m['kind']}消息]"
                prof.add_snippet(f"[私聊] {who}: {txt[:80]}")
        elif provenance != "metadata_candidate" and any(
            FRIEND_VERIFY_SYSTEM_RE.search(m["body"] or "") for m in sys_rows
        ):
            prof = _ensure_profile(peer_cid)
            prof.has_real_private_chat = True
            prof.touch(sys_rows[0]["sent_at"])
            txt = (sys_rows[0]["body"] or "").strip().replace("\n", " ")
            if txt:
                prof.add_snippet(f"[私聊] 系统: {txt[:80]}")

    # --- 2. Group Conversations (Small Docking Groups <= 15 + Explicit @mention / reply_to in Any Group) ---
    group_convs = conn.execute(
        """
        SELECT DISTINCT conv.conversation_id, COALESCE(conv.title, '') AS title
        FROM conversations conv
        JOIN messages m
          ON m.account_id = conv.account_id AND m.conversation_id = conv.conversation_id
        WHERE conv.account_id = ?
          AND conv.kind = 'group'
          AND m.kind NOT IN ('system', 'revoke')
        """,
        (account_id,),
    ).fetchall()

    if not group_convs:
        return profiles

    members_by_group: dict[str, set[str]] = {}
    for gid, cid in conn.execute(
        """
        SELECT s.conversation_id, s.contact_id
        FROM members s
        JOIN conversations conv
          ON conv.account_id = s.account_id AND conv.conversation_id = s.conversation_id
        WHERE s.account_id = ? AND conv.kind = 'group'
        """,
        (account_id,),
    ):
        members_by_group.setdefault(gid, set()).add(cid)

    sender_counts_by_group: dict[str, int] = dict(
        conn.execute(
            """
            SELECT m.conversation_id, COUNT(DISTINCT m.sender_id)
            FROM messages m
            JOIN conversations conv
              ON conv.account_id = m.account_id AND conv.conversation_id = m.conversation_id
            WHERE m.account_id = ? AND conv.kind = 'group' AND m.sender_id IS NOT NULL
            GROUP BY m.conversation_id
            """,
            (account_id,),
        ).fetchall()
    )

    for gr in group_convs:
        gid = gr["conversation_id"]
        gtitle = gr["title"].strip() or "对接群"
        room_members = members_by_group.get(gid, set())
        effective_size = max(len(room_members), sender_counts_by_group.get(gid, 0))

        if 1 <= effective_size <= SMALL_DOCKING_GROUP_MAX_MEMBERS:
            recent_msgs = conn.execute(
                """
                SELECT message_id, sender_id, sent_at, kind, COALESCE(body, '') AS body
                FROM messages
                WHERE account_id = ? AND conversation_id = ? AND kind NOT IN ('system', 'revoke')
                ORDER BY sent_at DESC, message_id DESC
                LIMIT 40
                """,
                (account_id, gid),
            ).fetchall()
            if not recent_msgs:
                continue

            self_spoke = any(m["sender_id"] in self_ids for m in recent_msgs)
            self_mentioned = any(_body_mentions_any(m["body"], self_patterns) for m in recent_msgs)
            colleague_spoke = any(
                role_by_cid.get(m["sender_id"] or "") in {"platform", "provider"} for m in recent_msgs
            )
            business_hint = bool(DOCKING_GROUP_HINT_RE.search(gtitle)) or any(
                DOCKING_GROUP_HINT_RE.search(m["body"] or "") for m in recent_msgs
            )

            if self_spoke or self_mentioned or colleague_spoke or business_hint:
                chron = list(reversed(recent_msgs))
                group_context_lines: list[str] = []
                for m in chron[-4:]:
                    sid = m["sender_id"] or ""
                    who = "我方" if sid in self_ids else display_by_cid.get(sid, "群成员")
                    txt = (m["body"] or "").strip().replace("\n", " ") or f"[{m['kind']}消息]"
                    group_context_lines.append(f"[群:{gtitle[:24]}] {who}: {txt[:80]}")

                # Candidate contacts in this small docking group: anyone who spoke OR was @mentioned
                candidate_members = (room_members | {m["sender_id"] for m in recent_msgs if m["sender_id"]}) & active_cids
                latest_by_sender: dict[str, str] = {}
                for m in recent_msgs:
                    sid = m["sender_id"]
                    if sid and sid not in latest_by_sender:
                        latest_by_sender[sid] = m["sent_at"]

                for cid in candidate_members:
                    spoke_at = latest_by_sender.get(cid)
                    mentioned_at: str | None = None
                    if not spoke_at:
                        pats = _patterns_for_member(gid, cid)
                        if pats:
                            for m in recent_msgs:
                                if _body_mentions_any(m["body"], pats):
                                    mentioned_at = m["sent_at"]
                                    break
                    if spoke_at or mentioned_at:
                        prof = _ensure_profile(cid)
                        prof.has_group_direct_comm = True
                        prof.touch(spoke_at or mentioned_at)
                        for line in group_context_lines:
                            prof.add_snippet(line)

        # --- Explicit Direct Interaction in ANY Group (including > 15 large groups) ---
        # G1: Direct quote-reply (reply_to) between is_self and contact
        if self_ids:
            self_ph = ",".join("?" for _ in self_ids)
            reply_rows = conn.execute(
                f"""
                SELECT
                    m1.sender_id AS s1, m1.sent_at AS t1, COALESCE(m1.body, '') AS b1,
                    m2.sender_id AS s2, m2.sent_at AS t2, COALESCE(m2.body, '') AS b2
                FROM messages m1
                JOIN messages m2
                  ON m2.account_id = m1.account_id AND m2.message_id = m1.reply_to
                WHERE m1.account_id = ?
                  AND m1.conversation_id = ?
                  AND m1.reply_to IS NOT NULL
                  AND m1.kind != 'revoke' AND m2.kind != 'revoke'
                  AND (m1.sender_id IN ({self_ph}) OR m2.sender_id IN ({self_ph}))
                ORDER BY m1.sent_at DESC
                LIMIT 30
                """,
                [account_id, gid, *self_ids, *self_ids],
            ).fetchall()
            for rr in reply_rows:
                s1, s2 = rr["s1"] or "", rr["s2"] or ""
                if (s1 in self_ids) == (s2 in self_ids):
                    continue
                peer = s2 if (s1 in self_ids) else s1
                if peer not in active_cids:
                    continue
                prof = _ensure_profile(peer)
                prof.has_group_direct_comm = True
                prof.touch(rr["t1"])
                w2 = "我方" if s2 in self_ids else display_by_cid.get(s2, "对方")
                w1 = "我方" if s1 in self_ids else display_by_cid.get(s1, "对方")
                prof.add_snippet(
                    f"[群:{gtitle[:20]} 引用互动] {w2}: {rr['b2'].strip()[:45]} -> {w1}: {rr['b1'].strip()[:45]}"
                )

        # G2: Explicit @mention between is_self and contact in group messages containing '@'
        at_rows = conn.execute(
            """
            SELECT sender_id, sent_at, COALESCE(body, '') AS body
            FROM messages
            WHERE account_id = ?
              AND conversation_id = ?
              AND kind IN ('text', 'quote')
              AND body LIKE '%@%'
            ORDER BY sent_at DESC
            LIMIT 60
            """,
            (account_id, gid),
        ).fetchall()
        if at_rows:
            active_room_cids = (room_members & active_cids) if room_members else active_cids
            for ar in at_rows:
                sid = ar["sender_id"] or ""
                body = ar["body"]
                if sid in self_ids:
                    for cid in active_room_cids:
                        pats = _patterns_for_member(gid, cid)
                        if _body_mentions_any(body, pats):
                            prof = _ensure_profile(cid)
                            prof.has_group_direct_comm = True
                            prof.touch(ar["sent_at"])
                            prof.add_snippet(f"[群:{gtitle[:20]}] 我方: {body.strip().replace(chr(10), ' ')[:80]}")
                elif sid in active_cids and _body_mentions_any(body, self_patterns):
                    prof = _ensure_profile(sid)
                    prof.has_group_direct_comm = True
                    prof.touch(ar["sent_at"])
                    who = display_by_cid.get(sid, "对方")
                    prof.add_snippet(f"[群:{gtitle[:20]}] {who}: {body.strip().replace(chr(10), ' ')[:80]}")

    return profiles
