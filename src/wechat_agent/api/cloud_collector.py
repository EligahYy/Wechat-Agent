"""Collector HTTP endpoints (`/api/collector/v1/heartbeat`, `/api/collector/v1/push`)."""
from __future__ import annotations

import asyncio
from contextlib import closing
import gzip
import json
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..cloud.ingest import (
    CollectorAccountMismatchError,
    CollectorPushBatch,
    authenticate_collector_token,
    ingest_collector_batch,
    mark_collector_offline,
    record_collector_heartbeat,
)
from ..cloud.regions import CLOUD_SHARED_ACCOUNT_ID
from ..storage.db import open_existing_db

router = APIRouter()


class HeartbeatPayload(BaseModel):
    active_wechat_wxid: str = ""
    wechat_version: str = ""
    collector_version: str = ""
    wechat_unlocked: bool = True
    wx_cli_reachable: bool = True
    last_error: str = ""


def _require_collector(request: Request) -> dict[str, Any]:
    auth_hdr = request.headers.get("Authorization") or ""
    if not auth_hdr.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401,
            detail={"code": "collector_token_required", "message": "缺少采集器 Bearer Token"},
        )
    raw_token = auth_hdr[7:].strip()
    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn:
        col = authenticate_collector_token(conn, raw_token)
    if col is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "collector_token_invalid", "message": "采集器 Token 无效或已停用"},
        )
    return col


MAX_COLLECTOR_PAYLOAD_BYTES = 25 * 1024 * 1024


async def _read_json_or_gzip(request: Request) -> dict[str, Any]:
    import io

    raw_bytes = await request.body()
    if len(raw_bytes) > MAX_COLLECTOR_PAYLOAD_BYTES:
        raise HTTPException(status_code=413, detail={"code": "payload_too_large", "message": "推送负载超过 25MB 上限"})
    encoding = (request.headers.get("Content-Encoding") or "").lower()
    if encoding == "gzip":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as gz:
                raw_bytes = gz.read(MAX_COLLECTOR_PAYLOAD_BYTES + 1)
        except Exception:
            raise HTTPException(status_code=400, detail={"code": "invalid_gzip", "message": "无效的 gzip 压缩数据"})
        if len(raw_bytes) > MAX_COLLECTOR_PAYLOAD_BYTES:
            raise HTTPException(status_code=413, detail={"code": "payload_too_large", "message": "解压后推送负载超过 25MB 上限"})
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail={"code": "invalid_json", "message": "无效的 JSON 负载"})
    if not isinstance(parsed, dict):
        raise HTTPException(status_code=400, detail={"code": "invalid_json", "message": "负载必须是 JSON 对象"})
    return parsed


@router.post("/api/collector/v1/heartbeat")
def collector_heartbeat(request: Request, payload: HeartbeatPayload):
    col = _require_collector(request)
    wxid = str(col["collector_wxid"])
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            snap = record_collector_heartbeat(
                conn,
                wxid,
                active_wechat_wxid=payload.active_wechat_wxid,
                wechat_version=payload.wechat_version,
                collector_version=payload.collector_version,
                wechat_unlocked=payload.wechat_unlocked,
                wx_cli_reachable=payload.wx_cli_reachable,
                last_error=payload.last_error,
            )
        except CollectorAccountMismatchError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "code": "collector_account_mismatch",
                    "message": f"本机当前登录微信 ({exc.actual_wxid}) 与采集器绑定工作微信 ({exc.expected_wxid}) 不一致，已熔断停推",
                    "details": {"expected_wxid": exc.expected_wxid, "actual_wxid": exc.actual_wxid},
                },
            )
    return {"ok": True, "collector_wxid": wxid, **snap}


@router.post("/api/collector/v1/offline")
def collector_offline(request: Request):
    col = _require_collector(request)
    wxid = str(col["collector_wxid"])
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        return mark_collector_offline(conn, wxid)


