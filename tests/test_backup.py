import json
import os
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import backup, worker
from app.db import now, query, uid
from app.main import create_app


@pytest.fixture
def system(tmp_path, monkeypatch):
    directory = tmp_path / "backups"
    monkeypatch.setenv("BACKUP_DIR", str(directory))
    monkeypatch.setenv("BACKUP_KEEP_DAYS", "30")
    app = create_app(f"sqlite:///{tmp_path}/source.db", False)
    with TestClient(app) as c:
        db = app.state.db
        while job := worker.claim(db):
            worker.execute(db, job)
        yield c, db, directory


def test_backup_verify_restore_roundtrip(system, tmp_path):
    c, db, directory = system
    entry = backup.create_backup(engine=db)
    assert entry["status"] == "verified" and entry["kind"] == "sqlite"
    assert (directory / entry["name"]).is_file()
    manifest = json.loads((directory / "manifest.json").read_text())
    assert manifest["backups"][0]["sha256"] == entry["sha256"]
    verified = backup.verify_backup(entry["name"])
    assert verified["ok"] and verified["counts"]["runs"] == entry["counts"]["runs"]
    # Corrupting the archive is detected.
    tampered = directory / (entry["name"] + ".bad")
    tampered.write_bytes((directory / entry["name"]).read_bytes()[:-4] + b"xxxx")
    assert backup.verify_backup(tampered.name)["ok"] is False
    # Restore to an isolated new database and check data is intact.
    target = tmp_path / "restored.db"
    result = backup.restore_backup(entry["name"], f"sqlite:///{target}")
    assert result["ok"] and result["runs"] == entry["counts"]["runs"]
    conn = sqlite3.connect(target)
    assert conn.execute("SELECT count(*) FROM agents").fetchone()[0] >= 3
    conn.close()
    # Existing target requires confirmation.
    with pytest.raises(backup.BackupError):
        backup.restore_backup(entry["name"], f"sqlite:///{target}", confirm=False)
    assert backup.restore_backup(entry["name"], f"sqlite:///{target}", confirm=True)["ok"]


def test_backup_retention_prunes_old_archives(system, monkeypatch):
    c, db, directory = system
    entry = backup.create_backup(engine=db)
    assert (directory / entry["name"]).exists()
    future = now() + 31 * backup.DAY
    kept = backup.prune(directory, days=30, ts=future)
    assert entry["name"] not in kept and not (directory / entry["name"]).exists()


def test_backup_api_local_and_errors(tmp_path, monkeypatch):
    directory = tmp_path / "api-backups"
    monkeypatch.setenv("BACKUP_DIR", str(directory))
    app = create_app(f"sqlite:///{tmp_path}/api.db", False)
    with TestClient(app) as c:
        created = c.post("/v1/backups", headers={"Idempotency-Key": uid()})
        assert created.status_code == 201, created.text
        name = created.json()["name"]
        listing = c.get("/v1/backups").json()
        assert listing["backups"][0]["name"] == name
        verified = c.post(f"/v1/backups/{name}/verify", headers={"Idempotency-Key": uid()})
        assert verified.status_code == 200 and verified.json()["ok"]
        assert c.get("/v1/backups/missing").status_code == 404


def test_wal_archive_sync_and_prune(tmp_path, monkeypatch):
    source = tmp_path / "archive-source"
    source.mkdir()
    backups = tmp_path / "wal-backups"
    monkeypatch.delenv("WAL_ARCHIVE_DIR", raising=False)
    (source / "000000010000000000000001").write_bytes(b"segment-1")
    (source / "000000010000000000000001.partial").write_bytes(b"partial")
    (source / "00000002.history").write_text("history")
    (source / "notes.txt").write_text("ignore")
    first = backup.sync_wal_archive(source, backups)
    assert sorted(first["copied"]) == ["000000010000000000000001", "00000002.history"]
    wal_dir = backups / "wal"
    assert (wal_dir / "000000010000000000000001").read_bytes() == b"segment-1"
    assert not (wal_dir / "000000010000000000000001.partial").exists()
    assert not (wal_dir / "notes.txt").exists()
    second = backup.sync_wal_archive(source, backups)
    assert second["copied"] == [] and second["skipped"] == 2
    old = time.time() - 40 * 86400
    os.utime(wal_dir / "000000010000000000000001", (old, old))
    removed = backup.prune_wal(backups, days=30)
    assert "000000010000000000000001" in removed


