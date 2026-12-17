import json

import httpx
import pytest
from fastapi.testclient import TestClient

from app import tools
from app.db import uid
from app.main import create_app


@pytest.fixture
def system(tmp_path, monkeypatch):
    monkeypatch.setenv("REVIEW_TOKEN", "review-secret-token")
    app = create_app(f"sqlite:///{tmp_path}/tools.db", False)
    with TestClient(app) as c:
        yield c, app.state.db


def post(c, path, body, headers=None, key=None, rev=None):
    h = {"Idempotency-Key": key or uid(), **(headers or {})}
    if rev is not None:
        h["If-Match"] = str(rev)
    return c.post("/v1/" + path, headers=h, json=body)


def spec(**overrides):
    base = {"name": "search-docs", "version": "1.0.0", "description": "只读检索",
            "level": 1, "endpoint": "https://tools.example/api/search",
            "method": "POST", "input_schema": {"type": "object"},
            "output_schema": {"type": "object"}, "allowed_targets": ["tools.example"],
            "timeout_ms": 1500, "cost_cents": 0, "idempotent": True}
    base.update(overrides)
    return base


def create(c, **overrides):
    r = post(c, "tools", spec(**overrides))
    assert r.status_code == 201, r.text
    return r.json()


def test_registry_validation_lifecycle_and_l4_rejection(system):
    c, _ = system
    created = create(c)
    assert created["enabled"] is True and created["level"] == 1
    assert created["allowed_targets"] == ["tools.example"]
    # L4 high-impact tools are rejected.
    assert post(c, "tools", spec(name="danger", level=4)).status_code == 422
    assert post(c, "tools", spec(name="bad-target", allowed_targets=["other.example"])).status_code == 422
    assert post(c, "tools", spec(name="bad-url", endpoint="http://u:p@tools.example/x")).status_code == 422
    # Duplicate name+version rejected; new version accepted.
    assert post(c, "tools", spec()).status_code == 409
    assert post(c, "tools", spec(version="1.1.0")).status_code == 201
    # Update with optimistic revision check.
    updated = c.put(f"/v1/tools/{created['id']}",
                    headers={"Idempotency-Key": uid(), "If-Match": str(created["revision"])},
                    json=spec(description="更新后的说明", version="1.2.0"))
    assert updated.status_code == 200, updated.text
    assert updated.json()["revision"] == created["revision"] + 1
    assert updated.json()["description"] == "更新后的说明"
    # Disable and re-enable.
    switched = post(c, f"tools/{created['id']}/switch", {"enabled": False},
                    rev=updated.json()["revision"])
    assert switched.status_code == 200 and switched.json()["enabled"] is False
    assert c.get("/v1/tools/" + created["id"]).json()["enabled"] is False
    assert all(t["id"] != created["id"] for t in c.get("/v1/tools").json())
    # Disabled tool cannot be invoked.
    assert post(c, f"tools/{created['id']}/invoke", {"input": {"q": "x"}}).status_code == 409
    assert post(c, f"tools/{created['id']}/switch", {"enabled": True},
                rev=switched.json()["revision"]).status_code == 200


