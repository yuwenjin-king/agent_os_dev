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


def test_l3_requires_review_token_and_target_allowlist(system, monkeypatch):
    c, _ = system
    tool = create(c, name="send-msg", level=3)
    monkeypatch.setattr(tools.httpx, "request",
                        lambda m, u, **k: httpx.Response(200, text="sent", request=httpx.Request(m, u)))
    assert post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}}).status_code == 403
    allowed = post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}},
                   headers={"X-Review-Token": "review-secret-token"})
    assert allowed.status_code == 200 and allowed.json()["status"] == "OK"
    # Target allowlist is re-checked before outbound calls.
    monkeypatch.setattr(tools, "check_target", lambda url, allow: (_ for _ in ()).throw(
        __import__("fastapi").HTTPException(403, "工具目标不在允许列表中")))
    denied = post(c, f"tools/{tool['id']}/invoke", {"input": {"msg": "hi"}},
                  headers={"X-Review-Token": "review-secret-token"}).json()
    assert denied["status"] == "ERROR" and "允许列表" in denied["response"]
