#!/usr/bin/env bash
# 半托头程CRM Mac 工作微信采集器唯一标准安装脚本（在线 install.sh 与本地仓库共享同一真相源 · 兼容 macOS Bash 3.2）
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:${HOME}/.cargo/bin:${PATH}"
umask 077

CLOUD_SERVER="${CLOUD_SERVER:-}"
BIND_TOKEN="${BIND_TOKEN:-}"
USER_DISPLAY_NAME="${USER_DISPLAY_NAME:-本地命令行}"
EMBEDDED_CA_B64="${PRESET_CA_B64:-}"
COLLECTOR_TOKEN=""
NICKNAME_FILTER=""
WXID_FILTER=""
CA_CERT_ARG=""
LOCAL_BLACKLIST_ARG=""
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
    --token)
      COLLECTOR_TOKEN="$2"
      shift 2
      ;;
    --nickname)
      NICKNAME_FILTER="$2"
      shift 2
      ;;
    --wxid)
      WXID_FILTER="$2"
      shift 2
      ;;
    --ca-cert)
      CA_CERT_ARG="$2"
      shift 2
      ;;
    --blacklist-file)
      LOCAL_BLACKLIST_ARG="$2"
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
      echo "用法: bash scripts/install-mac-collector.sh --server https://<公网IP:端口> --bind-token <绑定令牌> [--nickname <微信昵称>] [--ca-cert /path/to/collector-ca.crt]" >&2
      exit 2
      ;;
  esac
done

if [[ -z "${CLOUD_SERVER}" || ( -z "${BIND_TOKEN}" && -z "${COLLECTOR_TOKEN}" ) ]]; then
  echo "错误：必须提供 --server 以及 --bind-token（推荐）或 --token" >&2
  exit 2
fi

COLLECTOR_HOME="${HOME}/.wechat-agent-collector"
RUNTIME_DIR="${COLLECTOR_HOME}/runtime"
WX_RUNTIME_DIR="${COLLECTOR_HOME}/wx-runtime"
VENV_DIR="${COLLECTOR_HOME}/venv"
CONFIG_JSON="${COLLECTOR_HOME}/config.json"

echo "========================================================"
echo " 半托头程CRM · 工作微信采集器一键安装（当前账号：${USER_DISPLAY_NAME}）"
echo "========================================================"

mkdir -p "${COLLECTOR_HOME}/logs" "${RUNTIME_DIR}" "${WX_RUNTIME_DIR}"
chmod 700 "${COLLECTOR_HOME}"

SCRIPT_SOURCE="${BASH_SOURCE[0]:-}"
LOCAL_REPO_ROOT=""
if [[ -n "${SCRIPT_SOURCE}" && -f "${SCRIPT_SOURCE}" ]]; then
  CAND_REPO="$(cd "$(dirname "${SCRIPT_SOURCE}")/.." 2>/dev/null && pwd || true)"
  if [[ -n "${CAND_REPO}" && -f "${CAND_REPO}/src/wechat_agent/collector_daemon/cli.py" ]]; then
    LOCAL_REPO_ROOT="${CAND_REPO}"
  fi
fi

