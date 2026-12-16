import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import auth, gateway as gw, worker
from app.db import enqueue, now, one, query, uid
from app.main import create_app
from app.scheduler import tick


@pytest.fixture
def system(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIAL_KEY", "test-master-key-1234567890")
    monkeypatch.setenv("LIVE_DAILY_TOKENS", "30000")
    monkeypatch.setenv("CIRCUIT_THRESHOLD", "3")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_MS", "1000")
    monkeypatch.setattr(gw, "session", lambda: None)
    app = create_app(f"sqlite:///{tmp_path}/cred.db", False)
    with TestClient(app) as c:
        engine = app.state.db
        with engine.begin() as conn:
            query(conn, "UPDATE runs SET status='CANCELLED'")
        gw.heartbeat(engine)
        yield c, engine


def post(c, path, body, headers=None, rev=None):
    h = {"Idempotency-Key": uid(), **(headers or {})}
    if rev is not None:
        h["If-Match"] = str(rev)
    return c.post("/v1/" + path, headers=h, json=body)


def response(model):
    sample = gw.REPLAY[model]
    import json
    msg = json.dumps(dict(items=sample["items"]))
    return httpx.Response(200, json=dict(model=model, usage=sample["usage"],
                choices=[dict(finish_reason="stop", message=dict(content=msg))]))


def submit(c, model=gw.QWEN, **kwargs):
    return post(c, "runs", dict(agent_version="ai-v1", model=model,
                                confirm_live=model in gw.MODELS, **kwargs))


def test_credential_api_and_encrypted_runs(system, monkeypatch):
    c, db = system
    key = "secret-provider-key-987654"
    url = "https://test.alpha.maas.aliyuncs.com/compatible-mode/v1"
    created = post(c, "models/credentials", {"model": gw.QWEN, "url": url, "api_key": key})
    assert created.status_code == 201, created.text
    meta = created.json()
    assert meta["key_hint"] == "****7654"
    assert key not in str(meta)
    with db.connect() as conn:
        stored = one(conn, "SELECT secret FROM model_credentials WHERE id=:id", id=meta["id"]).secret
    assert key not in stored and stored.startswith("v1:")
    audit = c.get("/v1/audit").json()["items"]
    assert key not in str(audit)
    # Submit and run using the long-lived credential (no short session).
    seen = []
    def provider(auth, model, text):
        seen.append((auth["url"], auth["key"], model))
        return response(model)
    monkeypatch.setattr(gw, "request", provider)
    res = submit(c, fallback=False)
    assert res.status_code == 202, res.text
    worker.execute(db, worker.claim(db, res.json()["run_id"]))
    detail = c.get(res.json()["url"]).json()
    assert detail["status"] == "SUCCEEDED", detail
    assert seen == [(url, key, gw.QWEN)]
    assert key not in str(detail)
    # Usage counters exposed to another workspace must not include this run.
    with db.connect() as conn:
        assert gw.overview(conn, "other")["usage"] == []
        assert gw.overview(conn, "default")["usage"]
    # Rotate the secret; revision mismatch is rejected.
    rotated = post(c, f"models/credentials/{meta['id']}/rotate",
                   {"api_key": "rotated-provider-key-1111"}, rev=meta["revision"])
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["revision"] == meta["revision"] + 1
    assert post(c, f"models/credentials/{meta['id']}/rotate",
                {"api_key": "another-provider-key-2222"}, rev=1).status_code == 409
    seen.clear()
    res = submit(c)
    worker.execute(db, worker.claim(db, res.json()["run_id"]))
    assert c.get(res.json()["url"]).json()["status"] == "SUCCEEDED"
    assert seen[0][1] == "rotated-provider-key-1111"
    # A schedule can bind the long-lived credential without a session window.
    sched = post(c, "schedules", {"agent_version": "ai-v1", "model": gw.QWEN,
                                  "confirm_live": True, "cron": "0 8 * * *"})
    assert sched.status_code == 201, sched.text
    assert len(sched.json()["times"]) == 5
    assert c.get("/v1/schedules").json()[0]["enabled"] == 1
    # Disable the credential: new paid runs are rejected and schedules deactivate.
    switched = post(c, f"models/credentials/{meta['id']}/switch", {"active": False},
                    rev=rotated.json()["revision"])
    assert switched.status_code == 200
    assert submit(c).status_code == 409
    tick(db, now())
    assert c.get("/v1/schedules").json()[0]["enabled"] == 0
    # Invalid token/key handling and missing master key.
    assert post(c, "models/credentials", {"model": gw.QWEN, "url": "http://insecure.example/v1",
                                          "api_key": key}).status_code == 422
    monkeypatch.delenv("CREDENTIAL_KEY")
    assert post(c, "models/credentials", {"model": gw.QWEN, "url": url,
                                          "api_key": key}).status_code == 409


def test_credential_decrypt_tamper_fails_run(system, monkeypatch):
    c, db = system
    meta = post(c, "models/credentials", {
        "model": gw.QWEN, "url": "https://test.alpha.maas.aliyuncs.com/compatible-mode/v1",
        "api_key": "secret-provider-key-987654"}).json()
    res = submit(c)
    assert res.status_code == 202
    with db.begin() as conn:
        query(conn, "UPDATE model_credentials SET secret='v1:broken' WHERE id=:id", id=meta["id"])
    monkeypatch.setattr(gw, "request", lambda *_: pytest.fail("must not call provider"))
    worker.execute(db, worker.claim(db))
    detail = c.get(res.json()["url"]).json()
    assert detail["status"] == "FAILED" and "凭证" in detail["error"]


def enable_session(db, monkeypatch):
    auth = dict(id=uid(), expires=now() + 3_600_000, key="session-key-000",
                url="https://test.alpha.maas.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setattr(gw, "session", lambda: auth)
    gw.heartbeat(db)
    return auth


def test_circuit_opens_after_retryable_failures_and_probes(system, monkeypatch):
    c, db = system
    enable_session(db, monkeypatch)
    clock = now()
    monkeypatch.setattr(gw, "now", lambda: clock)
    calls = []
    def flaky(auth, model, text):
        calls.append(model)
        return httpx.Response(429)
    monkeypatch.setattr(gw, "request", flaky)
    for _ in range(3):
        res = submit(c)
        assert res.status_code == 202, res.text
        worker.execute(db, worker.claim(db, res.json()["run_id"]))
    with db.connect() as conn:
        row = one(conn, """SELECT * FROM model_breakers
            WHERE workspace_id='default' AND provider='session' AND route='primary' AND model=:m""",
                  m=gw.QWEN)
    assert row.state == "open" and row.failures == 3
    assert len(calls) == 3
    # While open, the breaker blocks the call before contacting the provider.
    blocked = submit(c)
    worker.execute(db, worker.claim(db, blocked.json()["run_id"]))
    detail = c.get(blocked.json()["url"]).json()
    assert detail["status"] == "RETRY_WAIT" and "熔断" in detail["error"]
    assert len(calls) == 3
    # After cooldown one probe is allowed.
    clock += 2000
    monkeypatch.setattr(gw, "request", lambda auth, model, text: response(model))
    probe_run = submit(c)
    worker.execute(db, worker.claim(db, probe_run.json()["run_id"]))
    with db.connect() as conn:
        row = one(conn, """SELECT * FROM model_breakers
            WHERE workspace_id='default' AND provider='session' AND route='primary' AND model=:m""",
                  m=gw.QWEN)
        probe = one(conn, "SELECT probe FROM model_calls WHERE model=:m ORDER BY started_at DESC LIMIT 1", m=gw.QWEN)
    assert row.state == "closed" and row.failures == 0
    assert probe.probe == 1
    # Half-open permits only one probe at a time.
    with db.begin() as conn:
        query(conn, """UPDATE model_breakers SET state='open',failures=5,opened_at=:t,probe_until=:u
            WHERE workspace_id='default' AND provider='session' AND route='primary' AND model=:m""",
              t=clock, u=clock + 1000, m=gw.QWEN)
    with db.begin() as conn:
        first = gw.breaker_allow(conn, gw.QWEN, clock + 2000, workspace="default",
                                 provider="session", route="primary")
        second = gw.breaker_allow(conn, gw.QWEN, clock + 2000, workspace="default",
                                  provider="session", route="primary")
    assert first == (True, True, 0) and second[0] is False and second[1] is False


def test_fallback_skips_open_circuit(system, monkeypatch):
    c, db = system
    enable_session(db, monkeypatch)
    ts = now()
    with db.begin() as conn:
        query(conn, """INSERT INTO model_breakers(workspace_id,provider,route,model,state,failures,opened_at,probe_until,updated_at)
            VALUES('default','session','primary',:m,'open',5,:ts,:until,:ts)""",
              m=gw.QWEN, ts=ts, until=ts + 60_000)
    seen = []
    def provider(auth, model, text):
        seen.append(model)
        return response(model)
    monkeypatch.setattr(gw, "request", provider)
    res = submit(c, fallback=True)
    assert res.status_code == 202
    job = worker.claim(db)
    worker.execute(db, job)
    detail = c.get(res.json()["url"]).json()
    assert detail["status"] == "SUCCEEDED", detail
    assert seen == [gw.DEEPSEEK]
    assert [x["model"] for x in detail["calls"]] == [gw.DEEPSEEK]


def test_credential_idempotency_across_revisions(system):
    c, _ = system
    url = "https://test.alpha.maas.aliyuncs.com/compatible-mode/v1"
    secret = "secret-provider-key-987654"
    body = {"model": gw.QWEN, "url": url, "api_key": secret}
    created = c.post("/v1/models/credentials", json=body,
                     headers={"Idempotency-Key": "cred-create"})
    assert created.status_code == 201
    # Same key with different secret content must conflict rather than replay.
    changed = c.post("/v1/models/credentials",
                     json=dict(body, api_key="different-provider-key-1234"),
                     headers={"Idempotency-Key": "cred-create"})
    assert changed.status_code == 409
    meta = created.json()
    rotated = c.post(f"/v1/models/credentials/{meta['id']}/rotate",
                     json={"api_key": "rotated-provider-key-1111"},
                     headers={"Idempotency-Key": "rot-key", "If-Match": str(meta["revision"])})
    assert rotated.status_code == 200
    # Same rotate key and revision with a different secret also conflicts.
    changed_rotate = c.post(f"/v1/models/credentials/{meta['id']}/rotate",
                            json={"api_key": "different-rotated-key-9999"},
                            headers={"Idempotency-Key": "rot-key",
                                     "If-Match": str(meta["revision"])})
    assert changed_rotate.status_code == 409
    # Same idempotency key with a different target revision must conflict.
    stale = c.post(f"/v1/models/credentials/{meta['id']}/rotate",
                   json={"api_key": "another-provider-key-2222"},
                   headers={"Idempotency-Key": "rot-key",
                            "If-Match": str(rotated.json()["revision"])})
    assert stale.status_code == 409
    audit_text = json.dumps(c.get("/v1/audit").json()["items"], ensure_ascii=False)
    for raw in (secret, "different-provider-key-1234", "rotated-provider-key-1111",
                "different-rotated-key-9999"):
        assert raw not in audit_text
    for purpose, value in (
            (f"credential.create:{gw.QWEN}:{url}", secret),
            (f"credential.rotate:{meta['id']}:{meta['revision']}", "rotated-provider-key-1111")):
        assert auth.sensitive_digest(value, purpose) not in audit_text
    switched = c.post(f"/v1/models/credentials/{meta['id']}/switch",
                      json={"active": False},
                      headers={"Idempotency-Key": "switch-key",
                               "If-Match": str(rotated.json()["revision"])})
    assert switched.status_code == 200
    stale_switch = c.post(f"/v1/models/credentials/{meta['id']}/switch",
                          json={"active": False},
                          headers={"Idempotency-Key": "switch-key",
                                   "If-Match": str(switched.json()["revision"])})
    assert stale_switch.status_code == 409


def test_bound_credential_cannot_cross_workspace(system, monkeypatch):
    c, db = system
    meta = post(c, "models/credentials", {
        "model": gw.QWEN, "url": "https://test.alpha.maas.aliyuncs.com/compatible-mode/v1",
        "api_key": "secret-provider-key-987654"}).json()
    with db.begin() as conn:
        query(conn, "INSERT INTO workspaces(id,name,created_at) VALUES('team-b','团队 B',:ts)",
              ts=now())
    with db.begin() as conn:
        task = enqueue(conn, "ai-v1", {"name": "跨区", "topic": "人工智能", "limit": 1},
                       "normal", workspace="team-b")
        query(conn, "UPDATE runs SET model=:m,fallback=0,credential_id=:cid WHERE id=:id",
              m=gw.QWEN, cid=meta["id"], id=task["run_id"])
    monkeypatch.setattr(gw, "request", lambda *_: pytest.fail("must not use another workspace credential"))
    worker.execute(db, worker.claim(db, task["run_id"]))
    detail = c.get(task["url"])
    # The default-workspace caller cannot see team-b's run; inspect storage directly.
    assert detail.status_code == 404
    with db.connect() as conn:
        row = one(conn, "SELECT status,error FROM runs WHERE id=:id", id=task["run_id"])
    assert row.status == "FAILED" and "凭证" in row.error
