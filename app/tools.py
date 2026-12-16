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
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import auth, delivery
from .db import digest, encode, now, one, query, uid
from .scheduler import is_stopped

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


class ApprovalRequest(Input):
    input: dict = Field(default_factory=dict)
    run_id: str | None = Field(default=None, max_length=64)
    ttl_hours: int = Field(default=24, ge=1, le=24)


class ApprovalDecision(Input):
    decision: Literal["approve", "reject"]
    fingerprint: str = Field(min_length=1, max_length=128)
    reason: str = Field(default="", max_length=200)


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


def invocation_digest(tool, data, run_id):
    return digest(encode({"tool": tool.id, "version": tool.version,
                          "revision": tool.revision, "input": data, "run": run_id}))


def approval_fingerprint(workspace, tool, request_digest, expires):
    return digest(encode({"workspace": workspace, "tool": tool.id,
                          "version": tool.version, "revision": tool.revision,
                          "request": request_digest, "expires": expires}))


def approval_view(row):
    return {"id": row.id, "workspace_id": row.workspace_id, "tool_id": row.tool_id,
            "tool_version": row.tool_version, "tool_revision": row.tool_revision,
            "run_id": row.run_id, "fingerprint": row.fingerprint, "state": row.state,
            "created_by": row.created_by, "created_at": row.created_at,
            "expires_at": row.expires_at, "decided_by": row.decided_by,
            "decided_at": row.decided_at, "reason": row.reason, "revision": row.revision}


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


ALLOWED_RUN_STATES = {"QUEUED", "RUNNING", "RETRY_WAIT", "WAIT_APPROVAL", "DELIVERING"}


def check_tool_budget(c, workspace, run_id, cost, ts, exclude_call=None):
    """Check workspace daily and per-run budget before tool dispatch."""
    totals = delivery.budget(c, ts, workspace)
    used = totals["used"]
    if exclude_call:
        own = one(c, "SELECT cents FROM tool_charges WHERE call_id=:id",
                  id=exclude_call)
        if own:
            used -= own.cents
    if used + cost > totals["daily"] or cost > totals["per_run"]:
        raise HTTPException(409, "工具调用超出工作区预算额度")
    if run_id:
        run_used = one(c, """SELECT coalesce((SELECT sum(cents) FROM tool_charges
                WHERE run_id=:r AND call_id!=:exclude),0)
                + coalesce((SELECT cents FROM ledger WHERE run_id=:r),0) AS total""",
                       r=run_id, exclude=exclude_call or "").total
        if run_used + cost > totals["per_run"]:
            raise HTTPException(409, "工具调用超出关联任务预算额度")
    return totals["day"]


