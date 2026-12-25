"""Cloud authentication (`/api/cloud/auth/*`) and team administration (`/api/cloud/admin/*`) endpoints."""
from __future__ import annotations

import base64
from collections import deque
from contextlib import closing
import json
import math
import shlex
import threading
import time
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..cloud.auth import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_DAYS,
    CloudUser,
    authenticate_credentials,
    change_user_password,
    create_cloud_user,
    create_user_session,
    delete_cloud_user,
    list_cloud_users,
    require_cloud_admin,
    require_cloud_user,
    revoke_session_token,
    transfer_user_companies,
    update_cloud_user,
)
from ..cloud.regions import VALID_REGIONS, normalize_region
from ..storage.db import open_existing_db
from ..v2.company_links import atomic_transaction
from .cloud_collector import collector_origin, load_collector_ca_pem

router = APIRouter()


class LoginPayload(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class ChangePasswordPayload(BaseModel):
    old_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=6, max_length=256)


class CreateUserPayload(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    display_name: str = Field(default="", max_length=64)
    password: str = Field(min_length=6, max_length=256)
    role: Literal["admin", "rep"] = "rep"
    allowed_regions: list[Literal["eu", "us"]] = Field(default_factory=lambda: ["eu"])


class UpdateUserPayload(BaseModel):
    display_name: str | None = Field(default=None, max_length=64)
    role: Literal["admin", "rep"] | None = None
    allowed_regions: list[Literal["eu", "us"]] | None = None
    active: bool | None = None
    reset_password: str | None = Field(default=None, max_length=256)


class HandoverPayload(BaseModel):
    to_user_id: str = Field(min_length=1, max_length=64)
    region: Literal["eu", "us"] | None = None


class RegionUpdatePayload(BaseModel):
    default_receiver_user_id: str | None = None


class LoginRateLimiter:
    def __init__(self, max_failures: int = 5, window_seconds: float = 60.0) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._failures: dict[tuple[str, str], deque[float]] = {}

    def _key(self, client_ip: str, username: str) -> tuple[str, str]:
        return ((client_ip or "unknown").strip(), username.strip().lower())

    def check_retry_after(self, client_ip: str, username: str) -> int | None:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        key = self._key(client_ip, username)
        with self._lock:
            q = self._failures.get(key)
            if not q:
                return None
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self.max_failures:
                return max(1, int(math.ceil(self.window_seconds - (now - q[0]))))
            return None

    def record_failure(self, client_ip: str, username: str) -> None:
        now = time.monotonic()
        cutoff = now - self.window_seconds
        key = self._key(client_ip, username)
        with self._lock:
            q = self._failures.setdefault(key, deque())
            while q and q[0] <= cutoff:
                q.popleft()
            q.append(now)

    def reset(self, client_ip: str, username: str) -> None:
        key = self._key(client_ip, username)
        with self._lock:
            self._failures.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._failures.clear()


@router.post("/api/cloud/auth/login")
def login(request: Request, payload: LoginPayload):
    client_ip = request.client.host if request.client else "unknown"
    limiter: LoginRateLimiter | None = getattr(request.app.state, "login_rate_limiter", None)
    if limiter is not None:
        retry_after = limiter.check_retry_after(client_ip, payload.username)
        if retry_after is not None:
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry_after)},
                content={
                    "code": "login_rate_limited",
                    "message": "登录尝试过于频繁，请 1 分钟后再试",
                    "details": {"retry_after_seconds": retry_after},
                },
            )
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        user = authenticate_credentials(conn, payload.username, payload.password)
        if user is None:
            if limiter is not None:
                limiter.record_failure(client_ip, payload.username)
            return JSONResponse(
                status_code=401,
                content={"code": "invalid_credentials", "message": "账号或密码错误", "details": {}},
            )
        if limiter is not None:
            limiter.reset(client_ip, payload.username)
        raw_token = create_user_session(conn, user.user_id)

    resp = JSONResponse(status_code=200, content={"user": user.to_public_dict()})
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        samesite="lax",
        secure=bool(getattr(request.app.state.settings, "cookie_secure", False)),
        max_age=SESSION_TTL_DAYS * 86400,
        path="/",
    )
    return resp


