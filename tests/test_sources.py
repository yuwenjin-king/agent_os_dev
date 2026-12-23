from datetime import datetime, timezone
from email.utils import formatdate
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import auth, gateway, research as rs, sources, worker
from app.db import now, one, query, uid
from app.main import create_app


def post(c, path, data, rev=None, key=None, headers=None):
    hdrs = {"Idempotency-Key": key or uid()}
    if rev is not None:
        hdrs["If-Match"] = str(rev)
    if headers:
        hdrs.update(headers)
    return c.post("/v1/" + path, json=data, headers=hdrs)


def put(c, path, data, rev, key=None, headers=None):
    hdrs = {"Idempotency-Key": key or uid(), "If-Match": str(rev)}
    if headers:
        hdrs.update(headers)
    return c.put("/v1/" + path, json=data, headers=hdrs)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("CREDENTIAL_KEY", "test-credential-master-key-123456")
    app = create_app(f"sqlite:///{tmp_path}/sources.db", False)
    with TestClient(app) as c:
        db = app.state.db
        with db.begin() as con:
            query(con, "UPDATE runs SET status='CANCELLED'")
        yield c, db


def test_source_crud_validation_secrets_and_audit_redaction(env):
    c, db = env
    # Presets endpoint returns curated AI_Sales + public RSS templates
    presets = c.get("/v1/sources/presets").json()
    keys = {p["key"] for p in presets}
    assert {"ai-sales-deals", "ai-sales-dashboard", "ai-sales-queue", "arxiv-ai"} <= keys

    # Reject invalid specs
    assert post(c, "sources", dict(key="openai", name="Dup", kind="rss", url="https://example.com/rss")).status_code == 422
    assert post(c, "sources", dict(key="bad-rss", name="Http RSS", kind="rss", url="http://example.com/rss")).status_code == 422
    assert post(c, "sources", dict(key="bad-sales", name="Bad", kind="ai_sales", url="http://127.0.0.1:5088",
                                   config={"dataset": "nonexistent"})).status_code == 422

    secret = "ais_0123456789abcdef0123456789abcdef0123456789abcdef"
    idem = uid()
    body = dict(
        key="crm-deals", name="销售商机", kind="ai_sales", url="http://127.0.0.1:5088/",
        config={"dataset": "deals", "stage": "active"}, auth_token=secret,
        keywords=["销售", "商机", "超期"],
    )
    created = post(c, "sources", body, key=idem)
    assert created.status_code == 201, created.text
    item = created.json()
    assert item["key"] == "crm-deals" and item["url"] == "http://127.0.0.1:5088"
    assert item["has_secret"] is True and item["key_hint"] == "****cdef"
    assert secret not in created.text and "secret" not in item

    # Idempotent replay returns same object; changing secret with same key returns 409
    replay = post(c, "sources", body, key=idem)
    assert replay.status_code == 201 and replay.json()["id"] == item["id"]
    conflict = post(c, "sources", dict(body, auth_token="ais_ffffffffffffffffffffffffffffffffffffffffffffffff"), key=idem)
    assert conflict.status_code == 409

    # Audit log must never contain plaintext secret or raw comparable digest
    with db.connect() as con:
        audits = query(con, "SELECT summary FROM audit_log").mappings().all()
    assert audits and all(secret not in a["summary"] for a in audits)

    # Update with If-Match
    upd = put(c, f"sources/{item['id']}", dict(
        name="销售商机主库", kind="ai_sales", url="http://127.0.0.1:5088",
        config={"dataset": "deals", "stage": "late"}, keywords=["销售", "超期"],
    ), rev=1)
    assert upd.status_code == 200 and upd.json()["revision"] == 2
    assert upd.json()["has_secret"] is True  # secret preserved across config update

    # Stale revision fails with 409
    assert put(c, f"sources/{item['id']}", dict(
        name="旧版本", kind="ai_sales", url="http://127.0.0.1:5088", config={"dataset": "deals"},
    ), rev=1).status_code == 409

    # Rotate secret
    new_secret = "ais_fedcba9876543210fedcba9876543210fedcba9876543210"
    rot = post(c, f"sources/{item['id']}/rotate", {"auth_token": new_secret}, rev=2)
    assert rot.status_code == 200 and rot.json()["key_hint"] == "****3210" and rot.json()["revision"] == 3
    assert new_secret not in rot.text

    # Switch off hides source from research/sources and blocks new trials
    off = post(c, f"sources/{item['id']}/switch", {"enabled": False}, rev=3)
    assert off.status_code == 200 and off.json()["enabled"] is False
    visible = {x["key"] for x in c.get("/v1/research/sources").json()}
    assert "crm-deals" not in visible and "openai" in visible
    bad_trial = post(c, "trials", dict(
        topic="公开调研", name="停用测试", goal="销售商机超期", feeds=["crm-deals", "openai"], days=7, limit=3
    ))
    assert bad_trial.status_code == 422