def test_invoke_idempotency_timeout_and_errors(system, monkeypatch):
    c, db = system
    tool = create(c)
    calls = []
    def ok(method, url, **kwargs):
        calls.append((method, url, kwargs))
        assert url == "https://tools.example/api/search"
        assert kwargs["timeout"] == httpx.Timeout(1.5)
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        return httpx.Response(200, json={"results": [1]},
                              request=httpx.Request(method, url))
    monkeypatch.setattr(tools.httpx, "request", ok)
    key = "call-key-1"
    first = post(c, f"tools/{tool['id']}/invoke", {"input": {"q": "储能"}}, key=key)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "OK" and first.json()["replayed"] is False
    assert json.loads(first.json()["response"]) == {"results": [1]}
    # Same key and payload replays without a second outbound call.
    replay = post(c, f"tools/{tool['id']}/invoke", {"input": {"q": "储能"}}, key=key)
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    assert len(calls) == 1
    # Same key with different payload conflicts.
    assert post(c, f"tools/{tool['id']}/invoke", {"input": {"q": "其他"}}, key=key).status_code == 409
    # Non-2xx is recorded as ERROR.
    monkeypatch.setattr(tools.httpx, "request",
                        lambda m, u, **k: httpx.Response(500, text="boom", request=httpx.Request(m, u)))
    bad = post(c, f"tools/{tool['id']}/invoke", {"input": {"q": "x"}}).json()
    assert bad["status"] == "ERROR" and bad["http_status"] == 500
    # Timeout is UNKNOWN and never retried automatically.
    def timeout(m, u, **k):
        raise httpx.ReadTimeout("slow")
    monkeypatch.setattr(tools.httpx, "request", timeout)
    unknown = post(c, f"tools/{tool['id']}/invoke", {"input": {"q": "y"}}).json()
    assert unknown["status"] == "UNKNOWN"
    history = c.get(f"/v1/tools/{tool['id']}/calls").json()
    assert len(history) == 3 and any(h["status"] == "UNKNOWN" for h in history)


def request_approval(c, tool, data, key=None, run_id=None):
    r = post(c, f"tools/{tool['id']}/approvals",
             {"input": data, "run_id": run_id}, key=key)
    assert r.status_code == 201, r.text
    return r.json()


def decide_approval(c, approval, decision="approve", reason="ok", fingerprint=None,
                    headers=None):
    return c.post(f"/v1/tool-approvals/{approval['id']}/decisions",
                  headers={**{"Idempotency-Key": uid(), "If-Match": str(approval["revision"]),
                              "X-Review-Token": "review-secret-token"}, **(headers or {})},
                  json={"decision": decision, "reason": reason,
                        "fingerprint": fingerprint or approval["fingerprint"]})


def test_l3_approval_binding_and_target_allowlist(system, monkeypatch):
    c, _ = system
    tool = create(c, name="send-msg", level=3)
    calls = []
    def send(m, u, **k):
        calls.append(u)
        return httpx.Response(200, text="sent", request=httpx.Request(m, u))
    monkeypatch.setattr(tools.httpx, "request", send)
    assert post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}}).status_code == 403
    approval = request_approval(c, tool, {"msg": "hi"})
    assert approval["state"] == "PENDING" and approval["tool_version"] == tool["version"]
    # Decision must be authorized with the independent token and exact fingerprint.
    assert c.post(f"/v1/tool-approvals/{approval['id']}/decisions",
                  headers={"Idempotency-Key": uid(), "If-Match": "1"},
                  json={"decision": "approve", "fingerprint": approval["fingerprint"]}).status_code == 403
    assert decide_approval(c, approval, fingerprint="wrong").status_code == 409
    assert decide_approval(c, approval, decision="reject", reason="").status_code == 422
    decided = decide_approval(c, approval)
    assert decided.status_code == 200, decided.text
    assert decided.json()["state"] == "APPROVED"
    # Approval is bound to the exact input; different input conflicts without consuming it.
    assert post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "other"}},
                headers={"X-Approval-Id": approval["id"]}).status_code == 409
    first = post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}},
                 headers={"X-Approval-Id": approval["id"]}, key="l3-key")
    assert first.status_code == 200 and first.json()["status"] == "OK", first.text
    assert len(calls) == 1
    # Replaying the same idempotency key returns the stored result without re-sending.
    replay = post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}},
                  headers={"X-Approval-Id": approval["id"]}, key="l3-key")
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    assert len(calls) == 1
    # A decided approval can only authorize one outbound action.
    assert post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}},
                headers={"X-Approval-Id": approval["id"]}).status_code == 403
    # Target allowlist is re-checked before outbound calls.
    monkeypatch.setattr(tools, "check_target", lambda url, allow: (_ for _ in ()).throw(
        __import__("fastapi").HTTPException(403, "工具目标不在允许列表中")))
    second = request_approval(c, tool, {"msg": "hi"})
    assert decide_approval(c, second).status_code == 200
    denied = post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}},
                  headers={"X-Approval-Id": second["id"]}).json()
    assert denied["status"] == "ERROR" and "允许列表" in denied["response"]