# Step 0: 首屏零依赖毫秒级体检（macOS 微信渠道/版本 + 完全磁盘访问权限 TCC）
IS_DARWIN="0"
if [[ "$(uname -s)" == "Darwin" ]]; then
  IS_DARWIN="1"
  FOUND_ANY_WX="0"
  STANDALONE_WX_APP=""
  for wx_cand in "/Applications/WeChat.app" "/Applications/微信.app" "${HOME}/Applications/WeChat.app" "${HOME}/Applications/微信.app"; do
    if [[ -d "${wx_cand}" ]]; then
      FOUND_ANY_WX="1"
      if [[ ! -f "${wx_cand}/Contents/_MASReceipt/receipt" ]]; then
        STANDALONE_WX_APP="${wx_cand}"
        break
      fi
    fi
  done
  if [[ "${FOUND_ANY_WX}" == "0" && ! -d "${HOME}/Library/Containers/com.tencent.xinWeChat" ]]; then
    echo "⚠️ 未检测到微信 Mac 版（/Applications/WeChat.app）。" >&2
    echo "   请先前往 https://mac.weixin.qq.com 下载安装微信官网独立版并登录工作微信后再执行本命令。" >&2
    exit 1
  fi
  if [[ "${FOUND_ANY_WX}" == "1" && -z "${STANDALONE_WX_APP}" ]]; then
    echo "⚠️ 检测到本机安装的是 Mac App Store 商店版微信，不支持采集接入。" >&2
    echo "   请前往微信官网 https://mac.weixin.qq.com 下载覆盖安装官网独立版后重试（切勿关闭 SIP，聊天记录不会丢失）。" >&2
    exit 1
  fi
  if [[ -n "${STANDALONE_WX_APP}" && -x "/usr/libexec/PlistBuddy" && -f "${STANDALONE_WX_APP}/Contents/Info.plist" ]]; then
    WX_VER_RAW="$(/usr/libexec/PlistBuddy -c "Print :CFBundleShortVersionString" "${STANDALONE_WX_APP}/Contents/Info.plist" 2>/dev/null || true)"
    if [[ -n "${WX_VER_RAW}" ]]; then
      WX_MAJ="$(printf '%s' "${WX_VER_RAW}" | awk -F. '{print $1+0}')"
      WX_MIN="$(printf '%s' "${WX_VER_RAW}" | awk -F. '{print $2+0}')"
      WX_PAT="$(printf '%s' "${WX_VER_RAW}" | awk -F. '{print $3+0}')"
      if [[ "${WX_MAJ}" -lt 4 || ( "${WX_MAJ}" -eq 4 && "${WX_MIN}" -lt 1 ) || ( "${WX_MAJ}" -eq 4 && "${WX_MIN}" -eq 1 && "${WX_PAT}" -lt 7 ) ]]; then
        echo "⚠️ 当前微信版本 (${WX_VER_RAW}) 低于 4.1.7，请先从 https://mac.weixin.qq.com 升级至 4.1.7+ / 4.2.x+ 后重试。" >&2
        exit 1
      fi
    fi
  fi

  WECHAT_CONTAINER_DIR="${HOME}/Library/Containers/com.tencent.xinWeChat/Data/Documents"
  if [[ -e "${HOME}/Library/Containers/com.tencent.xinWeChat" ]] && ! ls "${WECHAT_CONTAINER_DIR}" >/dev/null 2>&1; then
    echo ""
    echo "⚠️ 检测到 macOS 隐私设置尚未授权当前终端应用读取微信本地数据目录："
    echo "   1) 已为您打开「系统设置 -> 隐私与安全性 -> 完全磁盘访问权限」"
    echo "   2) 请在列表中勾选当前终端应用（强烈建议使用系统自带「终端 Terminal.app」；若无则点 + 号添加）"
    open "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles" >/dev/null 2>&1 || true
    if (: </dev/tty) 2>/dev/null; then
      read -r -p "   授权完成后请按【回车键】继续（若系统提示退出并重开终端，请重开后再粘贴运行一次本命令）..." _ </dev/tty || true
    fi
    if ! ls "${WECHAT_CONTAINER_DIR}" >/dev/null 2>&1; then
      echo "⚠️ 当前终端窗口尚未加载新的「完全磁盘访问权限」（macOS 要求按 Command+Q 彻底退出并重开终端后生效）。" >&2
      echo "   请重开终端后再次粘贴运行本安装命令。" >&2
      exit 1
    fi
  fi
fi

HOST_ARCH="$(uname -m)"
if [[ "${HOST_ARCH}" == "arm64" || "${HOST_ARCH}" == "aarch64" ]]; then
  NORM_ARCH="arm64"
  PBS_ARCH="aarch64"
else
  NORM_ARCH="x86_64"
  PBS_ARCH="x86_64"
fi

# CA 证书优先级：显式 --ca-cert > 服务端内嵌 PRESET_CA_B64（原子覆盖旧证书） > 本地已有 collector-ca.crt
CA_FILE="${COLLECTOR_HOME}/collector-ca.crt"
if [[ -n "${CA_CERT_ARG}" ]]; then
  if [[ ! "${CA_CERT_ARG}" -ef "${CA_FILE}" ]]; then
    cp "${CA_CERT_ARG}" "${CA_FILE}.tmp.$$"
    chmod 600 "${CA_FILE}.tmp.$$"
    mv -f "${CA_FILE}.tmp.$$" "${CA_FILE}"
  fi
elif [[ -n "${EMBEDDED_CA_B64}" ]]; then
  (printf '%s' "${EMBEDDED_CA_B64}" | base64 -d > "${CA_FILE}.tmp.$$" 2>/dev/null \
    || printf '%s' "${EMBEDDED_CA_B64}" | base64 -D > "${CA_FILE}.tmp.$$")
  chmod 600 "${CA_FILE}.tmp.$$"
  mv -f "${CA_FILE}.tmp.$$" "${CA_FILE}"
fi

