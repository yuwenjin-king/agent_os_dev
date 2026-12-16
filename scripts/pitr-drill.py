"""Real Docker PostgreSQL 16 WAL archive and point-in-time recovery drill.

Starts a temporary primary container with archive_mode=on, takes a physical
base backup through app.backup, changes data on both sides of a target time,
switches WAL, syncs the archive, runs pitr_restore, and starts a second
container from the restored data directory to verify row visibility.
"""
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from app import backup


def run(command, **kwargs):
    return subprocess.run(command, capture_output=True, text=True, **kwargs)


def wait_db(url, timeout=45):
    engine = create_engine(url)
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with engine.connect() as c:
                c.execute(text("SELECT 1"))
            return engine
        except OperationalError as exc:
            last = exc
            time.sleep(0.5)
    engine.dispose()
    raise RuntimeError(f"PostgreSQL not ready: {last}")


def mapped_port(container):
    result = run(["docker", "port", container, "5432/tcp"])
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError(result.stderr.strip() or "cannot resolve mapped port")
    return result.stdout.strip().splitlines()[0].rsplit(":", 1)[1]


def write_basebackup_shim(bin_dir, container):
    script = f'''#!/usr/bin/env python3
import os, subprocess, sys
from uuid import uuid4
args = sys.argv[1:]
pgdata = None
rest = []
i = 0
while i < len(args):
    if args[i] in ("--pgdata", "-D") and i + 1 < len(args):
        pgdata = args[i + 1]; i += 2; continue
    if args[i].startswith("--pgdata="):
        pgdata = args[i].split("=", 1)[1]; i += 1; continue
    if args[i] in ("--host", "-h") and i + 1 < len(args):
        rest += ["--host", "127.0.0.1"]; i += 2; continue
    if args[i] in ("--port", "-p") and i + 1 < len(args):
        rest += ["--port", "5432"]; i += 2; continue
    rest.append(args[i]); i += 1
if not pgdata:
    sys.exit("pgdata required")
remote = "/tmp/agentos-base-" + uuid4().hex
env = os.environ.copy()
base = ["docker", "exec", "-u", "postgres"]
if env.get("PGPASSWORD"):
    base += ["-e", "PGPASSWORD=" + env["PGPASSWORD"]]
cmd = base + [{container!r}, "pg_basebackup", "--pgdata", remote, *rest]
try:
    proc = subprocess.run(cmd)
    if proc.returncode:
        sys.exit(proc.returncode)
    os.makedirs(pgdata, exist_ok=True)
    cp = subprocess.run(["docker", "cp", {container!r} + ":" + remote + "/.", pgdata])
    sys.exit(cp.returncode)
finally:
    subprocess.run(["docker", "exec", "-u", "postgres", {container!r}, "rm", "-rf", remote],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
'''
    path = Path(bin_dir) / "pg_basebackup"
    path.write_text(script)
    path.chmod(0o755)
    return path