def test_tool_update_revokes_approval_and_invalidates_versioned_idempotency(system, monkeypatch):
    c, _ = system
    tool = create(c, name="send-msg", level=3)
    monkeypatch.setattr(tools.httpx, "request",
                        lambda m, u, **k: httpx.Response(200, text="ok", request=httpx.Request(m, u)))
    approval = request_approval(c, tool, {"msg": "hi"})
    assert decide_approval(c, approval).status_code == 200
    # Updating the tool (new version/revision) revokes outstanding approvals.
    updated = c.put(f"/v1/tools/{tool['id']}",
                    headers={"Idempotency-Key": uid(), "If-Match": str(tool["revision"])},
                    json=spec(name="send-msg", level=3, version="2.0.0"))
    assert updated.status_code == 200, updated.text
    assert c.get(f"/v1/tool-approvals/{approval['id']}").json()["state"] == "REVOKED"
    assert post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}},
                headers={"X-Approval-Id": approval["id"]}).status_code == 403
    # Same idempotency key against a new tool version must conflict, not replay old output.
    plain = create(c, name="plain-tool", level=1)
    first = post(c, f"tools/{plain['id']}/invoke", {"input": {"q": "a"}}, key="version-key")
    assert first.status_code == 200 and first.json()["replayed"] is False
    changed = c.put(f"/v1/tools/{plain['id']}",
                    headers={"Idempotency-Key": uid(), "If-Match": str(plain["revision"])},
                    json=spec(name="plain-tool", level=1, version="2.0.0"))
    assert changed.status_code == 200
    conflict = post(c, f"tools/{plain['id']}/invoke", {"input": {"q": "a"}}, key="version-key")
    assert conflict.status_code == 409


def test_tool_cost_settles_once_and_unknown_holds_reservation(system, monkeypatch):
    c, db = system
    monkeypatch.setenv("DAILY_CENTS", "1000")
    monkeypatch.setenv("RUN_CENTS", "500")
    tool = create(c, name="paid-tool", cost_cents=25,
                  input_schema={"type": "object", "required": ["q"]})
    monkeypatch.setattr(tools.httpx, "request",
                        lambda m, u, **k: httpx.Response(200, text="ok",
                                                         request=httpx.Request(m, u)))
    first = post(c, f"tools/{tool['id']}/invoke", {"input": {"q": "a"}}, key="paid-key")
    assert first.status_code == 200 and first.json()["status"] == "OK"
    with db.connect() as conn:
        charges = conn.execute(__import__("sqlalchemy").text(
            "SELECT ref,cents,state FROM cost_entries WHERE kind='tool'")).mappings().all()
        assert len(charges) == 1 and charges[0]["cents"] == 25 and charges[0]["state"] == "settled"
    # Replaying the same key neither re-sends nor settles a second charge.
    replay = post(c, f"tools/{tool['id']}/invoke", {"input": {"q": "a"}}, key="paid-key")
    assert replay.status_code == 200 and replay.json()["replayed"] is True
    with db.connect() as conn:
        assert conn.execute(__import__("sqlalchemy").text(
            "SELECT count(*) FROM cost_entries WHERE kind='tool'")).scalar() == 1
        budget = c.get("/v1/operations").json()["budget"]
        assert budget["used"] == 25 and budget["settled"] == 25
    # Unknown result keeps its reservation held and replay never re-sends.
    calls = []
    def timeout(m, u, **k):
        calls.append(u)
        raise httpx.ReadTimeout("slow")
    monkeypatch.setattr(tools.httpx, "request", timeout)
    unknown = post(c, f"tools/{tool['id']}/invoke", {"input": {"q": "b"}}, key="unknown-key")
    assert unknown.status_code == 200 and unknown.json()["status"] == "UNKNOWN"
    replay_unknown = post(c, f"tools/{tool['id']}/invoke", {"input": {"q": "b"}},
                          key="unknown-key")
    assert replay_unknown.status_code == 200 and replay_unknown.json()["replayed"] is True
    assert replay_unknown.json()["status"] == "UNKNOWN" and len(calls) == 1
    with db.connect() as conn:
        rows = conn.execute(__import__("sqlalchemy").text(
            "SELECT cents,state FROM cost_entries WHERE kind='tool' ORDER BY created_at")).mappings().all()
        assert len(rows) == 2
        assert sorted((r["cents"], r["state"]) for r in rows) == [(25, "held"), (25, "settled")]
        budget = c.get("/v1/operations").json()["budget"]
        assert budget["used"] == 50 and budget["settled"] == 25


