"""Schema 42 Bounded 4-Step Tool-Equipped Business Follow-up Agent (`business_agent.py`).

Design principles ("放开业务大脑，收紧工程边界"):
1. Open semantic reasoning (`max_steps = 4`):
   - Dual-window message context: up to 12 pre-watermark `[前文背景]` messages + post-watermark `[本次新增]` messages (`<= 500` chars each), plus workbench `company_logs` (`记结果`) & closed todo `completion_note`s.
   - Read-only verification tools on steps 1..3: `search_company_messages`, `get_message_context_window`, `get_company_full_history`.
2. Strict state-machine & isolation boundaries:
   - Zero SQLite write-transaction locks across `await llm_caller(...)`.
   - `multi_merchant_group` strict per-company speaker / `@mention` / `reply_to` isolation; `dedicated_group` member-level room inclusion even before merchant speaks.
   - Single open `source = 'ai'` todo per company (`upsert_single_ai_todo`), preserving `due_snoozed_by_user = 1` until an inbound merchant message arrives.
   - `operator_done` anti-resurrection invariant: clicking `✓ 完成` with no new inbound merchant message NEVER recreates a `due_date <= today` todo (converts to `wait_and_review` with `next_review_at >= tomorrow`).
   - 0-Token `price_card_pool` outbound price-card auto-close & `silence_chase_count >= 3` circuit breaker.
   - `empty_delta` advances `last_analyzed_at` so noise-only deltas never starve `LIMIT 25`.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable, Coroutine

from pydantic import BaseModel, Field, model_validator

from ..storage.db import open_existing_db
from ..time_utils import beijing_day_str, beijing_today
from .companies_service import (
    CARGO_PROFILE_KEYS,
    VALID_BLOCKER_TYPES,
    VALID_CHANNELS,
    VALID_FOLLOWUP_MODES,
    VALID_SHIPMENT_STATUSES,
    VALID_TODO_KINDS,
    clean_cargo_value,
    clean_rolling_memory_text,
    clean_shipment_cargo_summary,
    contact_has_recorded_messages,
    create_or_update_shipment,
    upsert_single_ai_todo,
)
from .company_links import atomic_transaction
from ..contacts.classifier import classify_by_rules
from .effective_comm import is_bare_visual_noise, is_buyer_merchandising_only_message, is_buyer_merchandising_todo, is_friend_verify_only, is_provider_dunning_or_inverted_todo, is_trivial_noise_message
from .follow_up_rules import VALID_STAGES, normalize_stage
from ..cloud.regions import extract_regional_orders, normalize_region, normalize_regional_channel
from .shipment_scanner import extract_eu_fh_orders, normalize_channel
from .summarizer import extract_json

logger = logging.getLogger(__name__)

LlmCaller = Callable[[str, str], Coroutine[Any, Any, dict[str, Any]]]

MAX_AGENT_STEPS = 4
MAX_MSG_CHARS = 500
PRE_CONTEXT_LIMIT = 12
DELTA_MSG_LIMIT = 60
SILENCE_CHASE_CAP = 3
FULL_HISTORY_SINGLE_SHOT_MAX = 260
FULL_HISTORY_CHUNK_SIZE = 240
MAX_FULL_HISTORY_DENOISED_MSGS = 1200

BUSINESS_AGENT_SYSTEM_PROMPT = """你是半托头程CRM的「公司级业务跟进 Agent」（Schema 45，支持多业务线程并行待办与结构化记忆账本）。
你将收到一家商家公司的【当前滚动记忆与5字段备货画像】、【当前未下单卡点】、【工作台人工跟进流水（记结果与已办结待办备注）】、【当前备货记录与未完成AI待办】，以及双段微信消息：
- `pre_context_messages`（`[前文背景]`：上次分析水位前的最近12条对话，专供理解“好的/可以/行/太贵了”等短回复的前后语境，勿把已入库旧单重复建单）
- `delta_messages`（`[本次新增]`：本次待处理的新增对话）

### 零、职责红线与参与人身份铁律（必看 `participants_directory` 与每条消息的 `speaker_role`）
- **严格核对发言人身份（`participants_directory` + `speaker` + `speaker_role`）**：
  - `self_operator`（`我方运营:...`）/ `platform`（`平台同事:...`）：我方半托头程平台运营，职责是推动商家确定头程方案并下达平台头程发货单。
  - `merchant`（`商家(本司沟通人):...`）：本客户公司成员，是我方唯一服务与促单的对象。
  - `provider`（`物流服务商:...`）：第三方承运货代（负责报运价、排舱位、向商家收运费），**绝不是客户**！阅读群聊 `@提及` 时必须结合 `participants_directory` 看清是谁在催谁。
- **唯一跟进范围**：商家发往海外仓的**头程干线物流出货前促单与履约衔接**（询价报价、提货交仓、清关税制、船期时效、具体备货箱数/方数/重量、平台 `EU-FH` / `FH` 头程发货单与老客复购）。
- **服务商催收运费 / 履约后账务结算严格豁免（严禁出待办）**：
  - 凡属于 `provider`（物流服务商）向 `merchant`（商家）**催缴运费/货运款项、发送运费账单对账、催要水单/发票、或商家内部财务付款审批**（包括服务商在群内 `@商家沟通人` 说“您好麻烦看下/安排付款”），均属于已发运批次的货代与商家间财务结算，**一律不生成任何跟进待办**（可在 `blocker_note` 或 `updated_rolling_memory` 客观记录“商家财务审核中/服务商催款”现状；若无其他未出单的新批次询盘，`followup_plan.mode` 设为 `"dormant"`，并将已有误生成的待办放入 `resolve_todo_ids` 核销）。
  - **`chase_provider`（催服务商）方向红线**：仅当 `merchant` 或 `self_operator` 提出具体询价/查舱位诉求而 `provider` 尚未给出价格回复时，才允许输出 `kind = "chase_provider"`；若发言人本身就是 `provider`（`speaker_role == "provider"`）在 `@商家` 催商家看消息、确认或付款，球在商家侧或属账务结算，**严禁颠倒黑白生成 `chase_provider` 待办**！
- **买手工作严格豁免**：凡属于**买手/招商/类目商品运营**的内容——如群内或私聊发送 `货品Sku ID / Spu ID`、亚马逊等外站竞品`参考链接`（如 `amazon.de/dp/...`）、商品供货价/前台核价、买手选品审版、开售卖站点（如“德国站/法国站参考链接”）、上链接、营销活动提报、欧代/CE贴标合规审核——**一律不纳入跟进范围**：
  1) **严禁**针对此类买手事项生成任何待办（更严禁看到“德国站/法国站参考链接或SKU”就强行脑补“给出海运/班列/卡航报价与时效”！）；
  2) **严禁**将其写入备货画像或备货意向单；若该公司无其他真实头程物流对话，`updated_rolling_memory` 留空 `""`、`recommended_stage` 保持 `"新建联"`、`followup_plan.mode` 设为 `"dormant"`，并将已有误生成的 AI 待办放入 `resolve_todo_ids` 核销。

### 一、查证工具（Step 1~3 可按需调用，不确定历史价格/承诺/货量时先查证；Step 4 必须提交 `commit`）
如需查证更早上下文，输出工具调用 JSON（每次 1 个 action）：
1. 搜索该公司跨私聊与对接群的历史消息：
   `{"action": "search_company_messages", "args": {"keyword": "关键词", "before_time": "", "limit": 20}}`
2. 展开某条历史消息同会话前后各 N 条完整对话：
   `{"action": "get_message_context_window", "args": {"message_id": "消息ID", "window": 8}}`
3. 读取该公司完整历史备货记录（30条）与人工跟进流水（25条）：
   `{"action": "get_company_full_history", "args": {}}`

### 二、业务判断准则（拒绝机械催单，按真实商机与卡点推进）
1. **客套/暂无货盘（归入待价卡池 `price_card_pool`）**：若商家仅客套回复（“先加着/有需要联系/最近没货/以后再说”），将 `blocker_type` 设为 `"polite_hold"`，`followup_plan.mode` 设为 `"price_card_pool"`，**绝不**生成日常催问待办，留待下次有新价卡更新时统一推进。
2. **有真实需求但未下单（沉淀具体卡点 `blocker_type` + `blocker_note`）**：
   - `blocker_type` 枚举：`""` | `"price"`（价格不满意）| `"timeliness"`（时效/船期不匹配）| `"waiting_cargo"`（等货好/等箱单/待建单）| `"qualification"`（税号/VAT/资质办理中）| `"platform_issue"`（平台政策/建单受阻）| `"awaiting_quote"`（等服务商/内部核价）| `"polite_hold"`（客套暂无货）| `"other"`（其他卡点）。
   - `blocker_note`（160字内）：写清具体航线、期望价差或具体障碍（如 `"嫌德国卡航16.5/kg偏高，期望15以内"`、`"15.8特批已确认锁舱，等周五前出箱单建EU-FH单"`）。
3. **阶段流转门槛（严禁无具体备货需求提前流转）**：
   - `"新建联"`：商家**尚未提出具体明确的备货需求**（如刚建联、我方单方破冰或发通用价卡、商家仅回复“好的/收到/先看看/发份价卡了解下/目前暂无备货计划”），**必须保持 `"新建联"`，严禁流转到 `"需求沟通"` 或 `"报价促单"`**！
   - `"需求沟通"`：商家**已明确提出具体备货需求**（如报出具体箱数/件数/重量/方数/柜型、发了箱单图片/文件、或明确自家具体货品+目的仓/渠道请求核价），但尚未报出针对性价格。
   - `"报价促单"`：商家已有上述**具体明确的备货需求**，且我方或服务商已针对该票货给出明确报价，处于比价、谈时效或锁舱阶段（单方发通用价卡无具体货盘的一律保持 `"新建联"`）。
   - `"已下单"`：已有真实 `EU-FH` 平台发货单号（`current_stage = "已下单"` 老客聊新批次未出单询价时，保持 `recommended_stage = "已下单"` 并正常输出 `todo` 或 `wait_and_review`）。
4. **备货记录 `shipments[]` 完整沉淀（含服务商 `provider_name`）**：每票聊过或已下单的备货批次必须填写 `event_date`、`status`、`order_no`、`provider_name`（选定或主报价的服务商简称，如 `"云途货运"`、`"九方通逊"`，未知留空 `""`）、`channel`、`cargo_summary`（仅填写货量与品名如 `"35箱厨具 680kg"`，**严禁**混入单号/提单/账单通知）、`target_warehouse`、`quote_note`（单价如 `"14.5/kg包税"`）与 `evidence_msg_ids`！同时将该客户合作/询价过的服务商汇总进 `profile_patch.preferred_providers`（`provider_name, channels, price_note, batch_count, status_note`），将分航线报价汇总进 `quote_upserts`（`route_key, provider_name, volume_hint, quote_text, quoted_at`）。若通读对话发现该所谓“商家”联系人其实本身是第三方货代同行或平台内部同事，填写 `suspected_non_merchant_role`（`"provider"` 或 `"platform"`）与 `suspected_role_reason`。
5. **跟进计划 `followup_plan.mode` 四选一（未出单活跃批次必留待办）**：
   - `"todo"`：只要商家**最新批次有具体备货询盘且尚未出 `EU-FH` 平台单**（也未明确取消/外走/客套无货），除 `trigger == "operator_done"` 外**必须输出 `mode = "todo"`**：
     1) **尚未给出具体单价数字**（商家刚发询价/催“报价”，或我方仅回“收到/稍等”/`@服务商` 催核价但服务商尚未报出具体价格）：选 `kind = "reply_inquiry"` 或 `"chase_provider"`，`due_date` 设为 `today`；
     2) **已报出具体运价但商家尚未拍板锁舱或未建 `EU-FH` 平台单**：选 `kind = "follow_quote"`（比价跟进）或 `"verify_intent"`（口头确认盯建单），今日刚报价则设 `due_date` 为明天或后天（`YYYY-MM-DD`），往日报价未决则设 `due_date` 为 `today`，严禁误选 `wait_and_review` 导致工作台丢失待办！
     3) 新客首次破冰选 `kind = "icebreak"`。若同一客户公司存在多条独立并行的未出单询盘/航线（如同时推进德国卡航报价与波兰海运核单），可使用 `action = "patch"` 在 `upsert_threads` 中按不同 `topic_key` 并行维护多条 AI 待办（同一票货的多人重复催问则归并到同一 `topic_key`，切勿拆成重复待办）。
   - `"wait_and_review"`：仅用于 `trigger == "operator_done"`（人工刚点掉完成）或商家明确告知远期等货排期（如“下周三货出厂再发”），设定 `next_review_at`（`YYYY-MM-DD`，必须晚于 `today`）。
   - `"price_card_pool"`：客套无货或多次沉默未果，转入待价卡更新池安静候命。
   - `"dormant"`：已暂缓，或所有批次均已出 `EU-FH` 平台单且无任何未闭环新询盘。
6. **AI 总结 `updated_rolling_memory` 重点提炼规范（总长严格 `<= 160` 字）**：
   - 必须提炼为 **2~3 行带短标签的高信噪比要点**（用 `\n` 换行分隔，总长 `<= 160` 字）：
     `【最新动态】最新批次日期、货量目的仓与当前推进状态`
     `【报价基准】当前有效渠道报价或客户核心诉求/顾虑（无报价则写核心诉求，严禁编造）`
     `【跟进重点】下一步关键促单动作`
   - **三不写**：① 上方标签已展示的静态品类不重复堆砌“货盘：xxx”；② 已过期的旧批次/旧价卡一律淘汰，多沟通人合并时去重整合、严禁多段拼接；③ 无真实头程信息时留空 `""`，严禁写“平台侧无需介入/近期无头程相关有效沟通”等空话。

7. **识别真实企业名称（`detected_company_name` + `name_evidence_msg_id`）**：
   - 当 `name_confirmed == false` 时（当前 `company_name` 往往只是微信昵称或人名），请从 `dedicated_group_titles`（专属对接群标题，如 `"Temu半托-深圳钧坤科技头程群"` -> `"深圳钧坤科技"`、`"欧区-武汉大麦佳头程对接群"` -> `"武汉大麦佳"`，务必剥离 `"Temu半托/欧区/美区/头程群/对接群/物流群"` 等前后缀，结果不得带 `"群"` 字）、`historical_clue_messages`（早期建联自我介绍、营业执照/发票/箱单公司抬头）或新增消息中提取商家真实公司全称或商号简称填入 `detected_company_name`，若有对应消息则填 `name_evidence_msg_id`；严禁把货代服务商名称或个人姓名当作客户公司名。
8. **提炼长期记忆账本与常用提货信息（`pickup_locations` / `operation_constraints` / `cargo_traits`）**：
   - 从 `historical_clue_messages` 与对话中提炼商家的**常用提货地址+联系人电话或自送仓习惯**（如 `"东莞市凤岗镇祥新东路28号（王厂长 138xxxx）"`、`"平时自送深圳坂田仓"`）填入 `pickup_locations`（或 `profile_patch.pickup_locations`），**严禁**把物流服务商发的 `"收货入仓地址/进仓地址"` 或国外海外仓地址混入商家提货信息！
   - 将长期报关与作业要求（一般贸易退税/买单、自有VAT、限进车型如限9.6米车、需打托等）填入 `operation_constraints`，带电/MSDS/带磁/木制品商检等敏感属性填入 `cargo_traits`。
   - `target_markets` / `preferred_channels` / `cargo_category` / `typical_volume` 用于维护该客户**长期常用主力备货画像**（多国/多渠道用 `" / "` 归并保留），单次新询盘批次写入 `shipments` 与 `upsert_threads`。

