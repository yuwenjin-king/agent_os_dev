"""Read-only public research tools with fixed destinations and bounded extraction."""
import html
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from fastapi import HTTPException
import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Literal

from . import sources, vault
from .db import digest, now, query
from .pipeline import DAY

TOPIC = "公开调研"
STAGES = ["plan", "discover", "rank", "read", "compose", "verify"]
# Article paths must match the publisher's public story namespace.
FEEDS = {
    "openai": ("OpenAI", "https://openai.com/news/rss.xml", r"/index/[\w-]+/?"),
    "hf": ("Hugging Face", "https://huggingface.co/blog/feed.xml", r"/blog/(?:[\w-]+/)?[\w-]+/?"),
    "ithome": ("IT之家", "https://www.ithome.com/rss/", r"/\d+/\d+/\d+\.htm"),
    "tc": ("TechCrunch", "https://techcrunch.com/category/artificial-intelligence/feed/",
           r"/\d{4}/\d{2}/\d{2}/[\w-]+/?"),
}
GROUPS = [
    ("智能体","agent","agents","agentic"),
    ("人工智能","ai","artificial intelligence","生成式"),
    ("大模型","模型","model","llm","models","gpt","claude","gemini","qwen","deepseek"),
    ("推理","inference","reasoning"),
    ("开源","open source","open-source","open weights"),
    ("算力","gpu","芯片","chip","nvidia","英伟达"),
    ("融资","funding","raises","investment"),
    ("机器人","robot","robotics"),
    ("开发工具","开发者","developer","coding","编程","代码"),
    ("多模态","multimodal","视频","video","image","图像"),
    ("教育","education","learning"),
    ("价格","定价","成本","cost","pricing","price"),
    ("政策","regulation","policy","监管"),
    ("发布","推出","launch","release","introducing","announcing"),
    ("销售","sales","商机","deal","deals","漏斗","管线","pipeline"),
    ("客户","customer","customers","跟进","follow-up","回访"),
    ("超期","逾期","overdue","late","风险","risk","待核对","unknown"),
    ("审批","待办","pending","priority","优先","看板","dashboard","驾驶舱"),
    ("报价","签约","演示","试用","赢单","输单","金额","预算"),
]
STOP = {"please","about","latest","news","the","and","for","from","recent","with","today","new"}


class ResearchConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    topic: Literal["公开调研"]
    name: str = Field(min_length=1,max_length=32,pattern=r"^[\w \-]+$")
    goal: str = Field(min_length=2,max_length=160)
    feeds: list[str] = Field(min_length=2,max_length=8)
    strategy: Literal["fixed","adaptive"] = "fixed"
    days: int = Field(default=7,ge=1,le=30)
    limit: int = Field(default=3,ge=1,le=5)

    @model_validator(mode="after")
    def valid(self):
        if (len(set(self.feeds))!=len(self.feeds) or not self.goal.isprintable()
                or not all(sources.KEY_RE.fullmatch(f) for f in self.feeds)):
            raise ValueError("请选择不同来源并输入单行目标")
        if not keywords(self.goal):
            raise ValueError("请输入明确的研究主题")
        return self


def validate_feeds(c, workspace, cfg):
    catalog = sources.resolve_catalog(c, workspace)
    feeds = cfg.feeds if isinstance(cfg, ResearchConfig) else cfg["feeds"]
    missing = [key for key in feeds if key not in catalog]
    if missing:
        raise HTTPException(422, "包含未知或已停用的数据源：" + "、".join(missing))
    return catalog


def match(term, text):
    if term.isascii():
        return re.search(r"(?<![a-z0-9])"+re.escape(term)+r"(?![a-z0-9])", text) is not None
    return term in text


def quoted_terms(goal):
    return re.findall(r'["“]([^"”]{1,60})["”]',goal.casefold())


def keywords(goal):
    text = goal.casefold()
    exact = quoted_terms(goal)
    if exact:
        return [[term.strip()] for term in exact if term.strip()][:8]
    groups = [list(g) for g in GROUPS if any(match(t,text) for t in g)]
    known = {t for g in groups for t in g}
    for word in re.findall(r"[a-z][a-z0-9.+-]+",text):
        word = word.rstrip(".")
        if word and word not in known and word not in STOP:
            groups.append([word])
            known.add(word)
    if not groups or all(g[0]=="发布" for g in groups):
        words = re.split(r"发布|推出|跟踪|关注|研究|了解|分析|比较|调研|最新|[和与的及、，。\s]|动态|进展|趋势|最近",text)
        groups = [[w] for w in words if len(w)>=2 and re.search(r"[\u3400-\u9fff]",w)]
    return groups[:8]


