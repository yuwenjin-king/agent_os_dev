import httpx
import pytest
from fastapi.testclient import TestClient

from app import gateway, monitor
from app.db import now
from app.main import create_app

MIN = 60_000


@pytest.fixture
def system(tmp_path, monkeypatch):
    path = tmp_path / "monitor.json"
    monkeypatch.setenv("MONITOR_FILE", str(path))
    app = create_app(f"sqlite:///{tmp_path}/app.db", False)
    with TestClient(app) as c:
        db = app.state.db
        with db.begin() as conn:
            from app.db import query
            query(conn, "UPDATE runs SET status='CANCELLED'")
        gateway.heartbeat(db)
        yield c, db, path


def test_webhook_notifications_failover_resolution_and_escalation(monkeypatch):
    monkeypatch.setenv("ALERT_WEBHOOK_PRIMARY", "http://primary.invalid/hook")
    monkeypatch.setenv("ALERT_WEBHOOK_BACKUP", "http://backup.invalid/hook")
    monkeypatch.setenv("ALERT_WEBHOOK_TOKEN", "hook-token")
    monkeypatch.setenv("ALERT_ESCALATE_MS", "1000")
    s = {"alerts": {}, "events": []}
    sent = []
    def sender(url, token, payload):
        sent.append((url, token, payload))
        return url.endswith("/hook") and "backup" in url
    monitor.alert(s, 1000, "worker", True, "Worker 心跳中断", "critical")
    assert len(s["outbox"]) == 1
    monitor.pump_notifications(s, 1000, sender)
    assert [x[0] for x in sent] == ["http://primary.invalid/hook", "http://backup.invalid/hook"]
    assert sent[1][1] == "hook-token" and sent[1][2]["event"] == "alert"
    assert s["outbox"] == [] and s["deliveries"][0]["channel"] == "backup"
    # Critical alerts escalate to backup after the threshold, exactly once.
    sent.clear()
    monitor.pump_notifications(s, 2500, sender)
    assert len(sent) == 1 and sent[0][2]["event"] == "escalate"
    monitor.pump_notifications(s, 3000, sender)
    assert len(sent) == 1
    # Resolution notification is delivered when service recovers.
    sent.clear()
    monitor.alert(s, 4000, "worker", False, "Worker 心跳中断")
    monitor.pump_notifications(s, 4000, sender)
    assert len(sent) == 2 and sent[-1][2]["event"] == "resolved"
    assert s["events"][0]["severity"] == "resolved"


def test_webhook_retries_then_marks_failed_and_never_stores_secrets(monkeypatch):
    monkeypatch.setenv("ALERT_WEBHOOK_PRIMARY", "http://primary.invalid/hook")
    monkeypatch.setenv("ALERT_WEBHOOK_BACKUP", "http://backup.invalid/hook")
    monkeypatch.setenv("ALERT_WEBHOOK_TOKEN", "secret-hook-token")
    s = {"alerts": {}, "events": []}
    monitor.alert(s, 1000, "api", True, "API down", "critical")
    for _ in range(3):
        monitor.pump_notifications(s, 1000, lambda *_: False)
    assert s["outbox"] == [] and s["deliveries"][0]["status"] == "failed"
    assert s["deliveries"][0]["attempts"] == 3
    assert "secret-hook-token" not in str(s) and "primary.invalid" not in str(s)


def test_cross_host_monitoring_and_recovery(monkeypatch):
    monkeypatch.setenv("REMOTE_MONITORS", '[{"name":"host-b","url":"http://host-b:8787"}]')
    s = {"alerts": {}, "events": []}
    ts = now()
    def healthy(url, token):
        return {"status": "live", "checked_at": ts, "alerts": {}}
    monitor.poll_remotes(s, ts, healthy)
    assert s["fleet"][0]["status"] == "ok" and not s["alerts"]
    def down(url, token):
        raise httpx.ConnectError("refused")
    for delta in (0, 60_000, 125_000):
        monitor.poll_remotes(s, ts + delta, down)
    assert "remote:host-b" in s["alerts"]
    assert s["alerts"]["remote:host-b"]["severity"] == "critical"
    assert s["fleet"][0]["status"] == "down"
    monitor.poll_remotes(s, ts + 200_000, lambda u, t: {"status": "live", "checked_at": ts + 200_000, "alerts": {}})
    assert "remote:host-b" not in s["alerts"]
    assert any(e["key"] == "remote:host-b" and e["severity"] == "resolved" for e in s["events"])


def test_sample_pumps_notifications_and_fleet(system, monkeypatch):
    c, db, path = system
    monkeypatch.setenv("ALERT_WEBHOOK_PRIMARY", "http://primary.invalid/hook")
    monkeypatch.setenv("REMOTE_MONITORS", '[{"name":"host-b","url":"http://host-b:8787"}]')
    s = monitor.read_state(path)
    ts = now()
    sent = []
    def sender(url, token, payload):
        sent.append(payload)
        return True
    def remote(url, token):
        return {"status": "live", "checked_at": ts, "alerts": {}}
    # Force a critical alert through metrics by reporting a stale worker heartbeat.
    with db.begin() as conn:
        from app.db import query
        query(conn, "UPDATE gateway_status SET heartbeat=:ts", ts=ts - 40_000)
        query(conn, "UPDATE gateway_workers SET heartbeat=:ts", ts=ts - 40_000)
    monitor.sample(c, s, ts, remote_fetcher=remote, webhook_sender=sender)
    assert s["fleet"][0]["status"] == "ok"
    assert sent and sent[0]["key"] == "worker" and sent[0]["severity"] == "critical"
    monitor.persist(path, s)
    snapshot = c.get("/v1/monitor").json()
    assert snapshot["fleet"][0]["name"] == "host-b"
    assert snapshot["deliveries"]
