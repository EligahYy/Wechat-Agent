#!/usr/bin/env bash
# 腾讯云轻量应用服务器（OpenCloudOS 9 / Ubuntu · 2核 2GB / 40GB SSD / 200Mbps 峰值）公网 IP 一键部署脚本
# 特性：自动挂载 2GB /swapfile 防 OOM、支持自定义 HTTPS 端口（中国内地免备案推荐 --https-port 8443）、兼容 SELinux、校验预编译 frontend/dist
set -euo pipefail
umask 077

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_DIR="$ROOT_DIR/deploy/cloud"
DATA_ROOT="$ROOT_DIR/.cloud-data"
PUBLIC_IP=""
ADMIN_USER="admin"
SEED_DB=""
HTTPS_PORT=""
HTTP_PORT="80"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --public-ip)
      PUBLIC_IP="$2"
      shift 2
      ;;
    --https-port)
      HTTPS_PORT="$2"
      shift 2
      ;;
    --http-port)
      HTTP_PORT="$2"
      shift 2
      ;;
    --admin-user)
      ADMIN_USER="$2"
      shift 2
      ;;
    --base-db|--seed-db)
      SEED_DB="$2"
      shift 2
      ;;
    *)
      echo "未知参数: $1" >&2
      echo "用法: bash scripts/deploy-cloud.sh --public-ip <腾讯云公网IP> [--https-port 443|8443] [--admin-user admin] [--base-db /path/to/archive.sqlite3]" >&2
      exit 2
      ;;
  esac
done

if [[ -z "$PUBLIC_IP" ]]; then
  echo "错误：请通过 --public-ip 指定腾讯云轻量主机公网 IPv4 地址（无需购买域名）" >&2
  exit 2
fi

if [[ -n "$HTTPS_PORT" ]] && ! [[ "$HTTPS_PORT" =~ ^[0-9]+$ ]]; then
  echo "错误：--https-port 必须是有效端口号（如 443 或 8443）" >&2
  exit 2
fi

if [[ ! -f "$ROOT_DIR/frontend/dist/index.html" ]]; then
  echo "错误：未检测到预构建的 frontend/dist/index.html！" >&2
  echo "为保护 2核 2GB 云机内存（严禁在 2核2G 云机执行前端编译），请先在本地 Mac 执行 npm --prefix frontend run build 后再同步至云机。" >&2
  exit 1
fi

echo "==> [1/4] 检查 Linux Swap 虚拟内存保护（2核 2GB 主机防峰值 OOM）..."
if [[ "$(uname -s)" == "Linux" ]]; then
  if ! swapon --show | grep -q "/swapfile"; then
    if [[ "$(id -u)" -eq 0 ]]; then
      if [[ ! -f /swapfile ]]; then
        fallocate -l 2G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count=2048
        chmod 600 /swapfile
        mkswap /swapfile
      fi
      swapon /swapfile
      if ! grep -q "/swapfile" /etc/fstab; then
        echo "/swapfile none swap sw 0 0" >> /etc/fstab
      fi
      echo "已自动创建并启用 2GB /swapfile。"
    else
      echo "提示：当前非 root 用户，建议首次在云机以 root 或 sudo 运行本脚本自动挂载 2GB /swapfile。"
    fi
  fi
fi

echo "==> [2/4] 初始化云端环境变量、SELinux 目录上下文与高强度会话密钥..."
mkdir -p "$DATA_ROOT/crm" "$DATA_ROOT/caddy_data" "$DATA_ROOT/caddy_config" "$DATA_ROOT/backups"
chmod 700 "$DATA_ROOT/crm"

# The host bind mount hides the Dockerfile's /data/crm ownership.
if [[ "$(id -u)" -eq 0 ]]; then
  chown 10001:10001 "$DATA_ROOT/crm"
fi
if command -v chcon >/dev/null 2>&1; then
  chcon -Rt container_file_t "$DATA_ROOT" "$COMPOSE_DIR/Caddyfile" >/dev/null 2>&1 || true
fi

if [[ -n "$SEED_DB" ]]; then
  python3 - "$SEED_DB" "$DATA_ROOT/crm" <<'PY'
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

source, directory = map(Path, sys.argv[1:])
if any(directory.glob("archive.sqlite3*")) or any(directory.glob("init_seed.sqlite3*")):
    sys.exit("目标目录已有数据库或底库文件，已停止。升级现有服务请去掉 --base-db。")
with tempfile.TemporaryDirectory(dir=directory) as tmp:
    path = Path(tmp) / "archive.sqlite3"
    with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro", uri=True)) as src, closing(sqlite3.connect(path)) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            sys.exit("底库完整性检查失败")
        accounts = dst.execute("SELECT account_id FROM accounts").fetchall()
        if len(accounts) != 1 or accounts[0][0] == "cloud_shared":
            sys.exit("需要只含一个工作微信的单机版 archive.sqlite3")
    path.chmod(0o600)
    if os.geteuid() == 0:
        os.chown(path, 10001, 10001)
    os.link(path, directory / "init_seed.sqlite3")
PY
fi

