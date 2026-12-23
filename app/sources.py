"""Workspace-scoped configurable real data sources (RSS/Atom, JSON API, AI_Sales).

Built-in public feeds remain available for backward compatibility while workspaces
can register verified real RSS/Atom feeds, authenticated JSON REST APIs, and
first-class AI_Sales CRM adapters. Secrets are encrypted at rest via app.vault
and never returned by the API or persisted into run checkpoints or audit logs.
"""
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import ipaddress
import json
import re
import time
from typing import Any, Literal
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

import httpx
from fastapi import Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from . import auth, vault
from .db import now, one, query, uid
from .pipeline import DAY

BUILTIN_KEYS = ("openai", "hf", "ithome", "tc")
AI_SALES_DATASETS = ("deals", "dashboard", "priority_queue", "customers", "knowledge", "overview")
KEY_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
HEADER_RE = re.compile(r"^[A-Za-z0-9-]{1,40}$")
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")
ATOM_NS = "{http://www.w3.org/2005/Atom}"
DC_DATE = "{http://purl.org/dc/elements/1.1/}date"
BLOCKED_HOSTS = ("localhost", ".localhost", ".local", ".internal", ".home.arpa")
MAX_BYTES = 3_000_000

PRESETS = [
    {
        "key": "ai-sales-deals",
        "name": "AI Sales 商机漏斗",
        "kind": "ai_sales",
        "url": "http://127.0.0.1:5088",
        "config": {"dataset": "deals", "stage": "active"},
        "keywords": ["销售", "商机", "超期", "报价", "签约", "漏斗", "客户"],
        "description": "拉取 AI_Sales 在途与超期商机、金额及预计签约日，生成可溯源销售管线简报。",
    },
    {
        "key": "ai-sales-dashboard",
        "name": "AI Sales 管理驾驶舱",
        "kind": "ai_sales",
        "url": "http://127.0.0.1:5088",
        "config": {"dataset": "dashboard"},
        "keywords": ["销售", "看板", "风险", "超期", "待核对", "审批", "待办"],
        "description": "拉取 AI_Sales 团队高优未处理、超期商机、待复查与未知回执汇总指标。",
    },
    {
        "key": "ai-sales-queue",
        "name": "AI Sales 优先跟进队列",
        "kind": "ai_sales",
        "url": "http://127.0.0.1:5088",
        "config": {"dataset": "priority_queue", "bucket": "all"},
        "keywords": ["销售", "跟进", "客户", "优先", "风险", "待办"],
        "description": "拉取 AI_Sales 优先级待办队列（不含邮件正文），聚焦高优与暂缓风险客户。",
    },
    {
        "key": "ai-sales-customers",
        "name": "AI Sales 客户动态",
        "kind": "ai_sales",
        "url": "http://127.0.0.1:5088",
        "config": {"dataset": "customers"},
        "keywords": ["客户", "跟进", "回访", "销售", "演示"],
        "description": "拉取 AI_Sales 客户到期提醒与沟通摘要快照。",
    },
    {
        "key": "arxiv-ai",
        "name": "arXiv cs.AI",
        "kind": "rss",
        "url": "https://export.arxiv.org/rss/cs.AI",
        "config": {"allowed_hosts": ["arxiv.org", "export.arxiv.org"]},
        "keywords": ["人工智能", "大模型", "推理", "智能体", "论文", "arxiv"],
        "description": "arXiv 人工智能方向最新论文 RSS 订阅源。",
    },
    {
        "key": "github-blog",
        "name": "GitHub Blog",
        "kind": "rss",
        "url": "https://github.blog/feed/",
        "config": {},
        "keywords": ["开发工具", "开源", "智能体", "代码", "github"],
        "description": "GitHub 官方工程与 AI 开发工具博客 RSS。",
    },
    {
        "key": "cloudflare-blog",
        "name": "Cloudflare Blog",
        "kind": "rss",
        "url": "https://blog.cloudflare.com/rss/",
        "config": {},
        "keywords": ["人工智能", "推理", "安全", "架构", "cloudflare"],
        "description": "Cloudflare 官方技术、安全与边缘 AI 博客 RSS。",
    },
    {
        "key": "hn-frontpage",
        "name": "Hacker News",
        "kind": "rss",
        "url": "https://hnrss.org/frontpage",
        "config": {"allow_external_links": True},
        "keywords": ["人工智能", "开源", "开发工具", "融资", "大模型"],
        "description": "Hacker News 热门科技资讯 RSS（外链仅引用摘要，不抓取外部正文）。",
    },
]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _valid_url(url, *, allow_http=False):
    if not url or not url.isascii() or re.search(r"[\s\\]", url):
        raise ValueError("数据源地址格式无效")
    parts = urlsplit(url)
    allowed = ("http", "https") if allow_http else ("https",)
    if parts.scheme not in allowed or not parts.hostname:
        raise ValueError("RSS 数据源必须使用 HTTPS 地址" if not allow_http
                         else "数据源地址必须为有效的 HTTP(S) 地址")
    if parts.username or parts.password or parts.fragment:
        raise ValueError("数据源地址不得包含凭据或片段")
    if ".." in parts.path.split("/"):
        raise ValueError("数据源地址路径非法")
    return url