def test_blocked_tool_calls_send_zero_and_release_charges(system, monkeypatch):
    c, db = system
    monkeypatch.setenv("DAILY_CENTS", "1000")
    monkeypatch.setenv("RUN_CENTS", "500")
    calls = []
    def send(m, u, **k):
        calls.append(u)
        return httpx.Response(200, text="ok", request=httpx.Request(m, u))
    monkeypatch.setattr(tools.httpx, "request", send)
    tool = create(c, name="guarded-send", cost_cents=10,
                  input_schema={"type": "object", "required": ["msg"],
                                "properties": {"msg": {"type": "string"}}})
    # Global stop blocks before any dispatch or charge.
    with db.begin() as conn:
        conn.execute(__import__("sqlalchemy").text(
            "UPDATE controls SET stopped=1,revision=revision+1 WHERE id=1"))
    stopped = post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}})
    assert stopped.status_code == 409 and calls == []
    with db.begin() as conn:
        conn.execute(__import__("sqlalchemy").text("UPDATE controls SET stopped=0 WHERE id=1"))
    # Schema rejection creates no charge and no outbound request.
    assert post(c, f"tools/{tool['id']}/invoke", {"input": {"wrong": 1}}).status_code == 422
    # Target recheck failure records ERROR, deletes the charge and sends nothing.
    original_target = tools.check_target
    monkeypatch.setattr(tools, "check_target",
                        lambda url, allow: (_ for _ in ()).throw(
                            __import__("fastapi").HTTPException(403, "工具目标不在允许列表中")))
    blocked_target = post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}})
    assert blocked_target.status_code == 200 and blocked_target.json()["status"] == "ERROR"
    monkeypatch.setattr(tools, "check_target", original_target)
    # Over-budget requests are rejected before dispatch.
    monkeypatch.setenv("RUN_CENTS", "0")
    over = post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}})
    assert over.status_code == 409 and calls == []
    monkeypatch.setenv("RUN_CENTS", "500")
    with db.connect() as conn:
        assert conn.execute(__import__("sqlalchemy").text(
            "SELECT count(*) FROM cost_entries WHERE kind='tool'")).scalar() == 0
        assert conn.execute(__import__("sqlalchemy").text(
            "SELECT count(*) FROM tool_calls WHERE status='OK' OR status='SENDING'")).scalar() == 0


def test_paused_run_blocks_tool_dispatch_without_outbound_call(system, monkeypatch):
    c, db = system
    calls = []
    monkeypatch.setattr(tools.httpx, "request",
                        lambda m, u, **k: calls.append(u) or httpx.Response(
                            200, text="sent", request=httpx.Request(m, u)))
    tool = create(c, name="paused-guard")
    task = c.post("/v1/runs", headers={"Idempotency-Key": uid()},
                  json={"agent_version": "ai-v1", "delivery": "draft"}).json()
    detail = c.get(task["url"]).json()
    paused = post(c, f"runs/{detail['id']}/commands",
                  {"action": "pause", "reason": "pause test"}, rev=detail["revision"])
    assert paused.status_code == 200 and paused.json()["status"] == "PAUSED"
    blocked = post(c, f"tools/{tool['id']}/invoke",
                   {"input": {"msg": "hello"}, "run_id": detail["id"]})
    assert blocked.status_code == 409 and calls == []


