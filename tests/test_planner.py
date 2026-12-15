import json
from collections import Counter

import httpx
import pytest

from app import gateway as gw, planner, research as rs, worker
from app.db import now, query, uid
from app.orchestrator import Activities
from test_research import CONFIG, fetch, post, setup, trial

CFG = dict(CONFIG, strategy="adaptive")


def test_preview_is_local_and_legacy_idempotency(setup, monkeypatch):
    c, db = setup
    monkeypatch.setattr(rs, "fetch", lambda *_: pytest.fail("unexpected network"))
    plan = post(c, "research/plan", CFG).json()
    assert plan["initial"] == ["hf", "tc"] and plan["reserve"] == ["openai"]
    assert post(c, "research/plan", dict(CFG, strategy="anything")).status_code == 422
    headers = {"Idempotency-Key": uid()}
    old = c.post("/v1/trials", json=CONFIG, headers=headers)
    fixed = c.post("/v1/trials", json=dict(CONFIG, strategy="fixed"), headers=headers)
    assert old.json()["run_id"] == fixed.json()["run_id"]
    assert c.post("/v1/trials", json=CFG, headers=headers).status_code == 409


def test_skip_reserve_and_keep_quotes(setup):
    enough = trial(*setup, dict(CFG, limit=2))
    assert enough["research_plan"]["extra"] == []
    assert len(enough["sources"]) == 2 and len(enough["evidence"]) == 2
    empty = trial(*setup, dict(CFG, goal="只查“紫外光刻”"))
    assert empty["status"] == "SUCCEEDED" and empty["research_plan"]["extra"]
    assert empty["research_plan"]["terms"] == [["紫外光刻"]]
    assert not empty["evidence"] and not empty["calls"]


@pytest.mark.parametrize("failed,expected", [({"hf"}, "SUCCEEDED"), ({"hf", "tc"}, "FAILED")])
def test_partial_sources(setup, monkeypatch, failed, expected):
    def partial(k, u):
        if k in failed:
            raise httpx.ConnectTimeout("offline")
        return fetch(k, u)
    monkeypatch.setattr(rs, "fetch", partial)
    r = trial(*setup, CFG)
    assert r["status"] == expected
    assert r["research_plan"]["extra"] == ["openai"]
    assert len(r["sources"]) == 3
    assert all(x["reason"] == "请求超时" for x in r["sources"] if not x["ok"])
    if expected == "SUCCEEDED":
        assert "未能读取的来源" in r["draft"] and "补查 OpenAI" in r["draft"]
    else:
        assert not r["draft"] and not r["evidence"] and "不足两个" in r["error"]


def test_temporal_slices_resume_from_checkpoints(setup, monkeypatch):
    c, db = setup
    urls = Counter()
    def counted(k, u):
        urls[u] += 1
        return fetch(k, u)
    monkeypatch.setattr(rs, "fetch", counted)
    task = post(c, "trials", CFG).json()
    args = [task["run_id"], 0]
    waits = []
    for _ in range(10):
        waits.append(Activities(db).advance(args))
        if not waits[-1]:
            break
    r = c.get(task["url"]).json()
    assert waits == [1, 1, 1, 0]
    assert r["status"] == "SUCCEEDED" and [s["stage"] for s in r["steps"]] == planner.STAGES
    assert len(urls) == 6 and set(urls.values()) == {1}
    assert r["research_plan"]["reason"] in r["draft"]


def submit_live(c, db, monkeypatch, cfg=CFG):
    sample = trial(c, db, cfg)
    version = post(c, "agents/new/versions", {"trial_id": sample["id"]}, 0).json()["agent_version"]
    monkeypatch.setattr(gw, "session", lambda: dict(id="mock", key="fake-secret", expires=now()+60000))
    monkeypatch.setenv("LIVE_DAILY_TOKENS", "30000")
    gw.heartbeat(db)
    return post(c, "runs", dict(agent_version=version, model=gw.QWEN, confirm_live=True,
                                fallback=True)).json()


def response(model, data):
    return httpx.Response(200, json=dict(model=model, usage=dict(prompt_tokens=155, completion_tokens=25),
        choices=[dict(finish_reason="stop", message=dict(content=json.dumps(data)))]))


def provider(auth, model, text):
    if "首轮优先" in text:
        return response(model, dict(feeds=["openai", "hf"], terms=["助手"]))
    if "补充不同" in text:
        assert "Agent updates" not in text and "助手" in text
        return response(model, dict(feeds=["tc"], terms=["AI assistant"]))
    rows = json.loads(text[text.index('{"goal"'):])["items"]
    return response(model, dict(items=[dict(id=x["id"], fact=x["fact"], impact="请核实来源") for x in rows]))