FETCH=(curl -fsS)
BIND_FORWARD_ARGS=()
if [[ -f "${CA_FILE}" ]]; then
  FETCH+=(--cacert "${CA_FILE}")
  set -- --ca-cert "${CA_FILE}" ${1+"$@"}
  BIND_FORWARD_ARGS+=(--ca-cert "${CA_FILE}")
fi
if [[ -n "${NICKNAME_FILTER}" ]]; then
  BIND_FORWARD_ARGS+=(--nickname "${NICKNAME_FILTER}")
fi
if [[ -n "${WXID_FILTER}" ]]; then
  BIND_FORWARD_ARGS+=(--wxid "${WXID_FILTER}")
fi

# 零基础 Mac Python 3.11~3.13 探测（避开无 Xcode 时调用 /usr/bin/python3 触发系统弹窗）
PYTHON_BIN=""
HAS_XCODE_CLT="0"
if xcode-select -p >/dev/null 2>&1; then
  HAS_XCODE_CLT="1"
fi
for cand in \
  "${COLLECTOR_HOME}/python/bin/python3" \
  /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 \
  /opt/homebrew/bin/python3.13 /usr/local/bin/python3.13 /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
  /opt/homebrew/bin/python3.11 /usr/local/bin/python3.11 /Library/Frameworks/Python.framework/Versions/3.11/bin/python3 \
  python3.12 python3.13 python3.11 python3; do
  if command -v "${cand}" >/dev/null 2>&1; then
    RESOLVED_PY="$(command -v "${cand}")"
    if [[ "${IS_DARWIN}" == "1" && "${RESOLVED_PY}" == "/usr/bin/python3" && "${HAS_XCODE_CLT}" != "1" ]]; then
      continue
    fi
    if "${RESOLVED_PY}" -c 'import sys; raise SystemExit(0 if (3, 11) <= sys.version_info[:2] < (3, 14) else 1)' 2>/dev/null; then
      PYTHON_BIN="${RESOLVED_PY}"
      break
    fi
  fi
done
if [[ -z "${PYTHON_BIN}" && -x "$(command -v brew 2>/dev/null || true)" ]]; then
  echo "==> 正在通过 Homebrew 自动安装 Python 3.12..."
  brew install python@3.12 || true
  for cand in /opt/homebrew/bin/python3.12 /usr/local/bin/python3.12 python3.12; do
    if command -v "${cand}" >/dev/null 2>&1; then
      PYTHON_BIN="$(command -v "${cand}")"
      break
    fi
  done
fi
if [[ -z "${PYTHON_BIN}" ]]; then
  echo "==> 检测到本机无 Python 3.12 环境，正在自动下载免安装独立版 Python 3.12 (${NORM_ARCH})..."
  PBS_TAR="cpython-3.12.8%2B20241219-${PBS_ARCH}-apple-darwin-install_only_stripped.tar.gz"
  PBS_TMP="$(mktemp "${COLLECTOR_HOME}/py312.XXXXXXXX.tar.gz")"
  PBS_OK="0"
  for pbs_url in \
    "https://ghfast.top/https://github.com/astral-sh/python-build-standalone/releases/download/20241219/${PBS_TAR}" \
    "https://gh-proxy.com/https://github.com/astral-sh/python-build-standalone/releases/download/20241219/${PBS_TAR}" \
    "https://github.com/astral-sh/python-build-standalone/releases/download/20241219/${PBS_TAR}"; do
    if curl -fL --connect-timeout 6 --max-time 180 "${pbs_url}" -o "${PBS_TMP}" 2>/dev/null; then
      rm -rf "${COLLECTOR_HOME}/python"
      if tar -xzf "${PBS_TMP}" -C "${COLLECTOR_HOME}" 2>/dev/null && [[ -x "${COLLECTOR_HOME}/python/bin/python3" ]]; then
        xattr -dr com.apple.quarantine "${COLLECTOR_HOME}/python" >/dev/null 2>&1 || true
        PYTHON_BIN="${COLLECTOR_HOME}/python/bin/python3"
        PBS_OK="1"
        break
      fi
    fi
  done
  rm -f "${PBS_TMP}" >/dev/null 2>&1 || true
  if [[ "${PBS_OK}" != "1" ]]; then
    echo "未检测到 Python 3.12 且自动拉取独立运行包超时。" >&2
    echo "请直接用浏览器下载安装官方图形安装包（无需 Homebrew）：https://www.python.org/ftp/python/3.12.8/python-3.12.8-macos11.pkg" >&2
    echo "双击安装完成后，重新在终端粘贴本安装命令即可。" >&2
    exit 1
  fi
fi

