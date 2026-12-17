"""Users, sessions, workspace isolation and append-only audit records."""
import hashlib
import hmac
import logging
import os
import re
import secrets
from typing import Literal

from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .db import now, one, query, uid

log = logging.getLogger("agentos.auth")
COOKIE = "agentos_session"
ITERATIONS = 120_000
ROLE_CAPS = {
    "admin": {"read", "write", "admin", "monitor", "probe"},
    "operator": {"read", "write", "monitor"},
    "viewer": {"read", "monitor"},
    # The monitor service may only call probe endpoints, read its snapshot and
    # read the artifact/detail of its own probe runs.
    "service": {"monitor", "probe"},
}
SENSITIVE_KEY_WORDS = ("password", "secret", "api_key", "apikey", "token",
                       "digest", "hash", "credential")
HEX_DIGEST = re.compile(r"^[0-9a-fA-F]{24}$|^[0-9a-fA-F]{64}$")


def sensitive_digest(value, purpose):
    """Keyed digest used only for idempotency comparison of secret inputs."""
    key = (os.getenv("SENSITIVE_DIGEST_KEY") or os.getenv("CREDENTIAL_KEY")
           or "agent-os-local-key").encode()
    return hmac.new(key, f"{purpose}:{value}".encode(), hashlib.sha256).hexdigest()


def audit_summary(payload):
    """Build a bounded audit summary without secrets or comparable digests."""
    def clean(value, key=""):
        if key and any(word in key.lower() for word in SENSITIVE_KEY_WORDS):
            return "[redacted]"
        if isinstance(value, dict):
            return {str(k): clean(v, str(k)) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(v) for v in value]
        if isinstance(value, str) and HEX_DIGEST.fullmatch(value):
            return "[digest]"
        return value
    import json
    return json.dumps(clean(payload), ensure_ascii=False, sort_keys=True)[:200]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Login(Input):
    username: str = Field(min_length=2, max_length=32)
    password: str = Field(min_length=1, max_length=200)


class NewUser(Input):
    username: str = Field(min_length=2, max_length=32, pattern=r"^[\w.-]+$")
    password: str = Field(min_length=8, max_length=200)
    workspace_id: str = Field(default="default", min_length=1, max_length=64)
    role: Literal["admin", "operator", "viewer"] = "operator"


class NewWorkspace(Input):
    id: str = Field(min_length=2, max_length=32, pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str = Field(min_length=1, max_length=60)


class PasswordChange(Input):
    old_password: str = Field(min_length=1, max_length=200)
    new_password: str = Field(min_length=8, max_length=200)


class PlatformAdminGrant(Input):
    platform_admin: bool


def required():
    return os.getenv("AUTH_REQUIRED", "0") == "1"


def local_context():
    return {"user_id": "local", "username": "本地工作区", "workspace_id": "default",
            "role": "admin", "auth": False, "service": False, "platform_admin": True}


def caps(ctx):
    return ROLE_CAPS.get(ctx["role"], set())


def has(ctx, cap):
    return cap in caps(ctx)


def need(request: Request, cap="read"):
    ctx = request.state.auth
    if not ctx or not has(ctx, cap):
        raise HTTPException(403, "当前账号无权执行此操作")
    return ctx


def need_platform(request: Request, cap="admin"):
    """Global operations require an explicitly platform-authorized default admin."""
    ctx = need(request, cap)
    if ctx["workspace_id"] != "default" or not ctx.get("platform_admin"):
        raise HTTPException(403, "仅平台管理员可执行全局操作")
    return ctx


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS)
    return f"pbkdf2_sha256${ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password, stored):
    try:
        algo, rounds, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(rounds))
        return hmac.compare_digest(actual.hex(), digest)
    except (ValueError, TypeError):
        return False


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def session_hours():
    try:
        return max(1, min(72, int(os.getenv("SESSION_HOURS", "12"))))
    except ValueError:
        return 12


