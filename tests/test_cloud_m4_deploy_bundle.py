"""TDD verification for Milestone M4 Task 10:
Tencent Cloud Lighthouse 2C2G public-IP TLS deploy bundle (`deploy/cloud/*`),
`2GB /swapfile` guard (`scripts/deploy-cloud.sh`), online SQLite `.backup` (`scripts/backup-cloud-sqlite.sh`),
and `docs/CLOUD_SETUP.md`.
"""
from __future__ import annotations

from pathlib import Path
import re
import sqlite3
import subprocess

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_cloud_dockerfile_enforces_single_worker_and_never_runs_npm_build_on_2c2g():
    dockerfile = REPO_ROOT / "deploy/cloud/Dockerfile"
    assert dockerfile.is_file(), f"Missing {dockerfile}"
    text = dockerfile.read_text(encoding="utf-8")

    # Never run npm build inside cloud container (prevents 2GB RAM OOM)
    assert "npm run build" not in text
    assert "npm ci" not in text
    assert "frontend/dist" in text
    # Must pin uvicorn --workers 1 for SQLite WAL + 2GB RAM safety
    assert '"--workers", "1"' in text or "--workers 1" in text
    assert "CRM_MODE=cloud" in text


def test_cloud_compose_and_caddyfile_support_direct_public_ip_tls_internal():
    compose = REPO_ROOT / "deploy/cloud/docker-compose.yml"
    caddyfile = REPO_ROOT / "deploy/cloud/Caddyfile"
    assert compose.is_file(), f"Missing {compose}"
    assert caddyfile.is_file(), f"Missing {caddyfile}"

    compose_text = compose.read_text(encoding="utf-8")
    assert "crm-api:" in compose_text
    assert "caddy:" in compose_text
    assert "mem_limit:" in compose_text
    assert "CRM_MODE" in compose_text

    caddy_text = caddyfile.read_text(encoding="utf-8")
    assert "tls internal" in caddy_text
    assert "CRM_PUBLIC_IP" in caddy_text
    assert "https_port {$CRM_HTTPS_PORT:443}" in caddy_text
    assert "default_sni {$CRM_PUBLIC_IP:127.0.0.1}" in caddy_text
    assert "fallback_sni {$CRM_PUBLIC_IP:127.0.0.1}" in caddy_text
    assert "reverse_proxy crm-api:8000" in caddy_text


def test_deploy_cloud_and_sqlite_backup_scripts_syntax_and_functional_backup(tmp_path: Path):
    deploy_sh = REPO_ROOT / "scripts/deploy-cloud.sh"
    backup_sh = REPO_ROOT / "scripts/backup-cloud-sqlite.sh"
    assert deploy_sh.is_file(), f"Missing {deploy_sh}"
    assert backup_sh.is_file(), f"Missing {backup_sh}"

    subprocess.run(["bash", "-n", str(deploy_sh)], check=True)
    subprocess.run(["bash", "-n", str(backup_sh)], check=True)

    deploy_text = deploy_sh.read_text(encoding="utf-8")
    assert "/swapfile" in deploy_text
    assert "2G" in deploy_text
    assert "collector-ca.crt" in deploy_text
    assert "npm run build" not in deploy_text or "严禁在 2核2G 云机执行" in deploy_text

    # Execute backup-cloud-sqlite.sh against a real WAL SQLite DB
    src_db = tmp_path / "archive.sqlite3"
    with sqlite3.connect(src_db) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, note TEXT)")
        conn.execute("INSERT INTO t (note) VALUES ('cloud_wal_snapshot')")
        conn.commit()

    backup_dir = tmp_path / "backups"
    subprocess.run(
        ["bash", str(backup_sh), "--db", str(src_db), "--out-dir", str(backup_dir), "--retain-days", "14"],
        check=True,
    )
    gz_files = list(backup_dir.glob("archive-*.sqlite3.gz"))
    assert len(gz_files) == 1
    assert gz_files[0].stat().st_size > 50