def _validate_config(kind, cfg):
    if not isinstance(cfg, dict) or len(json.dumps(cfg, ensure_ascii=False)) > 4000:
        raise ValueError("数据源配置格式无效或超过长度上限")
    clean = dict(cfg)
    if "timeout_ms" in clean:
        timeout = clean["timeout_ms"]
        if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1000 <= timeout <= 15000:
            raise ValueError("timeout_ms 必须在 1000 至 15000 之间")
    if kind == "rss":
        hosts = clean.get("allowed_hosts")
        if hosts is not None:
            if not isinstance(hosts, list) or len(hosts) > 10:
                raise ValueError("allowed_hosts 最多包含 10 个主机名")
            normalized = []
            for h in hosts:
                if not isinstance(h, str) or not HOST_RE.fullmatch(h.strip().lower()):
                    raise ValueError("allowed_hosts 必须为有效主机名")
                normalized.append(h.strip().lower())
            clean["allowed_hosts"] = list(dict.fromkeys(normalized))
        if "allow_external_links" in clean and not isinstance(clean["allow_external_links"], bool):
            raise ValueError("allow_external_links 必须为布尔值")
    elif kind == "ai_sales":
        dataset = clean.get("dataset", "deals")
        if dataset not in AI_SALES_DATASETS:
            raise ValueError(f"AI_Sales dataset 仅支持 {', '.join(AI_SALES_DATASETS)}")
        clean["dataset"] = dataset
        if "stage" in clean and str(clean["stage"]) not in ("all", "active", "late", "0", "1", "2", "3", "4", "5"):
            raise ValueError("AI_Sales stage 参数无效")
        if "bucket" in clean and str(clean["bucket"]) not in ("all", "priority", "normal", "hold"):
            raise ValueError("AI_Sales bucket 参数无效")
        if "days" in clean and clean["days"] not in (7, 14, 30):
            raise ValueError("AI_Sales days 仅支持 7、14 或 30")
    elif kind == "json_api":
        for field in ("items_path", "title_field", "fact_field", "url_field", "date_field", "id_field"):
            if field in clean:
                if not isinstance(clean[field], str) or len(clean[field]) > 80:
                    raise ValueError(f"{field} 必须为不超过 80 字符的字符串")
        scheme = clean.get("auth_scheme", "bearer")
        if scheme not in ("bearer", "raw"):
            raise ValueError("auth_scheme 仅支持 bearer 或 raw")
        clean["auth_scheme"] = scheme
        params = clean.get("query_params")
        if params is not None:
            if not isinstance(params, dict) or len(params) > 20:
                raise ValueError("query_params 最多包含 20 个简单键值")
            for k, v in params.items():
                if not isinstance(k, str) or not isinstance(v, (str, int, float, bool)):
                    raise ValueError("query_params 值必须为简单标量")
        if "allow_external_links" in clean and not isinstance(clean["allow_external_links"], bool):
            raise ValueError("allow_external_links 必须为布尔值")
    return clean


def _validate_keywords(words):
    out = []
    for item in words:
        term = item.strip()
        if not term or len(term) > 32 or not term.isprintable():
            raise ValueError("关键词长度需在 1 至 32 字符之间")
        if term not in out:
            out.append(term)
    return out


class SourceCreate(Input):
    key: str = Field(min_length=2, max_length=32, pattern=r"^[a-z][a-z0-9_-]{1,31}$")
    name: str = Field(min_length=1, max_length=40)
    kind: Literal["rss", "json_api", "ai_sales"]
    url: str = Field(min_length=8, max_length=500)
    link_pattern: str = Field(default="", max_length=160)
    config: dict[str, Any] = Field(default_factory=dict)
    auth_header: str = Field(default="", max_length=40)
    auth_token: str = Field(default="", max_length=512)
    keywords: list[str] = Field(default_factory=list, max_length=16)

    @field_validator("key")
    @classmethod
    def not_builtin(cls, value):
        if value in BUILTIN_KEYS:
            raise ValueError("不能覆盖内置公开数据源编号")
        return value

    @model_validator(mode="after")
    def valid(self):
        if not self.name.isprintable():
            raise ValueError("数据源名称必须为单行文本")
        url = _valid_url(self.url, allow_http=self.kind in ("json_api", "ai_sales"))
        self.url = url.rstrip("/") if self.kind == "ai_sales" else url
        if self.link_pattern:
            try:
                re.compile(self.link_pattern)
            except re.error as exc:
                raise ValueError("link_pattern 正则表达式无效") from exc
        if self.auth_header and not HEADER_RE.fullmatch(self.auth_header):
            raise ValueError("认证请求头名称无效")
        if self.auth_token and (not self.auth_token.isascii() or not self.auth_token.isprintable()):
            raise ValueError("认证凭据格式无效")
        self.config = _validate_config(self.kind, self.config)
        self.keywords = _validate_keywords(self.keywords)
        if self.auth_token and not self.auth_header:
            self.auth_header = "Authorization"
        return self


class SourceUpdate(Input):
    name: str = Field(min_length=1, max_length=40)
    kind: Literal["rss", "json_api", "ai_sales"]
    url: str = Field(min_length=8, max_length=500)
    link_pattern: str = Field(default="", max_length=160)
    config: dict[str, Any] = Field(default_factory=dict)
    auth_header: str = Field(default="", max_length=40)
    keywords: list[str] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def valid(self):
        if not self.name.isprintable():
            raise ValueError("数据源名称必须为单行文本")
        url = _valid_url(self.url, allow_http=self.kind in ("json_api", "ai_sales"))
        self.url = url.rstrip("/") if self.kind == "ai_sales" else url
        if self.link_pattern:
            try:
                re.compile(self.link_pattern)
            except re.error as exc:
                raise ValueError("link_pattern 正则表达式无效") from exc
        if self.auth_header and not HEADER_RE.fullmatch(self.auth_header):
            raise ValueError("认证请求头名称无效")
        self.config = _validate_config(self.kind, self.config)
        self.keywords = _validate_keywords(self.keywords)
        return self


