"""Independent HTTP monitor. The only durable state is its own bounded local snapshot."""
import hashlib
import json
import os
from pathlib import Path
import socket
import time

import httpx

MINUTE = 60_000
FAILURES = (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError)


def read_state(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return {"alerts": {}, "events": [], "failures": 0}


def persist(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False))
    tmp.replace(path)


def webhook_channels():
    primary = os.getenv("ALERT_WEBHOOK_PRIMARY", "").strip()
    backup = os.getenv("ALERT_WEBHOOK_BACKUP", "").strip()
    return primary, backup


def enqueue_notification(state, event, preference="primary", kind=None):
    primary, backup = webhook_channels()
    if not primary and not backup:
        return
    if not (backup if preference == "backup" else primary or backup):
        return
    kind = kind or ("resolved" if event["severity"] == "resolved" else "alert")
    item = dict(id=f"{event['at']}-{len(state.get('events', []))}", event=kind,
                key=event["key"], severity=event["severity"], message=event["message"],
                at=event["at"], since=event["since"], preference=preference, attempts=0,
                status="pending")
    outbox = state.setdefault("outbox", [])
    outbox.append(item)
    state["outbox"] = outbox[-100:]


def alert(state, ts, key, active, message, severity="warning"):
    alerts = state["alerts"]
    old = alerts.get(key)
    if (not active and not old) or (active and old and old["severity"] == severity):
        return
    event = dict(key=key, message=message, at=ts, since=old["since"] if old else ts,
                 severity=severity if active else "resolved")
    if active:
        alerts[key] = event
    else:
        del alerts[key]
        state.get("escalated", {}).pop(key, None)
    state["events"] = [event, *state["events"][:99]]
    enqueue_notification(state, event)
    print(json.dumps(event, ensure_ascii=False), flush=True)


def deliver_webhook(url, token, payload):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        response = httpx.post(url, json=payload, headers=headers, timeout=3,
                              follow_redirects=False, trust_env=False)
        return 200 <= response.status_code < 300
    except httpx.HTTPError:
        return False


def pump_notifications(state, ts, sender=None):
    primary, backup = webhook_channels()
    if not primary and not backup:
        return
    sender = sender or deliver_webhook
    token = os.getenv("ALERT_WEBHOOK_TOKEN", "")
    host = os.getenv("MONITOR_HOST", socket.gethostname())
    escalated = state.setdefault("escalated", {})
    try:
        escalate_ms = max(1000, int(os.getenv("ALERT_ESCALATE_MS", "300000")))
    except ValueError:
        escalate_ms = 300000
    for key, item in list(state.get("alerts", {}).items()):
        if item["severity"] == "critical" and ts - item["since"] >= escalate_ms and key not in escalated:
            escalated[key] = ts
            enqueue_notification(state, dict(key=key, severity="critical", message=item["message"],
                                             at=ts, since=item["since"]), preference="backup",
                                 kind="escalate")
    outbox = state.get("outbox", [])
    remaining = []
    for item in outbox[:5]:
        channels = ([backup, primary] if item.get("preference") == "backup"
                    else [primary, backup])
        channels = [c for c in channels if c]
        payload = dict(source="agent-os-monitor", host=host, event=item["event"],
                       key=item["key"], severity=item["severity"], message=item["message"],
                       at=item["at"], since=item["since"])
        delivered = channel = None
        for candidate in channels:
            if sender(candidate, token, payload):
                delivered, channel = True, "backup" if candidate == backup else "primary"
                break
        item["attempts"] = item.get("attempts", 0) + 1
        if delivered:
            item["status"] = "delivered"
            item["channel"] = channel
            item["delivered_at"] = ts
        elif item["attempts"] >= 3:
            item["status"] = "failed"
            item["delivered_at"] = ts
        if item["status"] == "pending":
            remaining.append(item)
        else:
            state["deliveries"] = ([{k: v for k, v in item.items() if k != "preference"}]
                                   + state.get("deliveries", [])[:99])
    state["outbox"] = remaining + outbox[5:]


def remote_targets():
    raw = os.getenv("REMOTE_MONITORS", "").strip()
    if not raw:
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        return []
    result = []
    if not isinstance(items, list):
        return []
    for item in items[:20]:
        if (isinstance(item, dict) and isinstance(item.get("name"), str)
                and isinstance(item.get("url"), str)
                and item["url"].startswith(("http://", "https://"))):
            result.append({"name": item["name"][:40], "url": item["url"].rstrip("/")})
    return result