ENV_FILE="$COMPOSE_DIR/.env"
GENERATED_PASS=""
if [[ ! -f "$ENV_FILE" ]]; then
  EFF_HTTPS_PORT="${HTTPS_PORT:-443}"
  EFF_SUFFIX=""
  if [[ "$EFF_HTTPS_PORT" != "443" ]]; then
    EFF_SUFFIX=":${EFF_HTTPS_PORT}"
  fi
  GENERATED_PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(16))')"
  SESSION_SEC="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  cat >"$ENV_FILE" <<ENV
CRM_PUBLIC_IP=${PUBLIC_IP}
CRM_HTTP_PORT=${HTTP_PORT}
CRM_HTTPS_PORT=${EFF_HTTPS_PORT}
CRM_HTTPS_PORT_SUFFIX=${EFF_SUFFIX}
CRM_ADMIN_INIT_USERNAME=${ADMIN_USER}
CRM_ADMIN_INIT_PASSWORD=${GENERATED_PASS}
CRM_SESSION_SECRET=${SESSION_SEC}
CRM_COOKIE_SECURE=true
ENV
  chmod 600 "$ENV_FILE"
else
  sed -i.bak "s/^CRM_PUBLIC_IP=.*/CRM_PUBLIC_IP=${PUBLIC_IP}/" "$ENV_FILE" && rm -f "${ENV_FILE}.bak"
  if [[ -n "$HTTPS_PORT" ]]; then
    EFF_HTTPS_PORT="$HTTPS_PORT"
    EFF_SUFFIX=""
    if [[ "$EFF_HTTPS_PORT" != "443" ]]; then
      EFF_SUFFIX=":${EFF_HTTPS_PORT}"
    fi
    if grep -q "^CRM_HTTPS_PORT=" "$ENV_FILE"; then
      sed -i.bak "s/^CRM_HTTPS_PORT=.*/CRM_HTTPS_PORT=${EFF_HTTPS_PORT}/" "$ENV_FILE" && rm -f "${ENV_FILE}.bak"
    else
      echo "CRM_HTTPS_PORT=${EFF_HTTPS_PORT}" >> "$ENV_FILE"
    fi
    if grep -q "^CRM_HTTPS_PORT_SUFFIX=" "$ENV_FILE"; then
      sed -i.bak "s/^CRM_HTTPS_PORT_SUFFIX=.*/CRM_HTTPS_PORT_SUFFIX=${EFF_SUFFIX}/" "$ENV_FILE" && rm -f "${ENV_FILE}.bak"
    else
      echo "CRM_HTTPS_PORT_SUFFIX=${EFF_SUFFIX}" >> "$ENV_FILE"
    fi
  else
    EFF_HTTPS_PORT="$(grep '^CRM_HTTPS_PORT=' "$ENV_FILE" | cut -d= -f2 || true)"
    EFF_HTTPS_PORT="${EFF_HTTPS_PORT:-443}"
    EFF_SUFFIX=""
    if [[ "$EFF_HTTPS_PORT" != "443" ]]; then
      EFF_SUFFIX=":${EFF_HTTPS_PORT}"
    fi
  fi
fi

echo "==> [3/4] 构建并启动 Docker Compose 服务 (crm-api --workers 1 + Caddy tls internal, HTTPS 端口: ${EFF_HTTPS_PORT})..."
docker compose --env-file "$ENV_FILE" -f "$COMPOSE_DIR/docker-compose.yml" up -d --build --wait --wait-timeout 360

echo "==> [4/4] 导出 Caddy 内置根证书..."
CA_OUT="$DATA_ROOT/collector-ca.crt"
CRM_CA_OUT="$DATA_ROOT/crm/collector-ca.crt"
for _ in $(seq 1 20); do
  if [[ -f "$DATA_ROOT/caddy_data/caddy/pki/authorities/local/root.crt" ]]; then
    cp "$DATA_ROOT/caddy_data/caddy/pki/authorities/local/root.crt" "$CA_OUT"
    cp "$DATA_ROOT/caddy_data/caddy/pki/authorities/local/root.crt" "$CRM_CA_OUT"
    chmod 644 "$CA_OUT" "$CRM_CA_OUT"
    if [[ "$(id -u)" -eq 0 ]]; then
      chown 10001:10001 "$CRM_CA_OUT"
    fi
    break
  fi
  sleep 1
done

ACCESS_URL="https://${PUBLIC_IP}${EFF_SUFFIX}"
echo ""
echo "=========================================================="
echo "半托头程CRM 云端共用版已启动！"
echo "工作台访问地址: ${ACCESS_URL}"
if [[ "$EFF_HTTPS_PORT" != "443" ]]; then
  echo "防火墙提示: 请确认腾讯云控制台「防火墙」已放行入站 TCP ${EFF_HTTPS_PORT}（禁止开放 8000）"
fi
if [[ -n "$GENERATED_PASS" ]]; then
  echo "初始管理员账号: ${ADMIN_USER}"
  echo "初始管理员密码: ${GENERATED_PASS}  (首次登录后请立即在「设置」页修改)"
fi
echo "Caddy 根证书已导出至: $CA_OUT（成员登录后复制的采集器安装命令会自动写入并严格校验该 CA 证书，无需向同事开放 SSH）。"
echo "=========================================================="