class SourceSwitch(Input):
    enabled: bool


class SourceRotate(Input):
    auth_token: str = Field(default="", max_length=512)
    auth_header: str = Field(default="", max_length=40)

    @model_validator(mode="after")
    def valid(self):
        if self.auth_header and not HEADER_RE.fullmatch(self.auth_header):
            raise ValueError("认证请求头名称无效")
        if self.auth_token and (not self.auth_token.isascii() or not self.auth_token.isprintable()):
            raise ValueError("认证凭据格式无效")
        return self


def _is_private_host(host):
    h = (host or "").lower()
    if any(h == suffix.lstrip(".") or h.endswith(suffix) for suffix in BLOCKED_HOSTS):
        return True
    try:
        addr = ipaddress.ip_address(h)
        return bool(addr.is_private or addr.is_loopback or addr.is_link_local
                    or addr.is_multicast or addr.is_reserved or addr.is_unspecified)
    except ValueError:
        return False


def _same_site(host_a, host_b):
    a, b = host_a.lower(), host_b.lower()
    if a == b:
        return True
    pa, pb = a.split("."), b.split(".")
    return len(pa) >= 2 and len(pb) >= 2 and pa[-2:] == pb[-2:]


def view(row, *, include_secret=False):
    cfg = json.loads(row.config or "{}") if isinstance(row.config, str) else dict(row.config or {})
    kw = json.loads(row.keywords or "[]") if isinstance(row.keywords, str) else list(row.keywords or [])
    data = {
        "id": row.id,
        "workspace_id": row.workspace_id,
        "key": row.key,
        "name": row.name,
        "kind": row.kind,
        "url": row.url,
        "link_pattern": row.link_pattern,
        "config": cfg,
        "auth_header": row.auth_header,
        "key_hint": row.key_hint,
        "has_secret": bool(row.secret),
        "keywords": kw,
        "enabled": bool(row.enabled),
        "builtin": False,
        "revision": row.revision,
        "created_by": row.created_by,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }
    if include_secret:
        data["_secret"] = row.secret
    return data


def builtin_catalog():
    from . import research as rs
    return {
        key: {
            "id": f"builtin:{key}",
            "key": key,
            "name": value[0],
            "kind": "rss",
            "url": value[1],
            "link_pattern": value[2],
            "config": {},
            "auth_header": "",
            "key_hint": "",
            "has_secret": False,
            "keywords": [],
            "enabled": True,
            "builtin": True,
            "revision": 1,
        }
        for key, value in rs.FEEDS.items()
    }


def public_spec(spec):
    """Strip secret material before storing source metadata in run checkpoints."""
    if not spec:
        return None
    return {
        "key": spec["key"],
        "name": spec["name"],
        "kind": spec["kind"],
        "url": spec["url"],
        "link_pattern": spec.get("link_pattern") or "",
        "config": spec.get("config") or {},
        "builtin": bool(spec.get("builtin")),
    }


def resolve_catalog(c, workspace="default", *, include_disabled=False, include_secret=False):
    catalog = builtin_catalog()
    sql = "SELECT * FROM data_sources WHERE workspace_id=:ws"
    if not include_disabled:
        sql += " AND enabled=1"
    rows = query(c, sql + " ORDER BY created_at ASC, key ASC", ws=workspace).mappings().all()
    for row in rows:
        catalog[row.key] = view(row, include_secret=include_secret)
    return catalog


def safe_source_link(spec, url):
    if not spec or not url:
        return False
    if spec.get("builtin"):
        from . import research as rs
        return rs.safe_link(spec["key"], url)
    try:
        if not url.isascii() or re.search(r"[\s\\]", url):
            return False
        parts = urlsplit(url)
        origin = urlsplit(spec["url"])
        if parts.username or parts.password or ".." in parts.path.split("/"):
            return False
        kind = spec["kind"]
        cfg = spec.get("config") or {}
        if kind == "rss":
            if parts.scheme != "https" or not parts.hostname or parts.fragment:
                return False
            pattern = spec.get("link_pattern") or ""
            if pattern:
                return (parts.netloc == origin.netloc and not parts.query
                        and re.fullmatch(pattern, parts.path) is not None)
            allowed_hosts = cfg.get("allowed_hosts") or []
            if allowed_hosts:
                return parts.hostname.lower() in allowed_hosts
            if cfg.get("allow_external_links"):
                return not _is_private_host(parts.hostname)
            return _same_site(parts.hostname, origin.hostname or "")
        # json_api and ai_sales
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        if parts.netloc == origin.netloc:
            return True
        if kind == "json_api" and cfg.get("allow_external_links"):
            return parts.scheme == "https" and not _is_private_host(parts.hostname)
        return False
    except (ValueError, TypeError):
        return False


def can_scrape_article(spec, url):
    if not spec or spec.get("kind") != "rss":
        return False
    if spec.get("builtin"):
        return True
    parts = urlsplit(url)
    origin = urlsplit(spec["url"])
    cfg = spec.get("config") or {}
    allowed_hosts = cfg.get("allowed_hosts") or []
    if allowed_hosts:
        return (parts.hostname or "").lower() in allowed_hosts
    return _same_site(parts.hostname or "", origin.hostname or "")


