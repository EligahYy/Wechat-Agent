"""v2 极简 AI 整理：兼容 DeepSeek/OpenAI 网关 + 身份辅助识别 + 短连接落库。"""
from __future__ import annotations

from contextlib import closing
import hashlib
import uuid
from datetime import date, datetime, timezone
from ..time_utils import beijing_day_str, beijing_today
import json
import logging
from pathlib import Path
import re
import sqlite3
from typing import Literal

import httpx
from pydantic import BaseModel, Field, ValidationError, model_validator

from ..model.contracts import ModelCallError
from ..model.credentials import CredentialStore
from ..model.provider_options import deepseek_non_thinking
from ..model.settings import read_saved
from ..source.contracts import ContactKey
from ..storage.db import open_existing_db
from .company_links import resolve_company_cluster_ids, resolve_primary_contact_id
from .context_loader import format_transcript, load_merchant_context
from .follow_up_rules import ACTIVE_STAGES, STAGES, Stage, VALID_STAGES, clear_open_icebreak_todos, clear_open_verify_intent_todos, clear_presales_ai_todos, normalize_stage
from ..contacts.conversations import resolve_contact_conversations
from .shipment_scanner import (
    backfill_merchant_shipments,
    extract_eu_fh_orders,
    normalize_channel,
    reconcile_single_unverified_intent,
    resolve_cluster_msg_owner,
)

logger = logging.getLogger(__name__)

# Canonical 5 stages imported from follow_up_rules
VALID_ROLES: set[str] = {"merchant", "provider", "platform", "unknown"}
DEMAND_CATEGORIES: tuple[str, ...] = ("发货批次", "备货意向")
VALID_DEMAND_CATEGORIES: set[str] = set(DEMAND_CATEGORIES)
CURRENT_ANALYSIS_VERSION: int = 2

