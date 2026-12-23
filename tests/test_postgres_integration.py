"""End-to-end integration tests against a real PostgreSQL database.

Set TEST_POSTGRES_URL to a maintenance database URL (for example
``postgresql+psycopg2://agentos:secret@127.0.0.1:5432/postgres``). Each test
creates and drops its own isolated database.
"""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app import delivery, memory, tools, worker
from app.db import migrate, now, query, uid
from app.main import create_app


BASE = os.getenv("TEST_POSTGRES_URL")


@pytest.fixture
def pg_url():
    if not BASE:
        pytest.skip("需要设置 TEST_POSTGRES_URL 才能运行 PostgreSQL 集成测试")
    base_url = make_url(BASE)
    name = "agentos_it_" + uid()[:12]
    admin = create_engine(base_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as c:
            c.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        admin.dispose()
    url = base_url.set(database=name)
    try:
        yield url.render_as_string(hide_password=False)
    finally:
        cleanup = create_engine(base_url, isolation_level="AUTOCOMMIT")
        try:
            with cleanup.connect() as c:
                c.execute(text("""SELECT pg_terminate_backend(pid)
                    FROM pg_stat_activity WHERE datname=:d AND pid <> pg_backend_pid()"""),
                          {"d": name})
                c.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        finally:
            cleanup.dispose()


def login(c, username, password):
    r = c.post("/v1/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    token = r.cookies["agentos_session"]
    c.cookies.clear()
    return {"Authorization": "Bearer " + token}


def post(c, path, headers, payload, key=None, rev=None):
    h = {**headers, "Idempotency-Key": key or uid()}
    if rev is not None:
        h["If-Match"] = str(rev)
    return c.post("/v1/" + path, headers=h, json=payload)


def test_postgres_migrations_auth_workspace_and_idempotency(pg_url, monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "1")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_USER", "admin")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "admin-secret-1")
    monkeypatch.setenv("REVIEW_TOKEN", "review-secret")
    app = create_app(pg_url, False)
    with TestClient(app) as c:
        db = app.state.db
        migrate(db)  # Idempotent on PostgreSQL after lifespan migration.
        expected = len(list((Path(__file__).resolve().parents[1] / "migrations/versions").glob("*.sql")))
        with db.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM migrations")).scalar() == expected
        admin = login(c, "admin", "admin-secret-1")
        assert post(c, "workspaces", admin, {"id": "team-b", "name": "团队 B"}).status_code == 201
        for username, role in (("op1", "operator"), ("op2", "operator")):
            assert post(c, "users", admin, {"username": username, "password": username + "-pass-1",
                                            "workspace_id": "team-b", "role": role}).status_code == 201
        op1 = login(c, "op1", "op1-pass-1")
        op2 = login(c, "op2", "op2-pass-1")
        trial = post(c, "trials", op1, {"name": "PG 集成", "topic": "人工智能", "limit": 1})
        assert trial.status_code == 202, trial.text
        run_id = trial.json()["run_id"]
        worker.execute(db, worker.claim(db, run_id))
        published = post(c, "agents/new/versions", op1, {"trial_id": run_id}, rev=0)
        assert published.status_code == 200, published.text
        version = published.json()["agent_version"]
        task = post(c, "runs", op1, {"agent_version": version, "delivery": "test"})
        assert task.status_code == 202, task.text
        task_id = task.json()["run_id"]
        worker.execute(db, worker.claim(db, task_id))
        detail = c.get(f"/v1/runs/{task_id}", headers=op1).json()
        assert detail["status"] == "WAIT_APPROVAL"
        payload = {"decision": "approve", "fingerprint": detail["approval"]["fingerprint"],
                   "reason": "ok"}
        headers = {"Idempotency-Key": uid(), "If-Match": str(detail["revision"]),
                   "X-Review-Token": "review-secret"}
        assert c.post(f"/v1/approvals/{task_id}/decisions", headers={**op1, **headers},
                      json=payload).status_code == 403
        assert c.post(f"/v1/approvals/{task_id}/decisions", headers={**op2, **headers},
                      json=payload).status_code == 200
        delivery.send(db, task_id)
        assert c.get(f"/v1/runs/{task_id}", headers=op1).json()["status"] == "SUCCEEDED"
        # Cross-workspace reads remain isolated on PostgreSQL.
        assert c.get(f"/v1/runs/{task_id}", headers=admin).status_code == 404
        # Concurrent requests with one idempotency key create exactly one trial.
        def submit(_):
            response = c.post("/v1/trials", headers={**admin, "Idempotency-Key": "pg-same-key"},
                              json={"name": "并发幂等", "topic": "新能源", "limit": 1})
            return response.status_code, response.json()["run_id"]
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit, range(20)))
        assert {code for code, _ in results} == {202}
        assert len({run for _, run in results}) == 1


def test_postgres_concurrent_worker_claim(pg_url):
    engine = create_engine(pg_url)
    try:
        migrate(engine)
        with ThreadPoolExecutor(max_workers=6) as pool:
            jobs = list(pool.map(lambda _: worker.claim(engine), range(6)))
        claimed = [job for job in jobs if job]
        assert len(claimed) == 3 and len({job["id"] for job in claimed}) == 3
        assert worker.claim(engine) is None
    finally:
        engine.dispose()