def _auth_headers(spec):
    headers = {"User-Agent": "AgentOS-Reader/1.0", "Accept-Encoding": "identity"}
    blob = spec.get("_secret") or ""
    if not blob:
        return headers
    token = vault.decrypt(blob)
    header_name = spec.get("auth_header") or "Authorization"
    cfg = spec.get("config") or {}
    scheme = cfg.get("auth_scheme", "bearer")
    if header_name.lower() == "authorization" and scheme == "bearer" and not token.lower().startswith("bearer "):
        headers[header_name] = f"Bearer {token}"
    else:
        headers[header_name] = token
    return headers


def request_text(url, *, headers=None, params=None, timeout_ms=8000):
    buf = bytearray()
    start = time.monotonic()
    read_s = max(1.0, min(15.0, timeout_ms / 1000.0))
    deadline = max(12.0, read_s + 4.0)
    hdrs = dict(headers or {"User-Agent": "AgentOS-Reader/1.0", "Accept-Encoding": "identity"})
    with httpx.stream("GET", url, params=params, timeout=httpx.Timeout(read_s, connect=min(4.0, read_s)),
                      follow_redirects=False, trust_env=False, headers=hdrs) as resp:
        resp.raise_for_status()
        if resp.status_code != 200 or resp.headers.get("content-encoding", "identity") != "identity":
            raise ValueError("不支持的响应")
        for chunk in resp.iter_bytes(32768):
            if len(buf) + len(chunk) > MAX_BYTES or time.monotonic() - start > deadline:
                raise ValueError("响应超限")
            buf.extend(chunk)
    return buf.decode("utf-8-sig")


def _parse_timestamp(value):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)
        return int(num * 1000) if num < 10_000_000_000 else int(num)
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d{10,13}", text):
        num = int(text)
        return num * 1000 if num < 10_000_000_000 else num
    # Try ISO-8601 first
    iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", iso):
            dt = datetime.fromisoformat(iso).replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        pass
    # Try RFC 2822
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            return None
        return int(dt.timestamp() * 1000)
    except (ValueError, TypeError, OverflowError):
        return None


def parse_feed_xml(spec, xml, start, end):
    from . import research as rs
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", xml, re.I):
        raise ValueError("拒绝包含外部声明的订阅")
    root = ET.fromstring(xml)
    rows = []
    valid = 0
    rss_items = root.findall("./channel/item")
    if rss_items:
        for item in rss_items:
            url = (item.findtext("link") or "").strip()
            title = rs.plain(item.findtext("title"), 160)
            if not title or not safe_source_link(spec, url):
                continue
            ts = _parse_timestamp(item.findtext("pubDate") or item.findtext(DC_DATE))
            if ts is None:
                continue
            valid += 1
            if start <= ts < end:
                rows.append(dict(key=spec["key"], source=spec["name"], title=title, url=url,
                                 description=rs.plain(item.findtext("description")), published_at=ts))
    else:
        atom_entries = root.findall(f"{ATOM_NS}entry") or root.findall("./entry")
        for entry in atom_entries:
            title = rs.plain(entry.findtext(f"{ATOM_NS}title") or entry.findtext("title"), 160)
            links = entry.findall(f"{ATOM_NS}link") or entry.findall("link")
            url = ""
            for link in links:
                rel = link.attrib.get("rel", "alternate")
                href = (link.attrib.get("href") or link.text or "").strip()
                if href and rel == "alternate":
                    url = href
                    break
                if href and not url:
                    url = href
            if not title or not safe_source_link(spec, url):
                continue
            raw_date = (entry.findtext(f"{ATOM_NS}published") or entry.findtext("published")
                        or entry.findtext(f"{ATOM_NS}updated") or entry.findtext("updated"))
            ts = _parse_timestamp(raw_date)
            if ts is None:
                continue
            valid += 1
            if start <= ts < end:
                desc = (entry.findtext(f"{ATOM_NS}summary") or entry.findtext("summary")
                        or entry.findtext(f"{ATOM_NS}content") or entry.findtext("content"))
                rows.append(dict(key=spec["key"], source=spec["name"], title=title, url=url,
                                 description=rs.plain(desc), published_at=ts))
    if not valid:
        raise ValueError("没有可解析的来源")
    return sorted(rows, key=lambda item: item["published_at"], reverse=True)[:100]