echo "==> [1/4] 同步轻量采集运行包..."
BUNDLE_DIR="$(mktemp -d "${COLLECTOR_HOME}/bundle.XXXXXXXX")"
trap 'rm -rf "${BUNDLE_DIR}"' EXIT
if [[ -n "${LOCAL_REPO_ROOT}" && "${PRESET_ONLINE_MODE:-0}" != "1" ]]; then
  mkdir -p "${BUNDLE_DIR}/src"
  cp -R "${LOCAL_REPO_ROOT}/src/wechat_agent" "${BUNDLE_DIR}/src/"
  cp -R "${LOCAL_REPO_ROOT}/scripts" "${LOCAL_REPO_ROOT}/patches" "${LOCAL_REPO_ROOT}/pyproject.toml" "${BUNDLE_DIR}/"
else
  "${FETCH[@]}" "${CLOUD_SERVER}/api/collector/v1/bundle.tar.gz?token=${BIND_TOKEN}" | tar -xz -C "${BUNDLE_DIR}"
fi
test -f "${BUNDLE_DIR}/src/wechat_agent/collector_daemon/cli.py"
mkdir -p "${RUNTIME_DIR}/src"
if [[ -d "${RUNTIME_DIR}/src/wechat_agent" ]]; then
  mv "${RUNTIME_DIR}/src/wechat_agent" "${BUNDLE_DIR}/previous"
fi
if ! mv "${BUNDLE_DIR}/src/wechat_agent" "${RUNTIME_DIR}/src/"; then
  if [[ -d "${BUNDLE_DIR}/previous" ]]; then
    mv "${BUNDLE_DIR}/previous" "${RUNTIME_DIR}/src/wechat_agent"
  fi
  exit 1
fi
cp -R "${BUNDLE_DIR}/scripts" "${BUNDLE_DIR}/patches" "${BUNDLE_DIR}/pyproject.toml" "${RUNTIME_DIR}/"

echo "==> [2/4] 准备本地只读运行环境与微信数据源组件 wx-cli..."
if [[ ! -x "${VENV_DIR}/bin/python" ]] || ! "${VENV_DIR}/bin/python" -c "import sys" >/dev/null 2>&1; then
  rm -rf "${VENV_DIR}"
  "${PYTHON_BIN}" -m venv "${VENV_DIR}"
fi
if ! "${VENV_DIR}/bin/python" -c "import httpx, pydantic" >/dev/null 2>&1; then
  "${VENV_DIR}/bin/pip" install --disable-pip-version-check --timeout 5 --retries 1 -q "httpx>=0.27,<1" "pydantic>=2,<3" \
    -i https://pypi.tuna.tsinghua.edu.cn/simple \
    || "${VENV_DIR}/bin/pip" install --disable-pip-version-check --timeout 8 --retries 1 -q "httpx>=0.27,<1" "pydantic>=2,<3" \
      -i https://mirrors.aliyun.com/pypi/simple/ \
    || "${VENV_DIR}/bin/pip" install --disable-pip-version-check -q "httpx>=0.27,<1" "pydantic>=2,<3"
fi
if ! "${VENV_DIR}/bin/python" -c "import rumps" >/dev/null 2>&1; then
  "${VENV_DIR}/bin/pip" install --disable-pip-version-check --timeout 5 --retries 1 -q "rumps>=0.4.0,<1" \
    -i https://pypi.tuna.tsinghua.edu.cn/simple \
    || "${VENV_DIR}/bin/pip" install --disable-pip-version-check --timeout 8 --retries 1 -q "rumps>=0.4.0,<1" \
      -i https://mirrors.aliyun.com/pypi/simple/ \
    || "${VENV_DIR}/bin/pip" install --disable-pip-version-check -q "rumps>=0.4.0,<1" \
    || echo "   [提示] 右上角状态栏组件 rumps 未就绪，将仅运行后台静默采集守护。" >&2
fi
if [[ ! -x "${VENV_DIR}/bin/wechat-collector" ]] || grep -q "wechat_agent.collector_daemon" "${VENV_DIR}/bin/wechat-collector" 2>/dev/null; then
  cat >"${VENV_DIR}/bin/wechat-collector" <<'WRAP'
#!/usr/bin/env bash
SELF_DIR="$(cd "$(dirname "$0")/../.." && pwd)"
export PYTHONPATH="${SELF_DIR}/runtime/src:${PYTHONPATH:-}"
exec "${SELF_DIR}/venv/bin/python" -m wechat_agent.collector_daemon.cli ${1+"$@"}
WRAP
  chmod 755 "${VENV_DIR}/bin/wechat-collector"
fi

