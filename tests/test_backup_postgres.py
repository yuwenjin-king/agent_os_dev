"""Real PostgreSQL backup and restore round-trip test.

Set TEST_POSTGRES_URL to a maintenance database URL (for example
``postgresql+psycopg2://agentos:secret@127.0.0.1:5432/postgres``) and ensure
``pg_dump``/``pg_restore`` are available on PATH. The test creates isolated
source and target databases and removes them afterwards.
"""
import os
import shutil
import threading
import time

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app import backup
from app.db import digest, migrate, now
from app.db import uid


@pytest.fixture
def pg_databases():
    base = os.getenv("TEST_POSTGRES_URL")
    if not base:
        pytest.skip("需要设置 TEST_POSTGRES_URL 才能运行真实 PostgreSQL 恢复测试")
    if not (shutil.which("pg_dump") and shutil.which("pg_restore")):
        pytest.skip("需要 pg_dump 与 pg_restore 才能运行真实 PostgreSQL 恢复测试")
    base_url = make_url(base)
    suffix = uid()[:10]
    names = [f"agentos_backup_src_{suffix}", f"agentos_backup_dst_{suffix}"]
    admin = create_engine(base_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as c:
            for name in names:
                c.execute(text(f'CREATE DATABASE "{name}"'))
    except Exception:
        admin.dispose()
        raise
    src = base_url.set(database=names[0])
    dst = base_url.set(database=names[1])
    try:
        yield (src.render_as_string(hide_password=False),
               dst.render_as_string(hide_password=False))
    finally:
        admin.dispose()
        cleanup = create_engine(base_url, isolation_level="AUTOCOMMIT")
        try:
            with cleanup.connect() as c:
                for name in names:
                    c.execute(text("""SELECT pg_terminate_backend(pid)
                        FROM pg_stat_activity WHERE datname=:d AND pid <> pg_backend_pid()"""),
                              {"d": name})
                    c.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        finally:
            cleanup.dispose()


def test_postgres_backup_verify_restore_roundtrip(pg_databases, tmp_path):
    source_url, target_url = pg_databases
    directory = tmp_path / "backups"
    source = create_engine(source_url)
    try:
        migrate(source)
        with source.begin() as c:
            c.execute(text("UPDATE controls SET stopped=1,revision=42 WHERE id=1"))
        with source.connect() as c:
            expected_runs = c.execute(text("SELECT count(*) FROM runs")).scalar()
            expected_migrations = c.execute(text("SELECT count(*) FROM migrations")).scalar()
        entry = backup.create_backup(engine=source, directory=directory)
        assert entry["kind"] == "postgresql"
        assert entry["status"] == "verified"
        assert entry["counts"]["runs"] == expected_runs
        assert entry["counts"]["migrations"] == expected_migrations
        assert (directory / entry["name"]).is_file()

        verified = backup.verify_backup(entry["name"], directory)
        assert verified["ok"] and verified["entries"] > 0

        # Change the source after taking the archive; restore must return the
        # snapshot state rather than the current source state.
        with source.begin() as c:
            c.execute(text("UPDATE controls SET stopped=0,revision=999 WHERE id=1"))

        with pytest.raises(backup.BackupError):
            backup.restore_backup(entry["name"], target_url, confirm=False, directory=directory)

        restored = backup.restore_backup(entry["name"], target_url, confirm=True,
                                         directory=directory)
        assert restored["ok"] and restored["verified"]
        assert restored["kind"] == "postgresql"
        assert restored["runs"] == expected_runs
        assert restored["counts"] == entry["counts"]

        target = create_engine(target_url)
        try:
            with target.connect() as c:
                assert c.execute(text("SELECT revision FROM controls WHERE id=1")).scalar() == 42
                assert c.execute(text("SELECT stopped FROM controls WHERE id=1")).scalar() == 1
                assert c.execute(text("SELECT count(*) FROM migrations")).scalar() == expected_migrations
                assert c.execute(text("SELECT count(*) FROM runs")).scalar() == expected_runs
            # Restoring over an existing database with confirmation must clean
            # and replace its contents.
            with target.begin() as c:
                c.execute(text("UPDATE controls SET revision=777 WHERE id=1"))
            again = backup.restore_backup(entry["name"], target_url, confirm=True,
                                          directory=directory)
            assert again["ok"] and again["runs"] == expected_runs
            with target.connect() as c:
                assert c.execute(text("SELECT revision FROM controls WHERE id=1")).scalar() == 42
        finally:
            target.dispose()
    finally:
        source.dispose()


def test_postgres_backup_snapshot_consistent_under_concurrent_writes(pg_databases, tmp_path):
    source_url, target_url = pg_databases
    directory = tmp_path / "backups"
    source = create_engine(source_url)
    try:
        migrate(source)
        stop = threading.Event()
        errors = []

        def writer():
            try:
                for index in range(1, 81):
                    if stop.is_set():
                        break
                    run_id = f"pg-writer-{index:03d}"
                    ts = now()
                    body = "body-" + run_id
                    fp = digest(run_id)
                    with source.begin() as c:
                        c.execute(text("""INSERT INTO runs(id,agent_version,config,scenario,status,
                            created_at,updated_at,workspace_id) VALUES(:id,'ai-v1','{}','normal',
                            'SUCCEEDED',:ts,:ts,'default')"""), {"id": run_id, "ts": ts})
                        c.execute(text("INSERT INTO artifacts(run_id,body,sha256) VALUES(:id,:b,:s)"),
                                  {"id": run_id, "b": body, "s": digest(body)})
                        c.execute(text("""INSERT INTO approvals(run_id,fingerprint,expires,decision,
                            reason,decided_at) VALUES(:id,:fp,:exp,'approve','ok',:ts)"""),
                                  {"id": run_id, "fp": fp, "exp": ts + 86_400_000, "ts": ts})
                        c.execute(text("""INSERT INTO actions(run_id,fingerprint,state,receipt,
                            updated_at) VALUES(:id,:fp,'CONFIRMED',:r,:ts)"""),
                                  {"id": run_id, "fp": fp, "r": "receipt-" + run_id, "ts": ts})
                        c.execute(text("""INSERT INTO mock_inbox(run_id,fingerprint,receipt)
                            VALUES(:id,:fp,:r)"""), {"id": run_id, "fp": fp,
                                                     "r": "receipt-" + run_id})
                    time.sleep(0.005)
            except Exception as exc:  # pragma: no cover - surfaced by assertion below
                errors.append(exc)

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            entries = [backup.create_backup(engine=source, directory=directory)
                       for _ in range(2)]
        finally:
            stop.set()
            thread.join(30)
        assert not errors
        entry = entries[-1]
        assert entry["status"] == "verified" and entry["restore_verified"] is False
        restored = backup.restore_backup(entry["name"], target_url, confirm=True,
                                         directory=directory)
        assert restored["ok"] and restored["counts"] == entry["counts"]
        target = create_engine(target_url)
        try:
            with target.connect() as c:
                rows = c.execute(text(
                    "SELECT id FROM runs WHERE id LIKE 'pg-writer-%' ORDER BY id")).fetchall()
                for (run_id,) in rows:
                    for table in ("artifacts", "approvals", "actions", "mock_inbox"):
                        assert c.execute(text(
                            f"SELECT count(*) FROM {table} WHERE run_id=:id"),
                            {"id": run_id}).scalar() == 1
                assert c.execute(text(
                    "SELECT sha256 FROM artifacts WHERE run_id=:id"),
                    {"id": rows[0][0]}).scalar() == digest("body-" + rows[0][0]) if rows else True
        finally:
            target.dispose()
    finally:
        source.dispose()
