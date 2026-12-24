"""联系人角色自动识别引擎：0-Token 硬规则/直接沟通预筛 + 20 人打包短连接并发 LLM 分类 + 断点续扫。"""
from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3

from ..model.contracts import ModelCallError
from ..model.credentials import CredentialStore
from ..storage.db import open_existing_db

logger = logging.getLogger(__name__)

VALID_ROLES = {"merchant", "provider", "platform", "unknown"}
AUTO_APPLY_ROLES = {"merchant", "provider", "platform"}

BOT_NAME_RE = re.compile(
    r"(?:机器人|AI客服|智能客服|发面单|打单|小助手|群助手|自动通知|系统消息|播报|客服bot|\bbot\b)",
    re.IGNORECASE,
)

_COMMON_DOMAIN_TLDS = {
    "com", "cn", "net", "org", "de", "uk", "fr", "it", "es", "eu", "co", "io",
    "vip", "shop", "store", "ltd", "inc", "top", "cc", "hk", "tw", "jp", "us",
    "pl", "nl", "be", "cz", "ru", "au", "ca", "biz", "info", "me", "xyz",
    "online", "site", "tech", "club", "work", "app", "ai", "gov", "edu",
}

_EXPLICIT_SELLER_GUARD_RE = re.compile(
    r"(?:^(?:商家|卖家|客户|工厂)[\s\-_—:：·|｜]|店铺|旗舰店|专营店|专卖店)",
    re.IGNORECASE,
)

_SELLER_PRODUCT_GUARD_RE = re.compile(
    r"(?:电气|电器|灯具|灯饰|家具|家居|厨具|服饰|服装|玩具|五金|工具|电子|数码|百货|箱包|汽配|卫浴|美妆|宠物|户外|运动)"
)

_PLATFORM_ROLE_TAG_RE = re.compile(
    r"(?:"
    r"(?:^|[^A-Za-z])temu[\s\-_—·|｜:：]*[\u4e00-\u9fffA-Za-z]"
    r"|(?:半模式|全模式|半托管|全托管)?\s*\+?\s*站点咨询"
    r"|邀请码\s*[:：]\s*[A-Za-z0-9]{4,}"
    r"|招商经理|招商运营|招商小二|类目小二|类目运营|核价小二|品控小二|买手小二|平台买手|官方买手|欧区买手|英区买手|美区买手"
    r"|(?:^|[\s\-_—·|｜/（(])买手(?:$|[\s\-_—·|｜/)）])"
    r")",
    re.IGNORECASE,
)

_PROVIDER_ROLE_TAG_RE = re.compile(
    r"(?:国际物流|货运代理|国际货运|跨境物流|报关行|清关行"
    r"|(?:^|[\s\-_—·|｜/（(])货代(?:$|[\s\-_—·|｜/）):：])"
    r"|云途|九方通逊|递四方|4PX|燕文|纵腾|安骏物流|万邦速达"
    r"|[一-鿿A-Za-z]{2,10}(?:物流|货运|速运|航运)(?:$|[\s\-_—·|｜/（(:：]))",
    re.IGNORECASE,
)

