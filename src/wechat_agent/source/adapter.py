"""Pinned, read-only wx-cli adapter. No shell commands or external proxies."""

import asyncio
import hashlib
import json
import os
import time
from typing import Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

from .contracts import (AttachmentFetch, CapabilityReport, ContactKey, ContactRecord,
                        ConversationRecord, NameEvidence, SourceIssue, SourcePage)
from .probe import ProbeError, SourceConfig, _get
from .wx_cli import (
    Envelope,
    Health,
    MetadataInfo,
    parse_message,
    parse_wx_cli_media_attachment_id,
    sender_issue_code,
    supported_source_version,
    verified_identity_patch,
)
from .identity_wire import WireName
from ..identities import is_person_identifier, usable_name


class SourceError(Exception):
    """A fixed technical code; never contains upstream bodies or credential values."""


class Cursor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    account_id: str
    conversation_id: str
    offset: StrictInt = Field(ge=0)
    limit: StrictInt = Field(ge=1, le=500)
    until: StrictInt = Field(ge=0)
    last_key: tuple[StrictInt, StrictInt, StrictInt] | None = None


class WXCLIAdapter:
    def __init__(self, config: SourceConfig, *, transport=None):
        if not config.expected_account_id or not config.expected_account_id.strip():
            raise SourceError("source_account_not_pinned")
        self._account_id = config.expected_account_id
        token = os.getenv(config.token_env) if config.token_env else None
        if config.token_env and not token:
            raise SourceError("source_token_not_configured")
        self._timeout_seconds = float(config.timeout_seconds)
        self._client = httpx.AsyncClient(base_url=config.base_url, trust_env=False, follow_redirects=False,
                                         timeout=config.timeout_seconds, transport=transport,
                                         headers={"Authorization": f"Bearer {token}"} if token else {})
        self._worker = None
        self._people = None
        self._groups = {}
        self._group_title_states = {}
        self._self_name = None
        self._latest_metadata = None
        self._metadata_epoch = None
        self.metadata_gaps = []

    @property
    def account_id(self):
        return self._account_id

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self._client.aclose()

    async def _read(self, path, params=None):
        try:
            return await _get(self._client, path, params)
        except ProbeError as error:
            raise SourceError(str(error)) from None
        except httpx.TimeoutException:
            raise SourceError("source_timeout") from None
        except httpx.RequestError:
            raise SourceError("source_unreachable") from None

    async def _health(self, *, allow_refresh=False):
        try:
            active = Health.model_validate(await self._read("/api/v1/health"))
        except ValidationError:
            raise SourceError("source_contract_invalid") from None
        if active.current_account.wxid != self.account_id:
            raise SourceError("source_account_mismatch")
        if active.metadata and not allow_refresh and active.metadata.refresh_state == 'stale':
            raise SourceError('source_metadata_changed')
        if active.metadata and not allow_refresh and active.metadata.refresh_state != 'ready':
            raise SourceError('source_metadata_refresh_failed' if active.metadata.refresh_state == 'failed' else 'source_metadata_refreshing')
        if not active.ready and not (allow_refresh and active.metadata and active.metadata.refresh_state != 'ready'):
            raise SourceError("source_not_ready")
        if not supported_source_version(active):
            raise SourceError("source_version_unverified")
        if self._worker is not None and self._worker != active.worker_id:
            raise SourceError("source_changed_during_sync")
        if self._metadata_epoch is not None and active.metadata and active.metadata.generation != self._metadata_epoch:
            raise SourceError('source_metadata_changed')
        self._latest_metadata = active.metadata if verified_identity_patch(active) else None
        if not allow_refresh and self._latest_metadata and self._metadata_epoch is None:
            self._metadata_epoch = self._latest_metadata.generation
        self._worker = active.worker_id
        self._self_name = active.current_account.name or None
        return active

    async def check(self):
        try:
            active = await self._health()
        except SourceError as error:
            return CapabilityReport(component="source", status="failed", gaps=[str(error)])
        return CapabilityReport(component="source", status="passed", facts={
            "scope": "connection", "history_complete": False, "ready": True,
            "cli_version": active.cli_version,
            "sender_provenance_verified": verified_identity_patch(active),
            "metadata": active.metadata.model_dump(mode='json') if verified_identity_patch(active) else None,
            "account_fingerprint": hashlib.sha256(self.account_id.encode()).hexdigest()[:12]})

    async def _page(self, path, params):
        await self._health()
        raw = await self._read(path, params)
        await self._health()
        if '/identity/' in path:
            info = raw.get('metadata')
            if isinstance(info, dict) and info.get('generation') != self._metadata_epoch:
                raise SourceError('source_metadata_changed')
            try:
                metadata = MetadataInfo.model_validate(info)
            except ValidationError:
                raise SourceError('source_contract_invalid') from None
            if metadata.generation != self._metadata_epoch or metadata.refresh_state != 'ready':
                raise SourceError('source_metadata_changed')
        try:
            page = Envelope.model_validate(raw)
        except ValidationError:
            raise SourceError("source_contract_invalid") from None
        if (page.paging.offset != params["offset"] or page.paging.limit != params["limit"]
                or len(page.items) > params["limit"]):
            raise SourceError("source_pagination_mismatch")
        return page

    async def _metadata(self, path, identity):
        await self._health()
        if self._latest_metadata and self._metadata_epoch is None:
            self._metadata_epoch = self._latest_metadata.generation
        rows = []
        seen = set()
        for offset in range(0, 200000, 200):
            params = {"limit": 200, "offset": offset, "show_hidden": "1", "order": "asc"}
            if '/identity/' in path:
                params['generation'] = self._metadata_epoch
            page = await self._page(path, params)
            if page.stats.skipped or page.stats.shard_warnings:
                raise SourceError("source_metadata_partial")
            for row in page.items:
                identifier = row.get(identity)
                if not isinstance(identifier, str) or not identifier.strip():
                    raise SourceError("source_metadata_identity_missing")
                if identifier in seen:
                    raise SourceError("source_metadata_no_progress")
                seen.add(identifier)
                rows.append(row)
            if not page.paging.has_more:
                return rows
            if not page.items:
                raise SourceError("source_metadata_no_progress")
        raise SourceError("source_metadata_page_limit_reached")

    async def contacts(self):
        await self._health()
        self.metadata_gaps = []
        strict = self._latest_metadata is not None
        people, groups = [], {}
        path = '/api/v1/identity/contacts' if strict else '/api/v1/contacts'
        for row in await self._metadata(path, 'user_name'):
            identifier = row['user_name']
            try:
                if strict:
                    remark, nickname = WireName.model_validate(row.get('remark')), WireName.model_validate(row.get('nickname'))
                    values = {'remark': remark.value, 'nickname': nickname.value,
                              'remark_state': remark.state, 'nickname_state': nickname.state}
                else:
                    values = {'remark': row.get('remark') or None, 'nickname': row.get('nick_name') or None,
                              'remark_state': 'known' if row.get('remark') else 'unknown',
                              'nickname_state': 'known' if row.get('nick_name') else 'unknown'}
                if identifier.endswith('@chatroom'):
                    groups[identifier] = values['remark'] or values['nickname']
                    states = (values['remark_state'], values['nickname_state'])
                    self._group_title_states[identifier] = ('known' if groups[identifier] else
                        'unreadable' if 'unreadable' in states else 'empty' if states == ('empty','empty') else 'unknown')
                    if 'unreadable' in states:
                        self.metadata_gaps.append('source_name_read_failed')
                    continue
                people.append(ContactRecord(key=ContactKey(account_id=self.account_id, contact_id=identifier),
                                            is_self=identifier == self.account_id, **values))
            except ValidationError:
                raise SourceError('source_contact_contract_invalid') from None
        if not any(person.is_self for person in people):
            people.append(ContactRecord(key=ContactKey(account_id=self.account_id, contact_id=self.account_id),
                                        remark=None, nickname=self._self_name, is_self=True))
        self._people, self._groups = people, groups
        return people

    async def conversations(self):
        if self._people is None:
            await self.contacts()
        rooms = {}
        for row in await self._metadata('/api/v1/sessions', 'username'):
            identifier = row['username']
            kind = 'group' if identifier.endswith('@chatroom') else 'private'
            evidence = []
            sender, value = row.get('last_msg_sender'), row.get('last_sender_display_name')
            clean_val = usable_name(value, sender) if is_person_identifier(sender) else None
            if is_person_identifier(sender) and clean_val:
                evidence.append(NameEvidence(contact_id=sender, conversation_id=identifier,
                    value=clean_val, state='known' if self._latest_metadata else 'unknown', origin='session_sender'))
            try:
                rooms[identifier] = ConversationRecord(account_id=self.account_id, conversation_id=identifier,
                    kind=kind, title=row.get('display_name') or None, name_evidence=evidence, origin='session',
                    member_ids=[] if kind == 'group' else list({identifier, self.account_id}))
            except ValidationError:
                raise SourceError('source_conversation_contract_invalid') from None
        for identifier, title in self._groups.items():
            existing = rooms.get(identifier)
            rooms[identifier] = ConversationRecord(account_id=self.account_id, conversation_id=identifier,
                kind='group', title=title, title_state=self._group_title_states[identifier],
                origin=existing.origin if existing else 'group_directory',
                name_evidence=existing.name_evidence if existing else [])
        if self._latest_metadata:
            try:
                group_rows = await self._metadata('/api/v1/identity/groups', 'username')
            except SourceError as error:
                if str(error) not in {'source_server_error', 'source_request_failed'}:
                    raise
                self.metadata_gaps.append('source_group_members_unavailable')
                group_rows = []
            for row in group_rows:
                identifier = row['username']
                if not identifier.endswith('@chatroom') or row.get('members_state') not in {'known','empty','unreadable'}:
                    raise SourceError('source_group_contract_invalid')
                members = row.get('members')
                if not isinstance(members, list):
                    raise SourceError('source_group_contract_invalid')
                evidence, identifiers = [], []
                try:
                    for member in members:
                        if not isinstance(member, dict) or not is_person_identifier(member.get('user_name')):
                            raise ValueError()
                        person_id = member['user_name']
                        identifiers.append(person_id)
                        value = member.get('display_name')
                        evidence.append(NameEvidence(contact_id=person_id, conversation_id=identifier,
                            origin='group_member', value=value, state='known' if value else 'empty'))
                    room = rooms.setdefault(identifier, ConversationRecord(account_id=self.account_id,
                        conversation_id=identifier, kind='group', title=self._groups.get(identifier), origin='group_directory'))
                    rooms[identifier] = ConversationRecord.model_validate({**room.model_dump(),
                        'member_ids': identifiers, 'membership_state': 'empty' if row['members_state'] == 'known' and not identifiers else row['members_state'],
                        'name_evidence': [*room.name_evidence, *evidence]})
                except (ValidationError, ValueError, TypeError):
                    raise SourceError('source_group_contract_invalid') from None
        for person in self._people:
            if not person.is_self and is_person_identifier(person.key.contact_id):
                identifier = person.key.contact_id
                rooms.setdefault(identifier, ConversationRecord(account_id=self.account_id, conversation_id=identifier,
                    kind='private', title=person.remark or person.nickname, member_ids=[identifier, self.account_id], origin='metadata_candidate'))
        await self._health()
        return list(rooms.values())

    async def refresh_metadata(self):
        self._metadata_epoch = None
        active = await self._health(allow_refresh=True)
        if not verified_identity_patch(active):
            raise SourceError('source_patch_required')
        generation = active.metadata.generation
        try:
            response = await self._client.post('/api/v1/identity/refresh')
        except httpx.HTTPError:
            raise SourceError('source_metadata_refresh_failed') from None
        if response.status_code != 202:
            raise SourceError('source_metadata_refresh_failed')
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            active = await self._health(allow_refresh=True)
            if active.metadata is None:
                raise SourceError('source_patch_required')
            if active.metadata.refresh_state == 'failed':
                raise SourceError('source_metadata_refresh_failed')
            if active.metadata.generation > generation and active.metadata.refresh_state == 'ready' and active.ready:
                self._people = None
                self._metadata_epoch = active.metadata.generation
                return
            await asyncio.sleep(0.2)
        raise SourceError('source_metadata_refresh_timeout')

    async def messages(self, conversation_id, cursor, limit):
        if self._latest_metadata is None:
            active = await self._health()
            if not verified_identity_patch(active):
                raise SourceError('source_patch_required')
        if type(limit) is not int or not 1 <= limit <= 500:
            raise SourceError("source_page_size_invalid")
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise SourceError("source_conversation_identity_missing")
        if cursor is None:
            position = Cursor(account_id=self.account_id, conversation_id=conversation_id,
                              offset=0, limit=limit, until=int(time.time()))
        else:
            try:
                if len(cursor) > 8192:
                    raise ValueError
                position = Cursor.model_validate_json(cursor)
            except (ValidationError, ValueError, TypeError):
                raise SourceError("source_cursor_invalid") from None
            if position.account_id != self.account_id or position.conversation_id != conversation_id:
                raise SourceError("source_cursor_scope_mismatch")
            if position.limit != limit:
                raise SourceError("source_cursor_page_size_mismatch")
        page = await self._page("/api/v1/messages", {
            "contact": conversation_id, "offset": position.offset, "limit": limit,
            "until": position.until, "order": "asc", "show_hidden": "1"})
        if any(row.get("talker") != conversation_id for row in page.items):
            raise SourceError("source_message_scope_mismatch")
        gaps, issues, records = [], [], []
        if page.stats.skipped:
            gaps.append("source_rows_skipped")
        if page.stats.shard_warnings:
            gaps.append("source_shards_unavailable")
        previous = position.last_key
        for row in page.items:
            try:
                record = parse_message(row, self.account_id)
            except ValidationError as error:
                code = sender_issue_code(error, row)
            except (ValueError, OverflowError, OSError) as error:
                code = "source_message_id_unavailable" if str(error) == "message_id_unavailable" else "message_contract_invalid"
            else:
                key = tuple(row[field] for field in ("sort_seq", "create_time", "server_id"))
                if previous is not None and key <= previous:
                    raise SourceError("source_page_no_progress")
                previous = key
                records.append(record)
                continue
            server_id = row.get("server_id")
            identifier = (f"wx-cli:{quote(conversation_id, safe='')}:{server_id}"
                          if type(server_id) is int and server_id > 0 else None)
            issues.append(SourceIssue(code=code, message_id=identifier, raw=row))
            gaps.append(code)
        if not page.items and page.paging.has_more:
            gaps.append("source_empty_page_with_more")
        from .coverage import QUARANTINABLE_MESSAGE_GAPS
        if set(gaps) - QUARANTINABLE_MESSAGE_GAPS:
            next_cursor = cursor
        elif page.paging.has_more:
            next_cursor = position.model_copy(update={"offset": position.offset + limit, "last_key": previous}).model_dump_json()
        else:
            next_cursor = None
        return SourcePage(account_id=self.account_id, conversation_id=conversation_id,
                          conversation_kind="group" if conversation_id.endswith("@chatroom") else "private",
                          records=records, next_cursor=next_cursor, complete=not gaps and not page.paging.has_more,
                          gaps=sorted(set(gaps)), issues=issues)

    @staticmethod
    def _classify_media_error(status_code: int, raw_body: bytes) -> tuple[Literal["missing", "failed", "unavailable"], str]:
        err_text = ""
        if raw_body:
            try:
                parsed_json = json.loads(raw_body.decode("utf-8", errors="ignore"))
                if isinstance(parsed_json, dict) and isinstance(parsed_json.get("error"), str):
                    err_text = parsed_json["error"].lower()
            except ValueError:
                err_text = ""
        if status_code == 401:
            return "unavailable", "source_authentication_failed"
        if status_code == 404:
            if "metadata missing" in err_text:
                return "missing", "media_metadata_missing"
            if "message not found" in err_text:
                return "missing", "media_message_not_found"
            return "missing", "media_not_cached_in_wechat"
        if status_code == 415:
            if "wxgf" in err_text and ("ffmpeg" in err_text or "hevc" in err_text):
                return "failed", "media_wxgf_ffmpeg_required"
            if "voice" in err_text and "ffmpeg" in err_text:
                return "failed", "media_voice_ffmpeg_required"
            if "wxgf" in err_text:
                return "failed", "media_wxgf_corrupted"
            if "not supported" in err_text:
                return "failed", "media_type_unsupported"
            return "failed", "media_unsupported_format"
        if status_code == 502:
            if "wxgf" in err_text:
                return "failed", "media_wxgf_transcode_failed"
            if "voice" in err_text:
                return "failed", "media_voice_transcode_failed"
            return "failed", "media_transcode_failed"
        if status_code >= 500:
            if "decrypt_dat" in err_text and ("v2" in err_text or "aes" in err_text):
                return "failed", "media_v2_key_unavailable"
            if "decrypt_dat" in err_text:
                return "failed", "media_decrypt_failed"
            return "failed", f"source_media_http_{status_code}"
        return "failed", f"source_media_http_{status_code}"

    async def fetch_attachment(
        self,
        attachment_id: str,
        *,
        media_format: Literal["ogg", "mp3"] | None = None,
    ) -> AttachmentFetch:
        parsed = parse_wx_cli_media_attachment_id(attachment_id)
        if parsed is None:
            return AttachmentFetch(
                attachment_id=attachment_id,
                state="unavailable",
                content=None,
                mime=None,
                reason="invalid_media_attachment_id",
            )
        talker, server_id = parsed
        try:
            await self._health(allow_refresh=True)
        except SourceError as exc:
            return AttachmentFetch(
                attachment_id=attachment_id,
                state="unavailable",
                content=None,
                mime=None,
                reason=str(exc),
            )
        params: dict[str, str] = {"server_id": str(server_id), "talker": talker}
        if media_format in {"ogg", "mp3"}:
            params["format"] = media_format
        media_timeout = httpx.Timeout(
            max(self._timeout_seconds, 20.0),
            connect=min(max(self._timeout_seconds, 0.5), 2.5),
        )
        try:
            response = await self._client.get("/api/v1/media", params=params, timeout=media_timeout)
        except httpx.TimeoutException:
            return AttachmentFetch(
                attachment_id=attachment_id,
                state="failed",
                content=None,
                mime=None,
                reason="source_timeout",
            )
        except httpx.RequestError:
            return AttachmentFetch(
                attachment_id=attachment_id,
                state="unavailable",
                content=None,
                mime=None,
                reason="source_unreachable",
            )
        if response.status_code != 200:
            err_state, err_reason = self._classify_media_error(response.status_code, response.content)
            return AttachmentFetch(
                attachment_id=attachment_id,
                state=err_state,
                content=None,
                mime=None,
                reason=err_reason,
            )
        raw_mime = (response.headers.get("content-type") or "application/octet-stream").split(";", 1)[0].strip()
        quality = (response.headers.get("x-wechat-media-quality") or "").strip().lower()
        state: Literal["original", "thumbnail"] = "thumbnail" if quality == "thumbnail" else "original"
        return AttachmentFetch(
            attachment_id=attachment_id,
            state=state,
            content=response.content,
            mime=raw_mime or "application/octet-stream",
            reason=None,
        )
