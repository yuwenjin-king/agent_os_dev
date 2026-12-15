"""End-to-end exercise of the local synthetic inbox; never a real recipient."""
from pathlib import Path
from time import sleep
from uuid import uuid4

import httpx


def wait(client, url, status):
    for _ in range(40):
        run = client.get(url).raise_for_status().json()
        if run["status"] == status:
            return run
        sleep(0.5)
    raise AssertionError(run["status"])


def main():
    token = next(line.split("=",1)[1] for line in Path(".env").read_text().splitlines()
                 if line.startswith("REVIEW_TOKEN="))
    with httpx.Client(base_url="http://127.0.0.1:8787",trust_env=False) as c:
        assert c.get("/health").json()["delivery"]=="sandbox"
        url = c.post("/v1/runs",json={"agent_version":"ai-v1","delivery":"test"},
                     headers={"Idempotency-Key":uuid4().hex}).raise_for_status().json()["url"]
        run = wait(c,url,"WAIT_APPROVAL")
        decision = {"decision":"approve","fingerprint":run["approval"]["fingerprint"],"reason":"本地集成测试"}
        path = f"/v1/approvals/{run['id']}/decisions"
        headers = {"If-Match":str(run["revision"]),"Idempotency-Key":uuid4().hex}
        assert c.post(path,json=decision,headers=headers).status_code == 403
        headers["X-Review-Token"]=token
        c.post(path,json=decision,headers=headers).raise_for_status()
        result = wait(c,url,"SUCCEEDED")
        assert result["action"]["state"]=="CONFIRMED"
        print("Mock inbox confirmed", result["id"],result["action"]["receipt"])


if __name__ == "__main__":
    main()
