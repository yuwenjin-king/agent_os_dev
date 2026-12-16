"""No external I/O. The simulated destination commits independently of our action log."""
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from .db import digest, now, one, query, uid
from .pipeline import DAY
from .scheduler import is_stopped, locked

COST = 2


def budget(c, ts, workspace=None):
    day = datetime.fromtimestamp(ts/1000, ZoneInfo("Asia/Shanghai")).date().isoformat()
    if workspace:
        totals = one(c, """SELECT coalesce(sum(l.cents),0) + coalesce((
                SELECT sum(tc.cents) FROM tool_charges tc
                WHERE tc.day=:day AND tc.workspace_id=:ws),0) AS used,
            coalesce(sum(l.cents*l.settled),0) + coalesce((
                SELECT sum(tc.cents*tc.settled) FROM tool_charges tc
                WHERE tc.day=:day AND tc.workspace_id=:ws),0) AS settled FROM ledger l
            JOIN runs r ON r.id=l.run_id WHERE l.day=:day AND r.workspace_id=:ws""",
            day=day, ws=workspace)
    else:
        totals = one(c, """SELECT coalesce(sum(cents),0) + coalesce((
                SELECT sum(cents) FROM tool_charges WHERE day=:day),0) AS used,
            coalesce(sum(cents*settled),0) + coalesce((
                SELECT sum(cents*settled) FROM tool_charges WHERE day=:day),0) AS settled
            FROM ledger WHERE day=:day""", day=day)
    return dict(day=day, used=totals.used, settled=totals.settled,
                daily=int(os.getenv("DAILY_CENTS", "3000")), per_run=int(os.getenv("RUN_CENTS", "300")))


def reserve(engine, job):
    with engine.begin() as c:
        if c.dialect.name == "sqlite":
            query(c, "BEGIN IMMEDIATE")
        if is_stopped(c):
            return False
        if c.dialect.name == "postgresql":
            day = datetime.fromtimestamp(now()/1000, ZoneInfo("Asia/Shanghai")).date().isoformat()
            query(c, """SELECT pg_advisory_xact_lock(
                hashtext(:k)::bigint)""", k=f"ledger:{job.get('workspace_id','default')}:{day}")
        r = one(c, "SELECT * FROM runs WHERE id=:id" + locked(c), id=job["id"])
        if r.status != "RUNNING" or r.generation != job["generation"]:
            return False
        if one(c, "SELECT 1 FROM ledger WHERE run_id=:id", id=r.id):
            return True
        b = budget(c, now(), r.workspace_id)
        if b["used"] + COST > b["daily"] or COST > b["per_run"]:
            query(c, """UPDATE runs SET status='PAUSED',error='模拟预算不足',updated_at=:ts,
                  revision=revision+1 WHERE id=:id""", ts=now(), id=r.id)
            return False
        query(c, "INSERT INTO ledger VALUES (:id,:day,:amount,0)", id=r.id, day=b["day"], amount=COST)
        return True


def fingerprint(run, body):
    return digest(f"local:test-group:v1:{run}:{digest(body)}")


def prepare(c, job, body, ts):
    query(c, """INSERT INTO approvals(run_id,fingerprint,expires)
                VALUES (:id,:fp,:expiry)""", id=job["id"], fp=fingerprint(job["id"],body),
          expiry=min(ts+DAY,job["created_at"]+2*DAY))


def check_body(c, approval, ts):
    if approval.expires <= ts:
        raise HTTPException(410,"审批已过期")
    artifact = one(c, "SELECT * FROM artifacts WHERE run_id=:r" + locked(c), r=approval.run_id)
    if not artifact or artifact.sha256 != digest(artifact.body) or fingerprint(approval.run_id,artifact.body) != approval.fingerprint:
        raise HTTPException(409,"草稿发生变化，已阻止投递")


def decide(c, run, body, revision, actor=None):
    # The caller (mutate) already serializes the transaction and write lock.
    r = one(c, "SELECT * FROM runs WHERE id=:id" + locked(c), id=run)
    if not r or (actor and r.workspace_id != actor["workspace_id"]):
        raise HTTPException(404, "审批不存在")
    if actor and actor.get("auth") and r.created_by and r.created_by == actor["user_id"]:
        raise HTTPException(403, "不能审批本人提交的任务")
    a = one(c, "SELECT * FROM approvals WHERE run_id=:id", id=run)
    if not a:
        raise HTTPException(404,"审批不存在")
    ts = now()
    check_body(c, a, ts)
    if r.status != "WAIT_APPROVAL" or r.revision != revision or a.decision or a.fingerprint != body.fingerprint:
        raise HTTPException(409,"审批状态或摘要已变化")
    approved = body.decision == "approve"
    if not approved and not body.reason.strip():
        raise HTTPException(422,"拒绝时需填写原因")
    query(c, """UPDATE approvals SET decision=:d,reason=:why,decided_at=:ts WHERE run_id=:id""",
          d=body.decision, why=body.reason, ts=ts, id=run)
    status = "DELIVERING" if approved else "CANCELLED"
    query(c, """UPDATE runs SET status=:s,revision=revision+1,dispatch=dispatch+1,
        dispatched_at=0,updated_at=:ts WHERE id=:id""", s=status, ts=ts, id=run)
    return dict(run_id=run, status=status)