@router.post("/api/cloud/auth/logout")
def logout(request: Request, response: Response):
    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    if raw_token:
        with closing(open_existing_db(request.app.state.database_path)) as conn:
            revoke_session_token(conn, raw_token)
    resp = JSONResponse(status_code=200, content={"ok": True})
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return resp


@router.get("/api/cloud/auth/me")
def get_me(user: CloudUser = Depends(require_cloud_user)):
    return {"user": user.to_public_dict()}


@router.post("/api/cloud/auth/password")
def rotate_own_password(
    request: Request,
    payload: ChangePasswordPayload,
    user: CloudUser = Depends(require_cloud_user),
):
    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            change_user_password(
                conn,
                user_id=user.user_id,
                old_password=payload.old_password,
                new_password=payload.new_password,
                keep_raw_session_token=raw_token,
            )
        except PermissionError:
            return JSONResponse(
                status_code=400,
                content={"code": "invalid_old_password", "message": "原密码不正确", "details": {}},
            )
        except ValueError as exc:
            return JSONResponse(
                status_code=400,
                content={"code": str(exc), "message": "新密码长度至少6位", "details": {}},
            )
    return {"ok": True}


@router.get("/api/cloud/admin/users")
def admin_list_users(request: Request, _admin: CloudUser = Depends(require_cloud_admin)):
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn:
        return {"items": list_cloud_users(conn)}


@router.post("/api/cloud/admin/users", status_code=201)
def admin_create_user(
    request: Request,
    payload: CreateUserPayload,
    _admin: CloudUser = Depends(require_cloud_admin),
):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            created = create_cloud_user(
                conn,
                username=payload.username,
                display_name=payload.display_name,
                password=payload.password,
                role=payload.role,
                allowed_regions=list(payload.allowed_regions),
            )
        except ValueError as exc:
            return JSONResponse(
                status_code=409 if str(exc) == "username_already_exists" else 400,
                content={"code": str(exc), "message": "无法创建成员账号，请检查账号名或密码", "details": {}},
            )
    return {"user": created.to_public_dict()}


@router.patch("/api/cloud/admin/users/{user_id}")
def admin_patch_user(
    user_id: str,
    request: Request,
    payload: UpdateUserPayload,
    admin: CloudUser = Depends(require_cloud_admin),
):
    if user_id == admin.user_id and (payload.active is False or payload.role == "rep"):
        return JSONResponse(
            status_code=400,
            content={"code": "cannot_demote_or_disable_self", "message": "不能停用或降级当前登录的管理员自身", "details": {}},
        )
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            updated = update_cloud_user(
                conn,
                user_id,
                display_name=payload.display_name,
                role=payload.role,
                allowed_regions=list(payload.allowed_regions) if payload.allowed_regions is not None else None,
                active=payload.active,
                reset_password=payload.reset_password,
            )
        except KeyError:
            return JSONResponse(status_code=404, content={"code": "user_not_found", "message": "成员不存在", "details": {}})
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"code": str(exc), "message": "输入不合法", "details": {}})
    return {"user": updated.to_public_dict()}


@router.delete("/api/cloud/admin/users/{user_id}")
def admin_delete_user(
    user_id: str,
    request: Request,
    admin: CloudUser = Depends(require_cloud_admin),
):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            delete_cloud_user(conn, user_id, actor_user_id=admin.user_id)
        except KeyError:
            return JSONResponse(status_code=404, content={"code": "user_not_found", "message": "成员不存在", "details": {}})
        except ValueError as exc:
            msg = "不能删除当前登录的管理员账号自身" if str(exc) == "cannot_delete_self" else "至少需保留一名启用中的管理员账号"
            return JSONResponse(status_code=400, content={"code": str(exc), "message": msg, "details": {}})
    return {"ok": True, "deleted_user_id": user_id}


@router.post("/api/cloud/admin/users/{user_id}/handover")
def admin_handover_user_companies(
    user_id: str,
    request: Request,
    payload: HandoverPayload,
    admin: CloudUser = Depends(require_cloud_admin),
):
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            cnt = transfer_user_companies(
                conn,
                from_user_id=user_id,
                to_user_id=payload.to_user_id,
                region=payload.region,
                actor_name=admin.display_name,
            )
        except ValueError as exc:
            return JSONResponse(
                status_code=400,
                content={"code": str(exc), "message": "目标接收人不可用", "details": {}},
            )
    return {"ok": True, "transferred_count": cnt}


