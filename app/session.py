"""Short-lived credentials for the local compose worker, held only in tmpfs."""
import getpass
import json
import os
from pathlib import Path
import re
import sys
import time
from uuid import uuid4

PATH = Path("/run/agent-session/session.json")
ENDPOINT = r"https://[a-z0-9-]+\.[a-z0-9-]+\.maas\.aliyuncs\.com/compatible-mode/v1"


def session():
    try:
        data = json.loads(PATH.read_text())
        if data["expires"] <= int(time.time()*1000):
            if json.loads(PATH.read_text()).get("id") == data.get("id"):
                PATH.unlink(missing_ok=True)
            return None
        if (data["id"] and re.fullmatch(ENDPOINT, data["url"])
                and data["key"] and data["key"].isascii() and data["key"].isprintable()):
            return data
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        pass
    return None


def main():
    if sys.argv[1:] == ["stop"]:
        PATH.unlink(missing_ok=True)
        print("已关闭在线模型，新调用将暂停。")
        return
    if not PATH.parent.is_dir() or not any(
            line.split()[1:3] == [str(PATH.parent),"tmpfs"]
            for line in Path("/proc/mounts").read_text().splitlines()):
        raise SystemExit("请从 Compose 的 worker 容器启动。")
    url = input("阿里云 MaaS 兼容地址（以 /compatible-mode/v1 结尾）：").strip().rstrip("/")
    if not re.fullmatch(ENDPOINT,url):
        raise SystemExit("地址不符合要求。")
    if not sys.stdin.isatty():
        raise SystemExit("请从交互终端启动。")
    key = getpass.getpass("API Key（隐藏输入）：").strip()
    if not key.isascii() or not key.isprintable() or not key:
        raise SystemExit("密钥格式无效。")
    os.umask(0o077)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(id=uuid4().hex,url=url,key=key,expires=int(time.time()*1000)+3600000)))
    tmp.replace(PATH)
    print("在线调用已开放 60 分钟。未自动发起请求。")


if __name__ == "__main__":
    main()