def create_user(engine, username, password, role="operator", workspace="default", user_id=None,
                platform_admin=False, platform_admin_source=None):
    source = platform_admin_source or ("bootstrap" if platform_admin else "")
    with engine.begin() as c:
        if not one(c, "SELECT id FROM workspaces WHERE id=:w", w=workspace):
            raise HTTPException(404, "工作区不存在")
        if one(c, "SELECT id FROM users WHERE username=:u", u=username):
            raise HTTPException(409, "用户名已存在")
        user_id = user_id or uid()
        query(c, """INSERT INTO users(id,username,password_hash,workspace_id,role,enabled,
                created_at,platform_admin,platform_admin_source)
                VALUES (:id,:u,:h,:w,:r,1,:ts,:pa,:src)""",
              id=user_id, u=username, h=hash_password(password), w=workspace, r=role, ts=now(),
              pa=int(platform_admin), src=source)
        return {"id": user_id, "username": username, "workspace_id": workspace,
                "role": role, "enabled": 1}


def bootstrap(engine):
    with engine.begin() as c:
        query(c, """INSERT INTO workspaces(id,name,created_at) VALUES ('default','默认工作区',:ts)
            ON CONFLICT(id) DO NOTHING""", ts=now())
    if not required():
        return
    if one_raw(engine, "SELECT id FROM users LIMIT 1"):
        return
    username = os.getenv("BOOTSTRAP_ADMIN_USER", "admin").strip()
    password = os.getenv("BOOTSTRAP_ADMIN_PASSWORD", "")
    if not password:
        log.warning("AUTH_REQUIRED=1 但没有用户，请设置 BOOTSTRAP_ADMIN_PASSWORD 后重启初始化管理员")
        return
    if len(password) < 8:
        raise RuntimeError("BOOTSTRAP_ADMIN_PASSWORD 至少 8 位")
    create_user(engine, username, password, "admin", "default", platform_admin=True,
                platform_admin_source="bootstrap")
    log.info("已创建初始管理员账号 %s", username)


def one_raw(engine, sql):
    with engine.connect() as c:
        return one(c, sql)


def login(engine, username, password):
    with engine.begin() as c:
        user = one(c, """SELECT * FROM users WHERE username=:u""", u=username)
        if not user or not user.enabled or not verify_password(password, user.password_hash):
            workspace = user.workspace_id if user else "default"
            audit(c, dict(local_context(), workspace_id=workspace),
                  "auth.login_failed", username[:64], "用户名或密码错误")
            return None
        ts = now()
        query(c, "DELETE FROM sessions WHERE expires_at<=:ts", ts=ts)
        token = secrets.token_urlsafe(32)
        query(c, """INSERT INTO sessions(token_hash,user_id,workspace_id,role,created_at,expires_at)
            VALUES (:h,:u,:w,:r,:ts,:exp)""",
              h=token_hash(token), u=user.id, w=user.workspace_id, r=user.role,
              ts=ts, exp=ts + session_hours() * 3_600_000)
        ctx = {"user_id": user.id, "username": user.username, "workspace_id": user.workspace_id,
               "role": user.role, "auth": True, "service": False,
               "platform_admin": bool(user.platform_admin)}
        audit(c, ctx, "auth.login", user.username)
        return token, ctx


def logout(engine, token):
    if not token:
        return
    with engine.begin() as c:
        row = one(c, """SELECT s.token_hash,u.username,u.workspace_id,u.role,u.id AS user_id
            FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=:h""",
                  h=token_hash(token))
        if row:
            audit(c, {"user_id": row.user_id, "username": row.username, "workspace_id": row.workspace_id,
                      "role": row.role, "auth": True}, "auth.logout", row.username)
        query(c, "DELETE FROM sessions WHERE token_hash=:h", h=token_hash(token))


def authenticate(engine, token):
    if not token:
        return None
    with engine.connect() as c:
        row = one(c, """SELECT u.id AS user_id,u.username,u.workspace_id,u.role,u.enabled,
            u.platform_admin,s.expires_at FROM sessions s JOIN users u ON u.id=s.user_id
            WHERE s.token_hash=:h""", h=token_hash(token))
        if not row or not row.enabled or row.expires_at <= now():
            return None
        return {"user_id": row.user_id, "username": row.username, "workspace_id": row.workspace_id,
                "role": row.role, "auth": True, "service": False,
                "platform_admin": bool(row.platform_admin)}


