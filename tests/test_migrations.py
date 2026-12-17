import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app import db as appdb
from app.db import database, digest, encode, migrate, query, uid
from app.main import create_app


VERSIONS = Path(__file__).resolve().parents[1] / "migrations/versions"
ORIGINAL_008_SHA = "5248932828e50818274a578a7f40f2d3977f76751cdf85901509524768c13e26"
ORIGINAL_008 = (VERSIONS / "008_auth.sql").read_text().replace(
    "session_user_idx ON sessions(user_id)", "session_user ON sessions(user_id)")


def apply_files(path, names):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS migrations(name TEXT PRIMARY KEY, sha TEXT NOT NULL)")
    for name in names:
        sql = ORIGINAL_008 if name == "008_auth.sql@original" else (VERSIONS / name).read_text()
        conn.executescript(sql)
        digest_name = "008_auth.sql" if name.endswith("@original") else name
        conn.execute("INSERT INTO migrations VALUES (?,?)",
                     (digest_name, hashlib.sha256(sql.encode()).hexdigest()))
    conn.commit()
    conn.close()


def count(engine):
    with engine.connect() as c:
        return c.execute(text("SELECT count(*) FROM migrations")).scalar()


def test_migration_matrix_empty_007_original_008_current_and_restart(tmp_path):
    expected = len(list(VERSIONS.glob("*.sql")))
    # Empty database, then a second startup is a no-op.
    empty = tmp_path / "empty.db"
    engine = database(f"sqlite:///{empty}")
    migrate(engine)
    assert count(engine) == expected
    migrate(engine)
    assert count(engine) == expected
    with engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM agents")).scalar() >= 3
    engine.dispose()

    # A 007 database upgrades through all later migrations and can restart.
    old007 = tmp_path / "007.db"
    apply_files(old007, [p.name for p in sorted(VERSIONS.glob("*.sql"))
                         if p.name <= "007_monitor.sql"])
    engine = database(f"sqlite:///{old007}")
    migrate(engine)
    assert count(engine) == expected
    migrate(engine)
    assert count(engine) == expected
    with engine.connect() as c:
        assert c.execute(text(
            "SELECT allow_session FROM workspaces WHERE id='default'")).scalar() == 1
    engine.dispose()

    # The original 008 file is accepted only with its known digest and schema.
    original = tmp_path / "original-008.db"
    apply_files(original, [p.name for p in sorted(VERSIONS.glob("*.sql"))
                           if p.name < "008_auth.sql"] + ["008_auth.sql@original"])
    assert hashlib.sha256(ORIGINAL_008.encode()).hexdigest() == ORIGINAL_008_SHA
    engine = database(f"sqlite:///{original}")
    migrate(engine)
    assert count(engine) == expected
    with engine.connect() as c:
        row = c.execute(text(
            "SELECT sha FROM migrations WHERE name='008_auth.sql'")).scalar()
        assert row == digest((VERSIONS / "008_auth.sql").read_text())
    migrate(engine)
    assert count(engine) == expected
    engine.dispose()

    # A previously migrated current database accepts repeated startups.
    current = tmp_path / "current.db"
    engine = database(f"sqlite:///{current}")
    migrate(engine)
    migrate(engine)
    assert count(engine) == expected
    engine.dispose()


def test_modified_008_digest_and_broken_structure_are_rejected(tmp_path):
    # Any digest other than the one known original 008 digest is rejected.
    unknown = tmp_path / "unknown.db"
    apply_files(unknown, [p.name for p in sorted(VERSIONS.glob("*.sql"))
                          if p.name < "008_auth.sql"] + ["008_auth.sql@original"])
    conn = sqlite3.connect(unknown)
    conn.execute("UPDATE migrations SET sha='not-the-known-digest' WHERE name='008_auth.sql'")
    conn.commit()
    conn.close()
    engine = database(f"sqlite:///{unknown}")
    with pytest.raises(RuntimeError, match="Migration modified: 008_auth.sql"):
        migrate(engine)
    engine.dispose()

    # The known digest is accepted only when the actual 008 structure exists.
    broken = tmp_path / "broken.db"
    apply_files(broken, [p.name for p in sorted(VERSIONS.glob("*.sql"))
                         if p.name < "008_auth.sql"] + ["008_auth.sql@original"])
    conn = sqlite3.connect(broken)
    conn.execute("DROP TABLE sessions")
    conn.commit()
    conn.close()
    engine = database(f"sqlite:///{broken}")
    with pytest.raises(RuntimeError, match="Migration modified: 008_auth.sql"):
        migrate(engine)
    engine.dispose()


