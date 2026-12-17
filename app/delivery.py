"""No external I/O. The simulated destination commits independently of our action log."""
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from . import research
from .db import digest, now, one, query, uid
from .pipeline import DAY
from .scheduler import is_stopped, locked

COST = 2


def budget(c, ts, workspace=None):
    day = datetime.fromtimestamp(ts/1000, ZoneInfo("Asia/Shanghai")).date().isoformat()
    if workspace:
        totals = one(c, """SELECT coalesce(sum(cents),0) AS used,
            coalesce(sum(CASE WHEN state='settled' THEN cents ELSE 0 END),0) AS settled
            FROM cost_entries WHERE day=:day AND workspace_id=:ws AND state!='released'""",
            day=day, ws=workspace)
    else:
        totals = one(c, """SELECT coalesce(sum(cents),0) AS used,
            coalesce(sum(CASE WHEN state='settled' THEN cents ELSE 0 END),0) AS settled
            FROM cost_entries WHERE day=:day AND state!='released'""", day=day)
    return dict(day=day, used=totals.used, settled=totals.settled,
                daily=int(os.getenv("DAILY_CENTS", "3000")), per_run=int(os.getenv("RUN_CENTS", "300")))


def check_cost(c, workspace, run_id, amount, ts, *, exclude_tool=None):
    """Serialize admission for both kinds of costs, including previous days of a run."""
    if c.dialect.name == "postgresql":
        query(c, "SELECT pg_advisory_xact_lock(hashtext(:k)::bigint)", k=f"cost:{workspace}")
    totals = budget(c, ts, workspace)
    if exclude_tool:
        own = one(c, """SELECT day,cents FROM cost_entries WHERE kind='tool' AND ref=:ref
            AND workspace_id=:ws AND state='reserved'""", ref=exclude_tool, ws=workspace)
        if amount and (not own or own.cents != amount or own.day != totals["day"]):
            raise HTTPException(409, "工具费用预留已失效")
        if own:
            totals["used"] -= own.cents
    if totals["used"] + amount > totals["daily"]:
        raise HTTPException(409, "工作区预算额度不足")
    used = 0
    if run_id:
        used = one(c, """SELECT coalesce(sum(cents),0) AS used FROM cost_entries
            WHERE workspace_id=:ws AND run_id=:run AND state!='released'
            AND NOT (kind='tool' AND ref=:exclude)""",
            ws=workspace, run=run_id, exclude=exclude_tool or "").used
    if used + amount > totals["per_run"]:
        raise HTTPException(409, "任务预算额度不足")
    return totals["day"]


def reserve(engine, job):
    with engine.begin() as c:
        if c.dialect.name == "sqlite":
            query(c, "BEGIN IMMEDIATE")
        if is_stopped(c, share=True):
            return False
        r = one(c, "SELECT * FROM runs WHERE id=:id" + locked(c), id=job["id"])
        if r.status != "RUNNING" or r.generation != job["generation"]:
            return False
        existing = one(c, "SELECT state FROM cost_entries WHERE kind='task' AND ref=:id", id=r.id)
        if existing and existing.state != "released":
            return existing.state in ("reserved", "settled")
        ts = now()
        try:
            day = check_cost(c, r.workspace_id, r.id, COST, ts)
        except HTTPException as exc:
            query(c, """UPDATE runs SET status='PAUSED',error=:error,updated_at=:ts,
                  revision=revision+1 WHERE id=:id""", ts=ts, error=exc.detail, id=r.id)
            return False
        query(c, """INSERT INTO cost_entries
            (id,workspace_id,run_id,kind,ref,day,cents,state,created_at,updated_at)
            VALUES(:id,:ws,:run,'task',:run,:day,:cents,'reserved',:ts,:ts)
            ON CONFLICT(kind,ref) DO UPDATE SET day=:day,cents=:cents,state='reserved',
            updated_at=:ts WHERE cost_entries.state='released'""",
              id=f"task:{r.id}", ws=r.workspace_id, run=r.id, day=day, cents=COST, ts=ts)
        return True


def settle_task(c, run_id, state="settled"):
    query(c, """UPDATE cost_entries SET state=:state,updated_at=:ts
        WHERE kind='task' AND ref=:id AND state!='released'""",
          state=state, ts=now(), id=run_id)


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
    # The inbox is free. Only synthetic mock generation incurs a task fee.
    # Online generation is accounted for separately in model_calls.
    if r.model == "mock" and json.loads(r.config)["topic"] != research.TOPIC:
        task = one(c, "SELECT state FROM cost_entries WHERE kind='task' AND ref=:r", r=r.id)
        if not task or task.state != "settled":
            raise HTTPException(409, "模拟任务费用尚未结算")
    check_cost(c, r.workspace_id, r.id, 0, ts)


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
