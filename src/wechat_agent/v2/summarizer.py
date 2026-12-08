"""v2 极简 AI 整理与催单话术生成：1 个商家 = 1 次模型调用，零快照耦合。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import re
import sqlite3
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from ..model.contracts import ModelCallError
from ..model.credentials import CredentialStore
from ..model.settings import read_saved
from ..source.contracts import ContactKey
from .context_loader import format_transcript, load_merchant_context

Stage = Literal["待破冰", "需求沟通", "询价中", "方案对接", "备货中", "暂缓"]
STAGES: tuple[str, ...] = ("待破冰", "需求沟通", "询价中", "方案对接", "备货中", "暂缓")
VALID_STAGES: set[str] = set(STAGES)

SUMMARIZE_PROMPT = """你是跨境电商“欧区半托管头程备货”业务助手。
请阅读商家的【已有档案】和【近期微信沟通】，输出最新状态 JSON。

要求：
1. stage 必须从以下 6 个值中选最符合当前进展的一个：待破冰、需求沟通、询价中、方案对接、备货中、暂缓。
2. goods_summary：一句话概括货品/品类/货量（没有则留空字符串，不要编造）。
3. route_quote：一句话概括目的国/仓库/渠道（海卡、海派、空派）及最新报价或截单要求（没有则留空）。
4. blocker：一句话指出商家当前没下单的最大卡点或顾虑（如嫌海运慢、比价中、等工厂出货、担心清关查验等；无明显卡点则留空）。
5. summary：用 40~100 字总结最近沟通进展和下一步该跟进什么。
6. evidence_msg_ids：挑出 1~3 条最能支撑上述结论的消息方括号内 ID（必须是原文里出现过的 ID）。
7. 如果新对话只是闲聊或寒暄，请保留【已有档案】里的有效事实，不要用模糊词覆盖原有精准信息。

仅返回合法 JSON 对象，字段名固定为：stage, goods_summary, route_quote, blocker, summary, evidence_msg_ids。"""

DRAFT_PROMPT = """你是跨境电商欧区半托管头程物流的资深运营/BD。
请根据【商家卡片】和【最近沟通原文】，写一条可以直接复制发到微信的催单/跟进话术。