def _dig(obj, path):
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _fetch_json_api(spec, start, end):
    from . import research as rs
    cfg = spec.get("config") or {}
    headers = _auth_headers(spec)
    headers["Accept"] = "application/json"
    params = cfg.get("query_params") or None
    timeout_ms = cfg.get("timeout_ms", 8000)
    raw_text = request_text(spec["url"], headers=headers, params=params, timeout_ms=timeout_ms)
    data = json.loads(raw_text)
    items = _dig(data, cfg.get("items_path", ""))
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        raise ValueError("JSON 接口返回的数据路径不是列表")
    title_field = cfg.get("title_field", "title")
    fact_field = cfg.get("fact_field", "summary")
    url_field = cfg.get("url_field", "url")
    date_field = cfg.get("date_field", "")
    id_field = cfg.get("id_field", "id")
    origin = urlsplit(spec["url"])
    base_url = f"{origin.scheme}://{origin.netloc}{origin.path or '/'}"
    rows = []
    for idx, entry in enumerate(items[:100]):
        if not isinstance(entry, dict):
            continue
        title = rs.plain(str(_dig(entry, title_field) or entry.get("name")
                             or entry.get("subject") or ""), 160)
        fact = rs.plain(str(_dig(entry, fact_field) or entry.get("description")
                            or entry.get("fact") or entry.get("content") or title), 180)
        if not title:
            continue
        raw_url = str(_dig(entry, url_field) or entry.get("link") or "").strip()
        if raw_url.startswith("/"):
            raw_url = f"{origin.scheme}://{origin.netloc}{raw_url}"
        if not raw_url:
            item_id = _dig(entry, id_field) or idx + 1
            raw_url = f"{base_url}#item-{re.sub(r'[^A-Za-z0-9_-]', '', str(item_id))}"
        if not safe_source_link(spec, raw_url):
            continue
        ts = _parse_timestamp(_dig(entry, date_field)) if date_field else None
        if ts is None:
            ts = max(start, end - (idx + 1) * 1000)
        if start <= ts < end:
            rows.append(dict(key=spec["key"], source=spec["name"], title=title, url=raw_url,
                             description=fact, published_at=ts, structured=True))
    return sorted(rows, key=lambda item: item["published_at"], reverse=True)[:100]


def _yuan(cents):
    try:
        val = int(cents or 0)
    except (ValueError, TypeError):
        val = 0
    return f"¥{val / 100:,.2f}"


def _ai_sales_get(spec, path, params=None):
    headers = _auth_headers(spec)
    headers["Accept"] = "application/json"
    timeout_ms = (spec.get("config") or {}).get("timeout_ms", 8000)
    base = spec["url"].rstrip("/")
    text = request_text(base + path, headers=headers, params=params, timeout_ms=timeout_ms)
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("AI_Sales 接口返回结构异常")
    return data


def _snap_days(days):
    if days <= 7:
        return 7
    if days <= 14:
        return 14
    return 30


def _ai_sales_deals_rows(spec, data, base, anchor):
    from . import research as rs
    stages = data.get("stages") or ["需求确认", "方案演示", "商务报价", "签约洽谈", "赢单", "输单"]
    today = str(data.get("today") or "")
    rows_raw = data.get("rows") or []
    out = []
    open_yuan = _yuan(data.get("open_cents", 0))
    won_yuan = _yuan(data.get("won", 0))
    late_count = int(data.get("late", 0) or 0)
    out.append(dict(
        key=spec["key"], source=spec["name"],
        title=rs.plain(f"销售商机漏斗汇总（在途 {open_yuan}，超期 {late_count} 笔）", 160),
        url=f"{base}/deals#summary",
        description=rs.plain(
            f"截至 {today or '当前'}，在途商机总额 {open_yuan}，已赢单 {won_yuan}，"
            f"预计签约超期 {late_count} 笔，当前列表共 {len(rows_raw)} 笔商机。", 180),
        published_at=anchor,
        structured=True,
    ))
    for idx, d in enumerate(rows_raw[:80]):
        st_idx = int(d.get("stage", 0) or 0)
        st_name = stages[st_idx] if 0 <= st_idx < len(stages) else f"阶段{st_idx}"
        expected = str(d.get("expected") or "")
        is_late = bool(st_idx < 4 and today and expected and expected < today)
        company = str(d.get("company") or "未知客户")
        title_txt = str(d.get("title") or "商机")
        person = str(d.get("person") or d.get("owner") or "未分配")
        cid = d.get("customer_id")
        did = d.get("id") or idx + 1
        url = f"{base}/profile/{cid}#deal-{did}" if cid else f"{base}/deals#deal-{did}"
        prefix = "[超期商机] " if is_late else "[在途商机] " if st_idx < 4 else "[已结商机] "
        fact = (f"客户 {company} 商机「{title_txt}」处于{st_name}，金额 {_yuan(d.get('cents'))}，"
                f"预计签约 {expected or '未填'}，负责人 {person}"
                + ("（已超期）" if is_late else "") + "。")
        out.append(dict(
            key=spec["key"], source=spec["name"],
            title=rs.plain(f"{prefix}{company} · {title_txt}（{st_name}）", 160),
            url=url,
            description=rs.plain(fact, 180),
            published_at=anchor - (idx + 1) * 1000,
            structured=True,
        ))
    return out


def _ai_sales_dashboard_rows(spec, data, base, anchor):
    from . import research as rs
    cockpit = data.get("cockpit") or {}
    summary = data.get("summary") or []
    days = data.get("days", 7)
    out = [dict(
        key=spec["key"], source=spec["name"],
        title=rs.plain(f"销售管理驾驶舱（近 {days} 天风险汇总）", 160),
        url=f"{base}/dashboard#cockpit",
        description=rs.plain(
            f"高优未处理待办 {cockpit.get('high_priority_unhandled', 0)} 条，"
            f"预计签约超期商机 {cockpit.get('overdue_expected_deals', 0)} 笔，"
            f"待复查客户 {cockpit.get('waiting_review', 0)} 位，"
            f"回执待核对 {cockpit.get('unknown_deliveries', 0)} 条。", 180),
        published_at=anchor,
        structured=True,
    )]
    for idx, rep in enumerate(summary[:40]):
        name = str(rep.get("name") or rep.get("owner") or "销售")
        fact = (f"负责人 {name}：负责客户 {rep.get('total', 0)} 位，待审任务 {rep.get('pending', 0)} 条，"
                f"超期 {rep.get('overdue', 0)} 条，高优 {rep.get('high_priority', 0)} 条，"
                f"待核对回执 {rep.get('unknown_deliveries', 0)} 条。")
        out.append(dict(
            key=spec["key"], source=spec["name"],
            title=rs.plain(f"销售团队跟进概况 · {name}（超期 {rep.get('overdue', 0)} / 高优 {rep.get('high_priority', 0)}）", 160),
            url=f"{base}/dashboard#rep-{idx + 1}",
            description=rs.plain(fact, 180),
            published_at=anchor - (idx + 1) * 1000,
            structured=True,
        ))
    return out


