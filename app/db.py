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


# Historical migration files that are known to be safe to upgrade after their
# on-disk SQL was fixed for portability. The actual schema is checked before
# accepting the new digest; any other changed migration is still rejected.
KNOWN_MIGRATION_DIGESTS = {
    "008_auth.sql": {"5248932828e50818274a578a7f40f2d3977f76751cdf85901509524768c13e26"},
}


def _columns(conn, table):
    if conn.dialect.name == "sqlite":
        rows = query(conn, f"PRAGMA table_info({table})").mappings().all()
        return {row["name"] for row in rows}
    rows = query(conn, """SELECT column_name FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name=:t""", t=table).mappings().all()
    return {row["column_name"] for row in rows}


def _indexes(conn, table):
    if conn.dialect.name == "sqlite":
        rows = query(conn, f"PRAGMA index_list({table})").mappings().all()
        return {row["name"] for row in rows}
    rows = query(conn, """SELECT indexname FROM pg_indexes
        WHERE schemaname=current_schema() AND tablename=:t""", t=table).mappings().all()
    return {row["indexname"] for row in rows}


def _verify_008_structure(conn):
    expected = {
        "workspaces": {"id", "name", "created_at"},
        "users": {"id", "username", "password_hash", "workspace_id", "role", "enabled", "created_at"},
        "sessions": {"token_hash", "user_id", "workspace_id", "role", "created_at", "expires_at"},
        "audit_log": {"id", "workspace_id", "actor", "action", "target", "summary",
                      "request_id", "created_at"},
        "agents": {"id", "name", "current_version", "created_at", "workspace_id"},
        "runs": {"id", "workspace_id", "created_by", "credential_id"},
        "schedules": {"workspace_id", "created_by", "credential_id"},
        "research_library": {"workspace_id"},
    }
    try:
        for table, required in expected.items():
            columns = _columns(conn, table)
            if not columns or not required.issubset(columns):
                return False
        if not (_indexes(conn, "sessions") & {"session_user_idx", "session_user"}):
            return False
        return True
    except Exception:
        return False


def _normalize_legacy_requests(conn):
    """Move pre-auth unscoped request keys into the default workspace.

    commands.request_key keeps referencing a real requests row: the scoped
    replacement is inserted first, child references are updated, then the old
    row is removed. When both legacy and scoped rows already exist they are
    deliberately left untouched so runtime replay refuses to merge silently.
    """
    workspaces = [row.id for row in query(conn, "SELECT id FROM workspaces").mappings()]
    prefixes = tuple(f"{name}:" for name in workspaces)
    rows = query(conn, "SELECT key,digest,result FROM requests").mappings().all()
    for row in rows:
        legacy = row.key
        if not prefixes or legacy.startswith(prefixes):
            continue
        scoped = "default:" + legacy
        if one(conn, "SELECT key FROM requests WHERE key=:k", k=scoped):
            continue
        if one(conn, "SELECT request_key FROM commands WHERE request_key=:k", k=scoped):
            continue
        query(conn, "INSERT INTO requests(key,digest,result) VALUES(:k,:d,:r)",
              k=scoped, d=row.digest, r=row.result)
        query(conn, "UPDATE commands SET request_key=:new WHERE request_key=:old",
              new=scoped, old=legacy)
        query(conn, "DELETE FROM requests WHERE key=:k", k=legacy)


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
                current_sha = digest(sql)
                if row.sha != current_sha:
                    known = KNOWN_MIGRATION_DIGESTS.get(file.name, set())
                    if row.sha in known and file.name == "008_auth.sql" and _verify_008_structure(conn):
                        query(conn, "UPDATE migrations SET sha=:s WHERE name=:n",
                              s=current_sha, n=file.name)
                    else:
                        raise RuntimeError(f"Migration modified: {file.name}")
                continue
            for statement in sql.split(";"):
                if statement.strip():
                    query(conn, statement)
            query(conn, "INSERT INTO migrations VALUES (:n,:s)", n=file.name, s=digest(sql))
            if file.name == "001_initial.sql":
                fresh = True
        _normalize_legacy_requests(conn)
        if fresh:
            # Seed after every migration has added workspace columns.
            query(conn, """INSERT INTO workspaces(id,name,created_at) VALUES ('default','默认工作区',:ts)
                ON CONFLICT(id) DO NOTHING""", ts=now())
            for key, topic in [("ai", "人工智能"), ("energy", "新能源"), ("retail", "消费零售")]:
                cfg = dict(name=topic + "简报", topic=topic, limit=5)
                version = add_version(conn, key, 1, cfg, workspace="default", created_by="system")
                enqueue(conn, version, cfg, "normal", workspace="default", created_by="system")