def check_schema(schema, data):
    """Validate the supported JSON Schema subset before reserving a call."""
    if not schema:
        return

    def fail(message):
        raise HTTPException(422, "工具输入不符合输入 Schema：" + message)

    def type_ok(value, name):
        if name == "object":
            return isinstance(value, dict)
        if name == "array":
            return isinstance(value, list)
        if name == "string":
            return isinstance(value, str)
        if name == "integer":
            return isinstance(value, int) and not isinstance(value, bool)
        if name == "number":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        if name == "boolean":
            return isinstance(value, bool)
        if name == "null":
            return value is None
        return True

    def validate(value, rule, path="$"):
        if not isinstance(rule, dict):
            return
        expected = rule.get("type")
        if expected is not None:
            names = expected if isinstance(expected, list) else [expected]
            if not any(type_ok(value, name) for name in names):
                fail(f"{path} 类型不符合")
        if "const" in rule and value != rule["const"]:
            fail(f"{path} 必须等于指定值")
        if "enum" in rule and value not in rule["enum"]:
            fail(f"{path} 不在允许值列表中")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in rule and value < rule["minimum"]:
                fail(f"{path} 小于最小值")
            if "maximum" in rule and value > rule["maximum"]:
                fail(f"{path} 大于最大值")
            if "exclusiveMinimum" in rule and value <= rule["exclusiveMinimum"]:
                fail(f"{path} 必须大于最小值")
            if "exclusiveMaximum" in rule and value >= rule["exclusiveMaximum"]:
                fail(f"{path} 必须小于最大值")
        if isinstance(value, str):
            if "minLength" in rule and len(value) < rule["minLength"]:
                fail(f"{path} 长度过短")
            if "maxLength" in rule and len(value) > rule["maxLength"]:
                fail(f"{path} 长度过长")
            if "pattern" in rule:
                try:
                    if not re.search(rule["pattern"], value):
                        fail(f"{path} 格式不符合")
                except re.error:
                    fail("输入 Schema 表达式无效")
        if isinstance(value, list):
            if "minItems" in rule and len(value) < rule["minItems"]:
                fail(f"{path} 元素过少")
            if "maxItems" in rule and len(value) > rule["maxItems"]:
                fail(f"{path} 元素过多")
            if rule.get("uniqueItems"):
                seen = set()
                for item in value:
                    marker = encode(item)
                    if marker in seen:
                        fail(f"{path} 元素必须唯一")
                    seen.add(marker)
            if "items" in rule:
                for index, item in enumerate(value):
                    validate(item, rule["items"], f"{path}[{index}]")
        if isinstance(value, dict):
            required = rule.get("required") or []
            for key in required:
                if key not in value:
                    fail(f"{path}.{key} 为必填项")
            if "minProperties" in rule and len(value) < rule["minProperties"]:
                fail(f"{path} 字段过少")
            if "maxProperties" in rule and len(value) > rule["maxProperties"]:
                fail(f"{path} 字段过多")
            properties = rule.get("properties") or {}
            for key, item in value.items():
                if key in properties:
                    validate(item, properties[key], f"{path}.{key}")
                elif rule.get("additionalProperties") is False:
                    fail(f"{path}.{key} 不在允许字段中")
                elif isinstance(rule.get("additionalProperties"), dict):
                    validate(item, rule["additionalProperties"], f"{path}.{key}")

    validate(data, schema)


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
                      ["tool.create", spec.model_dump()], operation, ctx, request.state.id)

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
            query(c, """UPDATE tool_approvals SET state='REVOKED',revision=revision+1
                WHERE tool_id=:id AND state IN ('PENDING','APPROVED')""", id=tid)
            return view(one(c, "SELECT * FROM tools WHERE id=:id", id=tid))
        return mutate(engine, idempotency_key,
                      ["tool.update", tid, if_match, spec.model_dump()], operation, ctx,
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
            query(c, """UPDATE tool_approvals SET state='REVOKED',revision=revision+1
                WHERE tool_id=:id AND state IN ('PENDING','APPROVED')""", id=tid)
            return view(one(c, "SELECT * FROM tools WHERE id=:id", id=tid))
        return mutate(engine, idempotency_key, ["tool.switch", tid, body.enabled, if_match],
                      operation, ctx, request.state.id)

    @api.get("/v1/tools/{tid}/approvals")
    def tool_approval_list(tid: str, request: Request):
        ctx = auth.need(request, "read")
        with engine.connect() as c:
            get_tool(c, ctx["workspace_id"], tid)
            rows = query(c, """SELECT * FROM tool_approvals
                WHERE tool_id=:id AND workspace_id=:ws
                ORDER BY created_at DESC,id DESC LIMIT 100""",
                         id=tid, ws=ctx["workspace_id"]).mappings().all()
            return [approval_view(r) for r in rows]

    @api.post("/v1/tools/{tid}/approvals", status_code=201)
    def tool_approval_request(tid: str, body: ApprovalRequest, request: Request,
                              idempotency_key: str = Header()):
        ctx = auth.need(request, "write")
        payload = encode(body.input)
        if len(payload.encode()) > MAX_INPUT:
            raise HTTPException(422, "工具输入超过大小上限")
        with engine.connect() as c:
            tool = get_tool(c, ctx["workspace_id"], tid)
            if tool.level != 3:
                raise HTTPException(422, "仅 L3 对外工具需要独立审批")
            if not tool.enabled:
                raise HTTPException(409, "工具已停用")
            if body.run_id and not one(c, """SELECT id FROM runs
                    WHERE id=:r AND workspace_id=:ws""", r=body.run_id, ws=ctx["workspace_id"]):
                raise HTTPException(404, "关联任务不存在")
        input_digest = digest(encode(body.input))[:24]
        def operation(c):
            fresh = get_tool(c, ctx["workspace_id"], tid)
            if not fresh.enabled:
                raise HTTPException(409, "工具已停用")
            if fresh.revision != tool.revision:
                raise HTTPException(409, "工具版本已变化，请刷新")
            check_schema(json.loads(fresh.input_schema or "{}"), body.input)
            ts = now()
            expires = ts + body.ttl_hours * 3_600_000
            if body.run_id:
                run = one(c, """SELECT created_at FROM runs
                    WHERE id=:r AND workspace_id=:ws""", r=body.run_id, ws=ctx["workspace_id"])
                if not run:
                    raise HTTPException(404, "关联任务不存在")
                expires = min(expires, run.created_at + 2 * 86_400_000)
                if expires <= ts:
                    raise HTTPException(409, "关联任务已超过期限")
            dg = invocation_digest(fresh, body.input, body.run_id)
            aid = uid()
            fp = approval_fingerprint(ctx["workspace_id"], fresh, dg, expires)
            query(c, """INSERT INTO tool_approvals
                (id,workspace_id,tool_id,tool_version,tool_revision,run_id,request_digest,
                 fingerprint,state,created_by,created_at,expires_at,reason,revision)
                VALUES(:id,:ws,:tid,:ver,:rev,:run,:dg,:fp,'PENDING',:by,:ts,:exp,'',1)""",
                  id=aid, ws=ctx["workspace_id"], tid=tid, ver=fresh.version,
                  rev=fresh.revision, run=body.run_id, dg=dg, fp=fp,
                  by=ctx["user_id"], ts=ts, exp=expires)
            return approval_view(one(c, "SELECT * FROM tool_approvals WHERE id=:id", id=aid))
        return mutate(engine, idempotency_key,
                      ["tool.approval.request", tid, tool.revision, body.run_id,
                       body.ttl_hours, input_digest], operation, ctx, request.state.id)

    @api.get("/v1/tool-approvals/{aid}")
    def tool_approval_detail(aid: str, request: Request):
        ctx = auth.need(request, "read")
        with engine.connect() as c:
            row = one(c, """SELECT * FROM tool_approvals WHERE id=:id AND workspace_id=:ws""",
                      id=aid, ws=ctx["workspace_id"])
            if not row:
                raise HTTPException(404, "找不到工具审批")
            return approval_view(row)

    @api.post("/v1/tool-approvals/{aid}/decisions")
    def tool_approval_decision(aid: str, body: ApprovalDecision, request: Request,
                               idempotency_key: str = Header(), if_match: int = Header(),
                               x_review_token: str = Header("")):
        ctx = auth.need(request, "write")
        token = os.getenv("REVIEW_TOKEN")
        if not token or not secrets.compare_digest(token.encode(), x_review_token.encode()):
            raise HTTPException(403, "审批密钥无效")
        def operation(c):
            row = one(c, """SELECT * FROM tool_approvals WHERE id=:id AND workspace_id=:ws""",
                      id=aid, ws=ctx["workspace_id"])
            if not row:
                raise HTTPException(404, "找不到工具审批")
            if row.revision != if_match:
                raise HTTPException(409, "审批版本已变化，请刷新")
            if row.state != "PENDING":
                raise HTTPException(409, "审批已处理或已失效")
            if row.expires_at <= now():
                raise HTTPException(410, "审批已过期")
            if ctx.get("auth") and row.created_by and row.created_by == ctx["user_id"]:
                raise HTTPException(403, "不能审批本人发起的工具操作")
            if row.fingerprint != body.fingerprint:
                raise HTTPException(409, "审批摘要已变化")
            approved = body.decision == "approve"
            if not approved and not body.reason.strip():
                raise HTTPException(422, "拒绝时需填写原因")
            state = "APPROVED" if approved else "REJECTED"
            changed = query(c, """UPDATE tool_approvals SET state=:state,decided_by=:by,
                decided_at=:ts,reason=:reason,revision=revision+1
                WHERE id=:id AND revision=:rev AND state='PENDING'""",
                            state=state, by=ctx["user_id"], ts=now(), reason=body.reason.strip(),
                            id=aid, rev=if_match)
            if not changed.rowcount:
                raise HTTPException(409, "审批状态已变化，请刷新")
            return approval_view(one(c, "SELECT * FROM tool_approvals WHERE id=:id", id=aid))
        return mutate(engine, idempotency_key,
                      ["tool.approval.decide", aid, body.decision, body.fingerprint,
                       body.reason, if_match], operation, ctx, request.state.id)

    @api.get("/v1/tools/{tid}/calls")
    def tool_calls(tid: str, request: Request, limit: int = 20):
        ctx = auth.need(request, "read")
        with engine.connect() as c:
            get_tool(c, ctx["workspace_id"], tid)
            rows = query(c, """SELECT id,tool_id,run_id,idempotency_key,status,http_status,
                elapsed_ms,created_by,created_at,approval_id FROM tool_calls
                WHERE tool_id=:id AND workspace_id=:ws ORDER BY created_at DESC LIMIT :n""",
                         id=tid, ws=ctx["workspace_id"], n=min(100, max(1, limit)))
            return [dict(r) for r in rows.mappings()]

    @api.post("/v1/tools/{tid}/invoke")
    def tool_invoke(tid: str, body: Invoke, request: Request, idempotency_key: str = Header(),
                    x_approval_id: str = Header("")):
        ctx = auth.need(request, "write")
        if not idempotency_key.strip() or len(idempotency_key) > 128:
            raise HTTPException(400, "无效请求键")
        payload = encode(body.input)
        if len(payload.encode()) > MAX_INPUT:
            raise HTTPException(422, "工具输入超过大小上限")
        call_id = uid()
        ts = now()
        replay = None
        approval_id = None
        with engine.begin() as c:
            if c.dialect.name == "sqlite":
                query(c, "BEGIN IMMEDIATE")
            if is_stopped(c, share=True):
                raise HTTPException(409, "系统已停发，暂停工具调用")
            tool = get_tool(c, ctx["workspace_id"], tid)
            if not tool.enabled:
                raise HTTPException(409, "工具已停用")
            if body.run_id:
                run = one(c, "SELECT * FROM runs WHERE id=:r AND workspace_id=:ws",
                          r=body.run_id, ws=ctx["workspace_id"])
                if not run:
                    raise HTTPException(404, "关联任务不存在")
                if run.status not in ALLOWED_RUN_STATES:
                    raise HTTPException(409, "关联任务状态不允许工具调用")
            request_digest = invocation_digest(tool, body.input, body.run_id)
            prior = one(c, """SELECT * FROM tool_calls WHERE workspace_id=:ws
                AND idempotency_key=:key""", ws=ctx["workspace_id"], key=idempotency_key)
            if prior:
                if prior.request_digest != request_digest:
                    raise HTTPException(409, "同一请求键对应不同内容")
                if prior.status in ("PENDING", "SENDING"):
                    raise HTTPException(409, "相同请求正在执行中")
                replay = {"call_id": prior.id, "status": prior.status,
                          "http_status": prior.http_status, "response": prior.response,
                          "replayed": True}
            else:
                check_schema(json.loads(tool.input_schema or "{}"), body.input)
                if tool.level == 3:
                    if not x_approval_id.strip():
                        raise HTTPException(403, "L3 对外工具需要独立审批")
                    approval = one(c, """SELECT * FROM tool_approvals
                        WHERE id=:id AND workspace_id=:ws""",
                                   id=x_approval_id, ws=ctx["workspace_id"])
                    if not approval or approval.tool_id != tool.id:
                        raise HTTPException(403, "工具审批不存在或不属于当前工作区")
                    if approval.state != "APPROVED":
                        raise HTTPException(403, "工具审批未通过或已失效")
                    if approval.expires_at <= ts:
                        raise HTTPException(410, "工具审批已过期")
                    if (approval.tool_version != tool.version
                            or approval.tool_revision != tool.revision
                            or approval.request_digest != request_digest):
                        raise HTTPException(409, "工具版本、参数或内容已变化，原审批失效")
                    approval_id = approval.id
                day_value = check_tool_budget(c, ctx["workspace_id"], body.run_id,
                                              tool.cost_cents, ts)
                try:
                    with c.begin_nested():
                        inserted = query(c, """INSERT INTO tool_calls
                            (id,tool_id,workspace_id,run_id,idempotency_key,request_digest,status,
                             request,created_by,created_at,approval_id)
                            VALUES(:id,:tid,:ws,:run,:key,:dg,'PENDING',:req,:by,:ts,:approval)
                            ON CONFLICT(workspace_id,idempotency_key) DO NOTHING""",
                                         id=call_id, tid=tid, ws=ctx["workspace_id"],
                                         run=body.run_id, key=idempotency_key, dg=request_digest,
                                         req=payload, by=ctx["user_id"], ts=ts, approval=approval_id)
                except IntegrityError:
                    raise HTTPException(409, "工具审批已被使用")
                if not inserted.rowcount:
                    prior = one(c, """SELECT * FROM tool_calls WHERE workspace_id=:ws
                        AND idempotency_key=:key""", ws=ctx["workspace_id"], key=idempotency_key)
                    if prior.request_digest != request_digest:
                        raise HTTPException(409, "同一请求键对应不同内容")
                    if prior.status in ("PENDING", "SENDING"):
                        raise HTTPException(409, "相同请求正在执行中")
                    replay = {"call_id": prior.id, "status": prior.status,
                              "http_status": prior.http_status, "response": prior.response,
                              "replayed": True}
                elif tool.cost_cents > 0:
                    query(c, """INSERT INTO tool_charges
                        (call_id,workspace_id,run_id,day,cents,settled,created_at)
                        VALUES(:id,:ws,:run,:day,:cents,0,:ts)""",
                          id=call_id, ws=ctx["workspace_id"], run=body.run_id,
                          day=day_value, cents=tool.cost_cents, ts=ts)
        if replay is not None:
            return replay
        # Final pre-dispatch checks are serialized with stop, approval and budget
        # updates. Any failure releases the reservation without an outbound call.
        blocked = None
        hard = False
        url = None
        with engine.begin() as c:
            if c.dialect.name == "sqlite":
                query(c, "BEGIN IMMEDIATE")
            if is_stopped(c, share=True):
                blocked, hard = "系统已停发，工具调用未发送", True
            fresh_tool = one(c, "SELECT * FROM tools WHERE id=:id AND workspace_id=:ws",
                             id=tid, ws=ctx["workspace_id"])
            if blocked is None:
                if not fresh_tool or not fresh_tool.enabled:
                    blocked, hard = "工具已停用或不存在，工具调用未发送", True
                elif fresh_tool.revision != tool.revision:
                    blocked, hard = "工具版本已变化，工具调用未发送", True
            if blocked is None and ctx.get("auth") and ctx.get("user_id"):
                actor = one(c, "SELECT * FROM users WHERE id=:id", id=ctx["user_id"])
                if (not actor or not actor.enabled
                        or actor.workspace_id != ctx["workspace_id"]
                        or actor.role not in ("admin", "operator")):
                    blocked, hard = "当前账号权限已撤销，工具调用未发送", True
            if blocked is None:
                try:
                    check_schema(json.loads(fresh_tool.input_schema or "{}"), body.input)
                    url = check_target(fresh_tool.endpoint, fresh_tool.allowed_targets)
                except HTTPException as exc:
                    blocked = str(exc.detail)
            if blocked is None and body.run_id:
                run = one(c, "SELECT * FROM runs WHERE id=:r AND workspace_id=:ws",
                          r=body.run_id, ws=ctx["workspace_id"])
                if not run:
                    blocked, hard = "关联任务不存在", True
                elif run.status not in ALLOWED_RUN_STATES:
                    blocked, hard = "关联任务状态不允许工具调用", True
            if blocked is None and approval_id:
                fresh_a = one(c, """SELECT * FROM tool_approvals
                    WHERE id=:id AND workspace_id=:ws""",
                              id=approval_id, ws=ctx["workspace_id"])
                if not fresh_a or fresh_a.state != "APPROVED":
                    blocked, hard = "工具审批未通过或已失效", True
                elif fresh_a.expires_at <= now():
                    blocked, hard = "工具审批已过期", True
                elif (fresh_a.tool_version != fresh_tool.version
                      or fresh_a.tool_revision != fresh_tool.revision
                      or fresh_a.request_digest != invocation_digest(fresh_tool, body.input, body.run_id)):
                    blocked, hard = "工具版本、参数或内容已变化，原审批失效", True
            if blocked is None:
                try:
                    check_tool_budget(c, ctx["workspace_id"], body.run_id,
                                      tool.cost_cents, now(), exclude_call=call_id)
                except HTTPException as exc:
                    blocked, hard = str(exc.detail), True
            if blocked is None and approval_id:
                consumed = query(c, """UPDATE tool_approvals SET state='CONSUMED',
                    revision=revision+1 WHERE id=:id AND state='APPROVED'
                    AND expires_at>:ts""", id=approval_id, ts=now())
                if not consumed.rowcount:
                    blocked, hard = "工具审批已被使用或已失效", True
            if blocked is not None:
                query(c, """UPDATE tool_calls SET status='ERROR',response=:r
                    WHERE id=:id AND status='PENDING'""", r=blocked, id=call_id)
                query(c, "DELETE FROM tool_charges WHERE call_id=:id", id=call_id)
                if approval_id:
                    query(c, "UPDATE tool_calls SET approval_id=NULL WHERE id=:id", id=call_id)
            else:
                query(c, "UPDATE tool_calls SET status='SENDING' WHERE id=:id AND status='PENDING'",
                      id=call_id)
        if blocked is not None:
            if hard:
                raise HTTPException(409, blocked)
            with engine.begin() as c:
                auth.audit(c, ctx, "tool.invoke", tid,
                           f"{tool.name}@{tool.version} ERROR call={call_id}",
                           request.state.id)
            return {"call_id": call_id, "status": "ERROR", "http_status": None,
                    "response": blocked, "replayed": False}
        started = time.monotonic()
        status, http_status, response_text = "ERROR", None, ""
        try:
            timeout = httpx.Timeout(fresh_tool.timeout_ms / 1000)
            if fresh_tool.method == "GET":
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
        except Exception as exc:
            log = __import__("logging").getLogger("agentos.tools")
            log.warning("工具调用异常，结果按未知处理：%s", type(exc).__name__)
            status, response_text = "UNKNOWN", "工具调用异常，结果未知，禁止自动重发"
        elapsed = int((time.monotonic() - started) * 1000)
        with engine.begin() as c:
            query(c, """UPDATE tool_calls SET status=:s,response=:resp,http_status=:code,
                elapsed_ms=:ms WHERE id=:id""", s=status, resp=response_text, code=http_status,
                  ms=elapsed, id=call_id)
            if status in ("OK", "ERROR"):
                query(c, """UPDATE tool_charges SET settled=1
                    WHERE call_id=:id AND settled=0""", id=call_id)
            auth.audit(c, ctx, "tool.invoke", tid,
                       f"{tool.name}@{tool.version} {status} {http_status or ''} call={call_id}",
                       request.state.id)
        return {"call_id": call_id, "status": status, "http_status": http_status,
                "response": response_text, "replayed": False}