def test_postgres_memory_tools_approvals_and_budget(pg_url, monkeypatch):
    monkeypatch.setenv("REVIEW_TOKEN", "review-secret")
    monkeypatch.setenv("DAILY_CENTS", "2")
    app = create_app(pg_url, False)
    with TestClient(app) as c:
        db = app.state.db
        doc = c.post("/v1/memory", headers={"Idempotency-Key": uid()},
                     json={"title": "PG 记忆", "source": "集成测试",
                           "content": "园区储能与人工智能调度。"}).json()
        found = c.post("/v1/memory/search", json={"query": "储能调度"}).json()["items"]
        assert found and found[0]["document_id"] == doc["id"]
        tool = c.post("/v1/tools", headers={"Idempotency-Key": uid()},
                      json={"name": "pg-notify", "version": "1.0.0", "level": 3,
                            "endpoint": "https://tools.example/send", "allowed_targets": ["tools.example"],
                            "input_schema": {"type": "object"}, "output_schema": {"type": "object"}}).json()
        approval = c.post(f"/v1/tools/{tool['id']}/approvals",
                          headers={"Idempotency-Key": uid()},
                          json={"input": {"msg": "hi"}}).json()
        decided = c.post(f"/v1/tool-approvals/{approval['id']}/decisions",
                         headers={"Idempotency-Key": uid(), "If-Match": "1",
                                  "X-Review-Token": "review-secret"},
                         json={"decision": "approve", "fingerprint": approval["fingerprint"],
                               "reason": "ok"})
        assert decided.status_code == 200, decided.text
        monkeypatch.setattr(tools.httpx, "request",
                            lambda m, u, **k: httpx.Response(200, text="sent",
                                                             request=httpx.Request(m, u)))
        invoked = c.post(f"/v1/tools/{tool['id']}/invoke",
                         headers={"Idempotency-Key": uid(), "X-Approval-Id": approval["id"]},
                         json={"input": {"msg": "hi"}})
        assert invoked.status_code == 200 and invoked.json()["status"] == "OK"
        # Ledger budgets are isolated per workspace on PostgreSQL.
        with db.begin() as conn:
            query(conn, "INSERT INTO workspaces(id,name,created_at) VALUES('team-b','团队 B',:ts)",
                  ts=now())
            from app.db import add_version, enqueue
            version = add_version(conn, "team-agent", 1, {"name": "团队", "topic": "人工智能",
                                                            "limit": 1}, workspace="team-b")
            team_run = enqueue(conn, version, {"name": "团队", "topic": "人工智能", "limit": 1},
                               "normal", workspace="team-b")["run_id"]
            default_runs = [
                enqueue(conn, "ai-v1", {"name": "默认", "topic": "人工智能", "limit": 1},
                        "normal", workspace="default")["run_id"] for _ in range(2)
            ]
        # Both workspaces can reserve up to the daily limit independently.
        assert delivery.reserve(db, worker.claim(db, team_run))
        assert delivery.reserve(db, worker.claim(db, default_runs[0]))
        assert not delivery.reserve(db, worker.claim(db, default_runs[1]))
        with db.connect() as conn:
            assert delivery.budget(conn, now(), "team-b")["used"] == 2
            assert delivery.budget(conn, now(), "default")["used"] == 2


def test_postgres_mixed_reservations_share_daily_budget(pg_url, monkeypatch):
    from threading import Barrier
    from test_tools import create, post

    monkeypatch.setenv("DAILY_CENTS", "6")
    monkeypatch.setenv("RUN_CENTS", "6")
    app = create_app(pg_url, False)
    with TestClient(app) as c:
        db = app.state.db
        tool = create(c, cost_cents=2)
        calls = []
        def send(*args, **kwargs):
            calls.append(1)
            return httpx.Response(200, text="ok")
        monkeypatch.setattr(tools.httpx, "request", send)
        runs = [post(c, "runs", {"agent_version": "ai-v1"}).json()["run_id"] for _ in range(5)]
        jobs = [worker.claim(db, r) for r in runs]
        start = Barrier(10)
        def reserve(i):
            start.wait(timeout=10)
            if i < 5:
                return delivery.reserve(db, jobs[i])
            res = post(c, f"tools/{tool['id']}/invoke", {"input": {"position": i}})
            assert res.status_code in (200, 409)
            return res.status_code == 200
        with ThreadPoolExecutor(max_workers=10) as pool:
            results = list(pool.map(reserve, range(10)))
        assert sum(results) == 3 and sum(results[5:]) == len(calls)
        with db.connect() as conn:
            budget = delivery.budget(conn, now(), "default")
            assert budget["used"] == 6 and budget["settled"] == len(calls)*2


def test_read_only_backend_is_not_ready(pg_url):
    app = create_app(pg_url, False)
    with TestClient(app) as client:
        assert client.get("/ready").status_code == 200
        with app.state.db.begin() as c:
            query(c, "SET default_transaction_read_only=on")
        assert client.get("/health").status_code == 200
        response = client.get("/ready")
        assert response.status_code == 503 and response.json() == {"ready": False}
        app.state.db.dispose()
        assert client.get("/ready").status_code == 200