SUMMARIZE_PROMPT = """你是平台“欧区半托管头程备货”产品助手，代表【平台头程产品经理】跟进促单，只关心【平台侧未闭环线索】与【平台发货批次沉淀】，不介入商家与服务商的日常对接细节。
请阅读商家的【已有档案】、【已有待执行待办】和【近期微信沟通】（标注了 `私聊` 或 `群:...`，以及发言人身份：`商家` / `我方` / `服务商` / `平台同事`），输出最新状态 JSON。

【平台头程三渠道口径（严禁使用其他渠道名）】
- 海运 / 班列 / 卡航

【高价值业务白名单】
- 平台发货批次：带 `EU-FH` 开头平台发货单号的备货批次（单号、货品/箱数/方数、目的国、渠道）
- 平台未下单备货意向：尚未出 `EU-FH` 单号、但商家明确提了箱数/方数/重量或目的国的备货计划
- 需平台介入的发货前头程线索：平台政策/补贴减免规则确认、平台系统下单受阻、嫌平台价格高/时效慢面临走外部货代流失、私聊找我方询价或拉群

【严禁生成待办与严禁写入 blocker 的黑名单】
- 三方群日常服务商对接：`服务商` 或 `平台同事` 或 `我方` **已经回复报价/时效/截单**的问题（如商家问什么价格、服务商已回复元/kg），表示已解答闭环，**严禁生成待办**！群内常规订舱留位、入仓操作细节归服务商负责，严禁生成待办。
- 刚提货量无异议的备货意向：只记入 `demand_entries`（`category="备货意向"`），**严禁**为此生成“核实平台未下单”待办（系统满 48 小时未出单会自动巡检提醒）。
- 发货后履约细节：清关单证对接、海关查验进度、船名航次、仓库复测/面单/箱唛、财务付款/账期/开票、尾程派送、售后退件、系统打单接口报错，一律忽略，严禁写入 blocker、demand_entries 或 suggested_todos。
- 日常寒暄、表情、机器人播报、与欧区头程无关的对话。

要求：
1. has_business_update（布尔值，最先判断）：
   - 若【近期微信沟通】中包含上述白名单相关的有效进展、新批次/新意向、或报价已更新，返回 true；
   - 若全是发货后履约杂项或无关寒暄，必须返回 false。
2. stage 必须从以下 5 个值中选最符合当前进展的一个：
   - 新建联 / 需求沟通 / 报价促单 / 已下单 / 暂缓
   - 刚建联尚未聊具体货品标为“新建联”；已沟通品类/目的国但未报价标为“需求沟通”；已报价或正在谈渠道时效/补贴走货方案标为“报价促单”；已有 `EU-FH` 平台发货单号标为“已下单”；明确不做欧区或纯广告推销标为“暂缓”。
3. suggested_role：辅助判断对方真实身份（merchant=有发货需求的跨境商家；provider=同行货代/报关行/海外仓服务商；platform=平台方/官方运营；unknown=生活好友/无关人员）。
4. role_reason：若 suggested_role 不是 merchant，用 15 字以内说明判断依据（否则留空）。
5. goods_summary：一句话概括货品/品类/货量（不确定则留空）。
6. route_quote：结合当前日期概括最新目的国及三渠道（海运/班列/卡航）报价或时效信息（含服务商最新报出的价格；没有则留空）。
7. blocker：一句话指出商家当前【未下 EU-FH 平台单前】需平台关注的阻碍（如待确认平台补贴政策、嫌平台海运慢/卡航贵对比外部货代；若服务商已正常报价推进且无卡点则留空 ""）。
8. summary：用 40~100 字总结最近发货前头程沟通进展（明确写出服务商是否已报价）和下一步平台侧重点。
9. evidence_msg_ids：挑出 1~3 条最能支撑上述结论的消息方括号内 ID（必须是原文里出现过的 ID）。
10. demand_entries（数组，0~5 条）：仅记录明确发货批次或未下单备货意向，每条包含：
    - event_date（YYYY-MM-DD，取对应消息日期）
    - category（仅限 `发货批次` 或 `备货意向`：有 `EU-FH` 单号填 `发货批次`，无单号但有明确箱数/方数计划填 `备货意向`）
    - order_no（如 `EU-FH2611120002013`，无单号填 ""）
    - channel（仅限 `海运` / `班列` / `卡航`，无法判断填 ""）
    - summary（15~60 字精简备货事实：目的国+货量+渠道，严禁写清关/查验/付款细节）
    - evidence_msg_ids（1~2 条原文消息 ID）
11. suggested_todos（数组，0~1 条，最多只允许输出当前最关键的 1 条）：**宁缺毋滥**！仅针对当前**仍未回复闭环**且**必须平台介入**的事项生成待办：
    - 若当前 stage 判定为“已下单”或“暂缓”，suggested_todos 必须返回空数组 `[]`！
    - `(私聊)` 中商家询问欧区头程价格/时效/渠道/拉群且 `我方` 尚未回复；
    - `(群:...)` 中商家询问**平台政策/补贴减免（如平台下单减附加费）/系统下单问题**尚未获解答，或商家嫌平台贵/慢有**走外部货代流失风险**需平台协调，或商家 `@我方` 未回；
    - `(群:...)` 由平台同事/买手刚拉群介绍新商家（stage 仍为 `新建联`），且 `我方` 与 `服务商` 尚未开口破冰了解货品与目的国需求时，可生成 1 条新客破冰待办。
    - 凡已被 `服务商` / `平台同事` / `我方` 回复解答的问题、或【已有待执行待办】中已有的事项，严禁输出！（无待办时返回空数组 `[]`）
    - 每条包含：title（8~50 字明确动作）、due_date（YYYY-MM-DD 或 ""）、evidence_msg_id（触发该待办的原文消息 ID）。

仅返回合法 JSON 对象，字段名固定为：has_business_update, stage, suggested_role, role_reason, goods_summary, route_quote, blocker, summary, evidence_msg_ids, demand_entries, suggested_todos。"""


def _coerce_null_fields(data, list_keys: tuple[str, ...] = (), default_map: dict[str, str] | None = None):
    if not isinstance(data, dict):
        return data
    out = dict(data)
    defaults = default_map or {}
    for k, v in list(out.items()):
        if v is None:
            if k in list_keys:
                out[k] = []
            elif k != "has_business_update":
                out[k] = defaults.get(k, "")
    return out


class DemandEntryDraft(BaseModel):
    event_date: str = ""
    category: str = "备货意向"
    order_no: str = ""
    channel: str = ""
    summary: str = ""
    evidence_msg_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _clean_nulls(cls, data):
        return _coerce_null_fields(data, ("evidence_msg_ids",), {"category": "备货意向"})