@router.post("/api/collector/v1/push")
async def collector_push(request: Request):
    col = _require_collector(request)
    wxid = str(col["collector_wxid"])
    raw_dict = await _read_json_or_gzip(request)
    batch = CollectorPushBatch.model_validate(raw_dict)
    db_path = request.app.state.database_path
    auto_run = bool(getattr(getattr(request.app.state, "services", None), "auto_run", True))

    def _ingest_and_seed() -> dict[str, Any]:
        with closing(open_existing_db(db_path)) as conn:
            res = ingest_collector_batch(conn, wxid, batch)
            if (res.get("inserted_messages", 0) > 0 or batch.contacts) and auto_run:
                try:
                    from ..v2 import rolling_engine

                    rolling_engine.seed_offline_company_signals(
                        conn,
                        CLOUD_SHARED_ACCOUNT_ID,
                        only_contact_ids=set(res.get("touched_contact_ids") or ()),
                        only_company_ids=set(res.get("dirty_company_ids") or ()),
                    )
                except Exception:
                    pass
            return res

    try:
        result = await asyncio.to_thread(_ingest_and_seed)
    except CollectorAccountMismatchError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "code": "collector_account_mismatch",
                "message": f"本机当前登录微信 ({exc.actual_wxid}) 与采集器绑定工作微信 ({exc.expected_wxid}) 不一致，已拒绝入库",
                "details": {"expected_wxid": exc.expected_wxid, "actual_wxid": exc.actual_wxid},
            },
        )
    if auto_run and (int(result.get("inserted_messages", 0) or 0) > 0 or bool(batch.contacts)):
        coord = getattr(request.app.state, "auto_pipeline", None)
        if coord is not None and hasattr(coord, "schedule_debounced_push_wakeup"):
            coord.schedule_debounced_push_wakeup(CLOUD_SHARED_ACCOUNT_ID, delay_seconds=12.0)
    return {"ok": True, "collector_wxid": wxid, **result}


class LocalBlacklistRegisterPayload(BaseModel):
    items: list[dict[str, Any]] = []


class ResyncAckPayload(BaseModel):
    task_ids: list[str] = []


@router.post("/api/collector/v1/blacklist/register")
def collector_register_blacklist(request: Request, payload: LocalBlacklistRegisterPayload):
    from ..cloud.blacklist import register_collector_local_blacklist

    col = _require_collector(request)
    wxid = str(col["collector_wxid"])
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        res = register_collector_local_blacklist(conn, wxid, payload.items)
    return {"ok": True, "collector_wxid": wxid, **res}


@router.post("/api/collector/v1/resync-ack")
def collector_ack_resync(request: Request, payload: ResyncAckPayload):
    from ..cloud.blacklist import ack_collector_resync_tasks

    col = _require_collector(request)
    wxid = str(col["collector_wxid"])
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        acked = ack_collector_resync_tasks(conn, wxid, payload.task_ids)
    return {"ok": True, "acked_count": acked}


class CollectorSelfBindPayload(BaseModel):
    bind_token: str
    collector_wxid: str
    wechat_nickname: str = ""
    default_region: str | None = None
    wechat_version: str = ""


def collector_origin(request: Request) -> str:
    """Use the same secure origin for the installer, bundle and subsequent API calls."""
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme).split(",")[0].strip()
    parsed = urlsplit(f"//{host}")
    if not parsed.hostname or parsed.username is not None or parsed.path or parsed.query or parsed.fragment:
        raise HTTPException(status_code=400, detail="invalid_collector_host")
    if proto != "http" or parsed.hostname not in ("localhost", "127.0.0.1", "::1"):
        proto = "https"
    return f"{proto}://{host}"


def _require_valid_bind_token(request: Request, token: str) -> dict[str, Any]:
    from ..cloud.ingest import authenticate_user_bind_token

    with closing(open_existing_db(request.app.state.database_path, readonly=True)) as conn:
        user_info = authenticate_user_bind_token(conn, token)
    if user_info is None:
        raise HTTPException(
            status_code=401,
            detail={"code": "bind_token_invalid", "message": "安装绑定令牌无效或已过期，请刷新工作台网页重新获取"},
        )
    return user_info


