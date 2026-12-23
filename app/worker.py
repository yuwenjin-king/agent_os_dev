import json
import logging
import random
import time

from . import gateway, memory, planner, research, sources
from .gateway import Halt, generate, heartbeat
from .delivery import prepare, reserve, send, settle_task
from .scheduler import is_stopped, tick
from threading import Event

from .db import database, digest, encode, migrate, now, one, query
from .pipeline import STAGES, pipeline

log = logging.getLogger("agentos")


def claim(engine, run=None, dispatch=0):
    with engine.begin() as c:
        if c.dialect.name == "sqlite":
            query(c, "BEGIN IMMEDIATE")
        if is_stopped(c):
            return
        ts = now()
        auth = gateway.session()
        sid = auth["id"] if auth else ""
        suffix = " FOR UPDATE SKIP LOCKED" if engine.dialect.name == "postgresql" else ""
        selector = " AND id=:run AND dispatch=:dispatch" if run else ""
        job = one(c, """SELECT * FROM runs WHERE (status='QUEUED'
            OR (status='RETRY_WAIT' AND retry_at<=:ts)
            OR (status='RUNNING' AND lease_until<=:ts))
            AND (session_id IS NULL OR session_id=:sid OR NOT EXISTS (
                SELECT 1 FROM gateway_workers g WHERE g.session_id=runs.session_id
                AND g.enabled_until>:ts))""" + selector +
            " ORDER BY created_at,id LIMIT 1" + suffix, ts=ts, run=run, dispatch=dispatch, sid=sid)
        if not job:
            return
        result = query(c, """UPDATE runs SET generation=generation+1,status='RUNNING',
            updated_at=:ts,lease_until=:until,revision=revision+1
            WHERE id=:id AND revision=:rev""",
            ts=ts, until=ts+90000, id=job.id, rev=job.revision)
        if result.rowcount == 1:
            return dict(job, generation=job.generation+1)


def save(engine, job, state):
    public=json.loads(job["config"])["topic"]==research.TOPIC
    stages=planner.stages(state["config"]) if public else STAGES
    ts = now()
    status = "FAILED" if state.get("error") else "SUCCEEDED" if state.get("body") else "RUNNING"
    if status == "RUNNING" and job.get("_yield"):
        status = "QUEUED"
    if status == "SUCCEEDED" and job["delivery"] == "test" and state["claims"]:
        status = "WAIT_APPROVAL"
    with engine.begin() as c:
        changed = query(c, """UPDATE runs SET checkpoint=:state,status=:status,error=:error,
            updated_at=:ts,lease_until=:until,revision=revision+1 WHERE id=:id AND
            generation=:g AND status='RUNNING' AND lease_until>:ts""",
            state=encode(state), status=status, error=state.get("error") or None, ts=ts,
            until=ts+90000, id=job["id"], g=job["generation"])
        if not changed.rowcount:
            return False
        query(c, "INSERT INTO steps VALUES (:id,:n,:stage,:summary,:ts)",
              id=job["id"], n=state["cursor"], stage=stages[state["cursor"]-1],
              summary=state["summary"], ts=ts)
        if not public and state["cursor"] == 3:
            settle_task(c, job["id"])
        if status == "WAIT_APPROVAL":
            prepare(c, job, state["body"], ts)
        if status in ("SUCCEEDED","WAIT_APPROVAL"):
            if public:
                research.archive(c,job["id"],state)
            query(c, "INSERT INTO artifacts VALUES (:id,:body,:sha)",
                  id=job["id"], body=state["body"], sha=digest(state["body"]))
        return True


def research_steps(engine, job, state):
    stages = planner.stages(state["config"])
    adaptive = state["config"].get("strategy") == "adaptive"
    workspace = job.get("workspace_id") or "default"
    for index in range(state["cursor"], len(stages)):
        with engine.connect() as c:
            active = one(c,"""SELECT id FROM runs WHERE id=:r AND status='RUNNING'
                AND generation=:g AND lease_until>:ts""", r=job["id"],g=job["generation"],ts=now())
            if not active:
                return
            if is_stopped(c):
                raise Halt("调研已暂停，请在恢复派发后继续")
            catalog = sources.resolve_catalog(c, workspace, include_secret=True)
        stage = stages[index]
        if adaptive and stage not in ("read", "compose", "verify"):
            fields = planner.advance(engine, job, state, stage, catalog=catalog)
        elif stage=="plan":
            fields=research.plan(state["config"])
        elif stage=="discover":
            fields=research.discover(state, catalog=catalog)
        elif stage=="read":
            fields=research.read_articles(state, catalog=catalog)
        elif stage=="compose" and job["model"]!="mock":
            fields=generate(engine,job,state)
        else:
            fields={"rank":research.rank,"compose":research.compose,"verify":research.verify}[stage](state)
        state.update(fields,cursor=index+1)
        if stage=="review" or (stage=="rank" and not adaptive):
            state.pop("raw",None)
        # Keep long network operations in separate Temporal activities.
        job["_yield"] = bool(job.get("_slice") and adaptive and (
            stage in ("discover","read") or (stage == "expand" and state["planning"]["extra"])
            or (job["model"] != "mock" and stage in ("plan","adjust","compose"))))
        if not save(engine,job,state) or state.get("error") or job["_yield"]:
            return