class TodoDraft(BaseModel):
    title: str = ""
    due_date: str = ""
    evidence_msg_id: str = ""

    @model_validator(mode="before")
    @classmethod
    def _clean_nulls(cls, data):
        return _coerce_null_fields(data)


class CardUpdate(BaseModel):
    has_business_update: bool = True
    stage: str = "新建联"
    suggested_role: str = "merchant"
    role_reason: str = ""
    goods_summary: str = ""
    route_quote: str = ""
    blocker: str = ""
    summary: str = ""
    evidence_msg_ids: list[str] = Field(default_factory=list)
    demand_entries: list[DemandEntryDraft] = Field(default_factory=list)
    suggested_todos: list[TodoDraft] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _clean_nulls(cls, data):
        return _coerce_null_fields(
            data,
            ("evidence_msg_ids", "demand_entries", "suggested_todos"),
            {"stage": "新建联", "suggested_role": "merchant"},
        )


def extract_json(raw: str) -> dict:
    """宽松提取模型返回的 JSON，兼容带 ```json 代码块或推理标签的输出。"""
    text = (raw or "").strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S)
    if m:
        text = m.group(1)
    else:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ModelCallError("output_invalid", f"模型未返回有效 JSON: {exc}") from None
    if not isinstance(data, dict):
        raise ModelCallError("output_invalid", "模型返回非 JSON 对象")
    return data


def _resolve_chat_url(endpoint: str) -> str:
    ep = endpoint.strip().rstrip("/")
    if ep.endswith("/chat/completions") or ep.endswith("/responses"):
        return ep
    return f"{ep}/chat/completions"


def _load_model_request_config(
    conn: sqlite3.Connection,
    account_id: str,
    credentials: CredentialStore,
) -> dict:
    saved, _ = read_saved(conn, account_id)
    if not saved:
        raise ModelCallError("model_not_configured", "请先在设置页配置模型")
    api_key = credentials.get(saved["credential_ref"])
    return {
        "url": _resolve_chat_url(saved["endpoint"]),
        "api_key": api_key,
        "model_id": saved["model_id"],
        "max_output_tokens": int(saved.get("max_output_tokens", 2048)),
        "response_mode": saved.get("response_mode"),
    }


async def _post_chat_json(
    config: dict,
    system_prompt: str,
    user_content: str,
    *,
    max_tokens: int = 2048,
) -> dict:
    url = config["url"]
    model_id = config["model_id"]
    api_key = config["api_key"]

    body: dict = {
        "model": model_id,
        "stream": False,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "max_tokens": min(max_tokens, config["max_output_tokens"]),
    }
    if deepseek_non_thinking(url, model_id):
        body["thinking"] = {"type": "disabled"}
    if "reasoner" not in model_id.lower():
        body["temperature"] = 0.2
    if config.get("response_mode") == "json_object":
        body["response_format"] = {"type": "json_object"}

    async def _post(payload: dict) -> httpx.Response:
        try:
            async with httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(90.0, connect=15.0),
                trust_env=False,
            ) as client:
                return await client.post(
                    url,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=payload,
                )
        except httpx.ConnectTimeout:
            raise ModelCallError("model_connect_timeout", f"连接模型超时: {url}") from None
        except httpx.TimeoutException:
            raise ModelCallError("model_timeout", "模型响应超时，请稍后重试") from None
        except httpx.HTTPError as exc:
            raise ModelCallError("model_unreachable", f"网络请求模型失败: {exc}") from None

    resp = await _post(body)
    # 兼容不支持 response_format 或 thinking 参数的第三方模型供应商
    if resp.status_code == 400 and ("response_format" in body or "thinking" in body):
        body_fallback = {k: v for k, v in body.items() if k not in {"response_format", "thinking"}}
        resp = await _post(body_fallback)

    if resp.status_code >= 400:
        logger.warning("v2 model error %s %s: %s", resp.status_code, url, resp.text[:300])
        raise ModelCallError("model_http_error", f"模型返回异常 ({resp.status_code}): {resp.text[:200]}")

    try:
        payload = resp.json()
        content = payload["choices"][0]["message"].get("content") or ""
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise ModelCallError("model_response_invalid", f"模型响应结构异常: {exc}") from None

    return extract_json(content)