@router.get("/api/cloud/admin/regions")
def admin_list_regions(request: Request, _admin: CloudUser = Depends(require_cloud_admin)):
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn:
        rows = conn.execute(
            """
            SELECT r.*, u.display_name AS receiver_display_name
            FROM region_configs r
            LEFT JOIN cloud_users u ON u.user_id = r.default_receiver_user_id
            ORDER BY r.region ASC
            """
        ).fetchall()
    return {
        "items": [
            {
                "region": r["region"],
                "label": r["label"],
                "default_receiver_user_id": r["default_receiver_user_id"],
                "receiver_display_name": r["receiver_display_name"] or "",
                "channels": json.loads(r["channels_json"] or "[]"),
                "order_prefix": r["order_prefix"],
            }
            for r in rows
        ]
    }


@router.patch("/api/cloud/admin/regions/{region}")
def admin_update_region(
    region: str,
    request: Request,
    payload: RegionUpdatePayload,
    _admin: CloudUser = Depends(require_cloud_admin),
):
    if region not in VALID_REGIONS:
        return JSONResponse(status_code=404, content={"code": "invalid_region", "message": "无效大区", "details": {}})
    reg = normalize_region(region)
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        with atomic_transaction(conn):
            rec_id = (payload.default_receiver_user_id or "").strip() or None
            if rec_id:
                u = conn.execute("SELECT 1 FROM cloud_users WHERE user_id = ? AND active = 1", (rec_id,)).fetchone()
                if u is None:
                    return JSONResponse(
                        status_code=400,
                        content={"code": "receiver_not_found", "message": "指定接收人不存在或已停用", "details": {}},
                    )
            conn.execute(
                "UPDATE region_configs SET default_receiver_user_id = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE region = ?",
                (rec_id, reg),
            )
            row = conn.execute("SELECT * FROM region_configs WHERE region = ?", (reg,)).fetchone()
    return {
        "region": row["region"],
        "label": row["label"],
        "default_receiver_user_id": row["default_receiver_user_id"],
        "channels": json.loads(row["channels_json"] or "[]"),
        "order_prefix": row["order_prefix"],
    }


class CollectorUpsertPayload(BaseModel):
    collector_wxid: str = Field(min_length=1, max_length=128)
    display_name: str = Field(default="", max_length=64)
    owner_user_id: str | None = None
    default_region: Literal["eu", "us"] = "eu"
    enabled: bool = True


class CollectorPatchPayload(BaseModel):
    display_name: str | None = Field(default=None, max_length=64)
    owner_user_id: str | None = None
    default_region: Literal["eu", "us"] | None = None
    enabled: bool | None = None


@router.get("/api/cloud/admin/collectors")
def admin_get_collectors(request: Request, _admin: CloudUser = Depends(require_cloud_admin)):
    from ..cloud.ingest import list_collector_accounts

    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn:
        return {"items": list_collector_accounts(conn)}


@router.post("/api/cloud/admin/collectors", status_code=201)
def admin_create_or_update_collector(
    request: Request,
    payload: CollectorUpsertPayload,
    _admin: CloudUser = Depends(require_cloud_admin),
):
    from ..cloud.ingest import register_or_update_collector

    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            col, raw_tok = register_or_update_collector(
                conn,
                collector_wxid=payload.collector_wxid,
                display_name=payload.display_name,
                owner_user_id=payload.owner_user_id,
                default_region=payload.default_region,
                enabled=payload.enabled,
                rotate_token=True,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"code": str(exc), "message": "采集器配置无效", "details": {}})
    base_url = collector_origin(request)
    return {
        "collector": col,
        "raw_token": raw_tok,
        "install_command": f"bash scripts/install-mac-collector.sh --server {shlex.quote(base_url)} --token {raw_tok}",
    }


