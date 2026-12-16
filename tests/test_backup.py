import json
import sqlite3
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
