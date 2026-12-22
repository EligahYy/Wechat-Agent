"""Collector HTTP endpoints (`/api/collector/v1/heartbeat`, `/api/collector/v1/push`)."""
from __future__ import annotations

from contextlib import closing
import gzip
import json
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..cloud.ingest import (
    CollectorAccountMismatchError,
    CollectorPushBatch,
    authenticate_collector_token,
    ingest_collector_batch,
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


async def _read_json_or_gzip(request: Request) -> dict[str, Any]:
    raw_bytes = await request.body()
    encoding = (request.headers.get("Content-Encoding") or "").lower()
    if encoding == "gzip":
        raw_bytes = gzip.decompress(raw_bytes)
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


@router.post("/api/collector/v1/push")
async def collector_push(request: Request):
    col = _require_collector(request)
    wxid = str(col["collector_wxid"])
    raw_dict = await _read_json_or_gzip(request)
    batch = CollectorPushBatch.model_validate(raw_dict)

    with closing(open_existing_db(request.app.state.database_path)) as conn:
        try:
            result = ingest_collector_batch(conn, wxid, batch)
        except CollectorAccountMismatchError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "code": "collector_account_mismatch",
                    "message": f"本机当前登录微信 ({exc.actual_wxid}) 与采集器绑定工作微信 ({exc.expected_wxid}) 不一致，已拒绝入库",
                    "details": {"expected_wxid": exc.expected_wxid, "actual_wxid": exc.actual_wxid},
                },
            )

    if result.get("inserted_messages", 0) > 0 and getattr(getattr(request.app.state, "services", None), "auto_run", True):
        try:
            from ..v2.rolling_engine import seed_offline_company_signals

            with closing(open_existing_db(request.app.state.database_path)) as conn:
                seed_offline_company_signals(conn, CLOUD_SHARED_ACCOUNT_ID)
        except Exception:
            pass
        if getattr(request.app.state, "auto_pipeline", None) is not None:
            request.app.state.auto_pipeline.trigger_tick(CLOUD_SHARED_ACCOUNT_ID, force=True, manual=False)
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


def _resolve_public_origin_for_collector(request: Request) -> str:
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    fwd_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    if fwd_proto and fwd_host:
        return f"{fwd_proto}://{fwd_host}".rstrip("/")
    return str(request.base_url).rstrip("/")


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
    from ..cloud.ingest import claim_collector_by_bind_token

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


