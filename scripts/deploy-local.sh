#!/usr/bin/env bash
# EU Desk (macOS 本地版) 一键部署安装入口脚本
# 用法示例:
#   bash scripts/deploy-local.sh --account wxid_your_account
#   bash scripts/deploy-local.sh --account wxid_your_account --run-tests
#   bash scripts/deploy-local.sh --start
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_ROOT"

# 确保 macOS Homebrew / Cargo 默认安装目录在 PATH 中
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.cargo/bin:$PATH"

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

if [[ ! -x "$PROJECT_ROOT/.venv/bin/python" ]]; then
  echo "==> 0/5 创建 Python 3.12 虚拟环境 (.venv)"
  PY_BIN="$(find_python312 || true)"
  if [[ -z "$PY_BIN" ]]; then
    echo "[部署中断] 未找到 Python 3.12（要求 >=3.12,<3.13）。请先执行: brew install python@3.12" >&2
    exit 1
  fi
  "$PY_BIN" -m venv "$PROJECT_ROOT/.venv"
fi

echo "==> 安装/校验 Python 锁定依赖与本地包"
"$PROJECT_ROOT/.venv/bin/python" -m pip install --quiet --require-hashes -r "$PROJECT_ROOT/requirements-dev.lock"
"$PROJECT_ROOT/.venv/bin/python" -m pip install --quiet --no-deps --no-build-isolation -e "$PROJECT_ROOT"

exec "$PROJECT_ROOT/.venv/bin/python" "$PROJECT_ROOT/scripts/deploy-local.py" "$@"