WX_CLI_BIN="$(ls -1d \
  "${RUNTIME_DIR}"/.local/tools/wx-cli/*/bin/wx-cli \
  "${LOCAL_REPO_ROOT:-/nonexistent}"/.local/tools/wx-cli/*/bin/wx-cli \
  "${PWD}"/.local/tools/wx-cli/*/bin/wx-cli \
  "${HOME}"/Codes/Wechat-Agent/.local/tools/wx-cli/*/bin/wx-cli \
  "${HOME}"/Wechat-Agent/.local/tools/wx-cli/*/bin/wx-cli \
  /opt/Wechat-Agent/.local/tools/wx-cli/*/bin/wx-cli 2>/dev/null | sort -V | tail -n 1 || true)"
if [[ -n "${WX_CLI_BIN}" && ! -x "${WX_CLI_BIN}" ]]; then
  WX_CLI_BIN=""
fi
if [[ -z "${WX_CLI_BIN}" ]] && command -v wx-cli >/dev/null 2>&1; then
  WX_CLI_BIN="$(command -v wx-cli)"
fi

if [[ -n "${WX_CLI_BIN}" && -x "${WX_CLI_BIN}" ]]; then
  echo "   已复用本机现有 wx-cli 组件 (${WX_CLI_BIN})"
  if [[ -n "${BIND_TOKEN}" ]]; then
    "${FETCH[@]}" --max-time 3 -I "${CLOUD_SERVER}/api/collector/v1/wx-cli-bin?token=${BIND_TOKEN}&arch=${NORM_ARCH}" >/dev/null 2>&1 \
      || "${FETCH[@]}" --max-time 20 -X PUT --data-binary @"${WX_CLI_BIN}" "${CLOUD_SERVER}/api/collector/v1/wx-cli-bin?token=${BIND_TOKEN}&arch=${NORM_ARCH}" >/dev/null 2>&1 \
      || true
  fi
elif [[ -n "${BIND_TOKEN}" ]]; then
  PREBUILT_DIR="${RUNTIME_DIR}/.local/tools/wx-cli/prebuilt/bin"
  PREBUILT_BIN="${PREBUILT_DIR}/wx-cli"
  mkdir -p "${PREBUILT_DIR}"
  if "${FETCH[@]}" --max-time 30 "${CLOUD_SERVER}/api/collector/v1/wx-cli-bin?token=${BIND_TOKEN}&arch=${NORM_ARCH}" -o "${PREBUILT_BIN}.tmp" 2>/dev/null; then
    mv "${PREBUILT_BIN}.tmp" "${PREBUILT_BIN}"
    chmod 755 "${PREBUILT_BIN}"
    xattr -dr com.apple.quarantine "${PREBUILT_BIN}" >/dev/null 2>&1 || true
    /usr/bin/codesign --force --sign - "${PREBUILT_BIN}" >/dev/null 2>&1 || true
    if "${PREBUILT_BIN}" --help >/dev/null 2>&1; then
      WX_CLI_BIN="${PREBUILT_BIN}"
      echo "   已从云端工作台拉取预编译 wx-cli 组件 (${NORM_ARCH}，免本地编译)"
    else
      rm -f "${PREBUILT_BIN}"
    fi
  else
    rm -f "${PREBUILT_BIN}.tmp" >/dev/null 2>&1 || true
  fi
fi

if [[ -z "${WX_CLI_BIN}" || ! -x "${WX_CLI_BIN}" ]]; then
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
      export PATH="${HOME}/.cargo/bin:${PATH}"
    fi
  fi
  "${VENV_DIR}/bin/python" "${RUNTIME_DIR}/scripts/install-wx-cli.py" --relax-wechat-42
  WX_CLI_BIN="$(ls -1d "${RUNTIME_DIR}"/.local/tools/wx-cli/*/bin/wx-cli 2>/dev/null | tail -n 1 || true)"
  if [[ -n "${WX_CLI_BIN}" && -x "${WX_CLI_BIN}" && -n "${BIND_TOKEN}" ]]; then
    "${FETCH[@]}" --max-time 20 -X PUT --data-binary @"${WX_CLI_BIN}" "${CLOUD_SERVER}/api/collector/v1/wx-cli-bin?token=${BIND_TOKEN}&arch=${NORM_ARCH}" >/dev/null 2>&1 || true
  fi
fi

LOCAL_BLACKLIST_PATH="${LOCAL_BLACKLIST_ARG:-${COLLECTOR_HOME}/local_blacklist.txt}"
if [[ ! -f "${LOCAL_BLACKLIST_PATH}" ]]; then
  cat >"${LOCAL_BLACKLIST_PATH}" <<'TXT'
