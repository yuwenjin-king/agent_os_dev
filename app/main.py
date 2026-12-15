import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event, Thread
from typing import Literal

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .db import add_version, database, digest, encode, enqueue, migrate, now, one, query, uid
from .worker import serve
from .gateway import Route, MODELS, validate
from .operations import install
from .research import ResearchConfig, FEEDS
from .planner import preview


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Config(Input):
    name: str = Field(min_length=1, max_length=32, pattern=r"^[\w \-]+$")
    topic: Literal["人工智能", "新能源", "消费零售"]
    limit: int = Field(default=5, ge=1, le=5)


class Publish(Input):
    trial_id: str


class Params(Input):
    scenario: Literal["normal", "partial", "empty", "partial_empty", "failure", "transient"] = "normal"


class Submission(Route):
    agent_version: str
    input: Params = Params()
    delivery: Literal["draft", "test"] = "draft"


class Command(Input):
    action: Literal["pause", "resume", "cancel", "rerun"]
    reason: str = Field(min_length=1, max_length=200)


def required(row):
    if row is None:
        raise HTTPException(404, "找不到记录")
    return row


def mutate(engine, key, payload, operation):
    if not key.strip() or len(key) > 128:
        raise HTTPException(400, "无效请求键")
    sha = digest(encode(payload))
    with engine.begin() as c:
        new = query(c, """INSERT INTO requests VALUES (:key,:sha,'{}')
            ON CONFLICT(key) DO NOTHING""", key=key, sha=sha)
        if not new.rowcount:
            row = one(c, "SELECT * FROM requests WHERE key=:key", key=key)
            if row.digest != sha:
                raise HTTPException(409, "同一请求键对应不同内容")
            return json.loads(row.result)
        result = operation(c)
        query(c, "UPDATE requests SET result=:r WHERE key=:key", r=encode(result), key=key)
        return result


def serialize(row):
    return dict(row, config=json.loads(row.config))