def _ai_sales_queue_rows(spec, data, base, anchor):
    from . import research as rs
    counts = data.get("counts") or {}
    items = data.get("items") or []
    bucket_label = {"priority": "高优", "normal": "常规", "hold": "暂缓"}
    out = [dict(
        key=spec["key"], source=spec["name"],
        title=rs.plain(f"销售优先队列汇总（高优 {counts.get('priority', 0)} / 暂缓 {counts.get('hold', 0)}）", 160),
        url=f"{base}/studio/#desk",
        description=rs.plain(
            f"截至 {data.get('today') or '当前'}，待处理跟进共 {counts.get('total', len(items))} 条："
            f"高优 {counts.get('priority', 0)} 条、常规 {counts.get('normal', 0)} 条、"
            f"暂缓/风险 {counts.get('hold', 0)} 条。", 180),
        published_at=anchor,
        structured=True,
    )]
    for idx, item in enumerate(items[:60]):
        company = str(item.get("company") or "未知客户")
        contact = str(item.get("contact") or "")
        bucket = bucket_label.get(item.get("bucket"), str(item.get("bucket") or "待办"))
        overdue = int(item.get("overdue_days", 0) or 0)
        reasons = "；".join(str(x) for x in (item.get("reasons") or [])[:2])
        action = str(item.get("recommended_action") or "")
        cid = item.get("customer_id") or item.get("cid")
        tid = item.get("task_id") or item.get("id") or idx + 1
        url = f"{base}/profile/{cid}#task-{tid}" if cid else f"{base}/studio/#desk-task-{tid}"
        fact = (f"客户 {company}{'（' + contact + '）' if contact else ''} 处于{bucket}队列，"
                f"回访日 {item.get('due') or '未填'}"
                + (f"（逾期 {overdue} 天）" if overdue > 0 else "")
                + (f"，依据：{reasons.rstrip('。')}" if reasons else "")
                + (f"，建议：{action.rstrip('。')}" if action else "") + "。")
        out.append(dict(
            key=spec["key"], source=spec["name"],
            title=rs.plain(f"[{bucket}跟进] {company} · {item.get('subject') or '待跟进客户'}", 160),
            url=url,
            description=rs.plain(fact, 180),
            published_at=anchor - (idx + 1) * 1000,
            structured=True,
        ))
    return out


def _ai_sales_customers_rows(spec, data, base, anchor):
    from . import research as rs
    customers = data.get("customers") or []
    out = []
    for idx, cust in enumerate(customers[:80]):
        company = str(cust.get("company") or "未知客户")
        contact = str(cust.get("contact") or "")
        due = str(cust.get("due") or "")
        note = rs.plain(str(cust.get("note") or ""), 100)
        cid = cust.get("id")
        url = f"{base}/profile/{cid}" if cid else f"{base}/customers"
        status = "已禁联" if cust.get("blocked") else "跟进中"
        fact = (f"客户 {company}{'（' + contact + '）' if contact else ''} 状态：{status}，"
                f"下次跟进日 {due or '未填'}" + (f"，沟通摘要：{note.rstrip('。')}" if note else "") + "。")
        out.append(dict(
            key=spec["key"], source=spec["name"],
            title=rs.plain(f"客户动态 · {company}（跟进日 {due or '未填'}）", 160),
            url=url,
            description=rs.plain(fact, 180),
            published_at=anchor - (idx + 1) * 1000,
            structured=True,
        ))
    return out


def _ai_sales_knowledge_rows(spec, data, base, anchor):
    from . import research as rs
    articles = data.get("articles") or []
    out = []
    for idx, art in enumerate(articles[:60]):
        title = rs.plain(str(art.get("title") or "企业知识"), 160)
        content = rs.plain(str(art.get("content") or ""), 150)
        keyword = str(art.get("keyword") or "")
        fact = (f"关键词「{keyword}」：" if keyword else "") + content
        aid = art.get("id") or idx + 1
        out.append(dict(
            key=spec["key"], source=spec["name"],
            title=title,
            url=f"{base}/knowledge#article-{aid}",
            description=rs.plain(fact, 180),
            published_at=anchor - (idx + 1) * 1000,
            structured=True,
        ))
    return out