写作原则：
1. 像真人微信聊天，自然、简短（50~95 字），不要有“尊敬的老板”“您好，请问方便吗”这类 AI 模板味。
2. 紧扣上一次聊到的具体细节或卡点（例如报价、截单时间、清关时效、货好时间），给商家一个回复你的理由。
3. 如果最后一条是商家提问我方还没回，先直接承接回答，再顺势推进下单。
4. 仅返回合法 JSON：{"angle": "15字以内说明本次跟进切入点", "draft": "可直接发送的微信话术"}。"""


class CardUpdate(BaseModel):
    stage: str = "待破冰"
    goods_summary: str = ""
    route_quote: str = ""
    blocker: str = ""
    summary: str = ""
    evidence_msg_ids: list[str] = Field(default_factory=list)


class DraftResult(BaseModel):
    angle: str = ""
    draft: str = ""


def extract_json(raw: str) -> dict:
    """宽松提取模型返回的 JSON，兼容带 ```json 代码块的输出。"""
    text = (raw or "").strip()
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


async def call_chat_json(
    conn: sqlite3.Connection,
    account_id: str,
    credentials: CredentialStore,
    system_prompt: str,
    user_content: str,
    *,
    max_tokens: int = 1024,
) -> dict:
    """复用现有 model_config 与 Keychain，直接发起单次 OpenAI 兼容请求。"""
    saved, _ = read_saved(conn, account_id)
    if not saved:
        raise ModelCallError("model_not_configured", "请先在设置页配置模型")
    api_key = credentials.get(saved["credential_ref"])
    endpoint = saved["endpoint"].rstrip("/")
    url = endpoint if endpoint.endswith("/chat/completions") else f"{endpoint}/chat/completions"

    body: dict = {
        "model": saved["model_id"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        "max_tokens": min(max_tokens, int(saved.get("max_output_tokens", 2048))),
        "temperature": 0.2,
    }
    if saved.get("response_mode") == "json_object":
        body["response_format"] = {"type": "json_object"}

    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=15.0)) as client:
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=body,
        )
    if resp.status_code >= 400:
        raise ModelCallError("model_http_error", f"模型请求失败 ({resp.status_code}): {resp.text[:200]}")

    content = resp.json()["choices"][0]["message"]["content"]
    return extract_json(content or "")


async def refresh_merchant_card(
    conn: sqlite3.Connection,
    key: ContactKey,
    credentials: CredentialStore,
    *,
    caller=call_chat_json,
) -> dict:
    """单次调用更新一个商家的促单卡片（受人工锁保护，绝不覆盖 manual_note）。"""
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
            "goods_summary": "",
            "route_quote": "",
            "blocker": "",
            "summary": "暂无沟通记录",
            "evidence_msg_ids": "[]",
            "manual_note": "",
            "tracking_numbers": "",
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

    # 仅保留真实存在于本次上下文中的 message_id，防止幻觉引用
    valid_ids = {line.message_id for line in ctx.lines}
    evidence = [mid for mid in parsed.evidence_msg_ids if mid in valid_ids][:3]

    # 人工锁定保护 & 空值回退旧值
    stage_locked = bool(existing["stage_locked"]) if existing else False
    final_stage = (
        existing["stage"]
        if stage_locked
        else (parsed.stage if parsed.stage in VALID_STAGES else old_view["stage"])
    )
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    conn.execute(
        """
        INSERT INTO merchant_cards (
            account_id, contact_id, stage, stage_locked,
            goods_summary, route_quote, blocker, summary,
            evidence_msg_ids, last_analyzed_msg_id, last_analyzed_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(account_id, contact_id) DO UPDATE SET
            stage = CASE WHEN merchant_cards.stage_locked = 1 THEN merchant_cards.stage ELSE excluded.stage END,
            goods_summary = COALESCE(NULLIF(excluded.goods_summary, ''), merchant_cards.goods_summary),
            route_quote   = COALESCE(NULLIF(excluded.route_quote, ''),   merchant_cards.route_quote),
            blocker       = excluded.blocker,
            summary       = COALESCE(NULLIF(excluded.summary, ''),       merchant_cards.summary),
            evidence_msg_ids = excluded.evidence_msg_ids,
            last_analyzed_msg_id = excluded.last_analyzed_msg_id,
            last_analyzed_at = excluded.last_analyzed_at,
            updated_at = excluded.updated_at
        """,
        (
            key.account_id, key.contact_id, final_stage, int(stage_locked),
            parsed.goods_summary.strip(), parsed.route_quote.strip(),
            parsed.blocker.strip(), parsed.summary.strip(),
            json.dumps(evidence, ensure_ascii=False),
            ctx.last_message_id, now, now,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM merchant_cards WHERE account_id=? AND contact_id=?",
        (key.account_id, key.contact_id),
    ).fetchone()
    return dict(row)


async def generate_follow_up_draft(
    conn: sqlite3.Connection,
    key: ContactKey,
    credentials: CredentialStore,
    *,
    intent: str = "",
    caller=call_chat_json,
) -> dict:
    """同步单点生成一条可直接微信发送的催单话术（不写库）。"""
    ctx = load_merchant_context(conn, key, limit=12)
    card = conn.execute(
        "SELECT stage, goods_summary, route_quote, blocker, manual_note "
        "FROM merchant_cards WHERE account_id=? AND contact_id=?",
        (key.account_id, key.contact_id),
    ).fetchone()

    card_info = dict(card) if card else {"stage": "待破冰"}
    user_msg = (
        f"商家名称：{ctx.merchant_name}\n"
        f"当前状态：{'商家刚发消息等待我方回复' if ctx.awaiting_reply else f'已沉默约 {ctx.silent_hours or 0} 小时'}\n"
        f"本次催单意图：{intent or '结合上下文自然推进下单'}\n"
        f"【商家卡片】\n{json.dumps(card_info, ensure_ascii=False)}\n\n"
        f"【最近 12 条沟通原文】\n{format_transcript(ctx.lines) if ctx.lines else '暂无历史消息，请写一段简短破冰开场白'}"
    )
    raw = await caller(
        conn, key.account_id, credentials, DRAFT_PROMPT, user_msg, max_tokens=512
    )
    return DraftResult.model_validate(raw).model_dump()
