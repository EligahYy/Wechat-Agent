"""Two-tier full-message Context & Rolling-Memory AI Engine (Schema 39):
- L1 (`scan_incremental_conversations`): Watermark-driven scan across ALL private and group conversations
  (no `direct_comm` blind spots), strictly separating demand-side merchant speakers from supply-side
  providers/platform colleagues, never creating companies from group titles, and routing dedicated-group
  colleagues to `company_merge_suggestions`.
- L2 (`refresh_company_rolling_state`): Stateful `[Rolling Memory + Active Shipments/Todos + New Delta] -> State Diff`
  per-company updater with `<=400` char memory compression, non-overwriting `ai_suggested_name`,
  lock-aware shipment evolution, and self-resolving AI smart todos.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Coroutine

from pydantic import BaseModel, Field

from ..contacts.classifier import is_bot_name
from ..model.contracts import ModelCallError
from ..model.credentials import CredentialStore
from ..storage.db import open_existing_db
from ..time_utils import beijing_day_str, beijing_today
from .company_links import atomic_transaction
from .companies_service import (
    CARGO_PROFILE_KEYS,
    VALID_CHANNELS,
    clean_cargo_value,
    clean_rolling_memory_text,
    VALID_SHIPMENT_STATUSES,
    VALID_TODO_KINDS,
    create_company_todo,
    create_or_update_shipment,
    ensure_seed_company_for_contact,
)
from .context_loader import is_closing_ack
from .effective_comm import is_bare_visual_noise, is_friend_verify_only, is_trivial_noise_message
from .follow_up_rules import VALID_STAGES, normalize_stage
from .privacy_purge import load_purged_contact_ids
from .shipment_scanner import extract_eu_fh_orders, normalize_channel
from .summarizer import _load_model_request_config, _post_chat_json, extract_json

logger = logging.getLogger(__name__)

LlmCaller = Callable[[str, str], Coroutine[Any, Any, dict[str, Any]]]

VALID_SCENES = {
    "unknown",
    "merchant_chat",
    "dedicated_group",
    "multi_merchant_group",
    "provider_group",
    "internal_group",
    "noise",
}

L1_ROUTER_PROMPT = """你是跨境头程促单工作台的全量会话路由器（L1）。
请阅读一段微信会话（私聊或群聊）的新增对话片段，完成两件事：
1. 判断该会话的场景类型 `scene_type`：
   - `merchant_chat`: 与跨境卖家/货主的一对一私聊
   - `dedicated_group`: 服务于某【单一卖家公司】的三方/多方头程对接群（含卖家员工、平台同事、物流服务商）
   - `multi_merchant_group`: 含有多家不同卖家的平台公共大群/买手商家群
   - `provider_group`: 头程货代/海外仓/专线同行报价群、渠道通知群（无真实买方货主）
   - `internal_group`: 平台内部同事工作群、项目沟通群
   - `noise`: 亲友生活、广告营销、无关群聊
2. 严格区分【买方货主（demand_merchants）】与【卖方货代/平台同事（supply_or_internal_ids）】：
   - 只有明确站在【卖家/货主需求侧】（询问头程运费时效、报自家货盘箱数/体积/品名、发自家店铺或建单号需求）的具体发言人 `sender_id`，才放入 `demand_merchants`！
   - 发布运价表（如“本周卡航特价xx/KG”）、播报清关轨迹、催促商家发货的货代业务员或平台买手运营，必须放入 `supply_or_internal_ids`，**严禁**放入 `demand_merchants`！
   - **严禁**把群聊本身当成商家。

严格输出如下 JSON 对象：
{
  "scene_type": "dedicated_group",
  "topic_hint": "简短会话主题（20字内）",
  "demand_merchants": [
    {"sender_id": "发言人ID", "evidence_msg_id": "消息ID", "reason": "15字内依据"}
  ],
  "supply_or_internal_ids": ["货代或平台发言人ID"]
}"""

L2_COMPANY_MEMORY_PROMPT = """你是平台“欧区头程备货”公司级智能跟进助手（L2）。
你将收到一家客户公司的【当前滚动记忆账本（Rolling Memory）】、【已绑定店铺】、【当前备货记录】、【当前未完成 AI 待办】，以及该公司名下所有微信联系人在私聊与各对接群中的【新增沟通消息 Delta】。

请基于全局上下文输出结构化更新 JSON：
1. `updated_rolling_memory`：高密度更新该公司业务记忆（**严格控制在 350 字以内**；若尚无任何物流业务信息则留空字符串 `""`，**严禁**输出“近期无头程相关有效沟通”等空话），浓缩最新沟通进展与特殊注意事项。
   同时按标准字段提炼常用备货画像（未知则留空 `""`，严禁填“未知/暂无”）：
   - `target_markets`：常走目的国/海外仓（如 `"德国 DTM2 / 英国"`）
   - `preferred_channels`：偏好渠道与税制（如 `"海运包税 / 卡航包税"`）
   - `cargo_category`：主营货品及带电/液体属性（如 `"除湿器(带磁)"`、`"服装"`）
   - `typical_volume`：常规货量或出货频次（如 `"每周200方"`、`"30箱/批"`）
   - `latest_quote_summary`：最新有效报价基准（如 `"海运 6.3+1/kg"`、`"卡航 16.5/kg"`）
