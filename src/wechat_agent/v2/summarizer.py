"""v2 极简 AI 整理：兼容 DeepSeek/OpenAI 网关 + 身份辅助识别。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import re
import sqlite3
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from ..model.contracts import ModelCallError
from ..model.credentials import CredentialStore
from ..model.provider_options import deepseek_non_thinking
from ..model.settings import read_saved
from ..source.contracts import ContactKey
from .context_loader import format_transcript, load_merchant_context

logger = logging.getLogger(__name__)

Stage = Literal["待破冰", "需求沟通", "询价中", "方案对接", "备货中", "暂缓", "无效"]
STAGES: tuple[str, ...] = ("待破冰", "需求沟通", "询价中", "方案对接", "备货中", "暂缓", "无效")
VALID_STAGES: set[str] = set(STAGES)
VALID_ROLES: set[str] = {"merchant", "provider", "platform", "unknown"}

SUMMARIZE_PROMPT = """你是跨境电商“欧区半托管头程备货”业务助手。
请阅读商家的【已有档案】和【近期微信沟通】，输出最新状态 JSON。

要求：
1. stage 必须从以下 7 个值中选最符合当前进展的一个：
   - 待破冰 / 需求沟通 / 询价中 / 方案对接 / 备货中 / 暂缓 / 无效
   - 如果对方明确不做欧区/已流失/纯广告推销或无关闲聊，请标为“无效”或“暂缓”。
2. suggested_role：辅助判断对方真实身份（merchant=有发货需求的跨境商家；provider=同行货代/报关行/海外仓服务商；platform=平台方/官方运营；unknown=生活好友/无关人员）。
3. role_reason：若 suggested_role 不是 merchant，用 15 字以内说明判断依据（否则留空）。
4. goods_summary：一句话概括货品/品类/货量（没有则留空）。
5. route_quote：一句话概括目的国/仓库/渠道（海卡、海派、空派）及最新报价或截单要求（没有则留空）。
6. blocker：一句话指出商家当前没下单的最大卡点或顾虑（无明显卡点则留空）。
7. summary：用 40~100 字总结最近沟通进展和下一步该跟进什么。
8. evidence_msg_ids：挑出 1~3 条最能支撑上述结论的消息方括号内 ID（必须是原文里出现过的 ID）。
9. 如果新对话只是闲聊或寒暄，请保留【已有档案】里的有效事实，不要用模糊词覆盖原有精准信息。

仅返回合法 JSON 对象，字段名固定为：stage, suggested_role, role_reason, goods_summary, route_quote, blocker, summary, evidence_msg_ids。"""


class CardUpdate(BaseModel):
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
    saved, _ = read_saved(conn, account_id)
    if not saved:
        raise ModelCallError("model_not_configured", "请先在设置页配置模型")
    api_key = credentials.get(saved["credential_ref"])
    url = _resolve_chat_url(saved["endpoint"])
    model_id = saved["model_id"]

    body: dict = {
        "model": model_id,
        "stream": False,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "max_tokens": min(max_tokens, int(saved.get("max_output_tokens", 2048))),
    }
    if deepseek_non_thinking(url, model_id):
        body["thinking"] = {"type": "disabled"}
    if "reasoner" not in model_id.lower():
        body["temperature"] = 0.2
    if saved.get("response_mode") == "json_object":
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
    # 兼容不支持 response_format=json_object 的模型供应商，自动降级重发一次
    if resp.status_code == 400 and "response_format" in body:
        body_fallback = {k: v for k, v in body.items() if k != "response_format"}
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


async def refresh_merchant_card(
    conn: sqlite3.Connection,
    key: ContactKey,
    credentials: CredentialStore,
    *,
    caller=call_chat_json,
) -> dict:
    """单次调用更新一个商家的促单卡片（受人工锁保护，绝不覆盖 manual_note 与跟进排期）。"""
    ctx = load_merchant_context(conn, key, limit=80)
    existing = conn.execute(
        "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
        (key.account_id, key.contact_id),
    ).fetchone()

    if not ctx.lines:
        return dict(existing) if existing else {
            "account_id": key.account_id,
            "contact_id": key.contact_id,
            "stage": "待破冰",
            "stage_locked": 0,
            "suggested_role": "merchant",
            "role_reason": "",
            "goods_summary": "",
            "route_quote": "",
            "blocker": "",
            "summary": "暂无沟通记录",
            "evidence_msg_ids": "[]",
            "manual_note": "",
            "tracking_numbers": "",
            "next_follow_up_at": None,
            "next_action": "",
            "last_followed_at": None,
        }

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

    raw = await caller(conn, key.account_id, credentials, SUMMARIZE_PROMPT, user_msg)
    parsed = CardUpdate.model_validate(raw)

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