@router.post("/api/collector/v1/bind")
def collector_self_bind(request: Request, payload: CollectorSelfBindPayload):
    from ..cloud.ingest import CollectorOwnershipConflictError, claim_collector_by_bind_token

    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            col, raw_col_tok = claim_collector_by_bind_token(
                conn,
                payload.bind_token,
                collector_wxid=payload.collector_wxid,
                wechat_nickname=payload.wechat_nickname,
                default_region=payload.default_region,
                wechat_version=payload.wechat_version,
            )
        except PermissionError:
            return JSONResponse(
                status_code=401,
                content={"code": "bind_token_invalid", "message": "安装绑定令牌无效或账号已停用", "details": {}},
            )
        except CollectorOwnershipConflictError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "code": "collector_wxid_owned_by_other_user",
                    "message": "该微信号已绑定在其他在职成员账号名下，请联系管理员交接或选择你本人的工作微信",
                    "details": {"collector_wxid": exc.collector_wxid},
                },
            )
        except ValueError as exc:
            return JSONResponse(
                status_code=400,
                content={"code": str(exc), "message": "所选微信 ID 不合法", "details": {}},
            )
    return {
        "ok": True,
        "collector": col,
        "collector_token": raw_col_tok,
    }


@router.post("/api/collector/v1/unbind-purge")
def collector_self_unbind_purge(request: Request):
    from ..cloud.ingest import purge_and_unbind_collector

    col = _require_collector(request)
    wxid = str(col["collector_wxid"])
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        return purge_and_unbind_collector(conn, wxid)


class CollectorSelfRebindPayload(BaseModel):
    collector_wxid: str
    wechat_nickname: str = ""
    wechat_version: str = ""
    purge_previous: bool = False


@router.post("/api/collector/v1/rebind")
def collector_self_rebind(request: Request, payload: CollectorSelfRebindPayload):
    from ..cloud.ingest import CollectorOwnershipConflictError, rebind_collector_seat

    col = _require_collector(request)
    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            new_col, raw_col_tok, purge_stats = rebind_collector_seat(
                conn,
                col,
                new_collector_wxid=payload.collector_wxid,
                wechat_nickname=payload.wechat_nickname,
                wechat_version=payload.wechat_version,
                purge_previous=bool(payload.purge_previous),
            )
        except PermissionError:
            return JSONResponse(
                status_code=401,
                content={"code": "collector_owner_inactive", "message": "所属成员账号已停用，无法切换工作微信", "details": {}},
            )
        except CollectorOwnershipConflictError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "code": "collector_wxid_owned_by_other_user",
                    "message": "该微信号已绑定在其他在职成员账号名下，请联系管理员交接或选择你本人的工作微信",
                    "details": {"collector_wxid": exc.collector_wxid},
                },
            )
        except ValueError as exc:
            return JSONResponse(
                status_code=400,
                content={"code": str(exc), "message": "所选微信 ID 不合法", "details": {}},
            )
    return {
        "ok": True,
        "collector": new_col,
        "collector_token": raw_col_tok,
        "purge_previous_result": purge_stats,
    }


def load_collector_ca_pem(settings) -> str:
    from pathlib import Path

    candidates: list[Path] = []
    data_dir = getattr(settings, "data_dir", None)
    if isinstance(data_dir, Path):
        candidates.extend(
            [
                data_dir / "collector-ca.crt",
                data_dir.parent / "collector-ca.crt",
                data_dir.parent / "caddy_data" / "caddy" / "pki" / "authorities" / "local" / "root.crt",
            ]
        )
    candidates.append(Path("/caddy_data/caddy/pki/authorities/local/root.crt"))
    for cand in candidates:
        try:
            if cand.is_file():
                pem = cand.read_text(encoding="utf-8", errors="ignore").strip()
                if "-----BEGIN CERTIFICATE-----" in pem and "-----END CERTIFICATE-----" in pem:
                    return pem + "\n"
        except OSError:
            continue
    return ""


def _load_canonical_mac_installer_body() -> str:
    from pathlib import Path

    repo_candidates = [Path(__file__).resolve().parents[3], Path("/app"), Path.cwd()]
    for root in repo_candidates:
        cand = root / "scripts/install-mac-collector.sh"
        if cand.is_file():
            raw = cand.read_text(encoding="utf-8")
            lines = raw.splitlines()
            if lines and lines[0].startswith("#!"):
                lines = lines[1:]
            return "\n".join(lines) + "\n"
    raise FileNotFoundError("Missing canonical scripts/install-mac-collector.sh")