def _fetch_ai_sales(spec, cfg, start, end):
    scfg = spec.get("config") or {}
    dataset = scfg.get("dataset", "deals")
    base = spec["url"].rstrip("/")
    anchor = max(start, end - 1000)
    rows = []
    if dataset == "deals":
        stage = str(scfg.get("stage", "active"))
        data = _ai_sales_get(spec, "/api/v1/deals", {"stage": stage, "page_size": "100"})
        rows = _ai_sales_deals_rows(spec, data, base, anchor)
    elif dataset == "dashboard":
        days = scfg.get("days") or _snap_days(int(cfg.get("days", 7)))
        data = _ai_sales_get(spec, "/api/v1/dashboard", {"days": str(days)})
        rows = _ai_sales_dashboard_rows(spec, data, base, anchor)
    elif dataset == "priority_queue":
        bucket = str(scfg.get("bucket", "all"))
        data = _ai_sales_get(spec, "/api/v1/priority-queue",
                             {"bucket": bucket, "page_size": "50", "include_body": "false"})
        rows = _ai_sales_queue_rows(spec, data, base, anchor)
    elif dataset == "customers":
        data = _ai_sales_get(spec, "/api/v1/customers", {"page_size": "100"})
        rows = _ai_sales_customers_rows(spec, data, base, anchor)
    elif dataset == "knowledge":
        data = _ai_sales_get(spec, "/api/v1/knowledge")
        rows = _ai_sales_knowledge_rows(spec, data, base, anchor)
    elif dataset == "overview":
        deals_data = _ai_sales_get(spec, "/api/v1/deals", {"stage": "active", "page_size": "50"})
        dash_data = _ai_sales_get(spec, "/api/v1/dashboard", {"days": str(_snap_days(int(cfg.get("days", 7))))})
        rows = (_ai_sales_dashboard_rows(spec, dash_data, base, anchor)[:3]
                + _ai_sales_deals_rows(spec, deals_data, base, anchor - 5000))
    return [r for r in rows if safe_source_link(spec, r["url"])][:100]


def fetch_source(spec, cfg, start, end):
    """Fetch and normalize items for a single resolved source descriptor."""
    from . import research as rs
    if spec.get("builtin"):
        key = spec["key"]
        try:
            content = rs.fetch(key, rs.FEEDS[key][1])
        except (httpx.TimeoutException, httpx.ConnectError):
            content = rs.fetch(key, rs.FEEDS[key][1])
        return rs.parse_feed(key, content, start, end)
    kind = spec["kind"]
    if kind == "rss":
        headers = _auth_headers(spec)
        timeout_ms = (spec.get("config") or {}).get("timeout_ms", 8000)
        try:
            content = request_text(spec["url"], headers=headers, timeout_ms=timeout_ms)
        except (httpx.TimeoutException, httpx.ConnectError):
            content = request_text(spec["url"], headers=headers, timeout_ms=timeout_ms)
        return parse_feed_xml(spec, content, start, end)
    if kind == "json_api":
        try:
            return _fetch_json_api(spec, start, end)
        except (httpx.TimeoutException, httpx.ConnectError):
            return _fetch_json_api(spec, start, end)
    if kind == "ai_sales":
        try:
            return _fetch_ai_sales(spec, cfg, start, end)
        except (httpx.TimeoutException, httpx.ConnectError):
            return _fetch_ai_sales(spec, cfg, start, end)
    raise ValueError("不支持的数据源类型")


def _get_row(c, workspace, sid):
    row = one(c, "SELECT * FROM data_sources WHERE id=:id AND workspace_id=:ws",
              id=sid, ws=workspace)
    if not row:
        raise HTTPException(404, "找不到数据源")
    return row


