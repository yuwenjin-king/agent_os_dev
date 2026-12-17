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


def request_key(workspace_id, key):
    """Canonical storage key. Workspace ids cannot contain ``:``, so this is
    unambiguous even when the caller's idempotency key contains colons."""
    return f"{workspace_id}:{key}"


def _normalize_legacy_requests(conn, *, pre_workspace=False):
    """Migrate opaque keys without mistaking a user prefix for a tenant.

    Before 008 every key was raw. Move longer keys first so that e.g.
    default:x is out of the way when we migrate x. Newer databases may
    contain a mixture of canonical keys and old unprefixed default keys.
    """
    rows = query(conn, """SELECT key,digest,result FROM requests WHERE raw_key IS NULL
        ORDER BY length(key) DESC, key""").mappings().all()
    if not rows:
        return
    workspaces = {row.id for row in query(conn, "SELECT id FROM workspaces").mappings()}
    groups = {}
    for row in rows:
        prefix, sep, suffix = row.key.partition(":")
        scope = ((prefix, suffix) if not pre_workspace and sep and prefix in workspaces
                 else ("default", row.key))
        groups.setdefault(scope, []).append(row)

    for (workspace, raw), items in groups.items():
        target = request_key(workspace, raw)
        # Never coalesce two distinct business operations, even if their
        # serialized results are identical. Preserve both command references.
        existing = one(conn, """SELECT key FROM requests WHERE workspace_id=:ws
            AND raw_key=:raw""", ws=workspace, raw=raw)
        if len(items) > 1 or existing:
            for item in items:
                query(conn, """UPDATE requests SET workspace_id=:ws,raw_key=:raw,
                    conflicted=1 WHERE key=:key""", ws=workspace, raw=raw, key=item.key)
            query(conn, """UPDATE requests SET conflicted=1 WHERE workspace_id=:ws
                AND raw_key=:raw""", ws=workspace, raw=raw)
            continue
        item = items[0]
        if item.key == target:
            query(conn, """UPDATE requests SET workspace_id=:ws,raw_key=:raw
                WHERE key=:key""", ws=workspace, raw=raw, key=target)
            continue
        query(conn, """INSERT INTO requests(key,digest,result,workspace_id,raw_key)
            VALUES(:key,:digest,:result,:ws,:raw)""", key=target, digest=item.digest,
              result=item.result, ws=workspace, raw=raw)
        query(conn, "UPDATE commands SET request_key=:new WHERE request_key=:old",
              new=target, old=item.key)
        query(conn, "DELETE FROM requests WHERE key=:old", old=item.key)


def _migrate_costs(conn):
    """Copy legacy ledger/tool_charges rows into the unified cost table once."""
    query(conn, """INSERT INTO cost_entries
        (id,workspace_id,run_id,kind,ref,day,cents,state,created_at,updated_at)
        SELECT 'task:' || l.run_id, coalesce(r.workspace_id,'default'), l.run_id,
               'task', l.run_id, l.day, l.cents,
               CASE WHEN l.settled=1 THEN 'settled' ELSE 'reserved' END,
               coalesce(r.created_at,0), coalesce(r.updated_at,0)
        FROM ledger l LEFT JOIN runs r ON r.id=l.run_id
        WHERE NOT EXISTS (SELECT 1 FROM cost_entries c
                          WHERE c.kind='task' AND c.ref=l.run_id)""")
    query(conn, """INSERT INTO cost_entries
        (id,workspace_id,run_id,kind,ref,day,cents,state,created_at,updated_at)
        SELECT 'tool:' || tc.call_id, tc.workspace_id, tc.run_id, 'tool', tc.call_id,
               tc.day, tc.cents,
               CASE WHEN tc.settled=1 THEN 'settled'
                    WHEN t.status IN ('UNKNOWN','SENDING') THEN 'held' ELSE 'reserved' END,
               tc.created_at, tc.created_at
        FROM tool_charges tc JOIN tool_calls t ON t.id=tc.call_id
        WHERE NOT EXISTS (SELECT 1 FROM cost_entries c
                          WHERE c.kind='tool' AND c.ref=tc.call_id)""")