def _render_self_service_install_script(server_origin: str, bind_token: str, user_display_name: str) -> str:
    import shlex

    quoted_origin = shlex.quote(server_origin)
    quoted_token = shlex.quote(bind_token)
    quoted_name = shlex.quote(user_display_name)
    return f"""#!/usr/bin/env bash
# 半托头程CRM Mac 工作微信采集器一键自引导安装脚本（兼容 macOS Bash 3.2 · 免 git clone · 按昵称选号）
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:${{HOME}}/.cargo/bin:${{PATH}}"
CLOUD_SERVER={quoted_origin}
BIND_TOKEN={quoted_token}
USER_DISPLAY_NAME={quoted_name}
COLLECTOR_HOME="${{HOME}}/.wechat-agent-collector"
RUNTIME_DIR="${{COLLECTOR_HOME}}/runtime"
VENV_DIR="${{COLLECTOR_HOME}}/venv"
CONFIG_JSON="${{COLLECTOR_HOME}}/config.json"
WX_CLI_PORT="9100"
SYNC_INTERVAL="45"

echo "========================================================"
echo " 半托头程CRM · 工作微信采集器一键安装（当前账号：${{USER_DISPLAY_NAME}}）"
echo "========================================================"

mkdir -p "${{COLLECTOR_HOME}}/logs" "${{RUNTIME_DIR}}"
chmod 700 "${{COLLECTOR_HOME}}"

PYTHON_BIN=""
for cand in python3.12 /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 python3.13 /opt/homebrew/bin/python3.13 python3.11 /opt/homebrew/bin/python3.11 python3; do
  if command -v "${{cand}}" >/dev/null 2>&1; then
    if "${{cand}}" -c 'import sys; raise SystemExit(0 if (3, 11) <= sys.version_info[:2] < (3, 14) else 1)' 2>/dev/null; then
      PYTHON_BIN="$(command -v "${{cand}}")"
      break
    fi
  fi
done
if [[ -z "${{PYTHON_BIN}}" && -x "$(command -v brew 2>/dev/null || true)" ]]; then
  echo "==> 正在通过 Homebrew 自动安装 Python 3.12..."
  brew install python@3.12
  for cand in /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 python3.12; do
    if command -v "${{cand}}" >/dev/null 2>&1; then
      PYTHON_BIN="$(command -v "${{cand}}")"
      break
    fi
  done
fi
if [[ -z "${{PYTHON_BIN}}" ]]; then
  echo "未检测到 Python 3.11 ~ 3.13，请先在终端执行: brew install python@3.12" >&2
  exit 1
fi

echo "==> [1/4] 从云端工作台拉取轻量采集运行包..."
curl -fsSLk "${{CLOUD_SERVER}}/api/collector/v1/bundle.tar.gz?token=${{BIND_TOKEN}}" | tar -xz -C "${{RUNTIME_DIR}}"

echo "==> [2/4] 准备本地只读运行环境与微信数据源组件 wx-cli..."
if [[ ! -x "${{VENV_DIR}}/bin/python" ]]; then
  "${{PYTHON_BIN}}" -m venv "${{VENV_DIR}}"
fi
if ! "${{VENV_DIR}}/bin/python" -c "import httpx, pydantic" >/dev/null 2>&1; then
  "${{VENV_DIR}}/bin/pip" install --disable-pip-version-check -q "httpx>=0.27,<1" "pydantic>=2,<3" \
    -i https://pypi.tuna.tsinghua.edu.cn/simple --trusted-host pypi.tuna.tsinghua.edu.cn \
    || "${{VENV_DIR}}/bin/pip" install --disable-pip-version-check -q "httpx>=0.27,<1" "pydantic>=2,<3"
fi
if [[ ! -x "${{VENV_DIR}}/bin/wechat-collector" ]]; then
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
else
  if ! command -v cargo >/dev/null 2>&1; then
    if command -v brew >/dev/null 2>&1; then
      echo "   首次安装正在通过 Homebrew 准备 Rust 编译工具..."
      brew install rust
    else
      echo "提示：本机尚未安装 Rust 编译工具链，请先执行 brew install rust 后重试。" >&2
      exit 1
    fi
  fi
  "${{VENV_DIR}}/bin/python" "${{RUNTIME_DIR}}/scripts/install-wx-cli.py" --prepare-only >/dev/null || true
  WX_SRC_DIR="$(ls -1d "${{RUNTIME_DIR}}"/.local/tools/wx-cli/*/source 2>/dev/null | tail -n 1 || true)"
  if [[ -n "${{WX_SRC_DIR}}" ]]; then
    "${{VENV_DIR}}/bin/python" "${{RUNTIME_DIR}}/scripts/wx_key_macos_42.py" --relax-source "${{WX_SRC_DIR}}" >/dev/null || true
  fi
  "${{VENV_DIR}}/bin/python" "${{RUNTIME_DIR}}/scripts/install-wx-cli.py"
  WX_CLI_BIN="$(ls -1d "${{RUNTIME_DIR}}"/.local/tools/wx-cli/*/bin/wx-cli 2>/dev/null | tail -n 1 || true)"
fi

LOCAL_BLACKLIST_PATH="${{COLLECTOR_HOME}}/local_blacklist.txt"
if [[ ! -f "${{LOCAL_BLACKLIST_PATH}}" ]]; then
  cat >"${{LOCAL_BLACKLIST_PATH}}" <<'TXT'
# 本地预置同步黑名单（首次同步前自动上报云端，命中对象永不上传）
# 每行可填一个联系人 wxid、群聊 xxx@chatroom，或 name:备注名
TXT
fi

echo "==> [3/4] 扫描本机微信昵称并选择要绑定的【工作微信】..."
LAUNCH_AGENTS_DIR="${{HOME}}/Library/LaunchAgents"
COLLECTOR_PLIST="${{LAUNCH_AGENTS_DIR}}/com.temucrm.wechat-collector.plist"
WX_PLIST="${{LAUNCH_AGENTS_DIR}}/com.temucrm.wx-cli-serve.plist"
launchctl unload "${{COLLECTOR_PLIST}}" >/dev/null 2>&1 || true
launchctl unload "${{WX_PLIST}}" >/dev/null 2>&1 || true
if [[ -n "${{WX_CLI_BIN}}" && -x "${{WX_CLI_BIN}}" ]]; then
  "${{WX_CLI_BIN}}" server stop >/dev/null 2>&1 || true
fi
"${{VENV_DIR}}/bin/wechat-collector" --config "${{CONFIG_JSON}}" bind \
  --server "${{CLOUD_SERVER}}" \
  --bind-token "${{BIND_TOKEN}}" \
  --wx-cli-bin "${{WX_CLI_BIN}}" \
  --wx-port "${{WX_CLI_PORT}}" \
  --blacklist-file "${{LOCAL_BLACKLIST_PATH}}" \
  ${{1+"$@"}}

BOUND_WXID="$("${{VENV_DIR}}/bin/python" -c 'import json,sys; print(json.loads(open(sys.argv[1]).read()).get("expected_wxid",""))' "${{CONFIG_JSON}}")"

echo "==> [4/4] 启动本地数据源与后台采集守护服务（锁定工作微信号：${{BOUND_WXID}}）..."
LAUNCH_AGENTS_DIR="${{HOME}}/Library/LaunchAgents"
mkdir -p "${{LAUNCH_AGENTS_DIR}}"
COLLECTOR_PLIST="${{LAUNCH_AGENTS_DIR}}/com.temucrm.wechat-collector.plist"
launchctl unload "${{COLLECTOR_PLIST}}" >/dev/null 2>&1 || true

WX_PLIST="${{LAUNCH_AGENTS_DIR}}/com.temucrm.wx-cli-serve.plist"
if [[ -n "${{WX_CLI_BIN}}" && -x "${{WX_CLI_BIN}}" ]]; then
  cat >"${{WX_PLIST}}" <<PLIST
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
    <string>run</string>
    <string>--host</string>
    <string>127.0.0.1</string>
    <string>--port</string>
    <string>${{WX_CLI_PORT}}</string>
    <string>--account</string>
    <string>${{BOUND_WXID}}</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${{COLLECTOR_HOME}}/logs/wx-cli.out.log</string>
  <key>StandardErrorPath</key>
  <string>${{COLLECTOR_HOME}}/logs/wx-cli.err.log</string>
</dict>
</plist>
PLIST
  launchctl unload "${{WX_PLIST}}" >/dev/null 2>&1 || true
  launchctl load -w "${{WX_PLIST}}" || true
  for _ in $(seq 1 30); do
    if curl --noproxy '*' -fsS --max-time 1 "http://127.0.0.1:${{WX_CLI_PORT}}/api/v1/health" >/dev/null 2>&1; then
      break
    fi
    sleep 0.5
  done
fi

echo "   正在执行首次近 30 天工作微信会话增量同步..."
FIRST_SYNC_OUT="$("${{VENV_DIR}}/bin/wechat-collector" --config "${{CONFIG_JSON}}" run-once 2>&1 || true)"
if [[ -n "${{FIRST_SYNC_OUT}}" ]]; then
  echo "   首次同步结果：${{FIRST_SYNC_OUT}}"
fi

cat >"${{COLLECTOR_PLIST}}" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.temucrm.wechat-collector</string>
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
launchctl load -w "${{COLLECTOR_PLIST}}" || true

echo ""
echo "✅ 工作微信采集器已绑定并启动！（锁定微信号：${{BOUND_WXID}}）"
echo "   网页工作台将在数秒内自动切换为在线状态。"
echo "   ⚠️ 如不小心选错成私人微信号，可随时在网页「设置」一键解绑并清除该号全部云端记录，"
echo "      或在终端执行：${{VENV_DIR}}/bin/wechat-collector --config ${{CONFIG_JSON}} unbind --purge"
"""