def main():
    repo = Path(__file__).resolve().parents[1]
    root = Path(os.getenv("PITR_DRILL_DIR") or (repo / "data" / "pitr-drill"))
    root.mkdir(parents=True, exist_ok=True)
    work = Path(os.path.join(root, "run-" + uuid4().hex[:8]))
    work.mkdir(parents=True)
    archive = work / "archive"
    archive.mkdir()
    os.chmod(archive, 0o777)
    backups = work / "backups"
    restored_dir = work / "restored"
    password = "pitr-" + secrets.token_hex(8)
    primary = "agentos-pitr-primary-" + uuid4().hex[:6]
    restored = "agentos-pitr-restore-" + uuid4().hex[:6]
    engines = []
    ok = False
    try:
        if not shutil.which("docker"):
            raise RuntimeError("需要 Docker 才能运行 PITR 演练")
        command = [
            "docker", "run", "-d", "--rm", "--name", primary,
            "-e", f"POSTGRES_PASSWORD={password}", "-e", "POSTGRES_USER=agentos",
            "-e", "POSTGRES_DB=agentos", "-p", "127.0.0.1::5432",
            "-v", f"{archive}:/var/lib/agent-wal",
            "postgres:16-alpine", "postgres", "-c", "wal_level=replica",
            "-c", "archive_mode=on", "-c", "archive_timeout=60",
            "-c", "archive_command=test ! -f /var/lib/agent-wal/%f && cp %p /var/lib/agent-wal/%f && chmod 0644 /var/lib/agent-wal/%f",
        ]
        started = run(command)
        if started.returncode != 0:
            raise RuntimeError("启动主库失败：" + started.stderr.strip())
        port = mapped_port(primary)
        url = f"postgresql+psycopg2://agentos:{password}@127.0.0.1:{port}/agentos"
        engine = wait_db(url)
        engines.append(engine)
        with engine.begin() as c:
            c.execute(text("CREATE TABLE marker(id INTEGER PRIMARY KEY, note TEXT NOT NULL)"))
            c.execute(text("INSERT INTO marker VALUES (1, 'before-base')"))
        bin_dir = work / "bin"
        bin_dir.mkdir()
        # Always bind pg_basebackup to this drill's primary container even when
        # the caller has an unrelated client shim or host binary on PATH.
        write_basebackup_shim(bin_dir, primary)
        os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
        base = backup.create_base_backup(url=url, directory=backups)
        if base["kind"] != "postgresql-base":
            raise RuntimeError("基础备份类型错误")
        with engine.begin() as c:
            c.execute(text("INSERT INTO marker VALUES (2, 'after-base-before-target')"))
        with engine.connect() as c:
            target_dt = c.execute(text("SELECT clock_timestamp()")).scalar()
        if target_dt.tzinfo is None:
            target_dt = target_dt.replace(tzinfo=timezone.utc)
        time.sleep(1.0)
        with engine.begin() as c:
            c.execute(text("INSERT INTO marker VALUES (3, 'after-target')"))
        with engine.connect() as c:
            current_segment = c.execute(text(
                "SELECT pg_walfile_name(pg_current_wal_lsn())")).scalar()
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
            c.execute(text("SELECT pg_switch_wal()"))
        deadline = time.time() + 20
        while time.time() < deadline and not (archive / current_segment).exists():
            time.sleep(0.2)
        if not (archive / current_segment).exists():
            raise RuntimeError("WAL 段未进入归档目录")
        synced = backup.sync_wal_archive(archive, backups)
        if not synced["copied"] and not synced["files"]:
            raise RuntimeError("WAL 归档同步为空")
        restored_result = backup.pitr_restore(
            base["name"], restored_dir, target_dt.isoformat(), directory=backups,
            wal_dir="/wal-archive", confirm=True)
        if not restored_result["ok"]:
            raise RuntimeError("PITR 恢复文件生成失败")
        restored_cmd = [
            "docker", "run", "-d", "--rm", "--name", restored,
            "-e", f"POSTGRES_PASSWORD={password}", "-e", "POSTGRES_USER=agentos",
            "-e", "POSTGRES_DB=agentos", "-p", "127.0.0.1::5432",
            "-v", f"{restored_dir}:/var/lib/postgresql/data",
            "-v", f"{backups / 'wal'}:/wal-archive:ro",
            "postgres:16-alpine",
        ]
        started_restore = run(restored_cmd)
        if started_restore.returncode != 0:
            raise RuntimeError("启动恢复实例失败：" + started_restore.stderr.strip())
        restore_port = mapped_port(restored)
        restore_url = f"postgresql+psycopg2://agentos:{password}@127.0.0.1:{restore_port}/agentos"
        restore_engine = wait_db(restore_url)
        engines.append(restore_engine)
        deadline = time.time() + 30
        rows = []
        while time.time() < deadline:
            try:
                with restore_engine.connect() as c:
                    in_recovery = c.execute(text("SELECT pg_is_in_recovery()")).scalar()
                    if not in_recovery:
                        rows = [list(r) for r in c.execute(text(
                            "SELECT id, note FROM marker ORDER BY id")).fetchall()]
                        if rows:
                            break
            except OperationalError:
                pass
            time.sleep(0.5)
        expected_ids = [1, 2]
        if [r[0] for r in rows] != expected_ids:
            raise RuntimeError(f"PITR 结果不符合目标时间：{rows}")
        result = {"ok": True, "base_backup": base["name"],
                  "base_wal_lsn": [base.get("wal_start_lsn"), base.get("wal_end_lsn")],
                  "target_time": restored_result["target_time"],
                  "wal_synced": len(synced["copied"]) or synced["files"],
                  "rows": rows, "restored_port": int(restore_port)}
        ok = True
        print(json.dumps(result, ensure_ascii=False))
        return 0
    finally:
        for engine in engines:
            engine.dispose()
        for name in (restored, primary):
            subprocess.run(["docker", "rm", "-f", name], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
        if ok and not os.getenv("PITR_DRILL_KEEP"):
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        raise SystemExit(1)