def execute(engine, job):
    state = json.loads(job["checkpoint"]) or dict(
        cursor=0, config=json.loads(job["config"]), end=job["due_at"] or job["created_at"], scenario=job["scenario"])
    try:
        if state["config"]["topic"]==research.TOPIC:
            return research_steps(engine,job,state)
        stream = iter(pipeline.stream(state, stream_mode="updates"))
        while state["cursor"] < len(STAGES):
            if state["cursor"] == 2:
                if job["scenario"] == "transient" and job["retries"] == 0:
                    raise TimeoutError("Simulated transient error")
                if job["model"] != "mock":
                    fields = generate(engine, job, state)
                    state.update(fields, cursor=3)
                    if not save(engine, job, state):
                        return
                    # Re-enter the graph at verification, with validated model output only.
                    stream = iter(pipeline.stream(state, stream_mode="updates"))
                    continue
                if job.get("probe_slot") is None and not reserve(engine, job):
                    return
            update = next(stream)
            stage, fields = next(iter(update.items()))
            if stage != STAGES[state["cursor"]]:
                raise ValueError("Unexpected step")
            state.update(fields, cursor=state["cursor"]+1)
            if not save(engine, job, state) or state.get("error"):
                break
    except Halt as exc:
        ts = now()
        with engine.begin() as c:
            if exc.status == "RETRY_WAIT":
                query(c, """UPDATE runs SET status='RETRY_WAIT',error=:reason,retry_at=:due,
                    revision=revision+1,updated_at=:ts
                    WHERE id=:id AND generation=:g AND status='RUNNING'""", reason=exc.message,
                      due=exc.retry_at or ts + 30000, ts=ts, id=job["id"], g=job["generation"])
            else:
                query(c, """UPDATE runs SET status=:status,error=:reason,revision=revision+1,updated_at=:ts
                    WHERE id=:id AND generation=:g AND status='RUNNING'""", status=exc.status,
                    reason=exc.message, ts=ts, id=job["id"], g=job["generation"])
    except (TimeoutError, ConnectionError):
        attempts = job["retries"] + 1
        delay = int(min(60,2**attempts+random.random())*1000)
        with engine.begin() as c:
            query(c, """UPDATE runs SET status=:s,retries=:attempts,retry_at=:due,
                  error=:err,revision=revision+1,updated_at=:ts WHERE id=:id AND generation=:g
                  AND status='RUNNING'""", s="FAILED" if attempts>=5 else "RETRY_WAIT",
                  attempts=attempts, due=now()+delay, ts=now(), id=job["id"],g=job["generation"],
                  err="重试次数耗尽" if attempts>=5 else "暂时不可用，等待重试")
    except Exception:
        log.exception("Execution failed: %s", job["id"])
        with engine.begin() as c:
            query(c, """UPDATE runs SET status='FAILED',error='执行异常，请检查 Worker 日志',
                revision=revision+1,updated_at=:ts WHERE id=:id AND generation=:g
                AND status='RUNNING'""", ts=now(), id=job["id"], g=job["generation"])


def serve(engine, stop):
    last_purge = 0.0
    while not stop.is_set():
        try:
            if time.monotonic() - last_purge >= 60:
                try:
                    memory.purge(engine)
                except Exception:
                    log.exception("Memory purge failed")
                last_purge = time.monotonic()
            heartbeat(engine)
            tick(engine)
            with engine.connect() as c:
                pending = one(c,"SELECT id FROM runs WHERE status='DELIVERING' LIMIT 1")
            if pending:
                send(engine, pending.id)
            job = claim(engine)
            if job:
                execute(engine, job)
            else:
                stop.wait(0.5)
        except Exception:
            log.exception("Queue unavailable")
            stop.wait(3)


if __name__ == "__main__":
    db = database()
    migrate(db)
    serve(db, Event())
