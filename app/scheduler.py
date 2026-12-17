"""Cron interpretation uses civil time, with UTC instants as trigger identities."""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from croniter import croniter

from .db import enqueue, now, one, query
from .pipeline import DAY


def times(cron, zone, after, count=5):
    if len(cron.split()) != 5 or not croniter.is_valid(cron):
        raise ValueError("Expected five cron fields")
    tz = ZoneInfo(zone)
    start = datetime.fromtimestamp(after / 1000, tz).replace(tzinfo=None)
    iterator = croniter(cron, start, max_years_between_matches=10)
    result = []
    for _ in range(1500):
        local = iterator.get_next(datetime)
        candidate = local.replace(tzinfo=tz, fold=0)
        stamp = int(candidate.timestamp()) * 1000
        if stamp <= after or datetime.fromtimestamp(stamp/1000, tz).replace(tzinfo=None) != local:
            continue
        result.append(stamp)
        if len(result) == count:
            return result
    raise ValueError("No reachable occurrence")


def locked(c):
    return " FOR UPDATE" if c.dialect.name == "postgresql" else ""


def is_stopped(c, share=False):
    suffix = locked(c)
    if share and c.dialect.name == "postgresql":
        suffix = " FOR SHARE"
    return one(c, "SELECT stopped FROM controls WHERE id=1" + suffix).stopped


def dispatch_due(c, plan, ts):
    due = plan.next_at
    # A bounded batch keeps long outages from blocking other schedules.
    for _ in range(256):
        if due > ts:
            break
        following = times(plan.cron, plan.zone, due, 1)[0]
        query(c, """UPDATE triggers SET status='REPLACED'
            WHERE schedule_id=:id AND status='PENDING'""", id=plan.id)
        status = "EXPIRED" if due < ts-DAY else "SKIPPED" if following <= ts else "PENDING"
        query(c, """INSERT INTO triggers(schedule_id,due_at,status) VALUES(:id,:due,:status)
            ON CONFLICT(schedule_id,due_at) DO NOTHING""", id=plan.id, due=due, status=status)
        due = following
    if plan.next_at != due:
        query(c, "UPDATE schedules SET next_at=:due WHERE id=:id", due=due, id=plan.id)
    pending = one(c, "SELECT * FROM triggers WHERE schedule_id=:id AND status='PENDING'", id=plan.id)
    if not pending or due <= ts:
        return
    run_id = None
    if pending.due_at < ts-DAY:
        status = "EXPIRED"
    elif one(c, """SELECT id FROM runs WHERE schedule_id=:id
                   AND status NOT IN ('SUCCEEDED','FAILED','CANCELLED')""", id=plan.id):
        return
    else:
        v = one(c, "SELECT * FROM agent_versions WHERE id=:v", v=plan.agent_version)
        run_id = enqueue(c, v.id, json.loads(v.config), "normal",
                         plan.workspace_id, plan.created_by)["run_id"]
        query(c, """UPDATE runs SET delivery=:delivery,schedule_id=:plan,due_at=:due,model=:m,fallback=:f,
                    session_id=:sid,credential_id=:cid
                    WHERE id=:run""", delivery=plan.delivery, m=plan.model, f=plan.fallback,
              sid=plan.session_id, cid=plan.credential_id, plan=plan.id, due=pending.due_at, run=run_id)
        status = "STARTED"
    query(c, """UPDATE triggers SET status=:s,run_id=:run
             WHERE schedule_id=:p AND due_at=:due""", s=status, run=run_id, p=plan.id, due=pending.due_at)


def tick(engine, ts=None):
    ts = ts if ts is not None else now()
    with engine.begin() as c:
        if c.dialect.name == "sqlite":
            query(c, "BEGIN IMMEDIATE")
        query(c, """UPDATE runs SET status='CANCELLED',error='审批已过期',revision=revision+1,
            updated_at=:ts WHERE status='WAIT_APPROVAL' AND id IN
            (SELECT run_id FROM approvals WHERE expires<=:ts)""", ts=ts)
        query(c, """UPDATE runs SET status='FAILED',error='超过 48 小时总期限',revision=revision+1,
            updated_at=:ts WHERE created_at<=:before AND status IN
            ('QUEUED','RUNNING','PAUSED','RETRY_WAIT')""", ts=ts, before=ts-2*DAY)
        query(c, """UPDATE cost_entries SET state='released',updated_at=:ts
              WHERE kind='task' AND state='reserved' AND run_id IN
              (SELECT id FROM runs WHERE status IN ('CANCELLED','FAILED'))""", ts=ts)
        # The heartbeat determines availability for new bindings. It does not
        # revoke an existing plan when its worker temporarily loses connectivity.
        query(c, """UPDATE schedules SET enabled=0,revision=revision+1
            WHERE enabled=1 AND session_id IS NOT NULL AND (NOT EXISTS
            (SELECT 1 FROM gateway_workers g WHERE g.session_id=schedules.session_id
             AND g.enabled_until>:ts) OR NOT EXISTS
            (SELECT 1 FROM workspaces w WHERE w.id=schedules.workspace_id AND w.allow_session=1))""",
              ts=ts)
        query(c, """UPDATE schedules SET enabled=0,revision=revision+1
            WHERE enabled=1 AND credential_id IS NOT NULL AND NOT EXISTS
            (SELECT 1 FROM model_credentials m WHERE m.id=schedules.credential_id
             AND m.active=1 AND m.workspace_id=schedules.workspace_id)""")
        query(c, """UPDATE tool_approvals SET state='EXPIRED',revision=revision+1
            WHERE state IN ('PENDING','APPROVED') AND expires_at<=:ts""", ts=ts)
        if is_stopped(c):
            return
        plans = query(c, """SELECT * FROM schedules WHERE enabled=1 AND
            (next_at<=:ts OR id IN (SELECT schedule_id FROM triggers WHERE status='PENDING'))"""
            + locked(c), ts=ts).mappings().all()
        for plan in plans:
            dispatch_due(c, plan, ts)
