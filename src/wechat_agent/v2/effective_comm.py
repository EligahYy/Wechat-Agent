"""Unified Effective-Communication (`有效沟通`) admission across all private and group conversations.

Replaces the legacy `direct_comm` (`<=15` group size / `@mention` restriction) with a clean,
full-scope rule:
- Any contact who participates in substantive business/normal messages in ANY private chat or
  ANY group chat (regardless of group member count or whether `@is_self` was used) enters
  full analysis and directory scope.
- Only two categories of invalid noise are filtered out:
  1) Zero-message lurkers (`完全潜水`, including synthetic `metadata_candidate` 0-msg stubs);
  2) Contacts/conversations whose ONLY messages are friend-verification notices, stickers/emojis,
     pure punctuation, or standalone social greetings/acks (`仅有打招呼表情等无效沟通`).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import re
import sqlite3

FRIEND_VERIFY_BOILERPLATE_RE = re.compile(
    r"(?:通过了你的(?:好友|朋友)验证|你已添加了|对方通过了你的|现在我们可以开始聊天了|以上是打招呼的内容|我是群聊.{1,40}?的.{1,24}|请求添加你为朋友)",
    re.IGNORECASE,
)

STICKER_OR_PAT_RE = re.compile(
    r"(?:\[(?:表情|动画表情|微信表情|Sticker|Emoji)\]|拍了拍[^\s，。！？,.!?]*)",
    re.IGNORECASE,
)

EMOJI_AND_PUNCT_RE = re.compile(
    r"[\s\W_，。！？、；：“”‘’（）【】《》·~～!?,.;:'\"()\[\]{}<>/\\|+\-*=@#$%^&`~"
    r"\U00010000-\U0010ffff\u2600-\u27bf\ufe00-\ufe0f\u200b-\u200f]+",
    re.UNICODE,
)

BUSINESS_SIGNAL_RE = re.compile(
    r"(?:EU-FH|SHOP|箱|件|托|方|cbm|kg|公斤|吨|货|品|仓|海运|卡航|班列|铁路|空派|空运|海卡|海派|铁派|"
    r"头程|半托|全托|备货|报价|价格|多少钱|运费|时效|清关|包税|自税|递延|英国|德国|法国|意大利|西班牙|波兰|欧洲|欧区|"
    r"义乌|深圳|广州|东莞|宁波|上海|入仓|截单|装柜|开船|发车|航班|提单|箱单|发票|店铺|主体|链接|合同|账单|结算)",
    re.IGNORECASE,
)

TRIVIAL_GREETING_CORE_RE = re.compile(
    r"^(?:你好|您好|哈喽|嗨|大家好|各位好|老板好|早|早上好|早安|上午好|中午好|下午好|晚上好|晚安|"
    r"hi|hello|hey|在吗|在不在|在么|方便吗|请问在吗|"
    r"收到|好的|好哒|好滴|好嘞|好|行|可以|没问题|明白|了解|知道了|ok|okay|"
    r"嗯+|哦+|噢+|额+|哈哈+|嘿嘿+|呵呵+|"
    r"谢谢|多谢|感谢|辛苦|辛苦了|辛苦啦|不客气|没事|客气了|"
    r"新年快乐|春节快乐|元旦快乐|中秋快乐|端午安康|端午快乐|国庆快乐|节日快乐|周末愉快|"
    r"啊|呀|哦|呢|哈|啦|嘛|吧|哟|喔|总|老板|哥|姐|美女|帅哥|老师|客服)+$",
    re.IGNORECASE,
)

PURE_NUMERIC_NOISE_RE = re.compile(r"^(?:\d{1,2}|111+|666+|888+|999+)$")

SUBSTANTIVE_MEDIA_KINDS = ("image", "file", "voice", "video", "link", "app")

HEAD_HAUL_LOGISTICS_RE = re.compile(
    r"(?:头程|海运|班列|铁路|铁派|卡航|卡派|空派|空运|海卡|海派|整柜|拼柜|拼箱"
    r"|清关|报关|包税|自税|递延|提货|交仓|入仓|截单|装柜|开船|船期|航班|箱单|提单"
    r"|运费|运价|物流门户|EU-FH"
    r"|\d+(?:\.\d+)?\s*(?:箱|托|托盘|方|立方|cbm|kg|公斤|吨|柜)\b"
    r"|\d+(?:\.\d+)?\s*(?:/|\+|元/)\s*(?:kg|cbm|方|公斤))",
    re.IGNORECASE,
)

BUYER_MERCHANDISING_RE = re.compile(
    r"(?:(?:货品\s*)?(?:sku|spu|skc)\s*id\b"
    r"|参考链接|竞品链接|同款链接|外站链接|比价链接"
    r"|https?://(?:www\.)?(?:amazon\.(?:de|fr|co\.uk|it|es|nl|pl|se|be|com|ca|co\.jp)|ebay\.[a-z.]+|otto\.de|kaufland\.de|cdiscount\.com|allegro\.pl)/"
    r"|买手(?:核价|审版|选品|招商)|申报价|供货价|前台售价|核价通过|核价驳回"
    r"|开站点|上链接|上架审核|活动提报|秒杀提报|欧代|英代"
    r"|(?:站点名称.*(?:德国站|法国站|英国站|意大利站|西班牙站)))",
    re.IGNORECASE,
)

BUYER_TODO_HALLUCINATION_RE = re.compile(
    r"(?:参考链接|竞品链接|同款链接|(?:sku|spu|skc)\s*id|买手(?:核价|选品|审版)|类目多站点|上链接|上架审核|开站点|活动提报|申报价|供货价)",
    re.IGNORECASE,
)

EXPLICIT_MERCHANT_REMARK_RE = re.compile(
    r"^(?:商家|卖家|客户)\s*[-_：:|｜\s]\s*\S+",
    re.IGNORECASE,
)


def has_explicit_merchant_remark(*names: str | None) -> bool:
    """Return True when an operator remark/nickname explicitly tags a contact with `商家-...` / `卖家-...`."""
    for nm in names:
        s = (nm or "").strip()
        if s and EXPLICIT_MERCHANT_REMARK_RE.search(s):
            return True
    return False


def is_buyer_merchandising_only_message(body: str | None) -> bool:
    """Return True when a message is pure Temu Buyer / Category Merchandising operations
    (e.g. SKU IDs, Amazon reference links, retail price audits, station listing) with ZERO head-haul logistics content.
    """
    raw = (body or "").strip()
    if not raw:
        return False
    if HEAD_HAUL_LOGISTICS_RE.search(raw):
        return False
    return bool(BUYER_MERCHANDISING_RE.search(raw))


PROVIDER_PAYMENT_DUNNING_RE = re.compile(
    r"(?:催款|催缴(?:运费|货款|款项|账单)|催付(?:运费|货款|款项|账单)|催促?(?:商家|客户)?.{0,10}(?:付(?:款|运费|费)|支付|结清|打款)"
    r"|支付(?:货运款|运费|货款|尾款|账单)|(?:运费|货运款|物流费|账单).{0,10}(?:未付|待付|催收|催缴|打款|水单|付款审核|付款进度))",
    re.IGNORECASE,
)

PROVIDER_PROMISED_QUOTE_RE = re.compile(
    r"(?:稍等|核实|核价|查一下|查下|问下|算一下|确认下(?:价格|运价|舱位|时效)|晚点报|马上报)",
    re.IGNORECASE,
)


def is_buyer_merchandising_todo(
    title: str | None,
    reason: str | None = "",
    evidence_body: str | None = "",
) -> bool:
    """Return True if an AI-proposed todo is tracking buyer/category merchandising work (or force-fitting
    a pure buyer SKU/reference-link message into a fake head-haul quote todo).
    """
    blob = f"{title or ''} {reason or ''}".strip()
    if blob and BUYER_TODO_HALLUCINATION_RE.search(blob):
        return True
    if evidence_body and is_buyer_merchandising_only_message(evidence_body):
        return True
    return False


def is_provider_dunning_or_inverted_todo(
    title: str | None,
    reason: str | None = "",
    *,
    kind: str | None = "",
    evidence_body: str | None = "",
    evidence_sender_role: str | None = "",
) -> bool:
    """Return True when an AI-proposed todo either:
    1) Tracks post-shipment freight-fee dunning / invoice payment collection between 3PL provider & merchant finance; or
    2) Emits an inverted `chase_provider` ('催服务商...') todo whose evidence message was actually sent BY a confirmed
       `provider` nudging/chasing the merchant (without promising a pending quote).
    """
    t_str = (title or "").strip()
    r_str = (reason or "").strip()
    ev_str = (evidence_body or "").strip()
    role_str = (evidence_sender_role or "").strip().lower()
    k_str = (kind or "").strip().lower()

    if PROVIDER_PAYMENT_DUNNING_RE.search(f"{t_str} {r_str}"):
        return True
    if role_str == "provider" and ev_str and PROVIDER_PAYMENT_DUNNING_RE.search(ev_str):
        return True
    if (k_str == "chase_provider" or t_str.startswith("催服务商")) and role_str == "provider":
        if not PROVIDER_PROMISED_QUOTE_RE.search(ev_str):
            return True
    return False


def is_friend_verify_only(body: str | None) -> bool:
    """Return True if text is pure WeChat friend-verification boilerplate without any business inquiry."""
    raw = (body or "").strip()
    if not raw:
        return False
    if BUSINESS_SIGNAL_RE.search(raw):
        return False
    return bool(FRIEND_VERIFY_BOILERPLATE_RE.search(raw))


def is_bare_visual_noise(body: str | None, kind: str = "text") -> bool:
    """Return True ONLY for empty, system/revoke, or pure `[表情]`/`拍了拍` lines.
    Used inside active business conversations so short verbal replies like '好' / '可以' stay intact!
    """
    if kind in ("system", "revoke", "emoji"):
        return True
    raw = (body or "").strip()
    if not raw:
        return kind not in SUBSTANTIVE_MEDIA_KINDS
    if raw == "[图片]" and kind != "image":
        return True
    stripped = STICKER_OR_PAT_RE.sub("", raw).strip()
    if not stripped:
        return True
    return False


def is_trivial_noise_message(body: str | None, kind: str = "text") -> bool:
    """Return True if a single message is non-substantive (system, empty, pure emoji/sticker,
    punctuation-only, friend-verification boilerplate, or standalone greeting/ack without business content).
    """
    if kind in ("system", "revoke", "emoji"):
        return True
    raw = (body or "").strip()
    if not raw:
        # Real binary/media attachments (image, file, voice, video, link, app) are substantive
        return kind not in SUBSTANTIVE_MEDIA_KINDS

    if raw in ("[表情]", "[动画表情]", "[微信表情]") or (raw == "[图片]" and kind != "image"):
        return True

    if BUSINESS_SIGNAL_RE.search(raw):
        return False

    if kind in SUBSTANTIVE_MEDIA_KINDS:
        return False

    if FRIEND_VERIFY_BOILERPLATE_RE.search(raw):
        return True

    without_stickers = STICKER_OR_PAT_RE.sub("", raw).strip()
    if not without_stickers:
        return True

    core = EMOJI_AND_PUNCT_RE.sub("", without_stickers)
    if not core:
        return True

    if PURE_NUMERIC_NOISE_RE.fullmatch(core):
        return True

    if len(core) <= 18 and TRIVIAL_GREETING_CORE_RE.fullmatch(core):
        return True

    return False


@dataclass
class EffectiveCommProfile:
    contact_id: str
    last_activity_at: str = ""
    substantive_msg_count: int = 0
    has_private_effective_comm: bool = False
    has_group_effective_comm: bool = False
    preview_snippet: str = ""
    interaction_snippets: list[str] = field(default_factory=list)

    def touch(self, sent_at: str | None, snippet: str = "") -> None:
        is_newer = bool(sent_at and sent_at >= self.last_activity_at)
        if sent_at and sent_at > self.last_activity_at:
            self.last_activity_at = sent_at
        cleaned = snippet.strip()
        if cleaned:
            if is_newer or not self.preview_snippet:
                self.preview_snippet = cleaned
            if cleaned not in self.interaction_snippets and len(self.interaction_snippets) < 4:
                self.interaction_snippets.append(cleaned)


def collect_effective_communications(
    conn: sqlite3.Connection,
    account_id: str,
) -> dict[str, EffectiveCommProfile]:
    """Discover all active non-self contacts who have >= 1 substantive (non-noise) message
    across ANY private chat or ANY non-excluded group chat (no group-size or @mention cap).
    """
    self_ids: set[str] = set()
    active_cids: set[str] = set()
    display_by_cid: dict[str, str] = {}

    for r in conn.execute(
        """
        SELECT contact_id, is_self, identity_state,
               COALESCE(trim(custom_remark), '') AS custom_remark,
               COALESCE(trim(remark), '') AS remark,
               COALESCE(trim(nickname), '') AS nickname
        FROM contacts
        WHERE account_id = ?
        """,
        (account_id,),
    ):
        cid = str(r["contact_id"])
        disp = r["custom_remark"] or r["remark"] or r["nickname"] or cid
        display_by_cid[cid] = disp
        if r["is_self"]:
            self_ids.add(cid)
        elif r["identity_state"] == "active":
            active_cids.add(cid)

    profiles: dict[str, EffectiveCommProfile] = {}

    def _ensure(cid: str) -> EffectiveCommProfile:
        prof = profiles.get(cid)
        if prof is None:
            prof = EffectiveCommProfile(contact_id=cid)
            profiles[cid] = prof
        return prof

    try:
        for cr in conn.execute("SELECT collector_wxid FROM collector_accounts").fetchall():
            if cr[0]:
                self_ids.add(str(cr[0]))
    except sqlite3.OperationalError:
        pass

    # Map private conversations -> peer contact_id (supports both local `<peer_wxid>` and cloud `priv:<collector>:<peer>`)
    conv_cols = {row[1] for row in conn.execute("PRAGMA table_info(conversations)").fetchall()}
    has_peer_col = "peer_contact_id" in conv_cols
    peer_by_priv_conv: dict[str, str] = {}
    priv_sql = (
        "SELECT conversation_id, COALESCE(peer_contact_id, '') AS peer_cid FROM conversations WHERE account_id = ? AND kind = 'private'"
        if has_peer_col
        else "SELECT conversation_id, '' AS peer_cid FROM conversations WHERE account_id = ? AND kind = 'private'"
    )
    for r in conn.execute(priv_sql, (account_id,)):
        conv_id = str(r["conversation_id"])
        peer_cid = str(r["peer_cid"] or "").strip()
        if not peer_cid and conv_id.startswith("priv:"):
            parts = conv_id.split(":", 2)
            if len(parts) == 3:
                peer_cid = parts[2].strip()
        if conv_id in active_cids:
            peer_by_priv_conv[conv_id] = conv_id
        elif peer_cid and peer_cid in active_cids:
            peer_by_priv_conv[conv_id] = peer_cid

    for r in conn.execute(
        """
        SELECT m.conversation_id, m.contact_id
        FROM members m
        JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
        WHERE m.account_id = ? AND v.kind = 'private'
        """,
        (account_id,),
    ):
        conv_id = str(r["conversation_id"])
        cid = str(r["contact_id"])
        if conv_id not in peer_by_priv_conv and cid in active_cids:
            peer_by_priv_conv[conv_id] = cid

    # 1. Scan private chat messages
    if peer_by_priv_conv:
        for m in conn.execute(
            """
            SELECT m.conversation_id, m.sender_id, m.sent_at, m.kind, COALESCE(m.body, '') AS body
            FROM messages m
            JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
            WHERE m.account_id = ?
              AND v.kind = 'private'
              AND m.kind NOT IN ('system', 'revoke')
            ORDER BY m.sent_at ASC, m.message_id ASC
            """,
            (account_id,),
        ):
            peer_cid = peer_by_priv_conv.get(str(m["conversation_id"]))
            if not peer_cid:
                continue
            body = str(m["body"] or "")
            kind = str(m["kind"] or "text")
            if is_trivial_noise_message(body, kind):
                continue
            prof = _ensure(peer_cid)
            prof.has_private_effective_comm = True
            prof.substantive_msg_count += 1
            who = "我方" if (m["sender_id"] in self_ids) else display_by_cid.get(peer_cid, "对方")
            txt = body.strip().replace("\n", " ") or f"[{kind}消息]"
            prof.touch(m["sent_at"], f"[私聊] {who}: {txt[:80]}")

    # 2. Scan ALL non-excluded group chat messages (no 15-member cap, no @mention requirement)
    existing_tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    has_watermarks = "conversation_watermarks" in existing_tables
    group_sql = (
        """
        SELECT m.conversation_id, COALESCE(v.title, '') AS title, m.sender_id, m.sent_at, m.kind, COALESCE(m.body, '') AS body
        FROM messages m
        JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
        LEFT JOIN conversation_watermarks wm ON wm.account_id = v.account_id AND wm.conversation_id = v.conversation_id
        WHERE m.account_id = ?
          AND v.kind = 'group'
          AND COALESCE(wm.excluded, 0) = 0
          AND m.kind NOT IN ('system', 'revoke')
        ORDER BY m.sent_at ASC, m.message_id ASC
        """
        if has_watermarks
        else """
        SELECT m.conversation_id, COALESCE(v.title, '') AS title, m.sender_id, m.sent_at, m.kind, COALESCE(m.body, '') AS body
        FROM messages m
        JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
        WHERE m.account_id = ?
          AND v.kind = 'group'
          AND m.kind NOT IN ('system', 'revoke')
        ORDER BY m.sent_at ASC, m.message_id ASC
        """
    )
    # Preload small/dedicated group member mention map (<= 30 members) so silent merchants pulled into
    # a docking group via `@某总` are ALSO admitted into effective communications before they reply!
    docking_mention_aliases: dict[str, list[tuple[str, str]]] = {}
    non_merchant_roles = {
        str(r[0])
        for r in conn.execute(
            "SELECT contact_id FROM contacts WHERE account_id = ? AND role IN ('platform', 'provider')",
            (account_id,),
        ).fetchall()
    }
    dock_grp_sql = (
        """
        SELECT v.conversation_id
        FROM conversations v
        LEFT JOIN conversation_watermarks wm ON wm.account_id = v.account_id AND wm.conversation_id = v.conversation_id
        WHERE v.account_id = ? AND v.kind = 'group'
          AND COALESCE(wm.excluded, 0) = 0
          AND COALESCE(wm.scene_type, '') NOT IN ('multi_merchant_group', 'provider_group', 'internal_group', 'noise')
        """
        if has_watermarks
        else "SELECT conversation_id FROM conversations WHERE account_id = ? AND kind = 'group'"
    )
    cand_dock_gids = [str(r[0]) for r in conn.execute(dock_grp_sql, (account_id,)).fetchall()]
    if cand_dock_gids:
        card_names: dict[tuple[str, str], list[str]] = {}
        if "contact_names" in existing_tables:
            for r in conn.execute(
                "SELECT conversation_id, contact_id, trim(COALESCE(value, '')) AS val FROM contact_names WHERE account_id = ? AND origin = 'group_member' AND trim(COALESCE(value, '')) != ''",
                (account_id,),
            ).fetchall():
                card_names.setdefault((str(r[0]), str(r[1])), []).append(str(r[2]))
        for gid in cand_dock_gids:
            m_cids = [
                str(r[0])
                for r in conn.execute(
                    "SELECT contact_id FROM members WHERE account_id = ? AND conversation_id = ?",
                    (account_id, gid),
                ).fetchall()
            ]
            if not (0 < len(m_cids) <= 30):
                continue
            alias_pairs: list[tuple[str, str]] = []
            for mcid in m_cids:
                if mcid not in active_cids or mcid in non_merchant_roles:
                    continue
                names_for_m = [display_by_cid.get(mcid, ""), *card_names.get((gid, mcid), [])]
                for r_nm in conn.execute(
                    "SELECT trim(COALESCE(nickname, '')), trim(COALESCE(remark, '')) FROM contacts WHERE account_id = ? AND contact_id = ?",
                    (account_id, mcid),
                ).fetchall():
                    names_for_m.extend([str(r_nm[0]), str(r_nm[1])])
                seen_nm: set[str] = set()
                for nm in names_for_m:
                    clean_nm = nm.strip()
                    if len(clean_nm) >= 2 and clean_nm != mcid and clean_nm not in seen_nm:
                        seen_nm.add(clean_nm)
                        alias_pairs.append((mcid, clean_nm))
            if alias_pairs:
                docking_mention_aliases[gid] = alias_pairs

    for m in conn.execute(group_sql, (account_id,)):
        conv_id = str(m["conversation_id"] or "")
        sid = str(m["sender_id"] or "")
        body = str(m["body"] or "")
        kind = str(m["kind"] or "text")
        if is_trivial_noise_message(body, kind):
            continue
        gtitle = str(m["title"] or "").strip() or "群聊"
        txt = body.strip().replace("\n", " ") or f"[{kind}消息]"
        speaker_label = "我方" if sid in self_ids else display_by_cid.get(sid, "群成员")

        if sid in active_cids:
            prof = _ensure(sid)
            prof.has_group_effective_comm = True
            prof.substantive_msg_count += 1
            prof.touch(m["sent_at"], f"[群:{gtitle[:22]}] {speaker_label}: {txt[:80]}")

        if "@" in body and conv_id in docking_mention_aliases:
            body_low = body.lower()
            for mcid, al_nm in docking_mention_aliases[conv_id]:
                if mcid == sid:
                    continue
                if f"@{al_nm.lower()}" in body_low:
                    m_prof = _ensure(mcid)
                    m_prof.has_group_effective_comm = True
                    m_prof.substantive_msg_count += 1
                    m_prof.touch(m["sent_at"], f"[群:{gtitle[:22]}] {speaker_label}: {txt[:80]}")

    return profiles
