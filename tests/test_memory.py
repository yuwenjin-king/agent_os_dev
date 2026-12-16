import pytest
from fastapi.testclient import TestClient

from app import auth, memory, worker
from app.db import now, query, uid
from app.main import create_app


@pytest.fixture
def system(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "1")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_USER", "admin")
    monkeypatch.setenv("BOOTSTRAP_ADMIN_PASSWORD", "admin-secret-1")
    app = create_app(f"sqlite:///{tmp_path}/mem.db", False)
    with TestClient(app) as c:
        yield c, app.state.db


def login(c, username, password):
    r = c.post("/v1/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    token = r.cookies["agentos_session"]
    c.cookies.clear()
    return {"Authorization": "Bearer " + token}


def test_chunk_and_embedding_deterministic():
    text = "园区储能投运。" * 120
    chunks = memory.chunk_text(text)
    assert len(chunks) > 1 and all(len(c) <= memory.CHUNK_SIZE for c in chunks)
    a = memory.embed("人工智能模型发布")
    b = memory.embed("人工智能模型发布")
    assert a == b and len(a) == memory.DIM


def test_memory_workspace_isolation_search_and_expiry(system, monkeypatch):
    c, db = system
    admin = login(c, "admin", "admin-secret-1")
    post = lambda path, body, headers=admin: c.post("/v1/" + path, headers={**headers, "Idempotency-Key": uid()}, json=body)
    assert post("workspaces", {"id": "team-b", "name": "团队 B"}).status_code == 201
    assert post("users", {"username": "op", "password": "operator-pass-1",
                          "workspace_id": "team-b", "role": "operator"}).status_code == 201
    op = login(c, "op", "operator-pass-1")
    added = post("memory", {"title": "储能观察", "source": "调研", "content": "园区储能投运，需观察高峰购电量的变化。",
                            "ttl_days": 10})
    assert added.status_code == 201, added.text
    doc_id = added.json()["id"]
    assert added.json()["chunks"] >= 1
    found = c.post("/v1/memory/search", headers=admin, json={"query": "储能高峰购电"}).json()["items"]
    assert found and found[0]["document_id"] == doc_id and found[0]["score"] > 0
    # Other workspace cannot see or delete the document.
    assert c.get("/v1/memory", headers=op).json()["items"] == []
    assert c.post("/v1/memory/search", headers=op, json={"query": "储能"}).json()["items"] == []
    delete = c.delete(f"/v1/memory/{doc_id}", headers={**op, "Idempotency-Key": uid()})
    assert delete.status_code == 404
    # Expired memories are purged on read.
    with db.begin() as conn:
        query(conn, "UPDATE memory_documents SET expires_at=:t WHERE id=:id", t=now() - 1, id=doc_id)
    assert c.get("/v1/memory", headers=admin).json()["items"] == []
    with db.connect() as conn:
        assert memory.one(conn, "SELECT count(*) AS n FROM memory_chunks").n == 0
    assert memory.purge(db) == 0


def test_ingest_run_draft_and_delete(system):
    c, db = system
    admin = login(c, "admin", "admin-secret-1")
    task = c.post("/v1/trials", headers={**admin, "Idempotency-Key": uid()},
                  json={"name": "记忆来源", "topic": "新能源", "limit": 1}).json()
    while job := worker.claim(db):
        worker.execute(db, job)
    ingested = c.post(f"/v1/runs/{task['run_id']}/memory",
                      headers={**admin, "Idempotency-Key": uid()}, json={"ttl_days": 7})
    assert ingested.status_code == 201, ingested.text
    doc = ingested.json()
    assert doc["source"] == "运行草稿" and doc["source_ref"] == task["run_id"]
    items = c.get("/v1/memory", headers=admin).json()["items"]
    assert any(x["id"] == doc["id"] for x in items)
    deleted = c.request("DELETE", f"/v1/memory/{doc['id']}",
                        headers={**admin, "Idempotency-Key": uid()})
    assert deleted.status_code == 200
    assert c.get("/v1/memory", headers=admin).json()["items"] == []


def test_memory_idempotency_covers_content_and_source_ref(system):
    c, _ = system
    admin = login(c, "admin", "admin-secret-1")
    base = {"title": "幂等观察", "source": "调研", "content": "第一条内容：储能。", "ttl_days": 7}
    headers = {**admin, "Idempotency-Key": "memory-same-key"}
    first = c.post("/v1/memory", headers=headers, json=base)
    assert first.status_code == 201
    different_content = c.post("/v1/memory", headers=headers,
                               json=dict(base, content="第二条内容：光伏。"))
    assert different_content.status_code == 409
    different_ref = c.post("/v1/memory", headers=headers,
                           json=dict(base, source_ref="doc-2"))
    assert different_ref.status_code == 409
    replay = c.post("/v1/memory", headers=headers, json=base)
    assert replay.status_code == 201 and replay.json()["id"] == first.json()["id"]
