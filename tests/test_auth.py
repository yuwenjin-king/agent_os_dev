import pytest
from fastapi.testclient import TestClient

from app import worker
from app.db import uid
from app.main import create_app


@pytest.fixture
def auth_app(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "1")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_USER", "admin")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "admin-secret-1")
    monkeypatch.setenv("REVIEW_TOKEN", "review-secret")
    monkeypatch.setenv("MONITOR_TOKEN", "service-secret-token")
    app = create_app(f"sqlite:///{tmp_path}/auth.db", False)
    with TestClient(app) as c:
        yield c, app.state.db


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


def test_login_required_and_bootstrap(auth_app):
    c, db = auth_app
    assert c.get("/v1/runs").status_code == 401
    me = c.get("/v1/auth/me").json()
    assert me == {"auth_required": True, "authenticated": False}
    assert c.post("/v1/auth/login", json={"username": "admin", "password": "wrong"}).status_code == 401
    admin = login(c, "admin", "admin-secret-1")
    me = c.get("/v1/auth/me", headers=admin).json()
    assert me["authenticated"] and me["role"] == "admin" and me["workspace_id"] == "default"
    assert c.get("/v1/runs", headers=admin).status_code == 200
    # Service token can call internal monitor endpoints only with capability.
    assert c.post("/v1/monitor/probes").status_code == 401
    assert c.post("/v1/monitor/probes", headers={"X-Monitor-Token": "service-secret-token"}).status_code == 200
    assert c.get("/v1/monitor", headers=admin).status_code == 200


def test_workspace_isolation_roles_and_self_approval(auth_app):
    c, db = auth_app
    admin = login(c, "admin", "admin-secret-1")
    assert post(c, "workspaces", admin, {"id": "team-b", "name": "团队 B"}).status_code == 201
    assert post(c, "users", admin, {"username": "op1", "password": "operator-pass-1",
                                    "workspace_id": "team-b", "role": "operator"}).status_code == 201
    assert post(c, "users", admin, {"username": "op2", "password": "operator-pass-2",
                                    "workspace_id": "team-b", "role": "operator"}).status_code == 201
    assert post(c, "users", admin, {"username": "viewer", "password": "viewer-pass-1",
                                    "workspace_id": "team-b", "role": "viewer"}).status_code == 201
    audit = post(c, "users", admin, {"username": "leaktest", "password": "super-secret-pw",
                                     "workspace_id": "team-b", "role": "viewer"})
    assert audit.status_code == 201
    logs = c.get("/v1/audit", headers=admin).json()["items"]
    assert "super-secret-pw" not in str(logs)
    assert any(x["action"] == "user.create" for x in logs)
    op1 = login(c, "op1", "operator-pass-1")
    op2 = login(c, "op2", "operator-pass-2")
    viewer = login(c, "viewer", "viewer-pass-1")
    # Viewer is read-only.
    assert post(c, "trials", viewer,
                {"name": "只读", "topic": "人工智能", "limit": 1}).status_code == 403
    assert c.get("/v1/trials", headers=viewer).status_code in (404, 405)
    assert c.get("/v1/runs", headers=viewer).json()["items"] == []
    # Same idempotency key in different workspaces must not collide.
    trial_b = post(c, "trials", op1, {"name": "团队任务", "topic": "人工智能", "limit": 1}, key="shared")
    assert trial_b.status_code == 202
    assert post(c, "trials", op1, {"name": "团队任务", "topic": "人工智能", "limit": 1},
                key="shared").json() == trial_b.json()
    trial_default = post(c, "trials", admin, {"name": "默认任务", "topic": "新能源", "limit": 1},
                         key="shared")
    assert trial_default.status_code == 202
    assert trial_default.json()["run_id"] != trial_b.json()["run_id"]
    run_id = trial_b.json()["run_id"]
    assert c.get("/v1/runs/" + run_id, headers=admin).status_code == 404
    assert c.get("/v1/runs/" + run_id, headers=op1).status_code == 200
    assert c.get("/v1/runs", headers=admin).json()["items"]
    assert all(x["id"] != run_id for x in c.get("/v1/runs", headers=admin).json()["items"])
    # Publish in team-b; default workspace cannot use the version.
    while job := worker.claim(db):
        worker.execute(db, job)
    published = post(c, "agents/new/versions", op1, {"trial_id": run_id}, rev=0)
    assert published.status_code == 200, published.text
    version = published.json()["agent_version"]
    assert post(c, "runs", admin, {"agent_version": version}).status_code == 404
    # Self approval forbidden; second operator may approve.
    task = post(c, "runs", op1, {"agent_version": version, "delivery": "test"}).json()
    while job := worker.claim(db):
        worker.execute(db, job)
    detail = c.get(task["url"], headers=op1).json()
    assert detail["status"] == "WAIT_APPROVAL"
    fp = detail["approval"]["fingerprint"]
    payload = {"decision": "approve", "fingerprint": fp, "reason": "ok"}
    self_vote = c.post(f"/v1/approvals/{detail['id']}/decisions",
                       headers={**op1, "Idempotency-Key": uid(), "If-Match": str(detail["revision"]),
                                "X-Review-Token": "review-secret"}, json=payload)
    assert self_vote.status_code == 403
    other_vote = c.post(f"/v1/approvals/{detail['id']}/decisions",
                        headers={**op2, "Idempotency-Key": uid(), "If-Match": str(detail["revision"]),
                                 "X-Review-Token": "review-secret"}, json=payload)
    assert other_vote.status_code == 200, other_vote.text
    # Viewer cannot invoke admin APIs.
    assert c.get("/v1/users", headers=viewer).status_code == 403
    assert c.get("/v1/audit", headers=viewer).status_code == 403
    assert c.get("/v1/backups", headers=viewer).status_code == 403


def test_password_change_and_logout(auth_app):
    c, _ = auth_app
    admin = login(c, "admin", "admin-secret-1")
    changed = c.post("/v1/auth/password", headers=admin,
                     json={"old_password": "admin-secret-1", "new_password": "admin-secret-2"})
    assert changed.status_code == 200, changed.text
    # Existing session was invalidated by password change.
    assert c.get("/v1/auth/me", headers=admin).json()["authenticated"] is False
    fresh = login(c, "admin", "admin-secret-2")
    assert c.post("/v1/auth/logout", headers=fresh).status_code == 200
    assert c.get("/v1/auth/me", headers=fresh).json()["authenticated"] is False
