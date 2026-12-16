from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from app import gateway, monitor, monitor_api, worker
from app.db import now, one, query, uid
from app.main import create_app
from app.orchestrator import Activities

MIN = 60_000


@pytest.fixture
def system(tmp_path, monkeypatch):
    path = tmp_path / "monitor.json"
    monkeypatch.setenv("MONITOR_FILE", str(path))
    app = create_app(f"sqlite:///{tmp_path}/app.db", False)
    with TestClient(app) as c:
        db = app.state.db
        with db.begin() as conn:
            query(conn, "UPDATE runs SET status='CANCELLED'")
        gateway.heartbeat(db)
        yield c, db, path


def test_real_pipeline_isolated_and_read_only(system, monkeypatch):
    c, db, path = system
    monkeypatch.setenv("DAILY_CENTS", "0")
    monkeypatch.setattr(gateway, "request", lambda *_: pytest.fail("paid request"))
    assert c.get("/v1/monitor").json()["status"] == "missing"
    before = c.get("/v1/runs").json()
    ts = now()
    state = monitor.read_state(path)
    monitor.sample(c, state, ts)
    assert state["acceptance"]["ok"]
    run = state["pending"]["id"]
    assert Activities(db).advance([run, 0]) == 0
    monitor.sample(c, state, ts+100)
    assert state["last"]["ok"] and not state["alerts"]
    monitor.persist(path, state)
    assert c.get("/v1/monitor").json()["last"]["id"] == run
    assert c.get("/v1/runs").json() == before
    assert not c.get("/v1/runs?drafts=true").json()["items"]
    detail = c.get("/v1/runs/"+run).json()
    assert detail["cost"] is None and not detail["calls"] and not detail["approval"]
    headers = {"If-Match": str(detail["revision"]), "Idempotency-Key": uid()}
    assert c.post("/v1/runs/"+run+"/commands", headers=headers,
                  json={"action":"rerun","reason":"test"}).status_code == 409
    assert c.post("/v1/agents/new/versions", headers={"If-Match":"0","Idempotency-Key":uid()},
                  json={"trial_id":run}).status_code == 409
    monkeypatch.setattr(monitor_api, "now", lambda: ts+MIN)
    assert c.get("/v1/monitor").json()["status"] == "stale"


def test_parallel_probes_and_cleanup(system, monkeypatch):
    c, db, _ = system
    ts = now()
    monkeypatch.setattr(monitor_api, "now", lambda: ts)
    with ThreadPoolExecutor(6) as pool:
        ids = list(pool.map(lambda _: c.post("/v1/monitor/probes").json()["run_id"], range(12)))
    assert len(set(ids)) == 1
    worker.execute(db, worker.claim(db))
    ts += 1441*MIN
    assert c.post("/v1/monitor/probes").json()["run_id"] != ids[0]
    assert c.get("/v1/runs/"+ids[0]).status_code == 404
    with db.connect() as conn:
        assert one(conn, "SELECT count(*) AS n FROM steps").n == 0
        assert one(conn, "SELECT count(*) AS n FROM artifacts").n == 0
        assert one(conn, "SELECT count(*) AS n FROM runs").n == 4


def test_worker_outage_and_recovery(system, monkeypatch):
    c, db, path = system
    normal = c.post("/v1/runs", headers={"Idempotency-Key":uid()}, json={"agent_version":"ai-v1"}).json()
    start = now()
    ts = start
    monkeypatch.setattr(monitor_api, "now", lambda: ts)
    s = monitor.read_state(path)
    for seconds in (0, 32, 121, 181, 301, 482):
        ts = start+seconds*1000
        monitor.sample(c, s, ts)
    assert s["acceptance"]["ok"] and "api" not in s["alerts"]
    assert set(s["alerts"]) == {"worker","queue","dispatch","probe"}
    assert s["alerts"]["probe"]["severity"] == "critical"
    assert s["metrics"]["queued"] == 1
    assert s["metrics"]["probes"] == 2
    monitor.persist(path, s)
    s = monitor.read_state(path)
    while job := worker.claim(db):
        worker.execute(db, job)
    assert c.get(normal["url"]).json()["status"] == "SUCCEEDED"
    ts = start+601_000
    with db.begin() as conn:
        query(conn, "UPDATE gateway_status SET heartbeat=:ts", ts=ts)
    monitor.sample(c, s, ts)
    worker.execute(db, worker.claim(db))
    ts += 1_000
    monitor.sample(c, s, ts)
    assert not s["alerts"] and s["last"]["ok"]
    assert len([e for e in s["events"] if e["severity"]=="resolved"]) == 4
    assert len([e for e in s["events"] if e["key"]=="worker"]) == 2


def test_outage_logged_without_database_and_recovery(system):
    c, _, path = system
    s = monitor.read_state(path)
    ts = now() // MIN * MIN
    def down(req):
        raise httpx.ConnectError("sensitive content")
    with httpx.Client(transport=httpx.MockTransport(down),base_url="http://api") as offline:
        for delta in (0, 60, 120, 130):
            monitor.sample(offline, s, ts+delta*1000)
    assert set(s["alerts"]) == {"api", "acceptance"}
    assert len(s["events"]) == 2
    monitor.persist(path, s)
    assert "sensitive content" not in path.read_text()
    monitor.sample(c, s, ts+3*MIN)
    # HTTP is healthy again, but there is still no verified draft by the deadline.
    assert set(s["alerts"]) == {"probe"}
    assert {e["key"] for e in s["events"] if e["severity"]=="resolved"} == {"api", "acceptance"}