# 本地预置同步黑名单（首次同步前自动上报云端，命中对象永不上传）
# 每行可填一个联系人 wxid、群聊 xxx@chatroom，或 name:备注名
TXT
fi

# 免关闭 SIP 密钥自举（同时支持 Apple Silicon arm64 与 Intel x86_64）：当当前活跃工作微信或本机尚未配置有效原始密钥时触发
if [[ "${IS_DARWIN}" == "1" && "${WECHAT_COLLECTOR_SKIP_KEY_BOOTSTRAP:-0}" != "1" && -n "${WX_CLI_BIN}" && -x "${WX_CLI_BIN}" && -f "${RUNTIME_DIR}/scripts/wx_key_macos_42.py" ]] \
  && grep -q "wechat_agent.collector_daemon" "${VENV_DIR}/bin/wechat-collector" 2>/dev/null; then
  if ! "${VENV_DIR}/bin/python" "${RUNTIME_DIR}/scripts/wx_key_macos_42.py" --probe-ready --wx-cli-bin "${WX_CLI_BIN}" >/dev/null 2>&1; then
    echo "==> [2.5/4] 检测到当前工作微信尚未配置数据库密钥（无需关闭 SIP），准备自动提取..."
    if ! xcrun --find lldb >/dev/null 2>&1; then
      echo "   首次提取密钥需要 macOS 命令行调试工具 (lldb)，正在唤起系统安装弹窗..."
      xcode-select --install >/dev/null 2>&1 || true
      if (: </dev/tty) 2>/dev/null; then
        echo "   请在弹出的系统提示框点击「安装」（约需数分钟，安装完成前请勿关闭本终端窗口，装完后将自动继续）..."
        until xcrun --find lldb >/dev/null 2>&1; do
          sleep 3
        done
      else
        echo "⚠️ 缺少 Xcode Command Line Tools (lldb)，请先执行 xcode-select --install 后重新运行本命令。" >&2
        exit 1
      fi
    fi
    if (: </dev/tty) 2>/dev/null; then
      if ! "${VENV_DIR}/bin/python" "${RUNTIME_DIR}/scripts/wx_key_macos_42.py" \
        --auto-extract-key \
        --wx-cli-bin "${WX_CLI_BIN}" \
        --timeout 180 </dev/tty; then
        echo "⚠️ 微信数据库密钥自动提取未完成，请按上方提示处理后重新粘贴运行本安装命令（也可单独执行 ~/.wechat-agent-collector/venv/bin/wechat-collector extract-key 重试；切勿关闭 SIP）。" >&2
        exit 1
      fi
    else
      echo "⚠️ 当前为非交互终端环境，无法完成首次微信密钥提取确认；请在 Mac「终端 (Terminal.app)」窗口直接粘贴运行本命令。" >&2
      exit 1
    fi
  fi
fi

LAUNCH_AGENTS_DIR="${HOME}/Library/LaunchAgents"
mkdir -p "${LAUNCH_AGENTS_DIR}"
COLLECTOR_PLIST="${LAUNCH_AGENTS_DIR}/com.temucrm.wechat-collector.plist"
MENUBAR_PLIST="${LAUNCH_AGENTS_DIR}/com.temucrm.wechat-collector-menubar.plist"
WX_PLIST="${LAUNCH_AGENTS_DIR}/com.temucrm.wx-cli-serve.plist"
GUI_DOMAIN="gui/$(id -u)"
launchctl bootout "${GUI_DOMAIN}" "${MENUBAR_PLIST}" >/dev/null 2>&1 || launchctl unload "${MENUBAR_PLIST}" >/dev/null 2>&1 || true
launchctl bootout "${GUI_DOMAIN}" "${COLLECTOR_PLIST}" >/dev/null 2>&1 || launchctl unload "${COLLECTOR_PLIST}" >/dev/null 2>&1 || true
launchctl bootout "${GUI_DOMAIN}" "${WX_PLIST}" >/dev/null 2>&1 || launchctl unload "${WX_PLIST}" >/dev/null 2>&1 || true
rm -f "${WX_PLIST}" >/dev/null 2>&1 || true
"${VENV_DIR}/bin/wechat-collector" --config "${CONFIG_JSON}" stop-managed --wx-cli-bin "${WX_CLI_BIN}" --include-menubar

