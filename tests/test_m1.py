import hashlib
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import worker
from app.db import query, uid
from app.main import create_app
from app.pipeline import DAY, select, verify


def headers(key=None, rev=None):
    h = {"Idempotency-Key": key or uid()}
    if rev is not None:
        h["If-Match"] = str(rev)
    return h


def drain(engine):
    while job := worker.claim(engine):
        worker.execute(engine, job)


@pytest.fixture
def client(tmp_path):
    app = create_app(f"sqlite:///{tmp_path}/db", embedded=False)
    with TestClient(app) as c:
        drain(app.state.db)
        yield c


def submit(c, scenario="normal", key=None):
    return c.post("/v1/runs", headers=headers(key), json={
        "agent_version": "ai-v1", "input": {"scenario": scenario}})


@pytest.mark.parametrize("mode,status,n", [
    ("normal", "SUCCEEDED", 3), ("partial", "SUCCEEDED", 2),
    ("failure", "FAILED", 1), ("empty", "SUCCEEDED", 0), ("partial_empty", "FAILED", 0)])
def test_coverage(client, mode, status, n):
    response = submit(client, mode)
    assert response.status_code == 202
    drain(client.app.state.db)
    result = client.get(response.json()["url"]).json()
    assert result["status"] == status and len(result["evidence"]) == n
    if status == "FAILED":
        assert result["download"] is None
    else:
        assert len(result["steps"]) == 4
        assert result["draft"] == client.get(result["download"]).text
        if mode == "partial":
            assert "未覆盖来源" in result["draft"]
        if mode == "empty":
            assert "本期无新增" in result["draft"]


def test_idempotent(client):
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: submit(client, key="same").json()["run_id"], range(100)))
    assert len(set(results)) == 1
    assert submit(client, "empty", "same").status_code == 409
    assert client.get("/v1/runs").json()["counts"]["QUEUED"] == 1


def test_publish(client):
    cfg = {"topic": "新能源", "name": "储能动态", "limit": 1}
    trial = client.post("/v1/trials", headers=headers(), json=cfg).json()
    url = "/v1/agents/ai/versions"
    payload = {"trial_id": trial["run_id"]}
    assert client.post(url, headers=headers(rev=1), json=payload).status_code == 409
    drain(client.app.state.db)
    assert client.post(url, headers=headers(rev=1), json=payload).json()["agent_version"] == "ai-v2"
    assert client.post(url, headers=headers(rev=1), json=payload).status_code == 409
    assert client.get(trial["url"]).json()["draft"].count("出处：") == 1
    assert client.get(submit(client).json()["url"]).json()["config"]["topic"] == "人工智能"


def test_takeover(client, monkeypatch):
    url = submit(client).json()["url"]
    engine = client.app.state.db
    job = worker.claim(engine)
    save = worker.save
    def stop_after_commit(*args):
        save(*args)
        raise SystemExit()
    with monkeypatch.context() as patch:
        patch.setattr(worker, "save", stop_after_commit)
        with pytest.raises(SystemExit):
            worker.execute(engine, job)
    with engine.begin() as conn:
        query(conn, "UPDATE runs SET lease_until=0 WHERE status='RUNNING'")
    replacement = worker.claim(engine)
    assert replacement["generation"] > job["generation"]
    assert not save(engine, job, {})
    worker.execute(engine, replacement)
    result = client.get(url).json()
    assert [s["ordinal"] for s in result["steps"]] == [1,2,3,4]
    assert result["status"] == "SUCCEEDED"


def test_commands(client):
    url = submit(client).json()["url"]
    def cmd(action, rev):
        return client.post(url+"/commands", json={"action":action,"reason":"test"}, headers=headers(rev=rev))
    assert cmd("pause",1).json()["status"] == "PAUSED"
    assert cmd("resume",1).status_code == 409
    assert cmd("resume",2).json()["status"] == "QUEUED"
    assert cmd("cancel",3).json()["status"] == "CANCELLED"
    assert cmd("rerun",4).json()["url"] != url


def test_restart(tmp_path):
    url = f"sqlite:///{tmp_path}/restart"
    with TestClient(create_app(url, False)) as c:
        task = submit(c).json()["url"]
        drain(c.app.state.db)
        path = c.get(task).json()["download"]
        sha = c.get(path).headers["X-Content-SHA256"]
    with TestClient(create_app(url, False)) as c:
        assert len(c.get("/v1/runs").json()["items"]) == 4
        assert hashlib.sha256(c.get(path).content).hexdigest() == sha


def test_boundaries():
    rows = [dict(fact=str(i), published_at=i) for i in [-1,0,0,DAY-1,DAY]]
    selected = select(dict(end=DAY, raw=rows, sources=[{"ok":True}]*3))
    assert [r["published_at"] for r in selected["evidence"]] == [0,DAY-1]
    with pytest.raises(ValueError):
        verify(dict(config={"name":"test"}, end=DAY, sources=[], claims=[{}], evidence=[]))


def test_readiness_and_outage_contract(client, monkeypatch):
    from sqlalchemy.exc import OperationalError
    from app import auth

    assert client.get("/ready").json() == {"ready": True}

    def disconnected(*args, **kwargs):
        raise OperationalError("SELECT sensitive_context", {}, RuntimeError("private detail"))

    with monkeypatch.context() as m:
        m.setattr(client.app.state.db, "connect", disconnected)
        response = client.get("/ready")
        assert response.status_code == 503 and response.json() == {"ready": False}
        response = submit(client, key="recoverable")
        assert response.status_code == 503 and response.json()["retryable"]
        assert response.headers["X-Request-ID"] == response.json()["request_id"]
        assert response.headers["Retry-After"] == "2"
        assert "sensitive_context" not in response.text and "private detail" not in response.text

    with monkeypatch.context() as m:
        m.setattr(auth, "resolve", disconnected)
        assert client.get("/ready").status_code == 200
        response = client.post("/v1/tools/example/invoke", headers=headers())
        assert response.status_code == 503 and not response.json()["retryable"]
        assert "Retry-After" not in response.headers

    first = submit(client, key="recoverable")
    assert first.status_code == 202 and first.json() == submit(client, key="recoverable").json()
