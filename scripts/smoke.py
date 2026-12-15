"""Run only against the loopback M1 demo. Repeat with the same key after restart."""
import hashlib
import json
import os
import sys
import time
import urllib.request

base = "http://127.0.0.1:" + str(int(os.getenv("PORT", "8787")))
key = sys.argv[1]


def request(path, body=None):
    req = urllib.request.Request(base + path, data=body, headers={
        "Content-Type": "application/json", "Idempotency-Key": key})
    with urllib.request.urlopen(req, timeout=5) as response:
        return response.read()


for attempt in range(30):
    try:
        request("/health")
        break
    except OSError:
        if attempt == 29:
            raise
        time.sleep(1)
a = json.loads(request("/v1/runs", b'{"agent_version":"ai-v1"}'))
for _ in range(30):
    run = json.loads(request(a["url"]))
    if run["status"] in ("SUCCEEDED", "FAILED"):
        break
    time.sleep(1)
assert run["status"] == "SUCCEEDED" and len(run["steps"]) == 4, run["status"]
draft = request(run["download"])
assert draft.decode() == run["draft"] and len(run["evidence"]) == 3
print(a["run_id"], hashlib.sha256(draft).hexdigest())
