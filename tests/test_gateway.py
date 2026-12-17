import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from app import delivery, gateway as gw, worker
from app.db import enqueue, now, one, query, uid
from app.main import create_app
from app.scheduler import tick


@pytest.fixture
def system(tmp_path, monkeypatch):
    app = create_app(f"sqlite:///{tmp_path}/gw", False)
    monkeypatch.setenv("LIVE_DAILY_TOKENS", "30000")
    monkeypatch.setattr(gw, "session", lambda: None)
    with TestClient(app) as c:
        engine = app.state.db
        with engine.begin() as conn:
            query(conn, "UPDATE runs SET status='CANCELLED'")
        gw.heartbeat(engine)
        yield c, engine


def enable(db, monkeypatch):
    auth = dict(id=uid(), expires=now()+3600000,
                key="not-a-real-key", url="https://test.alpha.maas.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setattr(gw, "session", lambda: auth)
    gw.heartbeat(db)
    return auth


def submit(c, model=gw.QWEN, **kwargs):
    data = dict(agent_version="ai-v1",model=model,confirm_live=model in gw.MODELS)
    return c.post("/v1/runs",headers={"Idempotency-Key":uid()},json={**data,**kwargs})


def response(model, items=None):
    sample = gw.REPLAY[model]
    msg = json.dumps(dict(items=sample["items"] if items is None else items))
    return httpx.Response(200,json=dict(model=model,usage=sample["usage"],
                choices=[dict(finish_reason="stop",message=dict(content=msg))]))


def execute(c, db, res):
    assert res.status_code==202,res.text
    task = res.json()
    worker.execute(db,worker.claim(db,task["run_id"]))
    return c.get(task["url"]).json()


@pytest.mark.parametrize("model", ["replay-qwen","replay-deepseek"])
def test_replay(system,model,monkeypatch):
    c,db=system
    monkeypatch.setattr(gw,"request",lambda *_:pytest.fail("Replay must stay offline"))
    r=execute(c,db,submit(c,model))
    assert r["status"]=="SUCCEEDED" and "离线回放" in r["draft"]
    assert len(r["steps"])==4 and not r["calls"] and r["cost"] is None
    assert submit(c,model,agent_version="retail-v1").status_code==422
    assert submit(c,model,input={"scenario":"partial"}).status_code==422


def test_requires_confirmation_and_valid_session(system,monkeypatch):
    c,db=system
    assert submit(c).status_code==409
    enable(db,monkeypatch)
    assert submit(c,confirm_live=False).status_code==422
    assert submit(c,model="arbitrary").status_code==422
    res=submit(c)
    enable(db,monkeypatch)
    r=execute(c,db,res)
    assert r["status"]=="FAILED" and not r["calls"]


@pytest.mark.parametrize("model",gw.MODELS)
def test_paid_contract(system,monkeypatch,model):
    c,db=system
    auth=enable(db,monkeypatch)
    def provider(url,**opts):
        assert url==auth["url"]+"/chat/completions"
        assert opts["headers"]["Authorization"]=="Bearer "+auth["key"]
        assert not opts["follow_redirects"] and not opts["trust_env"]
        assert opts["json"]["model"]==model
        assert opts["json"]["max_tokens"]==1200
        return response(model)
    monkeypatch.setattr(gw.httpx,"post",provider)
    r=execute(c,db,submit(c,model))
    assert r["status"]=="SUCCEEDED" and model in r["draft"]
    assert auth["key"] not in str(r) and auth["id"] not in str(r)
    call=r["calls"][0]
    assert call["prompt_tokens"]==gw.REPLAY[model]["usage"]["prompt_tokens"]
    assert call["reserved"]==0 and not r["cost"]


@pytest.mark.parametrize("error,expected",[(429,"SUCCEEDED"),(503,"SUCCEEDED"),(403,"FAILED"),(401,"FAILED"),(500,"PAUSED")])
def test_switch_only_on_availability_error(system,monkeypatch,error,expected):
    c,db=system
    enable(db,monkeypatch)
    def provider(auth,model,_):
        if model==gw.QWEN:
            return httpx.Response(error,text=auth["key"])
        return response(model)
    monkeypatch.setattr(gw,"request",provider)
    r=execute(c,db,submit(c,fallback=True))
    assert r["status"]==expected
    assert len(r["calls"])==(2 if expected=="SUCCEEDED" else 1)
    if expected=="SUCCEEDED":
        assert gw.DEEPSEEK in r["draft"]
    assert "not-a-real-key" not in str(r)


def test_ambiguous_timeout_never_resends(system,monkeypatch):
    c,db=system
    enable(db,monkeypatch)
    calls=[]
    def provider(*args):
        calls.append(1)
        raise httpx.ReadTimeout("unknown")
    monkeypatch.setattr(gw,"request",provider)
    r=execute(c,db,submit(c,fallback=True))
    assert r["calls"][0]["reserved"]==gw.RESERVE and r["status"]=="PAUSED"
    with db.connect() as conn:
        row=one(conn,"SELECT status FROM model_calls WHERE run_id=:r",r=r["id"])
        assert row.status=="UNKNOWN"
    path="/v1/runs/"+r["id"]
    c.post(path+"/commands",headers={"Idempotency-Key":uid(),"If-Match":str(r["revision"])},
           json={"action":"resume","reason":"check"})
    worker.execute(db,worker.claim(db))
    assert c.get(path).json()["status"]=="PAUSED" and len(calls)==1


def test_bad_citation_still_billed(system,monkeypatch):
    c,db=system
    enable(db,monkeypatch)
    monkeypatch.setattr(gw,"request",lambda *args: response(gw.QWEN, []))
    r=execute(c,db,submit(c,fallback=True))
    assert r["status"]=="FAILED" and not r["download"]
    assert r["calls"][0]["status"]=="INVALID" and r["calls"][0]["completion_tokens"]>0


def test_resume_after_response_does_not_rebill(system,monkeypatch):
    c,db=system
    enable(db,monkeypatch)
    calls=[]
    def provider(*args):
        calls.append(1)
        return response(gw.QWEN)
    monkeypatch.setattr(gw,"request",provider)
    info=submit(c).json()
    save=worker.save
    def crash(engine,job,state):
        if state["cursor"]==3:
            raise SystemExit()
        return save(engine,job,state)
    with monkeypatch.context() as patch:
        patch.setattr(worker,"save",crash)
        with pytest.raises(SystemExit):
            worker.execute(db,worker.claim(db))
    with db.begin() as conn:
        query(conn,"UPDATE runs SET lease_until=0")
    worker.execute(db,worker.claim(db))
    assert c.get(info["url"]).json()["status"]=="SUCCEEDED" and len(calls)==1


def test_budget_race(system,monkeypatch):
    c,db=system
    monkeypatch.setenv("LIVE_DAILY_TOKENS",str(gw.RESERVE))
    enable(db,monkeypatch)
    monkeypatch.setattr(gw,"request",lambda *_:response(gw.QWEN))
    tasks=[submit(c) for _ in range(5)]
    with ThreadPoolExecutor(5) as pool:
        results=list(pool.map(lambda t:execute(c,db,t),tasks))
    assert sum(r["status"]=="SUCCEEDED" for r in results)==1
    assert sum(r["status"]=="PAUSED" for r in results)==4


def test_schedule_ends_with_session(system,monkeypatch):
    c,db=system
    enable(db,monkeypatch)
    result=c.post("/v1/schedules",headers={"Idempotency-Key":uid()},
                  json=dict(agent_version="ai-v1",model=gw.QWEN,confirm_live=True,cron="* * * * *"))
    assert result.is_success,result.text
    tick(db,result.json()["times"][0])
    assert c.get("/v1/runs?status=QUEUED").json()["items"][0]["model"]==gw.QWEN
    enable(db,monkeypatch)
    tick(db)
    assert not c.get("/v1/schedules").json()[0]["enabled"]


def test_session_file_expires(tmp_path,monkeypatch):
    from app import session
    path=tmp_path/"session.json"
    monkeypatch.setattr(session,"PATH",path)
    data=dict(url="https://test.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
              key="not-a-key",expires=now()+60000,id="one")
    path.write_text(json.dumps(data))
    assert session.session()==data
    path.write_text(json.dumps(dict(data,url=data["url"]+"?redirect=test")))
    assert session.session() is None
    path.write_text(json.dumps(dict(data,expires=0)))
    assert session.session() is None and not path.exists()


def test_no_schedule_outside_session(system,monkeypatch):
    c,db=system
    enable(db,monkeypatch)
    result=c.post("/v1/schedules",headers={"Idempotency-Key":uid()},
                  json=dict(agent_version="ai-v1",model=gw.QWEN,confirm_live=True,cron="0 0 29 2 *"))
    assert result.status_code==422


def test_abstain_when_empty(system,monkeypatch):
    c,db=system
    enable(db,monkeypatch)
    monkeypatch.setattr(gw,"request",lambda *_:pytest.fail("No data must never result in billing"))
    r=execute(c,db,submit(c,input={"scenario":"empty"}))
    assert r["status"]=="SUCCEEDED" and r["calls"]==[]


def test_availability_retry_waits_and_recovers_same_model(system, monkeypatch):
    c, db = system
    enable(db, monkeypatch)
    state = {"fail": True}
    calls = []
    def provider(auth, model, _):
        calls.append(model)
        return httpx.Response(503) if state["fail"] else response(model)
    monkeypatch.setattr(gw, "request", provider)
    first = submit(c, model=gw.QWEN, fallback=False)
    assert first.status_code == 202
    run_id = first.json()["run_id"]
    worker.execute(db, worker.claim(db, run_id))
    waiting = c.get(first.json()["url"]).json()
    assert waiting["status"] == "RETRY_WAIT" and "等待" in waiting["error"]
    assert calls == [gw.QWEN]
    with db.begin() as conn:
        query(conn, "UPDATE runs SET retry_at=0 WHERE id=:id", id=run_id)
    state["fail"] = False
    worker.execute(db, worker.claim(db, run_id))
    detail = c.get(first.json()["url"]).json()
    assert detail["status"] == "SUCCEEDED", detail
    assert calls == [gw.QWEN, gw.QWEN]
    assert [x["status"] for x in detail["calls"]] == ["UNAVAILABLE", "OK"]


def test_online_token_budget_is_isolated_by_workspace(system, monkeypatch):
    c, db = system
    monkeypatch.setenv("LIVE_DAILY_TOKENS", str(gw.RESERVE))
    auth = enable(db, monkeypatch)
    monkeypatch.setattr(gw, "request", lambda *_: response(gw.QWEN))
    first = execute(c, db, submit(c))
    assert first["status"] == "SUCCEEDED"
    exhausted = execute(c, db, submit(c))
    assert exhausted["status"] == "PAUSED" and "额度" in exhausted["error"]
    with db.begin() as conn:
        query(conn, """INSERT INTO workspaces(id,name,created_at,allow_session)
            VALUES('team-b','团队 B',:ts,0)""", ts=now())
        task = enqueue(conn, "ai-v1", {"name": "跨区在线", "topic": "人工智能", "limit": 1},
                       "normal", workspace="team-b")
        query(conn, "UPDATE runs SET model=:m,fallback=0,session_id=:sid WHERE id=:id",
              m=gw.QWEN, sid=auth["id"], id=task["run_id"])
    # A workspace not explicitly authorized must not borrow the operator session.
    worker.execute(db, worker.claim(db, task["run_id"]))
    with db.connect() as conn:
        row = one(conn, "SELECT status,error FROM runs WHERE id=:id", id=task["run_id"])
    assert row.status == "FAILED" and "未授权" in row.error
    # Once explicitly authorized, the session is usable for that workspace.
    with db.begin() as conn:
        query(conn, "UPDATE workspaces SET allow_session=1 WHERE id='team-b'")
        task = enqueue(conn, "ai-v1", {"name": "跨区在线", "topic": "人工智能", "limit": 1},
                       "normal", workspace="team-b")
        query(conn, "UPDATE runs SET model=:m,fallback=0,session_id=:sid WHERE id=:id",
              m=gw.QWEN, sid=auth["id"], id=task["run_id"])
    worker.execute(db, worker.claim(db, task["run_id"]))
    with db.connect() as conn:
        row = one(conn, "SELECT status,error FROM runs WHERE id=:id", id=task["run_id"])
    assert row.status == "SUCCEEDED", row.error


def test_simulated_ledger_budget_is_isolated_by_workspace(system):
    c, db = system
    with db.begin() as conn:
        query(conn, "INSERT INTO workspaces(id,name,created_at) VALUES('team-b','团队 B',:ts)",
              ts=now())
        team = enqueue(conn, "ai-v1", {"name": "团队", "topic": "人工智能", "limit": 1},
                       "normal", workspace="team-b")["run_id"]
        default = enqueue(conn, "ai-v1", {"name": "默认", "topic": "人工智能", "limit": 1},
                          "normal", workspace="default")["run_id"]
        another = enqueue(conn, "ai-v1", {"name": "另一个", "topic": "人工智能", "limit": 1},
                          "normal")["run_id"]
    for run_id in (team, default, another):
        assert delivery.reserve(db, worker.claim(db, run_id))
    with db.connect() as conn:
        assert delivery.budget(conn, now(), "team-b")["used"] == 2
        assert delivery.budget(conn, now(), "default")["used"] == 4


def test_persistent_attempt_cap_survives_restart_and_cooldown(tmp_path, monkeypatch):
    monkeypatch.setenv("CIRCUIT_THRESHOLD", "1")
    monkeypatch.setenv("CIRCUIT_COOLDOWN_MS", "60000")
    monkeypatch.setenv("LIVE_DAILY_TOKENS", str(gw.RESERVE * 20))
    monkeypatch.setattr(gw, "now", lambda: now())
    auth = dict(id=uid(), expires=now() + 3_600_000, key="not-a-real-key",
                url="https://test.alpha.maas.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setattr(gw, "session", lambda: auth)
    calls = []
    def provider(a, model, text):
        calls.append(model)
        return httpx.Response(429)
    monkeypatch.setattr(gw, "request", provider)
    url = f"sqlite:///{tmp_path}/restart.db"

    app = create_app(url, False)
    with TestClient(app) as c:
        db = app.state.db
        with db.begin() as conn:
            query(conn, "UPDATE runs SET status='CANCELLED'")
        gw.heartbeat(db)
        res = submit(c, model=gw.QWEN, fallback=False)
        assert res.status_code == 202
        run_id = res.json()["run_id"]
        run_url = res.json()["url"]
        worker.execute(db, worker.claim(db, run_id))
        detail = c.get(run_url).json()
        assert detail["status"] == "RETRY_WAIT" and calls == [gw.QWEN]
        with db.connect() as conn:
            assert one(conn, "SELECT count(*) AS n FROM model_calls WHERE run_id=:r",
                       r=run_id).n == 1

    # Reopen the same database: attempts and run state must survive a Worker restart.
    app = create_app(url, False)
    with TestClient(app) as c:
        db = app.state.db
        gw.heartbeat(db)
        for expected in (2, 3, 4):
            with db.begin() as conn:
                query(conn, "UPDATE runs SET retry_at=0 WHERE id=:id", id=run_id)
                # Simulate the breaker cooldown elapsing without clearing counters.
                query(conn, "UPDATE model_breakers SET probe_until=0 WHERE workspace_id='default'")
            worker.execute(db, worker.claim(db, run_id))
            detail = c.get(run_url).json()
            assert detail["status"] == "RETRY_WAIT", detail
            assert len(calls) == expected
        with db.begin() as conn:
            query(conn, "UPDATE runs SET retry_at=0 WHERE id=:id", id=run_id)
            query(conn, "UPDATE model_breakers SET probe_until=0 WHERE workspace_id='default'")
        worker.execute(db, worker.claim(db, run_id))
        detail = c.get(run_url).json()
        assert detail["status"] == "FAILED" and "次数上限" in detail["error"]
        assert len(calls) == 5
        with db.connect() as conn:
            assert one(conn, "SELECT count(*) AS n FROM model_calls WHERE run_id=:r",
                       r=run_id).n == 5


def test_attempt_cap_shared_by_primary_and_fallback(system, monkeypatch):
    c, db = system
    monkeypatch.setenv("CIRCUIT_THRESHOLD", "10")
    enable(db, monkeypatch)
    calls = []
    def provider(a, model, text):
        calls.append(model)
        return httpx.Response(429)
    monkeypatch.setattr(gw, "request", provider)
    res = submit(c, fallback=True)
    assert res.status_code == 202
    run_id, run_url = res.json()["run_id"], res.json()["url"]
    for _ in range(6):
        with db.begin() as conn:
            query(conn, "UPDATE runs SET retry_at=0 WHERE id=:id", id=run_id)
        job = worker.claim(db, run_id)
        if not job:
            break
        worker.execute(db, job)
        detail = c.get(run_url).json()
        if detail["status"] == "FAILED":
            break
    detail = c.get(run_url).json()
    assert detail["status"] == "FAILED" and "次数上限" in detail["error"]
    assert len(calls) == 5
    assert calls == [gw.QWEN, gw.DEEPSEEK, gw.QWEN, gw.DEEPSEEK, gw.QWEN]
    with db.connect() as conn:
        assert one(conn, "SELECT count(*) AS n FROM model_calls WHERE run_id=:r",
                   r=run_id).n == 5


def test_breakers_are_isolated_by_workspace_provider_and_route(system, monkeypatch):
    c, db = system
    monkeypatch.setenv("CIRCUIT_THRESHOLD", "2")
    ts = now()
    with db.begin() as conn:
        for _ in range(2):
            gw.breaker_result(conn, gw.QWEN, False, True, ts, workspace="default",
                              provider="session", route="primary")
    with db.begin() as conn:
        blocked = gw.breaker_allow(conn, gw.QWEN, ts + 10, workspace="default",
                                   provider="session", route="primary")
        assert blocked[0] is False and blocked[1] is False
        assert gw.breaker_allow(conn, gw.QWEN, ts + 10, workspace="team-b",
                                provider="session", route="primary")[0] is True
        assert gw.breaker_allow(conn, gw.QWEN, ts + 10, workspace="default",
                                provider="aliyun-maas", route="primary")[0] is True
        assert gw.breaker_allow(conn, gw.QWEN, ts + 10, workspace="default",
                                provider="session", route="fallback")[0] is True


def test_two_workspaces_two_workers_ten_reservations_no_overspend(tmp_path, monkeypatch):
    from app.db import database
    monkeypatch.setenv("LIVE_DAILY_TOKENS", str(gw.RESERVE * 3))
    auth = dict(id=uid(), expires=now() + 3_600_000, key="not-a-real-key",
                url="https://test.alpha.maas.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setattr(gw, "session", lambda: auth)
    url = f"sqlite:///{tmp_path}/quota.db"
    app = create_app(url, False)
    with TestClient(app) as c:
        db = app.state.db
        with db.begin() as conn:
            query(conn, "UPDATE runs SET status='CANCELLED'")
            query(conn, """INSERT INTO workspaces(id,name,created_at,allow_session)
                VALUES('team-b','团队 B',:ts,1)""", ts=now())
            runs = []
            for index in range(10):
                workspace = "default" if index % 2 == 0 else "team-b"
                task = enqueue(conn, "ai-v1", {"name": "并发额度", "topic": "人工智能",
                                               "limit": 1}, "normal", workspace=workspace)
                query(conn, """UPDATE runs SET status='RUNNING',generation=1,lease_until=:until,
                    model=:m,fallback=0,session_id=:sid,delivery='draft' WHERE id=:id""",
                      until=now() + 120000, m=gw.QWEN, sid=auth["id"], id=task["run_id"])
                runs.append((workspace, task["run_id"]))
        engines = [database(url), database(url)]
        try:
            def reserve(index):
                workspace, run_id = runs[index]
                engine = engines[index % 2]
                job = {"id": run_id, "generation": 1, "model": gw.QWEN,
                       "fallback": False, "workspace_id": workspace}
                try:
                    gw.begin(engine, job, "compose")
                    return workspace, True
                except gw.Halt:
                    return workspace, False
            with ThreadPoolExecutor(max_workers=10) as pool:
                results = list(pool.map(reserve, range(10)))
            for workspace in ("default", "team-b"):
                assert sum(1 for ws, ok in results if ws == workspace and ok) == 3
                with db.connect() as conn:
                    reserved = one(conn, """SELECT coalesce(sum(mc.reserved),0) AS n
                        FROM model_calls mc JOIN runs r ON r.id=mc.run_id
                        WHERE r.workspace_id=:ws""", ws=workspace).n
                assert reserved == gw.RESERVE * 3
                assert reserved <= gw.limit()
            with db.connect() as conn:
                assert one(conn, "SELECT count(*) AS n FROM model_calls").n == 6
        finally:
            for engine in engines:
                engine.dispose()


def test_bound_session_waits_for_its_worker(system, monkeypatch):
    c, db = system
    auth = dict(id=uid(), expires=now() + 3600000, key="fixture")
    monkeypatch.setattr(gw, "session", lambda: auth)
    gw.heartbeat(db, worker_id="A")
    task = submit(c).json()
    plan = c.post("/v1/schedules", headers={"Idempotency-Key": uid()},
                  json=dict(agent_version="ai-v1", model=gw.QWEN, confirm_live=True,
                            cron="* * * * *")).json()
    monkeypatch.setattr(gw, "session", lambda: None)
    gw.heartbeat(db, worker_id="B")
    tick(db, now() + 16000)
    assert c.get("/v1/schedules").json()[0]["enabled"]
    assert worker.claim(db, task["run_id"]) is None
    assert c.get(task["url"]).json()["status"] == "QUEUED"
    gw.heartbeat(db, worker_id="A")
    assert submit(c).status_code == 409
    assert worker.claim(db, task["run_id"]) is None
    monkeypatch.setattr(gw, "session", lambda: auth)
    monkeypatch.setattr(gw, "request", lambda *_: response(gw.QWEN))
    gw.heartbeat(db, worker_id="A")
    worker.execute(db, worker.claim(db, task["run_id"]))
    assert c.get(task["url"]).json()["status"] == "SUCCEEDED"
    tick(db, plan["times"][0])
    assert c.get("/v1/schedules").json()[0]["enabled"]
    tick(db, auth["expires"] + 1)
    assert not c.get("/v1/schedules").json()[0]["enabled"]
