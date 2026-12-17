from email.utils import formatdate

import httpx
import pytest
from fastapi.testclient import TestClient

from app import worker, research as rs, gateway
from app.db import now, uid, query
from app.main import create_app
from app.scheduler import tick

CONFIG=dict(topic="公开调研",name="公开行业简报",goal="跟踪智能体最新进展",days=7,feeds=["openai","hf","tc"],limit=3)
URLS={"openai":"https://openai.com/index/agent-news","hf":"https://huggingface.co/blog/new-agents",
      "tc":"https://techcrunch.com/2026/12/14/agent-blog/"}


def rss(key,title,url=None):
    stamp=formatdate(now()/1000-3600,usegmt=True)
    return f"""<rss><channel><item><title>{title}</title><link>{url or URLS[key]}</link>
    <pubDate>{stamp}</pubDate><description>New agent features for business.</description>
    </item></channel></rss>"""


def fetch(key,url):
    if url==rs.FEEDS[key][1]:
        return rss(key,key+" Agent updates")
    return "<nav><p>agent navigation</p></nav><p>A research agent now has a new feature for reading public feeds.</p>"


@pytest.fixture
def setup(tmp_path,monkeypatch):
    monkeypatch.setattr(rs,"fetch",fetch)
    app=create_app(f"sqlite:///{tmp_path}/test",False)
    with TestClient(app) as c:
        db=app.state.db
        with db.begin() as con:
            query(con,"UPDATE runs SET status='CANCELLED'")
        yield c,db


def post(c,path,data,v=None):
    headers={"Idempotency-Key":uid()}
    if v is not None:
        headers["If-Match"]=str(v)
    return c.post("/v1/"+path,json=data,headers=headers)


def trial(c,db,cfg=CONFIG):
    r=post(c,"trials",cfg)
    assert r.is_success,r.text
    worker.execute(db,worker.claim(db))
    return c.get(r.json()["url"]).json()


def test_published_research_schedule_and_library(setup):
    c,db=setup
    r=trial(c,db)
    assert r["status"]=="SUCCEEDED" and len(r["steps"])==6
    assert r["cost"] is None and not r["calls"]
    assert "网页正文" in r["draft"] and "navigation" not in r["draft"]
    assert all(url in r["draft"] for url in URLS.values())
    v=post(c,"agents/new/versions",{"trial_id":r["id"]},0).json()["agent_version"]
    assert post(c,"runs",{"agent_version":v,"model":"replay-qwen"}).status_code==422
    p=post(c,"schedules",{"agent_version":v,"cron":"* * * * *"}).json()
    tick(db,p["times"][0])
    job=worker.claim(db)
    assert job["due_at"]==p["times"][0]
    worker.execute(db,job)
    library=c.get("/v1/research/library").json()["items"]
    assert len(library)==3 and all(x["run_id"]==job["id"] for x in library)
    assert len(c.get("/v1/research/library",params={"search":"OPENAI"}).json()["items"])==1
    assert c.get("/v1/research/library",params={"search":"%"}).json()["items"]==[]


def test_retry_and_fallback(setup,monkeypatch):
    counts=[]
    def unstable(key,url):
        if key=="tc":
            raise httpx.ConnectTimeout("offline")
        if key=="hf" and not counts:
            counts.append(1)
            raise httpx.ReadTimeout("timeout")
        if url in URLS.values():
            raise httpx.ConnectTimeout("article offline")
        return fetch(key,url)
    monkeypatch.setattr(rs,"fetch",unstable)
    r=trial(*setup)
    assert counts and r["status"]=="SUCCEEDED" and "未能读取的来源" in r["draft"]
    assert all(x["mode"]=="订阅摘要" for x in r["evidence"])


def test_low_coverage(setup,monkeypatch):
    def bad(key,url):
        return fetch(key,url) if key=="hf" else "<!DOCTYPE rss><rss/>"
    monkeypatch.setattr(rs,"fetch",bad)
    r=trial(*setup)
    assert r["status"]=="FAILED" and not r["draft"]


def test_empty_and_invalid_configuration(setup):
    c,db=setup
    r=trial(c,db,dict(CONFIG,goal="只查“紫外光刻”"))
    assert r["status"]=="SUCCEEDED" and "没有匹配" in r["draft"]
    assert post(c,"trials",dict(CONFIG,feeds=["hf","hf"])).status_code==422
    assert post(c,"trials",dict(CONFIG,feeds=["hf","custom"])).status_code==422
    assert post(c,"trials",dict(CONFIG,days=31)).status_code==422


