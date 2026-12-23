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
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import auth, backup_api, credentials, memory, sources as data_sources, tools
from .db import (add_version, database, digest, encode, enqueue, migrate, now, one,
                 query, request_key as storage_key, uid)
from .worker import serve
from .gateway import Route, MODELS, validate
from .operations import install
from . import monitor_api
from .research import ResearchConfig, FEEDS, validate_feeds
from .planner import preview

PUBLIC_PATHS = {"/health", "/v1/auth/login", "/v1/auth/me"}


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


def scoped_key(ctx, key):
    return storage_key(ctx["workspace_id"], key)


def mutate(engine, key, payload, operation, ctx=None, request_id=None):
    if not key.strip() or len(key) > 128:
        raise HTTPException(400, "无效请求键")
    ctx = ctx or auth.local_context()
    workspace = ctx["workspace_id"]
    stored = storage_key(workspace, key)
    sha = digest(encode(payload))
    with engine.begin() as c:
        if engine.dialect.name == "sqlite":
            query(c, "BEGIN IMMEDIATE")
        row = one(c, """SELECT * FROM requests WHERE workspace_id=:ws AND raw_key=:raw
            AND conflicted=0""", ws=workspace, raw=key)
        if row:
            if row.digest != sha:
                raise HTTPException(409, "同一请求键对应不同内容")
            return json.loads(row.result)
        if one(c, """SELECT key FROM requests WHERE workspace_id=:ws AND raw_key=:raw
                AND conflicted=1""", ws=workspace, raw=key):
            raise HTTPException(409, "请求键新旧格式冲突，需人工核对后再处理")
        new = query(c, """INSERT INTO requests(key,workspace_id,raw_key,digest,result,conflicted)
            VALUES(:key,:ws,:raw,:sha,'{}',0)
            ON CONFLICT DO NOTHING""", key=stored, ws=workspace, raw=key, sha=sha)
        if not new.rowcount:
            row = one(c, """SELECT * FROM requests WHERE workspace_id=:ws AND raw_key=:raw
                AND conflicted=0""", ws=workspace, raw=key)
            if row:
                if row.digest != sha:
                    raise HTTPException(409, "同一请求键对应不同内容")
                return json.loads(row.result)
            raise HTTPException(409, "请求键新旧格式冲突，需人工核对后再处理")
        result = operation(c)
        action = str(payload[0]) if payload else "write"
        target = str(payload[1]) if len(payload) > 1 and isinstance(payload[1], str) else ""
        auth.audit(c, ctx, action, target, auth.audit_summary(payload), request_id)
        query(c, """UPDATE requests SET result=:r WHERE workspace_id=:ws
            AND raw_key=:raw AND conflicted=0""", r=encode(result), ws=workspace, raw=key)
        return result


def serialize(row):
    return dict(row, config=json.loads(row.config))


