"""Workspace-scoped long-term memory with local vector retrieval.

Embeddings are deterministic hashed token/n-gram vectors. They need no external
service and keep retrieval scoped to the caller's workspace and unexpired
documents. The storage schema can later be moved to pgvector without changing
the retrieval contract.
"""
import hashlib
import json
import math
import re
from pathlib import Path

from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import auth
from .db import digest, now, one, query, uid

DAY = 86_400_000
DIM = 128
CHUNK_SIZE = 420
CHUNK_OVERLAP = 60


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class MemoryCreate(Input):
    title: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=50_000)
    source: str = Field(min_length=1, max_length=40)
    source_ref: str = Field(default="", max_length=120)
    ttl_days: int = Field(default=30, ge=1, le=365)


class MemorySearch(Input):
    query: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=5, ge=1, le=20)


class RunMemory(Input):
    ttl_days: int = Field(default=30, ge=1, le=365)


def features(text):
    text = text.casefold()
    out = []
    for word in re.findall(r"[a-z0-9][a-z0-9_.-]*", text):
        if len(word) > 1:
            out.append("w:" + word)
    for run in re.findall(r"[㐀-鿿]+", text):
        for ch in run:
            out.append("c:" + ch)
        for i in range(len(run) - 1):
            out.append("b:" + run[i:i + 2])
    return out


def embed(text):
    vector = [0.0] * DIM
    counts = {}
    for item in features(text):
        counts[item] = counts.get(item, 0.0) + 1.0
    for item, weight in counts.items():
        digest = hashlib.sha256(item.encode()).digest()
        index = int.from_bytes(digest[:4], "big") % DIM
        sign = 1.0 if digest[4] & 1 else -1.0
        # Sublinear term weighting dampens repeated words.
        vector[index] += sign * (1.0 + math.log(weight))
    norm = math.sqrt(sum(x * x for x in vector))
    if norm:
        vector = [round(x / norm, 6) for x in vector]
    return vector


def cosine(a, b):
    if len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


def chunk_text(text, size=CHUNK_SIZE, overlap=CHUNK_OVERLAP):
    text = re.sub(r"\r\n?", "\n", text).strip()
    if not text:
        raise HTTPException(422, "记忆内容不能为空")
    paragraphs = [p.strip() for p in re.split(r"\n{2,}", text) if p.strip()]
    pieces = []
    for paragraph in paragraphs:
        if len(paragraph) <= size:
            pieces.append(paragraph)
            continue
        sentences = [s for s in re.split(r"(?<=[。！？.!?])\s*", paragraph) if s.strip()]
        current = ""
        for sentence in sentences:
            if len(sentence) > size:
                if current:
                    pieces.append(current)
                    current = ""
                step = size - overlap
                for i in range(0, len(sentence), max(1, step)):
                    pieces.append(sentence[i:i + size])
                continue
            if len(current) + len(sentence) <= size:
                current += sentence
            else:
                if current:
                    pieces.append(current)
                current = sentence
        if current:
            pieces.append(current)
    chunks, buffer = [], ""
    for piece in pieces:
        candidate = (buffer + "\n" + piece).strip() if buffer else piece
        if len(candidate) <= size:
            buffer = candidate
        else:
            if buffer:
                chunks.append(buffer)
            tail = buffer[-overlap:] if buffer and len(buffer) > overlap else ""
            buffer = (tail + "\n" + piece).strip() if tail else piece
            if len(buffer) > size:
                chunks.append(buffer[:size])
                buffer = buffer[size:]
    if buffer:
        chunks.append(buffer)
    return [c.strip() for c in chunks if c.strip()] or [text[:size]]


def purge(engine, ts=None):
    ts = ts if ts is not None else now()
    with engine.begin() as c:
        query(c, """DELETE FROM memory_chunks WHERE document_id IN
            (SELECT id FROM memory_documents WHERE expires_at<=:ts)""", ts=ts)
        result = query(c, "DELETE FROM memory_documents WHERE expires_at<=:ts", ts=ts)
        return result.rowcount


def write_document(c, workspace, title, content, source, source_ref="",
                   ttl_days=30, created_by=None):
    ts = now()
    chunks = chunk_text(content)
    doc_id = uid()
    query(c, """INSERT INTO memory_documents
        (id,workspace_id,title,source,source_ref,version,created_by,created_at,expires_at)
        VALUES(:id,:ws,:title,:source,:ref,1,:by,:ts,:exp)""",
          id=doc_id, ws=workspace, title=title.strip()[:120], source=source.strip()[:40],
          ref=source_ref[:120], by=created_by, ts=ts, exp=ts + ttl_days * DAY)
    for ordinal, text in enumerate(chunks):
        query(c, """INSERT INTO memory_chunks
            (id,document_id,workspace_id,ordinal,content,embedding,created_at)
            VALUES(:id,:doc,:ws,:n,:content,:vec,:ts)""",
              id=uid(), doc=doc_id, ws=workspace, n=ordinal, content=text,
              vec=json.dumps(embed(text)), ts=ts)
    return {"id": doc_id, "workspace_id": workspace,
            "title": title.strip()[:120], "source": source.strip()[:40],
            "source_ref": source_ref[:120], "version": 1, "created_by": created_by,
            "created_at": ts, "expires_at": ts + ttl_days * DAY, "chunks": len(chunks)}


