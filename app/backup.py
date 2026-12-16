"""Automated database backups, integrity verification and restore drills.

SQLite snapshots use the native online backup API. PostgreSQL uses pg_dump
custom format and pg_restore. Every archive is gzip compressed and tracked by
SHA-256 in a manifest next to the backup files.
"""
import argparse
import gzip
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

log = logging.getLogger("agentos.backup")
DAY = 86_400_000
COUNT_TABLES = ["migrations", "agents", "runs", "steps", "artifacts", "schedules", "users"]


class BackupError(Exception):
    pass


def now_ms():
    return time.time_ns() // 1_000_000


def backup_dir(directory=None):
    path = Path(directory or os.getenv("BACKUP_DIR", "data/backups"))
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def keep_days():
    try:
        return max(1, int(os.getenv("BACKUP_KEEP_DAYS", "30")))
    except ValueError:
        return 30


def interval_seconds():
    try:
        return max(60, int(os.getenv("BACKUP_INTERVAL_SECONDS", "86400")))
    except ValueError:
        return 86400


def manifest_path(directory):
    return backup_dir(directory) / "manifest.json"


def load_manifest(directory=None):
    path = manifest_path(directory)
    try:
        data = json.loads(path.read_text())
        if isinstance(data, list):
            return {"backups": data, "last_error": None}
        if isinstance(data, dict) and isinstance(data.get("backups"), list):
            data.setdefault("last_error", None)
            return data
    except (OSError, ValueError, TypeError):
        pass
    return {"backups": [], "last_error": None}


def save_manifest(data, directory=None):
    path = manifest_path(directory)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    tmp.replace(path)


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _sqlite(path):
    conn = sqlite3.connect(path, timeout=10)
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


def _counts_sqlite(path):
    conn = _sqlite(path)
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in COUNT_TABLES if t in names}
    finally:
        conn.close()


def _postgres_args(url):
    if url.get_backend_name() != "postgresql":
        raise BackupError("仅支持 PostgreSQL 与 SQLite 数据库")
    host = url.host or "localhost"
    port = str(url.port or 5432)
    user = url.username or ""
    db = url.database or ""
    args = ["--host", host, "--port", port, "--dbname", db]
    if user:
        args += ["--username", user]
    env = dict(os.environ)
    if url.password:
        env["PGPASSWORD"] = str(url.password)
    return args, env