def create_app(url=None, embedded=None):
    engine = database(url)

    @asynccontextmanager
    async def lifespan(app):
        migrate(engine)
        auth.bootstrap(engine)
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
    api.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "testserver", "api"])

    @api.middleware("http")
    async def request_id(request: Request, call_next):
        request.state.id = uid()
        path = request.url.path
        try:
            # Infrastructure probes must not depend on a caller's login session.
            request.state.auth = (None if path in ("/health", "/ready") else
                                  await run_in_threadpool(auth.resolve, engine, request))
            if (auth.required() and path.startswith("/v1/")
                    and path not in PUBLIC_PATHS and request.state.auth is None):
                return JSONResponse(dict(code=401, message="请先登录", retryable=False,
                                         request_id=request.state.id), status_code=401)
            response = await call_next(request)
        except (DBAPIError, PoolTimeout) as exc:
            # A disconnect at COMMIT has an uncertain outcome. Never repeat an
            # operation here. Only a keyed submission may be safely replayed.
            if (not isinstance(exc, (OperationalError, InterfaceError, PoolTimeout))
                    and not exc.connection_invalidated and getattr(exc.orig, "pgcode", None) != "25006"):
                raise
            keyed_run = (request.method == "POST" and path == "/v1/runs"
                         and bool(request.headers.get("Idempotency-Key", "").strip()))
            retry = request.method in ("GET", "HEAD") or keyed_run
            message = ("任务受理结果未确认，请使用原请求键和相同内容重试" if keyed_run
                       else "数据库暂时不可用，请稍后核对操作结果")
            response = JSONResponse(dict(code=503, message=message, retryable=retry,
                                         request_id=request.state.id), status_code=503,
                                    headers={"Retry-After": "2"} if retry else {})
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

    @api.get("/ready")
    def ready():
        # A standby can answer SELECTs while rejecting all new tasks. Exercise
        # the write path without modifying rows or committing a transaction.
        try:
            with engine.connect() as c:
                if engine.dialect.name == "postgresql":
                    query(c, "SET LOCAL statement_timeout = '1500ms'")
                if not one(c, "SELECT id FROM controls WHERE id=1"):
                    return JSONResponse({"ready": False}, status_code=503)
                query(c, "UPDATE runs SET status=status WHERE 1=0")
        except SQLAlchemyError:
            return JSONResponse({"ready": False}, status_code=503)
        return {"ready": True}

    @api.get("/v1/research/sources")
    def research_sources(request: Request):
        ctx = auth.need(request, "read")
        with engine.connect() as c:
            catalog = data_sources.resolve_catalog(c, ctx["workspace_id"])
            return [{"key": item["key"], "name": item["name"], "url": item["url"],
                     "kind": item["kind"], "builtin": item["builtin"]}
                    for item in catalog.values()]

    @api.post("/v1/research/plan")
    def preview_research(cfg: ResearchConfig, request: Request):
        ctx = auth.need(request, "read")
        with engine.connect() as c:
            catalog = validate_feeds(c, ctx["workspace_id"], cfg)
        return preview(cfg.model_dump(), catalog=catalog)

    @api.get("/v1/research/library")
    def library(request: Request, search:str=Query("",max_length=64), offset:int=Query(0,ge=0)):
        ctx = auth.need(request, "read")
        with engine.connect() as c:
            q=search.strip().lower().replace("!","!!").replace("%","!%").replace("_","!_")
            rows=query(c,"""SELECT * FROM research_library WHERE workspace_id=:ws AND
                lower(title || ' ' || fact || ' ' || source) LIKE :term ESCAPE '!'
                ORDER BY published_at DESC,url_hash LIMIT 21 OFFSET :start""",
                ws=ctx["workspace_id"],term="%"+q+"%",start=offset).mappings().all()
            return dict(items=[dict(x) for x in rows[:20]], more=len(rows)>20)

    @api.get("/v1/agents")
    def agents(request: Request):
        ctx = auth.need(request, "read")
        with engine.connect() as c:
            rows = query(c, """SELECT v.*,a.current_version FROM agent_versions v
                JOIN agents a ON v.agent_id=a.id WHERE a.workspace_id=:ws
                ORDER BY v.created_at DESC,v.number DESC""", ws=ctx["workspace_id"])
            return [serialize(row) for row in rows.mappings()]

    @api.post("/v1/trials", status_code=202)
    def trial(cfg: Config | ResearchConfig, request: Request, idempotency_key: str = Header()):
        ctx = auth.need(request, "write")
        if isinstance(cfg, ResearchConfig):
            with engine.connect() as c:
                validate_feeds(c, ctx["workspace_id"], cfg)
        config = cfg.model_dump()
        if config.get("strategy") == "fixed":
            config.pop("strategy")  # Preserve the request digest for pre-planner clients.
        return mutate(engine, idempotency_key, ["trial", config],
                      lambda c: enqueue(c, None, config, "normal", ctx["workspace_id"], ctx["user_id"]),
                      ctx, request.state.id)

    @api.post("/v1/agents/{agent}/versions")
    def publish(agent: str, body: Publish, request: Request, idempotency_key: str = Header(),
                if_match: int = Header()):
        ctx = auth.need(request, "write")
        def operation(c):
            row = required(one(c, "SELECT * FROM runs WHERE id=:id AND workspace_id=:ws",
                               id=body.trial_id, ws=ctx["workspace_id"]))
            if row.probe_slot is not None or row.agent_version or row.status != "SUCCEEDED":
                raise HTTPException(409, "需要已通过的试跑记录")
            if agent == "new" and if_match == 0:
                target = uid()
            else:
                target = agent
                locked = query(c, """UPDATE agents SET current_version=current_version
                    WHERE id=:a AND current_version=:n AND workspace_id=:ws""",
                               a=target, n=if_match, ws=ctx["workspace_id"])
                if not locked.rowcount:
                    raise HTTPException(409, "版本已变化，请刷新")
            v = add_version(c, target, if_match + 1, json.loads(row.config), row.id,
                            workspace=ctx["workspace_id"], created_by=ctx["user_id"])
            return dict(agent_version=v, agent_id=target)
        return mutate(engine, idempotency_key, ["publish", agent, if_match, body.trial_id], operation,
                      ctx, request.state.id)

    @api.post("/v1/runs", status_code=202)
    def submit(body: Submission, request: Request, idempotency_key: str = Header()):
        ctx = auth.need(request, "write")
        def operation(c):
            v = required(one(c, """SELECT v.* FROM agent_versions v JOIN agents a ON a.id=v.agent_id
                WHERE v.id=:v AND a.workspace_id=:ws""",
                v=body.agent_version, ws=ctx["workspace_id"]))
            if body.delivery=="test" and not os.getenv("REVIEW_TOKEN"):
                raise HTTPException(403,"未配置审批密钥")
            bound = validate(c, body, json.loads(v.config), body.input.scenario, ctx["workspace_id"])
            result = enqueue(c, v.id, json.loads(v.config), body.input.scenario,
                             ctx["workspace_id"], ctx["user_id"])
            query(c, """UPDATE runs SET delivery=:d,model=:m,fallback=:f,session_id=:sid,
                  credential_id=:cid WHERE id=:id""", d=body.delivery, m=body.model,
                  f=int(body.fallback), sid=bound["session_id"], cid=bound["credential_id"],
                  id=result["run_id"])
            return result
        payload = body.model_dump()
        if body.model=="mock" and not body.fallback and not body.confirm_live:
            for field in ("model","fallback","confirm_live"):
                payload.pop(field)
        return mutate(engine, idempotency_key, ["run", payload], operation, ctx, request.state.id)

    @api.get("/v1/runs")
    def runs(request: Request, drafts: bool = False, status: str = "", search: str = Query("", max_length=64),
             cursor: str = "", limit: int = Query(20, ge=1, le=100)):
        ctx = auth.need(request, "read")
        ws = ctx["workspace_id"]
        with engine.connect() as c:
            counts = dict(query(c, """SELECT status,count(*) FROM runs WHERE probe_slot IS NULL
                AND workspace_id=:ws GROUP BY status""", ws=ws).all())
            where = " WHERE probe_slot IS NULL AND workspace_id=:ws"
            args = {"n": limit+1, "ws": ws}
            if drafts:
                where += " AND id IN (SELECT run_id FROM artifacts)"
            if status:
                where += " AND status=:status"
                args["status"] = status
            if search:
                where += " AND (id LIKE :q OR config LIKE :q)"
                args["q"] = f"%{search}%"
            if cursor:
                prev = required(one(c, "SELECT created_at FROM runs WHERE id=:id AND workspace_id=:ws",
                                    id=cursor, ws=ws))
                where += " AND (created_at<:ts OR (created_at=:ts AND id<:prev))"
                args.update(ts=prev.created_at, prev=cursor)
            rows = query(c, """SELECT id,config,agent_version,scenario,model,delivery,schedule_id,status,created_at,
                updated_at,revision,error FROM runs""" + where +
                " ORDER BY created_at DESC,id DESC LIMIT :n", **args).mappings().all()
            return dict(items=[serialize(r) for r in rows[:limit]], counts=counts,
                        next_cursor=rows[limit-1].id if len(rows)>limit else None)

    @api.get("/v1/runs/{run}")
    def detail(run: str, request: Request):
        ctx = request.state.auth
        if ctx and ctx.get("service"):
            auth.need(request, "probe")
        else:
            ctx = auth.need(request, "read")
        with engine.connect() as c:
            row = required(one(c, "SELECT * FROM runs WHERE id=:id AND workspace_id=:ws",
                               id=run, ws=ctx["workspace_id"]))
            if ctx.get("service") and row.probe_slot is None:
                raise HTTPException(403, "巡检身份只能读取自身巡检任务")
            steps = query(c, "SELECT * FROM steps WHERE run_id=:id ORDER BY ordinal", id=run)
            info = serialize(row)
            info.pop("session_id")
            info.pop("credential_id", None)
            info.pop("created_by", None)
            info["calls"] = [dict(x) for x in query(c, """SELECT attempt,phase,model,status,http_status,
                prompt_tokens,completion_tokens,reserved,elapsed_ms,started_at,probe FROM model_calls
                WHERE run_id=:r ORDER BY attempt""", r=run).mappings()]
            state = json.loads(info.pop("checkpoint"))
            for table, key in [("approvals","approval"),("actions","action")]:
                record = one(c,f"SELECT * FROM {table} WHERE run_id=:r",r=run)
                info[key] = dict(record) if record else None
            costs = query(c, """SELECT kind,ref,day,cents,state,created_at,updated_at
                FROM cost_entries WHERE run_id=:r ORDER BY created_at,id""",
                r=run).mappings().all()
            info["cost"] = dict(costs[0]) if costs else None
            info["costs"] = [dict(item) for item in costs]
            if info["config"]["topic"]=="公开调研":
                catalog = data_sources.resolve_catalog(c, ctx["workspace_id"], include_disabled=True)
                info["research_plan"]=state.get("planning") or preview(info["config"], catalog=catalog)
            return dict(info, steps=[dict(x) for x in steps.mappings()],
                        sources=state.get("sources", []), evidence=state.get("evidence", []),
                        draft=state.get("body"), download=f"/v1/runs/{run}/artifact" if state.get("body") else None)

    @api.get("/v1/runs/{run}/artifact")
    def artifact(run: str, request: Request):
        ctx = request.state.auth
        if ctx and ctx.get("service"):
            auth.need(request, "probe")
        else:
            ctx = auth.need(request, "read")
        with engine.connect() as c:
            owns = one(c, "SELECT id,probe_slot FROM runs WHERE id=:id AND workspace_id=:ws",
                       id=run, ws=ctx["workspace_id"])
            if not owns:
                raise HTTPException(404, "找不到记录")
            if ctx.get("service") and owns.probe_slot is None:
                raise HTTPException(403, "巡检身份只能读取自身巡检任务")
            row = required(one(c, "SELECT * FROM artifacts WHERE run_id=:id", id=run))
            if digest(row.body) != row.sha256:
                raise HTTPException(409, "草稿校验失败")
            return Response(row.body, media_type="text/markdown",
                            headers={"Content-Disposition": f'attachment; filename="brief-{run[:8]}.md"',
                                     "X-Content-SHA256": row.sha256})

    @api.post("/v1/runs/{run}/commands")
    def command(run: str, body: Command, request: Request, idempotency_key: str = Header(),
                if_match: int = Header()):
        ctx = auth.need(request, "write")
        def operation(c):
            row = required(one(c, "SELECT * FROM runs WHERE id=:id AND workspace_id=:ws",
                               id=run, ws=ctx["workspace_id"]))
            if row.probe_slot is not None:
                raise HTTPException(409, "系统巡检任务只读")
            if row.revision != if_match:
                raise HTTPException(409, "状态已变化，请刷新")
            if body.action == "rerun" and row.status in ("FAILED", "CANCELLED", "SUCCEEDED"):
                if row.model in MODELS:
                    raise HTTPException(409,"请新建任务并再次确认在线费用")
                result = enqueue(c, row.agent_version, json.loads(row.config), row.scenario,
                                 ctx["workspace_id"], ctx["user_id"])
                query(c,"UPDATE runs SET model=:m WHERE id=:id",m=row.model,id=result["run_id"])
            else:
                allowed = {"pause": (["RUNNING", "QUEUED", "RETRY_WAIT"], "PAUSED"),
                           "resume": (["PAUSED"], "QUEUED"),
                           "cancel": (["RUNNING", "QUEUED", "PAUSED", "RETRY_WAIT", "WAIT_APPROVAL"], "CANCELLED")}
                states, target = allowed.get(body.action, ([], ""))
                if row.status not in states:
                    raise HTTPException(409, "当前状态不支持此操作")
                if not query(c, """UPDATE runs SET status=:s,revision=revision+1,updated_at=:ts,dispatch=dispatch+1,dispatched_at=0,error=NULL
                    WHERE id=:id AND revision=:rev AND workspace_id=:ws""", s=target, ts=now(), id=run,
                    rev=if_match, ws=ctx["workspace_id"]).rowcount:
                    raise HTTPException(409, "并发更新，请刷新")
                result = dict(run_id=run, status=target)
            query(c, "INSERT INTO commands VALUES (:key,:r,:a,:reason,:target,:ts)",
                  key=scoped_key(ctx, idempotency_key), r=run, a=body.action, reason=body.reason,
                  target=result["run_id"], ts=now())
            return result
        return mutate(engine, idempotency_key, ["command", run, if_match, body.model_dump()], operation,
                      ctx, request.state.id)

    install(api,engine,mutate)
    auth.install(api,engine,mutate)
    credentials.install(api,engine,mutate)
    backup_api.install(api,engine,mutate)
    memory.install(api,engine,mutate)
    tools.install(api,engine,mutate)
    data_sources.install(api,engine,mutate)
    monitor_api.install(api,engine)
    api.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="console")
    return api


app = create_app()
