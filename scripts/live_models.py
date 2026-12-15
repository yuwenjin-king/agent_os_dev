"""Opt-in one-shot comparison. No credentials in arguments or files."""
import getpass
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import re
import sys

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.pipeline import collect, select, verify
from app.gateway import MODELS, grounded, prompt, request
from app.session import ENDPOINT




def sample():
    state = dict(config=dict(name="AI 行业简报", topic="人工智能", limit=3),
                 scenario="normal", end=1797336000000)
    state.update(collect(state))
    state.update(select(state))
    return state


def evaluate(state, content):
    return verify(dict(state,claims=grounded(state["evidence"],content)))["body"]


def test_model(url, token, model):
    state = sample()
    text = prompt(state["evidence"])
    result = {"model":model}
    start = time.perf_counter()
    try:
        resp = request({"url":url, "key":token}, model, text)
        result.update(seconds=round(time.perf_counter()-start,2),status=resp.status_code)
        if not resp.is_success:
            try:
                err = resp.json()["error"]
                result["code"] = str(err.get("code",""))[:80]
                result["message"] = str(err.get("message","")).replace(token,"[redacted]")[:300]
            except Exception:
                result["message"]="HTTP error"
            return result
        obj = resp.json()
        use = obj.get("usage") or {}
        choice = obj["choices"][0]
        result.update(returned_model=obj.get("model"),finish=choice.get("finish_reason"),
                      usage={k:use.get(k) for k in ["prompt_tokens","completion_tokens","total_tokens"]})
        if result["returned_model"] != model or result["finish"] != "stop":
            raise ValueError("Unexpected model or incomplete output")
        content = choice["message"]["content"] or ""
        result["answer"]=content[:1500]
        result["draft"]=evaluate(state,content)
        result["verified"]=True
    except httpx.HTTPError as exc:
        result["error"]=str(exc).replace(token,"[redacted]")[:180]
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        result["error"]="内容验证失败 "+str(exc)[:100]
    return result


if __name__ == "__main__":
    base = sys.argv[1].rstrip("/")
    if not re.fullmatch(ENDPOINT,base):
        raise SystemExit("Expected an Aliyun MaaS HTTPS endpoint")
    token = getpass.getpass("API token: ").strip()
    if not token:
        raise SystemExit("Empty token")
    with ThreadPoolExecutor(2) as pool:
        rows = list(pool.map(lambda m:test_model(base,token,m), MODELS))
    report=dict(time=datetime.now(timezone.utc).isoformat(),results=rows)
    output=json.dumps(report,ensure_ascii=False,indent=2).replace(token,"[redacted]")
    Path("data").mkdir(exist_ok=True)
    (Path("data")/"model-test.json").write_text(output)
    for row in rows:
        if row.get("verified"):
            (Path("data") / (row["model"] + ".md")).write_text(row["draft"].replace(token,"[redacted]"))
    print(output)
