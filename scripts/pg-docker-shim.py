#!/usr/bin/env python3
"""Run pg_dump/pg_restore/pg_basebackup inside a Docker PostgreSQL container.

Used by scripts/pg-integration.sh when host PostgreSQL client binaries are not
installed. Symlink this file as pg_dump, pg_restore or pg_basebackup and set
PG_TEST_CONTAINER to the container name.
"""
import os
import subprocess
import sys
from uuid import uuid4


def rewrite(args, container):
    out = []
    index = 0
    while index < len(args):
        if args[index] in ("--host", "-h") and index + 1 < len(args):
            out += ["--host", "127.0.0.1"]
            index += 2
            continue
        if args[index] in ("--port", "-p") and index + 1 < len(args):
            out += ["--port", "5432"]
            index += 2
            continue
        out.append(args[index])
        index += 1
    return out


def exec_prefix(password):
    prefix = ["docker", "exec", "-u", "postgres", "-i"]
    if password:
        prefix += ["-e", "PGPASSWORD=" + password]
    return prefix


def pg_dump(args, container, password):
    command = exec_prefix(password) + [container, "pg_dump", *rewrite(args, container)]
    os.execvp("docker", command)


def pg_restore(args, container, password):
    archive = None
    rest = []
    for arg in args:
        if not arg.startswith("-") and os.path.isfile(arg):
            archive = arg
        else:
            rest.append(arg)
    command = exec_prefix(password) + [container, "pg_restore", *rewrite(rest, container)]
    stdin = open(archive, "rb") if archive else None
    proc = subprocess.run(command, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if stdin:
        stdin.close()
    sys.stdout.buffer.write(proc.stdout)
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(proc.stderr)
    sys.stderr.buffer.flush()
    raise SystemExit(proc.returncode)


def pg_basebackup(args, container, password):
    data_dir = None
    rest = []
    index = 0
    while index < len(args):
        if args[index] in ("--pgdata", "-D") and index + 1 < len(args):
            data_dir = args[index + 1]
            index += 2
            continue
        if args[index].startswith("--pgdata="):
            data_dir = args[index].split("=", 1)[1]
            index += 1
            continue
        rest.append(args[index])
        index += 1
    if not data_dir:
        raise SystemExit("pgdata required")
    remote = "/tmp/agentos-base-" + uuid4().hex
    prefix = ["docker", "exec", "-u", "postgres"]
    if password:
        prefix += ["-e", "PGPASSWORD=" + password]
    try:
        proc = subprocess.run(prefix + [container, "pg_basebackup", "--pgdata", remote,
                                        *rewrite(rest, container)])
        if proc.returncode:
            raise SystemExit(proc.returncode)
        os.makedirs(data_dir, exist_ok=True)
        copy = subprocess.run(["docker", "cp", f"{container}:{remote}/.", data_dir])
        raise SystemExit(copy.returncode)
    finally:
        subprocess.run(["docker", "exec", "-u", "postgres", container, "rm", "-rf", remote],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    tool = os.path.basename(sys.argv[0])
    container = os.environ.get("PG_TEST_CONTAINER", "")
    if not container:
        raise SystemExit("PG_TEST_CONTAINER is required")
    password = os.environ.get("PGPASSWORD", "")
    args = sys.argv[1:]
    {"pg_dump": pg_dump, "pg_restore": pg_restore,
     "pg_basebackup": pg_basebackup}[tool](args, container, password)


if __name__ == "__main__":
    main()