def test_backup_snapshot_consistent_under_concurrent_writes(system, tmp_path):
    import sqlalchemy as sa
    from concurrent.futures import ThreadPoolExecutor
    from app.db import digest, enqueue, now as ts_now, query
    c, db, directory = system
    stop = False
    writer_engine = sa.create_engine(str(db.url), pool_pre_ping=True)

    def writer():
        nonlocal stop
        count = 0
        with writer_engine.begin() as conn:
            base = ts_now()
            query(conn, """INSERT INTO runs(id,agent_version,config,scenario,status,
                created_at,updated_at,workspace_id) VALUES(:id,'ai-v1','{}','normal',
                'SUCCEEDED',:ts,:ts,'default')""",
                id="concurrent-seed", ts=base)
        while not stop:
            count += 1
            run_id = f"writer-{count:04d}"
            with writer_engine.begin() as conn:
                query(conn, """INSERT INTO runs(id,agent_version,config,scenario,status,
                    created_at,updated_at,workspace_id) VALUES(:id,'ai-v1','{}','normal',
                    'SUCCEEDED',:ts,:ts,'default')""",
                    id=run_id, ts=ts_now() + count)
                query(conn, "INSERT INTO artifacts(run_id,body,sha256) VALUES(:id,:b,:s)",
                    id=run_id, b="body-" + run_id, s=digest("body-" + run_id))
                query(conn, """INSERT INTO approvals(run_id,fingerprint,expires,decision,reason,
                    decided_at) VALUES(:id,:fp,:exp,'approve','ok',:ts)""",
                    id=run_id, fp=digest(run_id), exp=ts_now() + backup.DAY, ts=ts_now())
                query(conn, """INSERT INTO actions(run_id,fingerprint,state,receipt,updated_at)
                    VALUES(:id,:fp,'CONFIRMED',:receipt,:ts)""",
                    id=run_id, fp=digest(run_id), receipt="receipt-" + run_id, ts=ts_now())
                query(conn, """INSERT INTO mock_inbox(run_id,fingerprint,receipt)
                    VALUES(:id,:fp,:receipt)""",
                    id=run_id, fp=digest(run_id), receipt="receipt-" + run_id)
            time.sleep(0.003)

    with ThreadPoolExecutor(2) as pool:
        writing = pool.submit(writer)
        entries = []
        for _ in range(6):
            entries.append(backup.create_backup(engine=db, directory=directory))
            time.sleep(0.002)
        stop = True
        writing.result()
    assert len(entries) >= 2
    for index, entry in enumerate(entries):
        target = tmp_path / f"restore-{index}.db"
        restored = backup.restore_backup(entry["name"], f"sqlite:///{target}",
                                         directory=directory)
        assert restored["ok"]
        assert restored["counts"] == entry["counts"]
        conn = sqlite3.connect(target)
        try:
            for row in conn.execute(
                    "SELECT id FROM runs WHERE id LIKE 'writer-%' ORDER BY id"):
                run_id = row[0]
                for table in ("artifacts", "approvals", "actions", "mock_inbox"):
                    assert conn.execute(
                        f"SELECT count(*) FROM {table} WHERE run_id=?", (run_id,)).fetchone()[0] == 1
                assert conn.execute(
                    "SELECT sha256 FROM artifacts WHERE run_id=?", (run_id,)).fetchone()[0] == digest(
                        "body-" + run_id)
        finally:
            conn.close()
    writer_engine.dispose()


def test_concurrent_backups_keep_every_manifest_entry(system):
    from concurrent.futures import ThreadPoolExecutor
    c, db, directory = system
    with ThreadPoolExecutor(max_workers=6) as pool:
        entries = list(pool.map(
            lambda _: backup.create_backup(engine=db, directory=directory), range(6)))
    names = {entry["name"] for entry in entries}
    assert len(names) == 6
    manifest = json.loads((directory / "manifest.json").read_text())
    assert names.issubset({item["name"] for item in manifest["backups"]})
    for entry in entries:
        assert (directory / entry["name"]).is_file()
        assert backup.verify_backup(entry["name"], directory)["ok"]