def plan(cfg):
    terms=keywords(cfg["goal"])
    return dict(terms=terms,summary="检索 "+ "、".join(t[0] for t in terms),
                tasks=[f"读取 {len(cfg['feeds'])} 个公开订阅源，限定最近 {cfg['days']} 天",
                       "按主题相关度和发布时间排序，合并重复报道",
                       f"优先覆盖不同来源，核读最多 {cfg['limit']} 篇文章",
                       "逐条核对出处、日期和原文摘录，生成带链接的简报"])


def safe_link(key, url):
    try:
        parts=urlsplit(url)
        origin=urlsplit(FEEDS[key][1])
        return (url.isascii() and not re.search(r"[\s\\]",url) and parts.scheme=="https"
                and parts.netloc==origin.netloc and not parts.query and not parts.fragment
                and re.fullmatch(FEEDS[key][2],parts.path) is not None)
    except (ValueError,TypeError):
        return False


def fetch(key, url):
    if url!=FEEDS[key][1] and not safe_link(key,url):
        raise ValueError("来源未授权")
    buf=bytearray()
    start=time.monotonic()
    with httpx.stream("GET",url,timeout=httpx.Timeout(7,connect=4),follow_redirects=False,
                      trust_env=False,headers={"User-Agent":"AgentOS-Reader/1.0",
                                               "Accept-Encoding":"identity"}) as resp:
        resp.raise_for_status()
        if resp.status_code!=200 or resp.headers.get("content-encoding","identity")!="identity":
            raise ValueError("不支持的响应")
        for chunk in resp.iter_bytes(32768):
            if len(buf)+len(chunk)>3_000_000 or time.monotonic()-start>12:
                raise ValueError("响应超限")
            buf.extend(chunk)
    return buf.decode("utf-8-sig")


def plain(value, size=400):
    return " ".join(html.unescape(re.sub(r"<[^>]{0,1024}>"," ",value or "")).split())[:size]


def parse_feed(key, xml, start, end):
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)",xml,re.I):
        raise ValueError("拒绝包含外部声明的订阅")
    root=ET.fromstring(xml)
    entries=root.findall("./channel/item")
    rows=[]
    valid=0
    for item in entries:
        url=(item.findtext("link") or "").strip()
        title=plain(item.findtext("title"),160)
        if not title or not safe_link(key,url):
            continue
        try:
            date=parsedate_to_datetime(item.findtext("pubDate") or "")
            if date.tzinfo is None:
                continue
            ts=int(date.timestamp()*1000)
        except (ValueError,TypeError,OverflowError):
            continue
        valid+=1
        if start<=ts<end:
            rows.append(dict(key=key,source=FEEDS[key][0],title=title,url=url,
                             description=plain(item.findtext("description")),published_at=ts))
    if not valid:
        raise ValueError("没有可解析的来源")
    return sorted(rows,key=lambda item:item["published_at"],reverse=True)[:100]


def failure_reason(exc):
    # Expose only fixed categories and status codes, never request or page contents.
    if isinstance(exc, httpx.TimeoutException):
        return "请求超时"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.ConnectError):
        return "连接失败"
    if isinstance(exc, httpx.HTTPError):
        return "网络异常"
    if isinstance(exc, (ET.ParseError, UnicodeError)):
        return "内容解析失败"
    return "内容未通过校验"


def discover(state, catalog=None):
    cfg, end = state["config"], state["end"]
    active = catalog if catalog is not None else sources.builtin_catalog()
    specs = dict(state.get("source_specs") or {})

    def read(key):
        spec = active.get(key)
        if not spec:
            name = FEEDS[key][0] if key in FEEDS else key
            return dict(name=name, ok=False, count=0, reason="数据源已停用或不存在"), [], None
        pub = sources.public_spec(spec)
        try:
            rows = sources.fetch_source(spec, cfg, end - cfg["days"] * DAY, end)
            return dict(name=spec["name"], ok=True, count=len(rows)), rows, pub
        except vault.VaultError:
            return dict(name=spec["name"], ok=False, count=0, reason="凭据无法解密"), [], pub
        except (httpx.HTTPError, ET.ParseError, ValueError, UnicodeError) as exc:
            return dict(name=spec["name"], ok=False, count=0, reason=failure_reason(exc)), [], pub

    with ThreadPoolExecutor(max_workers=min(6, max(1, len(cfg["feeds"])))) as pool:
        results = list(pool.map(read, cfg["feeds"]))
    src_list = [s for s, _, _ in results]
    raw = [row for _, entries, _ in results for row in entries]
    for pub in (p for _, _, p in results if p):
        specs[pub["key"]] = pub
    ok = sum(s["ok"] for s in src_list)
    return dict(sources=src_list, raw=raw, source_specs=specs,
                summary=f"成功读取 {ok}/{len(src_list)} 个来源，窗口内 {len(raw)} 条",
                error="有效来源不足两个，已停止生成" if ok < 2 else "")


