#!/usr/bin/env bash
set -euo pipefail
project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
for py_cand in \
  "${project_root}/.venv/bin/python" \
  "${HOME}/.wechat-agent-collector/venv/bin/python" \
  "${HOME}/.wechat-agent-collector/python/bin/python3" \
  python3.12 python3.13 python3.11 python3; do
  if command -v "${py_cand}" >/dev/null 2>&1; then
    exec "$(command -v "${py_cand}")" "${project_root}/scripts/install-wx-cli.py" ${1+"$@"}
  fi
done
echo "Error: Python 3 is required to run install-wx-cli.py" >&2
exit 1
