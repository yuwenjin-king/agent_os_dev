#!/bin/sh
# Automated PostgreSQL integration suite.
# Uses TEST_POSTGRES_URL when supplied; otherwise starts a disposable
# postgres:16-alpine container and installs Docker-based client shims only for
# missing host binaries.
set -eu
cd "$(dirname "$0")/.."
if [ -x .venv/bin/python ]; then
  PY=.venv/bin/python
else
  PY=${PYTHON:-python3}
fi

if [ -z "${TEST_POSTGRES_URL:-}" ]; then
  command -v docker >/dev/null 2>&1 || {
    echo "set TEST_POSTGRES_URL or install Docker" >&2
    exit 2
  }
  NAME="agentos-pg-it-$$"
  PASS="$("$PY" -c 'import secrets; print(secrets.token_hex(12))')"
  WRAP_DIR=""
  cleanup() {
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    [ -n "$WRAP_DIR" ] && rm -rf "$WRAP_DIR"
  }
  trap cleanup EXIT INT TERM
  docker run -d --rm --name "$NAME" \
    -e "POSTGRES_PASSWORD=$PASS" -e POSTGRES_USER=agentos -e POSTGRES_DB=agentos \
    -p '127.0.0.1::5432' postgres:16-alpine >/dev/null
  PORT="$(docker port "$NAME" 5432/tcp | head -n1 | sed 's/.*://')"
  tries=0
  until docker exec "$NAME" pg_isready -U agentos -d agentos >/dev/null 2>&1; do
    tries=$((tries + 1))
    if [ "$tries" -ge 60 ]; then
      docker logs "$NAME" >&2
      exit 1
    fi
    sleep 1
  done
  TEST_POSTGRES_URL="postgresql+psycopg2://agentos:${PASS}@127.0.0.1:${PORT}/postgres"
  export TEST_POSTGRES_URL
  export PG_TEST_CONTAINER="$NAME"
  WRAP_DIR="$(mktemp -d)"
  for tool in pg_dump pg_restore pg_basebackup; do
    if ! command -v "$tool" >/dev/null 2>&1; then
      ln -s "$PWD/scripts/pg-docker-shim.py" "$WRAP_DIR/$tool"
    fi
  done
  PATH="$WRAP_DIR:$PATH"
  export PATH
fi

"$PY" -m pytest -q tests/test_backup_postgres.py tests/test_postgres_integration.py

if command -v docker >/dev/null 2>&1; then
  "$PY" scripts/pitr-drill.py
fi
