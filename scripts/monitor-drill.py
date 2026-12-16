"""Isolated, real-time heartbeat drill. No existing database or processes are touched."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]


def wait_for(check, timeout=60):
    until = time.monotonic()+timeout
    while time.monotonic() < until:
        try:
            result = check()
            if result:
                return result
        except (httpx.HTTPError, KeyError):
            pass
        time.sleep(0.5)
    raise TimeoutError("Drill condition not observed")


def main():
    with tempfile.TemporaryDirectory() as folder, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        env = dict(os.environ, EMBED_WORKER="0", API_URL=base, DAILY_CENTS="3000", RUN_CENTS="300",
                   DATABASE_URL=f"sqlite:///{folder}/drill.db", MONITOR_FILE=f"{folder}/state.json")
        env.pop("TEMPORAL_ADDRESS", None)
        processes = []

        def launch(module, *args, **kwargs):
            child = subprocess.Popen([sys.executable, "-m", module, *args], cwd=ROOT, env=env, **kwargs)
            processes.append(child)
            return child

        try:
            launch("uvicorn", "app.main:app", "--fd", str(sock.fileno()), "--log-level", "warning",
                   pass_fds=(sock.fileno(),))
            with httpx.Client(base_url=base, trust_env=False, timeout=2) as c:
                def snapshot():
                    return c.get("/v1/monitor").raise_for_status().json()
                wait_for(lambda: c.get("/health").is_success, timeout=15)
                worker = launch("app.worker")
                wait_for(lambda: c.get("/v1/operations").json()["gateway"]["worker"])
                worker.terminate()
                worker.wait(5)
                job = c.post("/v1/runs", json={"agent_version":"ai-v1"},
                             headers={"Idempotency-Key":uuid4().hex}).raise_for_status().json()
                launch("app.monitor")
                wait_for(lambda: "worker" in snapshot()["alerts"])
                incident = snapshot()
                assert incident["acceptance"]["ok"] and incident["metrics"]["queued"] >= 1
                assert c.get(job["url"]).json()["status"] == "QUEUED"
                print("Worker outage detected, API readback OK, original run queued", job["run_id"], flush=True)
                launch("app.worker")
                wait_for(lambda: snapshot().get("last", {}).get("ok") and not snapshot()["alerts"])
                run = c.get(job["url"]).json()
                assert run["status"] == "SUCCEEDED" and run["id"] == job["run_id"]
                assert c.get(run["download"]).text == run["draft"]
                assert any(e["key"]=="worker" and e["severity"]=="resolved" for e in snapshot()["events"])
                print("Recovery recorded, same run completed and probe verified", run["id"])
        finally:
            for child in reversed(processes):
                if child.poll() is None:
                    child.terminate()
                    child.wait(10)


if __name__ == "__main__":
    main()