def test_global_stop_no_new_execution(system):
    c, db, path = system
    with db.begin() as conn:
        query(conn,"UPDATE controls SET stopped=1")
    s = monitor.read_state(path)
    monitor.sample(c, s, now())
    assert s["metrics"]["stopped"] and "pending" not in s
    assert c.post("/v1/monitor/probes").json() == {"paused": True}
    assert s["acceptance"]["ok"]


def test_corrupt_download_and_error_rate(system, monkeypatch):
    c, db, path = system
    ts = now()
    s = monitor.read_state(path)
    monitor.sample(c, s, ts)
    worker.execute(db, worker.claim(db))
    get = c.get
    def corrupt(url, **kwargs):
        if url.endswith("/artifact"):
            return httpx.Response(200, text="invalid", request=httpx.Request("GET","http://api"))
        return get(url, **kwargs)
    monkeypatch.setattr(c,"get",corrupt)
    monitor.sample(c, s, ts+2000)
    assert s["alerts"]["probe"]["severity"] == "warning" and not s["last"]["ok"]
    for calls, errors, expected in [(19,4,False),(20,2,False),(20,3,True),(30,0,False)]:
        monitor.check_metrics(s, ts, dict(s["metrics"], calls=calls, errors=errors))
        assert ("models" in s["alerts"]) == expected


def test_receipt_history_missing_minutes_and_expiry(system, monkeypatch):
    c, db, path = system
    s = monitor.read_state(path)
    start = now() // MIN * MIN
    s["started_at"] = start
    monitor.acceptance(c, s, start)
    monitor.acceptance(c, s, start+1)
    def down(req):
        raise httpx.ConnectError("down")
    with httpx.Client(transport=httpx.MockTransport(down),base_url="http://api") as offline:
        monitor.acceptance(offline, s, start+MIN)
        monitor.acceptance(offline, s, start+3*MIN)
    assert len(s["history"]) == 3 and "acceptance" not in s["alerts"]
    s["checked_at"] = start+3*MIN
    monitor.persist(path, s)
    monkeypatch.setattr(monitor_api, "now", lambda: start+4*MIN)
    snapshot = c.get("/v1/monitor").json()
    assert len(snapshot["hours"]) == 24 and "history" not in snapshot
    h = snapshot["hours"][-1]
    assert (h["passed"], h["failed"], h["missing"]) == (1, 2, 1)
    assert sum(hour["missing"] for hour in snapshot["hours"]) == 1
    monitor.acceptance(c, s, start+1444*MIN)
    assert len(s["history"]) == 1
    assert sum(h["missing"] for h in monitor_api.history(s, start+1444*MIN)) == 1439


def test_upgrade_shows_last_readback_before_next_sample():
    old = dict(started_at=MIN, checked_at=4*MIN, acceptance=dict(at=4*MIN, ok=True, ms=9))
    h = monitor_api.history(old, 4*MIN+1000)[-1]
    assert h["passed"] == 1 and h["failed"] == 0 and h["missing"] == 0


def test_monitor_end_to_end_with_auth_required(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "1")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_USER", "admin")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "admin-secret-1")
    monkeypatch.setenv("MONITOR_TOKEN", "monitor-service-secret")
    path = tmp_path / "monitor-auth.json"
    monkeypatch.setenv("MONITOR_FILE", str(path))
    app = create_app(f"sqlite:///{tmp_path}/auth-monitor.db", False)
    with TestClient(app) as c:
        db = app.state.db
        with db.begin() as conn:
            query(conn, "UPDATE runs SET status='CANCELLED'")
        gateway.heartbeat(db)
        assert c.get("/v1/monitor/metrics").status_code == 401
        assert c.get("/v1/monitor/metrics",
                     headers={"X-Monitor-Token": "wrong"}).status_code == 401
        ts = now()
        state = monitor.read_state(path)
        monitor.sample(c, state, ts)
        assert state["acceptance"]["ok"]
        run = state["pending"]["id"]
        assert Activities(db).advance([run, 0]) == 0
        monitor.sample(c, state, ts + 100)
        assert state["last"]["ok"] and not state["alerts"]
        service = {"X-Monitor-Token": "monitor-service-secret"}
        # Service monitor can read its own probe run and artifact.
        probe_detail = c.get("/v1/runs/" + run, headers=service)
        assert probe_detail.status_code == 200 and probe_detail.json()["download"]
        assert c.get(probe_detail.json()["download"], headers=service).status_code == 200
        # It cannot read ordinary task details, artifacts or the workspace listing.
        login = c.post("/v1/auth/login", json={"username": "admin",
                                               "password": "admin-secret-1"})
        admin = {"Authorization": "Bearer " + login.cookies["agentos_session"]}
        c.cookies.clear()
        normal = c.post("/v1/runs", headers={**admin, "Idempotency-Key": uid()},
                        json={"agent_version": "ai-v1", "delivery": "draft"}).json()
        worker.execute(db, worker.claim(db))
        detail = c.get(normal["url"], headers=admin).json()
        assert detail["status"] == "SUCCEEDED" and detail["download"]
        assert c.get(normal["url"], headers=service).status_code == 403
        assert c.get(detail["download"], headers=service).status_code == 403
        assert c.get("/v1/runs", headers=service).status_code == 403
        assert c.get("/v1/audit", headers=service).status_code == 403
