"""Integration tests for POST /api/contacts/classify-auto."""
from fastapi.testclient import TestClient

from wechat_agent.api.app import create_app
from wechat_agent.config import Settings
from wechat_agent.model.contracts import ModelCallError
from wechat_agent.storage.db import migrate, open_db


def _make_client(tmp_path):
    db_path = tmp_path / "app.db"
    conn = open_db(db_path)
    migrate(conn)
    conn.execute("INSERT INTO accounts(account_id, display_name) VALUES('acct-1', 'Me')")
    conn.commit()
    conn.close()
    app = create_app(Settings(data_dir=tmp_path, database_path=db_path))
    return TestClient(app)


def test_classify_auto_endpoint_returns_stats(tmp_path, monkeypatch):
    client = _make_client(tmp_path)

    async def fake_classify(db_path, account_id, credentials, *, limit=100, auto_exclude_bots=True, rescan=False):
        assert account_id == "acct-1"
        assert limit == 50
        assert auto_exclude_bots is True
        return {
            "scanned": 12,
            "rule_updated": 2,
            "ai_updated": 5,
            "auto_excluded": 2,
            "skipped": 5,
            "failed_batches": 0,
        }

    monkeypatch.setattr(
        "wechat_agent.contacts.classifier.classify_unknown_contacts_short_conn",
        fake_classify,
    )
    resp = client.post(
        "/api/contacts/classify-auto",
        json={"account_id": "acct-1", "limit": 50, "auto_exclude_bots": True},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ai_updated"] == 5
    assert body["rule_updated"] == 2


def test_classify_auto_returns_502_when_model_not_configured(tmp_path, monkeypatch):
    client = _make_client(tmp_path)

    async def fake_fail(*_args, **_kwargs):
        raise ModelCallError("model_not_configured", "请先在设置页配置模型")

    monkeypatch.setattr(
        "wechat_agent.contacts.classifier.classify_unknown_contacts_short_conn",
        fake_fail,
    )
    resp = client.post("/api/contacts/classify-auto", json={"account_id": "acct-1"})
    assert resp.status_code == 502
    assert resp.json()["code"] == "model_not_configured"