def _normalize_gateway_status(conn):
    """Carry the legacy single gateway heartbeat into per-worker state."""
    row = one(conn, "SELECT * FROM gateway_status WHERE id=1")
    if not row:
        return
    query(conn, """INSERT INTO gateway_workers
        (worker_id,heartbeat,enabled_until,daily_limit,session_id)
        VALUES('legacy',:ts,:expiry,:cap,:sid)
        ON CONFLICT(worker_id) DO NOTHING""",
          ts=row.heartbeat, expiry=row.enabled_until, cap=row.daily_limit,
          sid=row.session_id)


def _normalize_platform_admins(conn):
    """Revoke the unsafe 013 backfill while keeping one recoverable operator.

    M3.1 migration 013 promoted every default-workspace admin to platform
    admin. That is not an explicit grant. We keep exactly one legacy operator
    (the configured enabled bootstrap username or the only eligible
    default admin) and revoke the rest. New bootstrap/grant rows carry an
    explicit source and are never touched here.
    """
    rows = query(conn, """SELECT id,username,workspace_id,role,created_at,enabled,
        platform_admin,platform_admin_source FROM users ORDER BY created_at,id""").mappings().all()
    if not rows:
        return
    legacy = [row for row in rows if row.platform_admin and not row.platform_admin_source]
    if not legacy:
        return
    eligible = [row for row in rows if row.platform_admin and row.enabled
                and row.workspace_id == "default" and row.role == "admin"]
    if not eligible:
        raise RuntimeError("没有可用的平台管理员，请核对旧库管理员的启用状态后再升级")
    keeper = None
    if not any(row.platform_admin_source for row in eligible):
        username = os.getenv("BOOTSTRAP_ADMIN_USER", "admin").strip()
        keeper = next((row for row in eligible if row.username == username), None)
        if not keeper and len(eligible) == 1:
            keeper = eligible[0]
        if not keeper:
            raise RuntimeError("请通过 BOOTSTRAP_ADMIN_USER 指定一个已启用的原平台管理员")
    for row in legacy:
        retain = keeper is not None and row.id == keeper.id
        query(conn, """UPDATE users SET platform_admin=:retain,
            platform_admin_source=:source WHERE id=:id""", id=row.id, retain=int(retain),
              source="legacy-bootstrap" if retain else "revoked-legacy")


def migrate(engine):
    with engine.begin() as conn:
        if engine.dialect.name == "postgresql":
            query(conn, "SELECT pg_advisory_xact_lock(784420)")
        else:
            query(conn, "BEGIN IMMEDIATE")
        query(conn, "CREATE TABLE IF NOT EXISTS migrations(name TEXT PRIMARY KEY, sha TEXT NOT NULL)")
        folder = Path(__file__).resolve().parents[1] / "migrations/versions"
        pre_workspace = not one(conn, "SELECT 1 FROM migrations WHERE name='008_auth.sql'")
        fresh = False
        upgrade_costs = False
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
            if file.name == "014_m3_1_1_reliability.sql":
                upgrade_costs = True
        _normalize_legacy_requests(conn, pre_workspace=pre_workspace)
        if upgrade_costs:
            _migrate_costs(conn)
            _normalize_gateway_status(conn)
        _normalize_platform_admins(conn)
        if fresh:
            # Seed after every migration has added workspace columns.
            query(conn, """INSERT INTO workspaces(id,name,created_at) VALUES ('default','默认工作区',:ts)
                ON CONFLICT(id) DO NOTHING""", ts=now())
            for key, topic in [("ai", "人工智能"), ("energy", "新能源"), ("retail", "消费零售")]:
                cfg = dict(name=topic + "简报", topic=topic, limit=5)
                version = add_version(conn, key, 1, cfg, workspace="default", created_by="system")
                enqueue(conn, version, cfg, "normal", workspace="default", created_by="system")
