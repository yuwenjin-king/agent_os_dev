import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(os.getenv("TEST_POSTGRES_PITR") != "1",
                    reason="设置 TEST_POSTGRES_PITR=1 运行 Docker 真实 PITR 演练")
def test_real_docker_wal_archive_and_pitr():
    script = Path(__file__).resolve().parents[1] / "scripts" / "pitr-drill.py"
    proc = subprocess.run([sys.executable, str(script)], capture_output=True, text=True,
                          timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["ok"] and [row[0] for row in result["rows"]] == [1, 2]


@pytest.mark.skipif(os.getenv("TEST_POSTGRES_FAILOVER") != "1",
                    reason="设置 TEST_POSTGRES_FAILOVER=1 运行临时 PostgreSQL 主备切换")
def test_real_primary_crash_and_promotion():
    script = Path(__file__).resolve().parents[1] / "scripts" / "pg-failover-drill.py"
    proc = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=480)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["ok"] and result["seconds"] <= 300
    assert result["confirmed"] == result["recovered"] == 20
    assert result["duplicates"] == 0 and result["queued"] == 21
    assert (result["outage_http"], result["conflict_http"]) == (503, 409)
