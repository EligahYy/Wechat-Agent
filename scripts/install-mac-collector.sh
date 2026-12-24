#!/usr/bin/env bash
# 一键部署半托头程CRM Mac 纯文本静默采集器（兼容 macOS 微信 4.1.7+ / 4.2.x+ + LaunchAgent 开机自启）
set -euo pipefail
umask 077

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLOUD_SERVER=""
COLLECTOR_TOKEN=""
BIND_TOKEN=""
NICKNAME_FILTER=""
CA_CERT_PATH=""
LOCAL_BLACKLIST_PATH=""
WX_CLI_PORT="9100"
SYNC_INTERVAL="180"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server)
      CLOUD_SERVER="$2"
      shift 2
      ;;
    --bind-token)
      BIND_TOKEN="$2"
      shift 2
      ;;
    --nickname)
      NICKNAME_FILTER="$2"
      shift 2
      ;;
    --token)
      COLLECTOR_TOKEN="$2"
      shift 2
      ;;
    --ca-cert)
      CA_CERT_PATH="$2"
      shift 2
      ;;
    --blacklist-file)
      LOCAL_BLACKLIST_PATH="$2"
      shift 2
      ;;
    --wx-port)
      WX_CLI_PORT="$2"
      shift 2
      ;;
    --interval)
      SYNC_INTERVAL="$2"
      shift 2
      ;;
    *)
      echo "未知参数: $1" >&2
      echo "用法: bash scripts/install-mac-collector.sh --server https://<公网IP> --token <采集令牌> [--ca-cert /path/to/collector-ca.crt] [--blacklist-file /path/to/local_blacklist.txt]" >&2
      exit 2
      ;;
  esac
done

if [[ -z "$CLOUD_SERVER" || ( -z "$COLLECTOR_TOKEN" && -z "$BIND_TOKEN" ) ]]; then
  echo "错误：必须提供 --server 以及 --bind-token（登录后自助一键绑定）或 --token" >&2
  exit 2
fi

echo "==> [1/5] 检查 macOS 微信版本兼容性 (支持 4.1.7+ ~ 4.2.x+)..."
PYTHON_BIN=""
HAS_XCODE_CLT="0"
if xcode-select -p >/dev/null 2>&1; then
  HAS_XCODE_CLT="1"
fi
for cand in \
  "$HOME/.wechat-agent-collector/python/bin/python3" \
  /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 \
  /opt/homebrew/bin/python3.13 /usr/local/bin/python3.13 /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
  /opt/homebrew/bin/python3.11 /usr/local/bin/python3.11 /Library/Frameworks/Python.framework/Versions/3.11/bin/python3 \
  python3.12 python3.13 python3.11 python3; do
  if command -v "$cand" >/dev/null 2>&1; then
    RESOLVED_PY="$(command -v "$cand")"
    if [[ "$(uname -s)" == "Darwin" && "$RESOLVED_PY" == "/usr/bin/python3" && "$HAS_XCODE_CLT" != "1" ]]; then
      continue
    fi
    if "$RESOLVED_PY" -c 'import sys; raise SystemExit(0 if (3, 11) <= sys.version_info[:2] < (3, 14) else 1)' 2>/dev/null; then
      PYTHON_BIN="$RESOLVED_PY"
      break
    fi
  fi
done
if [[ -z "$PYTHON_BIN" ]]; then
  echo "未检测到 Python 3.11 ~ 3.13（推荐直接复制网页「设置」中的一键安装命令自动下载独立运行包，或安装 https://www.python.org/ftp/python/3.12.8/python-3.12.8-macos11.pkg）" >&2
  exit 1
fi

"$PYTHON_BIN" "$ROOT_DIR/scripts/wx_key_macos_42.py" --check-wechat || {
  echo "警告：请确认已安装官网版 macOS 微信 4.1.7+ 或 4.2.x+，并在微信「设置 -> 通用」关闭自动更新。" >&2
}

echo "==> [2/5] 准备本地只读数据源 wx-cli 与 Python 采集运行环境..."
EXISTING_WX_CLI="$(ls -1d \
  "${ROOT_DIR}"/.local/tools/wx-cli/*/bin/wx-cli \
  "${HOME}"/.wechat-agent-collector/runtime/.local/tools/wx-cli/*/bin/wx-cli 2>/dev/null | sort -V | tail -n 1 || true)"
if [[ -n "${EXISTING_WX_CLI}" && -x "${EXISTING_WX_CLI}" ]]; then
  echo "   已复用本机现有 wx-cli 组件 (${EXISTING_WX_CLI})"
else
  bash "${ROOT_DIR}/scripts/install-wx-cli.sh"