2. `recommended_stage`：从 `["新建联", "需求沟通", "报价促单", "已下单", "暂缓"]` 中选一（已有 `EU-FH` 平台单则应为 `"已下单"`）。
3. `detected_company_name` 与 `name_evidence_msg_id`：**仅当**商家在对话中明确自报或文件展示了真实企业名称（如“我们是深圳盈客贸易有限公司”）时填写，否则必须留空字符串 `""`；**严禁**把群聊名称或货代名称填为公司名！
4. `shipments`：新增或更新的备货批次数组（`status` 取 `"intent"` 待核实意向 / `"ordered"` 已出 `EU-FH` 平台单 / `"external"` 外走 / `"cancelled"` 取消；`channel` 取 `"海运"` / `"班列"` / `"卡航"` / `"空派"` / `""`）。
5. `upsert_todos`：当前真正需要我方执行的跟进待办（每类最多 1 条，`kind` 取 `"icebreak"` / `"reply_inquiry"` / `"chase_provider"` / `"follow_quote"` / `"verify_intent"`），必须附带一句话 `reason`（推荐依据）和 `evidence_msg_id`。若我方或群内服务商已经解答闭环，严禁生成重复待办！
6. `resolve_todo_ids`：检查输入的【当前未完成 AI 待办】，若新增对话表明我方已回复、服务商已报价解答、客户已出单或问题已过时，将其 `todo_id` 放入此数组自动核销。