### 三、最终提交格式（多并行线程用 `action = "patch"`，单线程兼容 `action = "commit"`）
注意：对话与流水中未明确出现的目的国、渠道、货品、货量、报价、备货批次一律填 `""` 或空数组 `[]`，**严禁臆造或照搬任何模板词汇**；合并多沟通人档案（`trigger == "company_merge"`）时，必须结合 `recent_operator_logs` 把已办结或属于服务商催款的旧待办放入 `resolve_todo_ids` 核销，同一票货的多沟通人进展归并去重；若存在多条独立并行未出单业务线，输出 `{"action": "patch", "recommended_stage": "...", "detected_company_name": "", "name_evidence_msg_id": null, "profile_patch": {"pickup_locations": [], "operation_constraints": [], "cargo_traits": [], "target_markets": "", "preferred_channels": "", "cargo_category": "", "typical_volume": ""}, "quote_upserts": [...], "upsert_threads": [{"topic_key": "航线:批次标识", "contact_id": "对接沟通人ID", "status": "active", "context": "...", "blocker_type": "", "blocker_note": "", "todo": {"needed": true, "kind": "follow_quote", "title": "...", "reason": "...", "due_date": "YYYY-MM-DD", "evidence_msg_id": "..."}}], "close_threads": [...], "resolve_todo_ids": [...], "ui_digest": "【最新动态】...\n【报价基准】...\n【跟进重点】..."}`。单线程亦可输出如下 JSON 对象：
严格输出 JSON 对象：
{
  "action": "commit",
  "updated_rolling_memory": "",
  "target_markets": "",
  "preferred_channels": "",
  "cargo_category": "",
  "typical_volume": "",
  "latest_quote_summary": "",
  "pickup_locations": [],
  "operation_constraints": [],
  "cargo_traits": [],
  "recommended_stage": "新建联",
  "detected_company_name": "",
  "name_evidence_msg_id": null,
  "blocker_type": "",
  "blocker_note": "",
  "shipments": [],
  "resolve_todo_ids": [],
  "followup_plan": {
    "mode": "wait_and_review",
    "kind": "follow_quote",
    "title": "",
    "reason": "",
    "due_date": null,
    "next_review_at": "YYYY-MM-DD",
    "evidence_msg_id": null
  }
}"""


def _coerce_null_dict_fields(
    data: Any,
    *,
    str_fields: tuple[str, ...] = (),
    list_fields: tuple[str, ...] = (),
) -> Any:
    if not isinstance(data, dict):
        return data
    out = dict(data)
    for k in str_fields:
        if k in out and out[k] is None:
            out[k] = ""
    for k in list_fields:
        if k in out and out[k] is None:
            out[k] = []
    return out


class AgentShipmentItem(BaseModel):
    event_date: str = ""
    shop_id: str = ""
    status: str = "intent"
    order_no: str = ""
    provider_name: str = ""
    channel: str = ""
    cargo_summary: str = ""
    target_warehouse: str = ""
    quote_note: str = ""
    evidence_msg_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _clean_nulls(cls, data: Any) -> Any:
        res = _coerce_null_dict_fields(
            data,
            str_fields=(
                "event_date",
                "shop_id",
                "status",
                "order_no",
                "provider_name",
                "channel",
                "cargo_summary",
                "target_warehouse",
                "quote_note",
            ),
            list_fields=("evidence_msg_ids",),
        )
        if isinstance(res, dict) and isinstance(res.get("evidence_msg_ids"), list):
            res["evidence_msg_ids"] = [str(x) for x in res["evidence_msg_ids"] if x]
        return res


class AgentLegacyTodoItem(BaseModel):
    kind: str = "follow_quote"
    title: str = ""
    reason: str = ""
    due_date: str | None = None
    evidence_msg_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _clean_nulls(cls, data: Any) -> Any:
        res = _coerce_null_dict_fields(data, str_fields=("kind", "title", "reason"))
        if isinstance(res, dict) and not res.get("kind"):
            res["kind"] = "follow_quote"
        return res


class AgentFollowupPlan(BaseModel):
    mode: str = ""
    kind: str = "follow_quote"
    title: str = ""
    reason: str = ""
    due_date: str | None = None
    next_review_at: str | None = None
    evidence_msg_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _clean_nulls(cls, data: Any) -> Any:
        res = _coerce_null_dict_fields(data, str_fields=("mode", "kind", "title", "reason"))
        if isinstance(res, dict) and not res.get("kind"):
            res["kind"] = "follow_quote"
        return res


class AgentCommitOutput(BaseModel):
    action: str = "commit"
    updated_rolling_memory: str = ""
    recommended_stage: str = "新建联"
    detected_company_name: str = ""
    name_evidence_msg_id: str | None = None
    suspected_non_merchant_role: str = ""
    suspected_role_reason: str = ""
    target_markets: str = ""
    preferred_channels: str = ""
    cargo_category: str = ""
    typical_volume: str = ""
    latest_quote_summary: str = ""
    pickup_locations: list[str] = Field(default_factory=list)
    operation_constraints: list[str] = Field(default_factory=list)
    cargo_traits: list[str] = Field(default_factory=list)
    blocker_type: str | None = None
    blocker_note: str | None = None
    shipments: list[AgentShipmentItem] = Field(default_factory=list)
    upsert_todos: list[AgentLegacyTodoItem] = Field(default_factory=list)
    resolve_todo_ids: list[str] = Field(default_factory=list)
    followup_plan: AgentFollowupPlan | None = None

    @model_validator(mode="before")
    @classmethod
    def _clean_nulls(cls, data: Any) -> Any:
        res = _coerce_null_dict_fields(
            data,
            str_fields=(
                "action",
                "updated_rolling_memory",
                "recommended_stage",
                "detected_company_name",
                "suspected_non_merchant_role",
                "suspected_role_reason",
                "target_markets",
                "preferred_channels",
                "cargo_category",
                "typical_volume",
                "latest_quote_summary",
            ),
            list_fields=("shipments", "upsert_todos", "resolve_todo_ids", "pickup_locations", "operation_constraints", "cargo_traits"),
        )
        if isinstance(res, dict):
            if not res.get("action"):
                res["action"] = "commit"
            if not res.get("recommended_stage"):
                res["recommended_stage"] = "新建联"
            if isinstance(res.get("resolve_todo_ids"), list):
                res["resolve_todo_ids"] = [str(x) for x in res["resolve_todo_ids"] if x]
        return res


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_iso_dt(ts: str) -> datetime | None:
    s = (ts or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt
    except ValueError:
        return None


def _max_utc_ts(*candidates: str | None) -> str:
    best_raw = ""
    best_dt: datetime | None = None
    for c in candidates:
        raw = (c or "").strip()
        if not raw:
            continue
        dt = _parse_iso_dt(raw)
        if dt is not None:
            if best_dt is None or dt > best_dt:
                best_dt = dt
                best_raw = dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ") if dt.microsecond else dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        elif best_dt is None and raw > best_raw:
            best_raw = raw
    return best_raw


def _clean_iso_date(val: str | None) -> str | None:
    s = (val or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    return None


def _extract_reply_to_msg_id(raw_json_str: str | None) -> str:
    if not raw_json_str:
        return ""
    try:
        obj = json.loads(raw_json_str)
    except Exception:
        return ""
    if not isinstance(obj, dict):
        return ""
    for key in ("reply_to", "reply_to_id", "reply_msg_id", "quoted_msg_id", "refer_msg_id"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            mid = val.get("message_id") or val.get("id")
            if isinstance(mid, str) and mid.strip():
                return mid.strip()
    return ""


def load_company_contact_aliases(conn: sqlite3.Connection, account_id: str, cids: list[str]) -> tuple[set[str], set[str]]:
    """Return `(cids_set, non_empty_alias_names)` including in-group cards (`contact_names`) and 1-char names (`@Q`)."""
    cids_set = set(cids)
    if not cids:
        return cids_set, set()
    cph = ",".join("?" for _ in cids)
    aliases: set[str] = set()
    for r in conn.execute(
        f"SELECT contact_id, nickname, remark, custom_remark FROM contacts WHERE account_id = ? AND contact_id IN ({cph})",
        [account_id, *cids],
    ).fetchall():
        cid_s = str(r["contact_id"])
        for col in ("custom_remark", "remark", "nickname"):
            nm = str(r[col] or "").strip()
            if nm and nm != cid_s:
                aliases.add(nm)
    has_cn = (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='contact_names'").fetchone()
        is not None
    )
    if has_cn:
        for r in conn.execute(
            f"SELECT contact_id, trim(COALESCE(value, '')) AS val FROM contact_names WHERE account_id = ? AND contact_id IN ({cph}) AND trim(COALESCE(value, '')) != ''",
            [account_id, *cids],
        ).fetchall():
            nm = str(r["val"])
            if nm and nm != str(r["contact_id"]):
                aliases.add(nm)
    return cids_set, aliases


def message_mentions_aliases(body: str, aliases: set[str]) -> bool:
    if "@" not in body or not aliases:
        return False
    for nm in aliases:
        if not isinstance(nm, str):
            continue
        if len(nm) >= 2:
            if f"@{nm}" in body:
                return True
        elif len(nm) == 1:
            if re.search(rf"@{re.escape(nm)}(?=$|[\s\u2005，。,;；!！？?：:\n])", body):
                return True
    return False


_GENERIC_STEM_STOPWORDS = {
    "商家", "卖家", "客户", "老板", "欧区", "欧洲", "英区", "英国", "德国", "法国", "西班牙", "意大利", "半托", "全托", "头程", "物流",
}


def _company_name_matches_group_title(co_name_clean: str, gtitle: str) -> bool:
    raw_co = (co_name_clean or "").strip()
    raw_gt = (gtitle or "").strip()
    if len(raw_co) < 2 or not raw_gt:
        return False
    gt_low = raw_gt.lower()
    if raw_co.lower() in gt_low:
        return True
    # Strip '商家-' prefix and '-联系人' suffix (e.g. '商家-正好电气-杨齐锋' -> stem '正好电气')
    tokens = [
        tok.strip()
        for tok in re.split(r"[-—_·（(|)\s/]+", raw_co)
        if len(tok.strip()) >= 2 and tok.strip() not in _GENERIC_STEM_STOPWORDS
    ]
    return any(tok.lower() in gt_low for tok in tokens)


def heal_bound_company_group_watermarks(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str | None = None,
) -> int:
    """Un-exclude and un-mute docking groups belonging to active companies (where a bound merchant contact
    is a member/speaker or the group title matches the company name), so stale `excluded = 1` or
    `scene_type IN ('provider_group', 'noise')` watermarks never blind Sync or Manual AI Refresh.
    """
    co_sql = "SELECT company_id, company_name FROM companies WHERE account_id = ?"
    co_params: list[Any] = [account_id]
    if company_id:
        co_sql += " AND company_id = ?"
        co_params.append(company_id)
    co_rows = conn.execute(co_sql, co_params).fetchall()
    if not co_rows:
        return 0

    healed = 0
    now = _utc_now()
    for co in co_rows:
        cid_rows = conn.execute(
            """
            SELECT cc.contact_id
            FROM company_contacts cc
            JOIN contacts c ON c.account_id = cc.account_id AND c.contact_id = cc.contact_id
            WHERE cc.account_id = ? AND cc.company_id = ?
              AND c.is_self = 0 AND c.identity_state = 'active'
              AND (c.role = 'merchant' OR COALESCE(c.role_locked, 0) = 0)
            """,
            (account_id, str(co["company_id"])),
        ).fetchall()
        cids = [str(r["contact_id"]) for r in cid_rows]
        if not cids:
            continue
        cph = ",".join("?" for _ in cids)
        co_name = str(co["company_name"] or "").strip()

        grp_rows = conn.execute(
            f"""
            SELECT DISTINCT v.conversation_id, COALESCE(v.title, '') AS title,
                   COALESCE(wm.scene_type, '') AS scene_type,
                   COALESCE(wm.scene_locked, 0) AS scene_locked,
                   COALESCE(wm.excluded, 0) AS excluded
            FROM conversations v
            JOIN conversation_watermarks wm
              ON wm.account_id = v.account_id AND wm.conversation_id = v.conversation_id
            WHERE v.account_id = ? AND v.kind = 'group'
              AND (
                  COALESCE(wm.excluded, 0) = 1
                  OR COALESCE(wm.scene_type, '') IN ('provider_group', 'noise', 'internal_group', 'multi_merchant_group')
              )
              AND (
                  EXISTS (
                      SELECT 1 FROM members mem
                      WHERE mem.account_id = v.account_id AND mem.conversation_id = v.conversation_id
                        AND mem.contact_id IN ({cph})
                  )
                  OR EXISTS (
                      SELECT 1 FROM messages m
                      WHERE m.account_id = v.account_id AND m.conversation_id = v.conversation_id
                        AND m.sender_id IN ({cph}) AND m.kind NOT IN ('system', 'revoke')
                  )
              )
            """,
            [account_id, *cids, *cids],
        ).fetchall()

        for gr in grp_rows:
            gid = str(gr["conversation_id"])
            gtitle = str(gr["title"] or "")
            sc = str(gr["scene_type"] or "")
            is_excl = bool(gr["excluded"])
            title_matches = _company_name_matches_group_title(co_name, gtitle)
            mcnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM members WHERE account_id = ? AND conversation_id = ?",
                    (account_id, gid),
                ).fetchone()[0]
            )
            merchant_spoke_substantive = False
            for mr in conn.execute(
                f"""
                SELECT body, kind FROM messages
                WHERE account_id = ? AND conversation_id = ? AND sender_id IN ({cph})
                  AND kind NOT IN ('system', 'revoke')
                ORDER BY sent_at DESC LIMIT 15
                """,
                [account_id, gid, *cids],
            ).fetchall():
                btxt = str(mr["body"] or "")
                mkind = str(mr["kind"] or "text")
                if not is_trivial_noise_message(btxt, mkind) and not is_buyer_merchandising_only_message(btxt):
                    merchant_spoke_substantive = True
                    break

            should_heal = False
            if title_matches and mcnt <= 50 and (is_excl or sc != "dedicated_group"):
                should_heal = True
            elif is_excl and (merchant_spoke_substantive or mcnt <= 30):
                should_heal = True
            elif sc in ("provider_group", "noise") and merchant_spoke_substantive and mcnt <= 30:
                should_heal = True

            if should_heal:
                next_sc = "dedicated_group" if ((title_matches and mcnt <= 50) or mcnt <= 25) else ("multi_merchant_group" if sc in ("provider_group", "noise") else sc)
                with atomic_transaction(conn):
                    conn.execute(
                        """
                        UPDATE conversation_watermarks
                        SET excluded = 0,
                            scene_locked = 0,
                            scene_type = ?,
                            updated_at = ?
                        WHERE account_id = ? AND conversation_id = ?
                        """,
                        (next_sc, now, account_id, gid),
                    )
                    conn.execute(
                        "UPDATE companies SET last_analyzed_at = NULL WHERE account_id = ? AND company_id = ?",
                        (account_id, str(co["company_id"])),
                    )
                healed += 1
    return healed


def resolve_company_rooms(
    conn: sqlite3.Connection,
    account_id: str,
    cids: list[str],
    *,
    company_id: str | None = None,
) -> tuple[list[str], set[str]]:
    """Resolve private chats and relevant groups for `cids`, strictly classifying any unscanned,
    large (>25 members / >18 speakers), or multi-company group (whose title doesn't explicitly match
    this company) into `multi_merchant_group_ids` so other merchants' messages NEVER leak across companies.
    """
    if not cids:
        return [], set()
    cids_set = set(cids)
    cph = ",".join("?" for _ in cids)
    co_name_clean = ""
    if company_id:
        crow = conn.execute(
            "SELECT company_name FROM companies WHERE account_id = ? AND company_id = ?",
            (account_id, company_id),
        ).fetchone()
        if crow is not None:
            co_name_clean = str(crow["company_name"] or "").strip()

    raw_spoke_rows = conn.execute(
        f"""
        SELECT DISTINCT m.conversation_id, COALESCE(v.title, '') AS title,
               COALESCE(wm.excluded, 0) AS excluded, COALESCE(wm.scene_type, '') AS scene_type
        FROM messages m
        JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
        LEFT JOIN conversation_watermarks wm ON wm.account_id = v.account_id AND wm.conversation_id = v.conversation_id
        WHERE m.account_id = ? AND v.kind = 'group'
          AND m.sender_id IN ({cph})
          AND m.kind NOT IN ('system', 'revoke')
        """,
        [account_id, *cids],
    ).fetchall()
    spoke_groups: list[str] = []
    for r in raw_spoke_rows:
        gid_r = str(r["conversation_id"])
        sc_r = str(r["scene_type"] or "")
        excl_r = bool(r["excluded"])
        title_ok = _company_name_matches_group_title(co_name_clean, str(r["title"] or ""))
        if not excl_r and sc_r not in ("provider_group", "internal_group", "noise"):
            spoke_groups.append(gid_r)
        elif title_ok:
            spoke_groups.append(gid_r)
        elif sc_r != "internal_group":
            mcnt_r = int(
                conn.execute(
                    "SELECT COUNT(*) FROM members WHERE account_id = ? AND conversation_id = ?",
                    (account_id, gid_r),
                ).fetchone()[0]
            )
            if mcnt_r <= 30:
                spoke_groups.append(gid_r)

    raw_member_rows = conn.execute(
        f"""
        SELECT DISTINCT mem.conversation_id, COALESCE(v.title, '') AS title,
               COALESCE(wm.excluded, 0) AS excluded, COALESCE(wm.scene_type, '') AS scene_type
        FROM members mem
        JOIN conversations v ON v.account_id = mem.account_id AND v.conversation_id = mem.conversation_id
        LEFT JOIN conversation_watermarks wm ON wm.account_id = v.account_id AND wm.conversation_id = v.conversation_id
        WHERE mem.account_id = ? AND v.kind = 'group'
          AND mem.contact_id IN ({cph})
        """,
        [account_id, *cids],
    ).fetchall()
    member_groups = [
        str(r["conversation_id"])
        for r in raw_member_rows
        if (not bool(r["excluded"]) and str(r["scene_type"] or "") not in ("provider_group", "internal_group", "noise"))
        or _company_name_matches_group_title(co_name_clean, str(r["title"] or ""))
    ]

    candidate_groups = list(dict.fromkeys([*spoke_groups, *member_groups]))
    spoke_set = set(spoke_groups)
    verified_dedicated: set[str] = set()
    multi_groups: set[str] = set()
    scenes: dict[str, str] = {}

    if candidate_groups:
        gph = ",".join("?" for _ in candidate_groups)
        scenes = {
            str(r["conversation_id"]): str(r["scene_type"] or "")
            for r in conn.execute(
                f"SELECT conversation_id, scene_type FROM conversation_watermarks WHERE account_id = ? AND conversation_id IN ({gph})",
                [account_id, *candidate_groups],
            ).fetchall()
        }
        grp_titles = {
            str(r["conversation_id"]): str(r["title"] or "")
            for r in conn.execute(
                f"SELECT conversation_id, COALESCE(title, '') AS title FROM conversations WHERE account_id = ? AND conversation_id IN ({gph})",
                [account_id, *candidate_groups],
            ).fetchall()
        }
        mem_counts = {
            str(r[0]): int(r[1])
            for r in conn.execute(
                f"SELECT conversation_id, COUNT(*) FROM members WHERE account_id = ? AND conversation_id IN ({gph}) GROUP BY conversation_id",
                [account_id, *candidate_groups],
            ).fetchall()
        }
        spk_counts = {
            str(r[0]): int(r[1])
            for r in conn.execute(
                f"SELECT conversation_id, COUNT(DISTINCT sender_id) FROM messages WHERE account_id = ? AND conversation_id IN ({gph}) AND kind NOT IN ('system', 'revoke') GROUP BY conversation_id",
                [account_id, *candidate_groups],
            ).fetchall()
        }
        other_co_groups: set[str] = set()
        for r in conn.execute(
            f"""
            SELECT DISTINCT mem.conversation_id, cc.company_id, cc.contact_id
            FROM members mem
            JOIN company_contacts cc ON cc.account_id = mem.account_id AND cc.contact_id = mem.contact_id
            WHERE mem.account_id = ? AND mem.conversation_id IN ({gph})
            """,
            [account_id, *candidate_groups],
        ).fetchall():
            if str(r["contact_id"]) not in cids_set and (company_id is None or str(r["company_id"]) != company_id):
                other_co_groups.add(str(r["conversation_id"]))
        for r in conn.execute(
            f"""
            SELECT DISTINCT m.conversation_id, cc.company_id, cc.contact_id
            FROM messages m
            JOIN company_contacts cc ON cc.account_id = m.account_id AND cc.contact_id = m.sender_id
            WHERE m.account_id = ? AND m.conversation_id IN ({gph})
            """,
            [account_id, *candidate_groups],
        ).fetchall():
            if str(r["contact_id"]) not in cids_set and (company_id is None or str(r["company_id"]) != company_id):
                other_co_groups.add(str(r["conversation_id"]))

        has_any_recorded_msg = any(contact_has_recorded_messages(conn, account_id, cid) for cid in cids)
        for gid in candidate_groups:
            sc = scenes.get(gid, "")
            gtitle = grp_titles.get(gid, "")
            title_matches_co = _company_name_matches_group_title(co_name_clean, gtitle)
            mcnt = mem_counts.get(gid, 0)
            scnt = spk_counts.get(gid, 0)
            is_title_matched_ded = title_matches_co and mcnt <= 50 and sc != "noise"
            is_scanned_ded = (
                sc == "dedicated_group"
                and mcnt <= 35
                and scnt <= 25
                and (gid not in other_co_groups or title_matches_co)
            )
            is_unscanned_small_ded = (
                sc in ("", "unknown")
                and mcnt <= 30
                and (title_matches_co or (0 < mcnt <= 15 and gid not in other_co_groups))
            )
            is_true_dedicated = (is_title_matched_ded or is_scanned_ded or is_unscanned_small_ded) and (
                gid in spoke_set or title_matches_co or has_any_recorded_msg
            )
            if is_true_dedicated:
                verified_dedicated.add(gid)
            else:
                multi_groups.add(gid)

    _, alias_names = load_company_contact_aliases(conn, account_id, cids)
    mentioned_multi: set[str] = set()
    if alias_names:
        silent_multis = [
            gid
            for gid in candidate_groups
            if gid in multi_groups and gid not in verified_dedicated and gid not in spoke_set
        ]
        for gid in silent_multis:
            at_rows = conn.execute(
                "SELECT body FROM messages WHERE account_id = ? AND conversation_id = ? AND body LIKE '%@%' ORDER BY sent_at DESC LIMIT 40",
                (account_id, gid),
            ).fetchall()
            if any(message_mentions_aliases(str(ar["body"] or ""), alias_names) for ar in at_rows):
                mentioned_multi.add(gid)

    kept_groups = [
        gid
        for gid in candidate_groups
        if gid in verified_dedicated or gid in spoke_set or gid in mentioned_multi
    ]
    priv_rooms: list[str] = []
    if cids:
        conv_cols = {r[1] for r in conn.execute("PRAGMA table_info(conversations)").fetchall()}
        cph_p = ",".join("?" for _ in cids)
        if "peer_contact_id" in conv_cols:
            for pr in conn.execute(
                f"SELECT conversation_id FROM conversations WHERE account_id = ? AND kind = 'private' AND peer_contact_id IN ({cph_p})",
                [account_id, *cids],
            ).fetchall():
                priv_rooms.append(str(pr["conversation_id"]))
        for cid_item in cids:
            for pr2 in conn.execute(
                "SELECT conversation_id FROM conversations WHERE account_id = ? AND kind = 'private' AND conversation_id LIKE ?",
                (account_id, f"priv:%:{cid_item}"),
            ).fetchall():
                priv_rooms.append(str(pr2["conversation_id"]))
    all_rooms = list(dict.fromkeys([*cids, *priv_rooms, *kept_groups]))
    return all_rooms, (multi_groups & set(kept_groups))


def load_operator_wxids(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        rows = conn.execute("SELECT collector_wxid, display_name FROM collector_accounts").fetchall()
        return {
            str(r["collector_wxid"]): str(r["display_name"] or r["collector_wxid"])
            for r in rows
            if r["collector_wxid"]
        }
    except sqlite3.OperationalError:
        return {}


def filter_company_visible_rows(
    conn: sqlite3.Connection,
    account_id: str,
    rows: list[sqlite3.Row],
    *,
    cids_set: set[str],
    aliases: set[str],
    multi_groups: set[str],
) -> list[sqlite3.Row]:
    """Filter chronological message rows so `multi_merchant_group` NEVER leaks exchanges belonging to other merchants."""
    if not rows:
        return []
    if not multi_groups:
        return list(rows)

    # Pre-collect message IDs authored by cids in multi_groups (both within `rows` and referenced via reply_to)
    cid_msg_ids: set[str] = {
        str(r["message_id"])
        for r in rows
        if r["conversation_id"] in multi_groups and str(r["sender_id"] or "") in cids_set
    }
    reply_candidates: set[str] = set()
    for r in rows:
        if r["conversation_id"] in multi_groups and str(r["sender_id"] or "") not in cids_set:
            rt = _extract_reply_to_msg_id(r["raw_json"] if "raw_json" in r.keys() else None)
            if rt and rt not in cid_msg_ids:
                reply_candidates.add(rt)
    if reply_candidates:
        ph = ",".join("?" for _ in reply_candidates)
        for mr in conn.execute(
            f"SELECT message_id, sender_id FROM messages WHERE account_id = ? AND message_id IN ({ph})",
            [account_id, *reply_candidates],
        ).fetchall():
            if str(mr["sender_id"] or "") in cids_set:
                cid_msg_ids.add(str(mr["message_id"]))

    # Track last speaker in each multi_group to allow direct un-tagged self/platform reply right after our merchant spoke
    last_merchant_speaker_by_grp: dict[str, tuple[bool, datetime | None]] = {}
    out: list[sqlite3.Row] = []
    for r in rows:
        conv_id = str(r["conversation_id"])
        if conv_id not in multi_groups:
            out.append(r)
            continue

        sid = str(r["sender_id"] or "")
        body = str(r["body"] or "")
        dt = _parse_iso_dt(str(r["sent_at"] or ""))
        r_keys = set(r.keys())
        role_str = str(r["role"] or "") if "role" in r_keys else ""
        is_supply_or_plat = (bool(r["is_self"]) if "is_self" in r_keys else False) or role_str in ("platform", "provider")

        if sid in cids_set:
            last_merchant_speaker_by_grp[conv_id] = (True, dt)
            out.append(r)
            continue

        rt = _extract_reply_to_msg_id(r["raw_json"] if "raw_json" in r.keys() else None)
        if rt and rt in cid_msg_ids:
            out.append(r)
            continue

        if message_mentions_aliases(body, aliases):
            out.append(r)
            continue

        if is_supply_or_plat and "@" not in body:
            was_ours, prev_dt = last_merchant_speaker_by_grp.get(conv_id, (False, None))
            if was_ours and prev_dt and dt and timedelta(seconds=0) <= (dt - prev_dt) <= timedelta(minutes=120):
                out.append(r)
                continue
        elif not is_supply_or_plat:
            # Another merchant/unknown speaker spoke in the public group -> close our uninterrupted window
            last_merchant_speaker_by_grp[conv_id] = (False, dt)

    return out


def _resolve_speaker_identity(
    r: sqlite3.Row | dict[str, Any],
    cids_set: set[str],
    *,
    operator_map: dict[str, str] | None = None,
    group_alias_map: dict[tuple[str, str], str] | None = None,
) -> tuple[str, str, str]:
    """Return `(speaker_role, speaker_tag, display_name)` with explicit CRM identity for every speaker."""
    r_keys = set(r.keys())
    sid_val = str(r["sender_id"] or "") if "sender_id" in r_keys else ""
    conv_id = str(r["conversation_id"] or "") if "conversation_id" in r_keys else ""
    nm = (
        (str(r["custom_remark"] or "").strip() if "custom_remark" in r_keys else "")
        or (str(r["remark"] or "").strip() if "remark" in r_keys else "")
        or (str(r["nickname"] or "").strip() if "nickname" in r_keys else "")
        or (group_alias_map.get((conv_id, sid_val), "") if group_alias_map else "")
        or sid_val
    )
    is_self_flag = bool(r["is_self"]) if "is_self" in r_keys else False
    if is_self_flag or (operator_map and sid_val in operator_map):
        op_nm = (operator_map.get(sid_val, "") if operator_map else "") or nm
        tag = f"我方运营:{op_nm}" if op_nm and op_nm != sid_val else "我方运营"
        return "self_operator", tag, (op_nm or "我方运营")
    if sid_val in cids_set:
        return "merchant", f"商家(本司沟通人):{nm}", nm

    raw_role = str(r["role"] or "unknown").strip() if "role" in r_keys else "unknown"
    is_locked = bool(r["role_locked"]) if "role_locked" in r_keys else False
    eff_role = raw_role
    if eff_role == "unknown" and not is_locked and nm and nm != sid_val:
        r_dec = classify_by_rules(nm)
        if r_dec is not None and r_dec.role in ("platform", "provider"):
            eff_role = r_dec.role

    if eff_role == "platform":
        return "platform", f"平台同事:{nm}", nm
    if eff_role == "provider":
        return "provider", f"物流服务商:{nm}", nm
    if eff_role == "merchant":
        return "other_merchant", f"其他公司商家:{nm}", nm
    if is_locked:
        return "non_business", f"非业务人员:{nm}", nm
    return "unclassified_member", f"未分类群成员:{nm}", nm


def _format_msg_row(
    r: sqlite3.Row,
    cids_set: set[str],
    *,
    max_chars: int = MAX_MSG_CHARS,
    operator_map: dict[str, str] | None = None,
    group_alias_map: dict[tuple[str, str], str] | None = None,
    is_new_delta: bool | None = None,
) -> dict[str, Any] | None:
    body = str(r["body"] or "").strip()
    rkind = str(r["kind"] or "text")
    if is_bare_visual_noise(body, rkind):
        return None
    if not body:
        body = f"[{rkind}消息]"
    speaker_role, speaker_tag, _ = _resolve_speaker_identity(
        r,
        cids_set,
        operator_map=operator_map,
        group_alias_map=group_alias_map,
    )
    room_tag = "私聊" if r["conv_kind"] == "private" else f"群:{r['conv_title'] or r['conversation_id']}"
    item_out: dict[str, Any] = {
        "msg_id": str(r["message_id"]),
        "time": str(r["sent_at"] or ""),
        "room": room_tag,
        "speaker": speaker_tag,
        "speaker_role": speaker_role,
        "text": body[:max_chars],
    }
    if is_new_delta is not None:
        item_out["is_new"] = bool(is_new_delta)
    return item_out



_WECHAT_QUOTE_BLOCK_RE = re.compile(
    r"^[「『]([^」』\n]{1,600})[」』]\s*(?:\n[-\s—]{4,}\n|\n)(.+)$",
    re.S,
)
_PROMPTING_QUESTION_OR_OFFER_RE = re.compile(
    r"([?？]|\b\d+(?:\.\d+)?\s*/\s*(?:kg|cbm|方|公斤)|走吗|走不走|可以吗|确认|安排|看下|合适吗|锁舱|截单|排仓|报个?价)",
    re.I,
)
_SHORT_DECISION_REPLY_RE = re.compile(
    r"^(?:好的|好|可以|行|没问题|ok|OK|安排|按这个走|就走这家|可以走|确认|行吧|那就这样)[！!。，,~～\s]*$"
)


def _collapse_wechat_quote_body(body: str) -> str:
    s = (body or "").strip()
    m = _WECHAT_QUOTE_BLOCK_RE.match(s)
    if not m:
        return s
    quoted_raw = re.sub(r"\s+", " ", m.group(1)).strip()
    reply_raw = m.group(2).strip()
    if not reply_raw:
        return s
    q_short = (quoted_raw[:22] + "…") if len(quoted_raw) > 23 else quoted_raw
    return f"↪回复[{q_short}]: {reply_raw}"


def build_denoised_company_history(
    rows: list[sqlite3.Row],
    cids_set: set[str],
    *,
    operator_map: dict[str, str] | None = None,
    group_alias_map: dict[tuple[str, str], str] | None = None,
    max_items: int = MAX_FULL_HISTORY_DENOISED_MSGS,
) -> tuple[list[dict[str, Any]], set[str]]:
    """4-step lossless business conversation denoiser & burst coalescer for 0->1 full-history comprehension."""
    kept_entries: list[dict[str, Any]] = []
    all_valid_msg_ids: set[str] = set()
    prev_kept_dt: datetime | None = None
    prev_kept_sender: str = ""
    prev_kept_was_prompting: bool = False

    for r in rows:
        mid = str(r["message_id"] or "")
        rkind = str(r["kind"] or "text").strip().lower()
        if rkind in ("system", "revoke"):
            continue
        raw_body = str(r["body"] or "").strip()
        if is_bare_visual_noise(raw_body, rkind) or is_friend_verify_only(raw_body):
            continue
        if is_buyer_merchandising_only_message(raw_body):
            continue

        collapsed_body = _collapse_wechat_quote_body(raw_body)
        if not collapsed_body:
            continue

        sid = str(r["sender_id"] or "")
        cur_dt = _parse_iso_dt(str(r["sent_at"] or ""))

        if is_trivial_noise_message(collapsed_body, rkind):
            is_contextual_confirm = (
                bool(_SHORT_DECISION_REPLY_RE.match(collapsed_body))
                and prev_kept_was_prompting
                and sid != prev_kept_sender
                and (
                    cur_dt is None
                    or prev_kept_dt is None
                    or abs((cur_dt - prev_kept_dt).total_seconds()) <= 86400
                )
            )
            if not is_contextual_confirm:
                continue

        speaker_role, speaker_tag, _ = _resolve_speaker_identity(
            r, cids_set, operator_map=operator_map, group_alias_map=group_alias_map
        )
        conv_id = str(r["conversation_id"] or "")
        room_tag = "私聊" if r["conv_kind"] == "private" else f"群:{r['conv_title'] or conv_id}"
        text_clipped = collapsed_body[:MAX_MSG_CHARS]
        all_valid_msg_ids.add(mid)

        # Step 3: Coalesce consecutive short fragments from the SAME speaker in the SAME room within 3 minutes
        if kept_entries:
            last = kept_entries[-1]
            last_dt = last.get("_last_dt")
            within_3m = (
                cur_dt is not None
                and last_dt is not None
                and 0 <= (cur_dt - last_dt).total_seconds() <= 180
            )
            if (
                within_3m
                and last.get("_sender_id") == sid
                and last.get("_conv_id") == conv_id
                and len(last.get("_first_piece", last["text"])) <= 52
                and len(text_clipped) <= 52
                and len(last["text"]) + len(text_clipped) + 3 <= 360
            ):
                last["text"] = f"{last['text']} ； {text_clipped}"
                last["_last_dt"] = cur_dt
                last["_merged_ids"].append(mid)
                if "FH" in text_clipped.upper() or "地址" in text_clipped or "有限" in text_clipped:
                    last["msg_id"] = mid
                prev_kept_dt = cur_dt
                prev_kept_sender = sid
                prev_kept_was_prompting = bool(_PROMPTING_QUESTION_OR_OFFER_RE.search(last["text"]))
                continue

        kept_entries.append(
            {
                "msg_id": mid,
                "time": str(r["sent_at"] or ""),
                "room": room_tag,
                "speaker": speaker_tag,
                "speaker_role": speaker_role,
                "text": text_clipped,
                "is_new": True,
                "_sender_id": sid,
                "_conv_id": conv_id,
                "_first_piece": text_clipped,
                "_last_dt": cur_dt,
                "_merged_ids": [mid],
            }
        )
        prev_kept_dt = cur_dt
        prev_kept_sender = sid
        prev_kept_was_prompting = bool(_PROMPTING_QUESTION_OR_OFFER_RE.search(text_clipped))

    # Strip internal scratch keys
    cleaned_out: list[dict[str, Any]] = []
    for it in kept_entries:
        cleaned_out.append(
            {
                "msg_id": it["msg_id"],
                "time": it["time"],
                "room": it["room"],
                "speaker": it["speaker"],
                "speaker_role": it["speaker_role"],
                "text": it["text"],
                "is_new": True,
            }
        )

    if len(cleaned_out) > max_items:
        head_n = min(120, max_items // 5)
        head_slice = cleaned_out[:head_n]
        tail_candidates = cleaned_out[head_n:]
        signal_re = re.compile(r"(FH\d|报价|/kg|/cbm|方|箱|KG|提货|地址|公司|有限|卡航|海运|班列|空派)", re.I)
        must_keep_idx = {
            idx for idx, item in enumerate(tail_candidates) if signal_re.search(item["text"])
        }
        rem_budget = max_items - len(head_slice)
        selected_tail_idx: set[int] = set()
        # Always prioritize most recent tail + signal messages in chronological order
        for idx in range(len(tail_candidates) - 1, -1, -1):
            if len(selected_tail_idx) >= rem_budget:
                break
            if idx >= len(tail_candidates) - (rem_budget // 2) or idx in must_keep_idx:
                selected_tail_idx.add(idx)
        if len(selected_tail_idx) < rem_budget:
            for idx in range(len(tail_candidates) - 1, -1, -1):
                if len(selected_tail_idx) >= rem_budget:
                    break
                selected_tail_idx.add(idx)
        cleaned_out = [*head_slice, *(tail_candidates[i] for i in sorted(selected_tail_idx))]

    return cleaned_out, all_valid_msg_ids


def _load_recent_operator_logs(conn: sqlite3.Connection, account_id: str, company_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
    logs = [
        {
            "type": str(r["action_type"] or "note"),
            "time": str(r["created_at"] or ""),
            "note": str(r["note"] or "")[:300],
        }
        for r in conn.execute(
            """
            SELECT action_type, note, created_at
            FROM company_logs
            WHERE account_id = ? AND company_id = ?
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            (account_id, company_id, limit),
        ).fetchall()
    ]
    closed_todos = [
        {
            "type": f"todo_{r['status']}",
            "time": str(r["completed_at"] or r["updated_at"] or ""),
            "note": f"[{r['kind']}] {r['title']}" + (f" -> {r['completion_note']}" if r["completion_note"] else ""),
        }
        for r in conn.execute(
            """
            SELECT kind, title, status, completion_note, completed_at, updated_at
            FROM company_todos
            WHERE account_id = ? AND company_id = ? AND status IN ('done', 'dismissed')
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (account_id, company_id, limit),
        ).fetchall()
    ]
    combined = sorted([*logs, *closed_todos], key=lambda x: x["time"], reverse=True)
    return combined[:limit]


def _execute_agent_tool(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    cids_set: set[str],
    aliases: set[str],
    all_rooms: list[str],
    multi_groups: set[str],
    tool_name: str,
    args: dict[str, Any],
) -> tuple[Any, set[str]]:
    """Execute one read-only verification tool on `conn`, returning `(result_json_serializable, seen_msg_ids)`."""
    seen_ids: set[str] = set()
    if not all_rooms and tool_name != "get_company_full_history":
        return [], seen_ids
    rph = ",".join("?" for _ in all_rooms) if all_rooms else "''"

    if tool_name == "search_company_messages":
        kw = str(args.get("keyword") or "").strip()[:80]
        before_time = str(args.get("before_time") or "").strip()
        try:
            lim = max(1, min(30, int(args.get("limit") or 20)))
        except (TypeError, ValueError):
            lim = 20
        sql = f"""
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                   v.kind AS conv_kind, COALESCE(v.title, '') AS conv_title,
                   c.is_self, c.role, COALESCE(c.role_locked, 0) AS role_locked, c.custom_remark, c.remark, c.nickname
            FROM messages m
            JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ? AND m.conversation_id IN ({rph})
              AND m.kind NOT IN ('system', 'revoke')
        """
        params: list[Any] = [account_id, *all_rooms]
        if kw:
            sql += " AND m.body LIKE ?"
            params.append(f"%{kw}%")
        if before_time:
            sql += " AND m.sent_at < ?"
            params.append(before_time)
        sql += " ORDER BY m.sent_at DESC, m.message_id DESC LIMIT ?"
        params.append(lim * 3)
        raw_desc = conn.execute(sql, params).fetchall()
        chron = list(reversed(raw_desc))
        visible = filter_company_visible_rows(
            conn, account_id, chron, cids_set=cids_set, aliases=aliases, multi_groups=multi_groups
        )
        formatted = []
        for r in visible[-lim:]:
            fm = _format_msg_row(r, cids_set, operator_map=load_operator_wxids(conn))
            if fm:
                seen_ids.add(fm["msg_id"])
                formatted.append(fm)
        return formatted, seen_ids

    if tool_name == "get_message_context_window":
        target_mid = str(args.get("message_id") or "").strip()
        try:
            win = max(1, min(15, int(args.get("window") or 8)))
        except (TypeError, ValueError):
            win = 8
        if not target_mid:
            return [], seen_ids
        anchor = conn.execute(
            f"""
            SELECT conversation_id, sent_at FROM messages
            WHERE account_id = ? AND message_id = ? AND conversation_id IN ({rph})
            """,
            [account_id, target_mid, *all_rooms],
        ).fetchone()
        if anchor is None:
            return [], seen_ids
        conv_id = str(anchor["conversation_id"])
        ts = str(anchor["sent_at"] or "")
        before_rows = conn.execute(
            """
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                   v.kind AS conv_kind, COALESCE(v.title, '') AS conv_title,
                   c.is_self, c.role, COALESCE(c.role_locked, 0) AS role_locked, c.custom_remark, c.remark, c.nickname
            FROM messages m
            JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ? AND m.conversation_id = ?
              AND m.kind NOT IN ('system', 'revoke')
              AND m.sent_at <= ?
            ORDER BY m.sent_at DESC, m.message_id DESC
            LIMIT ?
            """,
            (account_id, conv_id, ts, win + 5),
        ).fetchall()
        after_rows = conn.execute(
            """
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                   v.kind AS conv_kind, COALESCE(v.title, '') AS conv_title,
                   c.is_self, c.role, COALESCE(c.role_locked, 0) AS role_locked, c.custom_remark, c.remark, c.nickname
            FROM messages m
            JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ? AND m.conversation_id = ?
              AND m.kind NOT IN ('system', 'revoke')
              AND m.sent_at > ?
            ORDER BY m.sent_at ASC, m.message_id ASC
            LIMIT ?
            """,
            (account_id, conv_id, ts, win + 5),
        ).fetchall()
        combined_rows = [*reversed(before_rows), *after_rows]
        visible = filter_company_visible_rows(
            conn, account_id, combined_rows, cids_set=cids_set, aliases=aliases, multi_groups=multi_groups
        )
        formatted = []
        for r in visible:
            fm = _format_msg_row(r, cids_set, operator_map=load_operator_wxids(conn))
            if fm:
                seen_ids.add(fm["msg_id"])
                formatted.append(fm)
        return formatted, seen_ids

    if tool_name == "get_company_full_history":
        shipments = [
            dict(r)
            for r in conn.execute(
                """
                SELECT shipment_id, shop_id, event_date, status, order_no, channel,
                       cargo_summary, target_warehouse, quote_note
                FROM company_shipments
                WHERE account_id = ? AND company_id = ?
                ORDER BY event_date DESC, updated_at DESC
                LIMIT 30
                """,
                (account_id, company_id),
            ).fetchall()
        ]
        logs = _load_recent_operator_logs(conn, account_id, company_id, limit=25)
        return {"shipments": shipments, "operator_history": logs}, seen_ids

    return {"error": f"unknown_tool:{tool_name}"}, seen_ids


def _build_company_snapshot(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    trigger: str,
) -> dict[str, Any]:
    co = conn.execute(
        "SELECT * FROM companies WHERE account_id = ? AND company_id = ?",
        (account_id, company_id),
    ).fetchone()
    if co is None:
        raise KeyError("company_not_found")
    co_dict = dict(co)

    cids = [
        str(r["contact_id"])
        for r in conn.execute(
            "SELECT contact_id FROM company_contacts WHERE account_id = ? AND company_id = ?",
            (account_id, company_id),
        ).fetchall()
    ]
    if not cids:
        return {"status": "no_contacts", "co": co_dict}

    cids_set, aliases = load_company_contact_aliases(conn, account_id, cids)
    all_rooms, multi_groups = resolve_company_rooms(conn, account_id, cids, company_id=company_id)
    rph = ",".join("?" for _ in all_rooms) if all_rooms else "''"
    primary_rooms = [rm for rm in all_rooms if rm not in multi_groups]
    multi_rooms_list = [rm for rm in all_rooms if rm in multi_groups]

    def _row_sort_key(row: sqlite3.Row) -> tuple[float, str]:
        dt = _parse_iso_dt(str(row["sent_at"] or ""))
        return (dt.timestamp() if dt is not None else 0.0, str(row["message_id"] or ""))

    def _fetch_rooms_pre_and_delta(
        rooms_subset: list[str],
        *,
        pre_lim: int,
        delta_lim: int,
        full_lim: int,
        watermark: str | None,
    ) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
        if not rooms_subset:
            return [], []
        sub_ph = ",".join("?" for _ in rooms_subset)
        if watermark:
            p_desc = conn.execute(
                f"""
                SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                       v.kind AS conv_kind, COALESCE(v.title, '') AS conv_title,
                       c.is_self, c.role, COALESCE(c.role_locked, 0) AS role_locked, c.custom_remark, c.remark, c.nickname
                FROM messages m
                JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
                LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
                WHERE m.account_id = ? AND m.conversation_id IN ({sub_ph})
                  AND m.kind NOT IN ('system', 'revoke')
                  AND julianday(m.sent_at) <= julianday(?)
                ORDER BY julianday(m.sent_at) DESC, m.message_id DESC
                LIMIT ?
                """,
                [account_id, *rooms_subset, watermark, pre_lim],
            ).fetchall()
            d_asc = conn.execute(
                f"""
                SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                       v.kind AS conv_kind, COALESCE(v.title, '') AS conv_title,
                       c.is_self, c.role, COALESCE(c.role_locked, 0) AS role_locked, c.custom_remark, c.remark, c.nickname
                FROM messages m
                JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
                LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
                WHERE m.account_id = ? AND m.conversation_id IN ({sub_ph})
                  AND m.kind NOT IN ('system', 'revoke')
                  AND julianday(m.sent_at) > julianday(?)
                ORDER BY julianday(m.sent_at) ASC, m.message_id ASC
                LIMIT ?
                """,
                [account_id, *rooms_subset, watermark, delta_lim],
            ).fetchall()
            return list(reversed(p_desc)), list(d_asc)
        r_desc = conn.execute(
            f"""
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                   v.kind AS conv_kind, COALESCE(v.title, '') AS conv_title,
                   c.is_self, c.role, COALESCE(c.role_locked, 0) AS role_locked, c.custom_remark, c.remark, c.nickname
            FROM messages m
            JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ? AND m.conversation_id IN ({sub_ph})
              AND m.kind NOT IN ('system', 'revoke')
            ORDER BY julianday(m.sent_at) DESC, m.message_id DESC
            LIMIT ?
            """,
            [account_id, *rooms_subset, full_lim],
        ).fetchall()
        return [], list(reversed(r_desc))

    def _fetch_rooms_split_before_ts(
        rooms_subset: list[str],
        *,
        pre_lim: int,
        delta_lim: int,
        split_ts: str,
    ) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
        if not rooms_subset:
            return [], []
        sub_ph = ",".join("?" for _ in rooms_subset)
        p_desc = conn.execute(
            f"""
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                   v.kind AS conv_kind, COALESCE(v.title, '') AS conv_title,
                   c.is_self, c.role, COALESCE(c.role_locked, 0) AS role_locked, c.custom_remark, c.remark, c.nickname
            FROM messages m
            JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ? AND m.conversation_id IN ({sub_ph})
              AND m.kind NOT IN ('system', 'revoke')
              AND julianday(m.sent_at) < julianday(?)
            ORDER BY julianday(m.sent_at) DESC, m.message_id DESC
            LIMIT ?
            """,
            [account_id, *rooms_subset, split_ts, pre_lim],
        ).fetchall()
        d_asc = conn.execute(
            f"""
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                   v.kind AS conv_kind, COALESCE(v.title, '') AS conv_title,
                   c.is_self, c.role, COALESCE(c.role_locked, 0) AS role_locked, c.custom_remark, c.remark, c.nickname
            FROM messages m
            JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ? AND m.conversation_id IN ({sub_ph})
              AND m.kind NOT IN ('system', 'revoke')
              AND julianday(m.sent_at) >= julianday(?)
            ORDER BY julianday(m.sent_at) ASC, m.message_id ASC
            LIMIT ?
            """,
            [account_id, *rooms_subset, split_ts, delta_lim],
        ).fetchall()
        return list(reversed(p_desc)), list(d_asc)

    operator_map = load_operator_wxids(conn)
    co_region = normalize_region(str(co_dict.get("region") or "eu"))
    msg_cols_snap = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
    has_ingest_seq = "ingest_seq" in msg_cols_snap and "last_analyzed_ingest_seq" in co_dict
    is_full_history_init = (
        trigger in ("manual_refresh", "history_backfill")
        or not co_dict.get("last_analyzed_at")
    )
    last_analyzed_at = None if (is_full_history_init or trigger == "stranded_heal") else co_dict.get("last_analyzed_at")
    last_analyzed_seq = 0 if (is_full_history_init or trigger == "stranded_heal") else int(co_dict.get("last_analyzed_ingest_seq") or 0)

    max_room_ingest_seq = 0
    unseen_msg_ids: set[str] = set()
    max_inbound_seq_by_cid: dict[str, int] = {}
    max_any_inbound_seq = 0
    backfill_split_ts: str | None = None

    if has_ingest_seq and all_rooms:
        max_room_ingest_seq = int(
            conn.execute(
                f"SELECT COALESCE(MAX(ingest_seq), 0) FROM messages WHERE account_id = ? AND conversation_id IN ({rph}) AND kind NOT IN ('system', 'revoke')",
                [account_id, *all_rooms],
            ).fetchone()[0]
        )
        unseen_raw = conn.execute(
            f"""
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                   COALESCE(m.ingest_seq, 0) AS ingest_seq, c.is_self, c.role
            FROM messages m
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ? AND m.conversation_id IN ({rph})
              AND m.kind NOT IN ('system', 'revoke')
              AND COALESCE(m.ingest_seq, 0) > ?
            ORDER BY julianday(m.sent_at) ASC, m.message_id ASC
            """,
            [account_id, *all_rooms, last_analyzed_seq],
        ).fetchall()
        vis_unseen = filter_company_visible_rows(
            conn, account_id, unseen_raw, cids_set=cids_set, aliases=aliases, multi_groups=multi_groups
        )
        for ur in vis_unseen:
            umid = str(ur["message_id"])
            useq = int(ur["ingest_seq"] or 0)
            usid = str(ur["sender_id"] or "")
            unseen_msg_ids.add(umid)
            if (
                usid in cids_set
                and not is_bare_visual_noise(str(ur["body"] or ""), str(ur["kind"] or "text"))
                and not is_friend_verify_only(str(ur["body"] or ""))
            ):
                if useq > max_inbound_seq_by_cid.get(usid, 0):
                    max_inbound_seq_by_cid[usid] = useq
                if useq > max_any_inbound_seq:
                    max_any_inbound_seq = useq
        if last_analyzed_seq > 0 and last_analyzed_at and vis_unseen:
            earliest_unseen = str(vis_unseen[0]["sent_at"] or "")
            la_dt = _parse_iso_dt(str(last_analyzed_at))
            eu_dt = _parse_iso_dt(earliest_unseen)
            if earliest_unseen and la_dt is not None and eu_dt is not None and eu_dt <= la_dt:
                backfill_split_ts = earliest_unseen

    full_history_min_ts = ""
    if is_full_history_init:
        _, pri_delta = _fetch_rooms_pre_and_delta(
            primary_rooms,
            pre_lim=0,
            delta_lim=5000,
            full_lim=5000,
            watermark=None,
        )
        _, mul_delta_raw = _fetch_rooms_pre_and_delta(
            multi_rooms_list,
            pre_lim=0,
            delta_lim=8000,
            full_lim=8000,
            watermark=None,
        )
        pri_pre = []
        mul_pre_raw = []
    elif backfill_split_ts:
        pri_pre, pri_delta = _fetch_rooms_split_before_ts(
            primary_rooms,
            pre_lim=PRE_CONTEXT_LIMIT * 2,
            delta_lim=DELTA_MSG_LIMIT * 2,
            split_ts=backfill_split_ts,
        )
        mul_pre_raw, mul_delta_raw = _fetch_rooms_split_before_ts(
            multi_rooms_list,
            pre_lim=PRE_CONTEXT_LIMIT * 6,
            delta_lim=DELTA_MSG_LIMIT * 6,
            split_ts=backfill_split_ts,
        )
    else:
        pri_pre, pri_delta = _fetch_rooms_pre_and_delta(
            primary_rooms,
            pre_lim=PRE_CONTEXT_LIMIT * 2,
            delta_lim=DELTA_MSG_LIMIT * 2,
            full_lim=55,
            watermark=last_analyzed_at,
        )
        mul_pre_raw, mul_delta_raw = _fetch_rooms_pre_and_delta(
            multi_rooms_list,
            pre_lim=PRE_CONTEXT_LIMIT * 6,
            delta_lim=DELTA_MSG_LIMIT * 6,
            full_lim=240,
            watermark=last_analyzed_at,
        )
    mul_visible = filter_company_visible_rows(
        conn,
        account_id,
        [*mul_pre_raw, *mul_delta_raw],
        cids_set=cids_set,
        aliases=aliases,
        multi_groups=multi_groups,
    )
    mul_pre_ids = {str(r["message_id"]) for r in mul_pre_raw}
    mul_pre_vis = [r for r in mul_visible if str(r["message_id"]) in mul_pre_ids]
    mul_delta_vis = [r for r in mul_visible if str(r["message_id"]) not in mul_pre_ids]

    pre_rows_raw = sorted([*pri_pre, *mul_pre_vis], key=_row_sort_key)
    delta_rows_raw = sorted([*pri_delta, *mul_delta_vis], key=_row_sort_key)
    if is_full_history_init and delta_rows_raw:
        full_history_min_ts = str(delta_rows_raw[0]["sent_at"] or "")
    visible_combined = [*pre_rows_raw, *delta_rows_raw]
    raw_unfiltered_tail_ts = _max_utc_ts(
        pri_delta[-1]["sent_at"] if pri_delta else None,
        mul_delta_raw[-1]["sent_at"] if mul_delta_raw else None,
    )
    pre_id_set = {str(r["message_id"]) for r in pre_rows_raw}
    visible_pre = [r for r in visible_combined if str(r["message_id"]) in pre_id_set][-PRE_CONTEXT_LIMIT:]
    all_visible_delta = [r for r in visible_combined if str(r["message_id"]) not in pre_id_set]
    if is_full_history_init:
        delta_truncated = False
        visible_delta = all_visible_delta
    else:
        delta_truncated = len(all_visible_delta) > DELTA_MSG_LIMIT
        visible_delta = all_visible_delta[:DELTA_MSG_LIMIT]
        if delta_truncated and visible_delta:
            boundary_ts = str(visible_delta[-1]["sent_at"] or "")
            next_ts = str(all_visible_delta[DELTA_MSG_LIMIT]["sent_at"] or "")
            if boundary_ts and boundary_ts == next_ts:
                earlier = [r for r in visible_delta if str(r["sent_at"] or "") < boundary_ts]
                if earlier:
                    visible_delta = earlier
                else:
                    visible_delta = [
                        r for r in all_visible_delta if str(r["sent_at"] or "") <= boundary_ts
                    ]
                    delta_truncated = len(all_visible_delta) > len(visible_delta)

    group_alias_map: dict[tuple[str, str], str] = {}
    aliases_by_contact: dict[str, list[str]] = {}
    if all_rooms:
        try:
            for nr in conn.execute(
                f"SELECT conversation_id, contact_id, value FROM contact_names WHERE account_id = ? AND conversation_id IN ({rph}) AND trim(COALESCE(value, '')) != ''",
                [account_id, *all_rooms],
            ).fetchall():
                ncv = str(nr["conversation_id"] or "")
                ncid = str(nr["contact_id"] or "")
                nval = str(nr["value"] or "").strip()
                if ncid and nval:
                    group_alias_map.setdefault((ncv, ncid), nval)
                    cur_al = aliases_by_contact.setdefault(ncid, [])
                    if nval not in cur_al and len(cur_al) < 4:
                        cur_al.append(nval)
        except sqlite3.OperationalError:
            pass

    all_denoised_msg_ids: set[str] = set()
    if is_full_history_init:
        pre_lines = []
        delta_lines, all_denoised_msg_ids = build_denoised_company_history(
            visible_delta,
            cids_set,
            operator_map=operator_map,
            group_alias_map=group_alias_map,
            max_items=MAX_FULL_HISTORY_DENOISED_MSGS,
        )
    else:
        pre_lines = [
            fm
            for r in visible_pre
            if (
                fm := _format_msg_row(
                    r,
                    cids_set,
                    operator_map=operator_map,
                    group_alias_map=group_alias_map,
                    is_new_delta=(str(r["message_id"]) in unseen_msg_ids) if unseen_msg_ids else None,
                )
            )
            is not None
        ]
        delta_lines = [
            fm
            for r in visible_delta
            if (
                fm := _format_msg_row(
                    r,
                    cids_set,
                    operator_map=operator_map,
                    group_alias_map=group_alias_map,
                    is_new_delta=(str(r["message_id"]) in unseen_msg_ids) if unseen_msg_ids else True,
                )
            )
            is not None
        ]

    company_merchants_dir: list[dict[str, Any]] = []
    if cids:
        cph_dir = ",".join("?" for _ in cids)
        for mcr in conn.execute(
            f"SELECT contact_id, COALESCE(custom_remark, '') AS custom_remark, COALESCE(remark, '') AS remark, COALESCE(nickname, '') AS nickname FROM contacts WHERE account_id = ? AND contact_id IN ({cph_dir})",
            [account_id, *cids],
        ).fetchall():
            mcid = str(mcr["contact_id"])
            mdisp = mcr["custom_remark"].strip() or mcr["remark"].strip() or mcr["nickname"].strip() or mcid
            mal = [
                x
                for x in dict.fromkeys(
                    [
                        mcr["custom_remark"].strip(),
                        mcr["remark"].strip(),
                        mcr["nickname"].strip(),
                        *aliases_by_contact.get(mcid, []),
                    ]
                )
                if x and x != mdisp
            ]
            company_merchants_dir.append(
                {
                    "contact_id": mcid,
                    "name": mdisp,
                    "aliases": mal[:4],
                    "role": "merchant",
                    "role_desc": "本司客户沟通人（我方服务与促单对象）",
                }
            )

    role_desc_map = {
        "self_operator": "我方半托头程平台运营",
        "platform": "平台内部同事",
        "provider": "第三方物流服务商（承运货代，非客户）",
        "other_merchant": "同群其他公司商家（非本司）",
        "non_business": "已标记非业务人员",
        "unclassified_member": "未分类群成员",
    }
    other_participants_by_key: dict[str, dict[str, Any]] = {}
    for mr_vis in [*visible_pre, *visible_delta]:
        sid_v = str(mr_vis["sender_id"] or "")
        if not sid_v or sid_v in cids_set:
            continue
        s_role, _, s_name = _resolve_speaker_identity(
            mr_vis, cids_set, operator_map=operator_map, group_alias_map=group_alias_map
        )
        dedup_k = f"{s_role}:{sid_v}"
        if dedup_k not in other_participants_by_key:
            other_participants_by_key[dedup_k] = {
                "name": s_name,
                "aliases": [x for x in aliases_by_contact.get(sid_v, []) if x != s_name][:3],
                "role": s_role,
                "role_desc": role_desc_map.get(s_role, s_role),
            }

    participants_directory = {
        "company_merchants": company_merchants_dir,
        "other_participants": list(other_participants_by_key.values()),
    }

    if delta_truncated and visible_delta:
        raw_max_delta_ts = _max_utc_ts(str(visible_delta[-1]["sent_at"] or ""))
    else:
        raw_max_delta_ts = _max_utc_ts(
            str(delta_rows_raw[-1]["sent_at"] or "") if delta_rows_raw else "",
            raw_unfiltered_tail_ts,
        )
    latest_visible_ts = _max_utc_ts(
        str(co_dict.get("last_message_at") or ""),
        *(str(r["sent_at"] or "") for r in visible_delta),
    )

    eval_new_rows = (
        [r for r in visible_delta if str(r["message_id"]) in unseen_msg_ids]
        if (backfill_split_ts and unseen_msg_ids)
        else visible_delta
    )
    inbound_merchant_msg = any(
        str(r["sender_id"] or "") in cids_set
        and not is_bare_visual_noise(str(r["body"] or ""), str(r["kind"] or "text"))
        and not is_friend_verify_only(str(r["body"] or ""))
        for r in eval_new_rows
    )
    outbound_self_ts = max(
        (
            str(r["sent_at"] or "")
            for r in eval_new_rows
            if (bool(r["is_self"]) or str(r["sender_id"] or "") in operator_map)
            and not is_bare_visual_noise(str(r["body"] or ""), str(r["kind"] or "text"))
        ),
        default="",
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
            "SELECT shipment_id, shop_id, event_date, status, order_no, COALESCE(provider_name, '') AS provider_name, channel, cargo_summary, target_warehouse, quote_note FROM company_shipments WHERE account_id = ? AND company_id = ? ORDER BY event_date DESC LIMIT 25",
            (account_id, company_id),
        ).fetchall()
    ]
    open_ai_todos = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open' AND source = 'ai'",
            (account_id, company_id),
        ).fetchall()
    ]
    operator_logs = _load_recent_operator_logs(conn, account_id, company_id, limit=10)
    group_titles_lower = {
        str(r["title"] or "").strip().lower()
        for r in conn.execute(
            f"SELECT title FROM conversations WHERE account_id = ? AND conversation_id IN ({rph}) AND kind = 'group'",
            [account_id, *all_rooms],
        ).fetchall()
        if str(r["title"] or "").strip()
    }
    dedicated_group_titles: list[str] = []
    if primary_rooms:
        pph_grp = ",".join("?" for _ in primary_rooms)
        dedicated_group_titles = [
            str(r["title"]).strip()
            for r in conn.execute(
                f"SELECT title FROM conversations WHERE account_id = ? AND conversation_id IN ({pph_grp}) AND kind = 'group' AND trim(COALESCE(title, '')) != ''",
                [account_id, *primary_rooms],
            ).fetchall()
            if str(r["title"] or "").strip()
        ]

    already_window_ids = {
        *(str(r["message_id"]) for r in visible_pre),
        *(str(r["message_id"]) for r in visible_delta),
    }
    historical_clue_lines: list[dict[str, Any]] = []
    if primary_rooms:
        pph_clue = ",".join("?" for _ in primary_rooms)
        early_onboarding_rows = conn.execute(
            f"""
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                   v.kind AS conv_kind, COALESCE(v.title, '') AS conv_title,
                   c.is_self, c.role, COALESCE(c.role_locked, 0) AS role_locked, c.custom_remark, c.remark, c.nickname
            FROM messages m
            JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ? AND m.conversation_id IN ({pph_clue})
              AND m.kind NOT IN ('system', 'revoke')
            ORDER BY julianday(m.sent_at) ASC, m.message_id ASC
            LIMIT 8
            """,
            [account_id, *primary_rooms],
        ).fetchall()
        clue_kw_list = [
            "%公司%", "%有限%", "%科技%", "%贸易%", "%商贸%", "%实业%", "%电子%", "%家居%",
            "%营业执照%", "%提货%", "%工厂地址%", "%装柜%", "%自送%", "%退税%", "%限进%", "%锂电%", "%MSDS%",
        ]
        clue_kw_sql = " OR ".join("m.body LIKE ?" for _ in clue_kw_list)
        kw_hist_rows = conn.execute(
            f"""
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                   v.kind AS conv_kind, COALESCE(v.title, '') AS conv_title,
                   c.is_self, c.role, COALESCE(c.role_locked, 0) AS role_locked, c.custom_remark, c.remark, c.nickname
            FROM messages m
            JOIN conversations v ON v.account_id = m.account_id AND v.conversation_id = m.conversation_id
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ? AND m.conversation_id IN ({pph_clue})
              AND m.kind NOT IN ('system', 'revoke')
              AND ({clue_kw_sql})
            ORDER BY julianday(m.sent_at) DESC, m.message_id DESC
            LIMIT 12
            """,
            [account_id, *primary_rooms, *clue_kw_list],
        ).fetchall()
        seen_clue_ids = set(already_window_ids)
        combined_clue_rows: list[sqlite3.Row] = []
        for cr_row in [*early_onboarding_rows, *reversed(kw_hist_rows)]:
            cmid = str(cr_row["message_id"])
            if cmid in seen_clue_ids:
                continue
            seen_clue_ids.add(cmid)
            combined_clue_rows.append(cr_row)
            if len(combined_clue_rows) >= 14:
                break
        combined_clue_rows.sort(key=_row_sort_key)
        historical_clue_lines = [
            fm
            for r in combined_clue_rows
            if (
                fm := _format_msg_row(
                    r,
                    cids_set,
                    operator_map=operator_map,
                    group_alias_map=group_alias_map,
                    is_new_delta=False,
                )
            )
            is not None
        ]

    has_active_company_context = bool(
        (co_dict.get("rolling_memory") or "").strip()
        or co_dict.get("stage") != "新建联"
        or shipments
        or open_ai_todos
        or operator_logs
    )
    if has_active_company_context:
        has_substantive_delta = any(
            not is_bare_visual_noise(str(r["body"] or ""), str(r["kind"] or "text"))
            and not is_friend_verify_only(str(r["body"] or ""))
            for r in visible_delta
        )
    else:
        has_substantive_delta = any(
            not is_trivial_noise_message(str(r["body"] or ""), str(r["kind"] or "text"))
            for r in visible_delta
        )

    new_delta_eu_fh: set[str] = set()
    for r in eval_new_rows:
        for ord_no in extract_regional_orders(str(r["body"] or ""), co_region):
            new_delta_eu_fh.add(ord_no)

    substantive_delta_rows = [
        r
        for r in eval_new_rows
        if not is_bare_visual_noise(str(r["body"] or ""), str(r["kind"] or "text"))
        and not is_friend_verify_only(str(r["body"] or ""))
    ]
    open_campaign_or_icebreak = [
        td for td in open_ai_todos if str(td.get("kind") or "") in ("campaign", "icebreak")
    ]
    pure_private_outbound_campaign_touch = bool(
        substantive_delta_rows
        and open_campaign_or_icebreak
        and outbound_self_ts
        and not new_delta_eu_fh
        and all(
            str(r["conv_kind"] or "") == "private"
            and (bool(r["is_self"]) or str(r["sender_id"] or "") in operator_map)
            for r in substantive_delta_rows
        )
        and any(outbound_self_ts >= str(td.get("updated_at") or "") for td in open_campaign_or_icebreak)
    )

    memory_doc = None
    if "memory_doc_json" in co_dict:
        from .memory_ledger import load_company_memory_doc

        memory_doc = load_company_memory_doc(conn, account_id, company_id, auto_bootstrap=True, persist_bootstrap=False)

    return {
        "status": "ok",
        "trigger": trigger,
        "region": co_region,
        "memory_doc": memory_doc,
        "max_room_ingest_seq": max_room_ingest_seq,
        "max_inbound_seq_by_cid": max_inbound_seq_by_cid,
        "max_any_inbound_seq": max_any_inbound_seq,
        "co": co_dict,
        "cids": cids,
        "cids_set": cids_set,
        "aliases": aliases,
        "participants_directory": participants_directory,
        "all_rooms": all_rooms,
        "multi_groups": multi_groups,
        "is_full_history_init": is_full_history_init,
        "history_min_msg_ts": full_history_min_ts,
        "all_denoised_msg_ids": all_denoised_msg_ids,
        "latest_substantive_ts": (delta_lines[-1]["time"] if (is_full_history_init and delta_lines) else ""),
        "pre_lines": pre_lines,
        "delta_lines": delta_lines,
        "has_substantive_delta": has_substantive_delta,
        "inbound_merchant_msg": inbound_merchant_msg,
        "outbound_self_ts": outbound_self_ts,
        "pure_private_outbound_campaign_touch": pure_private_outbound_campaign_touch,
        "raw_max_delta_ts": raw_max_delta_ts,
        "delta_truncated": delta_truncated,
        "latest_visible_ts": latest_visible_ts,
        "shops": shops,
        "shipments": shipments,
        "open_ai_todos": open_ai_todos,
        "operator_logs": operator_logs,
        "group_titles_lower": group_titles_lower,
        "dedicated_group_titles": dedicated_group_titles,
        "historical_clue_lines": historical_clue_lines,
        "new_delta_eu_fh": new_delta_eu_fh,
    }


# Known legacy prompt-example strings from Schema 39-41 that small models occasionally echoed verbatim
_KNOWN_TEMPLATE_PROBES: dict[str, str] = {
    "不锈钢餐厨刀具": "餐厨刀具",
    "18箱餐厨刀具 340KG": "餐厨刀具",
    "18箱 · 340KG": "340KG",
    "德国 DTM2 / 英国": "DTM2",
    "德国卡航 16.5/kg含税": "16.5",
    "16.5/KG含税": "16.5",
}


def _is_ungrounded_template_echo(
    conn: sqlite3.Connection,
    account_id: str,
    all_rooms: list[str],
    val: str,
) -> bool:
    s = (val or "").strip()
    if not s:
        return False
    probe = _KNOWN_TEMPLATE_PROBES.get(s)
    if not probe:
        return False
    if not all_rooms:
        return True
    rph = ",".join("?" for _ in all_rooms)
    hit = conn.execute(
        f"SELECT 1 FROM messages WHERE account_id = ? AND conversation_id IN ({rph}) AND body LIKE ? LIMIT 1",
        [account_id, *all_rooms, f"%{probe}%"],
    ).fetchone()
    return hit is None


_GENERIC_CARGO_FILLER_RE = re.compile(
    r"(?:半托管|半托|全托管|全托|头程|备货|产品|商品|货物|杂货|品类|大件|小件|普货|特货|"
    r"英区|欧区|欧洲|美区|德国|英国|法国|意大利|西班牙|波兰|荷兰|比利时|"
    r"海运|卡航|班列|铁路|空派|空运|拼柜|整柜|自税|包税|递延|提货|运输|物流|未知|暂无|等)",
    re.IGNORECASE,
)


def extract_concrete_product_bigrams(val: str) -> list[str]:
    """Extract 2-char concrete product bigrams from a cargo_category string (stripping generic logistics/region filler)."""
    s = (val or "").strip()
    if not s:
        return []
    stripped = _GENERIC_CARGO_FILLER_RE.sub(" ", s)
    chunks = re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z]{3,}", stripped)
    if not chunks:
        # Fallback for attribute-only labels like '带电产品' / '纯液体'
        chunks = re.findall(r"(?:带电|带磁|纯电|液体|粉末|膏体|敏感货)", s)
    bigrams: list[str] = []
    for ch in chunks:
        if re.fullmatch(r"[A-Za-z]+", ch):
            bigrams.append(ch.lower())
        else:
            for i in range(len(ch) - 1):
                bg = ch[i : i + 2]
                if bg not in bigrams:
                    bigrams.append(bg)
    return bigrams


def is_cargo_category_grounded_in_company(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    cids_set: set[str],
    aliases: set[str],
    all_rooms: list[str],
    multi_groups: set[str],
    val: str,
    extra_grounded_text: str = "",
) -> bool:
    bigrams = extract_concrete_product_bigrams(val)
    if not bigrams:
        return True
    blob_parts: list[str] = [extra_grounded_text.lower()]
    if all_rooms:
        rph = ",".join("?" for _ in all_rooms)
        raw_rows = conn.execute(
            f"""
            SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                   c.is_self, c.role
            FROM messages m
            LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
            WHERE m.account_id = ? AND m.conversation_id IN ({rph}) AND m.kind NOT IN ('system', 'revoke')
            ORDER BY m.sent_at ASC, m.message_id ASC
            """,
            [account_id, *all_rooms],
        ).fetchall()
        if not raw_rows:
            return True
        vis = filter_company_visible_rows(
            conn, account_id, raw_rows, cids_set=cids_set, aliases=aliases, multi_groups=multi_groups
        )
        blob_parts.extend(str(r["body"] or "").lower() for r in vis)
    else:
        return True
    co_row = conn.execute(
        "SELECT manual_note FROM companies WHERE account_id = ? AND company_id = ?",
        (account_id, company_id),
    ).fetchone()
    if co_row and co_row["manual_note"]:
        blob_parts.append(str(co_row["manual_note"]).lower())
    for lr in conn.execute(
        "SELECT note FROM company_logs WHERE account_id = ? AND company_id = ?",
        (account_id, company_id),
    ).fetchall():
        if lr["note"]:
            blob_parts.append(str(lr["note"]).lower())
    ded_rooms_g = [rm for rm in all_rooms if rm not in multi_groups]
    for gt_r in (
        conn.execute(
            f"SELECT title FROM conversations WHERE account_id = ? AND conversation_id IN ({','.join('?' for _ in ded_rooms_g)}) AND kind = 'group'",
            [account_id, *ded_rooms_g],
        ).fetchall()
        if ded_rooms_g
        else []
    ):
        if gt_r[0]:
            blob_parts.append(str(gt_r[0]).lower())
    if cids_set:
        c_list_g = sorted(cids_set)
        for cr_g in conn.execute(
            f"SELECT custom_remark, remark, nickname FROM contacts WHERE account_id = ? AND contact_id IN ({','.join('?' for _ in c_list_g)})",
            [account_id, *c_list_g],
        ).fetchall():
            for cv_g in cr_g:
                if cv_g:
                    blob_parts.append(str(cv_g).lower())
    for sh_g in conn.execute(
        "SELECT cargo_summary FROM company_shipments WHERE account_id = ? AND company_id = ? AND cargo_summary != '' AND (source = 'manual' OR status = 'ordered' OR COALESCE(evidence_msg_ids, '[]') NOT IN ('', '[]'))",
        (account_id, company_id),
    ).fetchall():
        blob_parts.append(str(sh_g[0]).lower())

    full_blob = " ".join(blob_parts)
    if any(bg in full_blob for bg in bigrams):
        return True
    # Allow semantic category generalization (e.g. '草坪灯/壁灯' -> '户外照明灯具') when core product root noun character appears in company's dedicated context
    if len(val.strip()) > 10:
        return False
    stripped_val = re.sub(
        r"(欧区|英区|美区|欧洲|美国|英国|德国|波兰|法国|西班牙|意大利|东莞|深圳|广州|义乌|宁波|半托|全托|半托管|头程|备货|发货|提货|出货|交仓|干线|物流|大件|小件|户外|室内|家用|商用|跨境|常备|主力|产品|货品|用品|商品|配件|器材|设备|制品|工具|类目|普货|敏货|带电|有资质|等|其他)",
        "",
        val,
    )
    stop_chars = set("货提发走仓箱票批件方吨柜海空铁卡")
    root_chars = [ch for ch in stripped_val if "\u4e00" <= ch <= "\u9fff" and ch not in stop_chars]
    return bool(root_chars) and any(rc in full_blob for rc in root_chars)


_CONCRETE_DEMAND_QTY_OR_CONTAINER_RE = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:箱|件|托|托盘|方|立方|cbm|kg|公斤|吨|柜|尺|gp|hq|票)"
    r"|整柜|拼柜|拼箱|小柜|高柜|大柜|一柜|两柜|40hq|40gp|20gp"
    r"|(?:几|十来|十几|几十|百来|几百)\s*(?:箱|方|立方|公斤|kg|吨))",
    re.IGNORECASE,
)
_CONCRETE_WAREHOUSE_OR_PICKUP_RE = re.compile(
    r"(?:\b(?:DTM|HAJ|FRA|BER|LEJ|NUE|STR|MUC|CGN|DUS|WRO|KTW|POZ|SZZ|BHX|LBA|MAN|EMA|LTN|XRY|MAD|BCN|CDG|ORY|LYS|MRS|MXP|FCO|BLQ)\d+\b"
    r"|拉格比|考文垂|多特蒙德|汉堡仓|不莱梅|法兰克福仓|查尔斯顿"
    r"|(?:东莞|深圳|广州|义乌|宁波|佛山|中山|厦门|泉州|青岛|上海|天津)\s*(?:提货|交仓|装柜|出货|发货))",
    re.IGNORECASE,
)
_CONCRETE_PRODUCT_ATTR_RE = re.compile(
    r"(?:带电|内置电|纯电|带磁|弱磁|液体|膏体|粉末|敏感货|带电池|成人用品|假阳具|润滑)",
    re.IGNORECASE,
)
_CONCRETE_SHIPPING_SCHEDULE_RE = re.compile(
    r"(?:(?:下周|本周|这周|明天|后天|月底|月初|\d{1,2}月\d{1,2}[号日]?)\s*(?:有货|出货|发货|交仓|装柜|备货)"
    r"|(?:一票货|一批货|有批货|有票货)\s*(?:要发|要走|发|走|去|到))",
    re.IGNORECASE,
)
_NO_DEMAND_HOLD_ONLY_RE = re.compile(
    r"(?:没有(?:具体)?备货|暂无备货|暂时没货|最近没货|目前没货|还没(?:有)?备货|后面有货|有需要(?:再)?(?:找|联系)|先看看|发份?(?:欧区|欧洲)?(?:价卡|报价表))",
    re.IGNORECASE,
)
_QUOTE_EVIDENCE_RE = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:/|\+|元/|块/|rmb/|usd/)\s*(?:\d+(?:\.\d+)?\s*)*\s*(?:kg|cbm|方|公斤|柜|票)"
    r"|\d{3,5}\s*(?:元|美金|usd)?\s*/\s*(?:cbm|方|柜)"
    r"|特批价?|已报价|可以做\s*\d+"
    r"|(?:考虑|对比|核算|商量|申请).{0,8}(?:价格|单价|运费|报价)"
    r"|(?:价格|单价|运费).{0,6}(?:偏高|太贵|贵了|合适|可以|优惠))",
    re.IGNORECASE,
)


def company_has_concrete_shipment_demand(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    co: dict[str, Any],
    resolved_cargo: dict[str, str],
    cids_set: set[str],
    aliases: set[str],
    all_rooms: list[str],
    multi_groups: set[str],
    new_valid_shipments: int = 0,
) -> bool:
    """Deterministic engineering gate for transitioning out of '新建联' into '需求沟通' / '报价促单'.
    Prevents one-sided outbound cold pitches / general price-card broadcasts or vague merchant replies
    ('发个价卡先看看', '目前还没有备货计划', e.g. '商家-lin zelz') from advancing stage before the merchant
    expresses an actual concrete shipment requirement.
    """
    # 1) Explicit manual assets, shops, or verified shipments
    if new_valid_shipments > 0:
        return True
    if str(co.get("manual_note") or "").strip():
        return True
    try:
        locks = json.loads(co.get("cargo_locks_json") or "{}")
    except Exception:
        locks = {}
    if locks.get("typical_volume") or locks.get("cargo_category"):
        return True
    if (
        conn.execute(
            "SELECT 1 FROM company_shops WHERE account_id = ? AND company_id = ? LIMIT 1",
            (account_id, company_id),
        ).fetchone()
        is not None
    ):
        return True
    if (
        conn.execute(
            """
            SELECT 1 FROM company_shipments
            WHERE account_id = ? AND company_id = ? AND status != 'cancelled'
              AND (source = 'manual' OR status IN ('ordered', 'external') OR (COALESCE(evidence_msg_ids, '[]') NOT IN ('', '[]') AND cargo_summary != ''))
            LIMIT 1
            """,
            (account_id, company_id),
        ).fetchone()
        is not None
    ):
        return True

    # Check operator manual logs for concrete volume/product notes
    for lr in conn.execute(
        "SELECT action_type, note FROM company_logs WHERE account_id = ? AND company_id = ? ORDER BY created_at DESC LIMIT 15",
        (account_id, company_id),
    ).fetchall():
        lnote = str(lr["note"] or "")
        if _CONCRETE_DEMAND_QTY_OR_CONTAINER_RE.search(lnote) or _CONCRETE_PRODUCT_ATTR_RE.search(lnote):
            return True

    if not all_rooms:
        return False

    rph = ",".join("?" for _ in all_rooms)
    msg_rows = conn.execute(
        f"""
        SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
               COALESCE(c.is_self, 0) AS is_self, COALESCE(c.role, 'unknown') AS role
        FROM messages m
        LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
        WHERE m.account_id = ? AND m.conversation_id IN ({rph})
          AND m.kind NOT IN ('system', 'revoke')
        ORDER BY m.sent_at DESC LIMIT 80
        """,
        [account_id, *all_rooms],
    ).fetchall()
    if not msg_rows:
        # Synthetic unit-test company with 0 messages in DB: fall back to seeded cargo_profile / rolling_memory
        seed_blob = " ".join(
            [
                str(resolved_cargo.get("typical_volume") or ""),
                str(resolved_cargo.get("cargo_category") or ""),
                str(co.get("rolling_memory") or ""),
            ]
        )
        return bool(_CONCRETE_DEMAND_QTY_OR_CONTAINER_RE.search(seed_blob) or _CONCRETE_PRODUCT_ATTR_RE.search(seed_blob))

    vis_rows = filter_company_visible_rows(
        conn,
        account_id,
        list(reversed(msg_rows)),
        cids_set=cids_set,
        aliases=aliases,
        multi_groups=multi_groups,
    )
    dedicated_group_ids = set(all_rooms) - set(multi_groups) - set(cids_set)

    # Demand-side messages: merchant's own messages + non-self messages inside verified dedicated docking groups
    # (Explicitly EXCLUDES `is_self` 1:1 outbound cold pitches / general price-card tables!)
    demand_texts: list[str] = []
    has_merchant_file_or_img = False
    for r in vis_rows:
        sid = str(r["sender_id"] or "")
        conv_id = str(r["conversation_id"] or "")
        mkind = str(r["kind"] or "text")
        mbody = str(r["body"] or "").strip()
        is_merchant = sid in cids_set
        is_ded_peer = (conv_id in dedicated_group_ids) and not bool(r["is_self"])
        if not (is_merchant or is_ded_peer):
            continue
        if is_merchant and mkind in ("file", "image") and not is_bare_visual_noise(mbody, mkind):
            has_merchant_file_or_img = True
        if not is_trivial_noise_message(mbody, mkind) and not is_buyer_merchandising_only_message(mbody):
            demand_texts.append(mbody)

    if has_merchant_file_or_img and demand_texts:
        return True
    if not demand_texts:
        return False

    active_demand_lines = [
        line
        for line in demand_texts
        if _CONCRETE_DEMAND_QTY_OR_CONTAINER_RE.search(line)
        or not _NO_DEMAND_HOLD_ONLY_RE.search(line)
    ]
    if not active_demand_lines:
        return False

    demand_blob = "\n".join(active_demand_lines)
    if (
        _CONCRETE_DEMAND_QTY_OR_CONTAINER_RE.search(demand_blob)
        or _CONCRETE_WAREHOUSE_OR_PICKUP_RE.search(demand_blob)
        or _CONCRETE_SHIPPING_SCHEDULE_RE.search(demand_blob)
        or _CONCRETE_PRODUCT_ATTR_RE.search(demand_blob)
    ):
        return True

    return False


def company_has_quote_evidence(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    co: dict[str, Any],
    resolved_cargo: dict[str, str],
    cids_set: set[str],
    aliases: set[str],
    all_rooms: list[str],
    multi_groups: set[str],
) -> bool:
    """Verify actual pricing/quote evidence exists before entering '报价促单' (vs '需求沟通')."""
    if str(resolved_cargo.get("latest_quote_summary") or "").strip():
        return True
    if (
        conn.execute(
            "SELECT 1 FROM company_shipments WHERE account_id = ? AND company_id = ? AND quote_note != '' LIMIT 1",
            (account_id, company_id),
        ).fetchone()
        is not None
    ):
        return True
    for lr in conn.execute(
        "SELECT note FROM company_logs WHERE account_id = ? AND company_id = ? ORDER BY created_at DESC LIMIT 10",
        (account_id, company_id),
    ).fetchall():
        if _QUOTE_EVIDENCE_RE.search(str(lr["note"] or "")):
            return True
    if not all_rooms:
        return False
    rph = ",".join("?" for _ in all_rooms)
    msg_rows = conn.execute(
        f"""
        SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
               COALESCE(c.is_self, 0) AS is_self, COALESCE(c.role, 'unknown') AS role
        FROM messages m
        LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
        WHERE m.account_id = ? AND m.conversation_id IN ({rph})
          AND m.kind NOT IN ('system', 'revoke')
        ORDER BY m.sent_at DESC LIMIT 60
        """,
        [account_id, *all_rooms],
    ).fetchall()
    if not msg_rows:
        return True
    vis_rows = filter_company_visible_rows(
        conn,
        account_id,
        list(reversed(msg_rows)),
        cids_set=cids_set,
        aliases=aliases,
        multi_groups=multi_groups,
    )
    vis_blob = "\n".join(str(r["body"] or "") for r in vis_rows)
    return bool(_QUOTE_EVIDENCE_RE.search(vis_blob))



def _is_company_silent_over_30_days(snap: dict[str, Any]) -> bool:
    latest_ts = str(snap.get("latest_substantive_ts") or snap.get("latest_visible_ts") or "").strip()
    dt = _parse_iso_dt(latest_ts)
    if dt is None:
        return False
    return (datetime.now(timezone.utc) - dt) > timedelta(days=30)


def _persist_suspected_role_if_unlocked(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    raw_role: str,
    raw_reason: str,
    now: str,
) -> None:
    sr = (raw_role or "").strip().lower()
    if sr not in ("provider", "platform"):
        return
    locked_row = conn.execute(
        """
        SELECT 1 FROM company_contacts cc
        JOIN contacts c ON c.account_id = cc.account_id AND c.contact_id = cc.contact_id
        WHERE cc.account_id = ? AND cc.company_id = ? AND COALESCE(c.role_locked, 0) = 1
        LIMIT 1
        """,
        (account_id, company_id),
    ).fetchone()
    if locked_row is not None:
        return
    try:
        conn.execute(
            "UPDATE companies SET suspected_role = ?, suspected_role_reason = ?, updated_at = ? WHERE account_id = ? AND company_id = ?",
            (sr, (raw_reason or "").strip()[:120], now, account_id, company_id),
        )
    except sqlite3.OperationalError:
        pass


def _persist_ai_shipments_list(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    co: dict[str, Any],
    snap: dict[str, Any],
    raw_shipments: list[Any],
    seen_msg_ids: set[str],
    today_iso: str,
) -> tuple[bool, int]:
    existing_orders = {
        str(r["order_no"])
        for r in conn.execute(
            "SELECT order_no FROM company_shipments WHERE account_id = ? AND company_id = ? AND order_no != ''",
            (account_id, company_id),
        ).fetchall()
    }
    if _is_ungrounded_template_echo(conn, account_id, snap["all_rooms"], "18箱餐厨刀具 340KG"):
        conn.execute(
            "DELETE FROM company_shipments WHERE account_id = ? AND company_id = ? AND source = 'ai' AND status = 'intent' AND cargo_summary = '18箱餐厨刀具 340KG' AND (field_locks_json IS NULL OR field_locks_json = '{}')",
            (account_id, company_id),
        )
    if str(snap.get("trigger") or "") == "manual_refresh":
        conn.execute(
            "DELETE FROM company_shipments WHERE account_id = ? AND company_id = ? AND source = 'ai' AND status = 'intent' AND COALESCE(evidence_msg_ids, '[]') IN ('', '[]') AND (field_locks_json IS NULL OR field_locks_json = '{}')",
            (account_id, company_id),
        )

    verified_orders_in_msgs = set(snap["new_delta_eu_fh"]) | existing_orders
    new_order_recorded = False
    valid_shipments_upserted = 0
    co_reg_leg = normalize_region(str(snap.get("region") or co.get("region") or "eu"))

    for raw_sh in raw_shipments or []:
        sh = raw_sh if isinstance(raw_sh, AgentShipmentItem) else AgentShipmentItem.model_validate(raw_sh)
        if _is_ungrounded_template_echo(conn, account_id, snap["all_rooms"], sh.cargo_summary):
            continue
        st = sh.status if sh.status in VALID_SHIPMENT_STATUSES else "intent"
        ch = normalize_regional_channel(sh.channel, co_reg_leg) if sh.channel not in VALID_CHANNELS else sh.channel
        ord_clean = (sh.order_no or "").strip()
        if ord_clean and ord_clean not in verified_orders_in_msgs:
            canonical_ords = extract_regional_orders(ord_clean, co_reg_leg)
            cand_ord = canonical_ords[0] if len(canonical_ords) == 1 and canonical_ords[0] == ord_clean else ""
            found_for_company = False
            if cand_ord and snap["all_rooms"]:
                rph_ord = ",".join("?" for _ in snap["all_rooms"])
                cand_rows = conn.execute(
                    f"""
                    SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                           c.is_self, c.role
                    FROM messages m
                    LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
                    WHERE m.account_id = ? AND m.conversation_id IN ({rph_ord})
                      AND m.kind NOT IN ('system', 'revoke')
                      AND m.body LIKE ?
                    ORDER BY m.sent_at ASC, m.message_id ASC
                    LIMIT 20
                    """,
                    [account_id, *snap["all_rooms"], f"%{cand_ord}%"],
                ).fetchall()
                vis_ord_rows = filter_company_visible_rows(
                    conn,
                    account_id,
                    cand_rows,
                    cids_set=snap["cids_set"],
                    aliases=snap["aliases"],
                    multi_groups=snap["multi_groups"],
                )
                found_for_company = any(cand_ord in extract_regional_orders(str(r["body"] or ""), co_reg_leg) for r in vis_ord_rows)
            if not found_for_company:
                ord_clean = ""
                if st == "ordered":
                    st = "intent"
        if ord_clean and ord_clean not in existing_orders:
            new_order_recorded = True
        cleaned_sh_cargo = clean_shipment_cargo_summary(sh.cargo_summary, from_raw_order_msg=bool(ord_clean))
        if not cleaned_sh_cargo and not ord_clean:
            continue
        ev_ids = [mid for mid in sh.evidence_msg_ids if mid in seen_msg_ids]
        if not ord_clean and not ev_ids:
            continue
        valid_shipments_upserted += 1
        ev_day = sh.event_date or today_iso
        prov_tag = (sh.provider_name or "").strip()[:12]
        dk = f"order:{ord_clean}" if ord_clean else (f"ai_intent:{ev_day}:{ch or 'any'}:{prov_tag}" if prov_tag else f"ai_intent:{ev_day}:{ch or 'any'}")
        create_or_update_shipment(
            conn,
            account_id,
            company_id,
            shop_id=sh.shop_id,
            event_date=ev_day,
            status=st,
            order_no=ord_clean,
            provider_name=sh.provider_name,
            channel=ch,
            cargo_summary=cleaned_sh_cargo,
            target_warehouse=sh.target_warehouse,
            quote_note=sh.quote_note,
            evidence_msg_ids=ev_ids,
            source="ai",
            dedupe_key=dk,
        )
    return new_order_recorded, valid_shipments_upserted


def _apply_short_circuit_or_commit(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    snap: dict[str, Any],
    commit_out: AgentCommitOutput | None,
    *,
    short_circuit: str | None = None,
    valid_msg_ids: set[str] | None = None,
) -> dict[str, Any]:
    now = _utc_now()
    today = beijing_today()
    today_iso = today.isoformat()
    tomorrow_iso = (today + timedelta(days=1)).isoformat()
    co_row = conn.execute(
        "SELECT * FROM companies WHERE account_id = ? AND company_id = ?",
        (account_id, company_id),
    ).fetchone()
    if co_row is None:
        raise KeyError("company_not_found")
    co = dict(co_row)
    co_keys = set(co.keys())

    if snap.get("delta_truncated") and snap.get("raw_max_delta_ts"):
        watermark_advance = _max_utc_ts(
            str(co.get("last_analyzed_at") or ""),
            str(snap.get("raw_max_delta_ts") or ""),
        )
    else:
        watermark_advance = _max_utc_ts(
            str(co.get("last_analyzed_at") or ""),
            str(snap.get("raw_max_delta_ts") or ""),
            str(snap.get("latest_visible_ts") or ""),
        )

    max_seq_adv = max(int(co.get("last_analyzed_ingest_seq") or 0), int(snap.get("max_room_ingest_seq") or 0))
    has_seq_cols = "last_analyzed_ingest_seq" in co_keys and "dirty_since" in co_keys

    if short_circuit == "empty_delta":
        with atomic_transaction(conn):
            next_wm_e = watermark_advance or co.get("last_analyzed_at")
            if has_seq_cols:
                hi_empty_sql = ", history_initialized = 1" if (snap.get("is_full_history_init") and "history_initialized" in co_keys) else ""
                conn.execute(
                    f"UPDATE companies SET last_analyzed_at = COALESCE(?, last_analyzed_at), last_analyzed_ingest_seq = ?, dirty_since = NULL{hi_empty_sql}, updated_at = ? WHERE account_id = ? AND company_id = ?",
                    (next_wm_e, max_seq_adv, now, account_id, company_id),
                )
            elif watermark_advance and watermark_advance != (co.get("last_analyzed_at") or ""):
                conn.execute(
                    "UPDATE companies SET last_analyzed_at = ?, updated_at = ? WHERE account_id = ? AND company_id = ?",
                    (watermark_advance, now, account_id, company_id),
                )
        return {"updated": False, "reason": "empty_delta", "steps_used": 0}

    if short_circuit == "stranded_no_messages":
        with atomic_transaction(conn):
            if "followup_mode" in co_keys:
                ds_sql = ", dirty_since = NULL" if has_seq_cols else ""
                conn.execute(
                    f"UPDATE companies SET followup_mode = 'dormant', next_review_at = NULL, pending_agent_trigger = ''{ds_sql}, updated_at = ? WHERE account_id = ? AND company_id = ?",
                    (now, account_id, company_id),
                )
        return {"updated": False, "reason": "stranded_no_messages", "steps_used": 0}

    if short_circuit == "agent_no_commit":
        with atomic_transaction(conn):
            trig_val = str(snap.get("trigger") or "")
            preserve_wm = trig_val in ("manual_refresh", "new_messages", "stranded_heal")
            next_rev = tomorrow_iso if trig_val in ("operator_done", "silence_review") else co.get("next_review_at")
            next_wm = co.get("last_analyzed_at") if preserve_wm else (watermark_advance or co.get("last_analyzed_at") or now)
            if "followup_mode" in co_keys:
                conn.execute(
                    """
                    UPDATE companies
                    SET pending_agent_trigger = '',
                        last_analyzed_at = ?,
                        next_review_at = ?,
                        updated_at = ?
                    WHERE account_id = ? AND company_id = ?
                    """,
                    (next_wm, next_rev, now, account_id, company_id),
                )
            elif not preserve_wm:
                conn.execute(
                    "UPDATE companies SET last_analyzed_at = ?, updated_at = ? WHERE account_id = ? AND company_id = ?",
                    (next_wm, now, account_id, company_id),
                )
        return {"updated": False, "reason": "agent_no_commit"}

    if short_circuit == "price_card_outbound_only":
        with atomic_transaction(conn):
            out_ts = str(snap.get("outbound_self_ts") or "")
            if out_ts:
                for td in snap.get("open_ai_todos", []):
                    if td["kind"] in ("campaign", "icebreak") and out_ts >= str(td.get("updated_at") or ""):
                        conn.execute(
                            """
                            UPDATE company_todos
                            SET status = 'done', completion_note = '微信已发送价卡/触达，待商家回复',
                                completed_at = ?, updated_at = ?
                            WHERE account_id = ? AND todo_id = ? AND status = 'open'
                            """,
                            (now, now, account_id, td["todo_id"]),
                        )
            wm = watermark_advance or now
            pc_seq_sql = ", last_analyzed_ingest_seq = ?, dirty_since = NULL" if has_seq_cols else ""
            pc_seq_vals = [max_seq_adv] if has_seq_cols else []
            conn.execute(
                f"""
                UPDATE companies
                SET followup_mode = 'price_card_pool',
                    next_review_at = NULL,
                    pending_agent_trigger = '',
                    last_message_at = COALESCE(MAX(last_message_at, ?), last_message_at, ?),
                    last_analyzed_at = ?,
                    updated_at = ?{pc_seq_sql}
                WHERE account_id = ? AND company_id = ?
                """,
                (snap.get("latest_visible_ts") or None, snap.get("latest_visible_ts") or None, wm, now, *pc_seq_vals, account_id, company_id),
            )
        return {"updated": False, "reason": "price_card_outbound_only", "steps_used": 0}

    if short_circuit == "silence_cap_parked":
        with atomic_transaction(conn):
            sc_ds_sql = ", dirty_since = NULL" if has_seq_cols else ""
            conn.execute(
                f"""
                UPDATE companies
                SET followup_mode = 'price_card_pool',
                    next_review_at = NULL,
                    pending_agent_trigger = ''{sc_ds_sql},
                    updated_at = ?
                WHERE account_id = ? AND company_id = ?
                """,
                (now, account_id, company_id),
            )
        return {"updated": True, "company_id": company_id, "reason": "silence_cap_parked", "steps_used": 0}

    assert commit_out is not None
    seen_msg_ids = set(valid_msg_ids or set()) | set(snap.get('all_denoised_msg_ids') or set())
    trigger = str(snap["trigger"])
    inbound_merchant_msg = bool(snap["inbound_merchant_msg"])
    consumed_wm = watermark_advance or now

    # Fast-path A: `noop` zero-drift commit (leaves memory_doc_json byte-identical!)
    if isinstance(commit_out, dict) and commit_out.get("action") == "noop":
        res_ids = [str(x) for x in (commit_out.get("resolve_todo_ids") or []) if x]
        with atomic_transaction(conn):
            if res_ids:
                tph = ",".join("?" for _ in res_ids)
                conn.execute(
                    f"UPDATE company_todos SET status = 'done', completion_note = 'Agent检测到对话已跟进闭环', completed_at = ?, updated_at = ? WHERE account_id = ? AND company_id = ? AND source = 'ai' AND status = 'open' AND todo_id IN ({tph})",
                    [now, now, account_id, company_id, *res_ids],
                )
            seq_sql = ", last_analyzed_ingest_seq = ?, dirty_since = NULL" if has_seq_cols else ""
            seq_vals = [max_seq_adv] if has_seq_cols else []
            pend_sql = ", pending_agent_trigger = ''" if "pending_agent_trigger" in co_keys else ""
            conn.execute(
                f"UPDATE companies SET last_message_at = COALESCE(?, last_message_at), last_analyzed_at = ?, updated_at = ?{seq_sql}{pend_sql} WHERE account_id = ? AND company_id = ?",
                (snap.get("latest_visible_ts") or None, consumed_wm, now, *seq_vals, account_id, company_id),
            )
        return {"updated": True, "reason": "noop", "company_id": company_id}

    # Fast-path B: `MemoryPatchPayload` (`action == 'patch'`) structured CompanyMemoryDoc & unlimited slot todos
    from .memory_ledger import (
        MemoryPatchPayload,
        compact_memory_doc,
        load_company_memory_doc,
        mine_company_pickup_and_constraints_from_history,
        save_company_memory_doc,
        sync_threads_to_unlimited_ai_todos,
    )

    if isinstance(commit_out, MemoryPatchPayload):
        with atomic_transaction(conn):
            doc = load_company_memory_doc(conn, account_id, company_id, auto_bootstrap=True)
            cargo_locks_p: dict[str, bool] = json.loads(co.get("cargo_locks_json") or "{}") if "cargo_locks_json" in co_keys else {}
            has_hist_ship_p = any(s.get("status") == "ordered" for s in snap.get("shipments") or []) or len(snap.get("shipments") or []) >= 2

            if commit_out.resolve_todo_ids:
                tph = ",".join("?" for _ in commit_out.resolve_todo_ids)
                conn.execute(
                    f"UPDATE company_todos SET status = 'done', completion_note = 'Agent检测到对话已跟进闭环', completed_at = ?, updated_at = ? WHERE account_id = ? AND company_id = ? AND source = 'ai' AND status = 'open' AND todo_id IN ({tph})",
                    [now, now, account_id, company_id, *commit_out.resolve_todo_ids],
                )

            mined_p_patch, mined_c_patch, mined_t_patch = mine_company_pickup_and_constraints_from_history(
                conn, account_id, company_id
            )
            doc.profile.pickup_locations.extend(mined_p_patch)
            doc.profile.operation_constraints.extend(mined_c_patch)
            doc.profile.cargo_traits.extend(mined_t_patch)

            new_ord_p = False
            if commit_out.shipments:
                new_ord_p, _ = _persist_ai_shipments_list(
                    conn,
                    account_id,
                    company_id,
                    co=co,
                    snap=snap,
                    raw_shipments=commit_out.shipments,
                    seen_msg_ids=seen_msg_ids,
                    today_iso=today_iso,
                )
                has_hist_ship_p = True

            if commit_out.profile_patch is not None:
                pp = commit_out.profile_patch
                if pp.pickup_locations:
                    doc.profile.pickup_locations.extend(pp.pickup_locations)
                if pp.preferred_providers:
                    doc.profile.preferred_providers.extend(pp.preferred_providers)
                if pp.contact_roles:
                    doc.profile.contact_roles.extend(pp.contact_roles)
                if pp.cargo_traits:
                    doc.profile.cargo_traits.extend(pp.cargo_traits)
                if pp.operation_constraints:
                    doc.profile.operation_constraints.extend(pp.operation_constraints)
                for pfield in ("target_markets", "preferred_channels", "cargo_category", "typical_volume"):
                    if cargo_locks_p.get(pfield):
                        setattr(doc.profile, pfield, clean_cargo_value(co.get(pfield), 80))
                    else:
                        cur_pf_val = clean_cargo_value(co.get(pfield), 80)
                        new_pf_val = clean_cargo_value(getattr(pp, pfield, ""), 80)
                        if pfield == "cargo_category" and new_pf_val and not is_cargo_category_grounded_in_company(
                            conn,
                            account_id,
                            company_id,
                            cids_set=snap["cids_set"],
                            aliases=snap["aliases"],
                            all_rooms=snap["all_rooms"],
                            multi_groups=snap["multi_groups"],
                            val=new_pf_val,
                        ):
                            new_pf_val = ""
                        merged_pf = _merge_habitual_profile_value(
                            pfield,
                            cur_pf_val,
                            new_pf_val,
                            has_historical_shipments=has_hist_ship_p,
                            trigger=str(snap.get("trigger") or ""),
                        )
                        if merged_pf:
                            setattr(doc.profile, pfield, merged_pf)
            else:
                for pfield in ("target_markets", "preferred_channels", "cargo_category", "typical_volume"):
                    if cargo_locks_p.get(pfield):
                        setattr(doc.profile, pfield, clean_cargo_value(co.get(pfield), 80))

            if commit_out.quote_upserts:
                doc.quote_matrix.extend(commit_out.quote_upserts)

            existing_threads_by_tk = {th.topic_key: th for th in doc.active_threads}
            for uth in commit_out.upsert_threads:
                prev_th = existing_threads_by_tk.get(uth.topic_key)
                if prev_th is not None and prev_th.operator_gate.last_action and not uth.operator_gate.last_action:
                    uth.operator_gate = prev_th.operator_gate
                existing_threads_by_tk[uth.topic_key] = uth

            closed_tks: set[str] = set()
            for cth in commit_out.close_threads:
                closed_tks.add(cth.topic_key)
                existing_threads_by_tk.pop(cth.topic_key, None)
                if not cth.closed_at:
                    cth.closed_at = today_iso
                doc.recent_outcomes.append(cth)

            doc.active_threads = list(existing_threads_by_tk.values())
            if commit_out.ui_digest.strip():
                doc.ui_digest = clean_rolling_memory_text(commit_out.ui_digest, 220)

            from .memory_ledger import _rollup_shipments_into_doc_in_place

            _rollup_shipments_into_doc_in_place(
                conn, account_id, company_id, doc, fallback_market=doc.profile.target_markets
            )
            is_silent_vet_p = bool(snap.get("is_full_history_init")) and _is_company_silent_over_30_days(snap)
            if is_silent_vet_p:
                for th_s in doc.active_threads:
                    th_s.todo.needed = False
                    th_s.next_review_at = None

            doc = compact_memory_doc(doc, bound_contact_ids=snap["cids_set"])

            next_stage_p = str(co["stage"])
            has_any_ord_db = (
                co["stage"] == "已下单"
                or new_ord_p
                or bool(snap["new_delta_eu_fh"])
                or conn.execute(
                    "SELECT 1 FROM company_shipments WHERE account_id = ? AND company_id = ? AND status = 'ordered' LIMIT 1",
                    (account_id, company_id),
                ).fetchone() is not None
            )
            if not co["stage_locked"]:
                if has_any_ord_db:
                    next_stage_p = "已下单"
                elif commit_out.recommended_stage in VALID_STAGES:
                    next_stage_p = normalize_stage(commit_out.recommended_stage)

            if is_silent_vet_p:
                conn.execute(
                    "UPDATE company_todos SET status = 'done', completion_note = '超过30天历史归档沉默保护，抑制过期催单', completed_at = ?, updated_at = ? WHERE account_id = ? AND company_id = ? AND source = 'ai' AND status = 'open'",
                    (now, now, account_id, company_id),
                )
                open_todo_cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM company_todos WHERE account_id = ? AND company_id = ? AND status = 'open'",
                        (account_id, company_id),
                    ).fetchone()[0]
                )
            else:
                open_todo_cnt = sync_threads_to_unlimited_ai_todos(
                    conn,
                    account_id,
                    company_id,
                    doc,
                    primary_contact_id=co.get("primary_contact_id"),
                    next_stage=next_stage_p,
                    max_inbound_merchant_seq_by_contact=snap.get("max_inbound_seq_by_cid") or {},
                    max_any_inbound_merchant_seq=int(snap.get("max_any_inbound_seq") or 0),
                    closed_topic_keys=closed_tks,
                    seen_msg_ids=seen_msg_ids,
                )

            save_company_memory_doc(conn, account_id, company_id, doc)

            proj_mem = clean_rolling_memory_text(doc.ui_digest, 400) or clean_rolling_memory_text(co.get("rolling_memory") or "", 400)
            latest_q = doc.quote_matrix[-1].quote_text if doc.quote_matrix else clean_cargo_value(co.get("latest_quote_summary"), 80)
            if cargo_locks_p.get("latest_quote_summary"):
                latest_q = clean_cargo_value(co.get("latest_quote_summary"), 80)

            lead_th = next((t for t in doc.active_threads if t.blocker_type or t.blocker_note), None)
            next_bt = str(co.get("blocker_type") or "") if cargo_locks_p.get("blocker") else (lead_th.blocker_type if lead_th else "")
            next_bn = str(co.get("blocker_note") or "") if cargo_locks_p.get("blocker") else (lead_th.blocker_note if lead_th else "")

            review_dates = [t.next_review_at for t in doc.active_threads if not t.todo.needed and t.next_review_at]
            derived_review = min(review_dates) if (open_todo_cnt == 0 and review_dates) else None
            if next_stage_p == "暂缓" and co["stage_locked"]:
                derived_mode = "dormant"
            elif open_todo_cnt > 0 or derived_review:
                derived_mode = "active"
            elif next_stage_p == "已下单":
                derived_mode = "dormant"
            else:
                derived_mode = "price_card_pool"

            next_sug_p, next_ev_p = _resolve_next_suggested_company_name(
                co,
                snap,
                raw_detected_name=commit_out.detected_company_name,
                raw_evidence_msg_id=commit_out.name_evidence_msg_id,
                seen_msg_ids=seen_msg_ids,
            )

            seq_clause = ", last_analyzed_ingest_seq = ?, dirty_since = NULL" if has_seq_cols else ""
            seq_args = [max_seq_adv if not snap.get("delta_truncated") else int(co.get("last_analyzed_ingest_seq") or 0)] if has_seq_cols else []
            hi_clause_p = ""
            hi_args_p: list[Any] = []
            if snap.get("is_full_history_init") and "history_initialized" in co_keys:
                prev_hmin = str(co.get("history_min_msg_ts") or "").strip()
                new_hmin = str(snap.get("history_min_msg_ts") or "").strip()
                eff_hmin = min(x for x in (prev_hmin, new_hmin) if x) if (prev_hmin or new_hmin) else ""
                hi_clause_p = ", history_initialized = 1, history_min_msg_ts = ?"
                hi_args_p = [eff_hmin]
            _persist_suspected_role_if_unlocked(
                conn,
                account_id,
                company_id,
                raw_role=commit_out.suspected_non_merchant_role,
                raw_reason=commit_out.suspected_role_reason,
                now=now,
            )
            conn.execute(
                f"""
                UPDATE companies SET
                    rolling_memory = ?, stage = ?, ai_suggested_name = ?, name_evidence_msg_id = ?,
                    target_markets = ?, preferred_channels = ?, cargo_category = ?, typical_volume = ?, latest_quote_summary = ?,
                    blocker_type = ?, blocker_note = ?, followup_mode = ?, next_review_at = ?, pending_agent_trigger = '',
                    last_message_at = COALESCE(?, last_message_at), last_analyzed_at = ?, updated_at = ?{seq_clause}{hi_clause_p}
                WHERE account_id = ? AND company_id = ?
                """,
                (
                    proj_mem,
                    next_stage_p,
                    next_sug_p,
                    next_ev_p,
                    doc.profile.target_markets or clean_cargo_value(co.get("target_markets"), 80),
                    doc.profile.preferred_channels or clean_cargo_value(co.get("preferred_channels"), 80),
                    doc.profile.cargo_category or clean_cargo_value(co.get("cargo_category"), 80),
                    doc.profile.typical_volume or clean_cargo_value(co.get("typical_volume"), 80),
                    latest_q,
                    next_bt if next_bt in VALID_BLOCKER_TYPES else "",
                    next_bn,
                    derived_mode,
                    derived_review,
                    snap.get("latest_visible_ts") or None,
                    consumed_wm,
                    now,
                    *seq_args,
                    *hi_args_p,
                    account_id,
                    company_id,
                ),
            )
        return {"updated": True, "company_id": company_id}

    with atomic_transaction(conn):
        # 1. Rolling memory & cargo profile (respecting manual locks)
        cleaned_ai_mem = clean_rolling_memory_text(commit_out.updated_rolling_memory, 400)
        cleaned_prev_mem = clean_rolling_memory_text(co.get("rolling_memory") or "", 400)
        next_memory = cleaned_ai_mem if commit_out.updated_rolling_memory.strip() else cleaned_prev_mem
        if not cleaned_ai_mem and commit_out.updated_rolling_memory.strip():
            next_memory = cleaned_prev_mem

        next_stage = str(co["stage"])
        if not co["stage_locked"] and commit_out.recommended_stage in VALID_STAGES:
            cand_stage = normalize_stage(commit_out.recommended_stage)
            # Never downgrade an already-ordered company back to pre-order stages automatically
            has_hist_order = (
                co["stage"] == "已下单"
                or conn.execute(
                    "SELECT 1 FROM company_shipments WHERE account_id = ? AND company_id = ? AND status = 'ordered' LIMIT 1",
                    (account_id, company_id),
                ).fetchone()
                is not None
            )
            if has_hist_order and cand_stage not in ("已下单", "暂缓"):
                next_stage = "已下单"
            else:
                next_stage = cand_stage

        next_suggested, next_ev_msg = _resolve_next_suggested_company_name(
            co,
            snap,
            raw_detected_name=commit_out.detected_company_name,
            raw_evidence_msg_id=commit_out.name_evidence_msg_id,
            seen_msg_ids=seen_msg_ids,
        )

        cargo_locks: dict[str, bool] = json.loads(co.get("cargo_locks_json") or "{}") if "cargo_locks_json" in co_keys else {}
        has_hist_ship_c = any(s.get("status") == "ordered" for s in snap.get("shipments") or []) or len(snap.get("shipments") or []) >= 2
        cargo_cols_sql = ""
        cargo_vals: list[Any] = []
        if "target_markets" in co_keys:
            resolved_cargo: dict[str, str] = {}
            for ck in CARGO_PROFILE_KEYS:
                cur_v = clean_cargo_value(co.get(ck), 80)
                ai_v = clean_cargo_value(getattr(commit_out, ck, ""), 80)
                if cargo_locks.get(ck):
                    resolved_cargo[ck] = cur_v
                else:
                    if _is_ungrounded_template_echo(conn, account_id, snap["all_rooms"], ai_v):
                        ai_v = ""
                    if _is_ungrounded_template_echo(conn, account_id, snap["all_rooms"], cur_v):
                        cur_v = ""
                    if ck == "cargo_category" and ai_v and not is_cargo_category_grounded_in_company(
                        conn,
                        account_id,
                        company_id,
                        cids_set=snap["cids_set"],
                        aliases=snap["aliases"],
                        all_rooms=snap["all_rooms"],
                        multi_groups=snap["multi_groups"],
                        val=ai_v,
                    ):
                        ai_v = ""
                    if ck == "cargo_category" and cur_v and not is_cargo_category_grounded_in_company(
                        conn,
                        account_id,
                        company_id,
                        cids_set=snap["cids_set"],
                        aliases=snap["aliases"],
                        all_rooms=snap["all_rooms"],
                        multi_groups=snap["multi_groups"],
                        val=cur_v,
                    ):
                        cur_v = ""
                    if ck == "latest_quote_summary":
                        resolved_cargo[ck] = ai_v if str(snap.get("trigger") or "") == "manual_refresh" else (ai_v or cur_v)
                    else:
                        resolved_cargo[ck] = _merge_habitual_profile_value(
                            ck,
                            cur_v,
                            ai_v,
                            has_historical_shipments=has_hist_ship_c,
                            trigger=str(snap.get("trigger") or ""),
                        )
            cargo_cols_sql = ", " + ", ".join(f"{ck} = ?" for ck in CARGO_PROFILE_KEYS)
            cargo_vals = [resolved_cargo[ck] for ck in CARGO_PROFILE_KEYS]

        # 2. Shipments upsert (with strict EU-FH anti-hallucination guard)
        existing_orders = {
            str(r["order_no"])
            for r in conn.execute(
                "SELECT order_no FROM company_shipments WHERE account_id = ? AND company_id = ? AND order_no != ''",
                (account_id, company_id),
            ).fetchall()
        }
        # Clean up any previously echoed unlocked template shipment ('18箱餐厨刀具 340KG') or evidenceless AI intent rows on manual_refresh
        if _is_ungrounded_template_echo(conn, account_id, snap["all_rooms"], "18箱餐厨刀具 340KG"):
            conn.execute(
                "DELETE FROM company_shipments WHERE account_id = ? AND company_id = ? AND source = 'ai' AND status = 'intent' AND cargo_summary = '18箱餐厨刀具 340KG' AND (field_locks_json IS NULL OR field_locks_json = '{}')",
                (account_id, company_id),
            )
        if str(snap.get("trigger") or "") == "manual_refresh":
            conn.execute(
                "DELETE FROM company_shipments WHERE account_id = ? AND company_id = ? AND source = 'ai' AND status = 'intent' AND COALESCE(evidence_msg_ids, '[]') IN ('', '[]') AND (field_locks_json IS NULL OR field_locks_json = '{}')",
                (account_id, company_id),
            )

        verified_orders_in_msgs = set(snap["new_delta_eu_fh"]) | existing_orders
        new_order_recorded = False
        valid_shipments_upserted = 0
        for sh in commit_out.shipments:
            if _is_ungrounded_template_echo(conn, account_id, snap["all_rooms"], sh.cargo_summary):
                continue
            st = sh.status if sh.status in VALID_SHIPMENT_STATUSES else "intent"
            co_reg_leg = normalize_region(str(snap.get('region') or co.get('region') or 'eu'))
            ch = normalize_regional_channel(sh.channel, co_reg_leg) if sh.channel not in VALID_CHANNELS else sh.channel
            ord_clean = (sh.order_no or '').strip()
            if ord_clean and ord_clean not in verified_orders_in_msgs:
                canonical_ords = extract_regional_orders(ord_clean, co_reg_leg)
                cand_ord = canonical_ords[0] if len(canonical_ords) == 1 and canonical_ords[0] == ord_clean else ""
                found_for_company = False
                if cand_ord and snap["all_rooms"]:
                    rph_ord = ",".join("?" for _ in snap["all_rooms"])
                    cand_rows = conn.execute(
                        f"""
                        SELECT m.message_id, m.conversation_id, m.sender_id, m.sent_at, m.kind, m.body, m.raw_json,
                               c.is_self, c.role
                        FROM messages m
                        LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
                        WHERE m.account_id = ? AND m.conversation_id IN ({rph_ord})
                          AND m.kind NOT IN ('system', 'revoke')
                          AND m.body LIKE ?
                        ORDER BY m.sent_at ASC, m.message_id ASC
                        LIMIT 20
                        """,
                        [account_id, *snap["all_rooms"], f"%{cand_ord}%"],
                    ).fetchall()
                    vis_ord_rows = filter_company_visible_rows(
                        conn,
                        account_id,
                        cand_rows,
                        cids_set=snap["cids_set"],
                        aliases=snap["aliases"],
                        multi_groups=snap["multi_groups"],
                    )
                    found_for_company = any(cand_ord in extract_regional_orders(str(r["body"] or ""), co_reg_leg) for r in vis_ord_rows)
                if not found_for_company:
                    ord_clean = ""
                    if st == "ordered":
                        st = "intent"
            if ord_clean and ord_clean not in existing_orders:
                new_order_recorded = True
            cleaned_sh_cargo = clean_shipment_cargo_summary(sh.cargo_summary, from_raw_order_msg=bool(ord_clean))
            if not cleaned_sh_cargo and not ord_clean:
                continue
            ev_ids = [mid for mid in sh.evidence_msg_ids if mid in seen_msg_ids]
            if not ord_clean and not ev_ids:
                continue
            valid_shipments_upserted += 1
            ev_day = sh.event_date or today_iso
            prov_tag = (sh.provider_name or "").strip()[:12]
            dk = f"order:{ord_clean}" if ord_clean else (f"ai_intent:{ev_day}:{ch or 'any'}:{prov_tag}" if prov_tag else f"ai_intent:{ev_day}:{ch or 'any'}")
            create_or_update_shipment(
                conn,
                account_id,
                company_id,
                shop_id=sh.shop_id,
                event_date=ev_day,
                status=st,
                order_no=ord_clean,
                provider_name=sh.provider_name,
                channel=ch,
                cargo_summary=cleaned_sh_cargo,
                target_warehouse=sh.target_warehouse,
                quote_note=sh.quote_note,
                evidence_msg_ids=ev_ids,
                source="ai",
                dedupe_key=dk,
            )

        if (new_order_recorded or snap["new_delta_eu_fh"]) and not co["stage_locked"]:
            next_stage = "已下单"
        elif not co["stage_locked"] and next_stage in ("需求沟通", "报价促单"):
            eff_cargo_map = resolved_cargo if "target_markets" in co_keys else {k: str(co.get(k) or "") for k in CARGO_PROFILE_KEYS}
            has_concrete_demand = company_has_concrete_shipment_demand(
                conn,
                account_id,
                company_id,
                co=co,
                resolved_cargo=eff_cargo_map,
                cids_set=snap["cids_set"],
                aliases=snap["aliases"],
                all_rooms=snap["all_rooms"],
                multi_groups=snap["multi_groups"],
                new_valid_shipments=valid_shipments_upserted,
            )
            if not has_concrete_demand or (
                commit_out.blocker_type == "polite_hold"
                and str(co["stage"]) == "新建联"
                and valid_shipments_upserted == 0
            ):
                next_stage = "新建联"
            elif next_stage == "报价促单" and not company_has_quote_evidence(
                conn,
                account_id,
                company_id,
                co=co,
                resolved_cargo=eff_cargo_map,
                cids_set=snap["cids_set"],
                aliases=snap["aliases"],
                all_rooms=snap["all_rooms"],
                multi_groups=snap["multi_groups"],
            ):
                next_stage = "需求沟通"

        # 3. Resolve AI todos listed in resolve_todo_ids FIRST (never touching source='manual')
        if commit_out.resolve_todo_ids:
            tph = ",".join("?" for _ in commit_out.resolve_todo_ids)
            conn.execute(
                f"""
                UPDATE company_todos
                SET status = 'done', completion_note = 'Agent检测到对话已跟进闭环', completed_at = ?, updated_at = ?
                WHERE account_id = ? AND company_id = ?
                  AND source = 'ai' AND status = 'open'
                  AND todo_id IN ({tph})
                """,
                [now, now, account_id, company_id, *commit_out.resolve_todo_ids],
            )

        # 4. Normalize follow-up plan (supporting both Schema 42 `followup_plan` and legacy `upsert_todos`)
        plan = commit_out.followup_plan
        if (plan is None or not plan.mode.strip()) and commit_out.upsert_todos:
            first_td = next((t for t in commit_out.upsert_todos if t.title.strip()), None)
            if first_td is not None:
                plan = AgentFollowupPlan(
                    mode="todo",
                    kind=first_td.kind,
                    title=first_td.title,
                    reason=first_td.reason,
                    due_date=first_td.due_date,
                    evidence_msg_id=first_td.evidence_msg_id,
                )

        plan_mode = (plan.mode.strip() if plan else "")
        plan_due = _clean_iso_date(plan.due_date if plan else None) or today_iso
        plan_review = _clean_iso_date(plan.next_review_at if plan else None)

        # HARD INVARIANT: operator_done with zero new inbound merchant message NEVER recreates a due_date <= today todo!
        if trigger == "operator_done" and not inbound_merchant_msg and plan_mode == "todo" and plan_due <= today_iso:
            plan_mode = "wait_and_review"
            plan_review = max(plan_review or tomorrow_iso, tomorrow_iso)
        if bool(snap.get("is_full_history_init")) and _is_company_silent_over_30_days(snap):
            plan_mode = "dormant" if next_stage == "已下单" else "price_card_pool"
            plan_review = None

        # Compute silence_chase_count
        prev_silence = int(co.get("silence_chase_count") or 0)
        if inbound_merchant_msg:
            next_silence = 0
        elif trigger == "silence_review":
            next_silence = prev_silence + 1
        else:
            next_silence = prev_silence

        next_followup_mode = str(co.get("followup_mode") or "active")
        if next_followup_mode not in VALID_FOLLOWUP_MODES:
            next_followup_mode = "active"
        next_review_at: str | None = co.get("next_review_at")

        is_locked_paused = (next_stage == "暂缓" and bool(co["stage_locked"]))
        if is_locked_paused:
            next_followup_mode = "dormant"
            next_review_at = None
        elif plan_mode == "todo" and plan is not None and plan.title.strip():
            ev_mid = plan.evidence_msg_id if (plan.evidence_msg_id and plan.evidence_msg_id in seen_msg_ids) else None
            ev_body = ""
            ev_sender_role = ""
            if ev_mid:
                ev_r = conn.execute(
                    """
                    SELECT m.body, m.sender_id, m.conversation_id,
                           COALESCE(c.is_self, 0) AS is_self, COALESCE(c.role, 'unknown') AS role,
                           COALESCE(c.role_locked, 0) AS role_locked,
                           COALESCE(c.custom_remark, '') AS custom_remark,
                           COALESCE(c.remark, '') AS remark, COALESCE(c.nickname, '') AS nickname
                    FROM messages m
                    LEFT JOIN contacts c ON c.account_id = m.account_id AND c.contact_id = m.sender_id
                    WHERE m.account_id = ? AND m.message_id = ?
                    """,
                    (account_id, ev_mid),
                ).fetchone()
                if ev_r is not None:
                    ev_body = str(ev_r["body"] or "")
                    ev_sender_role, _, _ = _resolve_speaker_identity(
                        ev_r, snap["cids_set"], operator_map=load_operator_wxids(conn)
                    )
            if is_buyer_merchandising_todo(plan.title, plan.reason, ev_body) or is_provider_dunning_or_inverted_todo(
                plan.title,
                plan.reason,
                kind=plan.kind,
                evidence_body=ev_body,
                evidence_sender_role=ev_sender_role,
            ):
                conn.execute(
                    "UPDATE company_todos SET status = 'dismissed', updated_at = ? WHERE account_id = ? AND company_id = ? AND source = 'ai' AND status = 'open'",
                    (now, account_id, company_id),
                )
                if next_stage == "新建联" and ("参考链接" in next_memory or "sku" in next_memory.lower()):
                    next_memory = ""
                next_followup_mode = "dormant"
                next_review_at = None
            else:
                upsert_single_ai_todo(
                    conn,
                    account_id,
                    company_id,
                    title=plan.title.strip(),
                    kind=(
                        "icebreak"
                        if next_stage == "新建联" and (plan.kind if plan.kind in VALID_TODO_KINDS and plan.kind != "manual" else "follow_quote") in ("follow_quote", "verify_intent", "chase_provider")
                        else (plan.kind if plan.kind in VALID_TODO_KINDS and plan.kind != "manual" else "follow_quote")
                    ),
                    reason=plan.reason.strip(),
                    due_date=plan_due,
                    contact_id=co.get("primary_contact_id"),
                    evidence_msg_id=ev_mid,
                    inbound_merchant_msg=inbound_merchant_msg,
                )
                next_followup_mode = "active"
                next_review_at = None
        elif plan_mode == "wait_and_review":
            next_followup_mode = "active"
            next_review_at = max(plan_review or tomorrow_iso, tomorrow_iso)
            # Close non-snoozed open AI todos if Agent explicitly moved company to wait_and_review
            conn.execute(
                """
                UPDATE company_todos
                SET status = 'done', completion_note = '已跟进，转入等待客户反馈复盘', completed_at = ?, updated_at = ?
                WHERE account_id = ? AND company_id = ? AND status = 'open' AND source = 'ai'
                  AND NOT (COALESCE(due_snoozed_by_user, 0) = 1 AND COALESCE(due_date, '') > ?)
                """,
                (now, now, account_id, company_id, today_iso),
            )
        elif plan_mode == "price_card_pool":
            next_followup_mode = "price_card_pool"
            next_review_at = None
            conn.execute(
                """
                UPDATE company_todos
                SET status = 'done', completion_note = '归入待价卡更新推进池', completed_at = ?, updated_at = ?
                WHERE account_id = ? AND company_id = ? AND status = 'open' AND source = 'ai'
                  AND kind NOT IN ('campaign')
                  AND NOT (COALESCE(due_snoozed_by_user, 0) = 1 AND COALESCE(due_date, '') > ?)
                """,
                (now, now, account_id, company_id, today_iso),
            )
        elif plan_mode == "dormant":
            next_followup_mode = "dormant"
            next_review_at = None
            conn.execute(
                """
                UPDATE company_todos
                SET status = 'done', completion_note = '当前批次已闭环结案', completed_at = ?, updated_at = ?
                WHERE account_id = ? AND company_id = ? AND status = 'open' AND source = 'ai'
                  AND NOT (COALESCE(due_snoozed_by_user, 0) = 1 AND COALESCE(due_date, '') > ?)
                """,
                (now, now, account_id, company_id, today_iso),
            )
        elif inbound_merchant_msg and next_followup_mode in ("price_card_pool", "dormant") and next_stage != "暂缓":
            next_followup_mode = "active"

        # 5. Blocker fields (respecting `cargo_locks_json["blocker"]`)
        next_blocker_type = str(co.get("blocker_type") or "")
        next_blocker_note = str(co.get("blocker_note") or "")
        if not cargo_locks.get("blocker"):
            if commit_out.blocker_type is not None:
                bt = commit_out.blocker_type.strip()
                if bt in VALID_BLOCKER_TYPES:
                    next_blocker_type = bt
            if commit_out.blocker_note is not None:
                next_blocker_note = clean_cargo_value(commit_out.blocker_note, 160)
            active_demand_todo = bool(
                plan_mode == "todo"
                and plan is not None
                and plan.title.strip()
                and plan.kind in ("reply_inquiry", "chase_provider", "follow_quote", "verify_intent")
            )
            if next_blocker_type == "polite_hold" and (active_demand_todo or valid_shipments_upserted > 0):
                next_blocker_type = ""
                next_blocker_note = ""
            truly_new_delta_eu_fh = set(snap["new_delta_eu_fh"]) - existing_orders
            if (new_order_recorded or truly_new_delta_eu_fh) and plan_mode != "todo" and commit_out.blocker_type is None:
                next_blocker_type = ""
                next_blocker_note = ""

        schema42_sql = ""
        schema42_vals: list[Any] = []
        if "followup_mode" in co_keys:
            schema42_sql = (
                ", blocker_type = ?, blocker_note = ?, followup_mode = ?, "
                "next_review_at = ?, silence_chase_count = ?, pending_agent_trigger = ''"
            )
            schema42_vals = [
                next_blocker_type,
                next_blocker_note,
                next_followup_mode,
                next_review_at,
                next_silence,
            ]

        leg_seq_sql = ", last_analyzed_ingest_seq = ?, dirty_since = NULL" if has_seq_cols else ""
        leg_seq_vals = [max_seq_adv if not snap.get("delta_truncated") else int(co.get("last_analyzed_ingest_seq") or 0)] if has_seq_cols else []
        hi_clause_c = ""
        hi_args_c: list[Any] = []
        if snap.get("is_full_history_init") and "history_initialized" in co_keys:
            prev_hmin_c = str(co.get("history_min_msg_ts") or "").strip()
            new_hmin_c = str(snap.get("history_min_msg_ts") or "").strip()
            eff_hmin_c = min(x for x in (prev_hmin_c, new_hmin_c) if x) if (prev_hmin_c or new_hmin_c) else ""
            hi_clause_c = ", history_initialized = 1, history_min_msg_ts = ?"
            hi_args_c = [eff_hmin_c]
        _persist_suspected_role_if_unlocked(
            conn,
            account_id,
            company_id,
            raw_role=commit_out.suspected_non_merchant_role,
            raw_reason=commit_out.suspected_role_reason,
            now=now,
        )
        conn.execute(
            f"""
            UPDATE companies SET
                rolling_memory = ?, stage = ?, ai_suggested_name = ?,
                name_evidence_msg_id = ?, last_message_at = COALESCE(?, last_message_at),
                last_analyzed_at = ?, updated_at = ?{cargo_cols_sql}{schema42_sql}{leg_seq_sql}{hi_clause_c}
            WHERE account_id = ? AND company_id = ?
            """,
            (
                next_memory,
                next_stage,
                next_suggested,
                next_ev_msg,
                snap.get("latest_visible_ts") or None,
                consumed_wm,
                now,
                *cargo_vals,
                *schema42_vals,
                *leg_seq_vals,
                *hi_args_c,
                account_id,
                company_id,
            ),
        )
        if "memory_doc_json" in co_keys:
            from .memory_ledger import enrich_company_memory_doc_after_commit

            enrich_company_memory_doc_after_commit(
                conn,
                account_id,
                company_id,
                pickup_locations=commit_out.pickup_locations,
                operation_constraints=commit_out.operation_constraints,
                cargo_traits=commit_out.cargo_traits,
            )

    return {"updated": True, "company_id": company_id}


_AGENT_TOOL_NAMES = (
    "search_company_messages",
    "get_message_context_window",
    "get_company_full_history",
)
_PATCH_PAYLOAD_KEYS = (
    "profile_patch",
    "quote_upserts",
    "upsert_threads",
    "close_threads",
    "ui_digest",
)
_COMMIT_PAYLOAD_KEYS = (
    "updated_rolling_memory",
    "followup_plan",
    "upsert_todos",
    "shipments",
    "resolve_todo_ids",
    "target_markets",
    "preferred_channels",
    "cargo_category",
    "typical_volume",
    "latest_quote_summary",
    "blocker_type",
    "blocker_note",
    "detected_company_name",
    "recommended_stage",
)


def _normalize_agent_step_object(
    obj: dict[str, Any],
) -> tuple[str, dict[str, Any], dict[str, Any], bool]:
    """Normalize provider JSON quirks (`{"tool": ...}`, `{"commit": {...}}`, field aliases)
    WITHOUT ever defaulting a missing `"action"` to an empty `"commit"`!
    """
    cur = dict(obj)
    for wrap_key in ("commit", "data", "result", "output", "response", "payload"):
        inner = cur.get(wrap_key)
        if isinstance(inner, dict) and not any(k in cur for k in ("updated_rolling_memory", "followup_plan", "upsert_todos", "tool")):
            merged = dict(inner)
            if "action" in cur and "action" not in merged:
                merged["action"] = cur["action"]
            cur = merged
            break

    # Normalize common field aliases emitted by DeepSeek / OpenAI-compatible models
    if "updated_rolling_memory" not in cur:
        for mem_alias in ("rolling_memory", "summary", "memory"):
            if isinstance(cur.get(mem_alias), str):
                cur["updated_rolling_memory"] = cur[mem_alias]
                break
    if "recommended_stage" not in cur and isinstance(cur.get("stage"), str):
        cur["recommended_stage"] = cur["stage"]
    if "detected_company_name" not in cur:
        for name_alias in ("suggested_company_name", "company_name_suggestion"):
            if isinstance(cur.get(name_alias), str):
                cur["detected_company_name"] = cur[name_alias]
                break
    if "upsert_todos" not in cur and isinstance(cur.get("todos"), list):
        cur["upsert_todos"] = cur["todos"]

    raw_action = str(
        cur.get("action")
        or cur.get("tool")
        or cur.get("tool_name")
        or cur.get("name")
        or ""
    ).strip()

    raw_args = (
        cur.get("args")
        or cur.get("arguments")
        or cur.get("parameters")
        or cur.get("params")
    )
    if isinstance(raw_args, str):
        parsed_args = extract_json(raw_args)
        tool_args = parsed_args if isinstance(parsed_args, dict) else {}
    elif isinstance(raw_args, dict):
        tool_args = dict(raw_args)
    else:
        tool_args = {
            k: cur[k]
            for k in ("keyword", "before_time", "limit", "message_id", "window")
            if k in cur
        }

    has_commit_payload = any(k in cur for k in _COMMIT_PAYLOAD_KEYS)
    return raw_action, tool_args, cur, has_commit_payload


async def _drive_chunked_full_history_fold(
    snap: dict[str, Any],
    *,
    llm_caller: LlmCaller,
) -> tuple[Any, int, set[str]]:
    """Chronological rolling fold for ultra-long histories (> 260 denoised msgs), preventing token explosion."""
    from .memory_ledger import MemoryPatchPayload

    all_msgs: list[dict[str, Any]] = list(snap["delta_lines"])
    chunks = [
        all_msgs[i : i + FULL_HISTORY_CHUNK_SIZE]
        for i in range(0, len(all_msgs), FULL_HISTORY_CHUNK_SIZE)
    ]
    seen_ids: set[str] = set(snap.get("all_denoised_msg_ids") or set()) | {
        m["msg_id"] for m in all_msgs if m.get("msg_id")
    }

    from .memory_ledger import CompanyMemoryDoc, MemoryProfileSection, ProviderPreferenceEntry, QuoteMatrixEntry

    acc_shipments: list[Any] = []
    acc_pickups: list[str] = []
    acc_constraints: list[str] = []
    acc_traits: list[str] = []
    acc_providers: list[dict[str, Any]] = []
    acc_quotes: list[dict[str, Any]] = []
    acc_cargo: dict[str, str] = {k: "" for k in CARGO_PROFILE_KEYS}
    acc_detected_name = ""
    acc_name_ev_id: str | None = None
    acc_suspected_role = ""
    acc_suspected_reason = ""
    last_parsed: Any = None
    steps_used = 0

    working_co: dict[str, Any] = dict(snap["co"])
    working_mem: CompanyMemoryDoc = (
        snap["memory_doc"].model_copy(deep=True)
        if snap.get("memory_doc") is not None
        else CompanyMemoryDoc()
    )

    for idx, chunk in enumerate(chunks, start=1):
        steps_used += 1
        chunk_snap = {
            **snap,
            "co": working_co,
            "memory_doc": working_mem,
            "trigger": snap["trigger"] if idx == 1 else "history_backfill",
            "pre_lines": [],
            "delta_lines": chunk,
        }
        chunk_out, _, chunk_seen = await _drive_agent_loop(
            chunk_snap,
            llm_caller=llm_caller,
            tool_runner=lambda _t, _a: ({}, set()),
            max_steps=1,
            _bypass_chunk_check=True,
        )
        seen_ids.update(chunk_seen)
        if chunk_out is None:
            continue
        last_parsed = chunk_out

        if isinstance(chunk_out, MemoryPatchPayload):
            acc_shipments.extend(chunk_out.shipments or [])
            if chunk_out.detected_company_name and not acc_detected_name:
                acc_detected_name = chunk_out.detected_company_name
                acc_name_ev_id = chunk_out.name_evidence_msg_id
            if chunk_out.suspected_non_merchant_role and not acc_suspected_role:
                acc_suspected_role = chunk_out.suspected_non_merchant_role
                acc_suspected_reason = chunk_out.suspected_role_reason
            if chunk_out.quote_upserts:
                acc_quotes.extend(q.model_dump() for q in chunk_out.quote_upserts)
            if chunk_out.ui_digest:
                working_co["rolling_memory"] = chunk_out.ui_digest
                working_mem.ui_digest = chunk_out.ui_digest
            if chunk_out.profile_patch is not None:
                pp = chunk_out.profile_patch
                acc_pickups.extend(pp.pickup_locations)
                acc_constraints.extend(pp.operation_constraints)
                acc_traits.extend(pp.cargo_traits)
                acc_providers.extend(p.model_dump() for p in pp.preferred_providers)
                for ck in ("target_markets", "preferred_channels", "cargo_category", "typical_volume"):
                    v_new = getattr(pp, ck, "")
                    if v_new:
                        acc_cargo[ck] = _merge_habitual_profile_value(
                            ck, acc_cargo[ck], v_new, has_historical_shipments=True, trigger="history_backfill"
                        )
        elif isinstance(chunk_out, AgentCommitOutput):
            acc_shipments.extend(chunk_out.shipments or [])
            if chunk_out.detected_company_name and not acc_detected_name:
                acc_detected_name = chunk_out.detected_company_name
                acc_name_ev_id = chunk_out.name_evidence_msg_id
            if chunk_out.suspected_non_merchant_role and not acc_suspected_role:
                acc_suspected_role = chunk_out.suspected_non_merchant_role
                acc_suspected_reason = chunk_out.suspected_role_reason
            if chunk_out.updated_rolling_memory:
                working_co["rolling_memory"] = chunk_out.updated_rolling_memory
                working_mem.ui_digest = chunk_out.updated_rolling_memory
            acc_pickups.extend(chunk_out.pickup_locations)
            acc_constraints.extend(chunk_out.operation_constraints)
            acc_traits.extend(chunk_out.cargo_traits)
            for ck in CARGO_PROFILE_KEYS:
                v_new = getattr(chunk_out, ck, "")
                if v_new:
                    if ck == "latest_quote_summary":
                        acc_cargo[ck] = v_new
                    else:
                        acc_cargo[ck] = _merge_habitual_profile_value(
                            ck, acc_cargo[ck], v_new, has_historical_shipments=True, trigger="history_backfill"
                        )

        # Carry accumulated entities forward into working_co & working_mem for subsequent chunks
        if acc_detected_name and not working_co.get("name_confirmed"):
            working_co["company_name"] = acc_detected_name
        working_mem.profile.pickup_locations = list(dict.fromkeys([*working_mem.profile.pickup_locations, *acc_pickups]))
        working_mem.profile.operation_constraints = list(dict.fromkeys([*working_mem.profile.operation_constraints, *acc_constraints]))
        working_mem.profile.cargo_traits = list(dict.fromkeys([*working_mem.profile.cargo_traits, *acc_traits]))
        if acc_providers:
            working_mem.profile.preferred_providers = [ProviderPreferenceEntry.model_validate(x) for x in acc_providers][:8]
        if acc_quotes:
            working_mem.quote_matrix = [QuoteMatrixEntry.model_validate(x) for x in acc_quotes][:16]
        for ck in CARGO_PROFILE_KEYS:
            if acc_cargo[ck]:
                working_co[ck] = acc_cargo[ck]
                if hasattr(working_mem.profile, ck):
                    setattr(working_mem.profile, ck, acc_cargo[ck])

    if last_parsed is None:
        return None, steps_used, seen_ids

    if isinstance(last_parsed, MemoryPatchPayload):
        if last_parsed.profile_patch is None:
            last_parsed.profile_patch = MemoryProfileSection()
        last_parsed.shipments = acc_shipments
        last_parsed.profile_patch.pickup_locations = list(dict.fromkeys(acc_pickups))
        last_parsed.profile_patch.operation_constraints = list(dict.fromkeys(acc_constraints))
        last_parsed.profile_patch.cargo_traits = list(dict.fromkeys(acc_traits))
        if acc_providers:
            last_parsed.profile_patch.preferred_providers = [
                ProviderPreferenceEntry.model_validate(x) for x in acc_providers
            ]
        if acc_quotes:
            last_parsed.quote_upserts = [QuoteMatrixEntry.model_validate(x) for x in acc_quotes]
        for ck in ("target_markets", "preferred_channels", "cargo_category", "typical_volume"):
            if acc_cargo[ck]:
                setattr(last_parsed.profile_patch, ck, acc_cargo[ck])
        if acc_detected_name and not last_parsed.detected_company_name:
            last_parsed.detected_company_name = acc_detected_name
            last_parsed.name_evidence_msg_id = acc_name_ev_id
        if acc_suspected_role and not last_parsed.suspected_non_merchant_role:
            last_parsed.suspected_non_merchant_role = acc_suspected_role
            last_parsed.suspected_role_reason = acc_suspected_reason
        return last_parsed, steps_used, seen_ids

    if isinstance(last_parsed, AgentCommitOutput):
        last_parsed.shipments = [
            s if isinstance(s, AgentShipmentItem) else AgentShipmentItem.model_validate(s)
            for s in acc_shipments
        ]
        last_parsed.pickup_locations = list(dict.fromkeys(acc_pickups))
        last_parsed.operation_constraints = list(dict.fromkeys(acc_constraints))
        last_parsed.cargo_traits = list(dict.fromkeys(acc_traits))
        for ck in CARGO_PROFILE_KEYS:
            if acc_cargo[ck]:
                setattr(last_parsed, ck, acc_cargo[ck])
        if acc_detected_name and not last_parsed.detected_company_name:
            last_parsed.detected_company_name = acc_detected_name
            last_parsed.name_evidence_msg_id = acc_name_ev_id
        if acc_suspected_role and not last_parsed.suspected_non_merchant_role:
            last_parsed.suspected_non_merchant_role = acc_suspected_role
            last_parsed.suspected_role_reason = acc_suspected_reason
        return last_parsed, steps_used, seen_ids

    return last_parsed, steps_used, seen_ids


async def _drive_agent_loop(
    snap: dict[str, Any],
    *,
    llm_caller: LlmCaller,
    tool_runner: Callable[[str, dict[str, Any]], tuple[Any, set[str]]],
    max_steps: int = MAX_AGENT_STEPS,
    _bypass_chunk_check: bool = False,
) -> tuple[AgentCommitOutput | None, int, set[str]]:
    if (
        not _bypass_chunk_check
        and snap.get("is_full_history_init")
        and len(snap.get("delta_lines") or []) > FULL_HISTORY_SINGLE_SHOT_MAX
    ):
        return await _drive_chunked_full_history_fold(snap, llm_caller=llm_caller)
    co = snap["co"]
    co_keys = set(co.keys())
    cargo_locks: dict[str, bool] = json.loads(co.get("cargo_locks_json") or "{}") if "cargo_locks_json" in co_keys else {}
    seen_msg_ids: set[str] = {
        *(m["msg_id"] for m in (snap.get("historical_clue_lines") or [])),
        *(m["msg_id"] for m in snap["pre_lines"]),
        *(m["msg_id"] for m in snap["delta_lines"]),
    }
    observations: list[dict[str, Any]] = []

    for step in range(1, max_steps + 1):
        step_payload: dict[str, Any] = {
            "step": step,
            "max_steps": max_steps,
            "must_commit_now": step >= max_steps,
            "full_history_provided": bool(snap.get("is_full_history_init")),
            "trigger": snap["trigger"],
            "today": beijing_today().isoformat(),
            "company_name": co["company_name"],
            "name_confirmed": bool(co.get("name_confirmed")),
            "current_stage": co["stage"],
            "followup_mode": co.get("followup_mode") or "active",
            "silence_chase_count": int(co.get("silence_chase_count") or 0),
            "rolling_memory": "" if snap["trigger"] == "manual_refresh" else (co.get("rolling_memory") or ""),
            "cargo_profile": {
                ck: (
                    clean_cargo_value(co.get(ck), 80)
                    if (ck in co_keys and (snap["trigger"] != "manual_refresh" or cargo_locks.get(ck)))
                    else ""
                )
                for ck in CARGO_PROFILE_KEYS
            },
            "current_blocker": {
                "blocker_type": co.get("blocker_type") or "",
                "blocker_note": co.get("blocker_note") or "",
                "blocker_locked": bool(cargo_locks.get("blocker")),
            },
            "recent_operator_logs": snap["operator_logs"],
            "bound_shops": snap["shops"],
            "active_shipments": snap["shipments"],
            "region": snap.get("region") or "eu",
            "memory_doc": snap["memory_doc"].model_dump() if snap.get("memory_doc") is not None else {},
            "dedicated_group_titles": snap.get("dedicated_group_titles") or [],
            "participants_directory": snap.get("participants_directory") or {},
            "open_ai_todos": snap["open_ai_todos"],
            "historical_clue_messages": snap.get("historical_clue_lines") or [],
            "pre_context_messages": snap["pre_lines"],
            "delta_messages": snap["delta_lines"],
            "tool_observations": observations,
        }
        sys_prompt = BUSINESS_AGENT_SYSTEM_PROMPT
        if step >= max_steps:
            step_payload["final_step_directive"] = (
                "当前已是最后一步（must_commit_now=true），严禁再调用任何查证工具！必须立即输出 action='commit' 的完整 JSON！"
            )
            sys_prompt = re.sub(
                r"### 一、查证工具.*?(?=### 二、业务判断准则)",
                "### 一、最终提交阶段（当前为最后一步，所有查证工具已关闭，禁止输出工具调用，必须直接输出 action='commit' 的最终 JSON）\n\n",
                BUSINESS_AGENT_SYSTEM_PROMPT,
                flags=re.S,
            )
        raw_out = await llm_caller(sys_prompt, json.dumps(step_payload, ensure_ascii=False))
        obj = raw_out if isinstance(raw_out, dict) else extract_json(str(raw_out))
        if not isinstance(obj, dict):
            return None, step, seen_msg_ids

        raw_action, tool_args, norm_obj, has_commit_payload = _normalize_agent_step_object(obj)
        if raw_action in _AGENT_TOOL_NAMES and step < max_steps:
            res_data, extra_ids = tool_runner(raw_action, tool_args)
            seen_msg_ids.update(extra_ids)
            observations.append({"step": step, "tool": raw_action, "args": tool_args, "result": res_data})
            continue

        if raw_action == "noop":
            return {"action": "noop", "resolve_todo_ids": norm_obj.get("resolve_todo_ids") or []}, step, seen_msg_ids

        has_patch_payload = raw_action == "patch" or any(k in norm_obj for k in _PATCH_PAYLOAD_KEYS)
        if has_patch_payload and raw_action in ("patch", "commit", ""):
            from .memory_ledger import MemoryPatchPayload

            parsed_patch = MemoryPatchPayload.model_validate({**norm_obj, "action": "patch"})
            return parsed_patch, step, seen_msg_ids

        has_any_msg_ctx = bool(snap["delta_lines"] or snap["pre_lines"])
        if (raw_action == "commit" and (has_commit_payload or not has_any_msg_ctx)) or (
            raw_action == "" and has_commit_payload
        ):
            parsed = AgentCommitOutput.model_validate(norm_obj)
            return parsed, step, seen_msg_ids

        observations.append(
            {
                "step": step,
                "error": "invalid_or_empty_output_must_output_commit_json_with_updated_rolling_memory_and_followup_plan",
            }
        )

    return None, max_steps, seen_msg_ids


def _decide_pre_llm_short_circuit(snap: dict[str, Any]) -> str | None:
    if snap.get("status") != "ok":
        return str(snap.get("status") or "no_contacts")
    co = snap["co"]
    trigger = str(snap["trigger"])

    # 1. Silence review circuit breaker (>= 3 consecutive unanswered silence chases -> price_card_pool, 0 tokens)
    if trigger == "silence_review" and int(co.get("silence_chase_count") or 0) >= SILENCE_CHASE_CAP:
        return "silence_cap_parked"

    # 2. Price-card pool 1:1 private outbound campaign/icebreak touch -> 0 LLM tokens, auto-close open campaign/icebreak todo!
    # NEVER short-circuit when docking-group messages (provider quotes, buyer docking, or our group follow-ups) exist!
    if (
        trigger == "new_messages"
        and str(co.get("followup_mode") or "") == "price_card_pool"
        and bool(snap.get("pure_private_outbound_campaign_touch"))
    ):
        return "price_card_outbound_only"

    if trigger == "stranded_heal" and not snap["delta_lines"] and not snap["pre_lines"]:
        return "stranded_no_messages"

    # 3. Empty/noise-only delta on normal message scan -> advance watermark in 0 tokens
    if trigger == "new_messages" and (not snap["delta_lines"] or not snap["has_substantive_delta"]):
        return "empty_delta"

    return None



_GROUP_TITLE_PREFIX_STRIP_RE = re.compile(
    r"^(?:(?:TEMU|Temu|temu|拼多多|鲸芽)[\s\-_×xX·｜|:：]*)*(?:(?:欧区|美区|欧洲|美国|全球|半托|半托管|全托|跨境|头程|干线|物流|官方)[\s\-_×xX·｜|:：]*)+",
)
_GROUP_TITLE_SUFFIX_STRIP_RE = re.compile(
    r"[\s\-_×xX·｜|:：]*(?:(?:TEMU|Temu|temu|欧区|美区|半托|半托管|头程|干线|物流|货运|发货|备货|对接|沟通|服务|业务|项目|专属|专)[\s\-_×xX·｜|:：]*)*(?:群|小组|讨论组)$",
)
_MERCHANT_SELF_INTRO_CO_RE = re.compile(
    r"(?:我们是|我司是|公司(?:名称|全称|名字|抬头)[是为：:\s]*|营业执照(?:名称)?[：:\s]*)"
    r"([\u4e00-\u9fffA-Za-z0-9（）()]{3,28}?(?:有限责任公司|股份有限公司|有限公司|集团|科技|商贸|贸易|实业|电子|家居|电器|服饰|工贸|机械|照明|光电|塑胶|五金|制品|供应链))"
)
_STANDALONE_LTD_CO_RE = re.compile(
    r"([\u4e00-\u9fff]{2,20}(?:有限责任公司|股份有限公司|有限公司))"
)
_CORP_OR_CITY_BRAND_RE = re.compile(
    r"^(?:"
    r".{2,22}(?:公司|科技|商贸|贸易|实业|电子|家居|电器|服饰|工贸|机械|医疗|生物|集团|工厂|制品|照明|光电|塑胶|五金|箱包|玩具|宠物|户外|供应链)"
    r"|"
    r"(?:深圳|广州|东莞|佛山|中山|珠海|惠州|汕头|义乌|金华|宁波|杭州|温州|台州|绍兴|嘉兴|湖州|上海|苏州|无锡|常州|南京|南通|泉州|厦门|福州|莆田|武汉|长沙|成都|重庆|郑州|青岛|济南|天津|北京|合肥|南昌|石家庄|保定)市?[\u4e00-\u9fffA-Za-z0-9]{2,14}"
    r")$"
)
_LOGISTICS_PROVIDER_NAME_RE = re.compile(
    r"(国际物流|跨境物流|货运代理|国际货运|货代|集运|速递|快运|海运群|卡航群|拼箱|报关行)",
    re.I,
)


def _clean_company_name_from_group_title(raw_title: str) -> str:
    t = (raw_title or "").strip()
    if not t or len(t) > 42:
        return ""
    cleaned = _GROUP_TITLE_PREFIX_STRIP_RE.sub("", t).strip(" -_×xX·｜|:：（）()【】[]")
    cleaned = _GROUP_TITLE_SUFFIX_STRIP_RE.sub("", cleaned).strip(" -_×xX·｜|:：（）()【】[]")
    # Also strip trailing platform/logistics tag words after stripping '群'
    cleaned = re.sub(r"(?:半托|头程|物流|对接|沟通|发货)+$", "", cleaned).strip(" -_×xX·｜|:：")
    if len(cleaned) < 3 or len(cleaned) > 26 or "群" in cleaned:
        return ""
    if _LOGISTICS_PROVIDER_NAME_RE.search(cleaned):
        return ""
    if not _CORP_OR_CITY_BRAND_RE.match(cleaned):
        return ""
    return cleaned


def _resolve_next_suggested_company_name(
    co: dict[str, Any],
    snap: dict[str, Any],
    *,
    raw_detected_name: str | None,
    raw_evidence_msg_id: str | None,
    seen_msg_ids: set[str],
) -> tuple[str, str | None]:
    from ..contacts.classifier import classify_by_rules

    prev_suggested = str(co.get("ai_suggested_name") or "").strip()
    prev_ev = co.get("name_evidence_msg_id")
    if co.get("name_confirmed"):
        return prev_suggested, prev_ev

    co_name = str(co.get("company_name") or "").strip()
    grp_lower = snap.get("group_titles_lower") or set()
    part_dir = snap.get("participants_directory") or {}
    forbidden_names = {co_name.lower()}
    for m_item in part_dir.get("company_merchants") or []:
        if m_item.get("name"):
            forbidden_names.add(str(m_item["name"]).strip().lower())
    for op_item in part_dir.get("other_participants") or []:
        if op_item.get("name"):
            forbidden_names.add(str(op_item["name"]).strip().lower())

    def _validate_candidate(raw_cand: str) -> str:
        c = (raw_cand or "").strip()
        if not c:
            return ""
        if "群" in c or c.lower() in grp_lower:
            c = _clean_company_name_from_group_title(c)
        c = c.strip(" -_·｜|:：")
        if len(c) < 3 or c == co_name or c.lower() in forbidden_names or "群" in c:
            return ""
        if _LOGISTICS_PROVIDER_NAME_RE.search(c):
            return ""
        r_dec = classify_by_rules(c)
        if r_dec is not None and r_dec.role in ("provider", "platform"):
            return ""
        if c.lower() in ("temu", "拼多多", "半托头程"):
            return ""
        return c[:60]

    cand_llm = _validate_candidate(raw_detected_name or "")
    if cand_llm:
        ev_id = raw_evidence_msg_id if (raw_evidence_msg_id and raw_evidence_msg_id in seen_msg_ids) else prev_ev
        return cand_llm, ev_id

    # Deterministic fallback 1: Merchant self-introduction in historical clues / pre / delta messages
    all_lines = [
        *(snap.get("historical_clue_lines") or []),
        *(snap.get("pre_lines") or []),
        *(snap.get("delta_lines") or []),
    ]
    for ln in all_lines:
        if ln.get("speaker_role") != "merchant":
            continue
        txt = str(ln.get("text") or "")
        for pat in (_MERCHANT_SELF_INTRO_CO_RE, _STANDALONE_LTD_CO_RE):
            m = pat.search(txt)
            if m:
                det_c = _validate_candidate(m.group(1))
                if det_c:
                    mid = str(ln.get("msg_id") or "") or None
                    return det_c, (mid if mid in seen_msg_ids else prev_ev)

    # Deterministic fallback 2: Dedicated docking group title (e.g. 'Temu半托-深圳钧坤科技头程群', '欧区-武汉大麦佳头程对接群')
    for g_title in snap.get("dedicated_group_titles") or []:
        det_g = _validate_candidate(_clean_company_name_from_group_title(g_title))
        if det_g:
            return det_g, prev_ev

    return prev_suggested, prev_ev


def _merge_habitual_profile_value(
    field: str,
    cur_val: str,
    ai_val: str,
    *,
    has_historical_shipments: bool,
    trigger: str,
) -> str:
    """Merge grounded habitual ('常用') profile values with newly observed batch attributes so
    a single new route/product inquiry or `manual_refresh` never wipes long-term habitual tags.
    """
    cur_c = clean_cargo_value(cur_val, 80)
    ai_c = clean_cargo_value(ai_val, 80)
    if not cur_c:
        return ai_c
    if not ai_c:
        return cur_c if has_historical_shipments or trigger != "manual_refresh" else ""
    if not has_historical_shipments and trigger == "manual_refresh":
        return ai_c
    if field == "typical_volume":
        # Preserve long-term habitual baseline volume (e.g. '500KG+') when established across prior shipments
        return cur_c if has_historical_shipments else (ai_c or cur_c)
    max_items = 2 if field == "cargo_category" else 3
    tokens: list[str] = []
    for src_str in (cur_c, ai_c):
        for seg in re.split(r"\s*[/｜|、,，]\s*", src_str):
            tok = seg.strip()
            if tok and not any(tok in existing or existing in tok for existing in tokens):
                tokens.append(tok)
                if len(tokens) >= max_items:
                    return " / ".join(tokens)[:80]
    return " / ".join(tokens)[:80]


async def run_company_business_agent(
    database_path: Path,
    account_id: str,
    company_id: str,
    *,
    llm_caller: LlmCaller,
    trigger: str = "new_messages",
    max_steps: int = MAX_AGENT_STEPS,
) -> dict[str, Any]:
    """Lock-free short-connection runner: ZERO DB connections held open during `await llm_caller`."""
    with closing(open_existing_db(database_path, readonly=True)) as ro_conn, ro_conn:
        ro_conn.execute("BEGIN")
        snap = _build_company_snapshot(ro_conn, account_id, company_id, trigger=trigger)

    if snap.get("status") == "no_contacts":
        return {"updated": False, "reason": "no_contacts", "steps_used": 0}

    sc = _decide_pre_llm_short_circuit(snap)
    if sc is not None:
        with closing(open_existing_db(database_path)) as wr_conn:
            return _apply_short_circuit_or_commit(wr_conn, account_id, company_id, snap, None, short_circuit=sc)

    def _run_tool_short_ro(tool_name: str, args: dict[str, Any]) -> tuple[Any, set[str]]:
        with closing(open_existing_db(database_path, readonly=True)) as tool_conn, tool_conn:
            tool_conn.execute("BEGIN")
            return _execute_agent_tool(
                tool_conn,
                account_id,
                company_id,
                cids_set=snap["cids_set"],
                aliases=snap["aliases"],
                all_rooms=snap["all_rooms"],
                multi_groups=snap["multi_groups"],
                tool_name=tool_name,
                args=args,
            )

    commit_out, steps_used, seen_ids = await _drive_agent_loop(
        snap, llm_caller=llm_caller, tool_runner=_run_tool_short_ro, max_steps=max_steps
    )
    if commit_out is None:
        with closing(open_existing_db(database_path)) as wr_conn:
            res_nc = _apply_short_circuit_or_commit(
                wr_conn, account_id, company_id, snap, None, short_circuit="agent_no_commit"
            )
        if trigger != "manual_refresh":
            from .rolling_engine import record_company_agent_failure

            record_company_agent_failure(database_path, account_id, company_id)
        res_nc["steps_used"] = steps_used
        return res_nc

    with closing(open_existing_db(database_path)) as wr_conn:
        res = _apply_short_circuit_or_commit(
            wr_conn, account_id, company_id, snap, commit_out, valid_msg_ids=seen_ids
        )
        res["steps_used"] = steps_used
        return res


async def run_company_business_agent_on_conn(
    conn: sqlite3.Connection,
    account_id: str,
    company_id: str,
    *,
    llm_caller: LlmCaller,
    trigger: str = "new_messages",
    max_steps: int = MAX_AGENT_STEPS,
) -> dict[str, Any]:
    """Connection-scoped entry point (commits any open transaction before `await` so write locks are never held)."""
    snap = _build_company_snapshot(conn, account_id, company_id, trigger=trigger)
    if snap.get("status") == "no_contacts":
        return {"updated": False, "reason": "no_contacts", "steps_used": 0}

    sc = _decide_pre_llm_short_circuit(snap)
    if sc is not None:
        return _apply_short_circuit_or_commit(conn, account_id, company_id, snap, None, short_circuit=sc)

    if conn.in_transaction:
        conn.commit()

    def _run_tool_conn(tool_name: str, args: dict[str, Any]) -> tuple[Any, set[str]]:
        out = _execute_agent_tool(
            conn,
            account_id,
            company_id,
            cids_set=snap["cids_set"],
            aliases=snap["aliases"],
            all_rooms=snap["all_rooms"],
            multi_groups=snap["multi_groups"],
            tool_name=tool_name,
            args=args,
        )
        if conn.in_transaction:
            conn.commit()
        return out

    commit_out, steps_used, seen_ids = await _drive_agent_loop(
        snap, llm_caller=llm_caller, tool_runner=_run_tool_conn, max_steps=max_steps
    )
    if commit_out is None:
        res_nc = _apply_short_circuit_or_commit(
            conn, account_id, company_id, snap, None, short_circuit="agent_no_commit"
        )
        res_nc["steps_used"] = steps_used
        return res_nc

    res = _apply_short_circuit_or_commit(
        conn, account_id, company_id, snap, commit_out, valid_msg_ids=seen_ids
    )
    res["steps_used"] = steps_used
    return res