fi
VENV_DIR="${ROOT_DIR}/.venv"
if [[ ! -x "${VENV_DIR}/bin/python" ]]; then
  "${PYTHON_BIN}" -m venv "${VENV_DIR}"
fi
"${VENV_DIR}/bin/pip" install --disable-pip-version-check --timeout 8 -q -e "${ROOT_DIR}" -i https://pypi.tuna.tsinghua.edu.cn/simple \
  || "${VENV_DIR}/bin/pip" install --disable-pip-version-check --timeout 10 -q -e "${ROOT_DIR}" -i https://mirrors.aliyun.com/pypi/simple/ \
  || "${VENV_DIR}/bin/pip" install --disable-pip-version-check -e "${ROOT_DIR}"

COLLECTOR_HOME="$HOME/.wechat-agent-collector"
mkdir -p "$COLLECTOR_HOME/logs"
chmod 700 "$COLLECTOR_HOME"

if [[ -z "$LOCAL_BLACKLIST_PATH" ]]; then
  LOCAL_BLACKLIST_PATH="$COLLECTOR_HOME/local_blacklist.txt"
  if [[ ! -f "$LOCAL_BLACKLIST_PATH" ]]; then
    cat >"$LOCAL_BLACKLIST_PATH" <<'TXT'
# 本地预置同步黑名单（首次同步前自动上报云端，命中对象永不上传）
# 每行可填一个联系人 wxid、群聊 xxx@chatroom，或 name:备注名
TXT
  fi
fi

if [[ -z "$CA_CERT_PATH" && -f "$COLLECTOR_HOME/collector-ca.crt" ]]; then
  CA_CERT_PATH="$COLLECTOR_HOME/collector-ca.crt"
elif [[ -n "$CA_CERT_PATH" && ! "$CA_CERT_PATH" -ef "$COLLECTOR_HOME/collector-ca.crt" ]]; then
  cp "$CA_CERT_PATH" "$COLLECTOR_HOME/collector-ca.crt"
  CA_CERT_PATH="$COLLECTOR_HOME/collector-ca.crt"
fi

CONFIG_JSON="$COLLECTOR_HOME/config.json"
WX_CLI_BIN="$(ls -1d \
  "${ROOT_DIR}"/.local/tools/wx-cli/*/bin/wx-cli \
  "${HOME}"/.wechat-agent-collector/runtime/.local/tools/wx-cli/*/bin/wx-cli 2>/dev/null | sort -V | tail -n 1 || true)"
if [[ -z "${WX_CLI_BIN}" ]] && command -v wx-cli >/dev/null 2>&1; then
  WX_CLI_BIN="$(command -v wx-cli)"
fi
BOUND_WXID=""

WECHAT_CONTAINER_DIR="${HOME}/Library/Containers/com.tencent.xinWeChat/Data/Documents"
if [[ "$(uname -s)" == "Darwin" && -e "${HOME}/Library/Containers/com.tencent.xinWeChat" ]] && ! ls "${WECHAT_CONTAINER_DIR}" >/dev/null 2>&1; then
  echo ""
  echo "⚠️ 检测到 macOS 隐私设置尚未授权当前终端应用读取微信本地数据目录："
  echo "   1) 已为您打开「系统设置 -> 隐私与安全性 -> 完全磁盘访问权限」"
  echo "   2) 请在列表中勾选当前终端应用（如 终端 Terminal / iTerm / Warp；若无则点 + 号添加）"
  open "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles" >/dev/null 2>&1 || true
  if (: </dev/tty) 2>/dev/null; then
    read -r -p "   授权完成后请按【回车键】继续（若系统提示退出并重开终端，请重开后再运行本脚本）..." _ </dev/tty || true
  fi
  if ! ls "${WECHAT_CONTAINER_DIR}" >/dev/null 2>&1; then
    echo "⚠️ 当前终端窗口尚未加载新的「完全磁盘访问权限」，请按 Command+Q 彻底退出并重开终端后重试。" >&2
    exit 1
  fi
fi