@router.patch("/api/cloud/admin/collectors/{collector_wxid}")
def admin_patch_collector(
    collector_wxid: str,
    request: Request,
    payload: CollectorPatchPayload,
    _admin: CloudUser = Depends(require_cloud_admin),
):
    from ..cloud.ingest import register_or_update_collector

    with closing(open_existing_db(request.app.state.database_path)) as conn:
        existing = conn.execute("SELECT * FROM collector_accounts WHERE collector_wxid = ?", (collector_wxid,)).fetchone()
        if existing is None:
            return JSONResponse(status_code=404, content={"code": "collector_not_found", "message": "采集器不存在", "details": {}})
        try:
            col, _ = register_or_update_collector(
                conn,
                collector_wxid=collector_wxid,
                display_name=payload.display_name if payload.display_name is not None else existing["display_name"],
                owner_user_id=payload.owner_user_id if payload.owner_user_id is not None else existing["owner_user_id"],
                default_region=payload.default_region if payload.default_region is not None else existing["default_region"],
                enabled=payload.enabled if payload.enabled is not None else bool(existing["enabled"]),
                rotate_token=False,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"code": str(exc), "message": "采集器更新无效", "details": {}})
    return {"collector": col}


@router.post("/api/cloud/admin/collectors/{collector_wxid}/rotate-token")
def admin_rotate_collector_token(
    collector_wxid: str,
    request: Request,
    _admin: CloudUser = Depends(require_cloud_admin),
):
    from ..cloud.ingest import register_or_update_collector

    with closing(open_existing_db(request.app.state.database_path)) as conn:
        existing = conn.execute("SELECT * FROM collector_accounts WHERE collector_wxid = ?", (collector_wxid,)).fetchone()
        if existing is None:
            return JSONResponse(status_code=404, content={"code": "collector_not_found", "message": "采集器不存在", "details": {}})
        col, raw_tok = register_or_update_collector(
            conn,
            collector_wxid=collector_wxid,
            display_name=existing["display_name"],
            owner_user_id=existing["owner_user_id"],
            default_region=existing["default_region"],
            enabled=bool(existing["enabled"]),
            rotate_token=True,
        )
    base_url = collector_origin(request)
    return {
        "collector": col,
        "raw_token": raw_tok,
        "install_command": f"bash scripts/install-mac-collector.sh --server {shlex.quote(base_url)} --token {raw_tok}",
    }


class BlacklistAddPayload(BaseModel):
    target_type: Literal["contact", "group"] = "contact"
    target_id: str = Field(default="", max_length=256)
    match_name: str = Field(default="", max_length=128)
    scope_collector_wxid: str = Field(default="*", max_length=128)
    reason: str = Field(default="", max_length=160)


@router.get("/api/cloud/admin/blacklist")
def admin_get_blacklist(request: Request, _admin: CloudUser = Depends(require_cloud_admin)):
    from ..cloud.blacklist import list_cloud_blacklist

    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn:
        return list_cloud_blacklist(conn)


@router.get("/api/cloud/admin/blacklist/overview")
def admin_get_blacklist_overview(request: Request, admin: CloudUser = Depends(require_cloud_admin)):
    from ..cloud.blacklist import list_admin_blacklist_overview

    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn:
        return list_admin_blacklist_overview(conn, admin.user_id)


@router.post("/api/cloud/admin/blacklist", status_code=201)
def admin_add_blacklist(
    request: Request,
    payload: BlacklistAddPayload,
    admin: CloudUser = Depends(require_cloud_admin),
):
    from ..cloud.blacklist import add_to_cloud_blacklist

    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            res = add_to_cloud_blacklist(
                conn,
                target_type=payload.target_type,
                target_id=payload.target_id,
                match_name=payload.match_name,
                scope_collector_wxid=payload.scope_collector_wxid,
                reason=payload.reason,
                actor=admin.display_name,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"code": str(exc), "message": "黑名单目标不合法", "details": {}})
    return res


@router.delete("/api/cloud/admin/blacklist/{entry_id}")
def admin_remove_blacklist(
    entry_id: str,
    request: Request,
    admin: CloudUser = Depends(require_cloud_admin),
):
    from ..cloud.blacklist import remove_from_cloud_blacklist

    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            res = remove_from_cloud_blacklist(
                conn,
                entry_id,
                actor=admin.display_name,
                actor_user_id=admin.user_id,
            )
        except KeyError:
            return JSONResponse(status_code=404, content={"code": "blacklist_entry_not_found", "message": "黑名单条目不存在", "details": {}})
        except PermissionError:
            return JSONResponse(
                status_code=403,
                content={
                    "code": "forbidden_other_member_blacklist",
                    "message": "成员个人同步黑名单受隐私保护，管理员不可恢复他人条目",
                    "details": {},
                },
            )
    return res