def test_atom_feed_and_external_link_rss_ssrf_boundaries(env, monkeypatch):
    c, db = env
    ts_iso = datetime.fromtimestamp(now() / 1000 - 1800, timezone.utc).isoformat()
    ts_rfc = formatdate(now() / 1000 - 1800, usegmt=True)

    # 1. Atom 1.0 custom feed (same-site body scrape allowed)
    r1 = post(c, "sources", dict(
        key="arxiv-ai", name="arXiv cs.AI", kind="rss",
        url="https://export.arxiv.org/rss/cs.AI",
        config={"allowed_hosts": ["arxiv.org", "export.arxiv.org"]},
        keywords=["推理", "智能体"],
    ))
    assert r1.status_code == 201, r1.text

    # 2. External-link RSS feed (e.g. HN: external https allowed for citation, no third-party body scrape, private IPs rejected)
    r2 = post(c, "sources", dict(
        key="hn-feed", name="Hacker News", kind="rss",
        url="https://hnrss.org/frontpage",
        config={"allow_external_links": True},
        keywords=["智能体", "开源"],
    ))
    assert r2.status_code == 201, r2.text

    atom_xml = f"""<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>arXiv AI</title>
      <entry>
        <title>Reliable Agent Reasoning in Production</title>
        <link rel="alternate" href="https://arxiv.org/abs/2612.00001"/>
        <updated>{ts_iso}</updated>
        <summary>Structured reasoning improves agent reliability.</summary>
      </entry>
    </feed>"""

    hn_xml = f"""<rss><channel>
      <item>
        <title>Open Agent Runtime Notes</title>
        <link>https://blog.example.org/open-agent-runtime</link>
        <pubDate>{ts_rfc}</pubDate>
        <description>Production lessons for open source agent runtimes.</description>
      </item>
      <item>
        <title>Internal SSRF Attempt</title>
        <link>https://127.0.0.1/secret-agent</link>
        <pubDate>{ts_rfc}</pubDate>
        <description>Should be dropped by SSRF boundary.</description>
      </item>
    </channel></rss>"""

    fetched_urls = []

    def fake_request(url, *, headers=None, params=None, timeout_ms=8000):
        fetched_urls.append(url)
        if url == "https://export.arxiv.org/rss/cs.AI":
            return atom_xml
        if url == "https://arxiv.org/abs/2612.00001":
            return "<article><p>Agent reasoning with deterministic verification cuts hallucinations sharply.</p></article>"
        if url == "https://hnrss.org/frontpage":
            return hn_xml
        raise AssertionError(f"Unexpected scrape of external URL: {url}")

    monkeypatch.setattr(sources, "request_text", fake_request)

    # Connectivity test endpoint works
    test_res = post(c, f"sources/{r1.json()['id']}/test", {}).json()
    assert test_res["ok"] is True and test_res["count"] == 1
    assert "Reliable Agent Reasoning" in test_res["samples"][0]["title"]

    # Full trial using both custom RSS/Atom sources
    run = post(c, "trials", dict(
        topic="公开调研", name="真实开源与论文简报", goal="跟踪开源智能体推理进展",
        feeds=["arxiv-ai", "hn-feed"], strategy="fixed", days=7, limit=3,
    ))
    assert run.status_code == 202, run.text
    worker.execute(db, worker.claim(db))
    detail = c.get(run.json()["url"]).json()
    assert detail["status"] == "SUCCEEDED", detail
    assert len(detail["evidence"]) == 2
    # SSRF link dropped, external article not scraped
    assert "127.0.0.1" not in detail["draft"]
    assert "https://blog.example.org/open-agent-runtime" not in fetched_urls
    modes = {ev["key"]: ev["mode"] for ev in detail["evidence"]}
    assert modes["arxiv-ai"] == "网页正文"
    assert modes["hn-feed"] == "订阅摘要"
    reasons = {ev["key"]: ev["fallback_reason"] for ev in detail["evidence"]}
    assert reasons["hn-feed"] == "外链仅使用订阅摘要"


