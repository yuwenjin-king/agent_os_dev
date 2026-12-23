"""Automated database backups, integrity verification and restore drills.

SQLite snapshots use the native online backup API. PostgreSQL uses pg_dump
custom format and pg_restore. Every archive is gzip compressed and tracked by
SHA-256 in a manifest next to the backup files.
"""
import argparse
import contextlib
import fcntl
import gzip
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

log = logging.getLogger("agentos.backup")
DAY = 86_400_000
COUNT_TABLES = [
    "migrations", "agents", "agent_versions", "runs", "steps", "artifacts",
    "schedules", "triggers", "users", "workspaces", "sessions", "audit_log",
    "approvals", "actions", "mock_inbox", "ledger", "commands", "requests",
    "controls", "tools", "tool_calls", "tool_approvals", "tool_charges",
    "cost_entries", "gateway_workers",
    "model_credentials", "model_calls", "model_breakers", "memory_documents",
    "memory_chunks", "research_library", "data_sources",
]
WAL_SEGMENT = re.compile(r"^[0-9A-F]{24}(?:\.[0-9A-F]+)?(?:\.backup)?$")
WAL_HISTORY = re.compile(r"^[0-9A-F]{8}\.history$")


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


def pitr_base_interval():
    try:
        return max(0, int(os.getenv("PITR_BASE_INTERVAL_SECONDS", "86400")))
    except ValueError:
        return 86400


