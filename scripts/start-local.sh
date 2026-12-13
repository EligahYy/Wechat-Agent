#!/usr/bin/env bash
# EU Desk (macOS 本地版) 一键联启脚本：自动拉起 wx-cli 来源服务 + EU Desk Web 工作台
# 用法示例:
#   bash scripts/start-local.sh
#   bash scripts/start-local.sh --account wxid_your_account --port 8766
#   bash scripts/start-local.sh --no-open
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

# 确保 Homebrew ffmpeg / Node / Cargo 工具在子进程 wx-cli 中始终可见（支持 WXGF 高清图与语音转码）
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.cargo/bin:$PATH"
if [[ -z "${FFMPEG_PATH:-}" ]] && command -v ffmpeg >/dev/null 2>&1; then
  export FFMPEG_PATH="$(command -v ffmpeg)"
fi

APP_HOST="127.0.0.1"
APP_PORT="8766"
OVERRIDE_ACCOUNT=""
AUTO_OPEN="1"
BACKEND_ONLY="0"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --account)
      OVERRIDE_ACCOUNT="${2:-}"
      shift 2
      ;;
    --port)
      APP_PORT="${2:-8766}"
      shift 2
      ;;
    --host)
      APP_HOST="${2:-127.0.0.1}"
      shift 2
      ;;
    --no-open)
      AUTO_OPEN="0"
      shift
      ;;
    --backend-only)
      BACKEND_ONLY="1"
      shift
      ;;
    -h|--help)
      echo "用法: bash scripts/start-local.sh [--account wxid_xxx] [--port 8766] [--no-open] [--backend-only]"
      exit 0
      ;;
    *)
      echo "[启动失败] 未知参数: $1" >&2
      exit 1
      ;;
  esac
done

VENV_PY="$PROJECT_ROOT/.venv/bin/python"
if [[ ! -x "$VENV_PY" ]]; then
  echo "[启动失败] 尚未完成环境初始化，请先执行: bash scripts/deploy-local.sh --account wxid_your_account" >&2
  exit 1
fi

if [[ -n "$OVERRIDE_ACCOUNT" ]]; then
  "$VENV_PY" "$PROJECT_ROOT/scripts/deploy-local.py" \
    --account "$OVERRIDE_ACCOUNT" --overwrite-account --skip-wx-cli --skip-frontend >/dev/null
fi

# 读取 .local/config/source.json 中的 base_url 与 expected_account_id
SOURCE_INFO="$("$VENV_PY" - <<'PY'
import json
from pathlib import Path
from urllib.parse import urlparse

cfg = Path(".local/config/source.json")
base_url = "http://127.0.0.1:9100"
account = ""
if cfg.is_file():
    data = json.loads(cfg.read_text(encoding="utf-8"))
    base_url = data.get("base_url") or base_url
    account = data.get("expected_account_id") or ""
parsed = urlparse(base_url)
host = parsed.hostname or "127.0.0.1"
port = parsed.port or 9100
print(f"{base_url}|{host}|{port}|{account}")
PY
)"

IFS='|' read -r WX_BASE_URL WX_HOST WX_PORT WX_ACCOUNT <<< "$SOURCE_INFO"

NEED_FE_BUILD="0"
if [[ ! -f "$PROJECT_ROOT/frontend/dist/index.html" ]]; then
  NEED_FE_BUILD="1"
elif [[ -n "$(find "$PROJECT_ROOT/frontend/src" "$PROJECT_ROOT/frontend/index.html" "$PROJECT_ROOT/frontend/package.json" -newer "$PROJECT_ROOT/frontend/dist/index.html" -print -quit 2>/dev/null)" ]]; then
  NEED_FE_BUILD="1"
fi

if [[ "$NEED_FE_BUILD" == "1" ]]; then
  echo "==> 检测到前端源码更新或首次启动，正在自动构建前端生产静态包…"
  npm --prefix "$PROJECT_ROOT/frontend" run build
fi

