from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app import worker
from app.db import now, one, query, uid
from app.delivery import send
from app.main import create_app
from app.scheduler import tick, times
from scripts.live_models import evaluate, sample


@pytest.fixture
def system(tmp_path, monkeypatch):
    monkeypatch.setenv("REVIEW_TOKEN", "test-only")
    app = create_app(f"sqlite:///{tmp_path}/demo",False)
    with TestClient(app) as client:
        with app.state.db.begin() as c:
            query(c,"UPDATE runs SET status='CANCELLED'")
        yield client,app.state.db


def post(c,path,payload,rev=None,key=None):
    headers={"Idempotency-Key":uid()}
    if rev:
        headers["If-Match"]=str(rev)
    if key:
        headers["X-Review-Token"]=key
    return c.post("/v1/"+path,headers=headers,json=payload)


def run(c,db,scenario="normal",delivery="test"):
    url=post(c,"runs",dict(agent_version="ai-v1",input=dict(scenario=scenario),delivery=delivery)).json()["url"]
    worker.execute(db,worker.claim(db))
    return c.get(url).json()


def decision(c,r,key="test-only",vote="approve"):
    return post(c,f"approvals/{r['id']}/decisions",dict(fingerprint=r["approval"]["fingerprint"],
             decision=vote,reason="test"),r["revision"],key)


def test_schedule_overlap(system):
    c,db=system
    payload={"agent_version":"ai-v1","cron":"*/5 * * * *"}
    assert post(c,"schedules/preview",dict(payload,cron="invalid")).status_code==422
    result=post(c,"schedules",payload).json()
    t=result["times"][2]
    tick(db,t)
    tick(db,t)
    tick(db,result["times"][3])
    tick(db,result["times"][4])
    history=c.get("/v1/schedules").json()[0]["history"]
    assert [h["status"] for h in history]==["PENDING","REPLACED","STARTED","SKIPPED","SKIPPED"]
    worker.execute(db,worker.claim(db))
    tick(db,result["times"][4])
    assert c.get("/v1/schedules").json()[0]["history"][0]["status"]=="STARTED"
    assert post(c,"schedules/"+result["id"]+"/switch",{"enabled":False},1).is_success


def test_dst():
    z=ZoneInfo("America/New_York")
    def next_five(start,cron):
        return [datetime.fromtimestamp(x/1000,z) for x in times(cron,z.key,int(start.timestamp()*1000))]
    spring=next_five(datetime(2026,3,7,tzinfo=z),"30 2 * * *")
    assert [x.day for x in spring[:2]]==[7,9]
    fall=next_five(datetime(2026,11,1,tzinfo=z),"30 1 * * *")
    assert [x.day for x in fall[:2]]==[1,2] and fall[0].fold==0


def test_approval_and_lost_receipt(system):
    c,db=system
    r=run(c,db)
    assert r["status"]=="WAIT_APPROVAL"
    assert decision(c,r,"bad").status_code==403
    assert decision(c,r).is_success
    assert decision(c,r).status_code==409
    send(db,r["id"],lose_reply=True)
    send(db,r["id"])
    assert c.get("/v1/runs/"+r["id"]).json()["action"]["receipt"]
    with db.connect() as conn:
        assert one(conn,"SELECT count(*) AS n FROM mock_inbox").n == 1


def test_approval_race(system):
    c,db=system
    r=run(c,db)
    with ThreadPoolExecutor(2) as pool:
        codes=list(pool.map(lambda vote:decision(c,r,vote=vote).status_code, ["approve","reject"]))
    assert sorted(codes)==[200,409]


def test_tamper_and_expiry(system):
    c,db=system
    r=run(c,db)
    with db.begin() as conn:
        query(conn,"UPDATE artifacts SET body='bad'")
    assert decision(c,r).status_code==409
    with db.begin() as conn:
        query(conn,"UPDATE approvals SET expires=0")
    tick(db)
    assert decision(c,r).status_code==410
    assert c.get("/v1/runs/"+r["id"]).json()["status"]=="CANCELLED"


def test_no_data(system):
    r=run(*system,scenario="empty")
    assert r["status"]=="SUCCEEDED" and not r["approval"]


def test_budget_concurrency(system,monkeypatch):
    c,db=system
    monkeypatch.setenv("DAILY_CENTS","4")
    for _ in range(10):
        post(c,"runs",dict(agent_version="ai-v1"))
    with ThreadPoolExecutor(5) as pool:
        list(pool.map(lambda _:worker.execute(db,worker.claim(db)),range(10)))
    b=c.get("/v1/operations").json()["budget"]
    assert b["settled"]==b["used"]==4
    assert c.get("/v1/runs").json()["counts"]["PAUSED"]==8


def test_retries_and_stop(system):
    c,db=system
    r=run(c,db,scenario="transient",delivery="draft")
    assert r["status"]=="RETRY_WAIT"
    with db.begin() as conn:
        query(conn,"UPDATE runs SET retry_at=0")
    post(c,"controls",dict(enabled=False),1)
    assert worker.claim(db) is None
    post(c,"controls",dict(enabled=True),2)
    worker.execute(db,worker.claim(db))
    done=c.get("/v1/runs/"+r["id"]).json()
    assert done["status"]=="SUCCEEDED" and done["retries"]==1 and len(done["steps"])==4


def test_model_grounding():
    with pytest.raises(ValueError):
        evaluate(sample(),'{"items":[]}')


def test_two_day_outage(system):
    c,db=system
    result=post(c,"schedules",{"agent_version":"ai-v1"}).json()
    tick(db,result["times"][2]+1000)
    history=c.get("/v1/schedules").json()[0]["history"]
    assert [h["status"] for h in history]==["STARTED","EXPIRED","EXPIRED"]
