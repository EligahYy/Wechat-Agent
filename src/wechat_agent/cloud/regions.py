"""EU (`eu`) vs US (`us`) regional order extraction, channel dictionaries, and cross-region intent detection."""
from __future__ import annotations

import re
from typing import Literal

RegionCode = Literal["eu", "us"]

CLOUD_SHARED_ACCOUNT_ID = "cloud_shared"
VALID_REGIONS: tuple[RegionCode, ...] = ("eu", "us")

EU_CHANNELS: tuple[str, ...] = ("海运", "班列", "卡航", "空派")
US_CHANNELS: tuple[str, ...] = ("美森", "以星", "普船", "海卡", "空派")
ALL_REGIONAL_CHANNELS: set[str] = {"", *EU_CHANNELS, *US_CHANNELS}

# EU semi-managed head-haul order prefix: EU-FH...
_EU_FH_ORDER_RE = re.compile(r"(?<![A-Z0-9-])(EU-FH[A-Z0-9-]{4,})\b", re.IGNORECASE)

# US semi-managed head-haul order prefix: FH...
# CRITICAL: Negative lookbehind `(?<![A-Z0-9-])` strictly prevents `EU-FH2612...` from matching as `FH2612...`!
_US_FH_ORDER_RE = re.compile(r"(?<![A-Z0-9-])(FH\d{6,}[A-Z0-9-]*)\b", re.IGNORECASE)

_EU_SIGNAL_RE = re.compile(
    r"(?:欧区|欧洲|英区|欧线|德国|英国|法国|波兰|意大利|西班牙|荷兰|比利时|捷克|"
    r"卡航|中欧班列|中欧卡航|铁派|班列|欧代|递延|"
    r"拉格比|考文垂|多特蒙德|汉堡仓|不莱梅|法兰克福仓)",
    re.IGNORECASE,
)

# Case-sensitive uppercase 1-2 digit EU / UK FBA & overseas warehouse codes (e.g. DTM2, HAJ1, BHX4, CDG7)
_EU_WH_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9-])(?:DTM|HAJ|FRA|BER|LEJ|NUE|STR|MUC|CGN|DUS|WRO|KTW|POZ|SZZ|BHX|LBA|MAN|EMA|LTN|MAD|BCN|CDG|MXP|FCO)\d{1,2}(?![A-Za-z0-9])"
)

# Strictly US-specific geography & US-transpacific carrier signals.
# NOTE: Generic freight terms (`海卡`, `快船`, `正班船`, `加班船`, `以星`) are intentionally EXCLUDED
# because EU head-haul logistics routinely uses them (e.g. 欧线海卡/快船/正班船), which previously caused
# false-positive `us` (`美区 GLO`) cross-region leads on pure EU chats.
_US_SIGNAL_RE = re.compile(
    r"(?:美区|美国|北美|美西|美东|美中(?!不足)|美线|美森|洛杉矶|长滩|纽约|芝加哥|达拉斯|休斯顿|萨凡纳|查尔斯顿|新泽西|亚特兰大|迈阿密|西雅图|奥克兰)",
    re.IGNORECASE,
)

_PLAIN_QUOTE_HEADER_RE = re.compile(r"^\s*「[\s\S]*?」\s*\n(?:- ?){4,}\s*\n?")

# Case-sensitive uppercase 1-2 digit US FBA warehouse codes (e.g. ONT8, LAX9, FTW1, ORD2, ABE8).
# Case-sensitivity + `\d{1,2}` strictly prevents order references like `ord20261208` or `ORD20261208` from matching `ORD`.
_US_WH_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9-])(?:ONT|LAX|LGB|SBD|SMF|OAK|LAS|PHX|GYR|FTW|DFW|HOU|ORD|MDW|IND|CMH|ABE|TEB|EWR|JFK|SAV|CLT|ATL|MIA|TPA)\d{1,2}(?![A-Za-z0-9])"
)


def normalize_region(region: str | None, default: RegionCode = "eu") -> RegionCode:
    val = (region or "").strip().lower()
    if val == "us":
        return "us"
    if val == "eu":
        return "eu"
    return default