def resolve(engine, request):
    if not required():
        return local_context()
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else request.cookies.get(COOKIE, "")
    if token:
        ctx = authenticate(engine, token)
        if ctx:
            return ctx
    service_token = os.getenv("MONITOR_TOKEN", "")
    offered = request.headers.get("x-monitor-token", "")
    if service_token and offered and hmac.compare_digest(service_token.encode(), offered.encode()):
        return {"user_id": None, "username": "monitor", "workspace_id": "default",
                "role": "service", "auth": True, "service": True, "platform_admin": False}
    return None


def audit(c, ctx, action, target="", summary="", request_id=None):
    ctx = ctx or local_context()
    query(c, """INSERT INTO audit_log(id,workspace_id,actor,action,target,summary,request_id,created_at)
        VALUES (:id,:w,:a,:act,:t,:s,:rid,:ts)""",
          id=uid(), w=ctx["workspace_id"], a=ctx["username"], act=action, t=str(target)[:200],
          s=str(summary)[:300], rid=request_id, ts=now())


def install(api, engine, mutate):
    @api.get("/v1/auth/me")
    def me(request: Request):
        ctx = request.state.auth
        if not ctx:
            return {"auth_required": True, "authenticated": False}
        return {"auth_required": required(), "authenticated": True, "username": ctx["username"],
                "role": ctx["role"], "workspace_id": ctx["workspace_id"], "user_id": ctx["user_id"],
                "service": ctx.get("service", False)}

    @api.post("/v1/auth/login")
    def auth_login(body: Login, request: Request):
        result = login(engine, body.username, body.password)
        if not result:
            raise HTTPException(401, "用户名或密码错误")
        token, ctx = result
        response = {"username": ctx["username"], "role": ctx["role"], "workspace_id": ctx["workspace_id"]}
        from fastapi.responses import JSONResponse
        resp = JSONResponse(response)
        resp.set_cookie(COOKIE, token, httponly=True, samesite="lax",
                        max_age=session_hours() * 3600, path="/")
        return resp

    @api.post("/v1/auth/logout")
    def auth_logout(request: Request):
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.lower().startswith("bearer ") else request.cookies.get(COOKIE, "")
        logout(engine, token)
        from fastapi.responses import JSONResponse
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(COOKIE, path="/")
        return resp

    @api.post("/v1/auth/password")
    def change_password(body: PasswordChange, request: Request):
        ctx = need(request, "read")
        if not ctx.get("auth"):
            raise HTTPException(409, "当前为本地单用户模式")
        def operation(c):
            user = one(c, "SELECT * FROM users WHERE id=:id", id=ctx["user_id"])
            if not user or not verify_password(body.old_password, user.password_hash):
                raise HTTPException(403, "原密码不正确")
            query(c, "UPDATE users SET password_hash=:h WHERE id=:id",
                  h=hash_password(body.new_password), id=ctx["user_id"])
            query(c, "DELETE FROM sessions WHERE user_id=:u", u=ctx["user_id"])
            return {"ok": True}
        return mutate(engine, uid(), ["password", ctx["user_id"]], operation, ctx, request.state.id)

    @api.get("/v1/users")
    def users(request: Request):
        ctx = need(request, "admin")
        with engine.connect() as c:
            rows = query(c, """SELECT id,username,workspace_id,role,enabled,created_at,platform_admin
                FROM users WHERE workspace_id=:w ORDER BY created_at,username""", w=ctx["workspace_id"])
            return [dict(r) for r in rows.mappings()]

    @api.post("/v1/users", status_code=201)
    def add_user(body: NewUser, request: Request, idempotency_key: str = Header()):
        ctx = need(request, "admin")
        if body.workspace_id != ctx["workspace_id"] and not (
                ctx["workspace_id"] == "default" and ctx.get("platform_admin")):
            raise HTTPException(403, "不能为其他工作区创建账号")
        def operation(c):
            if not one(c, "SELECT id FROM workspaces WHERE id=:w", w=body.workspace_id):
                raise HTTPException(404, "工作区不存在")
            if one(c, "SELECT id FROM users WHERE username=:u", u=body.username):
                raise HTTPException(409, "用户名已存在")
            uidv = uid()
            # New accounts never inherit platform-admin rights implicitly.
            query(c, """INSERT INTO users(id,username,password_hash,workspace_id,role,enabled,
                    created_at,platform_admin) VALUES (:id,:u,:h,:w,:r,1,:ts,0)""",
                  id=uidv, u=body.username, h=hash_password(body.password), w=body.workspace_id,
                  r=body.role, ts=now())
            return {"id": uidv, "username": body.username, "workspace_id": body.workspace_id,
                    "role": body.role, "enabled": 1}
        password_digest = sensitive_digest(body.password, f"user.create:{body.username}")
        return mutate(engine, idempotency_key,
                      ["user.create", body.username, body.workspace_id, body.role, password_digest],
                      operation, ctx, request.state.id)

    @api.post("/v1/users/{user_id}/platform-admin")
    def set_platform_admin(user_id: str, body: PlatformAdminGrant, request: Request,
                           idempotency_key: str = Header()):
        ctx = need_platform(request, "admin")
        def operation(c):
            if c.dialect.name == "postgresql":
                query(c, "SELECT pg_advisory_xact_lock(784421)")
            actor = one(c, "SELECT enabled,platform_admin FROM users WHERE id=:id", id=ctx["user_id"])
            if ctx.get("auth") and not (actor and actor.enabled and actor.platform_admin):
                raise HTTPException(403, "平台管理员权限已失效")
            user = one(c, "SELECT * FROM users WHERE id=:id", id=user_id)
            if not user:
                raise HTTPException(404, "找不到用户")
            if user.workspace_id != "default" or user.role != "admin":
                raise HTTPException(409, "只有默认工作区管理员可被授予平台管理员")
            if body.platform_admin and not user.enabled:
                raise HTTPException(409, "已禁用的账号不能获得平台管理权限")
            if not body.platform_admin and user.platform_admin:
                others = one(c, """SELECT count(*) AS n FROM users WHERE platform_admin=1
                    AND enabled=1 AND role='admin' AND workspace_id='default' AND id!=:id""", id=user.id).n
                if not others:
                    raise HTTPException(409, "至少保留一个平台管理员")
            source = "grant" if body.platform_admin else "revoked"
            query(c, """UPDATE users SET platform_admin=:pa,platform_admin_source=:src
                WHERE id=:id""", pa=int(body.platform_admin), src=source, id=user.id)
            return {"id": user.id, "username": user.username,
                    "platform_admin": body.platform_admin, "source": source}
        return mutate(engine, idempotency_key,
                      ["user.platform_admin", user_id, body.platform_admin],
                      operation, ctx, request.state.id)

    @api.get("/v1/workspaces")
    def workspaces(request: Request):
        ctx = need(request, "admin")
        with engine.connect() as c:
            if ctx["workspace_id"] == "default" and ctx.get("platform_admin"):
                rows = query(c, "SELECT * FROM workspaces ORDER BY created_at,id")
            else:
                rows = query(c, "SELECT * FROM workspaces WHERE id=:w ORDER BY created_at,id",
                             w=ctx["workspace_id"])
            return [{k: v for k, v in row.items() if k != "allow_session"} for row in rows.mappings()]

    @api.post("/v1/workspaces", status_code=201)
    def add_workspace(body: NewWorkspace, request: Request, idempotency_key: str = Header()):
        ctx = need_platform(request, "admin")
        def operation(c):
            if one(c, "SELECT id FROM workspaces WHERE id=:w", w=body.id):
                raise HTTPException(409, "工作区编号已存在")
            query(c, "INSERT INTO workspaces(id,name,created_at) VALUES (:id,:name,:ts)",
                  id=body.id, name=body.name, ts=now())
            return {"id": body.id, "name": body.name}
        return mutate(engine, idempotency_key, ["workspace.create", body.id], operation, ctx,
                      request.state.id)

    @api.get("/v1/audit")
    def audit_list(request: Request, limit: int = 50, offset: int = 0):
        ctx = need(request, "admin")
        with engine.connect() as c:
            rows = query(c, """SELECT id,workspace_id,actor,action,target,summary,request_id,created_at
                FROM audit_log WHERE workspace_id=:w ORDER BY created_at DESC,id DESC
                LIMIT :n OFFSET :o""", w=ctx["workspace_id"], n=min(200, max(1, limit)), o=max(0, offset))
            return {"items": [dict(r) for r in rows.mappings()], "offset": offset}
