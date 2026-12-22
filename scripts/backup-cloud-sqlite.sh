#!/usr/bin/env bash
# 云端 SQLite WAL 在线热备脚本（优先调用 sqlite3 .backup，无 sqlite3 CLI 时自动回退至 Python sqlite3.Connection.backup C API）
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB_PATH="$ROOT_DIR/.cloud-data/crm/archive.sqlite3"
OUT_DIR="$ROOT_DIR/.cloud-data/backups"
RETAIN_DAYS="14"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --db)
      DB_PATH="$2"
      shift 2
      ;;
    --out-dir)
      OUT_DIR="$2"
      shift 2
      ;;
    --retain-days)
      RETAIN_DAYS="$2"
      shift 2
      ;;
    *)
      echo "未知参数: $1" >&2
      exit 2
      ;;
  esac
done

if [[ ! -f "$DB_PATH" ]]; then
  echo "未找到 SQLite 数据库文件: $DB_PATH" >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
RAW_SNAP="$OUT_DIR/archive-${STAMP}.sqlite3"

if command -v sqlite3 >/dev/null 2>&1; then
  sqlite3 "$DB_PATH" ".timeout 15000" ".backup '$RAW_SNAP'"
else
  python3 - "$DB_PATH" "$RAW_SNAP" <<'PY'
import sqlite3
import sys

src = sqlite3.connect(sys.argv[1], timeout=15.0)
dst = sqlite3.connect(sys.argv[2])
try:
    with dst:
        src.backup(dst)
finally:
    dst.close()
    src.close()
PY
fi

gzip -9 "$RAW_SNAP"

find "$OUT_DIR" -name "archive-*.sqlite3.gz" -type f -mtime +"$RETAIN_DAYS" -delete
echo "SQLite 热备完成: ${RAW_SNAP}.gz"
