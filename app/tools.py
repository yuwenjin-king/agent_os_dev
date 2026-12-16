"""MCP-style tool registry and bounded invocation gateway.

Tools declare version, schema, allowed targets, timeout, cost and idempotency.
L4 actions are rejected at registration. L3 requires the independent review
token. Invocations are recorded with a per-workspace idempotency key and never
retried automatically when the outcome is unknown.
"""
import hashlib
import json
import os
import re
import secrets
import time
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import auth
from .db import digest, encode, now, one, query, uid

MAX_RESPONSE = 65_536
MAX_INPUT = 8_192
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?(:\d{1,5})?$")


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ToolSpec(Input):
    name: str = Field(min_length=2, max_length=40, pattern=r"^[a-z][a-z0-9_-]*$")
    version: str = Field(min_length=1, max_length=20, pattern=r"^[A-Za-z0-9._-]+$")
    description: str = Field(default="", max_length=300)
    level: Literal[1, 2, 3]
    endpoint: str = Field(min_length=8, max_length=500)
    method: Literal["GET", "POST"] = "POST"
    input_schema: dict = Field(default_factory=dict)
    output_schema: dict = Field(default_factory=dict)
    allowed_targets: list[str] = Field(default_factory=list, max_length=10)
    timeout_ms: int = Field(default=5000, ge=100, le=30000)
    cost_cents: int = Field(default=0, ge=0, le=1000)
    idempotent: bool = False

    @field_validator("level", mode="before")
    @classmethod
    def reject_l4(cls, value):
        if value == 4:
            raise ValueError("L4 高影响工具禁止在管理界面或 API 注册")
        return value

    @model_validator(mode="after")
    def valid_endpoint(self):
        parts = urlsplit(self.endpoint)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("工具地址必须为有效的 HTTP(S) 地址")
        if parts.username or parts.password:
            raise ValueError("工具地址不得包含凭据")
        if parts.fragment:
            raise ValueError("工具地址不得包含片段")
        if len(json.dumps(self.input_schema)) > 4000 or len(json.dumps(self.output_schema)) > 4000:
            raise ValueError("工具参数模式过大")
        host = parts.hostname.lower()
        targets = [t.strip().lower() for t in self.allowed_targets] or [host]
        for target in targets:
            if not HOST_RE.fullmatch(target):
                raise ValueError("允许目标必须是主机名，不含协议和路径")
        target_hosts = {t.split(":")[0] for t in targets}
        if host not in target_hosts:
            raise ValueError("工具地址不在允许目标列表中")
        self.allowed_targets = list(dict.fromkeys(targets))
        return self


class Switch(Input):
    enabled: bool


class Invoke(Input):
    input: dict = Field(default_factory=dict)
    run_id: str | None = Field(default=None, max_length=64)


def spec_values(spec):
    return {"description": spec.description, "level": spec.level,
            "endpoint": spec.endpoint.strip(), "method": spec.method,
            "input_schema": encode(spec.input_schema), "output_schema": encode(spec.output_schema),
            "allowed_targets": encode(spec.allowed_targets), "timeout_ms": spec.timeout_ms,
            "cost_cents": spec.cost_cents, "idempotent": int(spec.idempotent)}


def view(row):
    data = dict(row)
    for field in ("input_schema", "output_schema", "allowed_targets"):
        try:
            data[field] = json.loads(data[field])
        except (TypeError, ValueError):
            pass
    data["idempotent"] = bool(data.get("idempotent"))
    data["enabled"] = bool(data.get("enabled"))
    return data


def get_tool(c, workspace, tid):
    row = one(c, "SELECT * FROM tools WHERE id=:id AND workspace_id=:ws", id=tid, ws=workspace)
    if not row:
        raise HTTPException(404, "找不到工具")
    return row


def check_target(url, allowed):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise HTTPException(422, "工具地址无效")
    host = parts.hostname.lower()
    targets = {t.split(":")[0] for t in json.loads(allowed)}
    if host not in targets:
        raise HTTPException(403, "工具目标不在允许列表中")
    return url


