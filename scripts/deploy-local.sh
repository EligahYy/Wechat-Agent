#!/usr/bin/env bash
# EU Desk (macOS 本地版 v1.0.1) 一键部署安装入口脚本
# 用法示例:
#   bash scripts/deploy-local.sh                           # 自动探测当前登录微信 wxid 并一键部署
#   bash scripts/deploy-local.sh --pypi-mirror tuna        # 使用清华 PyPI 镜像（保留 SHA-256 哈希防篡改校验）
#   bash scripts/deploy-local.sh --account wxid_your_id    # 显式指定要绑定的工作微信 wxid
#   bash scripts/deploy-local.sh --start                   # 部署完成后立即拉起工作台
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

# 确保 macOS Homebrew / Cargo 默认安装目录在 PATH 中
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.cargo/bin:$PATH"

PYPI_MIRROR=""
REINSTALL_DEPS="0"
FORWARD_ARGS=()

resolve_mirror_url() {
  local raw="${1:-}"
  case "$raw" in
    tuna|tsinghua)
      echo "https://pypi.tuna.tsinghua.edu.cn/simple"
      ;;
    aliyun)
      echo "https://mirrors.aliyun.com/pypi/simple/"
      ;;
    *)
      echo "$raw"
      ;;
  esac
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --pypi-mirror)
      if [[ $# -lt 2 || -z "${2:-}" ]]; then
        echo "[部署中断] --pypi-mirror 需要提供镜像名称（tuna / aliyun）或完整 URL" >&2
        exit 1
      fi
      PYPI_MIRROR="$(resolve_mirror_url "$2")"
      shift 2
      ;;
    --reinstall-deps)
      REINSTALL_DEPS="1"
      shift
      ;;
    *)
      FORWARD_ARGS+=("$1")
      shift
      ;;
  esac
done

find_python312() {
  local candidates=(
    "python3.12"
    "/opt/homebrew/bin/python3.12"
    "/usr/local/bin/python3.12"
    "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3.12"
    "python3"
  )
  for bin in "${candidates[@]}"; do
    if command -v "$bin" >/dev/null 2>&1; then
      if "$bin" -c 'import sys; raise SystemExit(0 if (3, 12) <= sys.version_info[:2] < (3, 13) else 1)' 2>/dev/null; then
        command -v "$bin"
        return 0
      fi
    fi
  done
  return 1
}

VENV_PY="$PROJECT_ROOT/.venv/bin/python"
if [[ ! -x "$VENV_PY" ]]; then
  echo "==> 0/5 创建 Python 3.12 虚拟环境 (.venv)"
  PY_BIN="$(find_python312 || true)"
  if [[ -z "$PY_BIN" ]]; then
    echo "[部署中断] 未找到 Python 3.12（要求 >=3.12,<3.13）。请先执行: brew install python@3.12" >&2
    exit 1
  fi
  "$PY_BIN" -m venv "$PROJECT_ROOT/.venv"
fi

compute_deps_stamp() {
  "$VENV_PY" - "$PROJECT_ROOT/requirements-dev.lock" "$PROJECT_ROOT/pyproject.toml" <<'PY'
import hashlib
import sys
from pathlib import Path

h = hashlib.sha256()
h.update(sys.version.encode("utf-8"))
for p in sys.argv[1:]:
    h.update(Path(p).read_bytes())
print(h.hexdigest())
PY
}

STAMP_FILE="$PROJECT_ROOT/.venv/.eu-desk-deps.sha256"
EXPECTED_STAMP="$(compute_deps_stamp)"
NEED_PIP_INSTALL="1"

if [[ "$REINSTALL_DEPS" == "0" && -f "$STAMP_FILE" ]] && [[ "$(cat "$STAMP_FILE" 2>/dev/null || true)" == "$EXPECTED_STAMP" ]]; then
  if "$VENV_PY" -c "import wechat_agent, fastapi, uvicorn, httpx, pydantic, keyring" >/dev/null 2>&1; then
    NEED_PIP_INSTALL="0"
  fi
fi

if [[ "$NEED_PIP_INSTALL" == "0" ]]; then
  echo "==> 0/5 Python 3.12 锁定依赖与本地包校验就绪（跳过重复下载）"
else
  echo "==> 0/5 安装/校验 Python 锁定依赖与本地包（首次下载约 40+ 个包，实时显示进度）"
  PIP_COMMON_ARGS=(--disable-pip-version-check --timeout 20 --retries 2)

  if [[ -n "$PYPI_MIRROR" ]]; then
    echo "  - 使用指定 PyPI 源: $PYPI_MIRROR（全程强制校验 SHA-256 哈希）"
    "$VENV_PY" -m pip install "${PIP_COMMON_ARGS[@]}" -i "$PYPI_MIRROR" --require-hashes -r "$PROJECT_ROOT/requirements-dev.lock"
  elif [[ -n "${PIP_INDEX_URL:-}" ]]; then
    echo "  - 使用环境变量 PIP_INDEX_URL: $PIP_INDEX_URL（全程强制校验 SHA-256 哈希）"
    "$VENV_PY" -m pip install "${PIP_COMMON_ARGS[@]}" --require-hashes -r "$PROJECT_ROOT/requirements-dev.lock"
  else
    if ! "$VENV_PY" -m pip install "${PIP_COMMON_ARGS[@]}" --require-hashes -r "$PROJECT_ROOT/requirements-dev.lock"; then
      FALLBACK_MIRROR="https://pypi.tuna.tsinghua.edu.cn/simple"
      echo ""
      echo "  [提示] 默认 PyPI 源连接缓慢或中断，正在自动切换清华 TUNA 镜像重试（全程保留 SHA-256 哈希严格防篡改校验）…"
      "$VENV_PY" -m pip install "${PIP_COMMON_ARGS[@]}" -i "$FALLBACK_MIRROR" --require-hashes -r "$PROJECT_ROOT/requirements-dev.lock"
    fi
  fi

  echo "  - 正在挂载本地 wechat-agent 包…"
  "$VENV_PY" -m pip install --disable-pip-version-check --no-deps --no-build-isolation -e "$PROJECT_ROOT"
  printf '%s\n' "$EXPECTED_STAMP" > "$STAMP_FILE"
fi

if [[ ${#FORWARD_ARGS[@]} -gt 0 ]]; then
  exec "$VENV_PY" "$PROJECT_ROOT/scripts/deploy-local.py" "${FORWARD_ARGS[@]}"
else
  exec "$VENV_PY" "$PROJECT_ROOT/scripts/deploy-local.py"
fi
