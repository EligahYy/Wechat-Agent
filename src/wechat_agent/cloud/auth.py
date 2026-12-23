"""Cloud Server Edition v2.0 authentication, scrypt password hashing, session cookies,
admin/rep two-tier RBAC, and atomic customer handover.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import secrets
import sqlite3
from typing import Any, Literal
import uuid

from fastapi import HTTPException, Request

from ..config import Settings
from ..storage.db import open_existing_db
from ..v2.company_links import atomic_transaction
from .regions import CLOUD_SHARED_ACCOUNT_ID, VALID_REGIONS, normalize_region

SESSION_COOKIE_NAME = "crm_session"
SESSION_TTL_DAYS = 14


def _utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _utc_now() -> str:
    return _utc_now_dt().strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(frozen=True, slots=True)
class CloudUser:
    user_id: str
    username: str
    display_name: str
    role: Literal["admin", "rep"]
    allowed_regions: list[str]
    active: bool

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "display_name": self.display_name,
            "role": self.role,
            "allowed_regions": list(self.allowed_regions),
            "active": self.active,
        }


LOCAL_SYNTHETIC_ADMIN = CloudUser(
    user_id="local_admin",
    username="local",
    display_name="本机工作台",
    role="admin",
    allowed_regions=["eu", "us"],
    active=True,
)


def hash_password(password: str) -> str:
    pw = (password or "").strip()
    if len(pw) < 6:
        raise ValueError("password_too_short")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not password or not stored_hash or not stored_hash.startswith("scrypt$"):
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6:
        return False
    try:
        n_val, r_val, p_val = int(parts[1]), int(parts[2]), int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except ValueError:
        return False
    candidate = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n_val, r=r_val, p=p_val, dklen=len(expected))
    return hmac.compare_digest(candidate, expected)


def _hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _normalize_regions_list(regions: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    for r in (regions or ["eu"]):
        nr = normalize_region(r)
        if nr in VALID_REGIONS and nr not in cleaned:
            cleaned.append(nr)
    return cleaned or ["eu"]


def _row_to_cloud_user(row: sqlite3.Row) -> CloudUser:
    try:
        regs = _normalize_regions_list(json.loads(row["allowed_regions_json"] or '["eu"]'))
    except Exception:
        regs = ["eu"]
    role: Literal["admin", "rep"] = "admin" if row["role"] == "admin" else "rep"
    if role == "admin":
        regs = ["eu", "us"]
    return CloudUser(
        user_id=str(row["user_id"]),
        username=str(row["username"]),
        display_name=str(row["display_name"]),
        role=role,
        allowed_regions=regs,
        active=bool(row["active"]),
    )


def ensure_cloud_bootstrap(conn: sqlite3.Connection, settings: Settings) -> None:
    """Ensure `cloud_shared` account and initial bootstrap admin user exist in cloud mode."""
    if getattr(settings, "run_mode", "local") != "cloud":
        return
    now = _utc_now()
    with atomic_transaction(conn):
        conn.execute(
            """
            INSERT INTO accounts (account_id, display_name, created_at)
            VALUES (?, 'Cloud Shared Pool', ?)
            ON CONFLICT(account_id) DO NOTHING
            """,
            (CLOUD_SHARED_ACCOUNT_ID, now),
        )
        admin_count = conn.execute(
            "SELECT COUNT(*) FROM cloud_users WHERE role = 'admin' AND active = 1"
        ).fetchone()[0]
        init_pw = (settings.admin_init_password or "").strip()
        if admin_count == 0 and init_pw:
            uname = (settings.admin_init_username or "admin").strip() or "admin"
            pw_hash = hash_password(init_pw)
            existing = conn.execute("SELECT user_id FROM cloud_users WHERE username = ?", (uname,)).fetchone()
            if existing is None:
                existing = conn.execute(
                    "SELECT user_id FROM cloud_users WHERE password_hash = 'bootstrap_pending' AND active = 0 ORDER BY created_at ASC LIMIT 1"
                ).fetchone()
            if existing is not None:
                conn.execute(
                    """
                    UPDATE cloud_users
                    SET username = ?, password_hash = ?, role = 'admin', allowed_regions_json = '["eu","us"]', active = 1, updated_at = ?
                    WHERE user_id = ?
                    """,
                    (uname, pw_hash, now, existing["user_id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO cloud_users (
                        user_id, username, password_hash, display_name, role, allowed_regions_json, active, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'admin', '["eu","us"]', 1, ?, ?)
                    """,
                    (f"usr_{uuid.uuid4().hex[:12]}", uname, pw_hash, "系统管理员", now, now),
                )