def rank(state):
    groups=state["terms"]
    primary=[g for g in groups if g[0] not in ("人工智能","发布")]
    def score(row):
        title=row["title"].casefold()
        body=row["description"].casefold()
        if primary and not any(match(t,title+" "+body) for g in primary for t in g):
            return 0
        value=0
        for group in groups:
            factor=1 if group[0] in ("人工智能","发布") else 3
            if any(match(t,title) for t in group):
                value+=4*factor
            elif any(match(t,body) for t in group):
                value+=factor
        return value
    scored=sorted(((score(r),r) for r in state["raw"]),key=lambda x:(x[0],x[1]["published_at"]),reverse=True)
    seen, publishers, first, rest=set(),set(),[],[]
    for points,row in scored:
        title=re.sub(r"\W","",row["title"].casefold())
        if not points or title in seen or row["url"] in seen:
            continue
        seen.update([title,row["url"]])
        (rest if row["key"] in publishers else first).append(row)
        publishers.add(row["key"])
    picks=(first+rest)[:state["config"]["limit"]]
    incomplete=any(not s["ok"] for s in state["sources"])
    return dict(selected=picks,summary=f"去重后有 {len(first)+len(rest)} 条匹配，选取 {len(picks)} 条",
                error="来源不完整且未检索到相关报道" if incomplete and not picks else "")


class Paragraphs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.lines=[]
        self.parts=None
        self.skip=0

    def handle_starttag(self,tag,attrs):
        if tag in ("script","style","nav","aside","footer","noscript"):
            self.skip+=1
        elif tag=="p" and not self.skip:
            self.parts=[]

    def handle_data(self,data):
        if self.parts is not None and not self.skip:
            self.parts.append(data)

    def handle_endtag(self,tag):
        if tag in ("script","style","nav","aside","footer","noscript"):
            self.skip=max(0,self.skip-1)
        elif tag=="p" and self.parts is not None:
            line=plain("".join(self.parts),600)
            if len(line)>=36 and not re.search(r"subscribe|cookie|newsletter|隐私政策|订阅|javascript",line,re.I):
                self.lines.append(line)
            self.parts=None


def excerpt(text):
    sentence=re.split(r"(?<=[。！？])|(?<=[.!?])\s+",text,maxsplit=1)[0]
    if len(sentence)<16:
        sentence=text
    words=sentence.split()
    portion=" ".join(words[:18])
    if len(portion)<=100 and len(words)<=18:
        return portion
    clipped=portion[:100]
    if len(portion)>100 and re.match(r"[a-zA-Z0-9]",portion[100]) and " " in clipped:
        clipped=clipped.rsplit(" ",1)[0]
    return clipped.rstrip(" ，,、")+"…"