def freeze_unknown(c, run, reason="投递回执未知，已冻结待核对"):
    query(c, """UPDATE actions SET state='UNKNOWN',receipt=NULL,updated_at=:ts
        WHERE run_id=:r AND state='SENDING'""", ts=now(), r=run)
    query(c, """UPDATE runs SET status='RECONCILING',error=:e,
        revision=revision+1,updated_at=:ts WHERE id=:r AND status='DELIVERING'""",
          e=reason, ts=now(), r=run)


def authorized(c, r):
    if not r.created_by:
        return True
    user = one(c, "SELECT * FROM users WHERE id=:id", id=r.created_by)
    if not user:
        # Local/no-auth and seeded system runs have no user row; a deleted
        # authenticated submitter must not retain permission.
        return r.created_by in ("local", "system")
    return bool(user.enabled and user.workspace_id == r.workspace_id
                and user.role in ("admin", "operator"))


def dispatch_checks(c, r, a, ts):
    if not a or a.decision != "approve":
        raise HTTPException(403, "未获授权")
    check_body(c, a, ts)
    if not authorized(c, r):
        raise HTTPException(403, "提交人已撤销权限，阻止投递")
    ledger = one(c, "SELECT * FROM ledger WHERE run_id=:r", r=r.id)
    b = budget(c, ts, r.workspace_id)
    if not ledger or b["used"] > b["daily"] or COST > b["per_run"]:
        raise HTTPException(409, "模拟预算不足")


def send(engine, run, lose_reply=False):
    # Serialize stop/authorization with sending. An existing intent is lookup-only.
    with engine.begin() as c:
        if c.dialect.name == "sqlite":
            query(c, "BEGIN IMMEDIATE")
        if is_stopped(c, share=True):
            act = one(c, "SELECT state FROM actions WHERE run_id=:r", r=run)
            if act and act.state == "SENDING":
                freeze_unknown(c, run, "停发期间投递回执未知，已冻结待核对")
            return
        r = one(c, "SELECT * FROM runs WHERE id=:r" + locked(c), r=run)
        if r.status != "DELIVERING":
            return
        a = one(c, "SELECT * FROM approvals WHERE run_id=:r", r=run)
        prior = one(c, "SELECT * FROM actions WHERE run_id=:r", r=run)
        if not prior:
            try:
                dispatch_checks(c, r, a, now())
            except HTTPException as exc:
                query(c, """UPDATE runs SET status='CANCELLED',error=:e,
                    revision=revision+1,updated_at=:ts WHERE id=:r""",
                      e=exc.detail, r=run, ts=now())
                return
            query(c, "INSERT INTO actions VALUES (:r,:fp,'SENDING',NULL,:ts)",
                  r=run, fp=a.fingerprint, ts=now())
    if not prior:
        with engine.begin() as c:
            if c.dialect.name == "sqlite":
                query(c, "BEGIN IMMEDIATE")
            if is_stopped(c, share=True):
                freeze_unknown(c, run, "停发期间投递回执未知，已冻结待核对")
                return
            r = one(c, "SELECT * FROM runs WHERE id=:r" + locked(c), r=run)
            if r.status != "DELIVERING":
                return
            a = one(c, "SELECT * FROM approvals WHERE run_id=:r", r=run)
            try:
                dispatch_checks(c, r, a, now())
            except HTTPException as exc:
                query(c, """UPDATE actions SET state='CANCELLED',updated_at=:ts
                    WHERE run_id=:r AND state='SENDING'""", ts=now(), r=run)
                query(c, """UPDATE runs SET status='CANCELLED',error=:e,
                    revision=revision+1,updated_at=:ts WHERE id=:r""",
                      e=exc.detail, r=run, ts=now())
                return
            query(c, """INSERT INTO mock_inbox VALUES (:r,:fp,:receipt)
                ON CONFLICT(run_id) DO NOTHING""", r=run, fp=a.fingerprint, receipt=uid())
        if lose_reply:
            return
    reconcile(engine, run)


def reconcile(engine,run):
    with engine.begin() as c:
        r = one(c, "SELECT * FROM runs WHERE id=:r" + locked(c), r=run)
        if r.status not in ("DELIVERING","RECONCILING"):
            return
        act = one(c, "SELECT * FROM actions WHERE run_id=:r",r=run)
        result = one(c, "SELECT * FROM mock_inbox WHERE run_id=:r", r=run)
        if not act:
            return
        if act.state == "SENDING" and not result and r.status == "DELIVERING":
            # Another dispatcher may have persisted the intent and still be
            # delivering to the destination. Do not turn that live attempt
            # into UNKNOWN while it is within the in-flight window.
            if now() - act.updated_at < 5000:
                return
        known = result and act.fingerprint == result.fingerprint
        query(c, "UPDATE actions SET state=:s,receipt=:receipt,updated_at=:ts WHERE run_id=:r",
              s="CONFIRMED" if known else "UNKNOWN", receipt=result.receipt if known else None, ts=now(),r=run)
        query(c, "UPDATE runs SET status=:s,revision=revision+1,updated_at=:ts WHERE id=:r",
              s="SUCCEEDED" if known else "RECONCILING",ts=now(),r=run)