CLASSIFY_PROMPT = """你是跨境电商“欧区半托管头程备货”业务助手，负责根据微信联系人的备注、昵称、所在群聊、近期发言及直接互动上下文（direct_context），识别其真实业务身份。

身份定义（role 只能选其一）：
- merchant：跨境电商卖家/商家/工厂/贸易商（有发货、头程备货、海外仓入仓、询价需求，或由平台同事/买手拉群介绍来对接欧区头程的卖家，即便卖家本人暂未发言仅被 @ 介绍）
- provider：物流货代、报关行、海外仓服务商、同行物流销售、发面单/客服人员
- platform：平台官方运营、买手、招商经理、类目小二（如负责拉群介绍商家的平台同事、TEMU/TikTok/Amazon 官方人员；常见特征包括花名工号 `xxx.yyy` 或 `姓名(xxx.yy)`、昵称带 `半模式+站点咨询` / `邀请码：xxx` / `XX日出差 信息稍晚回`、或在买手拉的大群里审批加站/核价/拉头程同事对接）
- unknown：生活好友、非头程相关的内部闲聊、广告号、大群零线索旁观者、信息不足无法判断

置信度定义（confidence）：
- high：备注/群名/发言/拉群介绍上下文中有明确证据可确认身份
- medium：有一定倾向但证据不够充分
- low：几乎无有效线索

规则：
1. 结合 direct_context 区分拉群角色：在三方或买手拉的多人大群中，发起拉群介绍“@某总 对接欧区头程”、解答开站/半模式/核价的均是 platform（买手/平台同事），**绝不能**因为群名叫“工业-某公司xxx”就把群内所有成员都标成 merchant！报物流价格/自称物流服务商的是 provider，只有真正作为买方货主的卖家才是 merchant。
2. 严禁臆测；在多人的买手群里若某人未表达自家货盘发货需求且无商家备注证据，必须给 role="unknown" 或 confidence="low"。
3. 若对方明显是发面单机器人、自动通知号、广告号或与跨境头程业务完全无关的生活好友，可设 exclude_scope=true。
4. reason 用 15 字以内简述判断依据（例如：“买手拉群对接德国头程卖家”）。

仅返回合法 JSON 对象：
{"items": [{"contact_id": "...", "role": "merchant|provider|platform|unknown", "confidence": "high|medium|low", "reason": "...", "exclude_scope": false}]}"""


@dataclass(frozen=True)
class RuleDecision:
    role: str
    reason: str
    exclude_scope: bool


def is_bot_name(name: str | None) -> bool:
    cleaned = (name or "").strip()
    if not cleaned:
        return False
    return bool(BOT_NAME_RE.search(cleaned))


def is_platform_staff_name(name: str | None) -> bool:
    cleaned = (name or "").strip()
    if not cleaned or is_bot_name(cleaned) or _EXPLICIT_SELLER_GUARD_RE.search(cleaned):
        return False
    # 1) PDD / Temu internal lowercase dot-handle: `aoe.yu` or `胡曜阳 (hry.hu)` (excluding web domains `.com`, `.de`, etc.)
    lead_dot = re.match(r"^([a-z]{2,12})\.([a-z]{2,15})(?:$|[\s\-_—·|｜(（])", cleaned)
    if lead_dot and lead_dot.group(2).lower() not in _COMMON_DOMAIN_TLDS:
        return True
    for paren_dot in re.finditer(r"[（(]\s*([a-z]{2,12})\.([a-z]{2,15})\s*[)）]", cleaned):
        if paren_dot.group(2).lower() not in _COMMON_DOMAIN_TLDS:
            return True
    # 2) Explicit Temu / buyer / station-consult / invitation-code role signatures
    if _PLATFORM_ROLE_TAG_RE.search(cleaned):
        return True
    return False


def extract_canonical_provider_name(raw_name: str | None) -> str:
    """Normalize a provider contact's display name (e.g. '云途货运-温斯媚' -> '云途货运', '货代-九方小周' -> '九方')."""
    s = (raw_name or "").strip()
    if not s:
        return ""
    s = re.sub(r"^(?:物流服务商|服务商|物流|货代)[\s\-_—:：·|｜/]+", "", s).strip()
    parts = [p.strip() for p in re.split(r"[\-_—·|｜/（(]+", s) if p.strip()]
    if not parts:
        return s[:32]
    head = parts[0]
    for known in ("云途货运", "云途物流", "云途", "九方通逊", "九方物流", "九方", "递四方", "燕文物流", "燕文", "纵腾", "安骏物流", "安骏", "万邦速达", "万邦"):
        if known in s:
            return known
    if len(head) >= 2:
        return head[:32]
    return s[:32]