def _render_self_service_install_script(
    server_origin: str,
    bind_token: str,
    user_display_name: str,
    ca_pem: str = "",
) -> str:
    import base64
    import shlex

    quoted_origin = shlex.quote(server_origin)
    quoted_token = shlex.quote(bind_token)
    quoted_name = shlex.quote(user_display_name)
    ca_b64_val = base64.b64encode(ca_pem.encode("utf-8")).decode("ascii") if ca_pem.strip() else ""
    quoted_ca_b64 = shlex.quote(ca_b64_val)
    body = _load_canonical_mac_installer_body()
    return (
        "#!/usr/bin/env bash\n"
        "PRESET_ONLINE_MODE=1\n"
        f"CLOUD_SERVER={quoted_origin}\n"
        f"BIND_TOKEN={quoted_token}\n"
        f"USER_DISPLAY_NAME={quoted_name}\n"
        f"PRESET_CA_B64={quoted_ca_b64}\n"
        + body
    )


@router.get("/api/collector/v1/install.sh")
def collector_download_install_sh(request: Request, token: str):
    from fastapi.responses import PlainTextResponse

    user_info = _require_valid_bind_token(request, token)
    origin = collector_origin(request)
    script = _render_self_service_install_script(origin, token.strip(), str(user_info.get("display_name") or user_info["username"]), ca_pem=load_collector_ca_pem(request.app.state.settings))
    return PlainTextResponse(content=script, headers={"Cache-Control": "no-store"}, media_type="text/x-shellscript; charset=utf-8")


@router.get("/api/collector/v1/install.command")
def collector_download_install_command(request: Request, token: str):
    from fastapi.responses import Response as RawResponse

    user_info = _require_valid_bind_token(request, token)
    origin = collector_origin(request)
    body = _render_self_service_install_script(origin, token.strip(), str(user_info.get("display_name") or user_info["username"]), ca_pem=load_collector_ca_pem(request.app.state.settings))
    body += '\necho ""\nread -r -p "按回车键关闭本窗口..." _ </dev/tty || true\n'
    return RawResponse(
        content=body.encode("utf-8"),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": 'attachment; filename="install-temu-crm-collector.command"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/api/collector/v1/bundle.tar.gz")
def collector_download_runtime_bundle(request: Request, token: str):
    import io
    from pathlib import Path
    import tarfile
    from fastapi.responses import Response as RawResponse

    _require_valid_bind_token(request, token)
    repo_candidates = [Path(__file__).resolve().parents[3], Path("/app"), Path.cwd()]
    bundle_root = next((c for c in repo_candidates if (c / "patches/wx-cli/manifest.json").is_file()), repo_candidates[0])
    repo_pkg_dir = bundle_root / "src/wechat_agent"
    pkg_dir = repo_pkg_dir if (repo_pkg_dir / "__init__.py").is_file() else Path(__file__).resolve().parents[1]

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        pyproject_path = bundle_root / "pyproject.toml"
        if pyproject_path.is_file():
            tf.add(pyproject_path, arcname="pyproject.toml")

        for py_file in sorted(pkg_dir.rglob("*")):
            if "__pycache__" in py_file.parts or py_file.suffix in {".pyc", ".pyo"}:
                continue
            if py_file.is_file():
                rel = py_file.relative_to(pkg_dir)
                tf.add(py_file, arcname=f"src/wechat_agent/{rel.as_posix()}")

        patches_dir = bundle_root / "patches/wx-cli"
        if patches_dir.is_dir():
            for pf in sorted(patches_dir.rglob("*")):
                if pf.is_file() and "__pycache__" not in pf.parts:
                    rel = pf.relative_to(bundle_root)
                    tf.add(pf, arcname=rel.as_posix())

        for script_name in ("install-wx-cli.py", "install-wx-cli.sh", "wx_key_macos_42.py", "wx_lldb_capture.py", "install-mac-collector.sh"):
            sp = bundle_root / "scripts" / script_name
            if sp.is_file():
                tf.add(sp, arcname=f"scripts/{script_name}")

    payload_bytes = buf.getvalue()
    return RawResponse(
        content=payload_bytes,
        media_type="application/gzip",
        headers={
            "Content-Disposition": 'attachment; filename="wechat-collector-bundle.tar.gz"',
            "Cache-Control": "no-store",
        },
    )


