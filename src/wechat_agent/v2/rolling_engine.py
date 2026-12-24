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

import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Coroutine

from pydantic import BaseModel, Field, model_validator

from ..contacts.classifier import classify_by_rules, is_bot_name
from ..model.contracts import ModelCallError
from ..model.credentials import CredentialStore
from ..storage.db import open_existing_db
from ..time_utils import beijing_day_str, beijing_today
from .company_links import atomic_transaction
from datetime import timedelta
from ..cloud.regions import (
    CLOUD_SHARED_ACCOUNT_ID,
    detect_cross_region_signals,
    strip_quoted_context_for_region_detect,
    extract_regional_orders,
    normalize_region,
    normalize_regional_channel,
)
from .business_agent import (
    _coerce_null_dict_fields,
    _extract_reply_to_msg_id,
    _max_utc_ts,
    _parse_iso_dt,
    heal_bound_company_group_watermarks,
    load_company_contact_aliases,
    load_operator_wxids,
    message_mentions_aliases,
    resolve_company_rooms,
    run_company_business_agent,
    run_company_business_agent_on_conn,
)
from .companies_service import (
    CARGO_PROFILE_KEYS,
    VALID_CHANNELS,
    clean_cargo_value,
    clean_rolling_memory_text,
    clean_shipment_cargo_summary,
    VALID_SHIPMENT_STATUSES,
    VALID_TODO_KINDS,
    create_company_todo,
    create_or_update_shipment,
    ensure_seed_company_for_contact,
    upsert_single_ai_todo,
)
from .context_loader import is_closing_ack
from .effective_comm import is_bare_visual_noise, is_buyer_merchandising_only_message, is_friend_verify_only, is_trivial_noise_message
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
   - `noise`: 亲友生活、纯外部广告营销、与跨境/Temu业务完全无关的闲聊群（**注意：买手较多或类目对接群如“XX类目对接群”内往往有真实跨境商家，绝不能标为 `noise`！应按单商家/多商家归为 `dedicated_group` 或 `multi_merchant_group`，仅在下述 `demand_merchants` 提取时按单条消息过滤非头程事项**）
2. 严格区分【头程物流买方货主（demand_merchants）】、【平台买手/运营同事（platform_ids）】与【卖方物流货代（supply_or_internal_ids）】：
   - 只有明确发起或讨论【自家中国→欧洲/美国头程干线物流需求】（询问海运/班列/卡航/空派/美森/以星/普船/海卡运费时效、报自家待发货盘箱数/体积/重量/柜型、沟通提货清关或 `EU-FH` / `FH` 头程建单）的具体卖家发言人 `sender_id`，才放入 `demand_merchants`！
   - **平台买手/运营识别（放入 `platform_ids`，严禁放入 `demand_merchants`）**：昵称含内部花名工号（`xxx.yyy` 或 `姓名(xxx.yy)`）、`站点咨询`、`半模式`、`邀请码`、`XX日出差信息稍晚回`，或在群内拉群介绍“@头程同事 帮忙对接下这个商家”、审批开站/加站/商品核价的平台买手与运营人员，必须放入 `platform_ids`！
   - **买手侧工作豁免**：仅发送 `Sku ID / Spu ID`、亚马逊等外站竞品`参考链接`、商品供货核价、开站点上架、活动报名的卖家或买手，**严禁**放入 `demand_merchants`！
   - 发布运价表（如“本周卡航特价xx/KG”）、播报清关轨迹、提供物流报价的货代业务员，放入 `supply_or_internal_ids`，**严禁**放入 `demand_merchants`！
   - **严禁**把群聊本身当成商家，也**严禁**因为群名含某商家名就把群内其他未证实身份的发言人当成该商家。

严格输出如下 JSON 对象：
{
  "scene_type": "dedicated_group",
  "topic_hint": "简短会话主题（20字内）",
  "demand_merchants": [
    {"sender_id": "发言人ID", "evidence_msg_id": "消息ID", "reason": "15字内依据"}
  ],
  "platform_ids": ["平台买手或运营同事发言人ID"],
  "supply_or_internal_ids": ["货代服务商发言人ID"]
}"""

L2_COMPANY_MEMORY_PROMPT = """你是平台“欧区头程备货”公司级智能跟进助手（L2）。
你将收到一家客户公司的【当前滚动记忆账本（Rolling Memory）】、【已绑定店铺】、【当前备货记录】、【当前未完成 AI 待办】，以及该公司名下所有微信联系人在私聊与各对接群中的【新增沟通消息 Delta】。

