#!/usr/bin/env python3
"""Register AI_Sales (and optional real RSS presets) into Agent OS and verify end-to-end."""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from uuid import uuid4


def call(base, method, path, body=None, token=None, rev=None):
    url = base.rstrip("/") + path
    headers = {"Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if method in ("POST", "PUT", "DELETE"):
        headers["Idempotency-Key"] = uuid4().hex
    if rev is not None:
        headers["If-Match"] = str(rev)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"message": raw}
        return exc.code, payload


def upsert_source(base, spec, agent_token=None):
    status, existing = call(base, "GET", "/v1/sources?include_disabled=true", token=agent_token)
    if status != 200:
        raise RuntimeError(f"无法读取数据源列表 ({status}): {existing}")
    found = next((x for x in existing if x["key"] == spec["key"]), None)
    if not found:
        code, res = call(base, "POST", "/v1/sources", spec, token=agent_token)
        if code != 201:
            raise RuntimeError(f"注册 {spec['key']} 失败 ({code}): {res}")
        return res, "created"
    update_body = {
        "name": spec["name"],
        "kind": spec["kind"],
        "url": spec["url"],
        "link_pattern": spec.get("link_pattern", ""),
        "config": spec.get("config", {}),
        "auth_header": spec.get("auth_header", ""),
        "keywords": spec.get("keywords", []),
    }
    code, res = call(base, "PUT", f"/v1/sources/{found['id']}", update_body,
                     token=agent_token, rev=found["revision"])
    if code != 200:
        raise RuntimeError(f"更新 {spec['key']} 失败 ({code}): {res}")
    if spec.get("auth_token"):
        code, res = call(base, "POST", f"/v1/sources/{res['id']}/rotate",
                         {"auth_token": spec["auth_token"], "auth_header": spec.get("auth_header", "Authorization")},
                         token=agent_token, rev=res["revision"])
        if code != 200:
            raise RuntimeError(f"更新 {spec['key']} 凭据失败 ({code}): {res}")
    if not res.get("enabled"):
        code, res = call(base, "POST", f"/v1/sources/{res['id']}/switch",
                         {"enabled": True}, token=agent_token, rev=res["revision"])
        if code != 200:
            raise RuntimeError(f"启用 {spec['key']} 失败 ({code}): {res}")
    return res, "updated"


def main():
    parser = argparse.ArgumentParser(description="将 AI_Sales 及公开真实数据源接入 Agent OS")
    parser.add_argument("--agent-os", default=os.getenv("AGENT_OS_URL", "http://127.0.0.1:8787"),
                        help="Agent OS 服务地址（默认 http://127.0.0.1:8787）")
    parser.add_argument("--ai-sales", default=os.getenv("AI_SALES_URL", "http://127.0.0.1:5088"),
                        help="AI_Sales 服务地址（默认 http://127.0.0.1:5088）")
    parser.add_argument("--sales-token", default=os.getenv("AI_SALES_TOKEN", ""),
                        help="AI_Sales 企业 API Token（ais_...，演示空间可留空）")
    parser.add_argument("--agent-token", default=os.getenv("AGENT_OS_TOKEN", ""),
                        help="Agent OS Bearer Token（开启 AUTH_REQUIRED=1 时提供）")
    parser.add_argument("--with-rss", action="store_true",
                        help="同时注册预置的真实公开 RSS 源（arXiv / GitHub / Cloudflare / HN）")
    parser.add_argument("--run-brief", action="store_true",
                        help="注册并测试通过后，立即触发一次每日销售管线简报试跑")
    args = parser.parse_args()

    code, presets = call(args.agent_os, "GET", "/v1/sources/presets", token=args.agent_token or None)
    if code != 200:
        sys.exit(f"无法连接 Agent OS ({code}): {presets}")

    selected = [p for p in presets if p["kind"] == "ai_sales"]
    if args.with_rss:
        selected.extend(p for p in presets if p["kind"] == "rss")

    registered = []
    for preset in selected:
        spec = {
            "key": preset["key"],
            "name": preset["name"],
            "kind": preset["kind"],
            "url": args.ai_sales.rstrip("/") if preset["kind"] == "ai_sales" else preset["url"],
            "config": preset.get("config", {}),
            "keywords": preset.get("keywords", []),
        }
        if preset["kind"] == "ai_sales" and args.sales_token:
            spec["auth_header"] = "Authorization"
            spec["auth_token"] = args.sales_token
        item, action = upsert_source(args.agent_os, spec, agent_token=args.agent_token or None)
        registered.append(item)
        tcode, test = call(args.agent_os, "POST", f"/v1/sources/{item['id']}/test", {},
                           token=args.agent_token or None)
        if tcode == 200 and test.get("ok"):
            print(f"[OK] {item['key']} ({action}) -> 获取 {test['count']} 条，样例：{test['samples'][0]['title'] if test['samples'] else '无'}")
        else:
            print(f"[WARN] {item['key']} ({action}) -> 连通测试未通过: {test}")

    if args.run_brief:
        trial_cfg = {
            "topic": "公开调研",
            "strategy": "adaptive",
            "name": "AI Sales 每日销售简报",
            "goal": "跟踪销售商机超期、优先跟进客户与管理驾驶舱风险",
            "feeds": ["ai-sales-deals", "ai-sales-dashboard", "ai-sales-queue"],
            "days": 7,
            "limit": 5,
        }
        code, res = call(args.agent_os, "POST", "/v1/trials", trial_cfg, token=args.agent_token or None)
        if code != 202:
            sys.exit(f"提交试跑失败 ({code}): {res}")
        run_id = res["run_id"]
        print(f"已提交试跑 {run_id}，等待执行完成...")
        for _ in range(40):
            _, detail = call(args.agent_os, "GET", f"/v1/runs/{run_id}", token=args.agent_token or None)
            if detail.get("status") in ("SUCCEEDED", "FAILED", "CANCELLED", "PAUSED"):
                print(f"终态: {detail['status']}")
                if detail.get("draft"):
                    print("\n" + detail["draft"])
                else:
                    print(f"错误: {detail.get('error')}")
                break
            time.sleep(0.5)


if __name__ == "__main__":
    main()