def test_corrupt_or_mismatched_backup_never_replaces_target(system, tmp_path):
    c, db, directory = system
    entry = backup.create_backup(engine=db, directory=directory)
    assert entry["readable"] and not entry["restore_verified"]
    target = tmp_path / "business.db"
    conn = sqlite3.connect(target)
    conn.execute("CREATE TABLE sentinel(value TEXT)")
    conn.execute("INSERT INTO sentinel VALUES ('original')")
    conn.commit()
    conn.close()
    # Corrupted archive rejected; target untouched.
    archive = directory / entry["name"]
    archive.write_bytes(archive.read_bytes()[:-4] + b"xxxx")
    assert backup.verify_backup(entry["name"], directory)["ok"] is False
    with pytest.raises(backup.BackupError):
        backup.restore_backup(entry["name"], f"sqlite:///{target}", confirm=True,
                              directory=directory)
    conn = sqlite3.connect(target)
    assert conn.execute("SELECT value FROM sentinel").fetchone()[0] == "original"
    conn.close()
    # A fresh backup whose manifest counts do not match the payload also fails
    # isolation verification before replacing the live target.
    fresh = backup.create_backup(engine=db, directory=directory)
    manifest = backup.load_manifest(directory)
    for item in manifest["backups"]:
        if item["name"] == fresh["name"]:
            item["counts"]["runs"] = int(item["counts"]["runs"]) + 99
    backup.save_manifest(manifest, directory)
    assert backup.verify_backup(fresh["name"], directory)["ok"] is False
    with pytest.raises(backup.BackupError):
        backup.restore_backup(fresh["name"], f"sqlite:///{target}", confirm=True,
                              directory=directory)
    conn = sqlite3.connect(target)
    assert conn.execute("SELECT value FROM sentinel").fetchone()[0] == "original"
    conn.close()
    # Successful restore marks restoration verification separately from readability.
    good = backup.create_backup(engine=db, directory=directory)
    assert backup.restore_backup(good["name"], f"sqlite:///{tmp_path}/good.db",
                                 directory=directory)["ok"]
    marked = next(item for item in backup.load_manifest(directory)["backups"]
                  if item["name"] == good["name"])
    assert marked["readable"] and marked["restore_verified"]
    assert marked["verification_level"] == "restore"


def test_wal_source_cleanup_preserves_recoverable_chain(tmp_path, monkeypatch):
    source = tmp_path / "archive-source"
    source.mkdir()
    backups = tmp_path / "wal-backups"
    monkeypatch.delenv("WAL_ARCHIVE_DIR", raising=False)
    # A retained base backup 10 days old keeps WAL from (and after) its start.
    base_time = now() - 10 * backup.DAY
    backup.save_manifest({"backups": [{
        "name": "base-old.pgbase.tar.gz", "kind": "postgresql-base",
        "created_at": base_time, "status": "verified"}], "last_error": None}, backups)
    history = source / "00000002.history"
    history.write_text("history")
    expired = source / "000000010000000000000001"
    expired.write_bytes(b"expired")
    kept = source / "000000010000000000000002"
    kept.write_bytes(b"kept")
    old = time.time() - 12 * 86400
    history_old = time.time() - 90 * 86400
    os.utime(history, (history_old, history_old))
    os.utime(expired, (old, old))
    first = backup.sync_wal_archive(source, backups)
    wal_dir = backups / "wal"
    # Expired segment is neither copied nor kept in source; history is copied
    # even when old and kept in both places so timeline replay still works.
    assert sorted(first["copied"]) == [
        "000000010000000000000002", "00000002.history"]
    assert sorted(first["cleaned"]) == ["000000010000000000000001"]
    assert not expired.exists() and not (wal_dir / expired.name).exists()
    assert kept.exists() and history.exists()
    assert (wal_dir / kept.name).read_bytes() == b"kept"
    assert (wal_dir / history.name).is_file()
    manifest = backup.load_manifest(backups)
    assert expired.name in manifest["wal_pruned"]
    # A later sync must not re-copy the retired segment or remove the chain.
    second = backup.sync_wal_archive(source, backups)
    assert second["copied"] == [] and second["cleaned"] == []
    assert kept.exists() and (wal_dir / kept.name).exists()
    assert history.exists() and (wal_dir / history.name).exists()


