"""Long-lived model provider credential management (write-only secrets)."""
import re
from typing import Literal

from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import auth, vault
from .db import now, one, query, uid
from .gateway import MODELS

URL_RE = re.compile(r"^https://[a-z0-9.-]+(?::\d{1,5})?(?:/[A-Za-z0-9._~/-]*)?$")


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class CredentialCreate(Input):
    model: Literal["qwen4-max", "deepseek-v4.1-flash-1017"]
    provider: str = Field(default="aliyun-maas", min_length=1, max_length=40)
    url: str = Field(min_length=8, max_length=300)
    api_key: str = Field(min_length=8, max_length=512)


class CredentialRotate(Input):
    api_key: str = Field(min_length=8, max_length=512)
    url: str | None = Field(default=None, min_length=8, max_length=300)


class Switch(Input):
    active: bool


def check_url(url):
    url = url.strip().rstrip("/")
    if not URL_RE.fullmatch(url) or ".." in url:
        raise HTTPException(422, "模型地址必须为不含凭据和查询参数的 HTTPS 地址")
    return url


def check_key(key):
    if not key.isascii() or not key.isprintable() or len(key) < 8:
        raise HTTPException(422, "模型密钥格式无效")
    return key


def meta(row):
    return {"id": row.id, "workspace_id": row.workspace_id, "model": row.model,
            "provider": row.provider, "url": row.url, "key_hint": row.key_hint,
            "active": row.active, "revision": row.revision, "created_by": row.created_by,
            "created_at": row.created_at, "updated_at": row.updated_at, "rotated_at": row.rotated_at}


def rows(c, workspace, model=None):
    sql = "SELECT * FROM model_credentials WHERE workspace_id=:w"
    args = {"w": workspace}
    if model:
        sql += " AND model=:m"
        args["m"] = model
    return query(c, sql + " ORDER BY created_at DESC", **args).mappings().all()


def install(api, engine, mutate):
    @api.get("/v1/models/credentials")
    def list_credentials(request: Request, model: str = ""):
        ctx = auth.need(request, "admin")
        with engine.connect() as c:
            if model and model not in MODELS:
                raise HTTPException(422, "未知模型")
            return [meta(r) for r in rows(c, ctx["workspace_id"], model or None)]

    @api.post("/v1/models/credentials", status_code=201)
    def create_credential(body: CredentialCreate, request: Request, idempotency_key: str = Header()):
        ctx = auth.need(request, "admin")
        url = check_url(body.url)
        key = check_key(body.api_key)
        try:
            secret = vault.encrypt(key)
        except vault.VaultError as exc:
            raise HTTPException(409, str(exc))
        hint = vault.hint(key)
        def operation(c):
            cid = uid()
            ts = now()
            query(c, """INSERT INTO model_credentials
                (id,workspace_id,model,provider,url,secret,key_hint,active,revision,created_by,
                 created_at,updated_at,rotated_at)
                VALUES(:id,:w,:m,:p,:u,:s,:h,1,1,:by,:ts,:ts,:ts)""",
                  id=cid, w=ctx["workspace_id"], m=body.model, p=body.provider, u=url,
                  s=secret, h=hint, by=ctx["user_id"], ts=ts)
            return meta(one(c, "SELECT * FROM model_credentials WHERE id=:id", id=cid))
        key_digest = auth.sensitive_digest(key, f"credential.create:{body.model}:{url}")
        return mutate(engine, idempotency_key,
                      ["credential.create", body.model, body.provider, url, hint, key_digest],
                      operation, ctx, request.state.id)

    @api.post("/v1/models/credentials/{cid}/rotate")
    def rotate_credential(cid: str, body: CredentialRotate, request: Request,
                          idempotency_key: str = Header(), if_match: int = Header()):
        ctx = auth.need(request, "admin")
        key = check_key(body.api_key)
        try:
            secret = vault.encrypt(key)
        except vault.VaultError as exc:
            raise HTTPException(409, str(exc))
        url = check_url(body.url) if body.url else None
        hint = vault.hint(key)
        def operation(c):
            row = auth_required_row(c, cid, ctx)
            if row.revision != if_match:
                raise HTTPException(409, "凭证版本已变化，请刷新")
            ts = now()
            query(c, """UPDATE model_credentials SET secret=:s,key_hint=:h,url=:u,
                revision=revision+1,updated_at=:ts,rotated_at=:ts WHERE id=:id AND revision=:rev""",
                  s=secret, h=hint, u=url or row.url, ts=ts, id=cid, rev=if_match)
            return meta(one(c, "SELECT * FROM model_credentials WHERE id=:id", id=cid))
        key_digest = auth.sensitive_digest(key, f"credential.rotate:{cid}:{if_match}")
        return mutate(engine, idempotency_key,
                      ["credential.rotate", cid, if_match, hint, url or "", key_digest], operation,
                      ctx, request.state.id)

    @api.post("/v1/models/credentials/{cid}/switch")
    def switch_credential(cid: str, body: Switch, request: Request,
                          idempotency_key: str = Header(), if_match: int = Header()):
        ctx = auth.need(request, "admin")
        def operation(c):
            row = auth_required_row(c, cid, ctx)
            if row.revision != if_match:
                raise HTTPException(409, "凭证版本已变化，请刷新")
            query(c, """UPDATE model_credentials SET active=:a,revision=revision+1,updated_at=:ts
                WHERE id=:id AND revision=:rev""", a=int(body.active), ts=now(), id=cid, rev=if_match)
            return meta(one(c, "SELECT * FROM model_credentials WHERE id=:id", id=cid))
        return mutate(engine, idempotency_key,
                      ["credential.switch", cid, body.active, if_match], operation, ctx,
                      request.state.id)


def auth_required_row(c, cid, ctx):
    row = one(c, "SELECT * FROM model_credentials WHERE id=:id", id=cid)
    if not row or row.workspace_id != ctx["workspace_id"]:
        raise HTTPException(404, "找不到模型凭证")
    return row