def is_logistics_provider_name(name: str | None) -> bool:
    cleaned = (name or "").strip()
    if (
        not cleaned
        or is_bot_name(cleaned)
        or _EXPLICIT_SELLER_GUARD_RE.search(cleaned)
        or _SELLER_PRODUCT_GUARD_RE.search(cleaned)
    ):
        return False
    return bool(_PROVIDER_ROLE_TAG_RE.search(cleaned))


def classify_by_rules(
    display_name: str,
    recent_texts: list[str] | None = None,
) -> RuleDecision | None:
    """0-Token 硬规则预筛：命中明显机器人、平台买手/运营工号或明确货代标识直接归类。"""
    if is_bot_name(display_name):
        return RuleDecision(
            role="provider",
            reason="规则识别：机器人/自动客服",
            exclude_scope=True,
        )
    if is_platform_staff_name(display_name):
        return RuleDecision(
            role="platform",
            reason="规则识别：平台买手/运营同事",
            exclude_scope=False,
        )
    if is_logistics_provider_name(display_name):
        return RuleDecision(
            role="provider",
            reason="规则识别：头程物流服务商",
            exclude_scope=False,
        )
    return None


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _excluded_cloud_contact_ids(conn: sqlite3.Connection) -> set[str]:
    excl: set[str] = set()
    try:
        for r in conn.execute("SELECT collector_wxid FROM collector_accounts").fetchall():
            if r[0]:
                excl.add(str(r[0]))
    except sqlite3.OperationalError:
        pass
    try:
        for r in conn.execute(
            "SELECT target_id FROM sync_blacklist WHERE active = 1 AND target_type = 'contact' AND scope_collector_wxid = '*' AND target_id != ''"
        ).fetchall():
            if r[0]:
                excl.add(str(r[0]))
    except sqlite3.OperationalError:
        pass
    return excl


def _load_collector_remarks_map(conn: sqlite3.Connection) -> dict[str, str]:
    out: dict[str, list[str]] = {}
    try:
        for cid, rem, nick in conn.execute(
            "SELECT contact_id, COALESCE(remark, ''), COALESCE(nickname, '') FROM contact_collector_remarks"
        ).fetchall():
            vals = out.setdefault(str(cid), [])
            for v in (str(rem).strip(), str(nick).strip()):
                if v and v not in vals:
                    vals.append(v)
    except sqlite3.OperationalError:
        pass
    return {k: " / ".join(v)[:80] for k, v in out.items() if v}


def _count_remaining(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    skip_zero_messages: bool = False,
    require_direct_communication: bool = False,
) -> int:
    excl_ids = _excluded_cloud_contact_ids(conn)
    col_rem_map = _load_collector_remarks_map(conn)
    sender_last: dict[str, str] = dict(
        conn.execute(
            """
            SELECT sender_id, MAX(sent_at)
            FROM messages
            WHERE account_id = ?
              AND sender_id IS NOT NULL
              AND kind IN ('text', 'quote')
              AND trim(COALESCE(body, '')) != ''
            GROUP BY sender_id
            """,
            (account_id,),
        ).fetchall()
    )
    rows = conn.execute(
        """
        SELECT
            c.contact_id,
            COALESCE(NULLIF(trim(c.custom_remark), ''), NULLIF(trim(c.remark), ''), NULLIF(trim(c.nickname), ''), c.contact_id) AS display_name,
            c.role_classified_at
        FROM contacts c
        WHERE c.account_id = ?
          AND c.is_self = 0
          AND c.identity_state = 'active'
          AND c.role = 'unknown'
          AND c.role_locked = 0
        """,
        (account_id,),
    ).fetchall()
    if not rows:
        return 0

    direct_map = None
    if require_direct_communication:
        from ..v2.direct_comm import collect_direct_communications
        direct_map = collect_direct_communications(conn, account_id)

    cnt = 0
    for r in rows:
        cid = str(r["contact_id"])
        if cid in excl_ids:
            continue
        last_ts = sender_last.get(cid, "")
        cls_at = str(r["role_classified_at"] or "")
        if cls_at and (not last_ts or last_ts <= cls_at):
            continue
        disp = str(r["display_name"] or "")
        col_alias = col_rem_map.get(cid, "")
        eff_disp = f"{disp} ({col_alias})" if (col_alias and col_alias not in disp) else disp
        if not skip_zero_messages and not require_direct_communication:
            cnt += 1
        elif require_direct_communication and direct_map is not None:
            if cid in direct_map or classify_by_rules(eff_disp) is not None:
                cnt += 1
        else:
            if cid in sender_last or classify_by_rules(eff_disp) is not None:
                cnt += 1
    return cnt


