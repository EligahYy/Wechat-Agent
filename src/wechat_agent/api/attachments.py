"""Attachment ID access never accepts a user-provided disk path; proxies live wx-cli media safely."""
import asyncio
from contextlib import closing
import inspect
import json
from pathlib import Path
import re
import sqlite3
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask

from .archive_access import authorize_archive
from .messages import extract_message_media_filename
from ..attachments.access import open_attachment
from ..operations.service import OperationError
from ..source.adapter import SourceError, WXCLIAdapter
from ..source.contracts import AttachmentFetch
from ..source.probe import SourceConfig
from ..source.wx_cli import parse_wx_cli_media_attachment_id
from ..storage.db import open_existing_db
from ..v2.privacy_purge import load_purged_contact_ids

router = APIRouter()

_MIME_RE = re.compile(r"[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+")
_EXT_BY_MIME = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "video/mp4": ".mp4",
}


def _safe_mime(mime: str | None) -> str:
    if isinstance(mime, str) and _MIME_RE.fullmatch(mime.strip()):
        return mime.strip()
    return "application/octet-stream"


def _safe_filename(filename: str, mime: str, kind: str) -> str:
    cleaned = "".join(ch for ch in (filename or "") if ch.isprintable() and ch not in {"/", "\\"})[:120].strip()
    if not cleaned:
        cleaned = "attachment"
    if kind in {"image", "voice", "video"} and mime in _EXT_BY_MIME:
        target_ext = _EXT_BY_MIME[mime]
        stem, dot, _ = cleaned.rpartition(".")
        if dot and stem.startswith("wechat-"):
            cleaned = f"{stem}{target_ext}"
        elif not dot:
            cleaned = f"{cleaned}{target_ext}"
    return cleaned


_LIVE_MEDIA_SEMAPHORE = asyncio.Semaphore(4)


async def _fetch_live_wx_cli_media(
    request: Request,
    account_id: str,
    attachment_id: str,
    media_format: Literal["ogg", "mp3"] | None,
) -> AttachmentFetch | None:
    if getattr(request.app.state.settings, "is_cloud_mode", False):
        return AttachmentFetch(
            attachment_id=attachment_id,
            state="unavailable",
            content=None,
            mime=None,
            reason="cloud_text_only_phase1",
        )
    services = request.app.state.services
    if services.source is not None and getattr(services.source, "account_id", None) == account_id:
        fetch_fn = getattr(services.source, "fetch_attachment", None)
        if callable(fetch_fn):
            sig = inspect.signature(fetch_fn)
            if "media_format" in sig.parameters:
                fetched = await fetch_fn(attachment_id, media_format=media_format)
            else:
                fetched = await fetch_fn(attachment_id)
            if fetched.reason != "media_fetch_not_implemented_in_m1":
                return fetched

    cfg_path = getattr(request.app.state.settings, "source_config", None)
    try:
        values = json.loads(Path(cfg_path).read_text(encoding="utf-8")) if (cfg_path and Path(cfg_path).is_file()) else {}
        config = SourceConfig.model_validate(values)
    except Exception:
        return AttachmentFetch(
            attachment_id=attachment_id,
            state="unavailable",
            content=None,
            mime=None,
            reason="source_config_invalid",
        )
    if config.expected_account_id and config.expected_account_id != account_id:
        return AttachmentFetch(
            attachment_id=attachment_id,
            state="unavailable",
            content=None,
            mime=None,
            reason="source_account_mismatch",
        )
    # Ensure health probe has at least 2.0s budget even if config set sub-second timeout
    safe_health_timeout = min(max(float(config.timeout_seconds), 2.0), 30.0)
    config = config.model_copy(update={"expected_account_id": account_id, "timeout_seconds": safe_health_timeout})
    try:
        async with _LIVE_MEDIA_SEMAPHORE:
            async with WXCLIAdapter(config) as adapter:
                return await adapter.fetch_attachment(attachment_id, media_format=media_format)
    except SourceError as exc:
        return AttachmentFetch(
            attachment_id=attachment_id,
            state="unavailable",
            content=None,
            mime=None,
            reason=str(exc) or "source_unavailable",
        )