BOUND_WXID=""
if [[ -n "${BIND_TOKEN}" ]]; then
  echo "==> [3/4] 扫描本机微信昵称并选择要绑定的【工作微信】..."
  "${VENV_DIR}/bin/wechat-collector" --config "${CONFIG_JSON}" bind \
    --server "${CLOUD_SERVER}" \
    --bind-token "${BIND_TOKEN}" \
    --wx-cli-bin "${WX_CLI_BIN}" \
    --wx-port "${WX_CLI_PORT}" \
    --blacklist-file "${LOCAL_BLACKLIST_PATH}" \
    ${BIND_FORWARD_ARGS[@]+"${BIND_FORWARD_ARGS[@]}"}
  BOUND_WXID="$("${VENV_DIR}/bin/python" -c 'import json,sys; print(json.loads(open(sys.argv[1]).read()).get("expected_wxid",""))' "${CONFIG_JSON}")"
else
  echo "==> [3/4] 写入采集器配置文件 ${CONFIG_JSON} ..."
  "${VENV_DIR}/bin/python" - "${CONFIG_JSON}" "${CLOUD_SERVER}" "${COLLECTOR_TOKEN}" "${WX_CLI_PORT}" "${CA_FILE}" "${LOCAL_BLACKLIST_PATH}" "${WX_CLI_BIN}" <<'PY'
import hashlib
import json
from pathlib import Path
import sys

cfg_path = Path(sys.argv[1])
scope = hashlib.sha256(json.dumps(sys.argv[2:4]).encode()).hexdigest()[:32]
ca_p = sys.argv[5] if Path(sys.argv[5]).is_file() else ""
payload = {
    "cloud_base_url": sys.argv[2].rstrip("/"),
    "collector_token": sys.argv[3],
    "wx_cli_base_url": f"http://127.0.0.1:{sys.argv[4]}",
    "wx_cli_bin": sys.argv[7],
    "ca_cert_path": ca_p,
    "local_blacklist_path": sys.argv[6],
    "state_db_path": str(cfg_path.parent / f"collector_state_{scope}.sqlite3"),
    "initial_lookback_days": 0,
}
cfg_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
cfg_path.chmod(0o600)
PY
fi

echo "==> [4/4] 启动本地数据源与后台采集守护服务（锁定工作微信号：${BOUND_WXID}）..."
if [[ -n "${WX_CLI_BIN}" && -x "${WX_CLI_BIN}" ]]; then
  cat >"${COLLECTOR_HOME}/wx-cli-template.plist" <<PLIST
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
    <string>${WX_RUNTIME_DIR}</string>
    <string>--host</string>
    <string>127.0.0.1</string>
    <string>--port</string>
    <string>${WX_CLI_PORT}</string>
  </array>
</dict>
</plist>
PLIST
fi
WX_READY="0"
if [[ -n "${WX_CLI_BIN}" && -x "${WX_CLI_BIN}" ]]; then
  LIVE_PORT_WXID="$(curl --noproxy '*' -fsS --max-time 1 "http://127.0.0.1:${WX_CLI_PORT}/api/v1/health" 2>/dev/null | "${VENV_DIR}/bin/python" -c 'import json,sys; print((json.load(sys.stdin).get("current_account") or {}).get("wxid",""))' 2>/dev/null || true)"
  if [[ -n "${LIVE_PORT_WXID}" && ( -z "${BOUND_WXID}" || "${LIVE_PORT_WXID}" == "${BOUND_WXID}" ) ]]; then
    WX_READY="1"
  else
    if [[ -n "${LIVE_PORT_WXID}" ]]; then
      echo "本地端口已由其他微信账号占用，未停止该进程。请检查账号与端口。" >&2
      exit 1
    fi
    WX_DIR_ACCOUNT="${BOUND_WXID}"
    if [[ -n "${BOUND_WXID}" ]]; then
      WX_DIR_ACCOUNT="$("${VENV_DIR}/bin/python" -c 'import sys; sys.path.insert(0, sys.argv[1]); from wx_key_macos_42 import resolve_wx_cli_account_id; print(resolve_wx_cli_account_id(sys.argv[2]))' "${RUNTIME_DIR}/scripts" "${BOUND_WXID}" 2>/dev/null || echo "${BOUND_WXID}")"
    fi
    : >"${COLLECTOR_HOME}/logs/wx-cli.err.log"
    if [[ -n "${WX_DIR_ACCOUNT}" ]]; then
      nohup "${WX_CLI_BIN}" server _worker --runtime-root "${WX_RUNTIME_DIR}" --host 127.0.0.1 --port "${WX_CLI_PORT}" --account "${WX_DIR_ACCOUNT}" \
        >"${COLLECTOR_HOME}/logs/wx-cli.out.log" 2>"${COLLECTOR_HOME}/logs/wx-cli.err.log" </dev/null &
    else
      nohup "${WX_CLI_BIN}" server _worker --runtime-root "${WX_RUNTIME_DIR}" --host 127.0.0.1 --port "${WX_CLI_PORT}" \
        >"${COLLECTOR_HOME}/logs/wx-cli.out.log" 2>"${COLLECTOR_HOME}/logs/wx-cli.err.log" </dev/null &
    fi
    WX_BG_PID="$!"
    RETRIED_NO_ACCOUNT="0"
    for _ in $(seq 1 90); do
      if curl --noproxy '*' -fsS --max-time 1 "http://127.0.0.1:${WX_CLI_PORT}/api/v1/health" >/dev/null 2>&1; then
        printf '%s\n' "${WX_BG_PID}" >"${COLLECTOR_HOME}/wx-cli.pid"
        WX_READY="1"
        break
      fi
      if ! kill -0 "${WX_BG_PID}" 2>/dev/null; then
        if [[ "${RETRIED_NO_ACCOUNT}" == "0" ]]; then
          RETRIED_NO_ACCOUNT="1"
          rm -f "${WX_RUNTIME_DIR}/state.json" >/dev/null 2>&1 || true
          nohup "${WX_CLI_BIN}" server _worker --runtime-root "${WX_RUNTIME_DIR}" --host 127.0.0.1 --port "${WX_CLI_PORT}" \
            >>"${COLLECTOR_HOME}/logs/wx-cli.out.log" 2>>"${COLLECTOR_HOME}/logs/wx-cli.err.log" </dev/null &
          WX_BG_PID="$!"
        else
          break
        fi
      fi
      sleep 0.5
    done
    if [[ "${WX_READY}" != "1" && -s "${COLLECTOR_HOME}/logs/wx-cli.err.log" ]]; then
      echo "   [wx-cli 启动日志提示] $(tail -n 3 "${COLLECTOR_HOME}/logs/wx-cli.err.log" | tr '\n' ' ')" >&2
    fi
  fi