@pytest.mark.parametrize("url",["http://openai.com/index/x","https://openai.com.evil.invalid/index/x",
                                "https://openai.com/index/x?link=other","https://example.com/index/x",
                                "https://openai.com/index/../admin"])
def test_publisher_boundaries(url):
    assert not rs.safe_link("openai",url)
    with pytest.raises(ValueError):
        rs.parse_feed("openai",rss("openai","bad",url),0,now())


def test_recovery_does_not_refetch(setup,monkeypatch):
    c,db=setup
    task=post(c,"trials",CONFIG).json()
    save=worker.save
    def crash(engine,job,state):
        result=save(engine,job,state)
        if state["cursor"]==4:
            raise SystemExit()
        return result
    with monkeypatch.context() as m:
        m.setattr(worker,"save",crash)
        with pytest.raises(SystemExit):
            worker.execute(db,worker.claim(db))
    with db.begin() as con:
        query(con,"UPDATE runs SET lease_until=0")
    monkeypatch.setattr(rs,"fetch",lambda *_:pytest.fail("Unexpected second fetch"))
    worker.execute(db,worker.claim(db))
    result=c.get(task["url"]).json()
    assert result["status"]=="SUCCEEDED" and len(result["steps"])==6


def test_gateway_uses_public_evidence(setup,monkeypatch):
    c,db=setup
    r=trial(c,db)
    v=post(c,"agents/new/versions",{"trial_id":r["id"]},0).json()["agent_version"]
    monkeypatch.setattr(gateway,"session",lambda:dict(id="mock",key="dummy-token",expires=now()+60000))
    gateway.heartbeat(db)
    def provider(auth,model,text):
        assert CONFIG["goal"] in text and "根据合成资料" not in text
        items=[dict(id=x["id"],fact=x["fact"][:50],impact="查阅来源") for x in r["evidence"]]
        import json
        return httpx.Response(200,json=dict(model=model,usage=dict(prompt_tokens=200,completion_tokens=40),
            choices=[dict(finish_reason="stop",message=dict(content=json.dumps(dict(items=items))))]))
    monkeypatch.setattr(gateway,"request",provider)
    task=post(c,"runs",dict(agent_version=v,model=gateway.QWEN,confirm_live=True)).json()
    worker.execute(db,worker.claim(db))
    result=c.get(task["url"]).json()
    assert result["status"]=="SUCCEEDED" and "模型建议" in result["draft"]


@pytest.mark.parametrize("model", ["mock", *gateway.MODELS])
def test_research_approval_and_free_inbox(setup, monkeypatch, model):
    from app.delivery import send
    from test_m2 import decision
    import json

    c, db = setup
    monkeypatch.setenv("REVIEW_TOKEN", "test-only")
    r = trial(c, db)
    version = post(c, "agents/new/versions", {"trial_id": r["id"]}, 0).json()["agent_version"]
    monkeypatch.setattr(gateway, "session", lambda: dict(id="fixture", key="fixture-only", expires=now()+60000))
    gateway.heartbeat(db)
    def provider(auth, model, text):
        items = [dict(id=x["id"], fact=x["fact"][:50], impact="查阅来源") for x in r["evidence"]]
        return httpx.Response(200, json=dict(model=model, usage=dict(prompt_tokens=200, completion_tokens=40),
            choices=[dict(finish_reason="stop", message=dict(content=json.dumps(dict(items=items))))]))
    monkeypatch.setattr(gateway, "request", provider)
    run = post(c, "runs", dict(agent_version=version, model=model, confirm_live=model!="mock",
                               delivery="test")).json()
    worker.execute(db, worker.claim(db, run["run_id"]))
    pending = c.get(run["url"]).json()
    assert pending["status"] == "WAIT_APPROVAL", pending.get("error")
    assert decision(c, pending).is_success
    send(db, run["run_id"])
    send(db, run["run_id"])
    result = c.get(run["url"]).json()
    assert result["status"] == "SUCCEEDED" and result["action"]["receipt"]
    assert not result["costs"] and len(result["calls"]) == int(model != "mock")