严格输出 JSON 对象：
{
  "updated_rolling_memory": "...",
  "target_markets": "德国 DTM2 / 英国",
  "preferred_channels": "卡航包税",
  "cargo_category": "不锈钢餐厨刀具",
  "typical_volume": "18箱 · 340KG",
  "latest_quote_summary": "德国卡航 16.5/kg含税",
  "recommended_stage": "报价促单",
  "detected_company_name": "",
  "name_evidence_msg_id": null,
  "shipments": [
    {
      "event_date": "YYYY-MM-DD",
      "shop_id": "",
      "status": "intent",
      "order_no": "",
      "channel": "卡航",
      "cargo_summary": "18箱餐厨刀具 340KG",
      "target_warehouse": "德国仓",
      "quote_note": "16.5/KG含税",
      "evidence_msg_ids": ["m1"]
    }
  ],
  "upsert_todos": [
    {
      "kind": "follow_quote",
      "title": "确认18箱刀具周五卡航截单锁舱",
      "reason": "已报16.5/KG，客户表示核对箱单",
      "due_date": "YYYY-MM-DD",
      "evidence_msg_id": "m1"
    }
  ],
  "resolve_todo_ids": []
}"""


class L1DemandSpeaker(BaseModel):
    sender_id: str = ""
    evidence_msg_id: str | None = None
    reason: str = ""


class L1RouterOutput(BaseModel):
    scene_type: str = "unknown"
    topic_hint: str = ""
    demand_merchants: list[L1DemandSpeaker] = Field(default_factory=list)
    supply_or_internal_ids: list[str] = Field(default_factory=list)


class L2ShipmentItem(BaseModel):
    event_date: str = ""
    shop_id: str = ""
    status: str = "intent"
    order_no: str = ""
    channel: str = ""
    cargo_summary: str = ""
    target_warehouse: str = ""
    quote_note: str = ""
    evidence_msg_ids: list[str] = Field(default_factory=list)


class L2TodoItem(BaseModel):
    kind: str = "follow_quote"
    title: str = ""
    reason: str = ""
    due_date: str | None = None
    evidence_msg_id: str | None = None


class L2CompanyDeltaOutput(BaseModel):
    updated_rolling_memory: str = ""
    recommended_stage: str = "新建联"
    detected_company_name: str = ""
    name_evidence_msg_id: str | None = None
    target_markets: str = ""
    preferred_channels: str = ""
    cargo_category: str = ""
    typical_volume: str = ""
    latest_quote_summary: str = ""
    shipments: list[L2ShipmentItem] = Field(default_factory=list)
    upsert_todos: list[L2TodoItem] = Field(default_factory=list)
    resolve_todo_ids: list[str] = Field(default_factory=list)


_NOISE_BODY_RE = re.compile(r"^(?:\[表情\]|\[图片\]|\[动画表情\]|拍了拍.*|\s*)$")


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _make_default_llm_caller(config: dict) -> LlmCaller:
    async def _call(system_prompt: str, user_content: str) -> dict[str, Any]:
        return await _post_chat_json(config, system_prompt, user_content, max_tokens=1600)

    return _call


def seed_offline_company_signals(conn: sqlite3.Connection, account_id: str) -> dict[str, int]:
    """Zero-token deterministic baseline:
    1) Ensure all active role='merchant' contacts belong to a Company;
    2) Extract explicit EU-FH order numbers authored in company conversations into company_shipments;
    3) Ensure unanswered 1:1 private merchant inquiries or 0-todo newly seeded merchants have an open todo.
    """
    purged = load_purged_contact_ids(conn, account_id)
    seeded_count = 0
    orders_captured = 0
    todos_seeded = 0
    today_iso = beijing_today().isoformat()
    now = _utc_now()

    merchant_cids = [
        str(r["contact_id"])
        for r in conn.execute(
            """
            SELECT contact_id FROM contacts
            WHERE account_id = ? AND is_self = 0 AND identity_state = 'active' AND role = 'merchant'
            """,
            (account_id,),
        ).fetchall()
        if r["contact_id"] not in purged
    ]
    pending_merge_cids = {
        str(r[0])
        for r in conn.execute(
            "SELECT candidate_contact_id FROM company_merge_suggestions WHERE account_id = ? AND status IN ('pending', 'dismissed')",
            (account_id,),
        ).fetchall()
    }
    for cid in merchant_cids:
        if cid in pending_merge_cids:
            continue
        already = conn.execute(
            "SELECT 1 FROM company_contacts WHERE account_id = ? AND contact_id = ?",
            (account_id, cid),
        ).fetchone()
        co_id = ensure_seed_company_for_contact(conn, account_id, cid)
        if co_id and already is None:
            seeded_count += 1

    # Sync last_message_at, EU-FH orders, and unanswered private chat signals per company
    companies = conn.execute(
        "SELECT company_id, stage, stage_locked, last_message_at FROM companies WHERE account_id = ?",
        (account_id,),
    ).fetchall()
    for co in companies:
        co_id = str(co["company_id"])
        cids = [
            str(r["contact_id"])
            for r in conn.execute(
                "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?",
                (account_id, co_id),
            ).fetchall()
        ]
        if not cids:
            continue
        cph = ",".join("?" for _ in cids)
        prev_wm = str(co["last_message_at"] or "")
        msgs = conn.execute(
            f"""
            SELECT message_id, conversation_id, sender_id, sent_at, kind, body
            FROM messages
            WHERE account_id = ?
              AND (conversation_id IN ({cph}) OR sender_id IN ({cph}))
              AND kind NOT IN ('system', 'revoke')
              AND (? = '' OR sent_at > ?)
            ORDER BY sent_at DESC
            LIMIT 60
            """,
            [account_id, *cids, *cids, prev_wm, prev_wm],
        ).fetchall()
        if not msgs:
            continue

        latest_ts = str(msgs[0]["sent_at"] or "")
        with atomic_transaction(conn):
            if latest_ts:
                conn.execute(
                    "UPDATE companies SET last_message_at = COALESCE(MAX(last_message_at, ?), ?) WHERE account_id = ? AND company_id = ?",
                    (latest_ts, latest_ts, account_id, co_id),
                )

            # Deterministic EU-FH order capture
            for m in reversed(msgs):
                body_txt = str(m["body"] or "")
                orders = extract_eu_fh_orders(body_txt)
                if not orders:
                    continue
                ch = normalize_channel(body_txt)
                ev_day = beijing_day_str(str(m["sent_at"])) if m["sent_at"] else today_iso
                for ord_no in orders:
                    ex = conn.execute(
                        "SELECT 1 FROM company_shipments WHERE account_id = ? AND company_id = ? AND order_no = ?",
                        (account_id, co_id, ord_no),
                    ).fetchone()
                    if ex is None:
                        create_or_update_shipment(
                            conn,
                            account_id,
                            co_id,
                            event_date=ev_day,
                            status="ordered",
                            order_no=ord_no,
                            channel=ch,
                            cargo_summary=body_txt.strip()[:80],
                            evidence_msg_ids=[str(m["message_id"])],
                            source="ai",
                            dedupe_key=f"order:{ord_no}",
                        )
                        orders_captured += 1

            # If paused ('暂缓' locked), skip automatic todo seeding
            if co["stage"] == "暂缓" and co["stage_locked"]:
                continue

            open_td_cnt = conn.execute(
                "SELECT COUNT(*) FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open'",
                (account_id, co_id),
            ).fetchone()[0]

            has_substantive_msg = any(
                not is_trivial_noise_message(str(m["body"] or ""), str(m["kind"] or "text")) for m in msgs
            )
            # Check latest private message direction
            priv_msgs = [m for m in msgs if m["conversation_id"] in cids]
            if priv_msgs:
                last_priv = priv_msgs[0]
                last_body = str(last_priv["body"] or "").strip()
                if (
                    last_priv["sender_id"] in cids
                    and not is_closing_ack(last_body)
                    and not is_trivial_noise_message(last_body, str(last_priv["kind"] or "text"))
                ):
                    if open_td_cnt == 0:
                        create_company_todo(
                            conn,
                            account_id,
                            co_id,
                            title=f"回复客户消息：{last_body[:36]}",
                            kind="reply_inquiry",
                            reason="客户私聊最新消息尚未回复",
                            due_date=today_iso,
                            contact_id=str(last_priv["sender_id"]),
                            evidence_msg_id=str(last_priv["message_id"]),
                            source="ai",
                            dedupe_key="ai:reply_inquiry",
                        )
                        todos_seeded += 1
            elif open_td_cnt == 0 and co["stage"] == "新建联" and has_substantive_msg:
                create_company_todo(
                    conn,
                    account_id,
                    co_id,
                    title="破冰了解欧区头程备货计划与常走渠道",
                    kind="icebreak",
                    reason="新识别商家，尚未建立跟进待办",
                    due_date=today_iso,
                    contact_id=cids[0],
                    evidence_msg_id=str(msgs[0]["message_id"]),
                    source="ai",
                    dedupe_key="ai:icebreak",
                )
                todos_seeded += 1
    return {
        "companies_seeded": seeded_count,
        "orders_captured": orders_captured,
        "todos_seeded": todos_seeded,
    }


async def scan_incremental_conversations(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    llm_caller: LlmCaller,
    max_conversations: int = 40,
) -> dict[str, Any]:
    """L1 full-conversation incremental watermark scanner (private + ALL groups, zero direct_comm blind spots)."""
    purged = load_purged_contact_ids(conn, account_id)
    now = _utc_now()

    convs = conn.execute(
        """
        SELECT v.conversation_id, v.kind, COALESCE(v.title, '') AS title,
               wm.scene_type, COALESCE(wm.scene_locked, 0) AS scene_locked,
               COALESCE(wm.excluded, 0) AS excluded, wm.last_scanned_msg_id, wm.last_scanned_at
        FROM conversations v
        LEFT JOIN conversation_watermarks wm
          ON wm.account_id = v.account_id AND wm.conversation_id = v.conversation_id
        WHERE v.account_id = ?
          AND COALESCE(wm.excluded, 0) = 0
          AND EXISTS (
              SELECT 1 FROM messages m_chk
              WHERE m_chk.account_id = v.account_id
                AND m_chk.conversation_id = v.conversation_id
                AND m_chk.kind NOT IN ('system', 'revoke')
          )
        ORDER BY CASE WHEN wm.last_scanned_at IS NULL THEN 0 ELSE 1 END, wm.last_scanned_at ASC, v.conversation_id ASC
        """,
        (account_id,),
    ).fetchall()

    conversations_scanned = 0
    companies_seeded = 0
    merge_suggestions_added = 0
    dirty_company_ids: set[str] = set()

    for cv in convs:
        if conversations_scanned >= max_conversations:
            break
        conv_id = str(cv["conversation_id"])
        if conv_id in purged:
            continue

        # Fetch incremental messages after last_scanned_msg_id
        last_msg_id = cv["last_scanned_msg_id"]
        anchor_ts = None
        if last_msg_id:
            ar = conn.execute(
                "SELECT sent_at FROM messages WHERE account_id = ? AND message_id = ?",
                (account_id, last_msg_id),
            ).fetchone()
            anchor_ts = ar["sent_at"] if ar else cv["last_scanned_at"]

        if anchor_ts:
            new_msgs = conn.execute(
                """
                SELECT m.message_id, m.sender_id, m.sent_at, m.kind, m.body,
                       c.is_self, c.role, c.role_locked, c.custom_remark, c.remark, c.nickname
                FROM messages m
                LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
                WHERE m.account_id = ? AND m.conversation_id = ?
                  AND m.kind NOT IN ('system', 'revoke')
                  AND (m.sent_at > ? OR (m.sent_at = ? AND m.message_id > ?))
                ORDER BY m.sent_at ASC, m.message_id ASC
                LIMIT 45
                """,
                (account_id, conv_id, anchor_ts, anchor_ts, last_msg_id),
            ).fetchall()
        else:
            # First scan of this conversation: take latest 45 substantive messages
            recent = conn.execute(
                """
                SELECT m.message_id, m.sender_id, m.sent_at, m.kind, m.body,
                       c.is_self, c.role, c.role_locked, c.custom_remark, c.remark, c.nickname
                FROM messages m
                LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
                WHERE m.account_id = ? AND m.conversation_id = ?
                  AND m.kind NOT IN ('system', 'revoke')
                ORDER BY m.sent_at DESC, m.message_id DESC
                LIMIT 45
                """,
                (account_id, conv_id),
            ).fetchall()
            new_msgs = list(reversed(recent))

        if not new_msgs:
            continue

        newest_msg_id = str(new_msgs[-1]["message_id"])

        # Fast-path 1: Known muted scene (provider_group / internal_group / noise) with no bound company speaker
        if cv["scene_type"] in ("provider_group", "internal_group", "noise") and cv["scene_locked"]:
            with atomic_transaction(conn):
                conn.execute(
                    """
                    INSERT INTO conversation_watermarks (account_id, conversation_id, scene_type, scene_locked, last_scanned_msg_id, last_scanned_at, updated_at)
                    VALUES (?, ?, ?, 1, ?, ?, ?)
                    ON CONFLICT(account_id, conversation_id) DO UPDATE SET
                        last_scanned_msg_id = excluded.last_scanned_msg_id,
                        last_scanned_at = excluded.last_scanned_at,
                        updated_at = excluded.updated_at
                    """,
                    (account_id, conv_id, cv["scene_type"], newest_msg_id, now, now),
                )
            continue

        # Fast-path 2: 1-on-1 private chat with an already-bound company contact or locked non-merchant
        if cv["kind"] == "private":
            bound_co = conn.execute(
                "SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                (account_id, conv_id),
            ).fetchone()
            peer = conn.execute(
                "SELECT role, role_locked FROM contacts WHERE account_id = ? AND contact_id = ?",
                (account_id, conv_id),
            ).fetchone()
            if bound_co is not None:
                dirty_company_ids.add(str(bound_co["company_id"]))
                with atomic_transaction(conn):
                    conn.execute(
                        """
                        INSERT INTO conversation_watermarks (account_id, conversation_id, scene_type, last_scanned_msg_id, last_scanned_at, updated_at)
                        VALUES (?, ?, 'merchant_chat', ?, ?, ?)
                        ON CONFLICT(account_id, conversation_id) DO UPDATE SET
                            scene_type = 'merchant_chat',
                            last_scanned_msg_id = excluded.last_scanned_msg_id,
                            last_scanned_at = excluded.last_scanned_at,
                            updated_at = excluded.updated_at
                        """,
                        (account_id, conv_id, newest_msg_id, now, now),
                    )
                conversations_scanned += 1
                continue
            if peer is not None and bool(peer["role_locked"]) and peer["role"] != "merchant":
                with atomic_transaction(conn):
                    conn.execute(
                        """
                        INSERT INTO conversation_watermarks (account_id, conversation_id, scene_type, scene_locked, last_scanned_msg_id, last_scanned_at, updated_at)
                        VALUES (?, ?, 'noise', 1, ?, ?, ?)
                        ON CONFLICT(account_id, conversation_id) DO UPDATE SET
                            last_scanned_msg_id = excluded.last_scanned_msg_id,
                            last_scanned_at = excluded.last_scanned_at,
                            updated_at = excluded.updated_at
                        """,
                        (account_id, conv_id, newest_msg_id, now, now),
                    )
                continue

        # Check upfront if this group already has bound companies so cross-cycle short confirmations ('好' / '可以') mark them dirty
        existing_group_companies: list[str] = []
        bound_group_cids_to_co: dict[str, str] = {}
        if cv["kind"] == "group":
            for r in conn.execute(
                """
                SELECT m.contact_id, cc.company_id
                FROM members m
                JOIN company_contacts cc ON cc.account_id = m.account_id AND cc.contact_id = m.contact_id
                WHERE m.account_id = ? AND m.conversation_id = ?
                """,
                (account_id, conv_id),
            ).fetchall():
                cid_str = str(r["contact_id"])
                coid_str = str(r["company_id"])
                bound_group_cids_to_co[cid_str] = coid_str
                if coid_str not in existing_group_companies:
                    existing_group_companies.append(coid_str)

        # Skip LLM entirely if EVERY message in this delta is trivial greeting/emoji/friend-verify noise
        has_substantive_in_delta = any(
            str(m["sender_id"] or "") not in purged
            and not is_trivial_noise_message(str(m["body"] or ""), str(m["kind"] or "text"))
            for m in new_msgs
        )
        substantive_lines = []
        if has_substantive_in_delta:
            for m in new_msgs:
                body = str(m["body"] or "").strip()
                mkind = str(m["kind"] or "text")
                if is_bare_visual_noise(body, mkind):
                    continue
                if not body:
                    body = f"[{mkind}消息]"
                sender_id = str(m["sender_id"] or "")
                if not sender_id or sender_id in purged:
                    continue
                sender_name = (
                    "我方"
                    if m["is_self"]
                    else (str(m["custom_remark"] or "").strip() or str(m["remark"] or "").strip() or str(m["nickname"] or "").strip() or sender_id)
                )
                substantive_lines.append(
                    {
                        "msg_id": str(m["message_id"]),
                        "sender_id": "SELF" if m["is_self"] else sender_id,
                        "sender_name": sender_name,
                        "known_role": "self" if m["is_self"] else str(m["role"] or "unknown"),
                        "text": body[:220],
                    }
                )

        if not substantive_lines:
            if existing_group_companies:
                is_multi_grp = (cv["scene_type"] == "multi_merchant_group")
                for m in new_msgs:
                    sid = str(m["sender_id"] or "")
                    if not sid or sid in purged:
                        continue
                    body = str(m["body"] or "")
                    mkind = str(m["kind"] or "text")
                    if is_bare_visual_noise(body, mkind) or is_friend_verify_only(body):
                        continue
                    if is_multi_grp:
                        if sid in bound_group_cids_to_co:
                            dirty_company_ids.add(bound_group_cids_to_co[sid])
                    else:
                        dirty_company_ids.update(existing_group_companies)
            with atomic_transaction(conn):
                conn.execute(
                    """
                    INSERT INTO conversation_watermarks (account_id, conversation_id, scene_type, last_scanned_msg_id, last_scanned_at, updated_at)
                    VALUES (?, ?, COALESCE(?, 'unknown'), ?, ?, ?)
                    ON CONFLICT(account_id, conversation_id) DO UPDATE SET
                        last_scanned_msg_id = excluded.last_scanned_msg_id,
                        last_scanned_at = excluded.last_scanned_at,
                        updated_at = excluded.updated_at
                    """,
                    (account_id, conv_id, cv["scene_type"], newest_msg_id, now, now),
                )
            continue

        l1_payload = json.dumps(
            {
                "conversation_id": conv_id,
                "kind": cv["kind"],
                "title": cv["title"],
                "previous_scene": cv["scene_type"] or "unknown",
                "messages": substantive_lines,
            },
            ensure_ascii=False,
        )
        if conn.in_transaction:
            conn.commit()
        raw_out = await llm_caller(L1_ROUTER_PROMPT, l1_payload)
        parsed = L1RouterOutput.model_validate(raw_out if isinstance(raw_out, dict) else extract_json(str(raw_out)))
        scene = parsed.scene_type if parsed.scene_type in VALID_SCENES else "unknown"
        conversations_scanned += 1

        if cv["kind"] == "group":
            for g_co_id in existing_group_companies:
                dirty_company_ids.add(g_co_id)

        with atomic_transaction(conn):
            # Mark unlocked supply/internal contacts as provider/unknown without overwriting locked roles
            for sup_cid in parsed.supply_or_internal_ids:
                sc = (sup_cid or "").strip()
                if not sc or sc == "SELF" or sc in purged:
                    continue
                c_row = conn.execute(
                    "SELECT role, role_locked FROM contacts WHERE account_id = ? AND contact_id = ? AND is_self = 0",
                    (account_id, sc),
                ).fetchone()
                has_co = conn.execute(
                    "SELECT 1 FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                    (account_id, sc),
                ).fetchone()
                if c_row is not None and not c_row["role_locked"] and has_co is None and c_row["role"] == "unknown":
                    next_role = "platform" if scene == "internal_group" else "provider"
                    conn.execute(
                        "UPDATE contacts SET role = ?, role_source = 'ai', role_version = role_version + 1 WHERE account_id = ? AND contact_id = ?",
                        (next_role, account_id, sc),
                    )

            # Route demand-side merchant speakers (NEVER creating a company from group title!)
            if scene not in ("provider_group", "internal_group", "noise"):
                for dm in parsed.demand_merchants:
                    sid = (dm.sender_id or "").strip()
                    if not sid or sid == "SELF" or sid in purged:
                        continue
                    c_row = conn.execute(
                        "SELECT * FROM contacts WHERE account_id = ? AND contact_id = ? AND is_self = 0 AND identity_state = 'active'",
                        (account_id, sid),
                    ).fetchone()
                    if c_row is None:
                        continue
                    # Hard anti-resurrection guard: locked non-merchant never seeds or suggests
                    if bool(c_row["role_locked"]) and c_row["role"] != "merchant":
                        continue
                    if is_bot_name(str(c_row["nickname"] or "")):
                        continue

                    bound = conn.execute(
                        "SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                        (account_id, sid),
                    ).fetchone()
                    if bound is not None:
                        dirty_company_ids.add(str(bound["company_id"]))
                        continue

                    # Dedicated single-customer docking group with 1 existing company -> suggest colleague merge instead of card explosion!
                    if scene == "dedicated_group" and len(existing_group_companies) == 1:
                        target_co_id = existing_group_companies[0]
                        conn.execute(
                            """
                            INSERT INTO company_merge_suggestions (
                                account_id, company_id, candidate_contact_id, shared_conversation_id, status, created_at
                            ) VALUES (?, ?, ?, ?, 'pending', ?)
                            ON CONFLICT(account_id, company_id, candidate_contact_id) DO NOTHING
                            """,
                            (account_id, target_co_id, sid, conv_id, now),
                        )
                        merge_suggestions_added += 1
                        dirty_company_ids.add(target_co_id)
                        continue

                    seeded_co_id = ensure_seed_company_for_contact(conn, account_id, sid)
                    if seeded_co_id:
                        companies_seeded += 1
                        dirty_company_ids.add(seeded_co_id)
                        if cv["kind"] == "group" and seeded_co_id not in existing_group_companies:
                            existing_group_companies.append(seeded_co_id)

            lock_muted = 1 if scene in ("provider_group", "internal_group") and not existing_group_companies else 0
            conn.execute(
                """
                INSERT INTO conversation_watermarks (
                    account_id, conversation_id, scene_type, scene_locked,
                    last_scanned_msg_id, last_scanned_at, topic_hint, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, conversation_id) DO UPDATE SET
                    scene_type = excluded.scene_type,
                    scene_locked = MAX(conversation_watermarks.scene_locked, excluded.scene_locked),
                    last_scanned_msg_id = excluded.last_scanned_msg_id,
                    last_scanned_at = excluded.last_scanned_at,
                    topic_hint = excluded.topic_hint,
                    updated_at = excluded.updated_at
                """,
                (account_id, conv_id, scene, lock_muted, newest_msg_id, now, parsed.topic_hint[:80], now),
            )

    return {
        "conversations_scanned": conversations_scanned,
        "companies_seeded": companies_seeded,
        "merge_suggestions_added": merge_suggestions_added,
        "dirty_company_ids": sorted(dirty_company_ids),
    }


async def refresh_company_rolling_state(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    llm_caller: LlmCaller,
) -> dict[str, Any]:
    """L2 per-company Rolling-Memory updater (`State + Delta -> New State`)."""
    co = conn.execute(
        "SELECT * FROM companies WHERE account_id = ? AND company_id = ?",
        (account_id, company_id),
    ).fetchone()
    if co is None:
        raise KeyError("company_not_found")

    cids = [
        str(r["contact_id"])
        for r in conn.execute(
            "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?",
            (account_id, company_id),
        ).fetchall()
    ]
    if not cids:
        return {"updated": False, "reason": "no_contacts"}

    cph = ",".join("?" for _ in cids)
    # Gather conversations where company contacts have private chats or authored messages
    group_ids = [
        str(r["conversation_id"])
        for r in conn.execute(
            f"""
            SELECT DISTINCT m.conversation_id
            FROM messages m
            JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
            LEFT JOIN conversation_watermarks wm ON wm.account_id = v.account_id AND wm.conversation_id = v.conversation_id
            WHERE m.account_id = ? AND v.kind = 'group'
              AND COALESCE(wm.excluded, 0) = 0
              AND m.sender_id IN ({cph})
              AND m.kind NOT IN ('system', 'revoke')
            """,
            [account_id, *cids],
        ).fetchall()
    ]
    all_rooms = list(dict.fromkeys([*cids, *group_ids]))
    rph = ",".join("?" for _ in all_rooms)

    last_analyzed_at = co["last_analyzed_at"]
    if last_analyzed_at:
        delta_rows = conn.execute(
            f"""
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body,
                   v.kind AS conv_kind, COALESCE(v.title, '') AS conv_title,
                   c.is_self, c.role, c.custom_remark, c.remark, c.nickname
            FROM messages m
            JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ? AND m.conversation_id IN ({rph})
              AND m.kind NOT IN ('system', 'revoke')
              AND m.sent_at > ?
            ORDER BY m.sent_at ASC, m.message_id ASC
            LIMIT 60
            """,
            [account_id, *all_rooms, last_analyzed_at],
        ).fetchall()
    else:
        recent_rows = conn.execute(
            f"""
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body,
                   v.kind AS conv_kind, COALESCE(v.title, '') AS conv_title,
                   c.is_self, c.role, c.custom_remark, c.remark, c.nickname
            FROM messages m
            JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ? AND m.conversation_id IN ({rph})
              AND m.kind NOT IN ('system', 'revoke')
            ORDER BY m.sent_at DESC, m.message_id DESC
            LIMIT 50
            """,
            [account_id, *all_rooms],
        ).fetchall()
        delta_rows = list(reversed(recent_rows))

    # Filter multi-merchant public group noise to messages authored by company contacts or self/platform within context
    multi_groups = {
        str(r["conversation_id"])
        for r in conn.execute(
            f"SELECT conversation_id FROM conversation_watermarks WHERE account_id = ? AND conversation_id IN ({rph}) AND scene_type = 'multi_merchant_group'",
            [account_id, *all_rooms],
        ).fetchall()
    }

    delta_lines = []
    latest_msg_at = co["last_message_at"]
    for r in delta_rows:
        if r["conversation_id"] in multi_groups and not r["is_self"] and r["sender_id"] not in cids:
            continue
        body = str(r["body"] or "").strip()
        rkind = str(r["kind"] or "text")
        if is_bare_visual_noise(body, rkind):
            continue
        if not body:
            body = f"[{rkind}消息]"
        ts = str(r["sent_at"] or "")
        if ts and (not latest_msg_at or ts > latest_msg_at):
            latest_msg_at = ts
        if r["is_self"]:
            speaker_tag = "我方"
        elif r["sender_id"] in cids:
            nm = str(r["custom_remark"] or "").strip() or str(r["remark"] or "").strip() or str(r["nickname"] or "").strip() or str(r["sender_id"])
            speaker_tag = f"商家:{nm}"
        elif r["role"] == "platform":
            speaker_tag = "平台同事"
        else:
            speaker_tag = "服务商/群友"
        room_tag = "私聊" if r["conv_kind"] == "private" else f"群:{r['conv_title'] or r['conversation_id']}"
        delta_lines.append(
            {
                "msg_id": str(r["message_id"]),
                "time": ts,
                "room": room_tag,
                "speaker": speaker_tag,
                "text": body[:240],
            }
        )

    shops = [
        dict(r)
        for r in conn.execute(
            "SELECT shop_id, shop_name, merchant_entity_id, route_note FROM company_shops WHERE account_id = ? AND company_id = ?",
            (account_id, company_id),
        ).fetchall()
    ]
    shipments = [
        dict(r)
        for r in conn.execute(
            "SELECT shipment_id, shop_id, event_date, status, order_no, channel, cargo_summary, target_warehouse, quote_note FROM company_shipments WHERE account_id = ? AND company_id = ? ORDER BY event_date DESC LIMIT 15",
            (account_id, company_id),
        ).fetchall()
    ]
    open_ai_todos = [
        dict(r)
        for r in conn.execute(
            "SELECT todo_id, kind, title, reason, due_date FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open' AND source = 'ai'",
            (account_id, company_id),
        ).fetchall()
    ]

    has_active_company_context = bool(
        (co["rolling_memory"] or "").strip()
        or co["stage"] != "新建联"
        or shipments
        or open_ai_todos
    )
    relevant_delta_rows = [
        r
        for r in delta_rows
        if not (r["conversation_id"] in multi_groups and not r["is_self"] and r["sender_id"] not in cids)
    ]
    if has_active_company_context:
        has_l2_substantive = any(
            not is_bare_visual_noise(str(r["body"] or ""), str(r["kind"] or "text"))
            and not is_friend_verify_only(str(r["body"] or ""))
            for r in relevant_delta_rows
        )
    else:
        has_l2_substantive = any(
            not is_trivial_noise_message(str(r["body"] or ""), str(r["kind"] or "text"))
            for r in relevant_delta_rows
        )
    if not delta_lines or not has_l2_substantive:
        return {"updated": False, "reason": "empty_delta"}

    co_payload_keys = set(co.keys())
    l2_payload = json.dumps(
        {
            "today": beijing_today().isoformat(),
            "company_name": co["company_name"],
            "name_confirmed": bool(co["name_confirmed"]),
            "current_stage": co["stage"],
            "rolling_memory": co["rolling_memory"],
            "cargo_profile": {
                ck: clean_cargo_value(co[ck], 80) if ck in co_payload_keys else ""
                for ck in CARGO_PROFILE_KEYS
            },
            "bound_shops": shops,
            "active_shipments": shipments,
            "open_ai_todos": open_ai_todos,
            "delta_messages": delta_lines,
        },
        ensure_ascii=False,
    )
    if conn.in_transaction:
        conn.commit()
    raw_out = await llm_caller(L2_COMPANY_MEMORY_PROMPT, l2_payload)
    parsed = L2CompanyDeltaOutput.model_validate(raw_out if isinstance(raw_out, dict) else extract_json(str(raw_out)))

    now = _utc_now()
    consumed_watermark_ts = str(delta_rows[-1]["sent_at"] or "") if delta_rows else now
    if not consumed_watermark_ts:
        consumed_watermark_ts = now
    valid_delta_msg_ids = {d["msg_id"] for d in delta_lines}
    group_titles_lower = {
        str(r["title"] or "").strip().lower()
        for r in conn.execute(
            f"SELECT title FROM conversations WHERE account_id = ? AND conversation_id IN ({rph}) AND kind = 'group'",
            [account_id, *all_rooms],
        ).fetchall()
        if str(r["title"] or "").strip()
    }

    with atomic_transaction(conn):
        # 1. Update rolling memory (hard cap <= 400 chars, filler stripped), structured cargo fields (respecting manual locks), stage, and ai_suggested_name
        cleaned_ai_mem = clean_rolling_memory_text(parsed.updated_rolling_memory, 400)
        cleaned_prev_mem = clean_rolling_memory_text(co["rolling_memory"], 400)
        next_memory = cleaned_ai_mem if parsed.updated_rolling_memory.strip() else cleaned_prev_mem
        if not cleaned_ai_mem and parsed.updated_rolling_memory.strip():
            next_memory = cleaned_prev_mem

        next_stage = co["stage"]
        if not co["stage_locked"] and parsed.recommended_stage in VALID_STAGES:
            next_stage = normalize_stage(parsed.recommended_stage)

        next_suggested = co["ai_suggested_name"]
        next_ev_msg = co["name_evidence_msg_id"]
        cand_name = (parsed.detected_company_name or "").strip()
        if (
            not co["name_confirmed"]
            and cand_name
            and cand_name != co["company_name"]
            and cand_name.lower() not in group_titles_lower
            and "群" not in cand_name
        ):
            next_suggested = cand_name[:60]
            if parsed.name_evidence_msg_id and parsed.name_evidence_msg_id in valid_delta_msg_ids:
                next_ev_msg = parsed.name_evidence_msg_id

        co_keys = set(co.keys())
        cargo_locks: dict[str, bool] = json.loads(co["cargo_locks_json"] or "{}") if "cargo_locks_json" in co_keys else {}
        cargo_cols_sql = ""
        cargo_vals: list[Any] = []
        if "target_markets" in co_keys:
            resolved_cargo: dict[str, str] = {}
            for ck in CARGO_PROFILE_KEYS:
                cur_v = clean_cargo_value(co[ck], 80)
                ai_v = clean_cargo_value(getattr(parsed, ck, ""), 80)
                resolved_cargo[ck] = cur_v if cargo_locks.get(ck) else (ai_v or cur_v)
            cargo_cols_sql = ", " + ", ".join(f"{ck} = ?" for ck in CARGO_PROFILE_KEYS)
            cargo_vals = [resolved_cargo[ck] for ck in CARGO_PROFILE_KEYS]

        conn.execute(
            f"""
            UPDATE companies SET
                rolling_memory = ?, stage = ?, ai_suggested_name = ?,
                name_evidence_msg_id = ?, last_message_at = COALESCE(?, last_message_at),
                last_analyzed_at = ?, updated_at = ?{cargo_cols_sql}
            WHERE account_id = ? AND company_id = ?
            """,
            (
                next_memory,
                next_stage,
                next_suggested,
                next_ev_msg,
                latest_msg_at,
                consumed_watermark_ts,
                now,
                *cargo_vals,
                account_id,
                company_id,
            ),
        )

        # 2. Apply shipment upserts (respects field_locks_json inside create_or_update_shipment)
        for sh in parsed.shipments:
            st = sh.status if sh.status in VALID_SHIPMENT_STATUSES else "intent"
            ch = normalize_channel(sh.channel) if sh.channel not in VALID_CHANNELS else sh.channel
            if not sh.cargo_summary.strip() and not sh.order_no.strip():
                continue
            dk = f"order:{sh.order_no.strip()}" if sh.order_no.strip() else f"ai:{sh.event_date or beijing_today().isoformat()}:{sh.cargo_summary.strip()[:24]}"
            create_or_update_shipment(
                conn,
                account_id,
                company_id,
                shop_id=sh.shop_id,
                event_date=sh.event_date or beijing_today().isoformat(),
                status=st,
                order_no=sh.order_no,
                channel=ch,
                cargo_summary=sh.cargo_summary,
                target_warehouse=sh.target_warehouse,
                quote_note=sh.quote_note,
                evidence_msg_ids=[mid for mid in sh.evidence_msg_ids if mid],
                source="ai",
                dedupe_key=dk,
            )

        # 3. Auto-resolve ONLY source='ai' open todos listed in resolve_todo_ids (NEVER touch source='manual'!)
        if parsed.resolve_todo_ids:
            tph = ",".join("?" for _ in parsed.resolve_todo_ids)
            conn.execute(
                f"""
                UPDATE company_todos
                SET status = 'done', completion_note = 'AI检测到对话已跟进闭环', completed_at = ?, updated_at = ?
                WHERE account_id = ? AND company_id = ?
                  AND source = 'ai' AND status = 'open'
                  AND todo_id IN ({tph})
                """,
                [now, now, account_id, company_id, *parsed.resolve_todo_ids],
            )

        # 4. Upsert new AI recommended todos (skip if company is manually locked in '暂缓')
        refreshed_co = conn.execute(
            "SELECT stage, stage_locked, primary_contact_id FROM companies WHERE account_id = ? AND company_id = ?",
            (account_id, company_id),
        ).fetchone()
        if not (refreshed_co["stage"] == "暂缓" and refreshed_co["stage_locked"]):
            for td in parsed.upsert_todos:
                if not td.title.strip():
                    continue
                kind = td.kind if td.kind in VALID_TODO_KINDS and td.kind != "manual" else "follow_quote"
                create_company_todo(
                    conn,
                    account_id,
                    company_id,
                    title=td.title.strip(),
                    kind=kind,
                    reason=td.reason.strip(),
                    due_date=td.due_date or beijing_today().isoformat(),
                    contact_id=refreshed_co["primary_contact_id"],
                    evidence_msg_id=td.evidence_msg_id,
                    source="ai",
                    dedupe_key=f"ai:{kind}",
                )

    return {"updated": True, "company_id": company_id}


async def run_company_rolling_pipeline_short_conn(
    database_path: Path,
    account_id: str,
    credentials: CredentialStore | None,
    *,
    llm_caller: LlmCaller | None = None,
    max_conversations: int = 35,
    max_companies: int = 25,
) -> dict[str, Any]:
    """Execute deterministic seed pass + L1 incremental scan + L2 per-company rolling refresh using short DB locks."""
    with closing(open_existing_db(database_path)) as conn:
        caller = llm_caller
        if caller is None and credentials is not None:
            try:
                cfg = _load_model_request_config(conn, account_id, credentials)
                caller = _make_default_llm_caller(cfg)
            except ModelCallError:
                caller = None
        if caller is None:
            offline_stats = seed_offline_company_signals(conn, account_id)
            return {
                **offline_stats,
                "conversations_scanned": 0,
                "companies_refreshed": 0,
            }

    with closing(open_existing_db(database_path)) as conn:
        l1_res = await scan_incremental_conversations(
            conn, account_id, llm_caller=caller, max_conversations=max_conversations
        )
        offline_stats = seed_offline_company_signals(conn, account_id)

    # Also include companies that have newer messages than last_analyzed_at
    with closing(open_existing_db(database_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        stale_rows = conn.execute(
            """
            SELECT company_id FROM companies
            WHERE account_id = ?
              AND NOT (stage = '暂缓' AND stage_locked = 1)
              AND last_message_at IS NOT NULL
              AND (last_analyzed_at IS NULL OR last_message_at > last_analyzed_at)
            ORDER BY last_message_at DESC
            LIMIT ?
            """,
            (account_id, max_companies),
        ).fetchall()
        target_companies = list(
            dict.fromkeys([*l1_res["dirty_company_ids"], *(str(r["company_id"]) for r in stale_rows)])
        )[:max_companies]

    refreshed = 0
    for co_id in target_companies:
        try:
            with closing(open_existing_db(database_path)) as conn:
                r = await refresh_company_rolling_state(conn, account_id, co_id, llm_caller=caller)
                if r.get("updated"):
                    refreshed += 1
        except ModelCallError as exc:
            logger.debug("L2 company rolling refresh skipped (%s): %s", co_id, exc)
        except Exception:
            logger.debug("L2 company rolling refresh error (%s)", co_id, exc_info=True)

    return {
        "companies_seeded": offline_stats["companies_seeded"] + l1_res["companies_seeded"],
        "orders_captured": offline_stats["orders_captured"],
        "todos_seeded": offline_stats["todos_seeded"],
        "conversations_scanned": l1_res["conversations_scanned"],
        "companies_refreshed": refreshed,
    }
