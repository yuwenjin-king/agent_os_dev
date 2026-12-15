"""Temporal owns timers and Activity recovery. SQL is the durable dispatch queue."""
import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.worker import Worker

from .db import database, migrate, now, one, query
from .delivery import send
from .gateway import heartbeat
from .scheduler import tick
from .worker import claim, execute

from .workflow import Briefing

QUEUE = "agent-os-v2"
log = logging.getLogger("dispatcher")


class Activities:
    def __init__(self, engine):
        self.engine = engine

    @activity.defn
    def advance(self, args: list) -> int:
        run, epoch = args
        with self.engine.connect() as c:
            row = one(c, "SELECT * FROM runs WHERE id=:r AND dispatch=:e",r=run,e=epoch)
            if not row:
                return 0
            if one(c, "SELECT stopped FROM controls WHERE id=1").stopped:
                return 30
        if row.status == "DELIVERING":
            send(self.engine,run)
        else:
            job = claim(self.engine,run,epoch)
            if job:
                execute(self.engine,dict(job, _slice=True))
        with self.engine.connect() as c:
            row = one(c, "SELECT * FROM runs WHERE id=:r AND dispatch=:e",r=run,e=epoch)
            if not row:
                return 0
            if row.status == "RETRY_WAIT":
                return max(1,(row.retry_at-now()+999)//1000)
            if row.status == "QUEUED":
                return 1
            if row.status in ("RUNNING","DELIVERING"):
                return 5
            return 0


def candidates(engine):
    heartbeat(engine)
    tick(engine)
    with engine.connect() as c:
        if one(c, "SELECT stopped FROM controls WHERE id=1").stopped:
            return []
        return query(c, """SELECT id,dispatch,dispatched_at FROM runs
            WHERE status IN ('QUEUED','RETRY_WAIT','RUNNING','DELIVERING')
            AND dispatched_at<:threshold ORDER BY dispatched_at,created_at LIMIT 50""",
            threshold=now()-120000).mappings().all()


async def dispatch_once(client, engine):
    for row in await asyncio.to_thread(candidates,engine):
        wid = f"brief-{row.id}-{row.dispatch}"
        try:
            await client.start_workflow(Briefing.run,[row.id,row.dispatch],id=wid,
                task_queue=QUEUE, id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                rpc_timeout=timedelta(seconds=5))
        except WorkflowAlreadyStartedError:
            # Only replace a closed workflow if SQL still requires work.
            from temporalio.client import WorkflowExecutionStatus
            desc = await client.get_workflow_handle(wid).describe(rpc_timeout=timedelta(seconds=5))
            if desc.status != WorkflowExecutionStatus.RUNNING:
                with engine.begin() as c:
                    query(c, """UPDATE runs SET dispatch=dispatch+1,dispatched_at=0
                      WHERE id=:r AND dispatch=:epoch
                      AND status IN ('QUEUED','RETRY_WAIT','RUNNING','DELIVERING')""",
                          r=row.id, epoch=row.dispatch)
                continue
        with engine.begin() as c:
            query(c,"UPDATE runs SET dispatched_at=:ts WHERE id=:r AND dispatch=:e",
                  ts=now(),r=row.id,e=row.dispatch)


async def main():
    engine = database()
    migrate(engine)
    while True:
        try:
            client = await Client.connect(os.environ["TEMPORAL_ADDRESS"])
            break
        except RuntimeError:
            log.exception("Temporal unavailable")
            await asyncio.sleep(3)
    with ThreadPoolExecutor(max_workers=5) as pool:
        async with Worker(client, task_queue=QUEUE, workflows=[Briefing],
                          activities=[Activities(engine).advance], activity_executor=pool,
                          max_concurrent_activities=5):
            while True:
                try:
                    await dispatch_once(client, engine)
                except Exception:
                    log.exception("Dispatch failed")
                await asyncio.sleep(1)


if __name__ == "__main__":
    asyncio.run(main())