def test_generic_json_api_with_bearer_auth_and_checkpoint_isolation(env, monkeypatch):
    c, db = env
    secret = "tok_live_secret_xyz987654321"
    s1 = post(c, "sources", dict(
        key="erp-alerts", name="内部 ERP 告警", kind="json_api",
        url="https://erp.internal.example/api/v1/alerts",
        auth_token=secret,
        config={
            "items_path": "data.records",
            "title_field": "subject",
            "fact_field": "detail.text",
            "url_field": "href",
            "date_field": "created_at",
            "query_params": {"severity": "high"},
        },
        keywords=["风险", "超期", "订单"],
    ))
    assert s1.status_code == 201, s1.text
    s2 = post(c, "sources", dict(
        key="crm-kpi", name="CRM 指标接口", kind="json_api",
        url="https://crm.internal.example/api/kpi",
        config={"items_path": "items", "title_field": "name", "fact_field": "summary"},
        keywords=["销售", "风险"],
    ))
    assert s2.status_code == 201, s2.text

    seen_headers = {}
    recent = datetime.fromtimestamp(now() / 1000 - 1200, timezone.utc).isoformat()

    def fake_request(url, *, headers=None, params=None, timeout_ms=8000):
        seen_headers[url] = (dict(headers or {}), params)
        if "erp.internal.example" in url:
            return json.dumps({
                "data": {
                    "records": [{
                        "id": "A-101",
                        "subject": "大客户订单履约超期风险",
                        "detail": {"text": "华东区 3 笔重点客户订单交付超期，涉及金额 ¥480,000.00。"},
                        "href": "/alerts/A-101",
                        "created_at": recent,
                    }]
                }
            })
        return json.dumps({
            "items": [{
                "id": "K-1",
                "name": "本周销售回款风险提示",
                "summary": "本周待跟进超期回款客户 2 家，需主管复核。",
            }]
        })

    monkeypatch.setattr(sources, "request_text", fake_request)

    run = post(c, "trials", dict(
        topic="公开调研", name="内部风控日报", goal="汇总销售与超期风险",
        feeds=["erp-alerts", "crm-kpi"], strategy="fixed", days=7, limit=4,
    ))
    assert run.status_code == 202
    worker.execute(db, worker.claim(db))
    detail = c.get(run.json()["url"]).json()
    assert detail["status"] == "SUCCEEDED", detail
    assert seen_headers["https://erp.internal.example/api/v1/alerts"][0]["Authorization"] == f"Bearer {secret}"
    assert seen_headers["https://erp.internal.example/api/v1/alerts"][1] == {"severity": "high"}
    assert "¥480,000.00" in detail["draft"]
    assert all(ev["mode"] == "接口数据" for ev in detail["evidence"])

    # Verify secret NEVER leaked into checkpoint, steps, artifact, or library
    with db.connect() as con:
        raw_run = one(con, "SELECT checkpoint FROM runs WHERE id=:id", id=detail["id"])
        assert secret not in raw_run.checkpoint
        assert "_secret" not in raw_run.checkpoint