def install(api, engine, mutate):
    @api.get("/v1/tools")
    def tool_list(request: Request, include_disabled: bool = False):
        ctx = auth.need(request, "read")
        with engine.connect() as c:
            sql = "SELECT * FROM tools WHERE workspace_id=:ws"
            if not include_disabled:
                sql += " AND enabled=1"
            rows = query(c, sql + " ORDER BY created_at DESC,name", ws=ctx["workspace_id"]).mappings().all()
            return [view(r) for r in rows]

    @api.get("/v1/tools/{tid}")
    def tool_detail(tid: str, request: Request):
        ctx = auth.need(request, "read")
        with engine.connect() as c:
            return view(get_tool(c, ctx["workspace_id"], tid))

    @api.post("/v1/tools", status_code=201)
    def tool_create(spec: ToolSpec, request: Request, idempotency_key: str = Header()):
        ctx = auth.need(request, "admin")
        def operation(c):
            if one(c, """SELECT id FROM tools WHERE workspace_id=:ws AND name=:n AND version=:v""",
                   ws=ctx["workspace_id"], n=spec.name, v=spec.version):
                raise HTTPException(409, "同一工作区已存在同名同版本工具")
            tid = uid()
            ts = now()
            query(c, """INSERT INTO tools
                (id,workspace_id,name,version,description,level,endpoint,method,input_schema,
                 output_schema,allowed_targets,timeout_ms,cost_cents,idempotent,enabled,revision,
                 created_by,created_at,updated_at)
                VALUES(:id,:ws,:name,:version,:description,:level,:endpoint,:method,:input_schema,
                 :output_schema,:allowed_targets,:timeout_ms,:cost_cents,:idempotent,1,1,
                 :by,:ts,:ts)""", id=tid, ws=ctx["workspace_id"], name=spec.name,
                  version=spec.version, by=ctx["user_id"], ts=ts, **spec_values(spec))
            return view(one(c, "SELECT * FROM tools WHERE id=:id", id=tid))
        return mutate(engine, idempotency_key,
                      ["tool.create", spec.name, spec.version, spec.level], operation, ctx, request.state.id)

    @api.put("/v1/tools/{tid}")
    def tool_update(tid: str, spec: ToolSpec, request: Request, idempotency_key: str = Header(),
                    if_match: int = Header()):
        ctx = auth.need(request, "admin")
        def operation(c):
            row = get_tool(c, ctx["workspace_id"], tid)
            if row.revision != if_match:
                raise HTTPException(409, "工具版本已变化，请刷新")
            clash = one(c, """SELECT id FROM tools WHERE workspace_id=:ws AND name=:n
                AND version=:v AND id!=:id""", ws=ctx["workspace_id"], n=spec.name,
                         v=spec.version, id=tid)
            if clash:
                raise HTTPException(409, "同一工作区已存在同名同版本工具")
            query(c, """UPDATE tools SET name=:name,version=:version,description=:description,
                level=:level,endpoint=:endpoint,method=:method,input_schema=:input_schema,
                output_schema=:output_schema,allowed_targets=:allowed_targets,timeout_ms=:timeout_ms,
                cost_cents=:cost_cents,idempotent=:idempotent,revision=revision+1,updated_at=:ts
                WHERE id=:id AND revision=:rev""",
                  name=spec.name, version=spec.version, ts=now(), id=tid, rev=if_match,
                  **spec_values(spec))
            return view(one(c, "SELECT * FROM tools WHERE id=:id", id=tid))
        return mutate(engine, idempotency_key,
                      ["tool.update", tid, spec.name, spec.version, if_match], operation, ctx,
                      request.state.id)

    @api.post("/v1/tools/{tid}/switch")
    def tool_switch(tid: str, body: Switch, request: Request, idempotency_key: str = Header(),
                    if_match: int = Header()):
        ctx = auth.need(request, "admin")
        def operation(c):
            row = get_tool(c, ctx["workspace_id"], tid)
            if row.revision != if_match:
                raise HTTPException(409, "工具版本已变化，请刷新")
            query(c, """UPDATE tools SET enabled=:on,revision=revision+1,updated_at=:ts
                WHERE id=:id AND revision=:rev""", on=int(body.enabled), ts=now(), id=tid, rev=if_match)
            return view(one(c, "SELECT * FROM tools WHERE id=:id", id=tid))
        return mutate(engine, idempotency_key, ["tool.switch", tid, body.enabled, if_match],
                      operation, ctx, request.state.id)

    @api.get("/v1/tools/{tid}/calls")
    def tool_calls(tid: str, request: Request, limit: int = 20):
        ctx = auth.need(request, "read")
        with engine.connect() as c:
            get_tool(c, ctx["workspace_id"], tid)
            rows = query(c, """SELECT id,tool_id,run_id,idempotency_key,status,http_status,
                elapsed_ms,created_by,created_at FROM tool_calls
                WHERE tool_id=:id AND workspace_id=:ws ORDER BY created_at DESC LIMIT :n""",
                         id=tid, ws=ctx["workspace_id"], n=min(100, max(1, limit)))
            return [dict(r) for r in rows.mappings()]

    @api.post("/v1/tools/{tid}/invoke")
    def tool_invoke(tid: str, body: Invoke, request: Request, idempotency_key: str = Header(),
                    x_review_token: str = Header("")):
        ctx = auth.need(request, "write")
        if not idempotency_key.strip() or len(idempotency_key) > 128:
            raise HTTPException(400, "无效请求键")
        payload = encode(body.input)
        if len(payload.encode()) > MAX_INPUT:
            raise HTTPException(422, "工具输入超过大小上限")
        with engine.connect() as c:
            tool = get_tool(c, ctx["workspace_id"], tid)
            if not tool.enabled:
                raise HTTPException(409, "工具已停用")
            if body.run_id and not one(c, "SELECT id FROM runs WHERE id=:r AND workspace_id=:ws",
                                       r=body.run_id, ws=ctx["workspace_id"]):
                raise HTTPException(404, "关联任务不存在")
        if tool.level == 3:
            token = os.getenv("REVIEW_TOKEN")
            if not token:
                raise HTTPException(403, "未配置独立审批密钥")
            if not secrets.compare_digest(token.encode(), x_review_token.encode()):
                raise HTTPException(403, "L3 对外工具需要独立审批密钥")
        request_digest = digest(encode({"tool": tid, "input": body.input, "run": body.run_id}))
        call_id = uid()
        ts = now()
        with engine.begin() as c:
            inserted = query(c, """INSERT INTO tool_calls
                (id,tool_id,workspace_id,run_id,idempotency_key,request_digest,status,request,
                 created_by,created_at)
                VALUES(:id,:tid,:ws,:run,:key,:dg,'PENDING',:req,:by,:ts)
                ON CONFLICT(workspace_id,idempotency_key) DO NOTHING""",
                             id=call_id, tid=tid, ws=ctx["workspace_id"], run=body.run_id,
                             key=idempotency_key, dg=request_digest, req=payload,
                             by=ctx["user_id"], ts=ts)
            if not inserted.rowcount:
                prior = one(c, """SELECT * FROM tool_calls WHERE workspace_id=:ws
                    AND idempotency_key=:key""", ws=ctx["workspace_id"], key=idempotency_key)
                if prior.request_digest != request_digest:
                    raise HTTPException(409, "同一请求键对应不同内容")
                if prior.status == "PENDING":
                    raise HTTPException(409, "相同请求正在执行中")
                return {"call_id": prior.id, "status": prior.status, "http_status": prior.http_status,
                        "response": prior.response, "replayed": True}
        started = time.monotonic()
        status, http_status, response_text = "ERROR", None, ""
        try:
            url = check_target(tool.endpoint, tool.allowed_targets)
            timeout = httpx.Timeout(tool.timeout_ms / 1000)
            if tool.method == "GET":
                flat = {k: str(v) for k, v in body.input.items()
                        if isinstance(v, (str, int, float, bool))}
                if len(flat) != len(body.input):
                    raise HTTPException(422, "GET 工具参数必须为简单值")
                resp = httpx.request("GET", url, params=flat, timeout=timeout,
                                     follow_redirects=False, trust_env=False)
            else:
                resp = httpx.request("POST", url, json=body.input, timeout=timeout,
                                     follow_redirects=False, trust_env=False)
            http_status = resp.status_code
            raw = resp.content
            if len(raw) > MAX_RESPONSE:
                status, response_text = "ERROR", "工具响应超过 64KB 上限"
            else:
                response_text = resp.text
                status = "OK" if 200 <= http_status < 300 else "ERROR"
        except HTTPException as exc:
            status, response_text = "ERROR", str(exc.detail)
        except httpx.TimeoutException:
            status, response_text = "UNKNOWN", "工具调用超时，结果未知，禁止自动重发"
        except httpx.HTTPError:
            status, response_text = "UNKNOWN", "工具连接中断，结果未知，禁止自动重发"
        elapsed = int((time.monotonic() - started) * 1000)
        with engine.begin() as c:
            query(c, """UPDATE tool_calls SET status=:s,response=:resp,http_status=:code,
                elapsed_ms=:ms WHERE id=:id""", s=status, resp=response_text, code=http_status,
                  ms=elapsed, id=call_id)
            auth.audit(c, ctx, "tool.invoke", tid,
                       f"{tool.name}@{tool.version} {status} {http_status or ''} call={call_id}",
                       request.state.id)
        return {"call_id": call_id, "status": status, "http_status": http_status,
                "response": response_text, "replayed": False}