def fetch_remote(url, token, timeout=2.5):
    headers = {"X-Monitor-Token": token} if token else {}
    response = httpx.get(url + "/v1/monitor", headers=headers, timeout=timeout,
                         follow_redirects=False, trust_env=False)
    response.raise_for_status()
    return response.json()


def poll_remotes(state, ts, fetcher=None):
    targets = remote_targets()
    if not targets:
        state["fleet"] = []
        return
    fetcher = fetcher or fetch_remote
    token = os.getenv("MONITOR_TOKEN", "")
    failures = state.setdefault("remote_failures", {})
    seen = set()
    fleet = []
    for target in targets:
        name = target["name"]
        seen.add(name)
        failure = failures.get(name) or {"since": ts, "fails": 0}
        error = None
        status = "down"
        alert_count = 0
        checked_at = None
        try:
            data = fetcher(target["url"], token)
            checked_at = data.get("checked_at")
            if not isinstance(checked_at, int) or abs(ts - checked_at) > 45_000:
                error = "远端快照已过期"
            elif data.get("status") != "live":
                error = "远端巡检未运行"
            else:
                status = "ok"
                alert_count = len(data.get("alerts") or {})
        except FAILURES:
            error = "无法连接远端监控"
        if status == "ok":
            failures[name] = {"since": None, "fails": 0}
            alert(state, ts, "remote:" + name, False, f"远端主机 {name} 已恢复")
        else:
            if failure.get("since") is None:
                failure = {"since": ts, "fails": 0}
            failure["fails"] = failure.get("fails", 0) + 1
            failures[name] = failure
            alert(state, ts, "remote:" + name, ts - failure["since"] >= 2 * MINUTE,
                  f"远端主机 {name} 监控不可用超过 2 分钟：" + (error or ""), "critical")
        fleet.append({"name": name, "url": target["url"], "status": status,
                      "checked_at": checked_at, "alerts": alert_count, "error": error, "at": ts})
    for name in list(failures):
        if name not in seen:
            failures.pop(name, None)
            if "remote:" + name in state.get("alerts", {}):
                alert(state, ts, "remote:" + name, False, f"远端主机 {name} 已从监控列表移除")
    state["fleet"] = fleet


def check_metrics(s, ts, m):
    s["metrics"] = m
    at = m["at"]
    age = at - m["heartbeat"] if m["heartbeat"] is not None else ts-s["started_at"]
    alert(s, ts, "worker", age >= 30_000, "Worker 心跳中断超过 30 秒", "critical")
    if not m["stopped"]:
        alert(s, ts, "queue", m["oldest"] is not None and at-m["oldest"] >= 5*MINUTE,
              "最早待执行任务已积压 5 分钟")
        alert(s, ts, "dispatch", m["undispatched"] > 0, "任务超过 2 分钟仍未派发")
    alert(s, ts, "models", m["calls"] >= 20 and m["errors"]*10 > m["calls"],
          "近 5 分钟模型请求错误率超过 10%")
    alert(s, ts, "receipt", m["uncertain"] > 0, "存在待核对的投递回执")


def auth_headers():
    token = os.getenv("MONITOR_TOKEN", "")
    return {"X-Monitor-Token": token} if token else {}


def request(client, path, method="GET"):
    return client.request(method, "/v1/"+path,
                          headers=auth_headers()).raise_for_status().json()