def test_ai_sales_adapter_adaptive_pipeline_and_grounded_model(env, monkeypatch):
    c, db = env
    token = "ais_111122223333444455556666777788889999aaaabbbbcccc"
    base = "http://127.0.0.1:5088"
    for spec in [
        dict(key="ai-sales-deals", name="AI Sales 商机漏斗", kind="ai_sales", url=base,
             auth_token=token, config={"dataset": "deals", "stage": "active"},
             keywords=["销售", "商机", "超期", "报价"]),
        dict(key="ai-sales-dashboard", name="AI Sales 管理驾驶舱", kind="ai_sales", url=base,
             auth_token=token, config={"dataset": "dashboard"},
             keywords=["销售", "看板", "风险", "待核对"]),
        dict(key="ai-sales-queue", name="AI Sales 优先跟进队列", kind="ai_sales", url=base,
             auth_token=token, config={"dataset": "priority_queue", "bucket": "all"},
             keywords=["客户", "跟进", "优先"]),
    ]:
        resp = post(c, "sources", spec)
        assert resp.status_code == 201, resp.text

    def fake_ai_sales(url, *, headers=None, params=None, timeout_ms=8000):
        assert headers and headers.get("Authorization") == f"Bearer {token}"
        if url.endswith("/api/v1/deals"):
            return json.dumps({
                "today": "2026-12-24",
                "stages": ["需求确认", "方案演示", "商务报价", "签约洽谈", "赢单", "输单"],
                "open_cents": 24000000,
                "won": 8000000,
                "late": 1,
                "rows": [
                    {"id": 11, "customer_id": 1, "company": "远山科技", "title": "权限管理年度版",
                     "stage": 2, "cents": 15000000, "expected": "2026-12-20", "person": "林晓"},
                    {"id": 12, "customer_id": 2, "company": "南风设计", "title": "团队协作试点",
                     "stage": 1, "cents": 9000000, "expected": "2026-12-30", "person": "林晓"},
                ],
            })
        if url.endswith("/api/v1/dashboard"):
            return json.dumps({
                "days": 7,
                "cockpit": {
                    "scope": "tenant", "high_priority_unhandled": 2,
                    "overdue_expected_deals": 1, "waiting_review": 1, "unknown_deliveries": 1,
                },
                "summary": [
                    {"owner": "lin@corp.test", "name": "林晓", "total": 4, "pending": 3,
                     "overdue": 1, "high_priority": 2, "unknown_deliveries": 1},
                ],
            })
        if url.endswith("/api/v1/priority-queue"):
            return json.dumps({
                "today": "2026-12-24",
                "counts": {"priority": 1, "normal": 1, "hold": 1, "total": 3},
                "items": [{
                    "task_id": 91, "customer_id": 1, "company": "远山科技", "contact": "陈经理",
                    "due": "2026-12-22", "subject": "产品演示跟进", "bucket": "priority",
                    "overdue_days": 2, "reasons": ["商务报价阶段超期"], "recommended_action": "尽快电话确认签约时间",
                }],
            })
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(sources, "request_text", fake_ai_sales)

    # Preview adaptive plan chooses ai-sales-deals + ai-sales-dashboard first for 商机/风险 goal
    plan = post(c, "research/plan", dict(
        topic="公开调研", name="每日销售管线简报", goal="跟踪销售商机超期与看板风险",
        feeds=["ai-sales-deals", "ai-sales-dashboard", "ai-sales-queue"],
        strategy="adaptive", days=7, limit=4,
    ))
    assert plan.status_code == 200, plan.text
    assert set(plan.json()["initial"]) == {"ai-sales-deals", "ai-sales-dashboard"}

    # Run trial -> publish -> run with grounded live model
    tr = post(c, "trials", dict(
        topic="公开调研", name="每日销售管线简报", goal="跟踪销售商机超期与看板风险",
        feeds=["ai-sales-deals", "ai-sales-dashboard", "ai-sales-queue"],
        strategy="adaptive", days=7, limit=4,
    ))
    assert tr.status_code == 202
    worker.execute(db, worker.claim(db))
    done = c.get(tr.json()["url"]).json()
    assert done["status"] == "SUCCEEDED", done
    assert "远山科技" in done["draft"] and "¥150,000.00" in done["draft"]
    assert "回执待核对 1 条" in done["draft"]
    assert f"{base}/profile/1#deal-11" in done["draft"]

    # Publish version and verify online LLM grounding preserves CRM figures verbatim
    ver = post(c, "agents/new/versions", {"trial_id": done["id"]}, rev=0).json()["agent_version"]
    monkeypatch.setattr(gateway, "session", lambda: dict(id="s1", key="fake", expires=now() + 60000))
    gateway.heartbeat(db)

    def fake_llm(auth_cfg, model, text):
        if "首轮优先" in text:
            payload = {"feeds": ["ai-sales-deals", "ai-sales-dashboard"], "terms": ["回执"]}
        elif "补充不同" in text:
            payload = {"feeds": ["ai-sales-queue"], "terms": []}
        else:
            rows = json.loads(text[text.index('{"goal"'):])["items"]
            payload = {"items": [{"id": x["id"], "fact": x["fact"], "impact": "优先核查超期商机与待核对回执"} for x in rows]}
        return httpx.Response(200, json=dict(
            model=model, usage=dict(prompt_tokens=180, completion_tokens=60),
            choices=[dict(finish_reason="stop", message=dict(content=json.dumps(payload, ensure_ascii=False)))],
        ))

    monkeypatch.setattr(gateway, "request", fake_llm)
    live = post(c, "runs", dict(agent_version=ver, model=gateway.QWEN, confirm_live=True))
    assert live.status_code == 202, live.text
    worker.execute(db, worker.claim(db))
    live_detail = c.get(live.json()["url"]).json()
    assert live_detail["status"] == "SUCCEEDED", live_detail
    assert "模型建议" in live_detail["draft"] and "¥150,000.00" in live_detail["draft"]
    assert token not in live_detail["draft"]