if [[ "$(uname -s)" == "Darwin" && "${WECHAT_COLLECTOR_SKIP_KEY_BOOTSTRAP:-0}" != "1" && -n "${WX_CLI_BIN}" && -x "${WX_CLI_BIN}" && -f "${ROOT_DIR}/scripts/wx_key_macos_42.py" ]]; then
  if ! "${VENV_DIR}/bin/python" "${ROOT_DIR}/scripts/wx_key_macos_42.py" --probe-ready --wx-cli-bin "${WX_CLI_BIN}" >/dev/null 2>&1; then
    if [[ "$(uname -m)" == "arm64" ]]; then
      echo "==> [2.5/5] 检测到本机微信尚未配置数据库密钥（无需关闭 SIP），准备自动提取..."
      if ! xcrun --find lldb >/dev/null 2>&1; then
        echo "   首次提取密钥需要 macOS 命令行调试工具 (lldb)，正在唤起系统安装弹窗..."
        xcode-select --install >/dev/null 2>&1 || true
        if (: </dev/tty) 2>/dev/null; then
          echo "   请在弹出的系统提示框点击「安装」，安装完成后脚本将自动继续..."
          until xcrun --find lldb >/dev/null 2>&1; do
            sleep 3
          done
        else
          echo "⚠️ 缺少 Xcode Command Line Tools (lldb)，请先执行 xcode-select --install 后重试。" >&2
          exit 1
        fi
      fi
      if (: </dev/tty) 2>/dev/null; then
        if ! "${VENV_DIR}/bin/python" "${ROOT_DIR}/scripts/wx_key_macos_42.py" \
          --auto-extract-key \
          --wx-cli-bin "${WX_CLI_BIN}" \
          --timeout 180 </dev/tty; then
          echo "⚠️ 微信数据库密钥自动提取未完成，请按上方提示处理后重试（切勿关闭 SIP）。" >&2
          exit 1
        fi
      else
        echo "⚠️ 当前为非交互终端环境，无法完成首次微信密钥提取确认；请在 Mac「终端」窗口直接运行。" >&2
        exit 1
      fi
    else
      echo "⚠️ 当前 Mac 为 Intel (x86_64) 架构，暂不支持免关 SIP 的 arm64 LLDB 自动提取，请先通过 wx-cli key set 配置密钥后重试。" >&2
      exit 1
    fi
  fi
fi

if [[ -n "$BIND_TOKEN" ]]; then
  echo "==> [3/5] 按微信昵称选择要绑定的工作微信并自动关联云端账号..."
  launchctl unload "$HOME/Library/LaunchAgents/com.temucrm.wechat-collector-menubar.plist" >/dev/null 2>&1 || true
  launchctl unload "$HOME/Library/LaunchAgents/com.temucrm.wechat-collector.plist" >/dev/null 2>&1 || true
  launchctl unload "$HOME/Library/LaunchAgents/com.temucrm.wx-cli-serve.plist" >/dev/null 2>&1 || true
  "$VENV_DIR/bin/wechat-collector" --config "$CONFIG_JSON" stop-managed --wx-cli-bin "$WX_CLI_BIN" --include-menubar
  BIND_ARGS=(--server "$CLOUD_SERVER" --bind-token "$BIND_TOKEN" --wx-port "$WX_CLI_PORT" --blacklist-file "$LOCAL_BLACKLIST_PATH")
  if [[ -n "$WX_CLI_BIN" ]]; then
    BIND_ARGS+=(--wx-cli-bin "$WX_CLI_BIN")
  fi
  if [[ -n "$NICKNAME_FILTER" ]]; then
    BIND_ARGS+=(--nickname "$NICKNAME_FILTER")
  fi
  if [[ -n "$CA_CERT_PATH" ]]; then
    BIND_ARGS+=(--ca-cert "$CA_CERT_PATH")
  fi
  "$VENV_DIR/bin/wechat-collector" --config "$CONFIG_JSON" bind "${BIND_ARGS[@]}"
  BOUND_WXID="$("$VENV_DIR/bin/python" -c 'import json,sys; print(json.loads(open(sys.argv[1]).read()).get("expected_wxid",""))' "$CONFIG_JSON")"
else
  echo "==> [3/5] 写入加密权限配置文件 $COLLECTOR_HOME/config.json ..."
  "$VENV_DIR/bin/python" - "$CONFIG_JSON" "$CLOUD_SERVER" "$COLLECTOR_TOKEN" "$WX_CLI_PORT" "$CA_CERT_PATH" "$LOCAL_BLACKLIST_PATH" <<'PY'
import hashlib
import json
from pathlib import Path
import sys

cfg_path = Path(sys.argv[1])
scope = hashlib.sha256(json.dumps(sys.argv[2:4]).encode()).hexdigest()[:32]
payload = {
    "cloud_base_url": sys.argv[2].rstrip("/"),
    "collector_token": sys.argv[3],
    "wx_cli_base_url": f"http://127.0.0.1:{sys.argv[4]}",
    "ca_cert_path": sys.argv[5],
    "local_blacklist_path": sys.argv[6],
    "state_db_path": str(cfg_path.parent / f"collector_state_{scope}.sqlite3"),
    "initial_lookback_days": 0,
}
cfg_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
cfg_path.chmod(0o600)
PY
fi

echo "==> [4/5] 注册 macOS LaunchAgent 后台守护服务..."
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
mkdir -p "$LAUNCH_AGENTS_DIR" "$COLLECTOR_HOME/wx-runtime"