def test_legacy_request_replay_conflict_and_command_reference(tmp_path):
    path = tmp_path / "legacy.db"
    apply_files(path, [p.name for p in sorted(VERSIONS.glob("*.sql"))
                       if p.name < "008_auth.sql"] + ["008_auth.sql@original"])
    config = {"name": "旧任务", "topic": "新能源", "limit": 1}
    payload = ["trial", config]
    result = {"run_id": "existing-request-run", "url": "/v1/runs/existing-request-run"}
    ts = appdb.now()
    conn = sqlite3.connect(path)
    conn.execute("""INSERT INTO runs(id,agent_version,config,scenario,status,created_at,
        updated_at,revision,generation,lease_until,checkpoint,workspace_id)
        VALUES(?,?,?,?,?,?,?,1,0,0,'{}','default')""",
                 ("existing-request-run", None, encode({"name": "旧任务", "topic": "新能源",
                                                         "limit": 1}),
                  "normal", "SUCCEEDED", ts, ts))
    conn.execute("INSERT INTO requests(key,digest,result) VALUES(?,?,?)",
                 ("existing-request", digest(encode(payload)), json.dumps(result)))
    conn.execute("""INSERT INTO commands(request_key,run_id,action,reason,target_run,created_at)
        VALUES('existing-request','existing-request-run','cancel','legacy','existing-request-run',?)""",
                 (ts,))
    conn.commit()
    conn.close()

    app = create_app(f"sqlite:///{path}", False)
    with TestClient(app) as c:
        engine = app.state.db
        with engine.connect() as db:
            keys = [r[0] for r in db.execute(text("SELECT key FROM requests"))]
            assert keys == ["default:existing-request"]
            assert db.execute(text(
                "SELECT request_key FROM commands")).scalar() == "default:existing-request"
            assert db.execute(text("PRAGMA foreign_key_check")).fetchall() == []
        # Replaying the old key returns the original run and does not add one.
        replay = c.post("/v1/trials", headers={"Idempotency-Key": "existing-request"},
                        json=config)
        assert replay.status_code == 202 and replay.json() == result
        with engine.connect() as db:
            assert db.execute(text("SELECT count(*) FROM runs")).scalar() == 1
        changed = c.post("/v1/trials", headers={"Idempotency-Key": "existing-request"},
                         json={**config, "limit": 2})
        assert changed.status_code == 409
        # Both legacy and scoped rows present: refuse silent merge on restart and replay.
        with engine.begin() as db:
            query(db, """INSERT INTO requests(key,digest,result)
                VALUES('conflict-key','other-digest','{}')""")
            query(db, """INSERT INTO requests(key,digest,result)
                VALUES('default:conflict-key',:d,'{}')""", d=digest("different"))
        migrate(engine)
        with engine.connect() as db:
            assert db.execute(text(
                "SELECT count(*) FROM requests WHERE key IN ('conflict-key','default:conflict-key')"
            )).scalar() == 2
        conflict = c.post("/v1/trials", headers={"Idempotency-Key": "conflict-key"},
                          json=config)
        assert conflict.status_code == 409


def test_pre_workspace_keys_with_nested_prefixes(tmp_path):
    path = tmp_path / "raw.db"
    apply_files(path, [p.name for p in sorted(VERSIONS.glob("*.sql")) if p.name < "008"])
    config = {"name": "旧任务", "topic": "新能源", "limit": 1}
    keys = ("item", "default:item", "default:default:item")
    with sqlite3.connect(path) as conn:
        for index, key in enumerate(keys):
            conn.execute("INSERT INTO requests VALUES(?,?,?)",
                         (key, digest(encode(["trial", config])), encode({"run_id": str(index)})))
    app = create_app(f"sqlite:///{path}", False)
    with TestClient(app) as c:
        migrate(app.state.db)
        for index, key in enumerate(keys):
            result = c.post("/v1/trials", headers={"Idempotency-Key": key}, json=config)
            assert result.status_code == 202 and result.json() == {"run_id": str(index)}
        with app.state.db.connect() as conn:
            assert query(conn, "SELECT count(*) FROM requests").scalar() == len(keys)


@pytest.mark.parametrize("enabled", [0, 1])
def test_admin_migration_preserves_one_enabled_operator(tmp_path, monkeypatch, enabled):
    monkeypatch.setenv("BOOTSTRAP_ADMIN_USER", "first")
    path = tmp_path / "admin.db"
    apply_files(path, [p.name for p in sorted(VERSIONS.glob("*.sql")) if p.name < "013"])
    with sqlite3.connect(path) as conn:
        for name, active in [("first", enabled), ("other", 1)]:
            conn.execute("""INSERT INTO users(id,username,password_hash,workspace_id,role,
                enabled,created_at) VALUES(?,?,'test','default','admin',?,1)""", (name, name, active))
    engine = database(f"sqlite:///{path}")
    migrate(engine)
    migrate(engine)
    with engine.connect() as conn:
        rows = query(conn, "SELECT username,enabled FROM users WHERE platform_admin=1").all()
        assert rows == [("first" if enabled else "other", 1)]
    engine.dispose()
