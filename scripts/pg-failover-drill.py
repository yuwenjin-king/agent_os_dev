"""Exercise a primary crash and controlled promotion in a disposable PG16 pair."""
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import URL

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.main import create_app
from app.db import query

IMAGE = "postgres:16-alpine"
USER = "agentos"


def docker(*args, env=None):
    return subprocess.run(["docker", *args], text=True, capture_output=True,
                          check=True, timeout=60, env=env).stdout.strip()


def wait_for(check, seconds=45):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except subprocess.CalledProcessError:
            pass  # postgres may still be initializing
        time.sleep(0.25)
    raise TimeoutError("database did not reach the expected state")


def sql(name, statement):
    return docker("exec", name, "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
                  "-U", USER, "-d", USER, "-c", statement)


def start_pair(stack, password):
    network = "agentos-it-" + uuid4().hex[:12]
    primary, replica = network + "-p", network + "-r"
    docker("network", "create", network)
    stack.callback(docker, "network", "rm", network)
    env = dict(os.environ, POSTGRES_PASSWORD=password, PGPASSWORD=password)
    common = ["run", "-d", "--network", network, "-p", "127.0.0.1::5432"]
    pid = docker(*common, "--name", primary, "-e", "POSTGRES_PASSWORD",
                 "-e", f"POSTGRES_USER={USER}", IMAGE, env=env)
    stack.callback(docker, "rm", "-fv", pid)
    wait_for(lambda: docker("exec", primary, "pg_isready", "-h", "127.0.0.1", "-U", USER))
    docker("exec", primary, "sh", "-ec",
           """echo 'host replication agentos samenet scram-sha-256' >> "$PGDATA/pg_hba.conf" """)
    sql(primary, "SELECT pg_reload_conf()")
    rid = docker(*common, "--name", replica, "--user", "postgres", "-e", "PGPASSWORD",
                 "-e", f"PRIMARY={primary}", "--entrypoint", "sh", IMAGE, "-ec",
                 '''pg_basebackup -D "$PGDATA" -R -X stream -c fast -w \
                       -d "host=$PRIMARY user=agentos application_name=drill"
                    chmod 0700 "$PGDATA"
                    exec postgres -D "$PGDATA"''', env=env)
    stack.callback(docker, "rm", "-fv", rid)
    stream = "SELECT sync_state FROM pg_stat_replication WHERE state='streaming' AND application_name='drill'"
    wait_for(lambda: sql(primary, stream) == "async")
    sql(primary, "ALTER SYSTEM SET synchronous_standby_names='FIRST 1 (drill)'")
    sql(primary, "SELECT pg_reload_conf()")
    wait_for(lambda: sql(primary, stream) == "sync")
    if sql(primary, "SHOW synchronous_commit") != "on" or sql(replica, "SELECT pg_is_in_recovery()") != "t":
        raise RuntimeError("synchronous replication not confirmed")
    return primary, replica


def submit(c, key):
    response = c.post("/v1/runs", headers={"Idempotency-Key": key}, json={"agent_version":"ai-v1"})
    if response.status_code != 202:
        raise RuntimeError(f"submit failed: HTTP {response.status_code}")
    return response.json()["run_id"]


def drill():
    os.environ["AUTH_REQUIRED"] = "0"
    password = secrets.token_hex(24)
    with ExitStack() as stack:
        primary, replica = start_pair(stack, password)
        hosts = tuple(docker("port", name, "5432/tcp").splitlines()[0] for name in (primary, replica))
        url = URL.create("postgresql+psycopg2", username=USER, password=password, database=USER,
                         query={"host": hosts, "target_session_attrs": "read-write", "connect_timeout": "2"})
        app = create_app(url, False)
        c = stack.enter_context(TestClient(app))
        if c.get("/ready").status_code != 200:
            raise RuntimeError("initial readiness failed")
        expected = {f"drill:{i}": submit(c, f"drill:{i}") for i in range(20)}
        start = time.monotonic()
        docker("kill", primary)
        if docker("inspect", "-f", "{{.State.Running}}", primary) != "false":
            raise RuntimeError("old primary not fenced")
        if c.get("/ready").status_code != 503:
            raise RuntimeError("API reported writable during outage")
        unavailable = c.post("/v1/runs", headers={"Idempotency-Key":"after-promotion"},
                             json={"agent_version":"ai-v1"})
        if unavailable.status_code != 503 or not unavailable.json().get("retryable"):
            raise RuntimeError("outage did not produce a retryable submission response")
        docker("exec", "--user", "postgres", replica, "sh", "-ec",
               'pg_ctl -D "$PGDATA" promote -w -t 30')
        wait_for(lambda: c.get("/ready").status_code == 200)
        fresh = submit(c, "after-promotion")
        elapsed = time.monotonic() - start
        for key, rid in expected.items():
            if submit(c, key) != rid or c.get(f"/v1/runs/{rid}").status_code != 200:
                raise RuntimeError(f"commit lost or duplicated: {key}")
        conflict = c.post("/v1/runs", headers={"Idempotency-Key":"drill:0"},
                          json={"agent_version":"energy-v1"})
        if conflict.status_code != 409:
            raise RuntimeError("changed payload was accepted for a previously confirmed key")
        with app.state.db.connect() as conn:
            queued = set(query(conn, "SELECT id FROM runs WHERE status='QUEUED' AND created_by='local'").scalars())
            if query(conn, "SELECT pg_is_in_recovery()").scalar():
                raise RuntimeError("client is still connected to a standby")
        if len(set(expected.values())) != 20 or fresh in expected.values() or queued != {*expected.values(), fresh}:
            raise RuntimeError("queue mismatch")
        if elapsed > 300:
            raise RuntimeError("recovery exceeded five minutes")
        return dict(ok=True, image=IMAGE, promotion="controlled", seconds=round(elapsed, 3),
                    outage_http=unavailable.status_code, conflict_http=conflict.status_code,
                    confirmed=len(expected), recovered=len(expected), queued=len(queued), duplicates=0)


if __name__ == "__main__":
    print(json.dumps(drill()))