def _load_candidates(
    conn: sqlite3.Connection,
    account_id: str,
    limit: int,
    *,
    rescan: bool = False,
    skip_zero_messages: bool = False,
    require_direct_communication: bool = False,
) -> list[dict]:
    """按最近互动/发言时间倒序挑选最多 limit 位未加锁且未扫描的 unknown 联系人及其紧凑画像。"""
    excl_ids = _excluded_cloud_contact_ids(conn)
    col_rem_map = _load_collector_remarks_map(conn)
    raw_rows = conn.execute(
        """
        SELECT
            c.contact_id,
            COALESCE(NULLIF(trim(c.custom_remark), ''), NULLIF(trim(c.remark), ''), NULLIF(trim(c.nickname), ''), c.contact_id) AS display_name,
            c.custom_remark,
            c.remark,
            c.nickname,
            c.role_classified_at
        FROM contacts c
        WHERE c.account_id = ?
          AND c.is_self = 0
          AND c.identity_state = 'active'
          AND c.role = 'unknown'
          AND c.role_locked = 0
        """,
        (account_id,),
    ).fetchall()
    if not raw_rows:
        return []

    sender_last: dict[str, str] = dict(
        conn.execute(
            """
            SELECT sender_id, MAX(sent_at)
            FROM messages
            WHERE account_id = ?
              AND sender_id IS NOT NULL
              AND kind IN ('text', 'quote')
              AND trim(COALESCE(body, '')) != ''
            GROUP BY sender_id
            """,
            (account_id,),
        )
    )
    rows = []
    for r in raw_rows:
        cid = str(r["contact_id"])
        if cid in excl_ids:
            continue
        if not rescan and r["role_classified_at"]:
            last_ts = sender_last.get(cid, "")
            if not last_ts or last_ts <= str(r["role_classified_at"]):
                continue
        d = dict(r)
        col_alias = col_rem_map.get(cid, "")
        if col_alias:
            if not str(d.get("remark") or "").strip():
                d["remark"] = col_alias
            if d["display_name"] == cid:
                d["display_name"] = col_alias
            elif col_alias not in d["display_name"]:
                d["display_name"] = f"{d['display_name']} ({col_alias})"[:80]
        rows.append(d)
    if not rows:
        return []

    direct_map = None
    if require_direct_communication:
        from ..v2.direct_comm import collect_direct_communications

        direct_map = collect_direct_communications(conn, account_id)
        rows = [
            r
            for r in rows
            if r["contact_id"] in direct_map or classify_by_rules(r["display_name"]) is not None
        ]
        if not rows:
            return []
    elif skip_zero_messages:
        rows = [
            r
            for r in rows
            if r["contact_id"] in sender_last or classify_by_rules(r["display_name"]) is not None
        ]
        if not rows:
            return []

    def _sort_key(r) -> tuple[bool, str, str]:
        cid = r["contact_id"]
        if direct_map is not None and cid in direct_map:
            return (True, direct_map[cid].last_activity_at or sender_last.get(cid, ""), cid)
        return (cid in sender_last, sender_last.get(cid, ""), cid)

    rows.sort(key=_sort_key, reverse=True)
    selected = rows[:limit]
    selected_ids = {r["contact_id"] for r in selected}

    rooms_by_contact: dict[str, list[str]] = {}
    for cid, title in conn.execute(
        """
        SELECT s.contact_id, COALESCE(v.title, '')
        FROM members s
        JOIN conversations v
          ON v.account_id = s.account_id AND v.conversation_id = s.conversation_id
        WHERE s.account_id = ? AND v.kind = 'group'
        """,
        (account_id,),
    ):
        if cid in selected_ids and title.strip():
            lst = rooms_by_contact.setdefault(cid, [])
            if len(lst) < 3 and title.strip() not in lst:
                lst.append(title.strip()[:40])

    candidates: list[dict] = []
    for r in selected:
        cid = r["contact_id"]
        samples: list[str] = []
        for msg_row in conn.execute(
            """
            SELECT body
            FROM messages
            WHERE account_id = ? AND sender_id = ?
              AND kind IN ('text', 'quote')
              AND trim(COALESCE(body, '')) != ''
            ORDER BY sent_at DESC, message_id DESC
            LIMIT 5
            """,
            (account_id, cid),
        ):
            text = (msg_row[0] or "").strip().replace("\n", " ")
            if text:
                samples.append(text[:100])
        has_remark = bool((r["remark"] or "").strip())
        has_nickname = bool((r["nickname"] or "").strip())
        direct_ctx = (
            list(direct_map[cid].interaction_snippets)
            if (direct_map is not None and cid in direct_map)
            else []
        )
        candidates.append(
            {
                "contact_id": cid,
                "display_name": r["display_name"],
                "groups": rooms_by_contact.get(cid, []),
                "samples": samples,
                "direct_context": direct_ctx,
                "_has_remark": has_remark,
                "_has_nickname": has_nickname,
            }
        )
    return candidates