请基于全局上下文输出结构化更新 JSON：
1. `updated_rolling_memory`：提炼为 **2~3 行带短标签的高信噪比要点**（`【最新动态】...\n【报价基准】...\n【跟进重点】...`，**总长严格控制在 160 字以内**；淘汰已过期旧批次且勿重复堆砌“货盘：xxx”；若尚无任何头程业务信息则留空字符串 `""`，**严禁**输出“近期无头程相关有效沟通/平台侧无需介入”等空话）。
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
  "target_markets": "",
  "preferred_channels": "",
  "cargo_category": "",
  "typical_volume": "",
  "latest_quote_summary": "",
  "recommended_stage": "新建联",
  "detected_company_name": "",
  "name_evidence_msg_id": null,
  "shipments": [
    {
      "event_date": "YYYY-MM-DD",
      "shop_id": "",
      "status": "intent",
      "order_no": "",
      "channel": "卡航",
      "cargo_summary": "",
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

    @model_validator(mode="before")
    @classmethod
    def _clean_nulls(cls, data: Any) -> Any:
        return _coerce_null_dict_fields(data, str_fields=("sender_id", "reason"))


class L1RouterOutput(BaseModel):
    scene_type: str = "unknown"
    topic_hint: str = ""
    demand_merchants: list[L1DemandSpeaker] = Field(default_factory=list)
    platform_ids: list[str] = Field(default_factory=list)
    supply_or_internal_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _clean_nulls(cls, data: Any) -> Any:
        res = _coerce_null_dict_fields(
            data,
            str_fields=("scene_type", "topic_hint"),
            list_fields=("demand_merchants", "platform_ids", "supply_or_internal_ids"),
        )
        if isinstance(res, dict):
            for lk in ("platform_ids", "supply_or_internal_ids"):
                if isinstance(res.get(lk), list):
                    res[lk] = [str(x) for x in res[lk] if x]
        return res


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

AGENT_FAILURE_COOLDOWN_SECONDS = 900.0
AGENT_POISON_FAILURE_THRESHOLD = 3
MAX_AGENT_CONCURRENCY = 4
_AGENT_FAILURE_STATE: dict[tuple[str, str], tuple[int, float]] = {}


def reset_agent_failure_cooldowns() -> None:
    _AGENT_FAILURE_STATE.clear()


def expire_agent_failure_cooldowns_for_test() -> None:
    for key, (cnt, _) in list(_AGENT_FAILURE_STATE.items()):
        _AGENT_FAILURE_STATE[key] = (cnt, 0.0)


def is_company_in_failure_cooldown(account_id: str, company_id: str) -> bool:
    entry = _AGENT_FAILURE_STATE.get((account_id, company_id))
    if entry is None:
        return False
    _, until = entry
    return time.monotonic() < until


def clear_company_agent_failure(account_id: str, company_id: str) -> None:
    _AGENT_FAILURE_STATE.pop((account_id, company_id), None)


def record_company_agent_failure(database_path: Path, account_id: str, company_id: str) -> None:
    from datetime import timedelta

    prev_cnt = _AGENT_FAILURE_STATE.get((account_id, company_id), (0, 0.0))[0]
    next_cnt = prev_cnt + 1
    _AGENT_FAILURE_STATE[(account_id, company_id)] = (next_cnt, time.monotonic() + AGENT_FAILURE_COOLDOWN_SECONDS)
    if next_cnt >= AGENT_POISON_FAILURE_THRESHOLD:
        tomorrow_iso = (beijing_today() + timedelta(days=1)).isoformat()
        try:
            with closing(open_existing_db(database_path)) as conn:
                with atomic_transaction(conn):
                    co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
                    if "pending_agent_trigger" in co_cols:
                        conn.execute(
                            """
                            UPDATE companies
                            SET pending_agent_trigger = '',
                                last_analyzed_at = COALESCE(last_message_at, last_analyzed_at),
                                next_review_at = COALESCE(next_review_at, ?)
                            WHERE account_id = ? AND company_id = ?
                            """,
                            (tomorrow_iso, account_id, company_id),
                        )
        except Exception:
            logger.debug("record_company_agent_failure cleanup skipped", exc_info=True)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _make_default_llm_caller(config: dict) -> LlmCaller:
    async def _call(system_prompt: str, user_content: str) -> dict[str, Any]:
        return await _post_chat_json(config, system_prompt, user_content, max_tokens=2400)

    return _call



def _region_default_receiver(conn: sqlite3.Connection, region: str) -> str | None:
    try:
        row = conn.execute(
            "SELECT default_receiver_user_id FROM region_configs WHERE region = ?",
            (normalize_region(region),),
        ).fetchone()
        return str(row["default_receiver_user_id"]) if (row and row["default_receiver_user_id"]) else None
    except sqlite3.OperationalError:
        return None


def _resolve_conv_region_and_owner(
    conn: sqlite3.Connection,
    account_id: str,
    conv_id: str,
    collector_wxid: str = "",
) -> tuple[str, str | None]:
    cwx = (collector_wxid or "").strip()
    if not cwx and conv_id.startswith("priv:"):
        parts = conv_id.split(":", 2)
        if len(parts) == 3:
            cwx = parts[1].strip()
    try:
        if cwx:
            row = conn.execute(
                "SELECT default_region, owner_user_id FROM collector_accounts WHERE collector_wxid = ?",
                (cwx,),
            ).fetchone()
            if row is not None:
                reg = normalize_region(str(row["default_region"] or "eu"))
                own = str(row["owner_user_id"]) if row["owner_user_id"] else _region_default_receiver(conn, reg)
                return reg, own
        grp_row = conn.execute(
            """
            SELECT ca.default_region, ca.owner_user_id
            FROM conversation_collectors cc
            JOIN collector_accounts ca ON ca.collector_wxid = cc.collector_wxid
            WHERE cc.account_id = ? AND cc.conversation_id = ?
            ORDER BY cc.first_seen_at ASC, cc.collector_wxid ASC
            LIMIT 1
            """,
            (account_id, conv_id),
        ).fetchone()
        if grp_row is not None:
            reg = normalize_region(str(grp_row["default_region"] or "eu"))
            own = str(grp_row["owner_user_id"]) if grp_row["owner_user_id"] else _region_default_receiver(conn, reg)
            return reg, own
    except sqlite3.OperationalError:
        pass
    return "eu", _region_default_receiver(conn, "eu")


def _resolve_private_peer_cid(conv_id: str, peer_contact_id: str = "") -> str:
    pc = (peer_contact_id or "").strip()
    if pc:
        return pc
    if conv_id.startswith("priv:"):
        parts = conv_id.split(":", 2)
        if len(parts) == 3 and parts[2].strip():
            return parts[2].strip()
    return conv_id


def _stamp_dirty_companies(conn: sqlite3.Connection, account_id: str, dirty_ids: set[str], now: str) -> None:
    if not dirty_ids:
        return
    co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    if "dirty_since" not in co_cols:
        return
    dph = ",".join("?" for _ in dirty_ids)
    with atomic_transaction(conn):
        conn.execute(
            f"UPDATE companies SET dirty_since = COALESCE(dirty_since, ?) WHERE account_id = ? AND company_id IN ({dph})",
            [now, account_id, *sorted(dirty_ids)],
        )


def seed_offline_company_signals(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    only_contact_ids: set[str] | None = None,
    only_company_ids: set[str] | None = None,
) -> dict[str, int]:
    """Zero-token deterministic baseline:
    1) Ensure all active role='merchant' contacts belong to a Company;
    2) Extract explicit EU-FH order numbers authored in company conversations into company_shipments;
    3) Ensure unanswered 1:1 private merchant inquiries or 0-todo newly seeded merchants have an open todo.
    """
    is_scoped = only_contact_ids is not None or only_company_ids is not None
    if not is_scoped:
        heal_bound_company_group_watermarks(conn, account_id)
    purged = load_purged_contact_ids(conn, account_id)
    operator_map = load_operator_wxids(conn)
    seeded_count = 0
    orders_captured = 0
    todos_seeded = 0
    today_iso = beijing_today().isoformat()
    now = _utc_now()

    from .effective_comm import has_explicit_merchant_remark

    scoped_cids = sorted(c for c in (only_contact_ids or set()) if c)
    if is_scoped and not scoped_cids:
        unknown_candidates = []
    elif is_scoped:
        uc_ph = ",".join("?" for _ in scoped_cids)
        unknown_candidates = conn.execute(
            f"""
            SELECT contact_id, custom_remark, remark, nickname
            FROM contacts
            WHERE account_id = ? AND contact_id IN ({uc_ph})
              AND is_self = 0 AND identity_state = 'active' AND role = 'unknown' AND role_locked = 0
            """,
            [account_id, *scoped_cids],
        ).fetchall()
    else:
        unknown_candidates = conn.execute(
            """
            SELECT contact_id, custom_remark, remark, nickname
            FROM contacts
            WHERE account_id = ? AND is_self = 0 AND identity_state = 'active' AND role = 'unknown' AND role_locked = 0
            """,
            (account_id,),
        ).fetchall()
    promoted_ids: list[str] = []
    for ur in unknown_candidates:
        ucid = str(ur["contact_id"])
        if ucid in purged or ucid in operator_map:
            continue
        if has_explicit_merchant_remark(ur["custom_remark"], ur["remark"], ur["nickname"]):
            promoted_ids.append(ucid)
    if promoted_ids:
        with atomic_transaction(conn):
            for ucid in promoted_ids:
                conn.execute(
                    """
                    UPDATE contacts
                    SET role = 'merchant',
                        role_source = 'rule',
                        role_reason = '备注显式标记商家',
                        role_classified_at = ?,
                        role_version = role_version + 1
                    WHERE account_id = ? AND contact_id = ? AND role = 'unknown' AND role_locked = 0
                    """,
                    (now, account_id, ucid),
                )

    if is_scoped and not scoped_cids:
        merchant_rows = []
    elif is_scoped:
        mc_ph = ",".join("?" for _ in scoped_cids)
        merchant_rows = conn.execute(
            f"""
            SELECT contact_id FROM contacts
            WHERE account_id = ? AND contact_id IN ({mc_ph})
              AND is_self = 0 AND identity_state = 'active' AND role = 'merchant'
            """,
            [account_id, *scoped_cids],
        ).fetchall()
    else:
        merchant_rows = conn.execute(
            """
            SELECT contact_id FROM contacts
            WHERE account_id = ? AND is_self = 0 AND identity_state = 'active' AND role = 'merchant'
            """,
            (account_id,),
        ).fetchall()
    merchant_cids = [
        str(r["contact_id"])
        for r in merchant_rows
        if r["contact_id"] not in purged and str(r["contact_id"]) not in operator_map
    ]
    pending_merge_cids = (
        {
            str(r[0])
            for r in conn.execute(
                "SELECT candidate_contact_id FROM company_merge_suggestions WHERE account_id = ? AND status IN ('pending', 'dismissed')",
                (account_id,),
            ).fetchall()
        }
        if merchant_cids
        else set()
    )
    seeded_co_ids: set[str] = set()
    for cid in merchant_cids:
        if cid in pending_merge_cids:
            continue
        already = conn.execute(
            "SELECT 1 FROM company_contacts WHERE account_id = ? AND contact_id = ?",
            (account_id, cid),
        ).fetchone()
        co_id = ensure_seed_company_for_contact(conn, account_id, cid, require_messages=True)
        if co_id:
            seeded_co_ids.add(str(co_id))
            if already is None:
                seeded_count += 1

    # Sync last_message_at, EU-FH orders, and unanswered private chat signals per company
    if is_scoped:
        target_co_ids = set(only_company_ids or set()) | seeded_co_ids
        if scoped_cids:
            cc_ph = ",".join("?" for _ in scoped_cids)
            for cr in conn.execute(
                f"SELECT DISTINCT company_id FROM company_contacts WHERE account_id = ? AND contact_id IN ({cc_ph})",
                [account_id, *scoped_cids],
            ).fetchall():
                target_co_ids.add(str(cr["company_id"]))
        if target_co_ids:
            co_list = sorted(target_co_ids)
            co_ph = ",".join("?" for _ in co_list)
            companies = conn.execute(
                f"SELECT * FROM companies WHERE account_id = ? AND company_id IN ({co_ph})",
                [account_id, *co_list],
            ).fetchall()
        else:
            companies = []
    else:
        companies = conn.execute(
            "SELECT * FROM companies WHERE account_id = ?",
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
        cids_set = set(cids)
        co_region = normalize_region(str(co["region"] or "eu")) if "region" in co.keys() else "eu"
        all_rooms, multi_groups = resolve_company_rooms(conn, account_id, cids, company_id=co_id)
        primary_rooms = [rm for rm in all_rooms if rm not in multi_groups] or list(cids)
        priv_room_set = {rm for rm in primary_rooms if rm in cids_set or rm.startswith("priv:")}
        ded_group_ids = set(primary_rooms) - priv_room_set
        rph = ",".join("?" for _ in primary_rooms)
        cph = ",".join("?" for _ in cids)
        prev_wm = str(co["last_message_at"] or "")
        last_an_raw = str(co["last_analyzed_at"] or "")
        open_td_cnt_pre = int(
            conn.execute(
                "SELECT COUNT(*) FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open'",
                (account_id, co_id),
            ).fetchone()[0]
        )
        query_wm = prev_wm
        if open_td_cnt_pre == 0 and prev_wm:
            prev_dt = _parse_iso_dt(prev_wm)
            an_dt = _parse_iso_dt(last_an_raw)
            if an_dt is None:
                query_wm = ""
            elif prev_dt is not None and prev_dt > an_dt:
                query_wm = last_an_raw
        msgs = conn.execute(
            f"""
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body,
                   COALESCE(c.is_self, 0) AS is_self, COALESCE(c.role, 'unknown') AS role
            FROM messages m
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ?
              AND (m.conversation_id IN ({rph}) OR m.sender_id IN ({cph}))
              AND m.kind NOT IN ('system', 'revoke')
              AND (? = '' OR julianday(m.sent_at) > julianday(?))
            ORDER BY julianday(m.sent_at) DESC, m.message_id DESC
            LIMIT 60
            """,
            [account_id, *primary_rooms, *cids, query_wm, query_wm],
        ).fetchall()
        if not msgs:
            continue

        latest_ts = _max_utc_ts(prev_wm, str(msgs[0]["sent_at"] or ""))
        co_last_an_dt = _parse_iso_dt(str(co["last_analyzed_at"] or ""))
        with atomic_transaction(conn):
            if latest_ts:
                conn.execute(
                    "UPDATE companies SET last_message_at = ? WHERE account_id = ? AND company_id = ?",
                    (latest_ts, account_id, co_id),
                )
            if not co["name_confirmed"] and not str(co["ai_suggested_name"] or "").strip():
                from .business_agent import (
                    _LOGISTICS_PROVIDER_NAME_RE,
                    _MERCHANT_SELF_INTRO_CO_RE,
                    _STANDALONE_LTD_CO_RE,
                    _clean_company_name_from_group_title,
                )

                seed_cand_name = ""
                seed_ev_mid: str | None = None
                co_cur_name = str(co["company_name"] or "").strip()
                for m_row in reversed(msgs):
                    if str(m_row["sender_id"] or "") not in cids_set:
                        continue
                    b_txt = str(m_row["body"] or "")
                    for pat in (_MERCHANT_SELF_INTRO_CO_RE, _STANDALONE_LTD_CO_RE):
                        mm = pat.search(b_txt)
                        if mm:
                            cand_s = mm.group(1).strip()
                            if (
                                len(cand_s) >= 3
                                and cand_s != co_cur_name
                                and "群" not in cand_s
                                and not _LOGISTICS_PROVIDER_NAME_RE.search(cand_s)
                            ):
                                r_dec = classify_by_rules(cand_s)
                                if r_dec is None or r_dec.role not in ("provider", "platform"):
                                    seed_cand_name = cand_s[:60]
                                    seed_ev_mid = str(m_row["message_id"])
                                    break
                    if seed_cand_name:
                        break
                if not seed_cand_name and ded_group_ids:
                    dg_ph = ",".join("?" for _ in ded_group_ids)
                    for gr_row in conn.execute(
                        f"SELECT title FROM conversations WHERE account_id = ? AND conversation_id IN ({dg_ph}) AND kind = 'group'",
                        [account_id, *ded_group_ids],
                    ).fetchall():
                        cand_g = _clean_company_name_from_group_title(str(gr_row["title"] or ""))
                        if cand_g and cand_g != co_cur_name:
                            r_dec_g = classify_by_rules(cand_g)
                            if r_dec_g is None or r_dec_g.role not in ("provider", "platform"):
                                seed_cand_name = cand_g[:60]
                                break
                if seed_cand_name:
                    conn.execute(
                        "UPDATE companies SET ai_suggested_name = ?, name_evidence_msg_id = COALESCE(?, name_evidence_msg_id) WHERE account_id = ? AND company_id = ?",
                        (seed_cand_name, seed_ev_mid, account_id, co_id),
                    )

            # Deterministic full-history EU-FH / US-FH regional order capture with +-6 neighbor context window
            from ..contacts.classifier import extract_canonical_provider_name
            from .business_agent import _CONCRETE_DEMAND_QTY_OR_CONTAINER_RE, _CONCRETE_WAREHOUSE_OR_PICKUP_RE, _QUOTE_EVIDENCE_RE

            fh_cand_rows = conn.execute(
                f"""
                SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body
                FROM messages m
                WHERE m.account_id = ?
                  AND (m.conversation_id IN ({rph}) OR m.sender_id IN ({cph}))
                  AND m.kind NOT IN ('system', 'revoke')
                  AND (m.body LIKE '%FH%' OR m.body LIKE '%fh%')
                ORDER BY julianday(m.sent_at) ASC, m.message_id ASC
                LIMIT 500
                """,
                [account_id, *primary_rooms, *cids],
            ).fetchall()
            for m in fh_cand_rows:
                body_txt = str(m["body"] or "")
                orders = extract_regional_orders(body_txt, co_region)
                if not orders:
                    continue
                ev_day = beijing_day_str(str(m["sent_at"])) if m["sent_at"] else today_iso
                m_conv = str(m["conversation_id"] or "")
                m_ts = str(m["sent_at"] or "")
                for ord_no in orders:
                    ex = conn.execute(
                        "SELECT 1 FROM company_shipments WHERE account_id = ? AND company_id = ? AND order_no = ?",
                        (account_id, co_id, ord_no),
                    ).fetchone()
                    if ex is not None:
                        continue

                    before_ctx = conn.execute(
                        """
                        SELECT m.message_id, m.sender_id, m.sent_at, m.body,
                               COALESCE(c.role, 'unknown') AS role,
                               COALESCE(NULLIF(trim(c.custom_remark), ''), NULLIF(trim(c.remark), ''), NULLIF(trim(c.nickname), ''), '') AS disp
                        FROM messages m
                        LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
                        WHERE m.account_id = ? AND m.conversation_id = ?
                          AND m.kind NOT IN ('system', 'revoke')
                          AND julianday(m.sent_at) <= julianday(?)
                        ORDER BY julianday(m.sent_at) DESC, m.message_id DESC
                        LIMIT 7
                        """,
                        (account_id, m_conv, m_ts),
                    ).fetchall()
                    after_ctx = conn.execute(
                        """
                        SELECT m.message_id, m.sender_id, m.sent_at, m.body,
                               COALESCE(c.role, 'unknown') AS role,
                               COALESCE(NULLIF(trim(c.custom_remark), ''), NULLIF(trim(c.remark), ''), NULLIF(trim(c.nickname), ''), '') AS disp
                        FROM messages m
                        LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
                        WHERE m.account_id = ? AND m.conversation_id = ?
                          AND m.kind NOT IN ('system', 'revoke')
                          AND julianday(m.sent_at) > julianday(?)
                          AND m.message_id != ?
                        ORDER BY julianday(m.sent_at) ASC, m.message_id ASC
                        LIMIT 6
                        """,
                        (account_id, m_conv, m_ts, str(m["message_id"])),
                    ).fetchall()
                    ctx_win = [*reversed(before_ctx), *after_ctx]
                    ctx_blob = " \n ".join(str(r["body"] or "") for r in ctx_win)

                    ch = normalize_regional_channel(body_txt, co_region) or normalize_regional_channel(ctx_blob, co_region)
                    prov_name = ""
                    # 1) Check explicit mention in order message or window ("走云途", "九方")
                    window_providers: list[str] = []
                    for cr_w in ctx_win:
                        if str(cr_w["role"]) == "provider" and str(cr_w["disp"]):
                            cp = extract_canonical_provider_name(str(cr_w["disp"]))
                            if cp and cp not in window_providers:
                                window_providers.append(cp)
                    for cand_p in (*window_providers, "云途货运", "云途", "九方通逊", "九方", "递四方", "燕文", "纵腾", "安骏物流", "安骏", "万邦速达", "万邦"):
                        short_k = cand_p[:2]
                        if short_k and short_k in body_txt:
                            prov_name = next((wp for wp in window_providers if short_k in wp), cand_p)
                            break
                    if not prov_name and len(window_providers) == 1:
                        prov_name = window_providers[0]
                    elif not prov_name and window_providers:
                        # Pick closest preceding provider speaker
                        for cr_prev in before_ctx:
                            if str(cr_prev["role"]) == "provider" and str(cr_prev["disp"]):
                                prov_name = extract_canonical_provider_name(str(cr_prev["disp"]))
                                if prov_name:
                                    break

                    wh_val = ""
                    for cr_w in (m, *before_ctx, *after_ctx):
                        wb = str(cr_w["body"] or "")
                        wm = re.search(
                            r"((?:德国|波兰|法国|西班牙|意大利|英国|美西|美东)?\s*(?:DTM|HAJ|FRA|BER|LEJ|WRO|KTW|POZ|BHX|MAD|CDG|MXP|ONT|LAX|LGB|SAV|NYC)\d+|德国仓|波兰仓|法国仓|英国仓|西班牙仓|意大利仓)",
                            wb,
                            re.I,
                        )
                        if wm:
                            wh_val = re.sub(r"\s+", "", wm.group(1))[:32]
                            break

                    q_val = ""
                    for cr_w in (*before_ctx, *after_ctx):
                        wb = str(cr_w["body"] or "")
                        qm = re.search(r"(\d+(?:\.\d+)?\s*(?:元|rmb|usd)?\s*/\s*(?:kg|KG|cbm|CBM|方|公斤)(?:\s*(?:包税|含税|自税))?)", wb)
                        if qm:
                            q_val = re.sub(r"\s+", "", qm.group(1))[:48]
                            break

                    cs_val = clean_shipment_cargo_summary(body_txt, from_raw_order_msg=True)
                    if not cs_val:
                        for cr_w in before_ctx:
                            if str(cr_w["sender_id"] or "") in cids_set:
                                wb = str(cr_w["body"] or "")
                                if _CONCRETE_DEMAND_QTY_OR_CONTAINER_RE.search(wb) and not extract_regional_orders(wb, co_region):
                                    cand_cs = clean_shipment_cargo_summary(wb, from_raw_order_msg=False)
                                    if cand_cs:
                                        cs_val = cand_cs[:80]
                                        break

                    create_or_update_shipment(
                        conn,
                        account_id,
                        co_id,
                        event_date=ev_day,
                        status="ordered",
                        order_no=ord_no,
                        provider_name=prov_name,
                        channel=ch,
                        cargo_summary=cs_val,
                        target_warehouse=wh_val,
                        quote_note=q_val,
                        evidence_msg_ids=[str(m["message_id"])],
                        source="ai",
                        dedupe_key=f"order:{ord_no}",
                    )
                    orders_captured += 1

            # If paused ('暂缓' locked), skip automatic todo seeding
            if co["stage"] == "暂缓" and co["stage_locked"]:
                continue

            co_keys = set(co.keys())
            fmode = str(co["followup_mode"] or "active") if "followup_mode" in co_keys else "active"
            priv_msgs = [m for m in msgs if str(m["conversation_id"]) in priv_room_set]

            # 0-Token price_card_pool outbound auto-close: ONLY when ALL new messages across ALL rooms are 1:1 private
            # outbound messages from self closing an open campaign/icebreak todo (zero group activity, zero non-self speakers)
            non_noise_msgs = [
                m
                for m in msgs
                if not is_bare_visual_noise(str(m["body"] or ""), str(m["kind"] or "text"))
                and not is_friend_verify_only(str(m["body"] or ""))
            ]
            if (
                fmode == "price_card_pool"
                and non_noise_msgs
                and all(str(m["conversation_id"]) in priv_room_set and (bool(m["is_self"]) or str(m["sender_id"]) in operator_map) for m in non_noise_msgs)
                and not any(extract_regional_orders(str(m["body"] or ""), co_region) for m in non_noise_msgs)
            ):
                latest_self_ts = max((str(m["sent_at"] or "") for m in non_noise_msgs), default="")
                if latest_self_ts:
                    closed_cur = conn.execute(
                        """
                        UPDATE company_todos
                        SET status = 'done', completion_note = '微信已发送价卡/触达，待商家回复',
                            completed_at = ?, updated_at = ?
                        WHERE account_id = ? AND company_id = ? AND status = 'open' AND source = 'ai'
                          AND kind IN ('campaign', 'icebreak') AND updated_at <= ?
                        """,
                        (now, now, account_id, co_id, latest_self_ts),
                    )
                    if closed_cur.rowcount > 0:
                        next_an_ts = _max_utc_ts(last_an_raw, latest_ts)
                        conn.execute(
                            "UPDATE companies SET last_analyzed_at = ? WHERE account_id = ? AND company_id = ?",
                            (next_an_ts or latest_ts, account_id, co_id),
                        )
                        continue

            open_td_cnt = conn.execute(
                "SELECT COUNT(*) FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open'",
                (account_id, co_id),
            ).fetchone()[0]

            has_substantive_msg = any(
                not is_trivial_noise_message(str(m["body"] or ""), str(m["kind"] or "text"))
                and not is_buyer_merchandising_only_message(str(m["body"] or ""))
                for m in msgs
            )
            # Check latest unanswered 1:1 private OR dedicated docking group inquiry from bound merchant
            seeded_here = False
            last_priv_dt = _parse_iso_dt(str(priv_msgs[0]["sent_at"] or "")) if priv_msgs else None
            is_recent_within_30d = (
                last_priv_dt is None
                or (datetime.now(timezone.utc) - last_priv_dt) <= timedelta(days=30)
            )
            if priv_msgs and is_recent_within_30d:
                last_priv = priv_msgs[0]
                last_body = str(last_priv["body"] or "").strip()
                if (
                    last_priv["sender_id"] in cids_set
                    and not is_closing_ack(last_body)
                    and not is_trivial_noise_message(last_body, str(last_priv["kind"] or "text"))
                    and not is_buyer_merchandising_only_message(last_body)
                ):
                    if open_td_cnt == 0:
                        upsert_single_ai_todo(
                            conn,
                            account_id,
                            co_id,
                            title=f"回复客户消息：{last_body[:36]}",
                            kind="reply_inquiry",
                            reason="客户私聊最新消息尚未回复",
                            due_date=today_iso,
                            contact_id=str(last_priv["sender_id"]),
                            evidence_msg_id=str(last_priv["message_id"]),
                            inbound_merchant_msg=True,
                        )
                        if "followup_mode" in co_keys and fmode in ("price_card_pool", "dormant"):
                            conn.execute(
                                "UPDATE companies SET followup_mode = 'active' WHERE account_id = ? AND company_id = ?",
                                (account_id, co_id),
                            )
                        todos_seeded += 1
                        seeded_here = True

            if not seeded_here and open_td_cnt == 0 and ded_group_ids:
                ded_msgs = [
                    m
                    for m in msgs
                    if str(m["conversation_id"]) in ded_group_ids
                    and not is_bare_visual_noise(str(m["body"] or ""), str(m["kind"] or "text"))
                ]
                if ded_msgs:
                    _concrete_price_re = re.compile(
                        r"\d+(?:\.\d+)?\s*(?:/|\+|元/|块/|rmb/|usd/)\s*(?:\d+(?:\.\d+)?\s*)*\s*(?:kg|cbm|方|公斤|柜|票)"
                        r"|\d{3,5}\s*(?:元|美金|usd)?\s*/\s*(?:cbm|方|柜)",
                        re.IGNORECASE,
                    )
                    anchor_idx: int | None = None
                    top_conv = str(ded_msgs[0]["conversation_id"])
                    same_conv_ded = [m for m in ded_msgs if str(m["conversation_id"]) == top_conv]
                    for idx_m, cand_m in enumerate(same_conv_ded[:4]):
                        cand_sid = str(cand_m["sender_id"] or "")
                        cand_body = str(cand_m["body"] or "").strip()
                        if cand_sid in cids_set:
                            anchor_idx = idx_m
                            break
                        # If a subsequent non-merchant message already quoted concrete prices or an EU-FH order, inquiry was answered!
                        if _concrete_price_re.search(cand_body) or extract_regional_orders(cand_body, co_region):
                            break
                    if anchor_idx is not None:
                        last_ded = same_conv_ded[anchor_idx]
                        last_ded_dt = _parse_iso_dt(str(last_ded["sent_at"] or ""))
                        is_unanalyzed = (co_last_an_dt is None) or (last_ded_dt is not None and last_ded_dt > co_last_an_dt)
                        last_ded_body = str(last_ded["body"] or "").strip()
                        already_handled_td = conn.execute(
                            """
                            SELECT 1 FROM company_todos
                            WHERE account_id = ? AND company_id = ?
                              AND status IN ('done', 'dismissed')
                              AND (evidence_msg_id = ? OR julianday(updated_at) >= julianday(?))
                            LIMIT 1
                            """,
                            (account_id, co_id, str(last_ded["message_id"]), str(last_ded["sent_at"] or "")),
                        ).fetchone()
                        if (
                            is_unanalyzed
                            and already_handled_td is None
                            and not is_closing_ack(last_ded_body)
                            and not is_trivial_noise_message(last_ded_body, str(last_ded["kind"] or "text"))
                            and not is_buyer_merchandising_only_message(last_ded_body)
                        ):
                            burst_parts: list[str] = []
                            for dm in same_conv_ded[anchor_idx:]:
                                if str(dm["sender_id"] or "") not in cids_set:
                                    break
                                b_part = re.sub(r"\s+", " ", str(dm["body"] or "").strip())
                                if b_part and not is_trivial_noise_message(b_part, str(dm["kind"] or "text")):
                                    burst_parts.append(b_part)
                                if len(burst_parts) >= 3:
                                    break
                            summary_snip = " · ".join(reversed(burst_parts)) if burst_parts else last_ded_body
                            todo_kind = "chase_provider" if anchor_idx > 0 else "reply_inquiry"
                            todo_prefix = "催服务商核价并回复群内询盘" if anchor_idx > 0 else "回复客户群内询盘"
                            upsert_single_ai_todo(
                                conn,
                                account_id,
                                co_id,
                                title=f"{todo_prefix}：{summary_snip[:36]}",
                                kind=todo_kind,
                                reason="客户在对接群发出新询盘/催报价，尚未报出具体单价",
                                due_date=today_iso,
                                contact_id=str(last_ded["sender_id"]),
                                evidence_msg_id=str(last_ded["message_id"]),
                                inbound_merchant_msg=True,
                            )
                            if "followup_mode" in co_keys and fmode in ("price_card_pool", "dormant"):
                                conn.execute(
                                    "UPDATE companies SET followup_mode = 'active' WHERE account_id = ? AND company_id = ?",
                                    (account_id, co_id),
                                )
                            todos_seeded += 1
                            seeded_here = True

            if not seeded_here and open_td_cnt == 0 and co["stage"] == "新建联" and fmode != "price_card_pool" and has_substantive_msg:
                upsert_single_ai_todo(
                    conn,
                    account_id,
                    co_id,
                    title="破冰了解欧区头程备货计划与常走渠道",
                    kind="icebreak",
                    reason="新识别商家，尚未建立跟进待办",
                    due_date=today_iso,
                    contact_id=cids[0],
                    evidence_msg_id=str(msgs[0]["message_id"]),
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
    max_concurrency: int = MAX_AGENT_CONCURRENCY,
) -> dict[str, Any]:
    """L1 full-conversation incremental watermark scanner with 30-day forward initial pagination,
    multi-operator `'我方(同事名)'` formatting, private `priv:*` peer mapping, and EU/US cross-region spillover.
    """
    heal_bound_company_group_watermarks(conn, account_id)
    purged = load_purged_contact_ids(conn, account_id)
    operator_map = load_operator_wxids(conn)
    now = _utc_now()
    conv_cols = {r[1] for r in conn.execute("PRAGMA table_info(conversations)").fetchall()}
    has_priv_meta = "collector_wxid" in conv_cols and "peer_contact_id" in conv_cols
    cc_cols = {r[1] for r in conn.execute("PRAGMA table_info(company_contacts)").fetchall()}
    has_cc_region = "region" in cc_cols

    # Compute 30-day initial L1 lookback cutoff
    max_msg_row = conn.execute(
        "SELECT MAX(sent_at) AS max_ts FROM messages WHERE account_id = ? AND kind NOT IN ('system', 'revoke')",
        (account_id,),
    ).fetchone()
    max_msg_dt = _parse_iso_dt(str(max_msg_row["max_ts"] or "")) if max_msg_row else None
    if account_id == CLOUD_SHARED_ACCOUNT_ID or operator_map:
        now_dt = datetime.now(timezone.utc)
        ref_dt = max(now_dt, max_msg_dt) if max_msg_dt is not None else now_dt
    else:
        ref_dt = max_msg_dt
    cutoff_30d_iso = (
        (ref_dt - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        if ref_dt is not None
        else None
    )

    conversations_scanned = 0
    companies_seeded = 0
    merge_suggestions_added = 0
    dirty_company_ids: set[str] = set()
    total_l1_calls = 0

    priv_select_sql = (
        "COALESCE(v.collector_wxid, '') AS collector_wxid, COALESCE(v.peer_contact_id, '') AS peer_contact_id,"
        if has_priv_meta
        else "'' AS collector_wxid, '' AS peer_contact_id,"
    )
    priv_prio_match = (
        "(cc.contact_id = v.conversation_id OR (COALESCE(v.peer_contact_id, '') != '' AND cc.contact_id = v.peer_contact_id))"
        if has_priv_meta
        else "cc.contact_id = v.conversation_id"
    )

    def _check_and_seed_cross_region(
        sid: str,
        conv_region: str,
        msgs_for_sid: list[sqlite3.Row],
        *,
        already_bound_in_conv_region: bool,
    ) -> tuple[bool, int]:
        """Inspect messages authored by `sid` for opposite-region head-haul signals.
        Returns `(pure_opposite_for_unbound, newly_seeded_count)`.
        """
        nonlocal companies_seeded
        if not has_cc_region or not (account_id == CLOUD_SHARED_ACCOUNT_ID or operator_map):
            return False, 0
        other_reg = "us" if conv_region == "eu" else "eu"
        try:
            suppressed = conn.execute(
                "SELECT 1 FROM cloud_meta WHERE meta_key = ? LIMIT 1",
                (f"suppress_cross_region:{other_reg}:{sid}",),
            ).fetchone()
            if suppressed is not None:
                return False, 0
        except sqlite3.OperationalError:
            pass

        combined_signals: set[str] = set()
        has_sub = False
        for m_item in msgs_for_sid:
            b_txt = strip_quoted_context_for_region_detect(str(m_item["body"] or ""))
            m_k = str(m_item["kind"] or "text")
            if not b_txt or is_trivial_noise_message(b_txt, m_k) or is_buyer_merchandising_only_message(b_txt):
                continue
            has_sub = True
            combined_signals.update(detect_cross_region_signals(b_txt))
        if not has_sub or other_reg not in combined_signals:
            return False, 0

        existing_other = conn.execute(
            "SELECT company_id FROM company_contacts WHERE account_id = ? AND region = ? AND contact_id = ?",
            (account_id, other_reg, sid),
        ).fetchone()
        if existing_other is not None:
            dirty_company_ids.add(str(existing_other["company_id"]))
            return (not already_bound_in_conv_region and conv_region not in combined_signals), 0

        other_owner = _region_default_receiver(conn, other_reg)
        spill_co_id = ensure_seed_company_for_contact(
            conn,
            account_id,
            sid,
            require_messages=True,
            region=other_reg,
            owner_user_id=other_owner,
            lead_source="cross_region",
        )
        added = 0
        if spill_co_id:
            companies_seeded += 1
            added = 1
            dirty_company_ids.add(spill_co_id)
        pure_opp = (not already_bound_in_conv_region) and (conv_region not in combined_signals)
        return pure_opp, added

    # Multi-pass forward loop so newly onboarded conversations with >45 messages in the last 30 days catch up cleanly
    for _pass_idx in range(6):
        if total_l1_calls >= max_conversations:
            break
        convs = conn.execute(
            f"""
            SELECT v.conversation_id, v.kind, COALESCE(v.title, '') AS title,
                   {priv_select_sql}
                   wm.scene_type, COALESCE(wm.scene_locked, 0) AS scene_locked,
                   COALESCE(wm.excluded, 0) AS excluded, wm.last_scanned_msg_id, wm.last_scanned_at,
                   CASE
                       WHEN v.kind = 'private' AND EXISTS (
                           SELECT 1 FROM company_contacts cc
                           WHERE cc.account_id = v.account_id AND {priv_prio_match}
                       ) THEN 0
                       WHEN v.kind = 'group' AND EXISTS (
                           SELECT 1 FROM members mem
                           JOIN company_contacts cc ON cc.account_id = mem.account_id AND cc.contact_id = mem.contact_id
                           WHERE mem.account_id = v.account_id AND mem.conversation_id = v.conversation_id
                       ) THEN 0
                       ELSE 1
                   END AS company_priority
            FROM conversations v
            LEFT JOIN conversation_watermarks wm
              ON wm.account_id = v.account_id AND wm.conversation_id = v.conversation_id
            WHERE v.account_id = ?
              AND COALESCE(wm.excluded, 0) = 0
              AND EXISTS (
                  SELECT 1 FROM messages m_any
                  WHERE m_any.account_id = v.account_id
                    AND m_any.conversation_id = v.conversation_id
                    AND m_any.kind NOT IN ('system', 'revoke')
              )
              AND (
                  wm.last_scanned_msg_id IS NULL
                  OR COALESCE(
                      (
                          SELECT m_lat.message_id
                          FROM messages m_lat
                          WHERE m_lat.account_id = v.account_id
                            AND m_lat.conversation_id = v.conversation_id
                            AND m_lat.kind NOT IN ('system', 'revoke')
                          ORDER BY m_lat.sent_at DESC, m_lat.message_id DESC
                          LIMIT 1
                      ),
                      ''
                  ) != wm.last_scanned_msg_id
              )
            ORDER BY
                company_priority ASC,
                CASE WHEN wm.last_scanned_at IS NULL THEN 0 ELSE 1 END ASC,
                wm.last_scanned_at ASC,
                v.conversation_id ASC
            """,
            (account_id,),
        ).fetchall()

        if not convs:
            break

        pending_l1_jobs: list[dict[str, Any]] = []
        made_watermark_progress = False

        for cv in convs:
            budget_left = max_conversations - total_l1_calls
            if len(pending_l1_jobs) >= budget_left and cv["kind"] != "private":
                break
            conv_id = str(cv["conversation_id"])
            peer_cid = _resolve_private_peer_cid(conv_id, str(cv["peer_contact_id"] or "")) if cv["kind"] == "private" else ""
            if conv_id in purged or (peer_cid and peer_cid in purged):
                continue

            conv_region, conv_owner_id = _resolve_conv_region_and_owner(
                conn, account_id, conv_id, str(cv["collector_wxid"] or "")
            )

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
                    SELECT m.message_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                           c.is_self, c.role, c.role_locked, c.custom_remark, c.remark, c.nickname
                    FROM messages m
                    LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
                    WHERE m.account_id = ? AND m.conversation_id = ?
                      AND m.kind NOT IN ('system', 'revoke')
                      AND (
                          julianday(m.sent_at) > julianday(?)
                          OR (julianday(m.sent_at) = julianday(?) AND m.message_id > COALESCE(?, ''))
                      )
                    ORDER BY julianday(m.sent_at) ASC, m.message_id ASC
                    LIMIT 45
                    """,
                    (account_id, conv_id, anchor_ts, anchor_ts, last_msg_id),
                ).fetchall()
            else:
                # v2.1.17 0->1 full-history initial L1 scan (no 30-day skip cutoff!)
                new_msgs = conn.execute(
                    """
                    SELECT m.message_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                           c.is_self, c.role, c.role_locked, c.custom_remark, c.remark, c.nickname
                    FROM messages m
                    LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
                    WHERE m.account_id = ? AND m.conversation_id = ?
                      AND m.kind NOT IN ('system', 'revoke')
                    ORDER BY julianday(m.sent_at) ASC, m.message_id ASC
                    LIMIT 45
                    """,
                    (account_id, conv_id),
                ).fetchall()
                if not new_msgs:
                    lat_dead = conn.execute(
                        """
                        SELECT message_id FROM messages
                        WHERE account_id = ? AND conversation_id = ? AND kind NOT IN ('system', 'revoke')
                        ORDER BY sent_at DESC, message_id DESC LIMIT 1
                        """,
                        (account_id, conv_id),
                    ).fetchone()
                    if lat_dead is not None:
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
                                (account_id, conv_id, cv["scene_type"], str(lat_dead["message_id"]), now, now),
                            )
                        made_watermark_progress = True
                    continue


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
                made_watermark_progress = True
                continue

            # Fast-path 2: 1-on-1 private chat with an already-bound company contact or locked non-merchant
            if cv["kind"] == "private":
                if has_cc_region:
                    bound_co = conn.execute(
                        "SELECT company_id FROM company_contacts WHERE account_id = ? AND region = ? AND contact_id = ?",
                        (account_id, conv_region, peer_cid),
                    ).fetchone()
                else:
                    bound_co = conn.execute(
                        "SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                        (account_id, peer_cid),
                    ).fetchone()
                peer = conn.execute(
                    "SELECT role, role_locked FROM contacts WHERE account_id = ? AND contact_id = ?",
                    (account_id, peer_cid),
                ).fetchone()
                if bound_co is not None:
                    bound_co_id = str(bound_co["company_id"])
                    # Check 0-token cross-region spillover on inbound peer messages!
                    peer_inbound_msgs = [m for m in new_msgs if str(m["sender_id"] or "") == peer_cid]
                    if peer_inbound_msgs:
                        with atomic_transaction(conn):
                            _check_and_seed_cross_region(
                                peer_cid, conv_region, peer_inbound_msgs, already_bound_in_conv_region=True
                            )
                    co_meta = conn.execute(
                        "SELECT last_analyzed_at FROM companies WHERE account_id = ? AND company_id = ?",
                        (account_id, bound_co_id),
                    ).fetchone()
                    co_last_an = str(co_meta["last_analyzed_at"] or "") if co_meta is not None else ""
                    co_last_an_dt = _parse_iso_dt(co_last_an)
                    has_actionable_priv_delta = any(
                        not is_bare_visual_noise(str(m["body"] or ""), str(m["kind"] or "text"))
                        and not is_friend_verify_only(str(m["body"] or ""))
                        and (
                            co_last_an_dt is None
                            or ((_m_dt := _parse_iso_dt(str(m["sent_at"] or ""))) is not None and _m_dt > co_last_an_dt)
                        )
                        for m in new_msgs
                    )
                    if has_actionable_priv_delta:
                        dirty_company_ids.add(bound_co_id)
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
                    made_watermark_progress = True
                    continue
                if len(pending_l1_jobs) >= budget_left:
                    continue
                if (peer is not None and bool(peer["role_locked"]) and peer["role"] != "merchant") or (peer_cid in operator_map):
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
                    made_watermark_progress = True
                    continue

            # Check upfront if this group already has bound companies
            existing_group_companies: list[str] = []
            bound_group_cids_to_cos: dict[str, list[str]] = {}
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
                    bound_group_cids_to_cos.setdefault(cid_str, []).append(coid_str)
                    if coid_str not in existing_group_companies:
                        existing_group_companies.append(coid_str)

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
                    is_op = bool(m["is_self"]) or (sender_id in operator_map)
                    if is_op:
                        op_nm = operator_map.get(sender_id, "")
                        sender_name = f"我方({op_nm})" if op_nm else "我方"
                    else:
                        sender_name = (
                            str(m["custom_remark"] or "").strip()
                            or str(m["remark"] or "").strip()
                            or str(m["nickname"] or "").strip()
                            or sender_id
                        )
                    substantive_lines.append(
                        {
                            "msg_id": str(m["message_id"]),
                            "sender_id": "SELF" if is_op else sender_id,
                            "sender_name": sender_name,
                            "known_role": "self" if is_op else str(m["role"] or "unknown"),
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
                            if sid in bound_group_cids_to_cos:
                                dirty_company_ids.update(bound_group_cids_to_cos[sid])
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
                made_watermark_progress = True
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
            conversations_scanned += 1
            pending_l1_jobs.append(
                {
                    "cv": cv,
                    "conv_id": conv_id,
                    "peer_cid": peer_cid,
                    "conv_region": conv_region,
                    "conv_owner_id": conv_owner_id,
                    "newest_msg_id": newest_msg_id,
                    "new_msgs": new_msgs,
                    "l1_payload": l1_payload,
                }
            )

        if pending_l1_jobs:
            total_l1_calls += len(pending_l1_jobs)
            if conn.in_transaction:
                conn.commit()
            sem = asyncio.Semaphore(max(1, int(max_concurrency)))

            async def _call_l1_one(job: dict[str, Any]) -> tuple[dict[str, Any], L1RouterOutput | None]:
                async with sem:
                    try:
                        raw_out = await llm_caller(L1_ROUTER_PROMPT, job["l1_payload"])
                        parsed_out = L1RouterOutput.model_validate(
                            raw_out if isinstance(raw_out, dict) else extract_json(str(raw_out))
                        )
                        return job, parsed_out
                    except Exception:
                        logger.debug("L1 router scan skipped (%s)", job["conv_id"], exc_info=True)
                        return job, None

            l1_results = await asyncio.gather(*(_call_l1_one(j) for j in pending_l1_jobs))

            for job, parsed in l1_results:
                if parsed is None:
                    continue
                cv = job["cv"]
                conv_id = job["conv_id"]
                peer_cid = job["peer_cid"]
                conv_region = job["conv_region"]
                conv_owner_id = job["conv_owner_id"]
                newest_msg_id = job["newest_msg_id"]
                new_msgs = job["new_msgs"]
                scene = parsed.scene_type if parsed.scene_type in VALID_SCENES else "unknown"

                existing_group_companies = []
                bound_group_cids_to_cos = {}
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
                        bound_group_cids_to_cos.setdefault(cid_str, []).append(coid_str)
                        if coid_str not in existing_group_companies:
                            existing_group_companies.append(coid_str)

                if cv["kind"] == "group" and scene not in ("provider_group", "internal_group", "noise"):
                    is_multi_scene = (scene == "multi_merchant_group" or cv["scene_type"] == "multi_merchant_group")
                    if is_multi_scene:
                        co_to_cids: dict[str, list[str]] = {}
                        for cid_k, co_list in bound_group_cids_to_cos.items():
                            for co_v in co_list:
                                co_to_cids.setdefault(co_v, []).append(cid_k)
                        co_aliases = {
                            co_v: load_company_contact_aliases(conn, account_id, c_list)[1]
                            for co_v, c_list in co_to_cids.items()
                        }
                        for m in new_msgs:
                            sid = str(m["sender_id"] or "")
                            body = str(m["body"] or "")
                            if sid in bound_group_cids_to_cos:
                                dirty_company_ids.update(bound_group_cids_to_cos[sid])
                            rt = _extract_reply_to_msg_id(m["raw_json"] if "raw_json" in m.keys() else None)
                            if rt:
                                rt_row = conn.execute(
                                    "SELECT sender_id FROM messages WHERE account_id = ? AND message_id = ?",
                                    (account_id, rt),
                                ).fetchone()
                                if rt_row and str(rt_row["sender_id"] or "") in bound_group_cids_to_cos:
                                    dirty_company_ids.update(bound_group_cids_to_cos[str(rt_row["sender_id"])])
                            if "@" in body:
                                for co_v, al_set in co_aliases.items():
                                    if message_mentions_aliases(body, al_set):
                                        dirty_company_ids.add(co_v)
                    else:
                        for g_co_id in existing_group_companies:
                            dirty_company_ids.add(g_co_id)

                with atomic_transaction(conn):
                    for plat_cid in parsed.platform_ids:
                        pc = (plat_cid or "").strip()
                        if not pc or pc == "SELF" or pc in purged or pc in operator_map:
                            continue
                        c_row = conn.execute(
                            "SELECT role, role_locked FROM contacts WHERE account_id = ? AND contact_id = ? AND is_self = 0",
                            (account_id, pc),
                        ).fetchone()
                        has_co = conn.execute(
                            "SELECT 1 FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                            (account_id, pc),
                        ).fetchone()
                        if c_row is not None and not c_row["role_locked"] and has_co is None and c_row["role"] == "unknown":
                            conn.execute(
                                "UPDATE contacts SET role = 'platform', role_source = 'ai', role_version = role_version + 1 WHERE account_id = ? AND contact_id = ?",
                                (account_id, pc),
                            )

                    for sup_cid in parsed.supply_or_internal_ids:
                        sc = (sup_cid or "").strip()
                        if not sc or sc == "SELF" or sc in purged or sc in operator_map:
                            continue
                        c_row = conn.execute(
                            "SELECT role, role_locked, custom_remark, remark, nickname FROM contacts WHERE account_id = ? AND contact_id = ? AND is_self = 0",
                            (account_id, sc),
                        ).fetchone()
                        has_co = conn.execute(
                            "SELECT 1 FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                            (account_id, sc),
                        ).fetchone()
                        if c_row is not None and not c_row["role_locked"] and has_co is None and c_row["role"] == "unknown":
                            disp_sc = (str(c_row["custom_remark"] or "").strip() or str(c_row["remark"] or "").strip() or str(c_row["nickname"] or "").strip())
                            r_dec = classify_by_rules(disp_sc)
                            next_role = r_dec.role if (r_dec and r_dec.role in ("platform", "provider")) else ("platform" if scene == "internal_group" else "provider")
                            conn.execute(
                                "UPDATE contacts SET role = ?, role_source = 'ai', role_version = role_version + 1 WHERE account_id = ? AND contact_id = ?",
                                (next_role, account_id, sc),
                            )

                    if scene not in ("provider_group", "internal_group", "noise"):
                        actual_delta_authors = {
                            str(m["sender_id"] or "").strip()
                            for m in new_msgs
                            if not m["is_self"]
                            and str(m["sender_id"] or "").strip() not in operator_map
                            and not is_trivial_noise_message(str(m["body"] or ""), str(m["kind"] or "text"))
                            and not is_buyer_merchandising_only_message(str(m["body"] or ""))
                        }
                        candidate_sids: list[str] = [
                            (dm.sender_id or "").strip()
                            for dm in parsed.demand_merchants
                            if (dm.sender_id or "").strip() in actual_delta_authors
                        ]
                        if cv["kind"] == "private" and scene == "merchant_chat" and peer_cid and peer_cid not in purged and peer_cid not in operator_map:
                            has_non_buyer_msg = any(
                                not is_trivial_noise_message(str(m["body"] or ""), str(m["kind"] or "text"))
                                and not is_buyer_merchandising_only_message(str(m["body"] or ""))
                                for m in new_msgs
                            )
                            if has_non_buyer_msg and peer_cid not in candidate_sids:
                                candidate_sids.append(peer_cid)

                        for sid in candidate_sids:
                            if not sid or sid == "SELF" or sid in purged or sid in operator_map:
                                continue
                            c_row = conn.execute(
                                "SELECT * FROM contacts WHERE account_id = ? AND contact_id = ? AND is_self = 0 AND identity_state = 'active'",
                                (account_id, sid),
                            ).fetchone()
                            if c_row is None:
                                continue
                            if bool(c_row["role_locked"]) and c_row["role"] != "merchant":
                                continue
                            cand_disp = (
                                str(c_row["custom_remark"] or "").strip()
                                or str(c_row["remark"] or "").strip()
                                or str(c_row["nickname"] or "").strip()
                            )
                            if is_bot_name(cand_disp):
                                continue
                            cand_rule = classify_by_rules(cand_disp) if not bool(c_row["role_locked"]) else None
                            if cand_rule is not None and cand_rule.role in ("platform", "provider"):
                                if c_row["role"] != cand_rule.role:
                                    conn.execute(
                                        "UPDATE contacts SET role = ?, role_source = 'rule', role_reason = ?, role_version = role_version + 1 WHERE account_id = ? AND contact_id = ?",
                                        (cand_rule.role, cand_rule.reason, account_id, sid),
                                    )
                                continue

                            if has_cc_region:
                                bound = conn.execute(
                                    "SELECT company_id FROM company_contacts WHERE account_id = ? AND region = ? AND contact_id = ?",
                                    (account_id, conv_region, sid),
                                ).fetchone()
                            else:
                                bound = conn.execute(
                                    "SELECT company_id FROM company_contacts WHERE account_id = ? AND contact_id = ?",
                                    (account_id, sid),
                                ).fetchone()

                            sid_msgs = [m for m in new_msgs if str(m["sender_id"] or "") == sid]
                            pure_opp, _ = _check_and_seed_cross_region(
                                sid,
                                conv_region,
                                sid_msgs,
                                already_bound_in_conv_region=(bound is not None),
                            )

                            if bound is not None:
                                dirty_company_ids.add(str(bound["company_id"]))
                                continue

                            if pure_opp:
                                continue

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

                            seeded_co_id = ensure_seed_company_for_contact(
                                conn,
                                account_id,
                                sid,
                                require_messages=True,
                                region=conv_region,
                                owner_user_id=conv_owner_id,
                                lead_source="native",
                            )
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
                    made_watermark_progress = True

        if not made_watermark_progress:
            break

    _stamp_dirty_companies(conn, account_id, dirty_company_ids, now)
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
    trigger: str = "new_messages",
) -> dict[str, Any]:
    """Schema 42 L2 entry point: delegates to the bounded Business Follow-up Agent."""
    return await run_company_business_agent_on_conn(
        conn, account_id, company_id, llm_caller=llm_caller, trigger=trigger
    )


def select_prioritized_agent_queue(
    conn: sqlite3.Connection,
    account_id: str,
    *,
    dirty_company_ids: list[str] | None = None,
    exclude_company_ids: set[str] | None = None,
    max_companies: int = 25,
) -> list[tuple[str, str]]:
    """Build the prioritized `(company_id, trigger)` queue with `dirty_since ASC` FIFO fairness."""
    today_iso = beijing_today().isoformat()
    queue: list[tuple[str, str]] = []
    seen: set[str] = set(exclude_company_ids or set())
    co_cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)").fetchall()}
    has_dirty_col = "dirty_since" in co_cols

    def _can_enqueue(cid: str) -> bool:
        return cid not in seen and not is_company_in_failure_cooldown(account_id, cid)

    # Tier 1: Immediate operator actions
    op_rows = conn.execute(
        """
        SELECT company_id, pending_agent_trigger
        FROM companies
        WHERE account_id = ?
          AND COALESCE(pending_agent_trigger, '') != ''
          AND NOT (stage = '暂缓' AND stage_locked = 1)
        ORDER BY COALESCE(last_operator_event_at, updated_at) ASC
        LIMIT ?
        """,
        (account_id, max_companies * 2),
    ).fetchall()
    for r in op_rows:
        cid = str(r["company_id"])
        if _can_enqueue(cid):
            seen.add(cid)
            queue.append((cid, str(r["pending_agent_trigger"])))
            if len(queue) >= max_companies:
                return queue[:max_companies]

    # Tier 2a: Persistent `dirty_since` FIFO queue (fair oldest-dirty-first drain)
    if has_dirty_col:
        fifo_rows = conn.execute(
            """
            SELECT company_id FROM companies
            WHERE account_id = ?
              AND dirty_since IS NOT NULL
              AND NOT (stage = '暂缓' AND stage_locked = 1)
            ORDER BY dirty_since ASC, company_id ASC
            LIMIT ?
            """,
            (account_id, max_companies * 2),
        ).fetchall()
        for r in fifo_rows:
            cid = str(r["company_id"])
            if _can_enqueue(cid):
                seen.add(cid)
                queue.append((cid, "new_messages"))
                if len(queue) >= max_companies:
                    return queue[:max_companies]

    # Tier 2b: In-memory dirty from L1 or stale message watermark
    for cid in (dirty_company_ids or []):
        if _can_enqueue(cid):
            row = conn.execute(
                "SELECT stage, stage_locked FROM companies WHERE account_id = ? AND company_id = ?",
                (account_id, cid),
            ).fetchone()
            if row is not None and not (row["stage"] == "暂缓" and row["stage_locked"]):
                seen.add(cid)
                queue.append((cid, "new_messages"))
                if len(queue) >= max_companies:
                    return queue[:max_companies]

    stale_rows = conn.execute(
        """
        SELECT company_id FROM companies
        WHERE account_id = ?
          AND NOT (stage = '暂缓' AND stage_locked = 1)
          AND last_message_at IS NOT NULL
          AND (last_analyzed_at IS NULL OR julianday(last_message_at) > julianday(last_analyzed_at))
        ORDER BY julianday(last_message_at) DESC
        LIMIT ?
        """,
        (account_id, max_companies * 2),
    ).fetchall()
    for r in stale_rows:
        cid = str(r["company_id"])
        if _can_enqueue(cid):
            seen.add(cid)
            queue.append((cid, "new_messages"))
            if len(queue) >= max_companies:
                return queue[:max_companies]

    # Tier 2.5: Self-heal stranded `active` unconverted companies
    stranded_rows = conn.execute(
        """
        SELECT c.company_id
        FROM companies c
        WHERE c.account_id = ?
          AND c.followup_mode = 'active'
          AND c.stage IN ('需求沟通', '报价促单')
          AND c.next_review_at IS NULL
          AND c.last_message_at IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM company_todos td
              WHERE td.account_id = c.account_id
                AND td.company_id = c.company_id
                AND td.status = 'open'
          )
        ORDER BY julianday(c.last_message_at) DESC
        LIMIT ?
        """,
        (account_id, max_companies),
    ).fetchall()
    for r in stranded_rows:
        cid = str(r["company_id"])
        if _can_enqueue(cid):
            seen.add(cid)
            queue.append((cid, "stranded_heal"))
            if len(queue) >= max_companies:
                return queue[:max_companies]

    # Tier 3: Due silence reviews for active companies with 0 open todos
    due_rows = conn.execute(
        """
        SELECT c.company_id
        FROM companies c
        WHERE c.account_id = ?
          AND c.followup_mode = 'active'
          AND NOT (c.stage = '暂缓' AND c.stage_locked = 1)
          AND c.next_review_at IS NOT NULL
          AND c.next_review_at <= ?
          AND NOT EXISTS (
              SELECT 1 FROM company_todos td
              WHERE td.account_id = c.account_id
                AND td.company_id = c.company_id
                AND td.status = 'open'
          )
        ORDER BY c.next_review_at ASC, c.updated_at ASC
        LIMIT ?
        """,
        (account_id, today_iso, max_companies * 2),
    ).fetchall()
    for r in due_rows:
        cid = str(r["company_id"])
        if _can_enqueue(cid):
            seen.add(cid)
            queue.append((cid, "silence_review"))
            if len(queue) >= max_companies:
                return queue[:max_companies]

    # Tier 4: v2.1.17 0->1 Full-History Backfill for uninitialized companies (throttled to <= 15 per cycle)
    if "history_initialized" in co_cols and len(queue) < max_companies:
        backfill_budget = min(15, max_companies - len(queue))
        bf_rows = conn.execute(
            """
            SELECT c.company_id
            FROM companies c
            WHERE c.account_id = ?
              AND COALESCE(c.history_initialized, 0) = 0
              AND NOT (c.stage = '暂缓' AND c.stage_locked = 1)
              AND (
                  c.last_analyzed_at IS NULL
                  OR COALESCE(c.history_min_msg_ts, '') != ''
                  OR (
                      SELECT COUNT(*) FROM messages m
                      JOIN company_contacts cc ON cc.account_id = m.account_id AND cc.company_id = c.company_id
                      WHERE m.account_id = c.account_id AND (m.sender_id = cc.contact_id OR m.conversation_id = cc.contact_id)
                  ) > 55
              )
            ORDER BY
              EXISTS (
                  SELECT 1 FROM company_shipments sh
                  WHERE sh.account_id = c.account_id AND sh.company_id = c.company_id AND sh.status = 'ordered'
              ) DESC,
              COALESCE(c.last_message_at, c.updated_at, '') DESC
            LIMIT ?
            """,
            (account_id, backfill_budget * 2),
        ).fetchall()
        added_bf = 0
        for r in bf_rows:
            cid = str(r["company_id"])
            if _can_enqueue(cid):
                seen.add(cid)
                queue.append((cid, "history_backfill"))
                added_bf += 1
                if added_bf >= backfill_budget or len(queue) >= max_companies:
                    break

    return queue[:max_companies]


async def run_company_rolling_pipeline_short_conn(
    database_path: Path,
    account_id: str,
    credentials: CredentialStore | None,
    *,
    llm_caller: LlmCaller | None = None,
    max_conversations: int = 60,
    max_companies: int = 40,
    max_concurrency: int = MAX_AGENT_CONCURRENCY,
    on_progress: Callable[[str, int], None] | None = None,
    should_continue: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Execute deterministic seed pass + L1 incremental scan + continuous FIFO Business Agent drain."""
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

    if on_progress is not None:
        on_progress("classify", 0)

    with closing(open_existing_db(database_path)) as conn:
        l1_res = await scan_incremental_conversations(
            conn,
            account_id,
            llm_caller=caller,
            max_conversations=max_conversations,
            max_concurrency=max_concurrency,
        )
        offline_stats = seed_offline_company_signals(conn, account_id)

    refreshed = 0
    attempted_in_run: set[str] = set()
    batch_limit = max(1, int(max_companies))
    sem = asyncio.Semaphore(max(1, int(max_concurrency)))

    for _round_idx in range(10):
        if should_continue is not None and not should_continue():
            break
        with closing(open_existing_db(database_path, readonly=True)) as conn, conn:
            conn.execute("BEGIN")
            target_queue = select_prioritized_agent_queue(
                conn,
                account_id,
                dirty_company_ids=l1_res["dirty_company_ids"],
                exclude_company_ids=attempted_in_run,
                max_companies=batch_limit,
            )

        if not target_queue:
            if _round_idx == 0 and on_progress is not None:
                on_progress("refresh_cards", 0)
            break

        for cid_q, _ in target_queue:
            attempted_in_run.add(cid_q)

        remaining = len(target_queue)
        if on_progress is not None:
            on_progress("refresh_cards", remaining)

        async def _run_one(co_id: str, trig: str) -> bool:
            nonlocal remaining
            async with sem:
                if should_continue is not None and not should_continue():
                    remaining = max(0, remaining - 1)
                    if on_progress is not None:
                        on_progress("refresh_cards", remaining)
                    return False
                try:
                    r = await run_company_business_agent(
                        database_path, account_id, co_id, llm_caller=caller, trigger=trig
                    )
                    if r.get("reason") == "agent_no_commit":
                        return False
                    clear_company_agent_failure(account_id, co_id)
                    return bool(r.get("updated"))
                except ModelCallError as exc:
                    logger.warning("Business Agent company refresh skipped (%s): %s", co_id, exc)
                    record_company_agent_failure(database_path, account_id, co_id)
                    return False
                except Exception:
                    logger.warning("Business Agent company refresh error (%s)", co_id, exc_info=True)
                    record_company_agent_failure(database_path, account_id, co_id)
                    return False
                finally:
                    remaining = max(0, remaining - 1)
                    if on_progress is not None:
                        on_progress("refresh_cards", remaining)

        outcomes = await asyncio.gather(*(_run_one(cid, tr) for cid, tr in target_queue))
        refreshed += sum(1 for ok in outcomes if ok)

    return {
        "companies_seeded": offline_stats["companies_seeded"] + l1_res["companies_seeded"],
        "orders_captured": offline_stats["orders_captured"],
        "todos_seeded": offline_stats["todos_seeded"],
        "conversations_scanned": l1_res["conversations_scanned"],
        "companies_refreshed": refreshed,
    }
