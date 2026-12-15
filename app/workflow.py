import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy


@workflow.defn
class Briefing:
    @workflow.run
    async def run(self, args: list) -> None:
        while True:
            wait = await workflow.execute_activity(
                "advance", args, result_type=int, start_to_close_timeout=timedelta(seconds=120),
                retry_policy=RetryPolicy(initial_interval=timedelta(seconds=2),
                                         maximum_interval=timedelta(seconds=60), maximum_attempts=5))
            if not wait:
                return
            await asyncio.sleep(wait)