async def classify_unknown_contacts_short_conn(
    db_path: Path,
    account_id: str,
    credentials: CredentialStore | None,
    *,
    limit: int = 100,
    batch_size: int = 20,
    auto_exclude_bots: bool = True,
    rescan: bool = False,
    skip_zero_messages: bool = False,
    require_direct_communication: bool = False,
    caller=None,
) -> dict:
    """短连接批量识别未加锁 unknown 联系人角色（硬规则 + 直接沟通预筛 + 20 人打包 3 路并发 LLM + 断点续扫）。"""
    with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        candidates = _load_candidates(
            conn,
            account_id,
            max(1, min(limit, 500)),
            rescan=rescan,
            skip_zero_messages=skip_zero_messages,
            require_direct_communication=require_direct_communication,
        )
        if not candidates:
            return {
                "scanned": 0,
                "rule_updated": 0,
                "ai_updated": 0,
                "auto_excluded": 0,
                "skipped": 0,
                "failed_batches": 0,
                "remaining": _count_remaining(
                    conn,
                    account_id,
                    skip_zero_messages=skip_zero_messages,
                    require_direct_communication=require_direct_communication,
                ),
                "new_merchant_ids": [],
            }

        rule_hits: list[tuple[str, RuleDecision]] = []
        no_signal_ids: list[str] = []
        llm_queue: list[dict] = []
        for item in candidates:
            decision = classify_by_rules(item["display_name"], item["samples"])
            if decision is not None:
                rule_hits.append((item["contact_id"], decision))
            elif (
                not item["samples"]
                and not item.get("direct_context")
                and not item["_has_remark"]
                and not item["_has_nickname"]
                and not item["groups"]
            ):
                no_signal_ids.append(item["contact_id"])
            else:
                payload_item = {
                    "contact_id": item["contact_id"],
                    "display_name": item["display_name"],
                    "groups": item["groups"],
                    "samples": item["samples"],
                }
                if item.get("direct_context"):
                    payload_item["direct_context"] = item["direct_context"]
                llm_queue.append(payload_item)

        model_cfg = None
        if llm_queue and caller is None:
            from ..v2.summarizer import _load_model_request_config

            model_cfg = _load_model_request_config(
                conn, account_id, credentials or CredentialStore()
            )

    # Phase 2: 释放数据库连接后并发执行打包 LLM 分类
    ai_hits: list[tuple[str, str, str, bool]] = []  # (cid, role, reason, exclude_scope)
    checked_unknown_ids: list[tuple[str, str]] = []  # (cid, reason)
    failed_batches = 0
    if llm_queue:
        size = max(1, min(batch_size, 30))
        batches = [llm_queue[i : i + size] for i in range(0, len(llm_queue), size)]
        sem = asyncio.Semaphore(3)

        async def _classify_batch(batch: list[dict]) -> None:
            nonlocal failed_batches
            valid_cids = {item["contact_id"] for item in batch}
            user_payload = json.dumps(batch, ensure_ascii=False)
            async with sem:
                try:
                    if caller is not None:
                        raw = await caller(CLASSIFY_PROMPT, user_payload)
                    else:
                        from ..v2.summarizer import _post_chat_json

                        raw = await _post_chat_json(
                            model_cfg, CLASSIFY_PROMPT, user_payload, max_tokens=2048
                        )
                except ModelCallError as exc:
                    logger.warning("auto classify batch failed (%s): %s", exc.code, exc)
                    failed_batches += 1
                    return
                except Exception:
                    logger.exception("auto classify batch unexpected error")
                    failed_batches += 1
                    return

            raw_items = raw.get("items") if isinstance(raw, dict) else None
            if not isinstance(raw_items, list):
                failed_batches += 1
                return

            applied_cids: set[str] = set()
            seen_in_batch: set[str] = set()
            reason_by_cid: dict[str, str] = {}
            for entry in raw_items:
                if not isinstance(entry, dict):
                    continue
                cid = entry.get("contact_id")
                role = entry.get("role")
                conf = str(entry.get("confidence") or "").lower()
                reason = str(entry.get("reason") or "").strip()[:60]
                exclude = bool(entry.get("exclude_scope", False))
                if not isinstance(cid, str) or cid not in valid_cids or cid in seen_in_batch:
                    continue
                seen_in_batch.add(cid)
                reason_by_cid[cid] = reason
                if conf == "high" and role in AUTO_APPLY_ROLES:
                    ai_hits.append((cid, role, reason, exclude))
                    applied_cids.add(cid)
                elif conf == "high" and role == "unknown" and exclude:
                    ai_hits.append((cid, "unknown", reason, True))
                    applied_cids.add(cid)

            for cid in valid_cids - applied_cids:
                checked_unknown_ids.append((cid, reason_by_cid.get(cid) or "信息不足，待人工确认"))

        await asyncio.gather(*(_classify_batch(b) for b in batches))

    # Phase 3: 短连接落库（永不覆盖 role_locked=1 或已有人工 business_scope_overrides）
    now = _utc_now()
    rule_updated = 0
    ai_updated = 0
    auto_excluded = 0
    new_merchant_ids: list[str] = []

    with closing(open_existing_db(db_path)) as conn:
        for cid, dec in rule_hits:
            cur = conn.execute(
                """
                UPDATE contacts
                SET role = ?, role_source = 'rule', role_reason = ?,
                    role_classified_at = ?, role_version = role_version + 1
                WHERE account_id = ? AND contact_id = ? AND role_locked = 0 AND is_self = 0
                """,
                (dec.role, dec.reason, now, account_id, cid),
            )
            if cur.rowcount:
                rule_updated += 1
                if dec.role == "merchant":
                    new_merchant_ids.append(cid)
            if auto_exclude_bots and dec.exclude_scope:
                ex = conn.execute(
                    """
                    INSERT OR IGNORE INTO business_scope_overrides(account_id, contact_id, included, version)
                    VALUES (?, ?, 0, 1)
                    """,
                    (account_id, cid),
                )
                if ex.rowcount:
                    auto_excluded += 1

        for cid in no_signal_ids:
            conn.execute(
                """
                UPDATE contacts
                SET role_classified_at = ?, role_reason = '无发言与备注线索'
                WHERE account_id = ? AND contact_id = ? AND role_locked = 0 AND is_self = 0
                """,
                (now, account_id, cid),
            )

        for cid, role, reason, exclude in ai_hits:
            if role in AUTO_APPLY_ROLES:
                cur = conn.execute(
                    """
                    UPDATE contacts
                    SET role = ?, role_source = 'ai', role_reason = ?,
                        role_classified_at = ?, role_version = role_version + 1
                    WHERE account_id = ? AND contact_id = ? AND role_locked = 0 AND is_self = 0
                    """,
                    (role, reason, now, account_id, cid),
                )
                if cur.rowcount:
                    ai_updated += 1
                    if role == "merchant" and not exclude:
                        new_merchant_ids.append(cid)
            else:
                conn.execute(
                    """
                    UPDATE contacts
                    SET role_classified_at = ?, role_reason = ?
                    WHERE account_id = ? AND contact_id = ? AND role_locked = 0 AND is_self = 0
                    """,
                    (now, reason, account_id, cid),
                )
            if auto_exclude_bots and exclude:
                ex = conn.execute(
                    """
                    INSERT OR IGNORE INTO business_scope_overrides(account_id, contact_id, included, version)
                    VALUES (?, ?, 0, 1)
                    """,
                    (account_id, cid),
                )
                if ex.rowcount:
                    auto_excluded += 1

        for cid, reason in checked_unknown_ids:
            conn.execute(
                """
                UPDATE contacts
                SET role_classified_at = ?, role_reason = ?
                WHERE account_id = ? AND contact_id = ? AND role_locked = 0 AND is_self = 0
                """,
                (now, reason, account_id, cid),
            )

        if new_merchant_ids:
            try:
                from ..v2.companies_service import ensure_seed_company_for_contact
                from ..cloud.regions import normalize_region

                for mcid in dict.fromkeys(new_merchant_ids):
                    reg = "eu"
                    own = None
                    try:
                        col_r = conn.execute(
                            """
                            SELECT ca.default_region, ca.owner_user_id
                            FROM collector_accounts ca
                            WHERE ca.collector_wxid IN (
                                SELECT collector_wxid FROM contact_collector_remarks WHERE contact_id = ?
                                UNION
                                SELECT collector_wxid FROM conversations WHERE account_id = ? AND peer_contact_id = ? AND collector_wxid != ''
                                UNION
                                SELECT ingested_by_wxid FROM messages WHERE account_id = ? AND sender_id = ? AND ingested_by_wxid != ''
                            )
                            LIMIT 1
                            """,
                            (mcid, account_id, mcid, account_id, mcid),
                        ).fetchone()
                        if col_r is not None:
                            reg = normalize_region(str(col_r[0] or "eu"))
                            own = str(col_r[1]) if col_r[1] else None
                    except sqlite3.OperationalError:
                        pass
                    seeded_co = ensure_seed_company_for_contact(
                        conn,
                        account_id,
                        mcid,
                        require_messages=False,
                        region=reg,
                        owner_user_id=own,
                    )
                    if seeded_co:
                        conn.execute(
                            "UPDATE companies SET dirty_since = COALESCE(dirty_since, ?), updated_at = ? WHERE account_id = ? AND company_id = ?",
                            (now, now, account_id, seeded_co),
                        )
            except Exception:
                logger.debug("seed company for newly classified merchant skipped", exc_info=True)

        conn.commit()
        remaining = _count_remaining(
            conn,
            account_id,
            skip_zero_messages=skip_zero_messages,
            require_direct_communication=require_direct_communication,
        )

    skipped = max(0, len(candidates) - rule_updated - ai_updated)
    return {
        "scanned": len(candidates),
        "rule_updated": rule_updated,
        "ai_updated": ai_updated,
        "auto_excluded": auto_excluded,
        "skipped": skipped,
        "failed_batches": failed_batches,
        "remaining": remaining,
        "new_merchant_ids": new_merchant_ids,
    }