def _sqlite_archive(source, directory):
    tmpdir = tempfile.mkdtemp(prefix=".backup-", dir=directory)
    try:
        snapshot = str(Path(tmpdir) / "snapshot.db")
        source_conn = _sqlite(source)
        dest_conn = sqlite3.connect(snapshot)
        try:
            source_conn.backup(dest_conn)
        finally:
            dest_conn.close()
            source_conn.close()
        check = _sqlite(snapshot).execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise BackupError("SQLite 快照完整性校验失败")
        counts = _counts_sqlite(snapshot)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        name = f"backup-{stamp}-{uuid4().hex[:6]}.sqlite.gz"
        target = directory / name
        with open(snapshot, "rb") as src, gzip.open(target, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst)
        return name, counts, "sqlite"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _postgres_archive(url, directory):
    args, env = _postgres_args(url)
    tmpdir = tempfile.mkdtemp(prefix=".backup-", dir=directory)
    try:
        dump = Path(tmpdir) / "snapshot.dump"
        with open(dump, "wb") as fh:
            proc = subprocess.run(["pg_dump", "--format=custom", "--no-owner", "--no-privileges", *args],
                                  stdout=fh, stderr=subprocess.PIPE, env=env, timeout=3600)
        if proc.returncode != 0:
            message = proc.stderr.decode(errors="replace").strip().splitlines()
            raise BackupError("pg_dump 失败：" + (message[-1][:160] if message else "未知错误"))
        if not shutil.which("pg_restore"):
            raise BackupError("缺少 pg_restore，无法校验备份")
        verify = subprocess.run(["pg_restore", "--list", str(dump)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=300)
        if verify.returncode != 0:
            raise BackupError("pg_restore 无法读取备份文件")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        name = f"backup-{stamp}-{uuid4().hex[:6]}.dump.gz"
        target = directory / name
        with open(dump, "rb") as src, gzip.open(target, "wb", compresslevel=6) as dst:
            shutil.copyfileobj(src, dst)
        return name, {}, "postgresql"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def prune(directory=None, days=None, ts=None):
    directory = backup_dir(directory)
    ts = ts if ts is not None else now_ms()
    cutoff = ts - (days if days is not None else keep_days()) * DAY
    data = load_manifest(directory)
    kept = []
    for entry in data["backups"]:
        if entry.get("status") != "verified" or entry.get("created_at", 0) >= cutoff:
            kept.append(entry)
            continue
        path = directory / entry["name"]
        path.unlink(missing_ok=True)
    data["backups"] = kept
    save_manifest(data, directory)
    return [e["name"] for e in data["backups"]]


def create_backup(engine=None, url=None, directory=None, keep=None):
    directory = backup_dir(directory)
    source_url = engine.url if engine is not None else make_url(url or os.getenv("DATABASE_URL") or
                                                               f"sqlite:///{Path('data/agent.db').resolve()}")
    ts = now_ms()
    try:
        if source_url.get_backend_name() == "sqlite":
            source = source_url.database
            if not source or source == ":memory:" or not os.path.exists(source):
                raise BackupError("找不到 SQLite 数据库文件")
            name, counts, kind = _sqlite_archive(source, directory)
        else:
            name, counts, kind = _postgres_archive(source_url, directory)
        path = directory / name
        entry = {"name": name, "kind": kind, "sha256": _sha256(path), "size": path.stat().st_size,
                 "created_at": ts, "status": "verified", "database": source_url.database,
                 "counts": counts}
        data = load_manifest(directory)
        data["backups"] = [entry] + data["backups"]
        data["last_error"] = None
        save_manifest(data, directory)
    except Exception as exc:
        data = load_manifest(directory)
        data["last_error"] = {"at": ts, "message": str(exc)[:240]}
        save_manifest(data, directory)
        if isinstance(exc, BackupError):
            raise
        raise BackupError(str(exc)) from exc
    prune(directory, keep, ts)
    return entry


def _find_entry(directory, name):
    directory = backup_dir(directory)
    data = load_manifest(directory)
    for entry in data["backups"]:
        if entry["name"] == name:
            return entry
    candidate = directory / name
    if candidate.is_file():
        return {"name": name, "kind": "postgresql" if name.endswith(".dump.gz") else "sqlite"}
    raise BackupError("找不到备份记录")


def _decompress_verified(path, entry, tmpdir):
    digest = _sha256(path)
    if entry.get("sha256") and digest != entry["sha256"]:
        raise BackupError("备份摘要不匹配")
    output = Path(tmpdir) / ("backup.dump" if entry.get("kind") == "postgresql" else "backup.db")
    with gzip.open(path, "rb") as src, open(output, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return output


def verify_backup(name, directory=None):
    directory = backup_dir(directory)
    try:
        entry = _find_entry(directory, name)
        path = directory / name
        if not path.is_file():
            raise BackupError("备份文件不存在")
        with tempfile.TemporaryDirectory(prefix="verify-") as tmpdir:
            payload = _decompress_verified(path, entry, tmpdir)
            details = {}
            if entry.get("kind") == "postgresql":
                if not shutil.which("pg_restore"):
                    raise BackupError("缺少 pg_restore，无法校验")
                proc = subprocess.run(["pg_restore", "--list", str(payload)],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
                if proc.returncode != 0 or not proc.stdout.strip():
                    raise BackupError("pg_restore 无法读取备份")
                details["entries"] = len(proc.stdout.splitlines())
            else:
                conn = _sqlite(str(payload))
                try:
                    check = conn.execute("PRAGMA integrity_check").fetchone()[0]
                    if check != "ok":
                        raise BackupError("SQLite 完整性校验失败")
                    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    counts = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                              for t in COUNT_TABLES if t in names}
                    expected = entry.get("counts") or {}
                    for table, value in expected.items():
                        if counts.get(table) != value:
                            raise BackupError(f"表 {table} 行数与清单不符")
                    details["counts"] = counts
                finally:
                    conn.close()
        return {"ok": True, "name": name, "sha256": entry.get("sha256"),
                "created_at": entry.get("created_at"), "kind": entry.get("kind"), **details}
    except Exception as exc:
        return {"ok": False, "name": name, "error": str(exc)[:240]}


def restore_backup(name, target_url=None, confirm=False, directory=None):
    directory = backup_dir(directory)
    entry = _find_entry(directory, name)
    path = directory / name
    check = verify_backup(name, directory)
    if not check["ok"]:
        raise BackupError("备份校验失败：" + check["error"])
    with tempfile.TemporaryDirectory(prefix="restore-") as tmpdir:
        payload = _decompress_verified(path, entry, tmpdir)
        if entry.get("kind") == "postgresql":
            if not confirm:
                raise BackupError("恢复会覆盖目标数据库，请显式传入 --confirm")
            if not target_url:
                raise BackupError("PostgreSQL 恢复需要指定目标数据库 --target")
            url = make_url(target_url)
            args, env = _postgres_args(url)
            proc = subprocess.run(["pg_restore", "--clean", "--if-exists", "--no-owner",
                                   "--no-privileges", "--dbname", str(payload), *args],
                                  capture_output=True, env=env, timeout=3600)
            if proc.returncode != 0:
                message = proc.stderr.decode(errors="replace").strip().splitlines()
                raise BackupError("pg_restore 失败：" + (message[-1][:160] if message else "未知错误"))
            target_engine = create_engine(target_url)
            try:
                with target_engine.connect() as c:
                    runs = c.execute(text("SELECT count(*) FROM runs")).scalar()
            finally:
                target_engine.dispose()
            return {"ok": True, "name": name, "kind": "postgresql", "target": url.database,
                    "runs": runs, "verified": True}
        target_source = target_url or os.getenv("DATABASE_URL") or f"sqlite:///{Path('data/agent.db').resolve()}"
        target = make_url(target_source).database
        if not target or target == ":memory:":
            raise BackupError("无效的 SQLite 恢复目标")
        target_path = Path(target)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        exists = target_path.exists()
        if exists and not confirm:
            raise BackupError("目标数据库已存在，需传入 --confirm 覆盖")
        staged = target_path.with_suffix(target_path.suffix + ".restore")
        shutil.copyfile(payload, staged)
        conn = _sqlite(str(staged))
        try:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise BackupError("恢复文件完整性校验失败")
            counts = _counts_sqlite(str(staged))
        finally:
            conn.close()
        if exists:
            safety = target_path.with_suffix(target_path.suffix + f".before-restore-{int(time.time())}")
            shutil.copyfile(target_path, safety)
        os.replace(staged, target_path)
        for suffix in ("-wal", "-shm"):
            Path(str(target_path) + suffix).unlink(missing_ok=True)
        restored_engine = create_engine(f"sqlite:///{target_path}")
        try:
            with restored_engine.connect() as c:
                runs = c.execute(text("SELECT count(*) FROM runs")).scalar()
        finally:
            restored_engine.dispose()
        return {"ok": True, "name": name, "kind": "sqlite", "target": str(target_path),
                "runs": runs, "counts": counts, "verified": True}


def watch_forever():
    directory = backup_dir()
    log.info("备份进程启动，目录 %s，间隔 %s 秒，保留 %s 天",
             directory, interval_seconds(), keep_days())
    while True:
        while True:
            try:
                data = load_manifest(directory)
                verified = [e for e in data["backups"] if e.get("status") == "verified"]
                latest = verified[0]["created_at"] if verified else 0
                age = now_ms() - latest
                if age < interval_seconds() * 1000:
                    time.sleep(min(60, max(5, (interval_seconds() * 1000 - age) / 1000)))
                    continue
                entry = create_backup()
                log.info("备份完成 %s %s bytes", entry["name"], entry["size"])
                break
            except Exception as exc:
                log.error("备份失败：%s", exc)
                time.sleep(60)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Agent OS 数据库备份与恢复")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run")
    sub.add_parser("list")
    sub.add_parser("watch")
    verify = sub.add_parser("verify")
    verify.add_argument("name")
    restore = sub.add_parser("restore")
    restore.add_argument("name")
    restore.add_argument("--target", default=None)
    restore.add_argument("--confirm", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    try:
        if args.command == "watch":
            watch_forever()
            return 0
        if args.command == "run":
            print(json.dumps(create_backup(), ensure_ascii=False))
        elif args.command == "list":
            print(json.dumps(load_manifest(), ensure_ascii=False, indent=2))
        elif args.command == "verify":
            result = verify_backup(args.name)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["ok"] else 1
        elif args.command == "restore":
            print(json.dumps(restore_backup(args.name, args.target, args.confirm),
                             ensure_ascii=False))
    except BackupError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
