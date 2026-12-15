import json
import os
import secrets
from typing import Literal
from zoneinfo import ZoneInfoNotFoundError

from fastapi import Header, HTTPException
from pydantic import BaseModel, Field

from .db import now, one, query, uid
from .delivery import budget, decide
from .scheduler import locked, times
from .gateway import Route, overview, validate, MODELS


class Plan(Route):
    agent_version: str
    cron: str = Field(default="0 8 * * *", max_length=100)
    zone: str = Field(default="Asia/Shanghai", max_length=80)
    delivery: Literal["draft", "test"] = "draft"


class Switch(BaseModel):
    enabled: bool


class Decision(BaseModel):
    decision: Literal["approve", "reject"]
    fingerprint: str
    reason: str = Field("",max_length=200)


def preview(body):
    if body.delivery == "test" and not os.getenv("REVIEW_TOKEN"):
        raise HTTPException(403,"未配置独立审批密钥")
    try:
        return times(body.cron, body.zone, now())
    except (ZoneInfoNotFoundError, ValueError, KeyError, OverflowError):
        raise HTTPException(422,"请输入有效的五段式 Cron 和时区")


def plan_times(c, body):
    upcoming = preview(body)
    if body.model in MODELS:
        expires = overview(c)["expires"]
        upcoming = [t for t in upcoming if expires and t < expires]
        if not upcoming:
            raise HTTPException(422,"在线会话内没有触发时间，请调整计划")
    return upcoming


def install(api, engine, mutate):
    @api.get("/v1/operations")
    def operations():
        with engine.connect() as c:
            control = one(c, "SELECT * FROM controls WHERE id=1")
            return dict(control, gateway=overview(c), budget=budget(c,now()), review=bool(os.getenv("REVIEW_TOKEN")),
                        runtime="Temporal" if os.getenv("TEMPORAL_ADDRESS") else "Local",
                        pending=one(c,"SELECT count(*) AS n FROM runs WHERE status='WAIT_APPROVAL'").n)

    @api.post("/v1/controls")
    def control(body: Switch, idempotency_key: str = Header(), if_match: int = Header()):
        def operation(c):
            if not query(c,"""UPDATE controls SET stopped=:stop,revision=revision+1
                       WHERE id=1 AND revision=:v""",stop=int(not body.enabled),v=if_match).rowcount:
                raise HTTPException(409,"控制状态已变化")
            return {"enabled":body.enabled}
        return mutate(engine,idempotency_key,["controls",body.enabled,if_match],operation)

    @api.post("/v1/schedules/preview")
    def predict(body: Plan):
        with engine.connect() as c:
            return {"times":plan_times(c,body)}

    @api.post("/v1/schedules",status_code=201)
    def create(body: Plan, idempotency_key: str = Header()):
        def operation(c):
            version = one(c,"SELECT config FROM agent_versions WHERE id=:v",v=body.agent_version)
            if not version:
                raise HTTPException(404,"版本不存在")
            sid = validate(c,body,json.loads(version.config))
            upcoming = plan_times(c,body)
            plan_id = uid()
            query(c,"""INSERT INTO schedules(id,agent_version,cron,zone,delivery,next_at,created_at,model,fallback,session_id)
                  VALUES (:id,:agent_version,:cron,:zone,:delivery,:due,:ts,:model,:f,:sid)""",
                  **body.model_dump(exclude={"fallback","confirm_live"}),f=int(body.fallback),sid=sid,
                  id=plan_id,due=upcoming[0],ts=now())
            return {"id":plan_id,"times":upcoming}
        return mutate(engine,idempotency_key,["create",body.model_dump()],operation)

    @api.get("/v1/schedules")
    def plans():
        with engine.connect() as c:
            items = query(c,"SELECT * FROM schedules ORDER BY created_at DESC").mappings().all()
            return [dict({k:v for k,v in p.items() if k!="session_id"}, history=[dict(t) for t in query(c,"""SELECT * FROM triggers
                   WHERE schedule_id=:p ORDER BY due_at DESC LIMIT 5""",p=p.id).mappings()]) for p in items]

    @api.post("/v1/schedules/{plan}/switch")
    def toggle(plan:str,body: Switch, idempotency_key: str = Header(), if_match:int=Header()):
        def operation(c):
            p = one(c,"SELECT * FROM schedules WHERE id=:id"+locked(c), id=plan)
            if not p or p.revision!=if_match or bool(p.enabled)==body.enabled:
                raise HTTPException(409,"计划状态已变化")
            if body.enabled and p.model in MODELS:
                session = one(c,"SELECT session_id FROM gateway_status WHERE id=1")
                if not overview(c)["online"] or session.session_id!=p.session_id:
                    raise HTTPException(409,"在线会话已过期，请新建计划")
            next_at = times(p.cron,p.zone,now(),1)[0] if body.enabled else p.next_at
            if body.enabled and p.model in MODELS and next_at >= (overview(c)["expires"] or 0):
                raise HTTPException(422,"在线会话内没有触发时间，请调整计划")
            query(c,"""UPDATE schedules SET enabled=:on,revision=revision+1,next_at=:due
                    WHERE id=:id""",on=int(body.enabled),due=next_at,id=plan)
            if not body.enabled:
                query(c,"""UPDATE triggers SET status='SKIPPED'
                    WHERE schedule_id=:id AND status='PENDING'""",id=plan)
            return {"enabled":body.enabled}
        return mutate(engine,idempotency_key,["switch",plan,body.enabled,if_match],operation)

    @api.post("/v1/approvals/{run}/decisions")
    def review(run:str, body:Decision,idempotency_key:str=Header(), if_match:int=Header(),
               x_review_token:str=Header("")):
        token = os.getenv("REVIEW_TOKEN")
        if not token or not secrets.compare_digest(token.encode(),x_review_token.encode()):
            raise HTTPException(403,"审批密钥无效")
        return mutate(engine,idempotency_key,["review",run,body.model_dump(),if_match],
                      lambda c: decide(c,run,body,if_match))