def extract_regional_orders(text: str | None, region: RegionCode = "eu") -> list[str]:
    """Extract deduplicated EU (`EU-FH...`) or US (`FH...`, strictly excluding `EU-FH...`) platform orders."""
    raw = text or ""
    if not raw:
        return []
    pattern = _US_FH_ORDER_RE if normalize_region(region) == "us" else _EU_FH_ORDER_RE
    seen: set[str] = set()
    result: list[str] = []
    for match in pattern.finditer(raw):
        token = match.group(1).upper().rstrip("-")
        if len(token) < 7:
            continue
        if token not in seen:
            seen.add(token)
            result.append(token)
    return result


def strip_quoted_context_for_region_detect(text: str | None) -> str:
    """Strip quoted `<refermsg>` XML payloads and WeChat plain-text quote headers so only the speaker's own text is inspected."""
    raw = (text or "").strip()
    if not raw:
        return ""
    from ..wechat_xml import is_wechat_xml_payload, parse_wechat_xml_message

    if is_wechat_xml_payload(raw):
        parsed = parse_wechat_xml_message(raw)
        raw = (parsed[1] if parsed else "").strip()
    raw = _PLAIN_QUOTE_HEADER_RE.sub("", raw).strip()
    return raw


def detect_cross_region_signals(text: str | None) -> set[RegionCode]:
    """Detect whether a conversation message contains explicit EU and/or US head-haul logistics signals.

    Bare `FH...` numbers without explicit US geographic/carrier terms are NOT treated as US cross-region
    signals because EU merchants often abbreviate `EU-FH...` as `FH...` in chat.
    """
    raw = text or ""
    if not raw.strip():
        return set()
    found: set[RegionCode] = set()
    if extract_regional_orders(raw, "eu") or _EU_SIGNAL_RE.search(raw) or _EU_WH_CODE_RE.search(raw):
        found.add("eu")
    if _US_SIGNAL_RE.search(raw) or _US_WH_CODE_RE.search(raw):
        found.add("us")
    return found


def normalize_regional_channel(raw: str | None, region: RegionCode = "eu") -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    reg = normalize_region(region)
    if reg == "us":
        if s in US_CHANNELS:
            return s
        low = s.lower()
        if "美森" in s or "matson" in low:
            return "美森"
        if "以星" in s or "zim" in low:
            return "以星"
        if "海卡" in s or "卡派" in s:
            return "海卡"
        if "空" in s or "air" in low:
            return "空派"
        if "普船" in s or "海运" in s or "海派" in s or "整柜" in s or "sea" in low:
            return "普船"
        return ""
    if s in EU_CHANNELS:
        return s
    low = s.lower()
    if "卡航" in s or "汽运" in s or "卡派" in s or "truck" in low:
        return "卡航"
    if "班列" in s or "铁" in s or "rail" in low:
        return "班列"
    if "空" in s or "air" in low:
        return "空派"
    if "海" in s or "船" in s or "柜" in s or "sea" in low:
        return "海运"
    return ""


def get_region_prompt_meta(region: RegionCode) -> dict[str, str]:
    reg = normalize_region(region)
    if reg == "us":
        return {
            "region": "us",
            "region_label": "美区",
            "dest_desc": "美国/北美海外仓（美西/美中/美东，如 ONT8/LAX9/FTW1/ABE8 等）",
            "channels_desc": "美森 / 以星 / 普船 / 海卡 / 空派",
            "channels_enum": '"美森" / "以星" / "普船" / "海卡" / "空派" / ""',
            "order_prefix": "FH",
            "order_example": "FH261219000088",
        }
    return {
        "region": "eu",
        "region_label": "欧区",
        "dest_desc": "欧洲海外仓（英国/德国/法国/波兰/意西等，如 DTM2/BHX4/CDG 等）",
        "channels_desc": "海运 / 班列 / 卡航 / 空派",
        "channels_enum": '"海运" / "班列" / "卡航" / "空派" / ""',
        "order_prefix": "EU-FH",
        "order_example": "EU-FH261218000023",
    }