def read_articles(state, catalog=None):
    specs = state.get("source_specs") or {}
    active = catalog if catalog is not None else sources.builtin_catalog()

    def extract(row):
        if row.get("structured"):
            fact = plain(row["description"] or row["title"], 180)
            return dict(row, fact=fact, mode="接口数据", accessed_at=now(), fallback_reason=None)
        spec = active.get(row["key"]) or specs.get(row["key"]) or sources.builtin_catalog().get(row["key"])
        mode = "订阅摘要" if row["description"] else "仅标题"
        text = row["description"] or row["title"]
        reason = "未提取到相关正文"
        if spec and not sources.can_scrape_article(spec, row["url"]):
            reason = "外链仅使用订阅摘要"
        else:
            try:
                reader = Paragraphs()
                if not spec or spec.get("builtin"):
                    body_html = fetch(row["key"], row["url"])
                else:
                    body_html = sources.request_text(
                        row["url"],
                        headers=sources._auth_headers(spec),
                        timeout_ms=(spec.get("config") or {}).get("timeout_ms", 8000),
                    )
                reader.feed(body_html)
                if reader.lines:
                    def relevance(line):
                        return sum(any(match(t, line.casefold()) for t in group) for group in state["terms"])
                    best = max(reader.lines[:40], key=relevance)
                    if relevance(best) or any(t in best.casefold() for t in re.findall(r"[a-z]{5,}", row["title"].lower())):
                        text, mode, reason = best, "网页正文", None
            except (httpx.HTTPError, ValueError, UnicodeError, vault.VaultError) as exc:
                reason = str(exc) if isinstance(exc, vault.VaultError) else failure_reason(exc)
        # Keep only short evidence snippets. No full article bodies go into the database.
        fact = excerpt(text)
        return dict(row, fact=fact, mode=mode, accessed_at=now(), fallback_reason=reason)

    with ThreadPoolExecutor(max_workers=5) as pool:
        docs = list(pool.map(extract, state["selected"]))
    evidence = [dict(doc, id=f"S{i}") for i, doc in enumerate(docs, 1)]
    direct = sum(r["mode"] in ("网页正文", "接口数据") for r in evidence)
    return dict(evidence=evidence, summary=f"核读材料 {direct} 篇，使用摘要或标题 {len(evidence) - direct} 篇")


def compose(state):
    return dict(claims=state["evidence"],generator="本地检索与摘录",
                summary=f"整理 {len(state['evidence'])} 条材料，未调用模型")


def md(text):
    return re.sub(r"([\\`*_{}\[\]()<>#!|])",r"\\\1"," ".join(text.split()))


def verify(state):
    def date(t):
        return datetime.fromtimestamp(t/1000,timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    cfg=state["config"]
    refs=state["evidence"]
    claims=state["claims"]
    if len(claims)!=len(refs) or {x["id"] for x in claims}!={x["id"] for x in refs}:
        raise ValueError("来源数量不匹配")
    lines=["# "+md(cfg["name"]),md(cfg["goal"]),state["generator"],
           f"检索窗口为 {date(state['end']-cfg['days']*DAY)} 至 {date(state['end'])}，不含终点。",
           "仅覆盖所选订阅源公开提供的条目。摘录用于定位原文，报道内容未经独立事实核查。"]
    lines.append("来源覆盖　"+"，".join(
        f"{s['name']} {s['count']} 条" for s in state["sources"] if s["ok"]))
    lines.append("检索主题　"+"、".join(md(group[0]) for group in state["terms"]))
    if state.get("planning"):
        lines.append("自适应检索记录")
        lines.extend(md(step) for step in state["planning"]["tasks"])
    missing=[s["name"] + "（" + s.get("reason","读取失败") + "）" for s in state["sources"] if not s["ok"]]
    if missing:
        lines.append("未能读取的来源包括 "+"、".join(missing)+"。")
    if not claims:
        lines.append("所选来源返回的条目中没有匹配结果。")
    specs = state.get("source_specs") or {}
    builtins = sources.builtin_catalog()
    for row in claims:
        ref = next(r for r in refs if r["id"] == row["id"])
        spec = specs.get(row["key"]) or builtins.get(row["key"])
        if not sources.safe_source_link(spec, row["url"]) or any(row.get(k) != v for k, v in ref.items()):
            raise ValueError("引用不符")
        lines.extend([f"## {row['id']}　{md(row['title'])}",
                      f"[{md(row['source'])} 原文]({row['url']})　{date(row['published_at'])}",
                      f"{row['mode']}摘录　{md(row['fact'])}"])
        if row.get("fallback_reason"):
            lines.append("正文读取情况　"+md(row["fallback_reason"]))
        if row.get("impact"):
            lines.append("模型建议　"+md(row["impact"]))
    return dict(body="\n\n".join(lines)+"\n",summary="核对来源、日期和摘录后保存草稿")


def archive(c,run,state):
    owner = query(c, "SELECT workspace_id FROM runs WHERE id=:id", id=run).mappings().first()
    workspace = owner.workspace_id if owner else "default"
    for row in sorted(state["claims"],key=lambda x:x["url"]):
        key = digest(row["url"] if workspace == "default" else workspace + "|" + row["url"])
        query(c,"""INSERT INTO research_library(url_hash,url,title,source,fact,mode,published_at,run_id,workspace_id)
           VALUES(:key,:url,:title,:source,:fact,:mode,:published_at,:run,:ws)
           ON CONFLICT(url_hash) DO UPDATE SET title=:title,fact=:fact,mode=:mode,run_id=:run""",
              **dict(row,key=key,run=run,ws=workspace))