def test_cloud_setup_doc_completeness_and_docs_index_links():
    cloud_doc = REPO_ROOT / "docs/CLOUD_SETUP.md"
    docs_index = REPO_ROOT / "docs/README.md"
    assert cloud_doc.is_file(), f"Missing {cloud_doc}"
    text = cloud_doc.read_text(encoding="utf-8")
    assert len(text) > 1200
    for keyword in ("2核 2GB", "tls internal", "collector-ca.crt", "deepseek-flash", "install-mac-collector.sh", "seed_from_local"):
        assert keyword in text, f"Missing {keyword!r} in CLOUD_SETUP.md"

    idx_text = docs_index.read_text(encoding="utf-8")
    assert "CLOUD_SETUP.md" in idx_text

    # Verify all relative markdown links in CLOUD_SETUP.md resolve cleanly
    link_re = re.compile(r"\[[^\]]+\]\(([^)#]+)(?:#[^)]+)?\)")
    for target in link_re.findall(text):
        target = target.strip()
        if not target or target.startswith(("http://", "https://", "mailto:")):
            continue
        resolved = (cloud_doc.parent / target).resolve()
        assert resolved.exists(), f"Broken relative link {target!r} in CLOUD_SETUP.md"



def test_linux_cloud_encrypted_credential_vault_and_admin_only_model_key_access(tmp_path: Path):
    from fastapi.testclient import TestClient
    from wechat_agent.api.app import create_app
    from wechat_agent.cloud.regions import CLOUD_SHARED_ACCOUNT_ID
    from wechat_agent.config import Settings
    from wechat_agent.services import Services

    settings = Settings(
        data_dir=tmp_path,
        run_mode="cloud",
        admin_init_username="admin",
        admin_init_password="AdminInitPass!2026",
        session_secret="cloud-vault-test-secret-2026",
    )
    app = create_app(settings, Services(auto_run=False))

    with TestClient(app) as admin_client:
        assert admin_client.post(
            "/api/cloud/auth/login",
            json={"username": "admin", "password": "AdminInitPass!2026"},
        ).status_code == 200

        # Admin saves DeepSeek API key on Linux without macOS Keychain
        put_res = admin_client.put(
            "/api/model",
            json={
                "account_id": CLOUD_SHARED_ACCOUNT_ID,
                "expected_version": 0,
                "endpoint": "https://api.deepseek.com/v1",
                "model_id": "deepseek-flash",
                "api_key": "sk-deepseek-secret-live-key-9988",
                "context_tokens": 128000,
                "max_output_tokens": 8192,
            },
        )
        assert put_res.status_code == 200, put_res.text

        # Encrypted vault file exists on disk and NEVER stores the plaintext API key!
        vault_file = tmp_path / "cloud_credentials.vault"
        assert vault_file.is_file()
        assert b"sk-deepseek-secret-live-key-9988" not in vault_file.read_bytes()

        # Admin can reveal it
        rev = admin_client.post("/api/model/reveal", json={"account_id": CLOUD_SHARED_ACCOUNT_ID})
        assert rev.status_code == 200
        assert rev.json()["api_key"] == "sk-deepseek-secret-live-key-9988"

        # Create a rep user and verify rep gets 403 on reveal & put_model!
        admin_client.post(
            "/api/cloud/admin/users",
            json={
                "username": "rep_eu",
                "display_name": "小张",
                "password": "RepPassword!123",
                "role": "rep",
                "allowed_regions": ["eu"],
            },
        )

    with TestClient(app) as rep_client:
        assert rep_client.post(
            "/api/cloud/auth/login",
            json={"username": "rep_eu", "password": "RepPassword!123"},
        ).status_code == 200
        assert rep_client.post("/api/model/reveal", json={"account_id": CLOUD_SHARED_ACCOUNT_ID}).status_code == 403
        assert (
            rep_client.put(
                "/api/model",
                json={
                    "account_id": CLOUD_SHARED_ACCOUNT_ID,
                    "expected_version": 1,
                    "endpoint": "https://api.deepseek.com/v1",
                    "model_id": "deepseek-flash",
                    "api_key": "sk-attacker",
                    "context_tokens": 128000,
                    "max_output_tokens": 8192,
                },
            ).status_code
            == 403
        )