def install(api, engine, mutate):
    @api.get("/v1/sources/presets")
    def list_presets(request: Request):
        auth.need(request, "read")
        return PRESETS

    @api.get("/v1/sources")
    def list_sources(request: Request, include_builtin: bool = False, include_disabled: bool = True):
        ctx = auth.need(request, "read")
        with engine.connect() as c:
            sql = "SELECT * FROM data_sources WHERE workspace_id=:ws"
            if not include_disabled:
                sql += " AND enabled=1"
            rows = query(c, sql + " ORDER BY created_at DESC, key ASC",
                         ws=ctx["workspace_id"]).mappings().all()
            custom = [view(r) for r in rows]
            if include_builtin:
                return list(builtin_catalog().values()) + custom
            return custom

    @api.post("/v1/sources", status_code=201)
    def create_source(body: SourceCreate, request: Request, idempotency_key: str = Header()):
        ctx = auth.need(request, "admin")
        secret_blob, hint_val = "", ""
        if body.auth_token:
            try:
                secret_blob = vault.encrypt(body.auth_token)
            except vault.VaultError as exc:
                raise HTTPException(409, str(exc))
            hint_val = vault.hint(body.auth_token)

        def operation(c):
            if one(c, "SELECT id FROM data_sources WHERE workspace_id=:ws AND key=:k",
                   ws=ctx["workspace_id"], k=body.key):
                raise HTTPException(409, "当前工作区已存在同编号数据源")
            sid = uid()
            ts = now()
            query(c, """INSERT INTO data_sources
                (id,workspace_id,key,name,kind,url,link_pattern,config,auth_header,secret,
                 key_hint,keywords,enabled,revision,created_by,created_at,updated_at)
                VALUES(:id,:ws,:key,:name,:kind,:url,:lp,:cfg,:ah,:sec,:hint,:kw,1,1,:by,:ts,:ts)""",
                  id=sid, ws=ctx["workspace_id"], key=body.key, name=body.name, kind=body.kind,
                  url=body.url, lp=body.link_pattern, cfg=json.dumps(body.config, sort_keys=True, ensure_ascii=False),
                  ah=body.auth_header, sec=secret_blob, hint=hint_val,
                  kw=json.dumps(body.keywords, ensure_ascii=False), by=ctx["user_id"], ts=ts)
            return view(one(c, "SELECT * FROM data_sources WHERE id=:id", id=sid))

        token_digest = (auth.sensitive_digest(body.auth_token, f"source.create:{body.key}")
                        if body.auth_token else "")
        audit_payload = ["source.create", body.key, body.name, body.kind, body.url,
                         body.link_pattern, body.config, body.auth_header, hint_val,
                         body.keywords, token_digest]
        return mutate(engine, idempotency_key, audit_payload, operation, ctx, request.state.id)

    @api.put("/v1/sources/{sid}")
    def update_source(sid: str, body: SourceUpdate, request: Request,
                      idempotency_key: str = Header(), if_match: int = Header()):
        ctx = auth.need(request, "admin")

        def operation(c):
            row = _get_row(c, ctx["workspace_id"], sid)
            if row.revision != if_match:
                raise HTTPException(409, "数据源版本已变化，请刷新")
            query(c, """UPDATE data_sources SET name=:name,kind=:kind,url=:url,
                link_pattern=:lp,config=:cfg,auth_header=:ah,keywords=:kw,
                revision=revision+1,updated_at=:ts
                WHERE id=:id AND workspace_id=:ws AND revision=:rev""",
                  name=body.name, kind=body.kind, url=body.url, lp=body.link_pattern,
                  cfg=json.dumps(body.config, sort_keys=True, ensure_ascii=False),
                  ah=body.auth_header or row.auth_header,
                  kw=json.dumps(body.keywords, ensure_ascii=False), ts=now(),
                  id=sid, ws=ctx["workspace_id"], rev=if_match)
            return view(one(c, "SELECT * FROM data_sources WHERE id=:id", id=sid))

        return mutate(engine, idempotency_key,
                      ["source.update", sid, if_match, body.model_dump()], operation, ctx,
                      request.state.id)

    @api.post("/v1/sources/{sid}/switch")
    def switch_source(sid: str, body: SourceSwitch, request: Request,
                      idempotency_key: str = Header(), if_match: int = Header()):
        ctx = auth.need(request, "admin")

        def operation(c):
            row = _get_row(c, ctx["workspace_id"], sid)
            if row.revision != if_match:
                raise HTTPException(409, "数据源版本已变化，请刷新")
            query(c, """UPDATE data_sources SET enabled=:on,revision=revision+1,updated_at=:ts
                WHERE id=:id AND workspace_id=:ws AND revision=:rev""",
                  on=int(body.enabled), ts=now(), id=sid, ws=ctx["workspace_id"], rev=if_match)
            return view(one(c, "SELECT * FROM data_sources WHERE id=:id", id=sid))

        return mutate(engine, idempotency_key, ["source.switch", sid, body.enabled, if_match],
                      operation, ctx, request.state.id)

    @api.post("/v1/sources/{sid}/rotate")
    def rotate_source(sid: str, body: SourceRotate, request: Request,
                      idempotency_key: str = Header(), if_match: int = Header()):
        ctx = auth.need(request, "admin")
        secret_blob, hint_val = "", ""
        if body.auth_token:
            try:
                secret_blob = vault.encrypt(body.auth_token)
            except vault.VaultError as exc:
                raise HTTPException(409, str(exc))
            hint_val = vault.hint(body.auth_token)

        def operation(c):
            row = _get_row(c, ctx["workspace_id"], sid)
            if row.revision != if_match:
                raise HTTPException(409, "数据源版本已变化，请刷新")
            header = body.auth_header or (row.auth_header or ("Authorization" if body.auth_token else ""))
            query(c, """UPDATE data_sources SET secret=:sec,key_hint=:hint,auth_header=:ah,
                revision=revision+1,updated_at=:ts
                WHERE id=:id AND workspace_id=:ws AND revision=:rev""",
                  sec=secret_blob, hint=hint_val, ah=header, ts=now(),
                  id=sid, ws=ctx["workspace_id"], rev=if_match)
            return view(one(c, "SELECT * FROM data_sources WHERE id=:id", id=sid))

        token_digest = (auth.sensitive_digest(body.auth_token, f"source.rotate:{sid}:{if_match}")
                        if body.auth_token else "cleared")
        return mutate(engine, idempotency_key,
                      ["source.rotate", sid, if_match, body.auth_header, hint_val, token_digest],
                      operation, ctx, request.state.id)

    @api.post("/v1/sources/{sid}/test")
    def test_source(sid: str, request: Request):
        from . import research as rs
        ctx = auth.need(request, "admin")
        with engine.connect() as c:
            row = _get_row(c, ctx["workspace_id"], sid)
            spec = view(row, include_secret=True)
        end = now()
        start = end - 7 * DAY
        try:
            items = fetch_source(spec, {"days": 7, "limit": 3}, start, end)
            return {
                "ok": True,
                "key": spec["key"],
                "name": spec["name"],
                "kind": spec["kind"],
                "count": len(items),
                "reason": None,
                "samples": [
                    {"title": x["title"], "fact": x["description"],
                     "url": x["url"], "published_at": x["published_at"]}
                    for x in items[:3]
                ],
            }
        except (httpx.HTTPError, ET.ParseError, ValueError, UnicodeError, vault.VaultError) as exc:
            reason = str(exc) if isinstance(exc, vault.VaultError) else rs.failure_reason(exc)
            return {
                "ok": False,
                "key": spec["key"],
                "name": spec["name"],
                "kind": spec["kind"],
                "count": 0,
                "reason": reason,
                "samples": [],
            }