def create_app(url=None, embedded=None):
    engine = database(url)

    @asynccontextmanager
    async def lifespan(app):
        migrate(engine)
        stop = Event()
        worker = Thread(target=serve, args=(engine, stop), daemon=True)
        use_worker = embedded if embedded is not None else os.getenv("EMBED_WORKER", "1") == "1"
        if use_worker:
            worker.start()
        try:
            yield
        finally:
            stop.set()
            if worker.is_alive():
                worker.join(5)
            engine.dispose()

    api = FastAPI(title="Agent OS · 模型网关", lifespan=lifespan)
    api.state.db = engine
    api.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver"])

    @api.middleware("http")
    async def request_id(request: Request, call_next):
        request.state.id = uid()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.id
        response.headers["Cache-Control"] = "no-store"
        return response

    @api.exception_handler(RequestValidationError)
    @api.exception_handler(HTTPException)
    async def fail(request, exc):
        status = getattr(exc, "status_code", 422)
        message=getattr(exc, "detail", "请检查参数与请求头")
        if isinstance(exc,RequestValidationError) and request.url.path=="/v1/research/plan":
            message="请输入明确的调研目标、名称，选择至少两个不同来源，时间范围 1 至 30 天"
        return JSONResponse(dict(code=status, message=message,
                                 retryable=False, request_id=request.state.id), status_code=status)

    @api.get("/health")
    def health():
        with engine.connect() as c:
            query(c, "SELECT 1 FROM migrations")
            return {"database": engine.dialect.name, "model": "mock", "delivery": "sandbox"}

    @api.get("/v1/research/sources")
    def sources():
        return [{"key":key,"name":value[0],"url":value[1]} for key,value in FEEDS.items()]

    @api.post("/v1/research/plan")
    def preview_research(cfg: ResearchConfig):
        return preview(cfg.model_dump())

    @api.get("/v1/research/library")
    def library(search:str=Query("",max_length=64), offset:int=Query(0,ge=0)):
        with engine.connect() as c:
            q=search.strip().lower().replace("!","!!").replace("%","!%").replace("_","!_")
            rows=query(c,"""SELECT * FROM research_library WHERE
                lower(title || ' ' || fact || ' ' || source) LIKE :term ESCAPE '!'
                ORDER BY published_at DESC,url_hash LIMIT 21 OFFSET :start""",
                term="%"+q+"%",start=offset).mappings().all()
            return dict(items=[dict(x) for x in rows[:20]], more=len(rows)>20)

    @api.get("/v1/agents")
    def agents():
        with engine.connect() as c:
            rows = query(c, """SELECT v.*,a.current_version FROM agent_versions v
                JOIN agents a ON v.agent_id=a.id ORDER BY v.created_at DESC,v.number DESC""")
            return [serialize(row) for row in rows.mappings()]

    @api.post("/v1/trials", status_code=202)
    def trial(cfg: Config | ResearchConfig, idempotency_key: str = Header()):
        config = cfg.model_dump()
        if config.get("strategy") == "fixed":
            config.pop("strategy")  # Preserve the request digest for pre-planner clients.
        return mutate(engine, idempotency_key, ["trial", config],
                      lambda c: enqueue(c, None, config, "normal"))

    @api.post("/v1/agents/{agent}/versions")
    def publish(agent: str, body: Publish, idempotency_key: str = Header(), if_match: int = Header()):
        def operation(c):
            row = required(one(c, "SELECT * FROM runs WHERE id=:id", id=body.trial_id))
            if row.agent_version or row.status != "SUCCEEDED":
                raise HTTPException(409, "需要已通过的试跑记录")
            if agent == "new" and if_match == 0:
                target = uid()
            else:
                target = agent
                locked = query(c, """UPDATE agents SET current_version=current_version
                    WHERE id=:a AND current_version=:n""", a=target, n=if_match)
                if not locked.rowcount:
                    raise HTTPException(409, "版本已变化，请刷新")
            v = add_version(c, target, if_match + 1, json.loads(row.config), row.id)
            return dict(agent_version=v, agent_id=target)
        return mutate(engine, idempotency_key, ["publish", agent, if_match, body.trial_id], operation)

    @api.post("/v1/runs", status_code=202)
    def submit(body: Submission, idempotency_key: str = Header()):
        def operation(c):
            v = required(one(c, "SELECT * FROM agent_versions WHERE id=:v", v=body.agent_version))
            if body.delivery=="test" and not os.getenv("REVIEW_TOKEN"):
                raise HTTPException(403,"未配置审批密钥")
            sid = validate(c, body, json.loads(v.config), body.input.scenario)
            result = enqueue(c, v.id, json.loads(v.config), body.input.scenario)
            query(c, """UPDATE runs SET delivery=:d,model=:m,fallback=:f,session_id=:sid
                  WHERE id=:id""", d=body.delivery, m=body.model, f=int(body.fallback),
                  sid=sid,id=result["run_id"])
            return result
        payload = body.model_dump()
        if body.model=="mock" and not body.fallback and not body.confirm_live:
            for field in ("model","fallback","confirm_live"):
                payload.pop(field)
        return mutate(engine, idempotency_key, ["run", payload], operation)

    @api.get("/v1/runs")
    def runs(drafts: bool = False, status: str = "", search: str = Query("", max_length=64), cursor: str = "",
             limit: int = Query(20, ge=1, le=100)):
        with engine.connect() as c:
            counts = dict(query(c, "SELECT status,count(*) FROM runs GROUP BY status").all())
            where = " WHERE 1=1"
            args = {"n": limit+1}
            if drafts:
                where += " AND id IN (SELECT run_id FROM artifacts)"
            if status:
                where += " AND status=:status"
                args["status"] = status
            if search:
                where += " AND (id LIKE :q OR config LIKE :q)"
                args["q"] = f"%{search}%"
            if cursor:
                prev = required(one(c, "SELECT created_at FROM runs WHERE id=:id", id=cursor))
                where += " AND (created_at<:ts OR (created_at=:ts AND id<:prev))"
                args.update(ts=prev.created_at, prev=cursor)
            rows = query(c, """SELECT id,config,agent_version,scenario,model,delivery,schedule_id,status,created_at,
                updated_at,revision,error FROM runs""" + where +
                " ORDER BY created_at DESC,id DESC LIMIT :n", **args).mappings().all()
            return dict(items=[serialize(r) for r in rows[:limit]], counts=counts,
                        next_cursor=rows[limit-1].id if len(rows)>limit else None)

    @api.get("/v1/runs/{run}")
    def detail(run: str):
        with engine.connect() as c:
            row = required(one(c, "SELECT * FROM runs WHERE id=:id", id=run))
            steps = query(c, "SELECT * FROM steps WHERE run_id=:id ORDER BY ordinal", id=run)
            info = serialize(row)
            info.pop("session_id")
            info["calls"] = [dict(x) for x in query(c, """SELECT attempt,phase,model,status,http_status,
                prompt_tokens,completion_tokens,reserved,elapsed_ms,started_at FROM model_calls
                WHERE run_id=:r ORDER BY attempt""", r=run).mappings()]
            state = json.loads(info.pop("checkpoint"))
            for table, key in [("approvals","approval"),("actions","action"),("ledger","cost")]:
                record = one(c,f"SELECT * FROM {table} WHERE run_id=:r",r=run)
                info[key] = dict(record) if record else None
            if info["config"]["topic"]=="公开调研":
                info["research_plan"]=state.get("planning") or preview(info["config"])
            return dict(info, steps=[dict(x) for x in steps.mappings()],
                        sources=state.get("sources", []), evidence=state.get("evidence", []),
                        draft=state.get("body"), download=f"/v1/runs/{run}/artifact" if state.get("body") else None)

    @api.get("/v1/runs/{run}/artifact")
    def artifact(run: str):
        with engine.connect() as c:
            row = required(one(c, "SELECT * FROM artifacts WHERE run_id=:id", id=run))
            if digest(row.body) != row.sha256:
                raise HTTPException(409, "草稿校验失败")
            return Response(row.body, media_type="text/markdown",
                            headers={"Content-Disposition": f'attachment; filename="brief-{run[:8]}.md"',
                                     "X-Content-SHA256": row.sha256})

    @api.post("/v1/runs/{run}/commands")
    def command(run: str, body: Command, idempotency_key: str = Header(), if_match: int = Header()):
        def operation(c):
            row = required(one(c, "SELECT * FROM runs WHERE id=:id", id=run))
            if row.revision != if_match:
                raise HTTPException(409, "状态已变化，请刷新")
            if body.action == "rerun" and row.status in ("FAILED", "CANCELLED", "SUCCEEDED"):
                if row.model in MODELS:
                    raise HTTPException(409,"请新建任务并再次确认在线费用")
                result = enqueue(c, row.agent_version, json.loads(row.config), row.scenario)
                query(c,"UPDATE runs SET model=:m WHERE id=:id",m=row.model,id=result["run_id"])
            else:
                allowed = {"pause": (["RUNNING", "QUEUED", "RETRY_WAIT"], "PAUSED"),
                           "resume": (["PAUSED"], "QUEUED"),
                           "cancel": (["RUNNING", "QUEUED", "PAUSED", "RETRY_WAIT", "WAIT_APPROVAL"], "CANCELLED")}
                states, target = allowed.get(body.action, ([], ""))
                if row.status not in states:
                    raise HTTPException(409, "当前状态不支持此操作")
                if not query(c, """UPDATE runs SET status=:s,revision=revision+1,updated_at=:ts,dispatch=dispatch+1,dispatched_at=0,error=NULL
                    WHERE id=:id AND revision=:rev""", s=target, ts=now(), id=run, rev=if_match).rowcount:
                    raise HTTPException(409, "并发更新，请刷新")
                result = dict(run_id=run, status=target)
            query(c, "INSERT INTO commands VALUES (:key,:r,:a,:reason,:target,:ts)",
                  key=idempotency_key, r=run, a=body.action, reason=body.reason, target=result["run_id"], ts=now())
            return result
        return mutate(engine, idempotency_key, ["command", run, if_match, body.model_dump()], operation)

    install(api,engine,mutate)
    api.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="console")
    return api


app = create_app()
