#!/usr/bin/env bash
# 腾讯云轻量应用服务器（2核 2GB / 40GB SSD / 3Mbps）公网 IP 一键部署脚本
# 特性：自动挂载 2GB /swapfile 防 OOM、校验预编译 frontend/dist（严禁在 2核2G 云机执行前端打包）、支持首次启动自动载入 init_seed.sqlite3
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_DIR="$ROOT_DIR/deploy/cloud"
DATA_ROOT="$ROOT_DIR/.cloud-data"
PUBLIC_IP=""
ADMIN_USER="admin"
SEED_DB=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --public-ip)
      PUBLIC_IP="$2"
      shift 2
      ;;
    --admin-user)
      ADMIN_USER="$2"
      shift 2
      ;;
    --seed-db)
      SEED_DB="$2"
      shift 2
      ;;
    *)
      echo "未知参数: $1" >&2
      echo "用法: bash scripts/deploy-cloud.sh --public-ip <腾讯云公网IP> [--admin-user admin] [--seed-db ./init_seed.sqlite3]" >&2
      exit 2
      ;;
  esac
done

if [[ -z "$PUBLIC_IP" ]]; then
  echo "错误：请通过 --public-ip 指定腾讯云轻量主机公网 IPv4 地址（无需购买域名）" >&2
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
      echo "提示：当前非 root 用户，建议首次在云机执行 sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile"
    fi
  fi
fi

echo "==> [2/4] 初始化云端环境变量与高强度会话密钥..."
mkdir -p "$DATA_ROOT/crm" "$DATA_ROOT/caddy_data" "$DATA_ROOT/caddy_config" "$DATA_ROOT/backups"
chmod 700 "$DATA_ROOT/crm"

if [[ ! -f "$DATA_ROOT/crm/init_seed.sqlite3.done" && ! -f "$DATA_ROOT/crm/init_seed.sqlite3" ]]; then
  for cand_seed in "$SEED_DB" "$ROOT_DIR/init_seed.sqlite3" "$ROOT_DIR/deploy/cloud/init_seed.sqlite3"; do
    if [[ -n "$cand_seed" && -f "$cand_seed" ]]; then
      cp "$cand_seed" "$DATA_ROOT/crm/init_seed.sqlite3"
      echo "已载入本地版初始化种子库 ($cand_seed)，首次启动后将自动导入并永久锁定，不再重复覆盖。"
      break
    fi
  done
fi

ENV_FILE="$COMPOSE_DIR/.env"
GENERATED_PASS=""
if [[ ! -f "$ENV_FILE" ]]; then
  GENERATED_PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(16))')"
  SESSION_SEC="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  cat >"$ENV_FILE" <<ENV
CRM_PUBLIC_IP=${PUBLIC_IP}
CRM_ADMIN_INIT_USERNAME=${ADMIN_USER}
CRM_ADMIN_INIT_PASSWORD=${GENERATED_PASS}
CRM_SESSION_SECRET=${SESSION_SEC}
CRM_COOKIE_SECURE=true
ENV
  chmod 600 "$ENV_FILE"
else
  sed -i.bak "s/^CRM_PUBLIC_IP=.*/CRM_PUBLIC_IP=${PUBLIC_IP}/" "$ENV_FILE" && rm -f "${ENV_FILE}.bak"
fi

echo "==> [3/4] 构建并启动 Docker Compose 服务 (crm-api --workers 1 + Caddy tls internal)..."
docker compose --env-file "$ENV_FILE" -f "$COMPOSE_DIR/docker-compose.yml" up -d --build

echo "==> [4/4] 导出 Caddy 内置根证书..."
CA_OUT="$DATA_ROOT/collector-ca.crt"
for _ in $(seq 1 20); do
  if [[ -f "$DATA_ROOT/caddy_data/caddy/pki/authorities/local/root.crt" ]]; then
    cp "$DATA_ROOT/caddy_data/caddy/pki/authorities/local/root.crt" "$CA_OUT"
    chmod 644 "$CA_OUT"
    break
  fi
  sleep 1
done

echo ""
echo "=========================================================="
echo "半托头程CRM 云端共用版已启动！"
echo "工作台访问地址: https://${PUBLIC_IP}"
if [[ -n "$GENERATED_PASS" ]]; then
  echo "初始管理员账号: ${ADMIN_USER}"
  echo "初始管理员密码: ${GENERATED_PASS}  (首次登录后请立即在「设置」页修改)"
fi
echo "同事接入采集器: 登录网页 -> 「设置」-> 一键复制安装命令到 Mac 终端粘贴回车即可"
echo "=========================================================="