def acceptance(client, s, ts):
    minute = ts // MINUTE
    if s.get("minute") == minute:
        return
    previous = s.get("acceptance")
    if previous and "history" not in s:
        s["history"] = [[previous["at"]//MINUTE, previous["ok"]]]
    first = s.get("history")
    s.setdefault("history_since", first[0][0]*MINUTE if first else ts)
    s["minute"] = minute
    start = time.monotonic()
    try:
        key = request(client, "monitor/receipts", "POST")["id"]
        row = request(client, "monitor/receipts/"+key)
        ok = row["id"] == key and time.monotonic()-start <= 5
    except FAILURES:
        ok = False
    s["acceptance"] = dict(at=ts, ok=ok, ms=int((time.monotonic()-start)*1000))
    # Sparse UTC minute buckets distinguish a failed probe from a monitor outage.
    observations = [[m, success] for m, success in s.get("history", []) if minute-1440 < m < minute]
    s["history"] = [*observations, [minute, ok]]
    consecutive = observations and observations[-1][0] == minute-1
    s["misses"] = 0 if ok else (s.get("misses", 0) if consecutive else 0)+1
    alert(s, ts, "acceptance", not ok and (s["misses"] >= 2 or "acceptance" in s["alerts"]), "连续两次无法在 5 秒内写入并读回巡检记录", "critical")


def verify(client, run):
    path = "/v1/runs/"+run["id"]+"/artifact"
    response = client.get(path, headers=auth_headers()).raise_for_status()
    return (run["probe_slot"] is not None and run["model"] == "mock" and run["delivery"] == "draft"
            and not run["calls"] and not run["cost"] and len(run["evidence"]) == 3
            and [step["stage"] for step in run["steps"]] == ["collect","filter","compose","verify"]
            and all(item["fact"] in response.text and item["title"] in response.text
                    and f'[{item["id"]}] {item["source"]}' in response.text for item in run["evidence"])
            and response.text == run["draft"] and response.text.count("出处：") == 3
            and hashlib.sha256(response.content).hexdigest() == response.headers["X-Content-SHA256"])


def finish(s, ts, ok, reason):
    job = s.pop("pending")
    s["last"] = dict(job, ok=ok, reason=reason, finished=ts)
    s["failures"] = 0 if ok else s["failures"]+1
    alert(s, ts, "probe", not ok, "端到端巡检未能按时取得正确草稿",
          "critical" if s["failures"] >= 2 else "warning")


def end_to_end(client, s, ts, stopped):
    if stopped:
        # An intentional pause is neither evidence of failure nor recovery.
        s.pop("pending", None)
        s.pop("submit_failed", None)
        return
    slot = ts // (5*MINUTE)
    if not s.get("pending") and s.get("slot") != slot:
        try:
            result = request(client, "monitor/probes", "POST")
            if result.get("paused"):
                return
            s["pending"] = dict(id=result["run_id"], at=s.get("submit_failed", ts))
            s["slot"] = slot
        except FAILURES:
            # The server deduplicates uncertain submissions by five-minute slot.
            s.setdefault("submit_failed", ts)
            if ts-s["submit_failed"] >= 3*MINUTE:
                s["pending"] = dict(id=None, at=s["submit_failed"])
                s["slot"] = slot
                s.pop("submit_failed")
                finish(s, ts, False, "巡检提交失败")
            return
    job = s.get("pending")
    if not job:
        return
    s.pop("submit_failed", None)
    if ts-job["at"] > 3*MINUTE:
        return finish(s, ts, False, "3 分钟内未取得正确草稿")
    try:
        run = request(client, "runs/"+job["id"])
        if run["id"] != job["id"]:
            raise ValueError("unexpected probe")
        if run["status"] == "SUCCEEDED":
            if run["updated_at"]-run["created_at"] > 3*MINUTE:
                return finish(s, ts, False, "生成草稿超时")
            ok = verify(client, run)
            return finish(s, ts, ok, "下载与校验通过" if ok else "草稿校验失败")
        if run["status"] in ("FAILED", "CANCELLED", "PAUSED"):
            return finish(s, ts, False, "巡检任务未完成")
    except FAILURES:
        pass
    if ts-job["at"] >= 3*MINUTE:
        finish(s, ts, False, "3 分钟内未取得正确草稿")


def sample(client, s, ts, remote_fetcher=None, webhook_sender=None):
    s.setdefault("started_at", ts)
    try:
        metrics = request(client, "monitor/metrics")
        check_metrics(s, ts, metrics)
    except FAILURES:
        s.setdefault("unreachable", ts)
        if ts-s["unreachable"] >= 2*MINUTE:
            alert(s, ts, "api", True, "监控接口持续 2 分钟不可用", "critical")
    else:
        s.pop("unreachable", None)
        alert(s, ts, "api", False, "监控接口持续 2 分钟不可用")
    acceptance(client, s, ts)
    end_to_end(client, s, ts, s.get("metrics", {}).get("stopped", False))
    poll_remotes(s, ts, remote_fetcher)
    pump_notifications(s, ts, webhook_sender)
    s["checked_at"] = ts


def main():
    path = Path(os.environ["MONITOR_FILE"])
    state = read_state(path)
    with httpx.Client(base_url=os.getenv("API_URL", "http://api:8787"),
                      timeout=2.5, follow_redirects=False, trust_env=False) as client:
        while True:
            start = time.monotonic()
            sample(client, state, time.time_ns()//1_000_000)
            persist(path, state)
            time.sleep(max(1, 10-(time.monotonic()-start)))


if __name__ == "__main__":
    main()