def test_phase_cache_and_fallback_after_restart(setup, monkeypatch):
    c, db = setup
    task = submit_live(c, db, monkeypatch)
    calls = []
    def flaky(auth, model, text):
        calls.append(model)
        if model == gw.QWEN:
            return httpx.Response(429)
        return provider(auth, model, text)
    monkeypatch.setattr(gw, "request", flaky)
    with monkeypatch.context() as m:
        def crash(*args):
            raise SystemExit()
        m.setattr(worker, "save", crash)
        with pytest.raises(SystemExit):
            worker.execute(db, worker.claim(db))
    with db.begin() as con:
        query(con, "UPDATE runs SET lease_until=0")
    worker.execute(db, worker.claim(db))
    result = c.get(task["url"]).json()
    assert result["status"] == "SUCCEEDED" and "请核实来源" in result["draft"]
    assert calls == list(gw.MODELS)*3
    assert [x["phase"] for x in result["calls"]] == ["plan"]*2+["adjust"]*2+["compose"]*2
    assert result["research_plan"]["initial"] == ["openai", "hf"]
    assert result["research_plan"]["extra"] == ["tc"]
    assert ["ai assistant"] in result["research_plan"]["terms"]


@pytest.mark.parametrize("bad", [
    dict(feeds=["hf", "ithome"], terms=[]),
    dict(feeds=["hf", "hf"], terms=[]),
    dict(feeds=["openai", "hf"], terms=["http://unapproved.invalid"]),
    dict(feeds=["openai", "hf"], terms=[], days=99),
])
def test_reject_bad_plan_before_fetch(setup, monkeypatch, bad):
    c, db = setup
    task = submit_live(c, db, monkeypatch)
    monkeypatch.setattr(rs, "fetch", lambda *_: pytest.fail("invalid plan must not run"))
    monkeypatch.setattr(gw, "request", lambda a, m, t: response(m, bad))
    worker.execute(db, worker.claim(db))
    r = c.get(task["url"]).json()
    assert r["status"] == "FAILED" and r["calls"][0]["status"] == "INVALID"
    assert len(r["calls"]) == 1 and not r["draft"]


@pytest.mark.parametrize("unknown", [False, True])
def test_pause_and_resume_between_phases(setup, monkeypatch, unknown):
    c, db = setup
    task = submit_live(c, db, monkeypatch)
    if not unknown:
        monkeypatch.setenv("LIVE_DAILY_TOKENS", str(gw.RESERVE))
    def maybe_timeout(a, m, t):
        if unknown and "补充不同" in t:
            raise httpx.ReadTimeout("unknown")
        return provider(a, m, t)
    monkeypatch.setattr(gw, "request", maybe_timeout)
    worker.execute(db, worker.claim(db))
    paused = c.get(task["url"]).json()
    assert paused["status"] == "PAUSED" and len(paused["steps"]) == 3
    assert len(paused["calls"]) == (2 if unknown else 1)
    monkeypatch.setenv("LIVE_DAILY_TOKENS", "30000")
    post(c, f'runs/{task["run_id"]}/commands', dict(action="resume", reason="验证恢复"), paused["revision"])
    worker.execute(db, worker.claim(db))
    result = c.get(task["url"]).json()
    if unknown:
        assert result["status"] == "PAUSED" and result["calls"] == paused["calls"]
        assert result["calls"][-1]["reserved"] == gw.RESERVE
    else:
        assert result["status"] == "SUCCEEDED" and len(result["calls"]) == 3


def test_online_exact_no_match_only_charges_planning(setup, monkeypatch):
    c, db = setup
    task = submit_live(c, db, monkeypatch, dict(CFG, goal="只匹配“紫外光刻”"))
    def exact(a, m, t):
        assert "首轮优先" in t
        return response(m, dict(feeds=["tc", "hf"], terms=[]))
    monkeypatch.setattr(gw, "request", exact)
    worker.execute(db, worker.claim(db))
    result = c.get(task["url"]).json()
    assert result["status"] == "SUCCEEDED" and result["research_plan"]["extra"] == ["openai"]
    assert "在线规划，未调用整理模型" in result["draft"]
    assert not result["evidence"] and [x["phase"] for x in result["calls"]] == ["plan"]


def test_single_publisher_triggers_adjustment():
    state = dict(config=dict(CFG, limit=2), terms=[["agent"]], planning=dict(reserve=["tc"], tasks=[], added=[]),
                 sources=[dict(ok=True), dict(ok=True)], selected=[dict(key="hf"), dict(key="hf")])
    plan = planner.adjust(None, {"model": "mock"}, state)["planning"]
    assert plan["extra"] == ["tc"] and plan["reason"] == "入选报道来自单一来源"


def test_report_omits_http_error_bodies_and_keeps_status(setup, monkeypatch):
    def denied(k, u):
        if k == "hf" or u != rs.FEEDS[k][1]:
            request = httpx.Request("GET", u)
            httpx.Response(403, request=request, text="private body").raise_for_status()
        return fetch(k, u)
    monkeypatch.setattr(rs, "fetch", denied)
    r = trial(*setup, CFG)
    assert "private body" not in str(r)
    assert "Hugging Face（HTTP 403）" in r["draft"] and "正文读取情况　HTTP 403" in r["draft"]
    assert all(x["fallback_reason"] == "HTTP 403" for x in r["evidence"])