WX_PLIST="$LAUNCH_AGENTS_DIR/com.temucrm.wx-cli-serve.plist"
WX_ACCOUNT_XML=""
if [[ -n "${BOUND_WXID}" ]]; then
  WX_DIR_ACCOUNT="$("${VENV_DIR}/bin/python" -c 'import sys; sys.path.insert(0, sys.argv[1]); from wx_key_macos_42 import resolve_wx_cli_account_id; print(resolve_wx_cli_account_id(sys.argv[2]))' "${ROOT_DIR}/scripts" "${BOUND_WXID}" 2>/dev/null || echo "${BOUND_WXID}")"
  WX_ACCOUNT_XML="    <string>--account</string>
    <string>${WX_DIR_ACCOUNT:-${BOUND_WXID}}</string>"
fi
if [[ -n "$WX_CLI_BIN" && -x "$WX_CLI_BIN" ]]; then
  cat >"$WX_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.temucrm.wx-cli-serve</string>
  <key>ProgramArguments</key>
  <array>
    <string>${WX_CLI_BIN}</string>
    <string>server</string>
    <string>_worker</string>
    <string>--runtime-root</string>
    <string>${COLLECTOR_HOME}/wx-runtime</string>
    <string>--host</string>
    <string>127.0.0.1</string>
    <string>--port</string>
    <string>${WX_CLI_PORT}</string>
${WX_ACCOUNT_XML}
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${COLLECTOR_HOME}/logs/wx-cli.out.log</string>
  <key>StandardErrorPath</key>
  <string>${COLLECTOR_HOME}/logs/wx-cli.err.log</string>
</dict>
</plist>
PLIST
fi

COLLECTOR_PLIST="$LAUNCH_AGENTS_DIR/com.temucrm.wechat-collector.plist"
cat >"$COLLECTOR_PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.temucrm.wechat-collector</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>${HOME}</string>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:${HOME}/.cargo/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>${VENV_DIR}/bin/wechat-collector</string>
    <string>--config</string>
    <string>${CONFIG_JSON}</string>
    <string>daemon</string>
    <string>--interval</string>
    <string>${SYNC_INTERVAL}</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${COLLECTOR_HOME}/logs/collector.out.log</string>
  <key>StandardErrorPath</key>
  <string>${COLLECTOR_HOME}/logs/collector.err.log</string>
</dict>
</plist>
PLIST

if command -v launchctl >/dev/null 2>&1; then
  launchctl unload "$COLLECTOR_PLIST" >/dev/null 2>&1 || true
  if [[ -f "$WX_PLIST" ]]; then
    launchctl unload "$WX_PLIST" >/dev/null 2>&1 || true
    launchctl load -w "$WX_PLIST"
    for _ in $(seq 1 90); do
      if curl --noproxy '*' -fsS --max-time 1 "http://127.0.0.1:${WX_CLI_PORT}/api/v1/health" >/dev/null 2>&1; then
        break
      fi
      sleep 0.5
    done
  fi
fi

echo "==> [5/5] 执行首次连通性与全量历史会话同步..."
sync_rc=0
"$VENV_DIR/bin/wechat-collector" --config "$CONFIG_JSON" run-once --max-seconds 25 --progress || sync_rc=$?
if ! launchctl load -w "$COLLECTOR_PLIST" || ! launchctl list com.temucrm.wechat-collector >/dev/null; then
  echo "后台服务注册失败，请检查 LaunchAgent" >&2
  exit 1
fi
MENUBAR_PLIST="$LAUNCH_AGENTS_DIR/com.temucrm.wechat-collector-menubar.plist"
if "$VENV_DIR/bin/python" -c "import rumps" >/dev/null 2>&1; then
  launchctl unload "$MENUBAR_PLIST" >/dev/null 2>&1 || true
  cat >"$MENUBAR_PLIST" <<PLIST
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
    <string>${HOME}</string>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:${HOME}/.cargo/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>ProgramArguments</key>
  <array>
    <string>${VENV_DIR}/bin/wechat-collector</string>
    <string>--config</string>
    <string>${CONFIG_JSON}</string>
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
  <string>${COLLECTOR_HOME}/logs/menubar.out.log</string>
  <key>StandardErrorPath</key>
  <string>${COLLECTOR_HOME}/logs/menubar.err.log</string>
</dict>
</plist>
PLIST
  launchctl load -w "$MENUBAR_PLIST" >/dev/null 2>&1 || true
fi
if [[ "$sync_rc" != 0 ]]; then
  echo "首次同步未完成，后台将定期重试，请查看 $COLLECTOR_HOME/logs" >&2
  exit 1
fi
echo "部署完成！后台采集日志位于: $COLLECTOR_HOME/logs/collector.out.log"