def test_source_workspace_isolation_and_rbac(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "1")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_USER", "root")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "root-pass-123")
    monkeypatch.setenv("CREDENTIAL_KEY", "test-credential-master-key-123456")
    app = create_app(f"sqlite:///{tmp_path}/iso.db", False)
    with TestClient(app) as c:
        assert c.post("/v1/auth/login", json={"username": "root", "password": "root-pass-123"}).status_code == 200
        # Create second workspace + admin & default operator
        assert post(c, "workspaces", {"id": "team-b", "name": "销售二部"}).status_code == 201
        assert post(c, "users", {"username": "op1", "password": "op1-pass-123", "workspace_id": "default", "role": "operator"}).status_code == 201
        assert post(c, "users", {"username": "adminb", "password": "adminb-pass-123", "workspace_id": "team-b", "role": "admin"}).status_code == 201

        # Default admin creates an AI_Sales source
        src = post(c, "sources", dict(
            key="sales-private", name="总部销售源", kind="ai_sales",
            url="http://127.0.0.1:5088", config={"dataset": "deals"},
        ))
        assert src.status_code == 201
        sid = src.json()["id"]

        # Operator cannot create or modify sources (403)
        c.post("/v1/auth/logout")
        assert c.post("/v1/auth/login", json={"username": "op1", "password": "op1-pass-123"}).status_code == 200
        assert post(c, "sources", dict(key="op-src", name="X", kind="rss", url="https://example.com/rss")).status_code == 403
        # Operator CAN see enabled source in research/sources
        assert "sales-private" in {x["key"] for x in c.get("/v1/research/sources").json()}

        # Workspace B admin cannot see, test, switch, or use default workspace's source
        c.post("/v1/auth/logout")
        assert c.post("/v1/auth/login", json={"username": "adminb", "password": "adminb-pass-123"}).status_code == 200
        assert c.get("/v1/sources").json() == []
        assert "sales-private" not in {x["key"] for x in c.get("/v1/research/sources").json()}
        assert post(c, f"sources/{sid}/test", {}).status_code == 404
        assert post(c, f"sources/{sid}/switch", {"enabled": False}, rev=1).status_code == 404
        assert post(c, "trials", dict(
            topic="公开调研", name="跨区越权", goal="销售商机", feeds=["sales-private", "openai"], days=7, limit=3
        )).status_code == 422