def test_l3_approval_competition_stop_and_cancel_send_zero_or_once(system, monkeypatch):
    c, db = system
    calls = []
    def send(m, u, **k):
        calls.append(u)
        return httpx.Response(200, text="sent", request=httpx.Request(m, u))
    monkeypatch.setattr(tools.httpx, "request", send)
    tool = create(c, name="race-send", level=3)
    approval = request_approval(c, tool, {"msg": "hi"})
    assert decide_approval(c, approval).status_code == 200
    # Two concurrent invocations with different keys for one approval:
    # the unique approval binding guarantees at most one outbound call.
    from concurrent.futures import ThreadPoolExecutor
    def invoke(key):
        return post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}},
                    headers={"X-Approval-Id": approval["id"]}, key=key)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(invoke, ["race-a", "race-b"]))
    codes = sorted(r.status_code for r in results)
    assert codes[0] == 200 and codes[1] in (403, 409), [r.text for r in results]
    assert len(calls) == 1
    # A cancelled run blocks tool dispatch.
    done = worker_finished_task(c, db)
    cancel_url = f"/v1/runs/{done['id']}/commands"
    assert c.post(cancel_url, headers={"Idempotency-Key": uid(), "If-Match": str(done["revision"])},
                  json={"action": "cancel", "reason": "stop"}).status_code == 200
    cancelled = post(c, f"tools/{tool['id']}/invoke",
                     {"input": {"msg": "hi"}, "run_id": done["id"]})
    assert cancelled.status_code == 409 and len(calls) == 1
    # Approved L3 action after global stop returns 409 and never sends.
    second = request_approval(c, tool, {"msg": "after-stop"})
    assert decide_approval(c, second).status_code == 200
    with db.begin() as conn:
        conn.execute(__import__("sqlalchemy").text(
            "UPDATE controls SET stopped=1,revision=revision+1 WHERE id=1"))
    stopped = post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "after-stop"}},
                   headers={"X-Approval-Id": second["id"]})
    assert stopped.status_code == 409 and len(calls) == 1


def worker_finished_task(c, db):
    from app import worker
    from app.db import now
    while job := worker.claim(db):
        if job["id"].startswith("unused"):
            continue
        # Only advance the run created for this test; seeded runs are already done.
        worker.execute(db, job)
    from app.db import query
    with db.begin() as conn:
        query(conn, "UPDATE controls SET stopped=0")
        query(conn, "UPDATE runs SET status='CANCELLED' WHERE status='WAIT_APPROVAL'")
    task = c.post("/v1/runs", headers={"Idempotency-Key": uid()},
                  json={"agent_version": "ai-v1", "delivery": "draft"}).json()
    return c.get(task["url"]).json()