async def call_chat_json(
    conn: sqlite3.Connection,
    account_id: str,
    credentials: CredentialStore,
    system_prompt: str,
    user_content: str,
    *,
    max_tokens: int = 2048,
) -> dict:
    """复用现有 model_config 与 Keychain，直接发起单次 OpenAI/DeepSeek 兼容请求。"""
    config = _load_model_request_config(conn, account_id, credentials)
    return await _post_chat_json(config, system_prompt, user_content, max_tokens=max_tokens)


def _normalize_card_dict(card: dict) -> dict:
    raw_ev = card.get("evidence_msg_ids")
    if isinstance(raw_ev, str):
        try:
            parsed = json.loads(raw_ev)
            card["evidence_msg_ids"] = parsed if isinstance(parsed, list) else []
        except (ValueError, TypeError):
            card["evidence_msg_ids"] = []
    elif raw_ev is None:
        card["evidence_msg_ids"] = []
    return card


def _prepare_refresh(conn: sqlite3.Connection, key: ContactKey, *, force: bool = False):
    ctx = load_merchant_context(conn, key, limit=80)
    existing = conn.execute(
        "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
        (key.account_id, key.contact_id),
    ).fetchone()
    if (
        not force
        and existing is not None
        and (existing["analysis_version"] or 0) >= CURRENT_ANALYSIS_VERSION
        and ctx.last_message_id
        and existing["last_analyzed_msg_id"]
        and existing["last_analyzed_msg_id"] == ctx.last_message_id
    ):
        return _normalize_card_dict(dict(existing)), None
    if not ctx.lines or not ctx.has_substantive_content:
        empty = _normalize_card_dict(dict(existing)) if existing else {
            "account_id": key.account_id,
            "contact_id": key.contact_id,
            "stage": "新建联",
            "stage_locked": 0,
            "suggested_role": "merchant",
            "role_reason": "",
            "goods_summary": "",
            "route_quote": "",
            "blocker": "",
            "summary": "近期无头程相关有效沟通" if ctx.lines else "暂无沟通记录",
            "evidence_msg_ids": [],
            "manual_note": "",
            "tracking_numbers": "",
            "next_follow_up_at": None,
            "next_action": "",
            "last_followed_at": None,
        }
        return empty, None

    old_view = {
        "stage": normalize_stage(existing["stage"]) if existing else "新建联",
        "goods_summary": existing["goods_summary"] if existing else "",
        "route_quote": existing["route_quote"] if existing else "",
        "blocker": existing["blocker"] if existing else "",
        "summary": existing["summary"] if existing else "",
    }
    _, prep_cluster_ids = resolve_company_cluster_ids(conn, key.account_id, key.contact_id)
    prep_ph = ",".join("?" for _ in prep_cluster_ids)
    open_todos = [
        r["title"]
        for r in conn.execute(
            f"""
            SELECT title FROM merchant_todos
            WHERE account_id=? AND contact_id IN ({prep_ph}) AND status='open'
              AND NOT (source='ai' AND COALESCE(dedupe_key, '') LIKE 'ai|%')
            ORDER BY created_at DESC LIMIT 10
            """,
            [key.account_id, *prep_cluster_ids],
        ).fetchall()
    ]
    user_msg = (
        f"商家名称：{ctx.merchant_name}\n"
        f"【已有档案】\n{json.dumps(old_view, ensure_ascii=False)}\n"
        f"【已有待执行待办（勿重复生成）】\n{json.dumps(open_todos, ensure_ascii=False)}\n\n"
        f"【近期微信沟通（共 {len(ctx.lines)} 条）】\n{format_transcript(ctx.lines)}"
    )
    return None, (ctx, existing, old_view, user_msg)


def _parse_card_update(raw: dict) -> CardUpdate:
    try:
        if hasattr(CardUpdate, "model_validate"):
            return CardUpdate.model_validate(raw)
        # Pydantic v1 fallback for lightweight test environments
        if not isinstance(raw, dict):
            raise ValueError("raw must be dict")
        if "evidence_msg_ids" in raw and not isinstance(raw["evidence_msg_ids"], list):
            raise ValueError("evidence_msg_ids must be list")
        return CardUpdate.parse_obj(raw)
    except (ValidationError, ValueError, TypeError) as exc:
        raise ModelCallError("output_invalid", f"模型返回字段格式异常: {exc}") from None


