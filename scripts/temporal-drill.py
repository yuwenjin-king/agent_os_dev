"""Rehearse an upgrade across an actual worker crash on a disposable Temporal server."""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from temporalio.client import Client
from temporalio.worker import Replayer, Worker

ROOT = Path(__file__).resolve().parents[1]
BASE = "786dde848ac7a162b4f5216101e6265491a3850b"
IMAGE = "temporalio/temporal:1.4.1"
QUEUE = "agent-os-recovery-drill"
DB = "sqlite:///drill.db"


async def old_worker(address):
    # Import the previous release only inside the disposable child process.
    sys.path.insert(0, str(Path.cwd()))
    from app import worker
    from app.db import database, migrate, query
    from app.orchestrator import Activities, Briefing

    engine = database(DB)
    migrate(engine)
    with engine.connect() as c:
        ids = query(c, "SELECT id FROM runs ORDER BY id LIMIT 2").scalars().all()
    save = worker.save

    def stop_at_boundary(db, job, state):
        if state["cursor"] != 3:
            return save(db, job, state)
        if job["id"] == ids[1] and not save(db, job, state):
            raise RuntimeError("checkpoint commit failed")
        Path(job["id"] + ".ready").touch()
        if not threading.Event().wait(90):
            raise TimeoutError("parent did not inject the crash")

    worker.save = stop_at_boundary
    client = await Client.connect(address)
    with ThreadPoolExecutor(max_workers=3) as pool:
        async with Worker(client, task_queue=QUEUE, workflows=[Briefing],
                          activities=[Activities(engine).advance], activity_executor=pool):
            Path("ids.tmp").write_text(json.dumps(ids))
            Path("ids.tmp").replace("ids.json")
            await asyncio.sleep(90)


async def wait_for(child, condition):
    for _ in range(300):
        if child.poll() is not None:
            raise RuntimeError(f"old worker exited with {child.returncode}")
        if condition():
            return
        await asyncio.sleep(0.1)
    raise TimeoutError("worker did not reach expected boundary")


async def run(directory, address):
    sys.path.insert(0, str(ROOT))
    from app import worker
    from app.db import database, migrate, query
    from app.orchestrator import Activities, Briefing

    client = await Client.connect(address)
    child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--old", address],
                             cwd=directory, env={**os.environ, "PYTHONPATH": ""})
    try:
        await wait_for(child, (directory / "ids.json").exists)
        ids = json.loads((directory / "ids.json").read_text())
        handles = [await client.start_workflow(Briefing.run, [rid, 0], id="drill-" + rid,
                                               task_queue=QUEUE) for rid in ids]
        await wait_for(child, lambda: all((directory / (rid + ".ready")).exists() for rid in ids))
        start = time.monotonic()
        print("Both activities reached their commit boundaries. Killing test worker.", flush=True)
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)

    engine = database(f"sqlite:///{directory}/drill.db")
    try:
        migrate(engine)
        with engine.connect() as c:
            previous = [dict(query(c, "SELECT * FROM runs WHERE id=:id", id=rid).mappings().one())
                        for rid in ids]
        cursors = [json.loads(row["checkpoint"])["cursor"] for row in previous]
        if cursors != [2, 3]:
            raise RuntimeError(f"unexpected initial checkpoints {cursors}")
        with ThreadPoolExecutor(max_workers=3) as pool:
            async with Worker(client, task_queue=QUEUE, workflows=[Briefing],
                              activities=[Activities(engine).advance], activity_executor=pool):
                await asyncio.wait_for(asyncio.gather(*(h.result() for h in handles)),
                                       timeout=180 - (time.monotonic() - start))
                elapsed = round(time.monotonic() - start, 2)
        replayer = Replayer(workflows=[Briefing])
        results = []
        for row, handle, cursor in zip(previous, handles, cursors):
            await replayer.replay_workflow(await handle.fetch_history())
            if worker.save(engine, row, json.loads(row["checkpoint"])):
                raise RuntimeError("old generation wrote after takeover")
            with engine.connect() as c:
                final = query(c, "SELECT status,generation FROM runs WHERE id=:id", id=row["id"]).one()
                steps = query(c, "SELECT ordinal FROM steps WHERE run_id=:id ORDER BY ordinal",
                              id=row["id"]).scalars().all()
                costs = query(c, "SELECT cents,state FROM cost_entries WHERE run_id=:id",
                              id=row["id"]).all()
            if (final.status != "SUCCEEDED" or final.generation <= row["generation"]
                    or steps != [1, 2, 3, 4] or costs != [(2, "settled")]):
                raise RuntimeError(f"recovery mismatch {final} {steps} {costs}")
            results.append(dict(run=row["id"], cursor=cursor, generation=final.generation,
                                steps=len(steps), cents=costs[0].cents, replay=True))
        print(json.dumps(dict(base=BASE, seconds=elapsed, results=results)))
    finally:
        engine.dispose()


def main():
    name = "agentos-drill-" + uuid4().hex[:12]
    with tempfile.TemporaryDirectory(prefix="temporal-drill-") as folder:
        directory = Path(folder)
        with tempfile.TemporaryFile() as tar:
            subprocess.run(["git", "archive", BASE, "app", "migrations"], cwd=ROOT,
                           stdout=tar, check=True)
            tar.seek(0)
            subprocess.run(["tar", "-xf", "-"], cwd=directory, stdin=tar, check=True)
        subprocess.run(["docker", "run", "--rm", "-d", "--name", name,
                        "-p", "127.0.0.1::7233", IMAGE, "server", "start-dev",
                        "--ip", "0.0.0.0", "--headless"], check=True, stdout=subprocess.DEVNULL)
        try:
            address = subprocess.check_output(["docker", "port", name, "7233/tcp"],
                                              text=True).strip().splitlines()[0]
            for _ in range(30):
                if subprocess.run(["docker", "exec", name, "temporal", "operator", "cluster",
                                   "health"], capture_output=True, timeout=10).returncode == 0:
                    break
                time.sleep(1)
            else:
                raise TimeoutError("Temporal server unavailable")
            asyncio.run(run(directory, address))
        finally:
            subprocess.run(["docker", "rm", "-f", name], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--old":
        asyncio.run(old_worker(sys.argv[2]))
    else:
        main()
