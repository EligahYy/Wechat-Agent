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
    ca_materialize_block = ""
    if ca_pem.strip():
        ca_b64 = shlex.quote(base64.b64encode(ca_pem.encode("utf-8")).decode("ascii"))
        ca_materialize_block = f"""if [[ ! -s "${{CA_FILE}}" ]]; then
  (printf '%s' {ca_b64} | base64 -d > "${{CA_FILE}}" 2>/dev/null || printf '%s' {ca_b64} | base64 -D > "${{CA_FILE}}")
  chmod 600 "${{CA_FILE}}"
fi
"""

    return f"""#!/usr/bin/env bash
# 半托头程CRM Mac 工作微信采集器一键自引导安装脚本（兼容 macOS Bash 3.2 · 终端直启继承 TCC 权限 · 自动容错回退）
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:${{HOME}}/.cargo/bin:${{PATH}}"
umask 077
CLOUD_SERVER={quoted_origin}
BIND_TOKEN={quoted_token}
USER_DISPLAY_NAME={quoted_name}
COLLECTOR_HOME="${{HOME}}/.wechat-agent-collector"
RUNTIME_DIR="${{COLLECTOR_HOME}}/runtime"
WX_RUNTIME_DIR="${{COLLECTOR_HOME}}/wx-runtime"
VENV_DIR="${{COLLECTOR_HOME}}/venv"
CONFIG_JSON="${{COLLECTOR_HOME}}/config.json"
WX_CLI_PORT="9100"
SYNC_INTERVAL="180"

echo "========================================================"
echo " 半托头程CRM · 工作微信采集器一键安装（当前账号：${{USER_DISPLAY_NAME}}）"
echo "========================================================"

mkdir -p "${{COLLECTOR_HOME}}/logs" "${{RUNTIME_DIR}}" "${{WX_RUNTIME_DIR}}"
chmod 700 "${{COLLECTOR_HOME}}"

IS_DARWIN="0"
if [[ "$(uname -s)" == "Darwin" ]]; then
  IS_DARWIN="1"
  if [[ ! -d "/Applications/WeChat.app" && ! -d "/Applications/微信.app" && ! -d "${{HOME}}/Applications/WeChat.app" && ! -d "${{HOME}}/Library/Containers/com.tencent.xinWeChat" ]]; then
    echo "⚠️ 未检测到微信 Mac 版（/Applications/WeChat.app）。" >&2
    echo "   请先前往 https://mac.weixin.qq.com 下载安装微信官网版并登录工作微信后再执行本命令。" >&2
    exit 1
  fi
fi

HOST_ARCH="$(uname -m)"
if [[ "${{HOST_ARCH}}" == "arm64" || "${{HOST_ARCH}}" == "aarch64" ]]; then
  NORM_ARCH="arm64"
  PBS_ARCH="aarch64"
else
  NORM_ARCH="x86_64"
  PBS_ARCH="x86_64"
fi

CA_FILE="${{COLLECTOR_HOME}}/collector-ca.crt"
{ca_materialize_block}FETCH=(curl -fsS)
if [[ -f "${{CA_FILE}}" ]]; then
  FETCH+=(--cacert "${{CA_FILE}}")
  set -- --ca-cert "${{CA_FILE}}" ${{1+"$@"}}
fi

# 零基础 Mac Python 3.11~3.13 探测（避开无 Xcode 时调用 /usr/bin/python3 触发系统弹窗）
PYTHON_BIN=""
HAS_XCODE_CLT="0"
if xcode-select -p >/dev/null 2>&1; then
  HAS_XCODE_CLT="1"
fi
for cand in \
  "${{COLLECTOR_HOME}}/python/bin/python3" \
  /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 \
  /opt/homebrew/bin/python3.13 /usr/local/bin/python3.13 /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
  /opt/homebrew/bin/python3.11 /usr/local/bin/python3.11 /Library/Frameworks/Python.framework/Versions/3.11/bin/python3 \
  python3.12 python3.13 python3.11 python3; do
  if command -v "${{cand}}" >/dev/null 2>&1; then
    RESOLVED_PY="$(command -v "${{cand}}")"
    if [[ "${{IS_DARWIN}}" == "1" && "${{RESOLVED_PY}}" == "/usr/bin/python3" && "${{HAS_XCODE_CLT}}" != "1" ]]; then
      continue
    fi
    if "${{RESOLVED_PY}}" -c 'import sys; raise SystemExit(0 if (3, 11) <= sys.version_info[:2] < (3, 14) else 1)' 2>/dev/null; then
      PYTHON_BIN="${{RESOLVED_PY}}"
      break
    fi
  fi
done
if [[ -z "${{PYTHON_BIN}}" && -x "$(command -v brew 2>/dev/null || true)" ]]; then
  echo "==> 正在通过 Homebrew 自动安装 Python 3.12..."
  brew install python@3.12 || true
  for cand in /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 python3.12; do
    if command -v "${{cand}}" >/dev/null 2>&1; then
      PYTHON_BIN="$(command -v "${{cand}}")"
      break
    fi
  done
fi
if [[ -z "${{PYTHON_BIN}}" ]]; then
  echo "==> 检测到本机无 Python 3.12 环境，正在自动下载免安装独立版 Python 3.12 (${{NORM_ARCH}})..."
  PBS_TAR="cpython-3.12.8%2B20241219-${{PBS_ARCH}}-apple-darwin-install_only_stripped.tar.gz"
  PBS_TMP="$(mktemp "${{COLLECTOR_HOME}}/py312.XXXXXXXX.tar.gz")"
  PBS_OK="0"
  for pbs_url in \
    "https://ghfast.top/https://github.com/astral-sh/python-build-standalone/releases/download/20241219/${{PBS_TAR}}" \
    "https://gh-proxy.com/https://github.com/astral-sh/python-build-standalone/releases/download/20241219/${{PBS_TAR}}" \
    "https://github.com/astral-sh/python-build-standalone/releases/download/20241219/${{PBS_TAR}}"; do
    if curl -fL --connect-timeout 6 --max-time 180 "${{pbs_url}}" -o "${{PBS_TMP}}" 2>/dev/null; then
      rm -rf "${{COLLECTOR_HOME}}/python"
      if tar -xzf "${{PBS_TMP}}" -C "${{COLLECTOR_HOME}}" 2>/dev/null && [[ -x "${{COLLECTOR_HOME}}/python/bin/python3" ]]; then
        xattr -dr com.apple.quarantine "${{COLLECTOR_HOME}}/python" >/dev/null 2>&1 || true
        PYTHON_BIN="${{COLLECTOR_HOME}}/python/bin/python3"
        PBS_OK="1"
        break
      fi
    fi
  done
  rm -f "${{PBS_TMP}}" >/dev/null 2>&1 || true
  if [[ "${{PBS_OK}}" != "1" ]]; then
    echo "未检测到 Python 3.12 且自动拉取独立运行包超时。" >&2
    echo "请直接用浏览器下载安装官方图形安装包（无需 Homebrew）：https://www.python.org/ftp/python/3.12.8/python-3.12.8-macos11.pkg" >&2
    echo "双击安装完成后，重新在终端粘贴本安装命令即可。" >&2
    exit 1
  fi
fi

echo "==> [1/4] 从云端工作台拉取轻量采集运行包..."
BUNDLE_DIR="$(mktemp -d "${{COLLECTOR_HOME}}/bundle.XXXXXXXX")"
trap 'rm -rf "${{BUNDLE_DIR}}"' EXIT
"${{FETCH[@]}}" "${{CLOUD_SERVER}}/api/collector/v1/bundle.tar.gz?token=${{BIND_TOKEN}}" | tar -xz -C "${{BUNDLE_DIR}}"
test -f "${{BUNDLE_DIR}}/src/wechat_agent/collector_daemon/cli.py"
mkdir -p "${{RUNTIME_DIR}}/src"
if [[ -d "${{RUNTIME_DIR}}/src/wechat_agent" ]]; then
  mv "${{RUNTIME_DIR}}/src/wechat_agent" "${{BUNDLE_DIR}}/previous"
fi
if ! mv "${{BUNDLE_DIR}}/src/wechat_agent" "${{RUNTIME_DIR}}/src/"; then
  if [[ -d "${{BUNDLE_DIR}}/previous" ]]; then
    mv "${{BUNDLE_DIR}}/previous" "${{RUNTIME_DIR}}/src/wechat_agent"
  fi
  exit 1
fi
cp -R "${{BUNDLE_DIR}}/scripts" "${{BUNDLE_DIR}}/patches" "${{BUNDLE_DIR}}/pyproject.toml" "${{RUNTIME_DIR}}/"

echo "==> [2/4] 准备本地只读运行环境与微信数据源组件 wx-cli..."
if [[ ! -x "${{VENV_DIR}}/bin/python" ]] || ! "${{VENV_DIR}}/bin/python" -c "import sys" >/dev/null 2>&1; then
  rm -rf "${{VENV_DIR}}"
  "${{PYTHON_BIN}}" -m venv "${{VENV_DIR}}"
fi
if ! "${{VENV_DIR}}/bin/python" -c "import httpx, pydantic" >/dev/null 2>&1; then
  "${{VENV_DIR}}/bin/pip" install --disable-pip-version-check --timeout 5 --retries 1 -q "httpx>=0.27,<1" "pydantic>=2,<3" \
    -i https://pypi.tuna.tsinghua.edu.cn/simple \
    || "${{VENV_DIR}}/bin/pip" install --disable-pip-version-check --timeout 8 --retries 1 -q "httpx>=0.27,<1" "pydantic>=2,<3" \
      -i https://mirrors.aliyun.com/pypi/simple/ \
    || "${{VENV_DIR}}/bin/pip" install --disable-pip-version-check -q "httpx>=0.27,<1" "pydantic>=2,<3"
fi
if ! "${{VENV_DIR}}/bin/python" -c "import rumps" >/dev/null 2>&1; then
  "${{VENV_DIR}}/bin/pip" install --disable-pip-version-check --timeout 5 --retries 1 -q "rumps>=0.4.0,<1" \
    -i https://pypi.tuna.tsinghua.edu.cn/simple \
    || "${{VENV_DIR}}/bin/pip" install --disable-pip-version-check --timeout 8 --retries 1 -q "rumps>=0.4.0,<1" \
      -i https://mirrors.aliyun.com/pypi/simple/ \
    || "${{VENV_DIR}}/bin/pip" install --disable-pip-version-check -q "rumps>=0.4.0,<1" \
    || echo "   [提示] 右上角状态栏组件 rumps 未就绪，将仅运行后台静默采集守护。" >&2
fi
if [[ ! -x "${{VENV_DIR}}/bin/wechat-collector" ]] || grep -q "wechat_agent.collector_daemon" "${{VENV_DIR}}/bin/wechat-collector" 2>/dev/null; then
  cat >"${{VENV_DIR}}/bin/wechat-collector" <<'WRAP'
#!/usr/bin/env bash
SELF_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
export PYTHONPATH="${{SELF_DIR}}/runtime/src:${{PYTHONPATH:-}}"
exec "${{SELF_DIR}}/venv/bin/python" -m wechat_agent.collector_daemon.cli ${{1+"$@"}}
WRAP
  chmod 755 "${{VENV_DIR}}/bin/wechat-collector"
fi

WX_CLI_BIN="$(ls -1d \
  "${{RUNTIME_DIR}}"/.local/tools/wx-cli/*/bin/wx-cli \
  "${{PWD}}"/.local/tools/wx-cli/*/bin/wx-cli \
  "${{HOME}}"/Codes/Wechat-Agent/.local/tools/wx-cli/*/bin/wx-cli \
  "${{HOME}}"/Wechat-Agent/.local/tools/wx-cli/*/bin/wx-cli \
  /opt/Wechat-Agent/.local/tools/wx-cli/*/bin/wx-cli 2>/dev/null | sort -V | tail -n 1 || true)"
if [[ -n "${{WX_CLI_BIN}}" && ! -x "${{WX_CLI_BIN}}" ]]; then
  WX_CLI_BIN=""
fi
if [[ -z "${{WX_CLI_BIN}}" ]] && command -v wx-cli >/dev/null 2>&1; then
  WX_CLI_BIN="$(command -v wx-cli)"
fi

if [[ -n "${{WX_CLI_BIN}}" && -x "${{WX_CLI_BIN}}" ]]; then
  echo "   已复用本机现有 wx-cli 组件 (${{WX_CLI_BIN}})"
  # 若当前账号为管理员且云端尚未缓存该架构预编译包，自动静默同步至云端供团队免编译秒装
  "${{FETCH[@]}}" --max-time 3 -I "${{CLOUD_SERVER}}/api/collector/v1/wx-cli-bin?token=${{BIND_TOKEN}}&arch=${{NORM_ARCH}}" >/dev/null 2>&1 \
    || "${{FETCH[@]}}" --max-time 20 -X PUT --data-binary @"${{WX_CLI_BIN}}" "${{CLOUD_SERVER}}/api/collector/v1/wx-cli-bin?token=${{BIND_TOKEN}}&arch=${{NORM_ARCH}}" >/dev/null 2>&1 \
    || true
else
  PREBUILT_DIR="${{RUNTIME_DIR}}/.local/tools/wx-cli/prebuilt/bin"
  PREBUILT_BIN="${{PREBUILT_DIR}}/wx-cli"
  mkdir -p "${{PREBUILT_DIR}}"
  if "${{FETCH[@]}}" --max-time 30 "${{CLOUD_SERVER}}/api/collector/v1/wx-cli-bin?token=${{BIND_TOKEN}}&arch=${{NORM_ARCH}}" -o "${{PREBUILT_BIN}}.tmp" 2>/dev/null; then
    mv "${{PREBUILT_BIN}}.tmp" "${{PREBUILT_BIN}}"
    chmod 755 "${{PREBUILT_BIN}}"
    xattr -dr com.apple.quarantine "${{PREBUILT_BIN}}" >/dev/null 2>&1 || true
    /usr/bin/codesign --force --sign - "${{PREBUILT_BIN}}" >/dev/null 2>&1 || true
    if "${{PREBUILT_BIN}}" --help >/dev/null 2>&1; then
      WX_CLI_BIN="${{PREBUILT_BIN}}"
      echo "   已从云端工作台拉取预编译 wx-cli 组件 (${{NORM_ARCH}}，免本地编译)"
    else
      rm -f "${{PREBUILT_BIN}}"
    fi
  else
    rm -f "${{PREBUILT_BIN}}.tmp" >/dev/null 2>&1 || true
  fi
fi

if [[ -z "${{WX_CLI_BIN}}" || ! -x "${{WX_CLI_BIN}}" ]]; then
  if ! xcode-select -p >/dev/null 2>&1; then
    echo "   本机首次编译需要 macOS 命令行工具，正在唤起系统安装弹窗..."
    xcode-select --install >/dev/null 2>&1 || true
    echo "   请在弹出的系统提示框点击「安装」，安装完成后脚本将自动继续..."
    until xcode-select -p >/dev/null 2>&1; do
      sleep 3
    done
  fi
  if ! command -v cargo >/dev/null 2>&1; then
    if command -v brew >/dev/null 2>&1; then
      echo "   首次安装正在通过 Homebrew 准备 Rust 编译工具..."
      brew install rust
    else
      echo "   首次安装正在自动配置免 Homebrew 的 Rust 编译工具链 (rustup)..."
      (export RUSTUP_DIST_SERVER="https://rsproxy.cn" RUSTUP_UPDATE_ROOT="https://rsproxy.cn/rustup"; \
        curl --proto '=https' --tlsv1.2 -fsSL --connect-timeout 8 https://rsproxy.cn/rustup-init.sh | sh -s -- -y --no-modify-path) \
        || (curl --proto '=https' --tlsv1.2 -fsSL https://sh.rustup.rs | sh -s -- -y --no-modify-path)
      export PATH="${{HOME}}/.cargo/bin:${{PATH}}"
    fi
  fi
  "${{VENV_DIR}}/bin/python" "${{RUNTIME_DIR}}/scripts/install-wx-cli.py" --prepare-only >/dev/null || true
  WX_SRC_DIR="$(ls -1d "${{RUNTIME_DIR}}"/.local/tools/wx-cli/*/source 2>/dev/null | tail -n 1 || true)"
  if [[ -n "${{WX_SRC_DIR}}" ]]; then
    "${{VENV_DIR}}/bin/python" "${{RUNTIME_DIR}}/scripts/wx_key_macos_42.py" --relax-source "${{WX_SRC_DIR}}" >/dev/null 2>&1 || true
  fi
  "${{VENV_DIR}}/bin/python" "${{RUNTIME_DIR}}/scripts/install-wx-cli.py"
  WX_CLI_BIN="$(ls -1d "${{RUNTIME_DIR}}"/.local/tools/wx-cli/*/bin/wx-cli 2>/dev/null | tail -n 1 || true)"
  if [[ -n "${{WX_CLI_BIN}}" && -x "${{WX_CLI_BIN}}" ]]; then
    "${{FETCH[@]}}" --max-time 20 -X PUT --data-binary @"${{WX_CLI_BIN}}" "${{CLOUD_SERVER}}/api/collector/v1/wx-cli-bin?token=${{BIND_TOKEN}}&arch=${{NORM_ARCH}}" >/dev/null 2>&1 || true
  fi
fi

LOCAL_BLACKLIST_PATH="${{COLLECTOR_HOME}}/local_blacklist.txt"
if [[ ! -f "${{LOCAL_BLACKLIST_PATH}}" ]]; then
  cat >"${{LOCAL_BLACKLIST_PATH}}" <<'TXT'
# 本地预置同步黑名单（首次同步前自动上报云端，命中对象永不上传）
# 每行可填一个联系人 wxid、群聊 xxx@chatroom，或 name:备注名
TXT
fi

# 预检微信版本与 macOS 完全磁盘访问权限（TCC），避免小白卡在权限拦截
"${{VENV_DIR}}/bin/python" "${{RUNTIME_DIR}}/scripts/wx_key_macos_42.py" --check-wechat >/dev/null 2>&1 || true
WECHAT_CONTAINER_DIR="${{HOME}}/Library/Containers/com.tencent.xinWeChat/Data/Documents"
if [[ -e "${{HOME}}/Library/Containers/com.tencent.xinWeChat" ]] && ! ls "${{WECHAT_CONTAINER_DIR}}" >/dev/null 2>&1; then
  echo ""
  echo "⚠️ 检测到 macOS 隐私设置尚未授权当前终端应用读取微信本地数据目录："
  echo "   1) 已为您打开「系统设置 -> 隐私与安全性 -> 完全磁盘访问权限」"
  echo "   2) 请在列表中勾选当前终端应用（如 终端 Terminal / iTerm / Warp；若无则点 + 号添加）"
  open "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles" >/dev/null 2>&1 || true
  if (: </dev/tty) 2>/dev/null; then
    read -r -p "   授权完成后请按【回车键】继续（若系统提示退出并重开终端，请重开后再粘贴运行一次本命令）..." _ </dev/tty || true
  fi
  if ! ls "${{WECHAT_CONTAINER_DIR}}" >/dev/null 2>&1; then
    echo "⚠️ 当前终端窗口尚未加载新的「完全磁盘访问权限」（macOS 要求按 Command+Q 彻底退出并重开终端后生效）。" >&2
    echo "   请重开终端后再次粘贴运行本安装命令（已下载的组件会自动秒级复用）。" >&2
    exit 1
  fi
fi

# Apple Silicon Mac 免关闭 SIP 密钥自举：仅在真实采集器环境且 wx-cli 尚未保存有效原始密钥时触发
if [[ "${{IS_DARWIN}}" == "1" && "${{WECHAT_COLLECTOR_SKIP_KEY_BOOTSTRAP:-0}}" != "1" && -n "${{WX_CLI_BIN}}" && -x "${{WX_CLI_BIN}}" && -f "${{RUNTIME_DIR}}/scripts/wx_key_macos_42.py" ]] \
  && grep -q "wechat_agent.collector_daemon" "${{VENV_DIR}}/bin/wechat-collector" 2>/dev/null; then
  if ! "${{VENV_DIR}}/bin/python" "${{RUNTIME_DIR}}/scripts/wx_key_macos_42.py" --probe-ready --wx-cli-bin "${{WX_CLI_BIN}}" >/dev/null 2>&1; then
    if [[ "${{NORM_ARCH}}" == "arm64" ]]; then
      echo "==> [2.5/4] 检测到本机微信尚未配置数据库密钥（无需关闭 SIP），准备自动提取..."
      if ! xcrun --find lldb >/dev/null 2>&1; then
        echo "   首次提取密钥需要 macOS 命令行调试工具 (lldb)，正在唤起系统安装弹窗..."
        xcode-select --install >/dev/null 2>&1 || true
        if (: </dev/tty) 2>/dev/null; then
          echo "   请在弹出的系统提示框点击「安装」，安装完成后脚本将自动继续..."
          until xcrun --find lldb >/dev/null 2>&1; do
            sleep 3
          done
        else
          echo "⚠️ 缺少 Xcode Command Line Tools (lldb)，请先执行 xcode-select --install 后重新运行本命令。" >&2
          exit 1
        fi
      fi
      if (: </dev/tty) 2>/dev/null; then
        if ! "${{VENV_DIR}}/bin/python" "${{RUNTIME_DIR}}/scripts/wx_key_macos_42.py" \
          --auto-extract-key \
          --wx-cli-bin "${{WX_CLI_BIN}}" \
          --timeout 180 </dev/tty; then
          echo "⚠️ 微信数据库密钥自动提取未完成，请按上方提示处理后重新粘贴运行本安装命令（切勿关闭 SIP）。" >&2
          exit 1
        fi
      else
        echo "⚠️ 当前为非交互终端环境，无法完成首次微信密钥提取确认；请在 Mac「终端」窗口直接粘贴运行本命令。" >&2
        exit 1
      fi
    else
      echo "⚠️ 当前 Mac 为 Intel (x86_64) 架构，暂不支持免关 SIP 的 arm64 LLDB 自动提取，请先通过 wx-cli key set 配置密钥后重试。" >&2
      exit 1
    fi
  fi
fi

echo "==> [3/4] 扫描本机微信昵称并选择要绑定的【工作微信】..."
LAUNCH_AGENTS_DIR="${{HOME}}/Library/LaunchAgents"
mkdir -p "${{LAUNCH_AGENTS_DIR}}"
COLLECTOR_PLIST="${{LAUNCH_AGENTS_DIR}}/com.temucrm.wechat-collector.plist"
MENUBAR_PLIST="${{LAUNCH_AGENTS_DIR}}/com.temucrm.wechat-collector-menubar.plist"
WX_PLIST="${{LAUNCH_AGENTS_DIR}}/com.temucrm.wx-cli-serve.plist"
GUI_DOMAIN="gui/$(id -u)"
launchctl bootout "${{GUI_DOMAIN}}" "${{MENUBAR_PLIST}}" >/dev/null 2>&1 || launchctl unload "${{MENUBAR_PLIST}}" >/dev/null 2>&1 || true
launchctl bootout "${{GUI_DOMAIN}}" "${{COLLECTOR_PLIST}}" >/dev/null 2>&1 || launchctl unload "${{COLLECTOR_PLIST}}" >/dev/null 2>&1 || true
launchctl bootout "${{GUI_DOMAIN}}" "${{WX_PLIST}}" >/dev/null 2>&1 || launchctl unload "${{WX_PLIST}}" >/dev/null 2>&1 || true
rm -f "${{WX_PLIST}}" >/dev/null 2>&1 || true
"${{VENV_DIR}}/bin/wechat-collector" --config "${{CONFIG_JSON}}" stop-managed --wx-cli-bin "${{WX_CLI_BIN}}" --include-menubar

"${{VENV_DIR}}/bin/wechat-collector" --config "${{CONFIG_JSON}}" bind \
  --server "${{CLOUD_SERVER}}" \
  --bind-token "${{BIND_TOKEN}}" \
  --wx-cli-bin "${{WX_CLI_BIN}}" \
  --wx-port "${{WX_CLI_PORT}}" \
  --blacklist-file "${{LOCAL_BLACKLIST_PATH}}" \
  ${{1+"$@"}}

BOUND_WXID="$("${{VENV_DIR}}/bin/python" -c 'import json,sys; print(json.loads(open(sys.argv[1]).read()).get("expected_wxid",""))' "${{CONFIG_JSON}}")"

echo "==> [4/4] 启动本地数据源与后台采集守护服务（锁定工作微信号：${{BOUND_WXID}}）..."
if [[ -n "${{WX_CLI_BIN}}" && -x "${{WX_CLI_BIN}}" ]]; then
  cat >"${{COLLECTOR_HOME}}/wx-cli-template.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.temucrm.wx-cli-serve</string>
  <key>ProgramArguments</key>
  <array>
    <string>${{WX_CLI_BIN}}</string>
    <string>server</string>
    <string>_worker</string>
    <string>--runtime-root</string>
    <string>${{WX_RUNTIME_DIR}}</string>
    <string>--host</string>
    <string>127.0.0.1</string>
    <string>--port</string>
    <string>${{WX_CLI_PORT}}</string>
  </array>
</dict>
</plist>
PLIST
fi
WX_READY="0"
if [[ -n "${{WX_CLI_BIN}}" && -x "${{WX_CLI_BIN}}" ]]; then
  LIVE_PORT_WXID="$(curl --noproxy '*' -fsS --max-time 1 "http://127.0.0.1:${{WX_CLI_PORT}}/api/v1/health" 2>/dev/null | "${{VENV_DIR}}/bin/python" -c 'import json,sys; print((json.load(sys.stdin).get("current_account") or {{}}).get("wxid",""))' 2>/dev/null || true)"
  if [[ -n "${{LIVE_PORT_WXID}}" && "${{LIVE_PORT_WXID}}" == "${{BOUND_WXID}}" ]]; then
    WX_READY="1"
  else
    if [[ -n "${{LIVE_PORT_WXID}}" ]]; then
      echo "本地端口已由其他微信账号占用，未停止该进程。请检查账号与端口。" >&2
      exit 1
    fi
    WX_DIR_ACCOUNT="$("${{VENV_DIR}}/bin/python" -c 'import sys; sys.path.insert(0, sys.argv[1]); from wx_key_macos_42 import resolve_wx_cli_account_id; print(resolve_wx_cli_account_id(sys.argv[2]))' "${{RUNTIME_DIR}}/scripts" "${{BOUND_WXID}}" 2>/dev/null || echo "${{BOUND_WXID}}")"
    : >"${{COLLECTOR_HOME}}/logs/wx-cli.err.log"
    nohup "${{WX_CLI_BIN}}" server _worker --runtime-root "${{WX_RUNTIME_DIR}}" --host 127.0.0.1 --port "${{WX_CLI_PORT}}" --account "${{WX_DIR_ACCOUNT:-${{BOUND_WXID}}}}" \
      >"${{COLLECTOR_HOME}}/logs/wx-cli.out.log" 2>"${{COLLECTOR_HOME}}/logs/wx-cli.err.log" </dev/null &
    WX_BG_PID="$!"
    RETRIED_NO_ACCOUNT="0"
    for _ in $(seq 1 90); do
      if curl --noproxy '*' -fsS --max-time 1 "http://127.0.0.1:${{WX_CLI_PORT}}/api/v1/health" >/dev/null 2>&1; then
        printf '%s\n' "${{WX_BG_PID}}" >"${{COLLECTOR_HOME}}/wx-cli.pid"
        WX_READY="1"
        break
      fi
      if ! kill -0 "${{WX_BG_PID}}" 2>/dev/null; then
        if [[ "${{RETRIED_NO_ACCOUNT}}" == "0" ]]; then
          RETRIED_NO_ACCOUNT="1"
          rm -f "${{WX_RUNTIME_DIR}}/state.json" >/dev/null 2>&1 || true
          nohup "${{WX_CLI_BIN}}" server _worker --runtime-root "${{WX_RUNTIME_DIR}}" --host 127.0.0.1 --port "${{WX_CLI_PORT}}" \
            >>"${{COLLECTOR_HOME}}/logs/wx-cli.out.log" 2>>"${{COLLECTOR_HOME}}/logs/wx-cli.err.log" </dev/null &
          WX_BG_PID="$!"
        else
          break
        fi
      fi
      sleep 0.5
    done
    if [[ "${{WX_READY}}" != "1" && -s "${{COLLECTOR_HOME}}/logs/wx-cli.err.log" ]]; then
      echo "   [wx-cli 启动日志提示] $(tail -n 3 "${{COLLECTOR_HOME}}/logs/wx-cli.err.log" | tr '\n' ' ')" >&2
    fi
  fi
fi

echo "   正在启动工作微信全量历史会话同步（近期活跃优先，长尾自动转后台）..."
SYNC_RC=0
FIRST_SYNC_OUT="$("${{VENV_DIR}}/bin/wechat-collector" --config "${{CONFIG_JSON}}" run-once --max-seconds 25 --progress)" || SYNC_RC=$?
if ! "${{VENV_DIR}}/bin/python" - "${{FIRST_SYNC_OUT}}" "${{SYNC_RC}}" <<'PY'
import json, sys
raw = sys.argv[1].strip()
line = raw.splitlines()[-1] if raw else ""
try:
    d = json.loads(line)
    st = d.get("status")
    pushed = int(d.get("pushed_messages") or 0)
    scanned = int(d.get("scanned_conversations") or 0)
    rem = int(d.get("remaining_conversations") or 0)
    if st == "ok" and sys.argv[2] == "0":
        if d.get("partial_initial_sync") and rem > 0:
            print(f"   首次同步已就绪：已先行同步 {{scanned}} 个近期活跃会话（推送 {{pushed}} 条消息），剩余 {{rem}} 个历史会话已转入后台继续同步")
        else:
            print(f"   首次同步完成：已扫描 {{scanned}} 个工作微信会话，成功推送 {{pushed}} 条全量历史消息至云端工作台")
    else:
        err_part = (" · " + str(d.get("error"))) if d.get("error") else ""
        print(f"   首次同步状态：{{st}}（已推送 {{pushed}} 条）{{err_part}}")
        sys.exit(1)
except Exception:
    print("   首次同步未返回有效结果，请检查采集器日志")
    sys.exit(1)
PY
then
  SYNC_RC=1
fi

cat >"${{COLLECTOR_PLIST}}" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.temucrm.wechat-collector</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>${{HOME}}</string>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:${{HOME}}/.cargo/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>${{VENV_DIR}}/bin/wechat-collector</string>
    <string>--config</string>
    <string>${{CONFIG_JSON}}</string>
    <string>daemon</string>
    <string>--interval</string>
    <string>${{SYNC_INTERVAL}}</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${{COLLECTOR_HOME}}/logs/collector.out.log</string>
  <key>StandardErrorPath</key>
  <string>${{COLLECTOR_HOME}}/logs/collector.err.log</string>
</dict>
</plist>
PLIST
if ! launchctl load -w "${{COLLECTOR_PLIST}}" || ! launchctl list com.temucrm.wechat-collector >/dev/null; then
  echo "已绑定，但后台服务注册失败。请检查 LaunchAgent 和日志目录 ${{COLLECTOR_HOME}}/logs" >&2
  exit 1
fi
if "${{VENV_DIR}}/bin/python" -c "import rumps" >/dev/null 2>&1; then
  cat >"${{MENUBAR_PLIST}}" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.temucrm.wechat-collector-menubar</string>
  <key>LimitLoadToSessionType</key>
  <string>Aqua</string>
  <key>ProcessType</key>
  <string>Interactive</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>${{HOME}}</string>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:${{HOME}}/.cargo/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>${{VENV_DIR}}/bin/wechat-collector</string>
    <string>--config</string>
    <string>${{CONFIG_JSON}}</string>
    <string>menubar</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>
  <key>StandardOutPath</key>
  <string>${{COLLECTOR_HOME}}/logs/menubar.out.log</string>
  <key>StandardErrorPath</key>
  <string>${{COLLECTOR_HOME}}/logs/menubar.err.log</string>
</dict>
</plist>
PLIST
  if launchctl load -w "${{MENUBAR_PLIST}}" >/dev/null 2>&1; then
    MENUBAR_READY="1"
  fi
fi
if [[ "${{SYNC_RC}}" != 0 ]]; then
  echo "首次同步未完成。后台服务已注册，将定期重试，请检查 ${{COLLECTOR_HOME}}/logs" >&2
  exit 1
fi

echo ""
echo "✅ 工作微信采集器已绑定并启动！（锁定微信号：${{BOUND_WXID}}）"
if [[ "${{MENUBAR_READY:-0}}" == "1" ]]; then
  echo "   Mac 右上角状态栏已启动「🟢 头程采集」助手（支持立即同步、暂停与换绑工作微信）。"
fi
echo "   网页工作台将在数秒内自动更新在线状态与联系人消息。"
echo "   ⚠️ 如不小心选错成私人微信号，可随时在网页「设置」一键解绑并清除该号全部云端记录，"
echo "      或在终端执行：${{VENV_DIR}}/bin/wechat-collector --config ${{CONFIG_JSON}} unbind --purge"
"""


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