def _sweep_active_llm_todos(conn: sqlite3.Connection, account_id: str, cluster_ids: list[str]) -> None:
    """清理上一轮模型生成的未完成待办（保留人工 manual、已完成/已忽略历史及巡检 verify_intent:/provider_timeout:/icebreak:）。"""
    ph = ",".join("?" for _ in cluster_ids)
    conn.execute(
        f"""
        DELETE FROM merchant_todos
        WHERE account_id = ?
          AND contact_id IN ({ph})
          AND status IN ('open', 'suggested')
          AND source = 'ai'
          AND COALESCE(dedupe_key, '') LIKE 'ai|%'
        """,
        [account_id, *cluster_ids],
    )


def _persist_refresh(conn: sqlite3.Connection, key: ContactKey, prepared, raw: dict) -> dict:
    ctx, _stale_existing, old_view, _user_msg = prepared
    parsed = _parse_card_update(raw)

    primary_id, cluster_ids = resolve_company_cluster_ids(conn, key.account_id, key.contact_id)
    key = ContactKey(account_id=key.account_id, contact_id=primary_id)

    # 先在可写连接上跑确定性 EU-FH 扫描（锁定首次日期 + 唯一未下单意向核销）
    backfill_merchant_shipments(conn, key.account_id, key.contact_id, commit=False)

    existing = conn.execute(
        "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
        (key.account_id, key.contact_id),
    ).fetchone()

    valid_ids = {line.message_id for line in ctx.lines}
    evidence = [mid for mid in parsed.evidence_msg_ids if mid in valid_ids][:3]
    contact_role_row = conn.execute(
        "SELECT role, role_locked FROM contacts WHERE account_id=? AND contact_id=?",
        (key.account_id, key.contact_id),
    ).fetchone()
    is_locked_merchant = bool(
        contact_role_row and contact_role_row["role"] == "merchant" and contact_role_row["role_locked"]
    )
    if is_locked_merchant:
        suggested_role = "merchant"
        role_reason = ""
    else:
        suggested_role = parsed.suggested_role if parsed.suggested_role in VALID_ROLES else "merchant"
        role_reason = parsed.role_reason.strip() if suggested_role != "merchant" else ""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    prev_stage = normalize_stage(existing["stage"]) if existing else "新建联"
    was_locked = bool(existing["stage_locked"]) if existing else False
    prev_watermark = existing["last_analyzed_msg_id"] if existing else None
    watermark_advanced = bool(prev_watermark and ctx.last_message_id and ctx.last_message_id != prev_watermark)
    _, cluster_ids = resolve_company_cluster_ids(conn, key.account_id, key.contact_id)
    c_ph = ",".join("?" for _ in cluster_ids)
    has_eu_fh_order = bool(
        conn.execute(
            f"""
            SELECT 1 FROM merchant_demand_entries
            WHERE account_id = ? AND contact_id IN ({c_ph})
              AND order_status = 'ordered' AND order_no != ''
            LIMIT 1
            """,
            [key.account_id, *cluster_ids],
        ).fetchone()
    )

    # 暂缓默认静默（含兼容历史「无效」）：不自动唤醒、不生成新建议待办（新 EU-FH 单已由前置扫描唤醒为「已下单」）
    if prev_stage == "暂缓":
        for cid in cluster_ids:
            clear_presales_ai_todos(conn, key.account_id, cid)
        conn.execute(
            """
            UPDATE merchant_cards
            SET stage = '暂缓',
                stage_locked = 1,
                last_analyzed_msg_id = ?,
                last_analyzed_at = ?,
                analysis_version = ?
            WHERE account_id = ? AND contact_id = ?
            """,
            (ctx.last_message_id, now, CURRENT_ANALYSIS_VERSION, key.account_id, key.contact_id),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
            (key.account_id, key.contact_id),
        ).fetchone()
        return dict(row)

    # 计算阶段水线锁定
    norm_parsed_stage = normalize_stage(parsed.stage, default=old_view["stage"])
    if was_locked:
        if watermark_advanced and parsed.has_business_update and norm_parsed_stage in ACTIVE_STAGES:
            final_stage = "已下单" if has_eu_fh_order else norm_parsed_stage
            final_stage_locked = False
        else:
            final_stage = prev_stage
            final_stage_locked = True
    else:
        candidate = norm_parsed_stage if norm_parsed_stage in VALID_STAGES else old_view["stage"]
        final_stage = "已下单" if (has_eu_fh_order and candidate in ACTIVE_STAGES) else candidate
        final_stage_locked = False

    if not parsed.has_business_update:
        if final_stage in {"已下单", "暂缓"}:
            for cid in cluster_ids:
                clear_presales_ai_todos(conn, key.account_id, cid, preserve_verify_intent=(final_stage == "已下单"))
        else:
            _sweep_active_llm_todos(conn, key.account_id, cluster_ids)
            if final_stage != "新建联":
                for cid in cluster_ids:
                    clear_open_icebreak_todos(conn, key.account_id, cid)
            if final_stage not in {"报价促单", "已下单"}:
                for cid in cluster_ids:
                    clear_open_verify_intent_todos(conn, key.account_id, cid)
        if existing:
            conn.execute(
                """
                UPDATE merchant_cards
                SET last_analyzed_msg_id = ?,
                    last_analyzed_at = ?,
                    analysis_version = ?,
                    updated_at = ?
                WHERE account_id = ? AND contact_id = ?
                """,
                (ctx.last_message_id, now, CURRENT_ANALYSIS_VERSION, now, key.account_id, key.contact_id),
            )
        else:
            conn.execute(
                """
                INSERT INTO merchant_cards (
                    account_id, contact_id, stage, stage_locked,
                    goods_summary, route_quote, blocker, summary,
                    evidence_msg_ids, suggested_role, role_reason,
                    last_analyzed_msg_id, last_analyzed_at, analysis_version, updated_at
                ) VALUES (?, ?, '新建联', 0, '', '', '', '近期无头程相关有效沟通', '[]', ?, ?, ?, ?, ?, ?)
                """,
                (
                    key.account_id,
                    key.contact_id,
                    suggested_role,
                    role_reason,
                    ctx.last_message_id,
                    now,
                    CURRENT_ANALYSIS_VERSION,
                    now,
                ),
            )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
            (key.account_id, key.contact_id),
        ).fetchone()
        return dict(row)

    conn.execute(
        """
        INSERT INTO merchant_cards (
            account_id, contact_id, stage, stage_locked,
            goods_summary, route_quote, blocker, summary,
            evidence_msg_ids, suggested_role, role_reason,
            last_analyzed_msg_id, last_analyzed_at, analysis_version, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(account_id, contact_id) DO UPDATE SET
            stage = excluded.stage,
            stage_locked = excluded.stage_locked,
            goods_summary = COALESCE(NULLIF(excluded.goods_summary, ''), merchant_cards.goods_summary),
            route_quote   = COALESCE(NULLIF(excluded.route_quote, ''),   merchant_cards.route_quote),
            blocker       = excluded.blocker,
            summary       = COALESCE(NULLIF(excluded.summary, ''),       merchant_cards.summary),
            evidence_msg_ids = excluded.evidence_msg_ids,
            suggested_role = excluded.suggested_role,
            role_reason = excluded.role_reason,
            last_analyzed_msg_id = excluded.last_analyzed_msg_id,
            last_analyzed_at = excluded.last_analyzed_at,
            analysis_version = excluded.analysis_version,
            updated_at = excluded.updated_at
        """,
        (
            key.account_id,
            key.contact_id,
            final_stage,
            int(final_stage_locked),
            parsed.goods_summary.strip(),
            parsed.route_quote.strip(),
            parsed.blocker.strip(),
            parsed.summary.strip(),
            json.dumps(evidence, ensure_ascii=False),
            suggested_role,
            role_reason,
            ctx.last_message_id,
            now,
            CURRENT_ANALYSIS_VERSION,
            now,
        ),
    )

    msg_date_by_id = {line.message_id: beijing_day_str(line.sent_at) for line in ctx.lines}
    fallback_day = beijing_today().isoformat()

    def _valid_iso_day(val: str | None) -> str | None:
        raw_d = (val or "").strip()
        if not raw_d:
            return None
        try:
            return date.fromisoformat(raw_d[:10]).isoformat()
        except ValueError:
            return None

    rooms_by_member = (
        {
            mid: resolve_contact_conversations(conn, ContactKey(account_id=key.account_id, contact_id=mid))
            for mid in cluster_ids
        }
        if len(cluster_ids) > 1
        else {}
    )

    def _owner_for_evidence(ev_ids: list[str]) -> str:
        if len(cluster_ids) <= 1 or not ev_ids:
            return key.contact_id
        msg_row = conn.execute(
            "SELECT conversation_id, sender_id FROM messages WHERE account_id = ? AND message_id = ?",
            (key.account_id, ev_ids[0]),
        ).fetchone()
        if not msg_row:
            return key.contact_id
        return resolve_cluster_msg_owner(msg_row, key.contact_id, cluster_ids, rooms_by_member)

    for entry in parsed.demand_entries[:5]:
        entry_summary = entry.summary.strip()
        if not entry_summary:
            continue
        ev_list = [mid for mid in entry.evidence_msg_ids if mid in valid_ids][:3]
        ev_day = _valid_iso_day(entry.event_date) or (msg_date_by_id.get(ev_list[0]) if ev_list else None) or fallback_day
        found_orders = extract_eu_fh_orders(entry.order_no or "") or extract_eu_fh_orders(entry_summary)
        order_no = found_orders[0] if found_orders else ""
        channel = normalize_channel(entry.channel or entry_summary)
        entry_owner_cid = _owner_for_evidence(ev_list)

        if order_no:
            cat = "发货批次"
            order_status = "ordered"
            dedupe_key = f"order:{order_no}"
            existing_batch = conn.execute(
                f"""
                SELECT entry_id, source
                FROM merchant_demand_entries
                WHERE account_id = ? AND contact_id IN ({c_ph}) AND order_no = ?
                LIMIT 1
                """,
                [key.account_id, *cluster_ids, order_no],
            ).fetchone()
            if existing_batch:
                if existing_batch["source"] == "ai":
                    conn.execute(
                        """
                        UPDATE merchant_demand_entries
                        SET summary = ?,
                            channel = CASE WHEN ? != '' THEN ? ELSE channel END
                        WHERE entry_id = ?
                        """,
                        (entry_summary[:300], channel, channel, existing_batch["entry_id"]),
                    )
            else:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO merchant_demand_entries (
                        entry_id, account_id, contact_id, event_date, category,
                        summary, evidence_msg_ids, source, dedupe_key,
                        order_no, channel, order_status, resolution_note, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'ai', ?, ?, ?, ?, '', ?)
                    """,
                    (
                        f"de-{uuid.uuid4().hex[:12]}",
                        key.account_id,
                        entry_owner_cid,
                        ev_day,
                        cat,
                        entry_summary[:300],
                        json.dumps(ev_list, ensure_ascii=False),
                        dedupe_key,
                        order_no,
                        channel,
                        order_status,
                        now,
                    ),
                )
                if cur.rowcount > 0:
                    reconcile_single_unverified_intent(conn, key.account_id, key.contact_id, order_no, ev_day)
        else:
            # 备货意向：静默记入备货档案（不即时强塞“核实未下单”待办，满 48h 未出单由巡检自动建立）
            cat = "备货意向"
            order_status = "unverified_intent"
            sig_part = ev_list[0] if ev_list else hashlib.sha1(entry_summary.encode("utf-8")).hexdigest()[:12]
            dedupe_key = f"{ev_day}|备货意向|{sig_part}"
            existing_intent = conn.execute(
                f"""
                SELECT 1
                FROM merchant_demand_entries
                WHERE account_id = ? AND contact_id IN ({c_ph}) AND dedupe_key = ?
                LIMIT 1
                """,
                [key.account_id, *cluster_ids, dedupe_key],
            ).fetchone()
            if not existing_intent:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO merchant_demand_entries (
                        entry_id, account_id, contact_id, event_date, category,
                        summary, evidence_msg_ids, source, dedupe_key,
                        order_no, channel, order_status, resolution_note, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'ai', ?, '', ?, ?, '', ?)
                    """,
                    (
                        f"de-{uuid.uuid4().hex[:12]}",
                        key.account_id,
                        entry_owner_cid,
                        ev_day,
                        cat,
                        entry_summary[:300],
                        json.dumps(ev_list, ensure_ascii=False),
                        dedupe_key,
                        channel,
                        order_status,
                        now,
                    ),
                )

    # 动态收敛：先记录同公司全部成员已被用户忽略/完成/转人工的消息 ID，清理上一轮未确认的 ai|* 建议，再写入最新未闭环建议
    dismissed_msg_ids = {
        r[0]
        for r in conn.execute(
            f"""
            SELECT evidence_msg_id FROM merchant_todos
            WHERE account_id = ? AND contact_id IN ({c_ph}) AND evidence_msg_id IS NOT NULL
              AND (status IN ('dismissed', 'done') OR (status = 'open' AND source = 'manual'))
            """,
            [key.account_id, *cluster_ids],
        ).fetchall()
    }
    _sweep_active_llm_todos(conn, key.account_id, cluster_ids)
    if final_stage != "新建联":
        for cid in cluster_ids:
            clear_open_icebreak_todos(conn, key.account_id, cid)
    if final_stage not in {"报价促单", "已下单"}:
        for cid in cluster_ids:
            clear_open_verify_intent_todos(conn, key.account_id, cid)

    if final_stage in {"已下单", "暂缓"}:
        for cid in cluster_ids:
            clear_presales_ai_todos(conn, key.account_id, cid, preserve_verify_intent=(final_stage == "已下单"))
    else:
        for todo in parsed.suggested_todos[:1]:
            todo_title = todo.title.strip()
            if not todo_title:
                continue
            ev_mid = todo.evidence_msg_id if todo.evidence_msg_id in valid_ids else None
            if ev_mid and ev_mid in dismissed_msg_ids:
                continue
            due = _valid_iso_day(todo.due_date)
            dedupe_key = f"ai|{ev_mid or 'none'}|{hashlib.sha1(todo_title.encode('utf-8')).hexdigest()[:12]}"
            conn.execute(
                """
                INSERT OR IGNORE INTO merchant_todos (
                    todo_id, account_id, contact_id, title, due_date,
                    status, source, evidence_msg_id, completion_note, dedupe_key,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'open', 'ai', ?, '', ?, ?, ?)
                """,
                (
                    f"td-{uuid.uuid4().hex[:12]}",
                    key.account_id,
                    key.contact_id,
                    todo_title[:200],
                    due,
                    ev_mid,
                    dedupe_key,
                    now,
                    now,
                ),
            )

    conn.commit()
    row = conn.execute(
        "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
        (key.account_id, key.contact_id),
    ).fetchone()
    return dict(row)