def _installer_command(url: str, ca_pem: str = "") -> str:
    ca_bootstrap = ""
    if ca_pem.strip():
        ca_b64 = shlex.quote(base64.b64encode(ca_pem.encode("utf-8")).decode("ascii"))
        ca_bootstrap = (
            'mkdir -p "$HOME/.wechat-agent-collector" && chmod 700 "$HOME/.wechat-agent-collector"; '
            f'(printf \'%s\' {ca_b64} | base64 -d > "$ca.tmp.$$" 2>/dev/null '
            f'|| printf \'%s\' {ca_b64} | base64 -D > "$ca.tmp.$$") && chmod 600 "$ca.tmp.$$" && mv -f "$ca.tmp.$$" "$ca"; '
        )
    return (
        f'(set -e; ca="$HOME/.wechat-agent-collector/collector-ca.crt"; {ca_bootstrap}'
        'set --; if [ -f "$ca" ]; then set -- --cacert "$ca"; fi; '
        'script=$(mktemp); trap \'rm -f "$script"\' EXIT; '
        f'curl -fsS "$@" {shlex.quote(url)} -o "$script" && bash "$script")'
    )


@router.get("/api/cloud/me/collector-onboarding")
def me_get_collector_onboarding(
    request: Request,
    user: CloudUser = Depends(require_cloud_user),
):
    from ..cloud.ingest import get_or_create_user_bind_token, list_user_collector_accounts

    with closing(open_existing_db(request.app.state.database_path)) as conn:
        bind_tok = get_or_create_user_bind_token(conn, user.user_id, rotate=False)
        collectors = list_user_collector_accounts(conn, user.user_id)
    origin = collector_origin(request)
    install_sh_url = f"{origin}/api/collector/v1/install.sh?token={bind_tok}"
    command_url = f"{origin}/api/collector/v1/install.command?token={bind_tok}"
    return {
        "bind_token": bind_tok,
        "server_origin": origin,
        "install_url": install_sh_url,
        "install_command": _installer_command(install_sh_url, ca_pem=load_collector_ca_pem(request.app.state.settings)),
        "command_download_url": command_url,
        "collectors": collectors,
    }


@router.post("/api/cloud/me/collector-onboarding/rotate")
def me_rotate_collector_bind_token(
    request: Request,
    user: CloudUser = Depends(require_cloud_user),
):
    from ..cloud.ingest import get_or_create_user_bind_token

    with closing(open_existing_db(request.app.state.database_path)) as conn:
        bind_tok = get_or_create_user_bind_token(conn, user.user_id, rotate=True)
    origin = collector_origin(request)
    install_sh_url = f"{origin}/api/collector/v1/install.sh?token={bind_tok}"
    command_url = f"{origin}/api/collector/v1/install.command?token={bind_tok}"
    return {
        "bind_token": bind_tok,
        "server_origin": origin,
        "install_url": install_sh_url,
        "install_command": _installer_command(install_sh_url, ca_pem=load_collector_ca_pem(request.app.state.settings)),
        "command_download_url": command_url,
    }


@router.get("/api/cloud/me/blacklist")
def me_list_personal_blacklist(
    request: Request,
    user: CloudUser = Depends(require_cloud_user),
):
    from ..cloud.blacklist import list_personal_blacklist

    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn:
        return list_personal_blacklist(conn, user.user_id)


@router.get("/api/cloud/me/blacklist/candidates")
def me_search_personal_blacklist_candidates(
    request: Request,
    target_type: Literal["contact", "group"] = "contact",
    q: str = "",
    limit: int = 25,
    user: CloudUser = Depends(require_cloud_user),
):
    from ..cloud.blacklist import search_personal_blacklist_candidates

    safe_limit = max(1, min(int(limit or 25), 50))
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn:
        return search_personal_blacklist_candidates(
            conn,
            user.user_id,
            target_type=target_type,
            q=q,
            limit=safe_limit,
        )


