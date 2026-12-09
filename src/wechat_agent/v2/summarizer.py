"""v2 极简 AI 整理：兼容 DeepSeek/OpenAI 网关 + 身份辅助识别 + 短连接落库。"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3
from typing import Literal

import httpx
from pydantic import BaseModel, Field, ValidationError

from ..model.contracts import ModelCallError
from ..model.credentials import CredentialStore
from ..model.provider_options import deepseek_non_thinking
from ..model.settings import read_saved
from ..source.contracts import ContactKey
from ..storage.db import open_existing_db
from .context_loader import format_transcript, load_merchant_context

logger = logging.getLogger(__name__)

Stage = Literal["待破冰", "需求沟通", "询价中", "方案对接", "备货中", "暂缓", "无效"]
STAGES: tuple[str, ...] = ("待破冰", "需求沟通", "询价中", "方案对接", "备货中", "暂缓", "无效")
VALID_STAGES: set[str] = set(STAGES)
VALID_ROLES: set[str] = {"merchant", "provider", "platform", "unknown"}

SUMMARIZE_PROMPT = """你是跨境电商“欧区半托管头程备货”业务助手。
请阅读商家的【已有档案】和【近期微信沟通】（含当前日期），输出最新状态 JSON。

【高价值业务白名单（只提取这些内容）】
- 货品/品类/货量（箱数、方数 CBM、重量、SKU 备货计划）
- 欧区目的国/海外仓/头程渠道（海卡、海派、空派、铁派）与最新报价、时效、截单/入仓要求
- 影响发头程决策的真实卡点（比价、账期、合规/VAT/CE/EPR、等平台审核、等工厂出货）

【无价值噪声黑名单（必须忽略，严禁硬总结为卡点或进展）】
- 日常寒暄、表情、节日问候、闲聊
- 机器人/AI客服自动播报、发面单、打单、尾程派送、售后退件、开票账单杂项
- 与欧区头程备货无关的广告、群公告或他人对话

要求：
1. has_business_update（布尔值，最先判断）：
   - 若【近期微信沟通】中**包含**上述白名单相关的有效进展或明确意向变化，返回 true；
   - 若全是黑名单噪声或无头程相关新进展，必须返回 false，严禁强行编造 blocker 或改写已有事实。
2. stage 必须从以下 7 个值中选最符合当前进展的一个：
   - 待破冰 / 需求沟通 / 询价中 / 方案对接 / 备货中 / 暂缓 / 无效
   - 如果对方明确不做欧区/已流失/纯广告推销，请标为“无效”或“暂缓”。
3. suggested_role：辅助判断对方真实身份（merchant=有发货需求的跨境商家；provider=同行货代/报关行/海外仓服务商；platform=平台方/官方运营；unknown=生活好友/无关人员）。
4. role_reason：若 suggested_role 不是 merchant，用 15 字以内说明判断依据（否则留空）。
5. goods_summary：一句话概括货品/品类/货量（不确定则留空）。
6. route_quote：结合当前日期概括最新目的国/仓库/渠道及报价或截单要求，勿把数月前过期报价当最新报价（没有则留空）。
7. blocker：一句话指出商家当前没下单的最大真实卡点（无明显卡点则留空，严禁把闲聊/杂项写成卡点）。
8. summary：用 40~100 字总结最近头程沟通进展和下一步该跟进什么。
9. evidence_msg_ids：挑出 1~3 条最能支撑上述结论的消息方括号内 ID（必须是原文里出现过的 ID）。