# 启动前幂等校验并平滑升级本地 SQLite 数据库至最新 Schema
DB_STATUS="$("$VENV_PY" - <<'PY'
import sys
from contextlib import closing
from pathlib import Path
sys.path.insert(0, str(Path("src").resolve()))
from wechat_agent.config import Settings
from wechat_agent.storage.db import SCHEMA_VERSION, migrate, open_db
settings = Settings.load()
db_path = settings.data_dir / "archive.sqlite3"
with closing(open_db(db_path)) as conn:
    migrate(conn)
print(f"Schema {SCHEMA_VERSION} ({db_path})")
PY
)"
echo "==> 本地数据库就绪: $DB_STATUS"

WX_PID=""
APP_PID=""

cleanup() {
  local code=$?
  trap - EXIT INT TERM
  if [[ -n "$APP_PID" ]] && kill -0 "$APP_PID" 2>/dev/null; then
    kill "$APP_PID" 2>/dev/null || true
    wait "$APP_PID" 2>/dev/null || true
  fi
  if [[ -n "$WX_PID" ]] && kill -0 "$WX_PID" 2>/dev/null; then
    echo ""
    echo "==> 正在关闭随本脚本拉起的 wx-cli 服务 (PID $WX_PID)…"
    kill "$WX_PID" 2>/dev/null || true
    wait "$WX_PID" 2>/dev/null || true
  fi
  exit "$code"
}
trap cleanup EXIT INT TERM

WX_CLI_BIN="$PROJECT_ROOT/.local/tools/wx-cli/0.7.4+wechat-agent.2/bin/wx-cli"

if [[ "$BACKEND_ONLY" == "0" ]]; then
  if curl -fsS --max-time 2 "$WX_BASE_URL/api/v1/health" >/dev/null 2>&1; then
    echo "==> 检测到本机 wx-cli 已在运行 ($WX_BASE_URL)，直接复用。"
  elif [[ -x "$WX_CLI_BIN" ]]; then
    echo "==> 正在启动本机只读 wx-cli 来源服务 ($WX_HOST:$WX_PORT)…"
    WX_ARGS=("server" "run" "--host" "$WX_HOST" "--port" "$WX_PORT")
    if [[ -n "$WX_ACCOUNT" ]]; then
      WX_ARGS+=("--account" "$WX_ACCOUNT")
    fi
    "$WX_CLI_BIN" "${WX_ARGS[@]}" &
    WX_PID="$!"
    for _ in $(seq 1 30); do
      if curl -fsS --max-time 1 "$WX_BASE_URL/api/v1/health" >/dev/null 2>&1; then
        echo "==> wx-cli 来源服务已就绪 ($WX_BASE_URL)"
        break
      fi
      if ! kill -0 "$WX_PID" 2>/dev/null; then
        echo "[提示] wx-cli 进程未能保持运行（请确认桌面微信已登录；工作台仍将以离线浏览模式启动）。" >&2
        WX_PID=""
        break
      fi
      sleep 0.5
    done
  else
    echo "[提示] 未找到 $WX_CLI_BIN，工作台将以离线归档模式启动（可运行 bash scripts/deploy-local.sh 编译）。"
  fi
fi

APP_URL="http://$APP_HOST:$APP_PORT"
echo "==> 正在启动 EU Desk v1.0.0 工作台 ($APP_URL) — 按 Ctrl+C 一键停止全部服务…"
"$VENV_PY" -m uvicorn wechat_agent.api.app:app_factory --factory \
  --host "$APP_HOST" --port "$APP_PORT" &
APP_PID="$!"

for _ in $(seq 1 30); do
  if curl -fsS --max-time 1 "$APP_URL/api/health" >/dev/null 2>&1; then
    if [[ "$AUTO_OPEN" == "1" ]] && command -v open >/dev/null 2>&1; then
      open "$APP_URL" >/dev/null 2>&1 || true
    fi
    break
  fi
  if ! kill -0 "$APP_PID" 2>/dev/null; then
    wait "$APP_PID"
  fi
  sleep 0.3
done

wait "$APP_PID"