@router.post("/api/cloud/me/blacklist")
def me_add_personal_blacklist(
    payload: BlacklistAddPayload,
    request: Request,
    user: CloudUser = Depends(require_cloud_user),
):
    from ..cloud.blacklist import add_personal_blacklist_entry

    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            return add_personal_blacklist_entry(
                conn,
                user_id=user.user_id,
                target_type=payload.target_type,
                target_id=payload.target_id,
                match_name=payload.match_name,
                reason=payload.reason,
            )
        except ValueError as exc:
            return JSONResponse(status_code=400, content={"code": str(exc), "message": "黑名单对象不合法（请填写备注名、群名或微信 ID，且不可拉黑工作微信席位）", "details": {}})


@router.delete("/api/cloud/me/blacklist/{entry_id}")
def me_remove_personal_blacklist(
    entry_id: str,
    request: Request,
    user: CloudUser = Depends(require_cloud_user),
):
    from ..cloud.blacklist import remove_personal_blacklist_entry

    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            return remove_personal_blacklist_entry(conn, user_id=user.user_id, entry_id=entry_id)
        except KeyError:
            return JSONResponse(status_code=404, content={"code": "blacklist_entry_not_found", "message": "黑名单条目不存在", "details": {}})
        except PermissionError:
            return JSONResponse(status_code=403, content={"code": "forbidden_blacklist_entry", "message": "仅本人可移除自己的同步黑名单条目", "details": {}})


@router.post("/api/cloud/me/collectors/{collector_wxid}/unbind-purge")
def me_unbind_and_purge_collector(
    collector_wxid: str,
    request: Request,
    user: CloudUser = Depends(require_cloud_user),
):
    from ..cloud.ingest import purge_and_unbind_collector

    wxid = collector_wxid.strip()
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        existing = conn.execute(
            "SELECT collector_wxid, owner_user_id FROM collector_accounts WHERE collector_wxid = ?",
            (wxid,),
        ).fetchone()
        if existing is None:
            return {"ok": True, "already_unbound": True, "collector_wxid": wxid}
        if user.role != "admin" and str(existing["owner_user_id"] or "") != user.user_id:
            return JSONResponse(
                status_code=403,
                content={"code": "forbidden_collector_owner", "message": "仅本人或管理员可解绑并清理该采集微信号", "details": {}},
            )
        res = purge_and_unbind_collector(conn, wxid)
    return res


@router.delete("/api/cloud/admin/collectors/{collector_wxid}")
def admin_delete_and_purge_collector(
    collector_wxid: str,
    request: Request,
    _admin: CloudUser = Depends(require_cloud_admin),
):
    from ..cloud.ingest import purge_and_unbind_collector

    wxid = collector_wxid.strip()
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        existing = conn.execute(
            "SELECT 1 FROM collector_accounts WHERE collector_wxid = ?",
            (wxid,),
        ).fetchone()
        if existing is None:
            return {"ok": True, "already_unbound": True, "collector_wxid": wxid}
        return purge_and_unbind_collector(conn, wxid)


@router.post("/api/cloud/admin/collectors/{collector_wxid}/resync-history")
def admin_trigger_collector_180d_resync(
    collector_wxid: str,
    request: Request,
    _admin: CloudUser = Depends(require_cloud_admin),
):
    from datetime import datetime, timezone
    import uuid
    from ..v2.company_links import atomic_transaction

    wxid = collector_wxid.strip()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        col = conn.execute(
            "SELECT collector_wxid FROM collector_accounts WHERE collector_wxid = ?",
            (wxid,),
        ).fetchone()
        if col is None:
            return JSONResponse(
                status_code=404,
                content={"code": "collector_not_found", "message": "该工作微信席位不存在", "details": {}},
            )
        with atomic_transaction(conn):
            pending = conn.execute(
                "SELECT task_id FROM collector_resync_tasks WHERE collector_wxid = ? AND target_id = '*' AND status = 'pending' LIMIT 1",
                (wxid,),
            ).fetchone()
            if pending is not None:
                task_id = str(pending["task_id"])
            else:
                task_id = f"rs_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO collector_resync_tasks (task_id, collector_wxid, target_type, target_id, status, created_at)
                    VALUES (?, ?, 'group', '*', 'pending', ?)
                    """,
                    (task_id, wxid, now),
                )
    return {"ok": True, "collector_wxid": wxid, "task_id": task_id, "lookback_days": 0}