@router.get("/api/attachments/{attachment_id}")
async def attachment(
    request: Request,
    attachment_id: str,
    account_id: str = Query(min_length=1, max_length=512),
    inline: bool = Query(default=False),
    format: Literal["ogg", "mp3"] | None = Query(default=None),
):
    parsed_media = parse_wx_cli_media_attachment_id(attachment_id)
    canonical_media_id = (
        f"media:wx-cli:{quote(parsed_media[0], safe='')}:{parsed_media[1]}"
        if parsed_media is not None
        else attachment_id
    )
    try:
        with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn, conn:
            conn.execute("BEGIN")
            authorize_archive(conn, request, account_id)
            purged_ids = load_purged_contact_ids(conn, account_id)
            if parsed_media is not None and parsed_media[0] in purged_ids:
                raise OperationError("attachment_not_found", 404)
            row = conn.execute(
                """
                SELECT a.*, m.conversation_id, m.sender_id, m.kind AS msg_kind,
                       m.body AS msg_body, m.raw_json AS msg_raw_json
                FROM attachments a
                LEFT JOIN messages m ON m.account_id = a.account_id AND m.message_id = a.message_id
                WHERE a.account_id = ? AND a.attachment_id IN (?, ?)
                """,
                (account_id, attachment_id, canonical_media_id),
            ).fetchone()
            if row is None:
                raise OperationError("attachment_not_found", 404)
            if (row["sender_id"] and row["sender_id"] in purged_ids) or (
                row["conversation_id"] and row["conversation_id"] in purged_ids
            ):
                raise OperationError("attachment_not_found", 404)
            state = row["state"]
            path = row["local_path"]
            stored_mime = row["mime"]
            msg_id = str(row["message_id"] or "")
            msg_conv = str(row["conversation_id"] or "")
            msg_kind = str(row["msg_kind"] or "")
            msg_body = row["msg_body"]
            msg_raw_json = row["msg_raw_json"]
    except sqlite3.Error:
        raise OperationError("database_unavailable", 503) from None

    disp_prefix = "inline" if inline else "attachment"

    # 1. Local cached file under data_dir/attachments
    if state in ("original", "thumbnail") and path:
        try:
            handle, size, filename = open_attachment(request.app.state.settings.data_dir, path)
        except FileNotFoundError:
            raise OperationError("attachment_not_available", 409, {"state": "missing"}) from None

        def content():
            try:
                while chunk := handle.read(65536):
                    yield chunk
            finally:
                handle.close()

        mime = _safe_mime(stored_mime)
        filename = "".join(char for char in filename if char.isprintable())[:120] or "attachment"
        return StreamingResponse(
            content(),
            media_type=mime,
            background=BackgroundTask(handle.close),
            headers={
                "Content-Length": str(size),
                "Content-Disposition": f"{disp_prefix}; filename*=UTF-8''" + quote(filename, safe=""),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    # 2. Live loopback wx-cli media proxy (strictly scoped to archived wx-cli message_id)
    if (
        parsed_media is not None
        and msg_id
        and not msg_id.startswith("import:")
        and canonical_media_id == f"media:{msg_id}"
        and (not msg_conv or msg_conv == parsed_media[0])
    ):
        voice_fmt = format if msg_kind == "voice" else None
        fetched = await _fetch_live_wx_cli_media(request, account_id, canonical_media_id, voice_fmt)
        if fetched is None:
            raise OperationError("attachment_not_available", 409, {"state": state, "reason": "source_unavailable"})
        if fetched.state == "missing":
            raise OperationError(
                "attachment_not_found",
                404,
                {"state": state, "reason": fetched.reason or "media_not_cached_in_wechat"},
            )
        if fetched.state not in ("original", "thumbnail") or fetched.content is None:
            raise OperationError(
                "attachment_not_available",
                409,
                {"state": state, "reason": fetched.reason or "media_unavailable"},
            )
        mime = _safe_mime(fetched.mime)
        raw_name = extract_message_media_filename(msg_kind, msg_body, msg_raw_json)
        filename = _safe_filename(raw_name, mime, msg_kind)
        return Response(
            content=fetched.content,
            media_type=mime,
            headers={
                "Content-Length": str(len(fetched.content)),
                "Content-Disposition": f"{disp_prefix}; filename*=UTF-8''" + quote(filename, safe=""),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    # 3. Imported or non-wx-cli unfetched reference
    raise OperationError("attachment_not_available", 409, {"state": state})
