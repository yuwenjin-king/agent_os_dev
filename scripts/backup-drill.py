"""Isolated SQLite backup, verification and restore drill (standard project venv)."""
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import backup
from app.db import database, migrate


def main():
    with tempfile.TemporaryDirectory(prefix="agent-backup-drill-") as tmp:
        root = Path(tmp)
        source = root / "source.db"
        target = root / "restored.db"
        directory = root / "backups"
        engine = database(f"sqlite:///{source}")
        migrate(engine)
        with engine.begin() as c:
            c.exec_driver_sql("UPDATE runs SET status='CANCELLED'")
        engine.dispose()
        entry = backup.create_backup(url=f"sqlite:///{source}", directory=directory)
        verified = backup.verify_backup(entry["name"], directory)
        restored = backup.restore_backup(entry["name"], f"sqlite:///{target}", directory=directory)
        conn = sqlite3.connect(target)
        agents = conn.execute("SELECT count(*) FROM agents").fetchone()[0]
        runs = conn.execute("SELECT count(*) FROM runs").fetchone()[0]
        conn.close()
        ok = verified["ok"] and restored["ok"] and agents >= 3 and runs == entry["counts"]["runs"]
        print(json.dumps(dict(ok=ok, backup=entry["name"], sha256=entry["sha256"][:16],
                              counts=entry["counts"], agents=agents, runs=runs,
                              restored=restored["target"]), ensure_ascii=False))
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