def test_tool_approval_auth_self_review_and_workspace_isolation(tmp_path, monkeypatch):
    from app.main import create_app
    monkeypatch.setenv("AUTH_REQUIRED", "1")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_USER", "admin")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "admin-secret-1")
    monkeypatch.setenv("REVIEW_TOKEN", "review-secret-token")
    app = create_app(f"sqlite:///{tmp_path}/tools-auth.db", False)
    def login(username, password):
        r = c.post("/v1/auth/login", json={"username": username, "password": password})
        assert r.status_code == 200, r.text
        token = r.cookies["agentos_session"]
        c.cookies.clear()
        return {"Authorization": "Bearer " + token}
    with TestClient(app) as c:
        admin = login("admin", "admin-secret-1")
        assert post(c, "workspaces", {"id": "team-b", "name": "团队 B"},
                    headers=admin).status_code == 201
        for username, role in (("badmin", "admin"), ("bop1", "operator"), ("bop2", "operator")):
            assert post(c, "users", {"username": username, "password": username + "-pass-1",
                                     "workspace_id": "team-b", "role": role},
                        headers=admin).status_code == 201
        badmin = login("badmin", "badmin-pass-1")
        bop1 = login("bop1", "bop1-pass-1")
        bop2 = login("bop2", "bop2-pass-1")
        # Team admin cannot create users in another workspace and cannot touch global backups.
        assert post(c, "users", {"username": "cross", "password": "cross-pass-1",
                                 "workspace_id": "default", "role": "operator"},
                    headers=badmin).status_code == 403
        assert c.get("/v1/backups", headers=badmin).status_code == 403
        tool = post(c, "tools", spec(name="notify-team", level=3), headers=badmin).json()
        approval = post(c, f"tools/{tool['id']}/approvals", {"input": {"msg": "hi"}},
                        headers=bop1).json()
        # Requester cannot approve their own tool action; another operator can.
        assert decide_approval(c, approval, headers=bop1).status_code == 403
        decision = decide_approval(c, approval, headers=bop2)
        assert decision.status_code == 200, decision.text
        assert decision.json()["state"] == "APPROVED"
        # Default-workspace admin cannot read the team approval or tool.
        assert c.get(f"/v1/tool-approvals/{approval['id']}", headers=admin).status_code == 404
        assert c.get(f"/v1/tools/{tool['id']}", headers=admin).status_code == 404
        # Approval list is workspace scoped.
        listed = c.get(f"/v1/tools/{tool['id']}/approvals", headers=bop1).json()
        assert [x["id"] for x in listed] == [approval["id"]]
        # Revoking the operator's write permission blocks the approved action
        # before any outbound request is attempted.
        calls = []
        monkeypatch.setattr(tools.httpx, "request",
                            lambda m, u, **k: calls.append(u) or httpx.Response(
                                200, text="sent", request=httpx.Request(m, u)))
        with app.state.db.begin() as db:
            from app.db import query
            query(db, "UPDATE users SET role='viewer' WHERE username='bop1'")
        blocked = post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}},
                       headers={**bop1, "X-Approval-Id": approval["id"]})
        assert blocked.status_code == 403 and calls == []
        with app.state.db.connect() as db:
            from app.db import query
            assert query(db, "SELECT count(*) FROM tool_calls").scalar() == 0


@pytest.mark.parametrize("tool_first", [True, False])
def test_tools_and_task_share_run_limit(system, monkeypatch, tool_first):
    from app import worker, delivery
    from app.db import query
    c, db = system
    monkeypatch.setenv("DAILY_CENTS", "100")
    monkeypatch.setenv("RUN_CENTS", "3")
    calls = []
    def send(*args, **kwargs):
        calls.append(1)
        return httpx.Response(200, text="ok")
    monkeypatch.setattr(tools.httpx, "request", send)
    run = post(c, "runs", {"agent_version": "ai-v1"}).json()["run_id"]
    tool = create(c, cost_cents=3)
    job = worker.claim(db, run)
    if not tool_first:
        assert delivery.reserve(db, job)
    res = post(c, f"tools/{tool['id']}/invoke", {"run_id": run, "input": {}})
    assert res.status_code == (200 if tool_first else 409)
    worker.execute(db, job)
    assert len(calls) == int(tool_first)
    with db.connect() as conn:
        total = query(conn, """SELECT sum(cents) FROM cost_entries WHERE run_id=:r
            AND state!='released'""", r=run).scalar()
        assert total == (3 if tool_first else 2)
        assert query(conn, "SELECT status FROM runs WHERE id=:r", r=run).scalar() == (
            "PAUSED" if tool_first else "SUCCEEDED")