仅返回合法 JSON 对象，字段名固定为：has_business_update, stage, suggested_role, role_reason, goods_summary, route_quote, blocker, summary, evidence_msg_ids。"""


class CardUpdate(BaseModel):
    has_business_update: bool = True
    stage: str = "待破冰"
    suggested_role: str = "merchant"
    role_reason: str = ""
    goods_summary: str = ""
    route_quote: str = ""
    blocker: str = ""
    summary: str = ""
    evidence_msg_ids: list[str] = Field(default_factory=list)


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


def _prepare_refresh(conn: sqlite3.Connection, key: ContactKey):
    ctx = load_merchant_context(conn, key, limit=80)
    existing = conn.execute(
        "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
        (key.account_id, key.contact_id),
    ).fetchone()
    if not ctx.lines or not ctx.has_substantive_content:
        empty = dict(existing) if existing else {
            "account_id": key.account_id,
            "contact_id": key.contact_id,
            "stage": "待破冰",
            "stage_locked": 0,
            "suggested_role": "merchant",
            "role_reason": "",
            "goods_summary": "",
            "route_quote": "",
            "blocker": "",
            "summary": "近期无头程相关有效沟通" if ctx.lines else "暂无沟通记录",
            "evidence_msg_ids": "[]",
            "manual_note": "",
            "tracking_numbers": "",
            "next_follow_up_at": None,
            "next_action": "",
            "last_followed_at": None,
        }
        return empty, None

    old_view = {
        "stage": existing["stage"] if existing else "待破冰",
        "goods_summary": existing["goods_summary"] if existing else "",
        "route_quote": existing["route_quote"] if existing else "",
        "blocker": existing["blocker"] if existing else "",
        "summary": existing["summary"] if existing else "",
    }
    user_msg = (
        f"商家名称：{ctx.merchant_name}\n"
        f"【已有档案】\n{json.dumps(old_view, ensure_ascii=False)}\n\n"
        f"【近期微信沟通（共 {len(ctx.lines)} 条）】\n{format_transcript(ctx.lines)}"
    )
    return None, (ctx, existing, old_view, user_msg)


def _persist_refresh(conn: sqlite3.Connection, key: ContactKey, prepared, raw: dict) -> dict:
    ctx, existing, old_view, _user_msg = prepared
    try:
        parsed = CardUpdate.model_validate(raw)
    except ValidationError as exc:
        raise ModelCallError("output_invalid", f"模型返回字段格式异常: {exc}") from None

    valid_ids = {line.message_id for line in ctx.lines}
    evidence = [mid for mid in parsed.evidence_msg_ids if mid in valid_ids][:3]

    stage_locked = bool(existing["stage_locked"]) if existing else False
    final_stage = (
        existing["stage"]
        if stage_locked
        else (parsed.stage if parsed.stage in VALID_STAGES else old_view["stage"])
    )
    suggested_role = parsed.suggested_role if parsed.suggested_role in VALID_ROLES else "merchant"
    role_reason = parsed.role_reason.strip() if suggested_role != "merchant" else ""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    if not parsed.has_business_update:
        if existing:
            conn.execute(
                """
                UPDATE merchant_cards
                SET last_analyzed_msg_id = ?, last_analyzed_at = ?, updated_at = ?
                WHERE account_id = ? AND contact_id = ?
                """,
                (ctx.last_message_id, now, now, key.account_id, key.contact_id),
            )
        else:
            conn.execute(
                """
                INSERT INTO merchant_cards (
                    account_id, contact_id, stage, stage_locked,
                    goods_summary, route_quote, blocker, summary,
                    evidence_msg_ids, suggested_role, role_reason,
                    last_analyzed_msg_id, last_analyzed_at, updated_at
                ) VALUES (?, ?, '待破冰', 0, '', '', '', '近期无头程相关有效沟通', '[]', ?, ?, ?, ?, ?)
                """,
                (
                    key.account_id, key.contact_id,
                    suggested_role, role_reason,
                    ctx.last_message_id, now, now,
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
            last_analyzed_msg_id, last_analyzed_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(account_id, contact_id) DO UPDATE SET
            stage = CASE WHEN merchant_cards.stage_locked = 1 THEN merchant_cards.stage ELSE excluded.stage END,
            goods_summary = COALESCE(NULLIF(excluded.goods_summary, ''), merchant_cards.goods_summary),
            route_quote   = COALESCE(NULLIF(excluded.route_quote, ''),   merchant_cards.route_quote),
            blocker       = excluded.blocker,
            summary       = COALESCE(NULLIF(excluded.summary, ''),       merchant_cards.summary),
            evidence_msg_ids = excluded.evidence_msg_ids,
            suggested_role = excluded.suggested_role,
            role_reason = excluded.role_reason,
            last_analyzed_msg_id = excluded.last_analyzed_msg_id,
            last_analyzed_at = excluded.last_analyzed_at,
            updated_at = excluded.updated_at
        """,
        (
            key.account_id, key.contact_id, final_stage, int(stage_locked),
            parsed.goods_summary.strip(), parsed.route_quote.strip(),
            parsed.blocker.strip(), parsed.summary.strip(),
            json.dumps(evidence, ensure_ascii=False),
            suggested_role, role_reason,
            ctx.last_message_id, now, now,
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
    caller=call_chat_json,
) -> dict:
    """单次调用更新一个商家的促单卡片（测试/兼容入口）。"""
    empty, prepared = _prepare_refresh(conn, key)
    if empty is not None:
        return empty
    raw = await caller(conn, key.account_id, credentials, SUMMARIZE_PROMPT, prepared[3])
    return _persist_refresh(conn, key, prepared, raw)


async def refresh_merchant_card_short_conn(
    db_path: Path,
    key: ContactKey,
    credentials: CredentialStore,
) -> dict:
    """生产短连接入口：读取上下文后立即释放 SQLite 连接，HTTP 完成后再短连接落库。"""
    with closing(open_existing_db(db_path, readonly=True)) as conn, conn:
        conn.execute("BEGIN")
        empty, prepared = _prepare_refresh(conn, key)
        if empty is not None:
            return empty
        model_cfg = _load_model_request_config(conn, key.account_id, credentials)

    raw = await _post_chat_json(model_cfg, SUMMARIZE_PROMPT, prepared[3])

    with closing(open_existing_db(db_path)) as conn:
        return _persist_refresh(conn, key, prepared, raw)
