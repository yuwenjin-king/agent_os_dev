"""Local synthetic checks. No caller-controlled model, content, destination or schedule."""
import json
import os
from pathlib import Path

from fastapi import HTTPException, Request

from . import auth
from .db import enqueue, now, one, query, uid
from .scheduler import is_stopped

MINUTE = 60_000
SAMPLE = dict(name="系统巡检", topic="人工智能", limit=3)


def metrics(c, ts):
    worker = one(c, """SELECT max(h) AS heartbeat FROM (
        SELECT heartbeat AS h FROM gateway_workers
        UNION ALL SELECT heartbeat FROM gateway_status WHERE id=1) AS heartbeats""")
    queue = one(c, """SELECT count(*) AS total, min(ready) AS oldest,
        count(CASE WHEN probe_slot IS NOT NULL THEN 1 END) AS probes,
        count(CASE WHEN dispatched_at=0 AND ready<=:late THEN 1 END) AS undispatched
        FROM (SELECT dispatched_at,probe_slot,CASE status WHEN 'RETRY_WAIT' THEN retry_at
              WHEN 'RUNNING' THEN lease_until ELSE updated_at END AS ready FROM runs
              WHERE status IN ('QUEUED','DELIVERING') OR (status='RETRY_WAIT' AND retry_at<=:ts)
              OR (status='RUNNING' AND lease_until<=:ts)) AS backlog""", ts=ts, late=ts-2*MINUTE)
    models = one(c, """SELECT count(*) AS total,count(CASE WHEN status!='OK' THEN 1 END) AS errors
        FROM model_calls WHERE started_at>=:cut AND status!='PENDING'""", cut=ts-5*MINUTE)
    uncertain = one(c, "SELECT count(*) AS n FROM runs WHERE status='RECONCILING'")
    return dict(at=ts, stopped=bool(one(c, "SELECT stopped FROM controls WHERE id=1").stopped),
                heartbeat=worker.heartbeat if worker else None, queued=queue.total-queue.probes,
                probes=queue.probes, oldest=queue.oldest, undispatched=queue.undispatched,
                calls=models.total, errors=models.errors, uncertain=uncertain.n)


def start_probe(c, ts):
    if c.dialect.name == "sqlite":
        query(c, "BEGIN IMMEDIATE")
    # Same lock as the dispatcher. Repeated submissions within a slot share one run.
    if is_stopped(c):
        return {"paused": True}
    slot = ts // (5*MINUTE)
    existing = one(c, "SELECT id FROM runs WHERE probe_slot=:s", s=slot)
    if existing:
        return {"run_id": existing.id}
    # Only the fixed probe can be removed. No commands, publishing or delivery are allowed.
    old = """SELECT id FROM runs WHERE probe_slot IS NOT NULL AND created_at<:cut
             AND status IN ('SUCCEEDED','FAILED','CANCELLED')"""
    for table in ("steps", "artifacts"):
        query(c, f"DELETE FROM {table} WHERE run_id IN ({old})", cut=ts-1440*MINUTE)
    query(c, f"DELETE FROM runs WHERE id IN ({old})", cut=ts-1440*MINUTE)
    result = enqueue(c, None, SAMPLE, "normal")
    query(c, "UPDATE runs SET probe_slot=:s WHERE id=:r", s=slot, r=result["run_id"])
    return {"run_id": result["run_id"]}


def history(data, ts):
    """Group 1,440 minute slots into 24 rolling hours, oldest first."""
    end = ts // MINUTE
    start = end-1439
    seen = dict(data.get("history", []))
    # An older monitor snapshot retained only the most recent readback.
    latest = data.get("acceptance")
    if latest:
        seen[latest["at"]//MINUTE] = latest["ok"]
    first = max(start, data.get("history_since", data.get("started_at", ts)) // MINUTE)
    if seen and "history_since" not in data:
        first = max(first, min(seen))
    buckets = []
    for minute in range(start, end+1, 60):
        group = dict(at=minute*MINUTE, passed=0, failed=0, missing=0)
        for slot in range(max(first, minute), minute+60):
            if slot in seen:
                group["passed" if seen[slot] else "failed"] += 1
            elif slot < end:
                # The current minute may still be waiting for its first observation.
                group["missing"] += 1
        buckets.append(group)
    return buckets


def install(api, engine):
    @api.get("/v1/monitor/metrics")
    def current(request: Request):
        auth.need(request, "probe")
        with engine.connect() as c:
            return metrics(c, now())

    @api.post("/v1/monitor/receipts")
    def accept(request: Request):
        auth.need(request, "probe")
        ts = now()
        minute = ts // MINUTE
        with engine.begin() as c:
            query(c, "DELETE FROM monitor_receipts WHERE minute<:cut", cut=minute-1440)
            query(c, """INSERT INTO monitor_receipts VALUES(:minute,:id,:ts)
                  ON CONFLICT(minute) DO NOTHING""", minute=minute, id=uid(), ts=ts)
            return dict(one(c, "SELECT id FROM monitor_receipts WHERE minute=:m", m=minute))

    @api.get("/v1/monitor/receipts/{receipt}")
    def read(receipt: str, request: Request):
        auth.need(request, "probe")
        with engine.connect() as c:
            row = one(c, "SELECT id,created_at FROM monitor_receipts WHERE id=:id", id=receipt)
            if not row:
                raise HTTPException(404, "未找到巡检记录")
            return dict(row)

    @api.post("/v1/monitor/probes")
    def probe(request: Request):
        auth.need(request, "probe")
        with engine.begin() as c:
            return start_probe(c, now())

    @api.get("/v1/monitor")
    def snapshot(request: Request):
        auth.need(request, "monitor")
        # This route also works while the business database is down.
        path = os.getenv("MONITOR_FILE")
        if not path:
            return {"status": "disabled"}
        try:
            data = json.loads(Path(path).read_text())
            ts = now()
            fresh = 0 <= ts-data["checked_at"] <= 45_000
            data["hours"] = history(data, ts)
            data.pop("history", None)
        except (OSError, ValueError, KeyError, TypeError):
            return {"status": "missing"}
        return dict(data, status="live" if fresh else "stale")