@router.get("/api/collector/v1/install.sh")
def collector_download_install_sh(request: Request, token: str):
    from fastapi.responses import PlainTextResponse

    user_info = _require_valid_bind_token(request, token)
    origin = _resolve_public_origin_for_collector(request)
    script = _render_self_service_install_script(origin, token.strip(), str(user_info.get("display_name") or user_info["username"]))
    return PlainTextResponse(content=script, media_type="text/x-shellscript; charset=utf-8")


@router.get("/api/collector/v1/install.command")
def collector_download_install_command(request: Request, token: str):
    from fastapi.responses import Response as RawResponse

    user_info = _require_valid_bind_token(request, token)
    origin = _resolve_public_origin_for_collector(request)
    body = _render_self_service_install_script(origin, token.strip(), str(user_info.get("display_name") or user_info["username"]))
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
    pkg_dir = Path(__file__).resolve().parents[1]  # .../wechat_agent
    repo_candidates = [Path(__file__).resolve().parents[3], Path("/app"), Path.cwd()]
    bundle_root = next((c for c in repo_candidates if (c / "patches/wx-cli/manifest.json").is_file()), repo_candidates[0])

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

        for script_name in ("install-wx-cli.py", "install-wx-cli.sh", "wx_key_macos_42.py", "install-mac-collector.sh"):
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