def offsite_dir():
    """Optional second copy of the manifest and verified archives."""
    raw = (os.getenv("OFFSITE_BACKUP_DIR") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def base_backup_url():
    return ((os.getenv("BASE_BACKUP_URL") or "").strip()
            or (os.getenv("DATABASE_URL") or "").strip()
            or f"sqlite:///{Path('data/agent.db').resolve()}")


def manifest_path(directory):
    return backup_dir(directory) / "manifest.json"


def load_manifest(directory=None):
    return _read_manifest(backup_dir(directory))[0]


@contextlib.contextmanager
def manifest_lock(directory=None):
    directory = backup_dir(directory)
    path = directory / ".manifest.lock"
    with open(path, "a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _atomic_write_bytes(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex}.tmp")
    try:
        with open(tmp, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _atomic_copy(source, target, expected_sha):
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid4().hex}.tmp")
    try:
        with open(source, "rb") as src, open(tmp, "wb") as dst:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        if _sha256(tmp) != expected_sha:
            raise BackupError(f"复制过程中归档摘要变化，保留原副本 {target.name}")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def _manifest_payload(data):
    return json.dumps(data, ensure_ascii=False, indent=2).encode()


def _write_manifest(data, directory):
    path = manifest_path(directory)
    _atomic_write_bytes(path, _manifest_payload(data))


def _read_manifest(directory):
    """Return (data, parsed). parsed is False when missing or corrupt."""
    path = Path(directory) / "manifest.json"
    try:
        data = json.loads(path.read_text())
        if isinstance(data, list):
            data = {"backups": data}
        if (isinstance(data, dict) and isinstance(data.get("backups"), list)
                and all(isinstance(e, dict) and isinstance(e.get("name"), str)
                        and Path(e["name"]).name == e["name"] for e in data["backups"])
                and isinstance(data.get("pruned", []), list)
                and all(isinstance(name, str) for name in data.get("pruned", []))):
            data.setdefault("last_error", None)
            return data, True
    except (OSError, ValueError, TypeError):
        pass
    return {"backups": [], "last_error": None}, False


def save_manifest(data, directory=None):
    directory = backup_dir(directory)
    with manifest_lock(directory):
        _write_manifest(data, directory)


def update_manifest(directory, mutator, sync=True):
    """Read-modify-write the manifest under an exclusive file lock."""
    directory = backup_dir(directory)
    with manifest_lock(directory):
        data = load_manifest(directory)
        result = mutator(data)
        _write_manifest(data, directory)
    if sync:
        sync_offsite(directory)
    return result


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


def _postgres_counts(engine):
    with engine.connect() as c:
        names = {r[0] for r in c.execute(text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema=current_schema()"))}
        return {t: c.execute(text(f'SELECT count(*) FROM "{t}"')).scalar()
                for t in COUNT_TABLES if t in names}


def _postgres_value(url, sql):
    engine = create_engine(url)
    try:
        with engine.connect() as c:
            return c.execute(text(sql)).scalar()
    finally:
        engine.dispose()


def _postgres_archive(url, directory):
    """Export and count from one exported REPEATABLE READ snapshot."""
    import psycopg2
    args, env = _postgres_args(url)
    tmpdir = tempfile.mkdtemp(prefix=".backup-", dir=directory)
    conn = None
    try:
        conn = psycopg2.connect(
            host=url.host or "localhost", port=url.port or 5432,
            user=url.username or None, password=url.password or None,
            dbname=url.database)
        conn.set_session(isolation_level="REPEATABLE READ", readonly=True, autocommit=False)
        with conn.cursor() as cur:
            cur.execute("SELECT pg_export_snapshot()")
            snapshot = cur.fetchone()[0]
        dump = Path(tmpdir) / "snapshot.dump"
        with open(dump, "wb") as fh:
            proc = subprocess.run(
                ["pg_dump", "--format=custom", "--no-owner", "--no-privileges",
                 f"--snapshot={snapshot}", *args],
                stdout=fh, stderr=subprocess.PIPE, env=env, timeout=3600)
        if proc.returncode != 0:
            message = proc.stderr.decode(errors="replace").strip().splitlines()
            raise BackupError("pg_dump 失败：" + (message[-1][:160] if message else "未知错误"))
        # Counts are read from the same exported snapshot as the dump.
        with conn.cursor() as cur:
            cur.execute("""SELECT table_name FROM information_schema.tables
                WHERE table_schema=current_schema()""")
            names = {row[0] for row in cur.fetchall()}
            counts = {}
            for table in COUNT_TABLES:
                if table in names:
                    cur.execute(f'SELECT count(*) FROM "{table}"')
                    counts[table] = cur.fetchone()[0]
        conn.rollback()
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
        return name, counts, "postgresql"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        shutil.rmtree(tmpdir, ignore_errors=True)


BACKUP_ARCHIVE_NAME = re.compile(
    r"^(?:backup|base)-.+\.(?:sqlite\.gz|dump\.gz|pgbase\.tar\.gz)$")


def _entry_valid(directory, entry, require_sha=True):
    name = entry.get("name")
    if not name or Path(name).name != name:
        return False
    path = Path(directory) / name
    if not path.is_file():
        return False
    if entry.get("size") is not None and path.stat().st_size != entry["size"]:
        return False
    sha = entry.get("sha256")
    if require_sha and not sha:
        return False
    if sha and _sha256(path) != sha:
        return False
    return True


def sync_offsite(directory=None):
    """Reconcile verified archives and manifests with OFFSITE_BACKUP_DIR.

    Corrupt, missing or mismatched entries never overwrite a valid archive on
    the other side. Valid remote-only archives are copied back to local, and
    tombstones recorded by ``prune`` are the only way an offsite archive is
    retired. An unreadable offsite manifest never deletes unknown archives.
    """
    directory = backup_dir(directory)
    offsite = offsite_dir()
    if offsite is None or offsite.resolve() == directory.resolve():
        return None
    copied, repaired, removed, conflicts, errors = [], [], [], [], []
    with manifest_lock(directory), manifest_lock(offsite):
        local, local_parsed = _read_manifest(directory)
        remote, remote_parsed = _read_manifest(offsite)
        retired = set(local.get("pruned", [])) if local_parsed else set()

        def index(manifest):
            return {e["name"]: e for e in manifest["backups"]
                    if isinstance(e, dict) and e.get("status") == "verified"
                    and isinstance(e.get("name"), str)
                    and BACKUP_ARCHIVE_NAME.fullmatch(e["name"])
                    and Path(e["name"]).name == e["name"]}

        left, right = index(local), index(remote)
        # Use a surviving manifest to reconstruct missing metadata, but never
        # invent a checksum from a possibly damaged archive.
        for name in sorted(left.keys() | right.keys()):
            if name in retired:
                continue
            a = left.get(name) or right[name]
            b = right.get(name) or left[name]
            good_local = _entry_valid(directory, a)
            good_remote = _entry_valid(offsite, b)
            if good_local and good_remote:
                if a["sha256"] != b["sha256"]:
                    conflicts.append(name)
                    errors.append(f"两侧归档摘要冲突，保留各自的清单与文件 {name}")
                    continue
                left[name] = right[name] = a
            elif good_local:
                if (offsite / name).exists() and name not in right:
                    errors.append(f"异地副本没有可信清单，保留待核对 {name}")
                    continue
                _atomic_copy(directory / name, offsite / name, a["sha256"])
                right[name] = left[name] = a
                copied.append(name)
            elif good_remote:
                if (directory / name).exists() and name not in left:
                    errors.append(f"本地副本没有可信清单，保留待核对 {name}")
                    continue
                _atomic_copy(offsite / name, directory / name, b["sha256"])
                left[name] = right[name] = b
                repaired.append(name)
            else:
                errors.append(f"无可验证副本，保留记录待核对 {name}")

        # Only prune() can authorize deletion. An empty or rebuilt index is
        # never evidence of expiration, even after repeated syncs.
        for name in sorted(retired):
            if (name in left or not BACKUP_ARCHIVE_NAME.fullmatch(name)
                    or Path(name).name != name):
                continue
            right.pop(name, None)
            if (offsite / name).is_file():
                (offsite / name).unlink()
                removed.append(name)

        for folder, data, entries, parsed in (
                (directory, local, left, local_parsed), (offsite, remote, right, remote_parsed)):
            unknown = [f.name for f in folder.iterdir() if BACKUP_ARCHIVE_NAME.fullmatch(f.name)
                       and f.name not in entries and f.name not in retired]
            if unknown:
                errors.append(f"存在未登记的归档，保留待核对 {unknown[0]}")
            path = manifest_path(folder)
            if not parsed and path.exists():
                # Keep the original for recovery rather than overwriting it.
                os.replace(path, folder / f"manifest-unreadable-{uuid4().hex}.json")
            others = [e for e in data["backups"] if e.get("status") != "verified"]
            data["backups"] = sorted(entries.values(),
                key=lambda e: (e.get("created_at", 0), e["name"]), reverse=True) + others
        if errors:
            local["last_error"] = {"at": now_ms(), "message": errors[-1][:240]}
        remote["pruned"] = local.get("pruned", [])
        remote["last_error"] = local.get("last_error")
        _write_manifest(local, directory)
        _write_manifest(remote, offsite)
    return {"directory": str(offsite), "copied": copied, "repaired": repaired,
            "removed": removed, "conflicts": conflicts, "errors": errors}


def prune(directory=None, days=None, ts=None):
    directory = backup_dir(directory)
    ts = ts if ts is not None else now_ms()
    cutoff = ts - (days if days is not None else keep_days()) * DAY
    removed_files = []
    with manifest_lock(directory):
        data = load_manifest(directory)
        kept = []
        tombstones = list(data.get("pruned", []) or [])
        for entry in data["backups"]:
            if entry.get("status") != "verified" or entry.get("created_at", 0) >= cutoff:
                kept.append(entry)
                continue
            removed_files.append(entry["name"])
            if entry["name"] not in tombstones:
                tombstones.append(entry["name"])
        data["backups"] = kept
        data["pruned"] = tombstones[-5000:]
        _write_manifest(data, directory)
    for name in removed_files:
        (directory / name).unlink(missing_ok=True)
    prune_wal(directory, days if days is not None else keep_days(), ts)
    sync_offsite(directory)
    return [e["name"] for e in kept]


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
                 "counts": counts, "readable": True,
                 "restore_verified": False, "verification_level": "readable"}

        def add(data):
            data["backups"] = [entry] + [e for e in data["backups"] if e["name"] != name]
            data["last_error"] = None

        update_manifest(directory, add)
    except Exception as exc:
        def failed(data):
            data["last_error"] = {"at": ts, "message": str(exc)[:240]}

        update_manifest(directory, failed)
        if isinstance(exc, BackupError):
            raise
        raise BackupError(str(exc)) from exc
    prune(directory, keep, ts)
    return entry


def _find_entry(directory, name):
    if not name or Path(name).name != name:
        raise BackupError("无效的备份名称")
    directory = backup_dir(directory)
    data = load_manifest(directory)
    for entry in data["backups"]:
        if entry["name"] == name:
            return entry
    candidate = directory / name
    if candidate.is_file():
        if name.endswith(".pgbase.tar.gz"):
            kind = "postgresql-base"
        elif name.endswith(".dump.gz"):
            kind = "postgresql"
        else:
            kind = "sqlite"
        return {"name": name, "kind": kind}
    raise BackupError("找不到备份记录")


def _backup_source(directory, source):
    if source == "offsite":
        offsite = offsite_dir()
        if offsite is None:
            raise BackupError("未配置 OFFSITE_BACKUP_DIR")
        return offsite, "offsite"
    if source not in (None, "", "local"):
        raise BackupError("备份来源只能是 local 或 offsite")
    return backup_dir(directory), "local"


def _decompress_verified(path, entry, tmpdir):
    digest = _sha256(path)
    if entry.get("sha256") and digest != entry["sha256"]:
        raise BackupError("备份摘要不匹配")
    kind = entry.get("kind")
    if kind == "postgresql":
        filename = "backup.dump"
    elif kind == "postgresql-base":
        filename = "backup.pgbase.tar"
    else:
        filename = "backup.db"
    output = Path(tmpdir) / filename
    with gzip.open(path, "rb") as src, open(output, "wb") as dst:
        shutil.copyfileobj(src, dst)
    return output


def verify_backup(name, directory=None, source=None, target_url=None):
    try:
        directory, source_name = _backup_source(directory, source)
        entry = _find_entry(directory, name)
        path = directory / name
        if not path.is_file():
            raise BackupError("备份文件不存在")
        restore_verified = False
        with tempfile.TemporaryDirectory(prefix="verify-") as tmpdir:
            payload = _decompress_verified(path, entry, tmpdir)
            details = {}
            if entry.get("kind") == "postgresql-base":
                with tarfile.open(payload, "r:") as tar:
                    names = tar.getnames()
                    if not any(Path(name).name == "PG_VERSION" for name in names):
                        raise BackupError("基础备份缺少 PG_VERSION")
                    details["entries"] = len(names)
            elif entry.get("kind") == "postgresql":
                if not shutil.which("pg_restore"):
                    raise BackupError("缺少 pg_restore，无法校验")
                proc = subprocess.run(["pg_restore", "--list", str(payload)],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
                if proc.returncode != 0 or not proc.stdout.strip():
                    raise BackupError("pg_restore 无法读取备份")
                details["entries"] = len(proc.stdout.splitlines())
                verify_url = target_url or os.getenv("BACKUP_VERIFY_URL")
                if verify_url:
                    temp_name = "agentos_verify_" + uuid4().hex[:12]
                    details["counts"] = _verify_postgres_payload(
                        payload, verify_url, entry.get("counts") or {}, temp_name)
                    restore_verified = True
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
                    restore_verified = True
                finally:
                    conn.close()
        return {"ok": True, "name": name, "sha256": entry.get("sha256"),
                "created_at": entry.get("created_at"), "kind": entry.get("kind"),
                "source": source_name, "readable": True,
                "restore_verified": restore_verified,
                "verification_level": "restore" if restore_verified else "readable",
                **details}
    except Exception as exc:
        return {"ok": False, "name": name, "error": str(exc)[:240],
                "readable": False, "restore_verified": False}


def _verify_postgres_payload(payload, target_url, expected, tmp_name):
    """Restore into an isolated database and verify counts before touching target."""
    url = make_url(target_url)
    maintenance = "postgres" if url.database != "postgres" else "template1"
    admin_url = url.set(database=maintenance)
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    temp_engine = None
    created = False
    try:
        with admin.connect() as c:
            c.execute(text(f'CREATE DATABASE "{tmp_name}"'))
        created = True
        temp_url = url.set(database=tmp_name)
        args, env = _postgres_args(temp_url)
        proc = subprocess.run(
            ["pg_restore", "--no-owner", "--no-privileges", "--exit-on-error",
             *args, str(payload)],
            capture_output=True, env=env, timeout=3600)
        if proc.returncode != 0:
            message = [line for line in proc.stderr.decode(errors="replace").splitlines()
                       if line.strip()]
            raise BackupError("隔离库恢复失败：" + (message[-1][:240] if message else "未知错误"))
        temp_engine = create_engine(temp_url)
        counts = _postgres_counts(temp_engine)
        for table, value in (expected or {}).items():
            if counts.get(table) != value:
                raise BackupError(f"隔离恢复表 {table} 行数与快照不符")
        return counts
    finally:
        if temp_engine is not None:
            temp_engine.dispose()
        if created:
            try:
                with admin.connect() as c:
                    c.execute(text("""SELECT pg_terminate_backend(pid)
                        FROM pg_stat_activity WHERE datname=:d AND pid <> pg_backend_pid()"""),
                              {"d": tmp_name})
                    c.execute(text(f'DROP DATABASE IF EXISTS "{tmp_name}"'))
            except Exception:
                log.warning("无法清理隔离验证库 %s", tmp_name)
        admin.dispose()


def restore_backup(name, target_url=None, confirm=False, directory=None):
    directory = backup_dir(directory)
    entry = _find_entry(directory, name)
    if entry.get("kind") == "postgresql-base":
        raise BackupError("PostgreSQL 基础备份请使用 pitr-restore 进行时间点恢复")
    path = directory / name
    check = verify_backup(name, directory)
    if not check["ok"]:
        raise BackupError("备份校验失败：" + check["error"])
    with tempfile.TemporaryDirectory(prefix="restore-") as tmpdir:
        payload = _decompress_verified(path, entry, tmpdir)
        expected = entry.get("counts") or {}
        if entry.get("kind") == "postgresql":
            if not confirm:
                raise BackupError("恢复会覆盖目标数据库，请显式传入 --confirm")
            if not target_url:
                raise BackupError("PostgreSQL 恢复需要指定目标数据库 --target")
            url = make_url(target_url)
            temp_name = "agentos_verify_" + uuid4().hex[:12]
            _verify_postgres_payload(payload, target_url, expected, temp_name)
            args, env = _postgres_args(url)
            proc = subprocess.run(["pg_restore", "--clean", "--if-exists", "--no-owner",
                                   "--no-privileges", "--single-transaction", *args, str(payload)],
                                  capture_output=True, env=env, timeout=3600)
            if proc.returncode != 0:
                message = [line for line in proc.stderr.decode(errors="replace").splitlines()
                           if line.strip()]
                raise BackupError("pg_restore 失败：" + (message[-1][:240] if message else "未知错误"))
            target_engine = create_engine(target_url)
            try:
                counts = _postgres_counts(target_engine)
            finally:
                target_engine.dispose()
            for table, value in expected.items():
                if counts.get(table) != value:
                    raise BackupError(f"恢复后表 {table} 行数与清单不符")
            runs = counts.get("runs")

            def mark(data):
                for item in data["backups"]:
                    if item.get("name") == name:
                        item["restore_verified"] = True
                        item["verification_level"] = "restore"
                        item["last_restored_at"] = now_ms()
            update_manifest(directory, mark)
            return {"ok": True, "name": name, "kind": "postgresql", "target": url.database,
                    "runs": runs, "counts": counts, "verified": True,
                    "restore_verified": True}
        target_source = target_url or os.getenv("DATABASE_URL") or f"sqlite:///{Path('data/agent.db').resolve()}"
        target = make_url(target_source).database
        if not target or target == ":memory:":
            raise BackupError("无效的 SQLite 恢复目标")
        target_path = Path(target)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        exists = target_path.exists()
        if exists and not confirm:
            raise BackupError("目标数据库已存在，需传入 --confirm 覆盖")
        staged = target_path.with_name(target_path.name + f".restore-{uuid4().hex[:8]}")
        try:
            shutil.copyfile(payload, staged)
            conn = _sqlite(str(staged))
            try:
                if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise BackupError("恢复文件完整性校验失败")
                counts = _counts_sqlite(str(staged))
            finally:
                conn.close()
            for table, value in expected.items():
                if counts.get(table) != value:
                    raise BackupError(f"恢复前隔离核对表 {table} 行数与快照不符")
            if exists:
                safety = target_path.with_suffix(
                    target_path.suffix + f".before-restore-{int(time.time())}")
                shutil.copyfile(target_path, safety)
            os.replace(staged, target_path)
        finally:
            if staged.exists():
                staged.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            Path(str(target_path) + suffix).unlink(missing_ok=True)
        restored_engine = create_engine(f"sqlite:///{target_path}")
        try:
            with restored_engine.connect() as c:
                runs = c.execute(text("SELECT count(*) FROM runs")).scalar()
        finally:
            restored_engine.dispose()

        def mark(data):
            for item in data["backups"]:
                if item.get("name") == name:
                    item["restore_verified"] = True
                    item["verification_level"] = "restore"
                    item["last_restored_at"] = now_ms()
        update_manifest(directory, mark)
        return {"ok": True, "name": name, "kind": "sqlite", "target": str(target_path),
                "runs": runs, "counts": counts, "verified": True,
                "restore_verified": True}


def is_wal_file(name):
    if name.endswith(".partial") or name.endswith(".tmp"):
        return False
    return bool(WAL_SEGMENT.fullmatch(name) or WAL_HISTORY.fullmatch(name))


def wal_out_dir(directory=None):
    configured = os.getenv("WAL_ARCHIVE_DIR", "").strip()
    path = Path(configured) if configured else (backup_dir(directory) / "wal")
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _wal_threshold(data, days, ts):
    cutoff = ts - days * DAY
    bases = [e for e in data.get("backups", [])
             if e.get("kind") == "postgresql-base" and e.get("status") == "verified"]
    if bases:
        # Keep every WAL segment that could replay from the oldest retained base backup.
        return min(e.get("created_at", cutoff) for e in bases) - 3_600_000
    return cutoff


def sync_wal_archive(source=None, directory=None):
    source = Path(source or os.getenv("WAL_ARCHIVE_SOURCE", "/var/lib/agent-wal"))
    destination = wal_out_dir(directory)
    if not source.is_dir():
        raise BackupError("WAL 归档目录不存在：" + str(source))
    data = load_manifest(directory)
    pruned = set(data.get("wal_pruned", {}))
    threshold = _wal_threshold(data, keep_days(), now_ms())
    copied, skipped = [], 0
    for entry in sorted(source.iterdir()):
        if not entry.is_file() or not is_wal_file(entry.name):
            continue
        history = bool(WAL_HISTORY.fullmatch(entry.name))
        if entry.name in pruned and not history:
            # Already retired after retention; never re-copy an expired segment.
            skipped += 1
            continue
        stat = entry.stat()
        if not history and stat.st_mtime * 1000 < threshold:
            skipped += 1
            continue
        target = destination / entry.name
        if target.is_file() and target.stat().st_size == stat.st_size:
            skipped += 1
            continue
        # A WAL segment name is immutable. Publish through a unique temp file so
        # concurrent syncers never expose partial data or collide on temp names.
        staged = destination / f".{entry.name}.{uuid4().hex}.tmp"
        try:
            shutil.copy2(entry, staged)
            if staged.stat().st_size != stat.st_size:
                raise BackupError("WAL 段同步大小不一致：" + entry.name)
            os.replace(staged, target)
        finally:
            staged.unlink(missing_ok=True)
        copied.append(entry.name)
    prune_wal(directory)
    cleaned = _clean_wal_source(source, destination, directory)
    return {"ok": True, "source": str(source), "directory": str(destination),
            "copied": copied, "skipped": skipped, "cleaned": cleaned,
            "files": len([p for p in destination.iterdir()
                          if p.is_file() and is_wal_file(p.name)])}


def _clean_wal_source(source, destination, directory):
    """Retire expired/retired segments from the source archive directory.

    A source segment is removed only when it is already recorded as retired
    (``wal_pruned``) or predates the retention threshold derived from the
    oldest retained base backup.  Timeline history files are always kept so a
    recoverable WAL chain is never broken.
    """
    if source.resolve() == destination.resolve():
        return []
    data = load_manifest(directory)
    threshold = _wal_threshold(data, keep_days(), now_ms())
    retired = set(data.get("wal_pruned", {}))
    cleaned, newly_pruned = [], []
    for entry in sorted(source.iterdir()):
        if not entry.is_file():
            continue
        if WAL_HISTORY.fullmatch(entry.name):
            continue
        if not WAL_SEGMENT.fullmatch(entry.name):
            continue
        if entry.name in retired:
            entry.unlink(missing_ok=True)
            cleaned.append(entry.name)
            continue
        try:
            age_ms = entry.stat().st_mtime * 1000
        except FileNotFoundError:
            continue
        if age_ms < threshold:
            entry.unlink(missing_ok=True)
            cleaned.append(entry.name)
            newly_pruned.append(entry.name)
    if newly_pruned:
        stamp = now_ms()

        def mark(manifest):
            pruned = manifest.setdefault("wal_pruned", {})
            for name in newly_pruned:
                pruned[name] = stamp
        update_manifest(directory, mark)
    return cleaned


def prune_wal(directory=None, days=None, ts=None):
    try:
        destination = wal_out_dir(directory)
    except OSError:
        return []
    days = days if days is not None else keep_days()
    ts = ts if ts is not None else now_ms()
    removed = []
    with manifest_lock(directory):
        data = load_manifest(directory)
        threshold = _wal_threshold(data, days, ts)
        pruned = data.setdefault("wal_pruned", {})
        for entry in sorted(destination.iterdir()):
            if not entry.is_file() or not is_wal_file(entry.name):
                continue
            if WAL_HISTORY.fullmatch(entry.name):
                # Timeline history is tiny and may be required to replay a chain.
                continue
            age_ms = entry.stat().st_mtime * 1000
            if age_ms < threshold or entry.name in pruned:
                entry.unlink(missing_ok=True)
                pruned[entry.name] = ts
                removed.append(entry.name)
        _write_manifest(data, directory)
    return removed


def create_base_backup(engine=None, url=None, directory=None, keep=None):
    directory = backup_dir(directory)
    # Physical base backups must use a direct primary connection
    # (BASE_BACKUP_URL), never the pgpool load balancer.
    source_url = engine.url if engine is not None else make_url(url or base_backup_url())
    if source_url.get_backend_name() != "postgresql":
        raise BackupError("物理基础备份仅支持 PostgreSQL")
    if not shutil.which("pg_basebackup"):
        raise BackupError("缺少 pg_basebackup，无法创建基础备份")
    args, env = _postgres_args(source_url)
    # pg_basebackup treats --dbname as a libpq connection string, unlike pg_dump.
    base_args = []
    index = 0
    while index < len(args):
        if args[index] == "--dbname" and index + 1 < len(args):
            database = args[index + 1].replace("\\", "\\\\").replace("'", "\\'")
            base_args.append(f"--dbname=dbname='{database}'")
            index += 2
            continue
        base_args.append(args[index])
        index += 1
    ts = now_ms()
    tmpdir = tempfile.mkdtemp(prefix=".base-", dir=directory)
    try:
        start_lsn = _postgres_value(source_url, "SELECT pg_current_wal_lsn()::text")
        data_dir = Path(tmpdir) / "base"
        proc = subprocess.run(
            ["pg_basebackup", "--pgdata", str(data_dir), "--format=plain",
             "--wal-method=stream", "--checkpoint=fast", "--no-password", *base_args],
            capture_output=True, env=env, timeout=3600)
        if proc.returncode != 0:
            message = [line for line in proc.stderr.decode(errors="replace").splitlines()
                       if line.strip()]
            raise BackupError("pg_basebackup 失败：" + (message[-1][:240] if message else "未知错误"))
        end_lsn = _postgres_value(source_url, "SELECT pg_current_wal_lsn()::text")
        source_engine = create_engine(source_url)
        try:
            counts = _postgres_counts(source_engine)
        finally:
            source_engine.dispose()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        name = f"base-{stamp}-{uuid4().hex[:6]}.pgbase.tar.gz"
        target = directory / name
        with tarfile.open(target, "w:gz") as tar:
            tar.add(data_dir, arcname=".")
        entry = {"name": name, "kind": "postgresql-base", "sha256": _sha256(target),
                 "size": target.stat().st_size, "created_at": ts, "status": "verified",
                 "database": source_url.database, "counts": counts,
                 "readable": True, "restore_verified": False,
                 "verification_level": "readable",
                 "wal_start_lsn": start_lsn, "wal_end_lsn": end_lsn}

        def add(data):
            data["backups"] = [entry] + [e for e in data["backups"] if e["name"] != name]
            data["last_error"] = None
        update_manifest(directory, add)
    except Exception as exc:
        def failed(data):
            data["last_error"] = {"at": ts, "message": str(exc)[:240]}
        update_manifest(directory, failed)
        if isinstance(exc, BackupError):
            raise
        raise BackupError(str(exc)) from exc
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    prune(directory, keep, ts)
    return entry


def _conf_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def pitr_restore(name, target_dir, target_time, directory=None, wal_dir=None,
                 confirm=False, uid=None, gid=None):
    directory = backup_dir(directory)
    entry = _find_entry(directory, name)
    if entry.get("kind") != "postgresql-base":
        raise BackupError("时间点恢复需要 PostgreSQL 基础备份")
    if not confirm:
        raise BackupError("时间点恢复会创建恢复实例，请显式传入 --confirm")
    target_path = Path(target_dir)
    if target_path.exists() and any(target_path.iterdir()):
        raise BackupError("PITR 目标目录必须为空")
    target_path.mkdir(parents=True, exist_ok=True)
    try:
        parsed = datetime.fromisoformat(target_time.strip().replace("Z", "+00:00"))
    except ValueError:
        raise BackupError("无效的恢复时间，请使用 ISO 8601 格式")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    target_iso = parsed.isoformat(sep=" ", timespec="microseconds")
    path = directory / name
    if not path.is_file():
        raise BackupError("备份文件不存在")
    wal_path = Path(wal_dir) if wal_dir else wal_out_dir(directory)
    with tempfile.TemporaryDirectory(prefix="pitr-") as tmpdir:
        payload = _decompress_verified(path, entry, tmpdir)
        with tarfile.open(payload, "r:") as tar:
            members = tar.getmembers()
            for member in members:
                item = Path(member.name)
                if item.is_absolute() or ".." in item.parts:
                    raise BackupError("基础备份包含非法路径")
            try:
                tar.extractall(target_path, members=members, filter="data")
            except TypeError:
                tar.extractall(target_path, members=members)
    command = f"cp {shlex.quote(str(wal_path))}/%f %p"
    auto_conf = target_path / "postgresql.auto.conf"
    existing = auto_conf.read_text() if auto_conf.exists() else ""
    lines = [
        "",
        f"# Agent OS PITR restore of {name}",
        f"restore_command = {_conf_quote(command)}",
        f"recovery_target_time = {_conf_quote(target_iso)}",
        "recovery_target_inclusive = on",
        "recovery_target_action = 'promote'",
        "",
    ]
    auto_conf.write_text(existing.rstrip() + "\n" + "\n".join(lines))
    (target_path / "recovery.signal").write_text("")
    if uid is not None or gid is not None:
        if os.geteuid() != 0:
            raise BackupError("仅 root 可调整恢复目录所有者")
        uid_v = int(uid) if uid is not None else -1
        gid_v = int(gid) if gid is not None else -1
        os.chown(target_path, uid_v, gid_v)
        for root, dirs, files in os.walk(target_path):
            for item in dirs + files:
                os.lchown(os.path.join(root, item), uid_v, gid_v)
        os.chmod(target_path, 0o700)
    return {"ok": True, "name": name, "kind": "postgresql-base",
            "target_dir": str(target_path), "target_time": target_iso,
            "wal_dir": str(wal_path), "base_time": entry.get("created_at"),
            "recovery_signal": True, "confirmed": True}


def pitr_base_due(directory):
    interval = pitr_base_interval()
    if interval <= 0:
        return False
    data = load_manifest(directory)
    bases = [e for e in data["backups"]
             if e.get("kind") == "postgresql-base" and e.get("status") == "verified"]
    return not bases or now_ms() - bases[0]["created_at"] >= interval * 1000


def wal_watch_forever():
    directory = backup_dir()
    source = os.getenv("WAL_ARCHIVE_SOURCE", "/var/lib/agent-wal")
    log.info("WAL 归档同步启动，源 %s，目标 %s", source, wal_out_dir(directory))
    while True:
        try:
            result = sync_wal_archive(source, directory)
            if result["copied"]:
                log.info("已同步 WAL %s 个：%s", len(result["copied"]), ", ".join(result["copied"][-3:]))
        except Exception as exc:
            log.error("WAL 归档同步失败：%s", exc)
        time.sleep(5)


def _watch_postgres():
    raw = ((os.getenv("BASE_BACKUP_URL") or "").strip()
           or (os.getenv("DATABASE_URL") or "").strip())
    if not raw:
        return False
    try:
        return make_url(raw).get_backend_name() == "postgresql"
    except Exception:
        return False


def watch_forever():
    directory = backup_dir()
    log.info("备份进程启动，目录 %s，间隔 %s 秒，保留 %s 天",
             directory, interval_seconds(), keep_days())
    while True:
        try:
            data = load_manifest(directory)
            verified = [e for e in data["backups"] if e.get("status") == "verified"
                        and e.get("kind") in ("sqlite", "postgresql")]
            latest = verified[0]["created_at"] if verified else 0
            if now_ms() - latest >= interval_seconds() * 1000:
                entry = create_backup()
                log.info("备份完成 %s %s bytes", entry["name"], entry["size"])
            if _watch_postgres() and pitr_base_due(directory):
                base = create_base_backup()
                log.info("基础备份完成 %s %s bytes", base["name"], base["size"])
            time.sleep(30)
        except Exception as exc:
            log.error("备份失败：%s", exc)
            time.sleep(60)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Agent OS 数据库备份与恢复")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run")
    sub.add_parser("list")
    sub.add_parser("watch")
    sub.add_parser("base-backup")
    sub.add_parser("wal-sync")
    sub.add_parser("wal-watch")
    verify = sub.add_parser("verify")
    verify.add_argument("name")
    restore = sub.add_parser("restore")
    restore.add_argument("name")
    restore.add_argument("--target", default=None)
    restore.add_argument("--confirm", action="store_true")
    pitr = sub.add_parser("pitr-restore")
    pitr.add_argument("name")
    pitr.add_argument("--target-dir", required=True)
    pitr.add_argument("--target-time", required=True)
    pitr.add_argument("--wal-dir", default=None)
    pitr.add_argument("--uid", type=int, default=None)
    pitr.add_argument("--gid", type=int, default=None)
    pitr.add_argument("--confirm", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    try:
        if args.command == "watch":
            watch_forever()
            return 0
        if args.command == "wal-watch":
            wal_watch_forever()
            return 0
        if args.command == "run":
            print(json.dumps(create_backup(), ensure_ascii=False))
        elif args.command == "base-backup":
            print(json.dumps(create_base_backup(), ensure_ascii=False))
        elif args.command == "wal-sync":
            print(json.dumps(sync_wal_archive(), ensure_ascii=False))
        elif args.command == "list":
            print(json.dumps(load_manifest(), ensure_ascii=False, indent=2))
        elif args.command == "verify":
            result = verify_backup(args.name)
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["ok"] else 1
        elif args.command == "restore":
            print(json.dumps(restore_backup(args.name, args.target, args.confirm),
                             ensure_ascii=False))
        elif args.command == "pitr-restore":
            print(json.dumps(pitr_restore(args.name, args.target_dir, args.target_time,
                                          wal_dir=args.wal_dir, confirm=args.confirm,
                                          uid=args.uid, gid=args.gid), ensure_ascii=False))
    except BackupError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