def test_backup_mirrors_manifest_and_archives_offsite(system, tmp_path, monkeypatch):
    c, db, directory = system
    offsite = tmp_path / "offsite"
    monkeypatch.setenv("OFFSITE_BACKUP_DIR", str(offsite))
    entry = backup.create_backup(engine=db)
    assert (offsite / entry["name"]).is_file()
    assert backup._sha256(offsite / entry["name"]) == entry["sha256"]
    remote_manifest = json.loads((offsite / "manifest.json").read_text())
    assert remote_manifest["backups"][0]["name"] == entry["name"]
    assert remote_manifest["backups"][0]["sha256"] == entry["sha256"]
    future = now() + 31 * backup.DAY
    backup.prune(directory, days=30, ts=future)
    assert not (offsite / entry["name"]).exists()
    assert json.loads((offsite / "manifest.json").read_text())["backups"] == []


def test_base_backup_prefers_primary_url(monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+psycopg2://agentos:secret@pgpool:5432/agentos")
    monkeypatch.setenv(
        "BASE_BACKUP_URL",
        "postgresql+psycopg2://agentos:secret@pg-0:5432/agentos")
    assert "pg-0" in backup.base_backup_url()
    assert backup._watch_postgres()
    monkeypatch.setenv("BASE_BACKUP_URL", "sqlite:///ignored.db")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert not backup._watch_postgres()


def test_ha_deployment_wal_and_backup_contract():
    import yaml
    config = yaml.safe_load(Path(__file__).resolve().parents[1].joinpath(
        "deploy/ha/compose.yaml").read_text())
    services = config["services"]
    for node in ("pg-0", "pg-1"):
        command = services[node]["environment"]["POSTGRESQL_ARCHIVE_COMMAND"]
        assert "%f.tmp" in command and "mv /wal-archive/%f.tmp /wal-archive/%f" in command
    wal = services["wal"]
    assert "wal-archive:/var/lib/agent-wal" in wal["volumes"]
    assert not any(v.endswith(":ro") for v in wal["volumes"])
    assert wal["environment"]["WAL_ARCHIVE_SOURCE"] == "/var/lib/agent-wal"
    api = services["api"]
    assert api["environment"]["MONITOR_FILE"] == "/var/lib/agent-monitor/state.json"
    assert api["environment"]["BACKUP_DIR"] == "/var/lib/agent-backup"
    assert "monitor-data:/var/lib/agent-monitor:ro" in api["volumes"]
    assert "backup-data:/var/lib/agent-backup" in api["volumes"]
    backup_env = services["backup"]["environment"]
    assert "@pg-0:5432" in backup_env["BASE_BACKUP_URL"]
    assert "/var/lib/agent-offsite" in backup_env["OFFSITE_BACKUP_DIR"]
    assert any("/var/lib/agent-offsite" in v for v in services["backup"]["volumes"])


def test_ha_api_replicas_read_same_backup_and_monitor_state(tmp_path, monkeypatch):
    directory = tmp_path / "shared-backups"
    monitor_file = tmp_path / "monitor.json"
    monkeypatch.setenv("BACKUP_DIR", str(directory))
    monkeypatch.setenv("MONITOR_FILE", str(monitor_file))
    url = f"sqlite:///{tmp_path}/shared.db"
    with TestClient(create_app(url, False)) as c1:
        monitor_file.write_text(json.dumps({
            "checked_at": now(), "alerts": {}, "started_at": now(),
            "acceptance": {"at": now(), "ok": True, "ms": 1}}))
        created = c1.post("/v1/backups", headers={"Idempotency-Key": uid()})
        assert created.status_code == 201, created.text
        backups1 = c1.get("/v1/backups").json()
        monitor1 = c1.get("/v1/monitor").json()
    with TestClient(create_app(url, False)) as c2:
        backups2 = c2.get("/v1/backups").json()
        monitor2 = c2.get("/v1/monitor").json()
        assert backups1["backups"] and backups2["backups"] == backups1["backups"]
        assert monitor1["status"] == monitor2["status"] == "live"
        assert monitor2["checked_at"] == monitor1["checked_at"]
        assert monitor2["alerts"] == monitor1["alerts"] == {}


def test_pitr_restore_builds_recovery_config(tmp_path):
    import tarfile
    directory = tmp_path / "backups"
    directory.mkdir()
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    (base_dir / "PG_VERSION").write_text("16")
    (base_dir / "postgresql.auto.conf").write_text("# existing\n")
    archive = directory / "base-test.pgbase.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(base_dir, arcname=".")
    manifest = {"backups": [{"name": archive.name, "kind": "postgresql-base",
                             "sha256": backup._sha256(archive), "size": archive.stat().st_size,
                             "created_at": now(), "status": "verified", "counts": {}}],
                "last_error": None}
    backup.save_manifest(manifest, directory)
    verified = backup.verify_backup(archive.name, directory)
    assert verified["ok"] and verified["entries"] >= 2
    target = tmp_path / "restored"
    with pytest.raises(backup.BackupError):
        backup.pitr_restore(archive.name, target, "2026-12-16T10:00:00Z",
                            directory=directory, confirm=False)
    result = backup.pitr_restore(
        archive.name, target, "2026-12-16T10:00:00Z", directory=directory,
        wal_dir="/var/lib/agent-backup/wal", confirm=True)
    assert result["ok"] and result["recovery_signal"]
    assert (target / "PG_VERSION").read_text() == "16"
    assert (target / "recovery.signal").exists()
    conf = (target / "postgresql.auto.conf").read_text()
    assert "restore_command = 'cp /var/lib/agent-backup/wal/%f %p'" in conf
    assert "recovery_target_time = '2026-12-16 10:00:00.000000+00:00'" in conf
    assert "recovery_target_action = 'promote'" in conf
    with pytest.raises(backup.BackupError):
        backup.pitr_restore(archive.name, target, "2026-12-16T10:00:00Z",
                            directory=directory, confirm=True)


def test_repeated_sync_recovers_from_bad_index_and_preserves_unknown(system, tmp_path, monkeypatch):
    _, db, local = system
    remote = tmp_path / "offsite"
    monkeypatch.setenv("OFFSITE_BACKUP_DIR", str(remote))
    entry = backup.create_backup(engine=db, directory=local)
    name = entry["name"]
    (local / name).unlink()
    (remote / "manifest.json").write_text("broken")
    unknown = remote / "backup-unknown.sqlite.gz"
    unknown.write_bytes(b"preserve for inspection")
    for _ in range(3):
        backup.sync_offsite(local)
        assert backup._sha256(remote / name) == entry["sha256"]
        assert backup._sha256(local / name) == entry["sha256"]
        assert unknown.read_bytes() == b"preserve for inspection"
    restored = tmp_path / "restored.db"
    assert backup.restore_backup(name, f"sqlite:///{restored}", directory=remote)["ok"]


def test_offsite_conflict_keeps_both_manifests(system, tmp_path, monkeypatch):
    _, db, local = system
    remote = tmp_path / "offsite"
    monkeypatch.setenv("OFFSITE_BACKUP_DIR", str(remote))
    entry = backup.create_backup(engine=db, directory=local)
    name = entry["name"]
    alternative = remote / name
    alternative.write_bytes(b"different copy")
    remote_sha = backup._sha256(alternative)
    manifest = backup.load_manifest(remote)
    manifest["backups"][0].update(sha256=remote_sha, size=alternative.stat().st_size)
    backup.save_manifest(manifest, remote)
    for _ in range(2):
        assert backup.sync_offsite(local)["conflicts"] == [name]
        assert backup.load_manifest(remote)["backups"][0]["sha256"] == remote_sha
        assert backup._sha256(alternative) == remote_sha
        assert backup._sha256(local / name) == entry["sha256"]
