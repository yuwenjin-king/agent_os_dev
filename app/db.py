import hashlib
import json
import os
import time
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, event, text


def now():
    return time.time_ns() // 1_000_000


def uid():
    return uuid4().hex


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def query(conn, sql, **params):
    return conn.execute(text(sql), params)


def one(conn, sql, **params):
    return query(conn, sql, **params).mappings().first()


def database(url=None):
    url = url or os.getenv("DATABASE_URL")
    if not url:
        Path("data").mkdir(exist_ok=True)
        url = "sqlite:///data/agent.db"
    engine = create_engine(url, pool_pre_ping=True)
    if engine.dialect.name == "sqlite":
        @event.listens_for(engine, "connect")
        def setup(db, _):
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=10000")
            db.execute("PRAGMA journal_mode=WAL")
    return engine


def add_version(conn, agent, number, config, trial=None, workspace="default", created_by=None):
    version = f"{agent}-v{number}"
    if not number:
        raise ValueError("Invalid version")
    if number == 1:
        query(conn, """INSERT INTO agents(id,name,current_version,created_at,workspace_id)
              VALUES (:id,:name,0,:ts,:ws)""",
              id=agent, name=config["name"], ts=now(), ws=workspace)
    query(conn, "INSERT INTO agent_versions VALUES (:id,:a,:n,:cfg,:trial,:ts)",
          id=version, a=agent, n=number, cfg=encode(config), trial=trial, ts=now())
    query(conn, "UPDATE agents SET name=:name,current_version=:v WHERE id=:id",
          name=config["name"], v=number, id=agent)
    return version


def enqueue(conn, version, config, scenario, workspace="default", created_by=None):
    run = uid()
    query(conn, """INSERT INTO runs
        (id,agent_version,config,scenario,status,created_at,updated_at,workspace_id,created_by)
        VALUES (:id,:v,:cfg,:s,'QUEUED',:ts,:ts,:ws,:by)""",
          id=run, v=version, cfg=encode(config), s=scenario, ts=now(), ws=workspace, by=created_by)
    return {"run_id": run, "url": f"/v1/runs/{run}"}


def migrate(engine):
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            query(conn, "SELECT pg_advisory_xact_lock(784420)")
        else:
            query(conn, "BEGIN IMMEDIATE")
        query(conn, "CREATE TABLE IF NOT EXISTS migrations(name TEXT PRIMARY KEY, sha TEXT NOT NULL)")
        folder = Path(__file__).resolve().parents[1] / "migrations/versions"
        fresh = False
        for file in sorted(folder.glob("*.sql")):
            sql = file.read_text()
            row = one(conn, "SELECT sha FROM migrations WHERE name=:n", n=file.name)
            if row:
                if row.sha != digest(sql):
                    raise RuntimeError(f"Migration modified: {file.name}")
                continue
            for statement in sql.split(";"):
                if statement.strip():
                    query(conn, statement)
            query(conn, "INSERT INTO migrations VALUES (:n,:s)", n=file.name, s=digest(sql))
            if file.name == "001_initial.sql":
                fresh = True
        if fresh:
            # Seed after every migration has added workspace columns.
            query(conn, """INSERT INTO workspaces(id,name,created_at) VALUES ('default','默认工作区',:ts)
                ON CONFLICT(id) DO NOTHING""", ts=now())
            for key, topic in [("ai", "人工智能"), ("energy", "新能源"), ("retail", "消费零售")]:
                cfg = dict(name=topic + "简报", topic=topic, limit=5)
                version = add_version(conn, key, 1, cfg, workspace="default", created_by="system")
                enqueue(conn, version, cfg, "normal", workspace="default", created_by="system")