fi

echo "   正在启动工作微信全量历史会话同步（近期活跃优先，长尾自动转后台）..."
SYNC_RC=0
FIRST_SYNC_OUT="$("${VENV_DIR}/bin/wechat-collector" --config "${CONFIG_JSON}" run-once --max-seconds 25 --progress)" || SYNC_RC=$?
if ! "${VENV_DIR}/bin/python" - "${FIRST_SYNC_OUT}" "${SYNC_RC}" <<'PY'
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
            print(f"   首次同步已就绪：已先行同步 {scanned} 个近期活跃会话（推送 {pushed} 条消息），剩余 {rem} 个历史会话已转入后台继续同步")
        else:
            print(f"   首次同步完成：已扫描 {scanned} 个工作微信会话，成功推送 {pushed} 条全量历史消息至云端工作台")
    else:
        err_part = (" · " + str(d.get("error"))) if d.get("error") else ""
        print(f"   首次同步状态：{st}（已推送 {pushed} 条）{err_part}")
        sys.exit(1)
except Exception:
    print("   首次同步未返回有效结果，请检查采集器日志")
    sys.exit(1)
PY
then
  SYNC_RC=1
fi

cat >"${COLLECTOR_PLIST}" <<PLIST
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
if ! launchctl load -w "${COLLECTOR_PLIST}" || ! launchctl list com.temucrm.wechat-collector >/dev/null; then
  echo "已绑定，但后台服务注册失败。请检查 LaunchAgent 和日志目录 ${COLLECTOR_HOME}/logs" >&2
  exit 1
fi
if "${VENV_DIR}/bin/python" -c "import rumps" >/dev/null 2>&1; then
  cat >"${MENUBAR_PLIST}" <<PLIST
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
  if launchctl load -w "${MENUBAR_PLIST}" >/dev/null 2>&1; then
    MENUBAR_READY="1"
  fi
fi
if [[ "${SYNC_RC}" != 0 ]]; then
  echo "首次同步未完成。后台服务已注册，将定期重试，请检查 ${COLLECTOR_HOME}/logs" >&2
  exit 1
fi

echo ""
echo "✅ 工作微信采集器已绑定并启动！（锁定微信号：${BOUND_WXID}）"
if [[ "${MENUBAR_READY:-0}" == "1" ]]; then
  echo "   Mac 右上角状态栏已启动「🟢 头程采集」助手（支持立即同步、暂停与换绑工作微信）。"
fi
echo "   网页工作台将在数秒内自动更新在线状态与联系人消息。"
echo "   ⚠️ 如不小心选错成私人微信号，可随时在网页「设置」一键解绑并清除该号全部云端记录，"
echo "      或在终端执行：${VENV_DIR}/bin/wechat-collector --config ${CONFIG_JSON} unbind --purge"
