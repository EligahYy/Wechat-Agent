# syntax=docker/dockerfile:1
# 半托头程CRM 云端共用版（Server Edition v2.1）轻量镜像
# 针对腾讯云轻量 2核 2GB（北京/内地及海外机房）调优：内置腾讯云 Debian/PyPI 镜像加速与自动回退，直接装入预构建的 frontend/dist。
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    CRM_MODE=cloud \
    WECHAT_AGENT_DATA_DIR=/data/crm \
    TZ=Asia/Shanghai

WORKDIR /app

RUN if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
      cp /etc/apt/sources.list.d/debian.sources /tmp/debian.sources.bak && \
      sed -i 's|http://deb.debian.org|https://mirrors.cloud.tencent.com|g' /etc/apt/sources.list.d/debian.sources; \
    fi \
    && (apt-get update || (cp /tmp/debian.sources.bak /etc/apt/sources.list.d/debian.sources 2>/dev/null || true; apt-get update)) \
    && apt-get install -y --no-install-recommends sqlite3 ca-certificates curl tzdata \
    && rm -rf /var/lib/apt/lists/* /tmp/debian.sources.bak

COPY pyproject.toml /app/pyproject.toml
COPY src /app/src
COPY patches /app/patches
COPY scripts /app/scripts
RUN (pip install --no-cache-dir --timeout 15 -i https://mirrors.cloud.tencent.com/pypi/simple --upgrade pip \
      && pip install --no-cache-dir --timeout 15 -i https://mirrors.cloud.tencent.com/pypi/simple /app) \
    || (pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir /app)

# 直接装入开发机预编译好的前端静态产物（零云机编译内存开销）
COPY frontend/dist /app/frontend/dist

RUN useradd --create-home --uid 10001 crm \
    && mkdir -p /data/crm \
    && chown -R crm:crm /app /data/crm

USER crm
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

# 强制单 Worker 进程（SQLite WAL 零写锁争用 + 常驻内存控制在 ~180MB）
CMD ["python3", "-m", "uvicorn", "wechat_agent.api.app:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