def _normalize_macos_arch(raw_arch: str) -> str:
    val = (raw_arch or "arm64").strip().lower()
    if val in ("arm64", "aarch64"):
        return "arm64"
    if val in ("x86_64", "amd64"):
        return "x86_64"
    raise HTTPException(status_code=400, detail={"code": "unsupported_arch", "message": f"不支持的 macOS 架构: {raw_arch}"})


def _is_valid_macos_macho_for_arch(data: bytes, norm_arch: str) -> bool:
    import struct

    if len(data) < 32 or len(data) > 45 * 1024 * 1024:
        return False
    expected_cpu = 0x0100000C if norm_arch == "arm64" else 0x01000007
    magic_le, cpu_le = struct.unpack_from("<II", data, 0)
    if magic_le == 0xFEEDFACF:
        return cpu_le == expected_cpu
    magic_be, nfat_be = struct.unpack_from(">II", data, 0)
    if magic_be == 0xCAFEBABE and 1 <= nfat_be <= 8 and len(data) >= 8 + nfat_be * 20:
        for idx in range(nfat_be):
            fat_cpu = struct.unpack_from(">I", data, 8 + idx * 20)[0]
            if fat_cpu == expected_cpu:
                return True
    return False


@router.put("/api/collector/v1/wx-cli-bin")
async def collector_upload_prebuilt_wx_cli_bin(request: Request, token: str, arch: str = "arm64"):
    from pathlib import Path

    user_info = _require_valid_bind_token(request, token)
    if str(user_info.get("role") or "") != "admin":
        raise HTTPException(
            status_code=403,
            detail={"code": "forbidden_admin_only", "message": "仅管理员可上传预编译采集组件"},
        )
    norm_arch = _normalize_macos_arch(arch)
    raw_bytes = await request.body()
    if not _is_valid_macos_macho_for_arch(raw_bytes, norm_arch):
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_macos_macho", "message": f"非有效的 macOS {norm_arch} Mach-O 可执行文件"},
        )
    bins_dir = Path(request.app.state.settings.data_dir) / "collector-bins"
    bins_dir.mkdir(parents=True, exist_ok=True)
    dest = bins_dir / f"wx-cli-darwin-{norm_arch}"
    tmp = bins_dir / f".wx-cli-darwin-{norm_arch}.tmp"
    tmp.write_bytes(raw_bytes)
    tmp.chmod(0o755)
    tmp.replace(dest)
    return {"ok": True, "arch": norm_arch, "size_bytes": len(raw_bytes)}


@router.api_route("/api/collector/v1/wx-cli-bin", methods=["GET", "HEAD"])
def collector_download_prebuilt_wx_cli_bin(request: Request, token: str, arch: str = "arm64"):
    from pathlib import Path
    from fastapi.responses import Response as RawResponse

    _require_valid_bind_token(request, token)
    norm_arch = _normalize_macos_arch(arch)
    bins_dir = Path(request.app.state.settings.data_dir) / "collector-bins"
    candidates: list[Path] = [
        bins_dir / f"wx-cli-darwin-{norm_arch}",
        bins_dir / "wx-cli",
    ]
    for root_cand in (Path(__file__).resolve().parents[3], Path("/app"), Path.cwd()):
        local_tools = root_cand / ".local/tools/wx-cli"
        if local_tools.is_dir():
            candidates.extend(sorted(local_tools.glob("*/bin/wx-cli"), reverse=True))

    for cand in candidates:
        try:
            if not cand.is_file():
                continue
            blob = cand.read_bytes()
            if _is_valid_macos_macho_for_arch(blob, norm_arch):
                body_out = b"" if request.method == "HEAD" else blob
                return RawResponse(
                    content=body_out,
                    media_type="application/octet-stream",
                    headers={
                        "Cache-Control": "no-store",
                        "X-Collector-Arch": norm_arch,
                    },
                )
        except OSError:
            continue

    raise HTTPException(
        status_code=404,
        detail={"code": "prebuilt_wx_cli_not_found", "message": f"云端暂未缓存 macOS {norm_arch} 预编译 wx-cli"},
    )