def add_document(engine, workspace, title, content, source, source_ref="",
                 ttl_days=30, created_by=None):
    with engine.begin() as c:
        return write_document(c, workspace, title, content, source, source_ref, ttl_days, created_by)


def list_documents(engine, workspace, limit=20, offset=0):
    ts = now()
    with engine.connect() as c:
        rows = query(c, """SELECT d.id,d.workspace_id,d.title,d.source,d.source_ref,d.version,
            d.created_by,d.created_at,d.expires_at,
            (SELECT count(*) FROM memory_chunks m WHERE m.document_id=d.id) AS chunks
            FROM memory_documents d WHERE d.workspace_id=:ws AND d.expires_at>:ts
            ORDER BY d.created_at DESC,d.id LIMIT :n OFFSET :o""",
                      ws=workspace, ts=ts, n=limit, o=offset).mappings().all()
        return [dict(r) for r in rows]


def search(engine, workspace, text, limit=5):
    ts = now()
    probe = embed(text)
    with engine.connect() as c:
        rows = query(c, """SELECT m.id AS chunk_id,m.document_id,m.ordinal,m.content,m.embedding,
            d.title,d.source,d.source_ref,d.created_at,d.expires_at
            FROM memory_chunks m JOIN memory_documents d ON d.id=m.document_id
            WHERE m.workspace_id=:ws AND d.workspace_id=:ws AND d.expires_at>:ts""",
                      ws=workspace, ts=ts).mappings().all()
    scored = []
    for row in rows:
        try:
            vector = json.loads(row.embedding)
        except (ValueError, TypeError):
            continue
        score = cosine(probe, vector)
        if score > 0:
            scored.append((score, row))
    scored.sort(key=lambda item: (-item[0], item[1].created_at, item[1].chunk_id))
    return [dict(chunk_id=row.chunk_id, document_id=row.document_id, ordinal=row.ordinal,
                 content=row.content, score=round(score, 4), title=row.title, source=row.source,
                 source_ref=row.source_ref, created_at=row.created_at, expires_at=row.expires_at)
            for score, row in scored[:limit]]


def delete_document(engine, workspace, doc_id):
    with engine.begin() as c:
        row = one(c, "SELECT id FROM memory_documents WHERE id=:id AND workspace_id=:ws",
                  id=doc_id, ws=workspace)
        if not row:
            return False
        query(c, "DELETE FROM memory_chunks WHERE document_id=:id", id=doc_id)
        query(c, "DELETE FROM memory_documents WHERE id=:id", id=doc_id)
        return True


def install(api, engine, mutate):
    @api.get("/v1/memory")
    def memory_list(request: Request, limit: int = 20, offset: int = 0):
        ctx = auth.need(request, "read")
        purge(engine)
        return {"items": list_documents(engine, ctx["workspace_id"],
                                        min(100, max(1, limit)), max(0, offset))}

    @api.post("/v1/memory", status_code=201)
    def memory_add(body: MemoryCreate, request: Request, idempotency_key: str = Header()):
        ctx = auth.need(request, "write")
        def operation(c):
            return write_document(c, ctx["workspace_id"], body.title, body.content,
                                  body.source, body.source_ref, body.ttl_days, ctx["user_id"])
        return mutate(engine, idempotency_key,
                      ["memory.add", body.title, body.source, body.source_ref, body.ttl_days,
                       auth.sensitive_digest(body.content, "memory.add")], operation, ctx,
                      request.state.id)

    @api.post("/v1/memory/search")
    def memory_search(body: MemorySearch, request: Request):
        ctx = auth.need(request, "read")
        purge(engine)
        return {"items": search(engine, ctx["workspace_id"], body.query, body.limit)}

    @api.delete("/v1/memory/{doc}")
    def memory_delete(doc: str, request: Request, idempotency_key: str = Header()):
        ctx = auth.need(request, "write")
        def operation(c):
            row = one(c, "SELECT id FROM memory_documents WHERE id=:id AND workspace_id=:ws",
                      id=doc, ws=ctx["workspace_id"])
            if not row:
                raise HTTPException(404, "找不到记忆文档")
            query(c, "DELETE FROM memory_chunks WHERE document_id=:id", id=doc)
            query(c, "DELETE FROM memory_documents WHERE id=:id", id=doc)
            return {"deleted": doc}
        return mutate(engine, idempotency_key, ["memory.delete", doc], operation, ctx, request.state.id)

    @api.post("/v1/runs/{run}/memory", status_code=201)
    def memory_from_run(run: str, body: RunMemory, request: Request, idempotency_key: str = Header()):
        ctx = auth.need(request, "write")
        with engine.connect() as c:
            row = one(c, "SELECT * FROM runs WHERE id=:id AND workspace_id=:ws",
                      id=run, ws=ctx["workspace_id"])
            if not row:
                raise HTTPException(404, "找不到记录")
            artifact = one(c, "SELECT body FROM artifacts WHERE run_id=:id", id=run)
            if not artifact:
                raise HTTPException(409, "任务尚无可用草稿")
            name = json.loads(row.config).get("name", "运行草稿")
        def operation(c):
            return write_document(c, ctx["workspace_id"], name, artifact.body,
                                  "运行草稿", run, body.ttl_days, ctx["user_id"])
        return mutate(engine, idempotency_key,
                      ["memory.from_run", run, body.ttl_days,
                       auth.sensitive_digest(artifact.body, "memory.from_run")],
                      operation, ctx, request.state.id)
