import json
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from app import gateway as gw, worker
from app.db import now, query, uid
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