async def refresh_merchant_card(
    conn: sqlite3.Connection,
    key: ContactKey,
    credentials: CredentialStore,
    *,
    force: bool = False,
    caller=call_chat_json,
) -> dict:
    """单次调用更新一个商家的促单卡片（测试/兼容入口）。"""
    primary_cid = resolve_primary_contact_id(conn, key.account_id, key.contact_id)
    key = ContactKey(account_id=key.account_id, contact_id=primary_cid)
    empty, prepared = _prepare_refresh(conn, key, force=force)
    if empty is not None:
        return empty
    raw = await caller(conn, key.account_id, credentials, SUMMARIZE_PROMPT, prepared[3])
    return _persist_refresh(conn, key, prepared, raw)


async def refresh_merchant_card_short_conn(
    db_path: Path,
    key: ContactKey,
    credentials: CredentialStore,
    *,
    force: bool = False,
) -> dict:
    """生产短连接入口：读取上下文后立即释放 SQLite 连接，HTTP 完成后再短连接落库。"""
    with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        primary_cid = resolve_primary_contact_id(conn, key.account_id, key.contact_id)
        key = ContactKey(account_id=key.account_id, contact_id=primary_cid)
        empty, prepared = _prepare_refresh(conn, key, force=force)
        if empty is not None:
            return empty
        model_cfg = _load_model_request_config(conn, key.account_id, credentials)

    raw = await _post_chat_json(model_cfg, SUMMARIZE_PROMPT, prepared[3])

    with closing(open_existing_db(db_path)) as conn:
        return _persist_refresh(conn, key, prepared, raw)
