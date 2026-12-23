"""Pure-stdlib helpers for detecting WeChat raw XML wire payloads (`<msg>`, `<appmsg>`, etc.),
preventing XML from leaking into contact/conversation display names, and extracting clean
human-readable pure-text summaries (quote-replies `<type>57</type>`, files `<type>6/74</type>`,
merged chat records `<type>19/40</type>`, links, cards, and media placeholders).
"""
from __future__ import annotations

import html
from pathlib import PurePosixPath, PureWindowsPath
import re

_LEADING_WIRE_XML_RE = re.compile(
    r"^\s*(?:[\w@.\-]+:\s*)?<(?:\?xml\b|msg\b|appmsg\b|sysmsg\b|voicemsg\b|videomsg\b|emoji\b|location\b|img\b|msgsource\b)",
    re.IGNORECASE,
)
_EMBEDDED_WIRE_XML_RE = re.compile(
    r"(?:<(?:appmsg\b|/appmsg>|refermsg\b|/refermsg>|msgsource>|/msgsource>|appattach>|/appattach>|svrid>\d+</svrid>|emoticonmd5>)|&lt;msgsource&gt;|\bsdkver\s*=\s*[\"'])",
    re.IGNORECASE,
)
_SVRID_RE = re.compile(r"<svrid>\s*(\d+)\s*</svrid>", re.IGNORECASE)
_ATTR_LABEL_RE = re.compile(r'\b(?:poiname|label)\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)


def is_wechat_xml_payload(value: str | None) -> bool:
    """Return True when `value` is a raw or truncated WeChat XML wire payload rather than human text/name."""
    if not isinstance(value, str):
        return False
    s = value.strip()
    if not s or ("<" not in s and "&lt;" not in s):
        return False
    # Structured JSON envelopes (`{"Quote": {"raw_xml": "..."}}`) are already parsed JSON, not raw XML.
    if s.startswith("{") and s.endswith("}"):
        return False
    if _LEADING_WIRE_XML_RE.match(s):
        return True
    if _EMBEDDED_WIRE_XML_RE.search(s):
        return True
    return False


def sanitize_display_name(value: str | None, identifier: str = "") -> str:
    """Strip and validate a contact/group display name, returning `''` if empty, equal to ID, or WeChat XML."""
    if not isinstance(value, str):
        return ""
    s = value.strip()
    if not s or (identifier and s == identifier):
        return ""
    if "\ufffd" in s or is_wechat_xml_payload(s) or (s.startswith("{") and '"raw_xml"' in s):
        return ""
    return s


def _safe_basename(raw: str) -> str:
    s = (raw or "").strip()
    if not s or is_wechat_xml_payload(s):
        return ""
    if "\\" in s:
        return PureWindowsPath(s).name.strip()
    return PurePosixPath(s).name.strip()


def _extract_xml_tag_text(xml_fragment: str, tag: str) -> str:
    """Extract first `<tag>...</tag>` (including `<![CDATA[...]]>` or truncated tail) and unescape HTML."""
    m_cdata = re.search(
        rf"<{tag}(?:\s[^>]*)?>\s*<!\[CDATA\[(.*?)\]\]>\s*(?:</{tag}>|$)",
        xml_fragment,
        re.IGNORECASE | re.DOTALL,
    )
    if m_cdata:
        return html.unescape(m_cdata.group(1)).strip()
    m_plain = re.search(
        rf"<{tag}(?:\s[^>]*)?>(.*?)(?:</{tag}>|$)",
        xml_fragment,
        re.IGNORECASE | re.DOTALL,
    )
    if not m_plain:
        return ""
    inner = m_plain.group(1)
    inner = re.sub(r"<[^>]*>?$", "", inner)
    return html.unescape(inner).strip()


def parse_wechat_xml_message(
    raw_text: str | None,
    *,
    fallback_kind: str = "text",
) -> tuple[str, str, str, str | None]:
    """Parse a raw or truncated WeChat XML message string into `(kind, clean_body, file_name, reply_to_svrid)`.

    Never throws on malformed/truncated XML and never returns raw `<msg>` / `<appmsg>` markup.
    """
    fk = (fallback_kind or "text").strip().lower() or "text"
    s = (raw_text or "").strip()
    if not s or not is_wechat_xml_payload(s):
        return fk, s, "", None

    stripped = re.sub(r"^\s*[\w@.\-]+:\s*(?=<)", "", s, count=1)

    if re.match(r"^\s*<img\b", stripped, re.IGNORECASE):
        return "image", "[图片]", "", None
    if re.match(r"^\s*<voicemsg\b", stripped, re.IGNORECASE):
        return "voice", "[语音]", "", None
    if re.match(r"^\s*<videomsg\b", stripped, re.IGNORECASE):
        return "video", "[视频]", "", None
    if re.match(r"^\s*<emoji\b", stripped, re.IGNORECASE):
        return "emoji", "[表情]", "", None
    if re.match(r"^\s*<location\b", stripped, re.IGNORECASE):
        loc_m = _ATTR_LABEL_RE.search(stripped)
        loc_label = html.unescape(loc_m.group(1)).strip() if loc_m else ""
        if loc_label and not is_wechat_xml_payload(loc_label):
            return "text", f"[位置: {loc_label}]", "", None
        return "text", "[位置]", "", None
    if re.match(r"^\s*<sysmsg\b", stripped, re.IGNORECASE):
        plain = _extract_xml_tag_text(stripped, "plain") or _extract_xml_tag_text(stripped, "content")
        if plain and not is_wechat_xml_payload(plain) and "<" not in plain:
            return "system", plain, "", None
        return "system", "[系统通知]", "", None

    # Partition BEFORE `<refermsg` so `<refermsg><type>1</type>` never shadows `<appmsg><type>57</type>`!
    refer_idx = stripped.lower().find("<refermsg")
    if refer_idx >= 0:
        outer_xml = stripped[:refer_idx]
        refer_xml = stripped[refer_idx:]
    else:
        outer_xml = stripped
        refer_xml = ""

    refer_svrid: str | None = None
    if refer_xml:
        sm = _SVRID_RE.search(refer_xml)
        if sm and sm.group(1) != "0":
            refer_svrid = sm.group(1)

    raw_type_str = _extract_xml_tag_text(outer_xml, "type")
    try:
        app_type = int(raw_type_str) if raw_type_str else 0
    except ValueError:
        app_type = 0

    title = _extract_xml_tag_text(outer_xml, "title")
    if is_wechat_xml_payload(title):
        title = ""

    # 1) Quote-reply (`<type>57</type>` or presence of `<refermsg>`)
    if app_type == 57 or fk == "quote" or bool(refer_xml):
        return "text", (title or "[引用消息]"), "", refer_svrid

    # 2) File attachment (`<type>6</type>` standard file or `<type>74</type>` uploading/cloud file)
    if app_type in (6, 74) or fk == "file":
        fname = _safe_basename(title) or "未命名文件"
        return "file", f"[文件: {fname}]", fname, None

    # 3) Merged forwarded chat history (`<type>19</type>` / `<type>40</type>`)
    if app_type in (19, 40) or fk == "merged_messages":
        return "merged_messages", (f"[聊天记录: {title}]" if title else "[转发聊天记录]"), "", None

    # 4) MiniProgram (`<type>33</type>` / `<type>36</type>`)
    if app_type in (33, 36):
        return "text", (f"[小程序: {title}]" if title else "[小程序]"), "", None

    # 5) Web link / article (`<type>5</type>`)
    if app_type == 5:
        return "text", (f"[链接: {title}]" if title else "[链接]"), "", None

    # 6) WeChat Transfer / Red Packet
    if app_type == 2000:
        return "text", (f"[转账: {title}]" if title else "[转账]"), "", None
    if app_type in (2001, 2002):
        return "text", "[红包]", "", None

    # 7) Plain text appmsg (`<type>1</type>` / `<type>53</type>`)
    if app_type in (1, 53) and title:
        return "text", title, "", refer_svrid

    # 8) Generic app card fallback
    if title:
        return "text", f"[卡片: {title}]", "", refer_svrid
    return ("app" if fk == "app" else "text"), "[应用消息]", "", refer_svrid