def authenticate_credentials(conn: sqlite3.Connection, username: str, password: str) -> CloudUser | None:
    uname = (username or "").strip()
    if not uname or not password:
        return None
    row = conn.execute(
        "SELECT * FROM cloud_users WHERE username = ? AND active = 1",
        (uname,),
    ).fetchone()
    if row is None or not verify_password(password, str(row["password_hash"] or "")):
        return None
    return _row_to_cloud_user(row)


def create_user_session(conn: sqlite3.Connection, user_id: str) -> str:
    raw_token = f"sess_{secrets.token_urlsafe(32)}"
    token_hash = _hash_session_token(raw_token)
    now_dt = _utc_now_dt()
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    exp_iso = (now_dt + timedelta(days=SESSION_TTL_DAYS)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    with atomic_transaction(conn):
        conn.execute("DELETE FROM cloud_sessions WHERE expires_at <= ?", (now_iso,))
        conn.execute(
            """
            INSERT INTO cloud_sessions (session_hash, user_id, expires_at, created_at, last_seen_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (token_hash, user_id, exp_iso, now_iso, now_iso),
        )
    return raw_token


def authenticate_session_token(conn: sqlite3.Connection, raw_token: str | None) -> CloudUser | None:
    if not raw_token:
        return None
    token_hash = _hash_session_token(raw_token)
    now_iso = _utc_now()
    row = conn.execute(
        """
        SELECT u.*
        FROM cloud_sessions s
        JOIN cloud_users u ON u.user_id = s.user_id
        WHERE s.session_hash = ? AND s.expires_at > ? AND u.active = 1
        """,
        (token_hash, now_iso),
    ).fetchone()
    if row is None:
        return None
    return _row_to_cloud_user(row)


def revoke_session_token(conn: sqlite3.Connection, raw_token: str | None) -> None:
    if not raw_token:
        return
    with atomic_transaction(conn):
        conn.execute("DELETE FROM cloud_sessions WHERE session_hash = ?", (_hash_session_token(raw_token),))


def change_user_password(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    old_password: str,
    new_password: str,
    keep_raw_session_token: str | None = None,
) -> None:
    row = conn.execute(
        "SELECT password_hash FROM cloud_users WHERE user_id = ? AND active = 1",
        (user_id,),
    ).fetchone()
    if row is None or not verify_password(old_password, str(row["password_hash"] or "")):
        raise PermissionError("invalid_old_password")
    new_hash = hash_password(new_password)
    now = _utc_now()
    keep_hash = _hash_session_token(keep_raw_session_token) if keep_raw_session_token else ""
    with atomic_transaction(conn):
        conn.execute(
            "UPDATE cloud_users SET password_hash = ?, updated_at = ? WHERE user_id = ?",
            (new_hash, now, user_id),
        )
        if keep_hash:
            conn.execute(
                "DELETE FROM cloud_sessions WHERE user_id = ? AND session_hash != ?",
                (user_id, keep_hash),
            )
        else:
            conn.execute("DELETE FROM cloud_sessions WHERE user_id = ?", (user_id,))


def list_cloud_users(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT u.*,
               (SELECT COUNT(*) FROM companies c WHERE c.account_id = ? AND c.owner_user_id = u.user_id) AS owned_company_count
        FROM cloud_users u
        ORDER BY CASE WHEN u.role = 'admin' THEN 0 ELSE 1 END, u.created_at ASC
        """,
        (CLOUD_SHARED_ACCOUNT_ID,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        cu = _row_to_cloud_user(r)
        out.append(
            {
                **cu.to_public_dict(),
                "owned_company_count": int(r["owned_company_count"] or 0),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
        )
    return out


def create_cloud_user(
    conn: sqlite3.Connection,
    *,
    username: str,
    display_name: str,
    password: str,
    role: Literal["admin", "rep"] = "rep",
    allowed_regions: list[str] | None = None,
) -> CloudUser:
    uname = (username or "").strip()
    dname = (display_name or "").strip() or uname
    if not uname:
        raise ValueError("username_required")
    norm_role: Literal["admin", "rep"] = "admin" if role == "admin" else "rep"
    regs = ["eu", "us"] if norm_role == "admin" else _normalize_regions_list(allowed_regions)
    pw_hash = hash_password(password)
    uid = f"usr_{uuid.uuid4().hex[:12]}"
    now = _utc_now()
    with atomic_transaction(conn):
        dup = conn.execute("SELECT 1 FROM cloud_users WHERE username = ?", (uname,)).fetchone()
        if dup is not None:
            raise ValueError("username_already_exists")
        conn.execute(
            """
            INSERT INTO cloud_users (
                user_id, username, password_hash, display_name, role, allowed_regions_json, active, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (uid, uname, pw_hash, dname, norm_role, json.dumps(regs), now, now),
        )
        row = conn.execute("SELECT * FROM cloud_users WHERE user_id = ?", (uid,)).fetchone()
    return _row_to_cloud_user(row)


def update_cloud_user(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    display_name: str | None = None,
    role: Literal["admin", "rep"] | None = None,
    allowed_regions: list[str] | None = None,
    active: bool | None = None,
    reset_password: str | None = None,
) -> CloudUser:
    now = _utc_now()
    with atomic_transaction(conn):
        row = conn.execute("SELECT * FROM cloud_users WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            raise KeyError("user_not_found")
        sets = ["updated_at = ?"]
        vals: list[Any] = [now]
        if display_name is not None and display_name.strip():
            sets.append("display_name = ?")
            vals.append(display_name.strip())
        eff_role = role if role in ("admin", "rep") else row["role"]
        if role in ("admin", "rep"):
            sets.append("role = ?")
            vals.append(role)
        if allowed_regions is not None or role == "admin":
            regs = ["eu", "us"] if eff_role == "admin" else _normalize_regions_list(allowed_regions)
            sets.append("allowed_regions_json = ?")
            vals.append(json.dumps(regs))
        if active is not None:
            sets.append("active = ?")
            vals.append(1 if active else 0)
            if not active:
                conn.execute("DELETE FROM cloud_sessions WHERE user_id = ?", (user_id,))
        if reset_password is not None and reset_password.strip():
            sets.append("password_hash = ?")
            vals.append(hash_password(reset_password))
            conn.execute("DELETE FROM cloud_sessions WHERE user_id = ?", (user_id,))
        vals.append(user_id)
        conn.execute(f"UPDATE cloud_users SET {', '.join(sets)} WHERE user_id = ?", vals)
        updated = conn.execute("SELECT * FROM cloud_users WHERE user_id = ?", (user_id,)).fetchone()
    return _row_to_cloud_user(updated)


def delete_cloud_user(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    actor_user_id: str = "",
) -> None:
    if actor_user_id and actor_user_id == user_id:
        raise ValueError("cannot_delete_self")
    now = _utc_now()
    with atomic_transaction(conn):
        row = conn.execute("SELECT * FROM cloud_users WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            raise KeyError("user_not_found")
        if row["role"] == "admin":
            other_admins = conn.execute(
                "SELECT COUNT(*) FROM cloud_users WHERE role = 'admin' AND active = 1 AND user_id != ?",
                (user_id,),
            ).fetchone()[0]
            if int(other_admins) == 0:
                raise ValueError("cannot_delete_last_admin")
        from .ingest import purge_and_unbind_collector

        owned_wxids = [
            str(r["collector_wxid"])
            for r in conn.execute("SELECT collector_wxid FROM collector_accounts WHERE owner_user_id = ?", (user_id,)).fetchall()
            if r["collector_wxid"]
        ]
        for owx in owned_wxids:
            purge_and_unbind_collector(conn, owx)
        conn.execute("DELETE FROM sync_blacklist WHERE scope_collector_wxid = ?", (f"user:{user_id}",))
        conn.execute("DELETE FROM cloud_sessions WHERE user_id = ?", (user_id,))
        conn.execute("DELETE FROM cloud_user_bind_tokens WHERE user_id = ?", (user_id,))
        conn.execute("UPDATE companies SET owner_user_id = NULL WHERE owner_user_id = ?", (user_id,))
        conn.execute(
            "UPDATE region_configs SET default_receiver_user_id = NULL WHERE default_receiver_user_id = ?",
            (user_id,),
        )
        conn.execute("DELETE FROM cloud_users WHERE user_id = ?", (user_id,))


def transfer_user_companies(
    conn: sqlite3.Connection,
    *,
    from_user_id: str,
    to_user_id: str,
    region: str | None = None,
    actor_name: str = "管理员",
) -> int:
    if from_user_id == to_user_id:
        return 0
    now = _utc_now()
    with atomic_transaction(conn):
        from_u = conn.execute("SELECT display_name FROM cloud_users WHERE user_id = ?", (from_user_id,)).fetchone()
        to_u = conn.execute("SELECT display_name, active FROM cloud_users WHERE user_id = ?", (to_user_id,)).fetchone()
        if to_u is None or not to_u["active"]:
            raise ValueError("target_user_unavailable")
        from_name = str(from_u["display_name"]) if from_u else from_user_id
        to_name = str(to_u["display_name"])

        params: list[Any] = [CLOUD_SHARED_ACCOUNT_ID, from_user_id]
        region_sql = ""
        if region and region in VALID_REGIONS:
            region_sql = " AND region = ?"
            params.append(region)

        targets = conn.execute(
            f"SELECT company_id FROM companies WHERE account_id = ? AND owner_user_id = ?{region_sql}",
            params,
        ).fetchall()
        if not targets:
            return 0

        coids = [str(r["company_id"]) for r in targets]
        cph = ",".join("?" for _ in coids)
        conn.execute(
            f"UPDATE companies SET owner_user_id = ?, updated_at = ? WHERE account_id = ? AND company_id IN ({cph})",
            [to_user_id, now, CLOUD_SHARED_ACCOUNT_ID, *coids],
        )
        note = f"客户负责人移交：{from_name} → {to_name}（操作人：{actor_name}）"
        conn.executemany(
            """
            INSERT INTO company_logs (account_id, company_id, action_type, note, created_at)
            VALUES (?, ?, 'handover', ?, ?)
            """,
            [(CLOUD_SHARED_ACCOUNT_ID, cid, note, now) for cid in coids],
        )
        return len(coids)


def resolve_request_cloud_user(request: Request) -> CloudUser | None:
    settings: Settings = request.app.state.settings
    if getattr(settings, "run_mode", "local") != "cloud":
        return LOCAL_SYNTHETIC_ADMIN
    cached = getattr(request.state, "cloud_user", None)
    if isinstance(cached, CloudUser):
        return cached
    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    if not raw_token:
        return None
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn:
        user = authenticate_session_token(conn, raw_token)
    if user is not None:
        request.state.cloud_user = user
    return user


def require_cloud_user(request: Request) -> CloudUser:
    user = resolve_request_cloud_user(request)
    if user is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "auth_required", "message": "请先登录云端工作台"},
        )
    return user


def require_cloud_admin(request: Request) -> CloudUser:
    user = require_cloud_user(request)
    if user.role != "admin":
        raise HTTPException(
            status_code=403,
            detail={"code": "forbidden_admin_only", "message": "仅管理员可执行该操作"},
        )
    return user
