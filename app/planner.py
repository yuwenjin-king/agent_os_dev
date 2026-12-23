"""Bounded search over the publishers and time window of a published version."""
import json
import re

from pydantic import BaseModel, ConfigDict, Field

from . import gateway, research as rs, sources

STAGES = ["plan", "discover", "rank", "adjust", "expand", "review", "read", "compose", "verify"]
AFFINITY = {
    "openai": ("openai", "gpt", "chatgpt", "大模型", "推理"),
    "hf": ("开源", "推理", "智能体", "hugging face", "多模态", "开发工具"),
    "tc": ("融资", "政策", "人工智能", "智能体", "价格"),
    "ithome": ("国内", "中国", "算力", "机器人", "芯片", "华为", "英伟达"),
}


def stages(cfg):
    return STAGES if cfg.get("strategy") == "adaptive" else rs.STAGES


def _source_name(key, catalog=None):
    if catalog and key in catalog:
        return catalog[key]["name"]
    if key in rs.FEEDS:
        return rs.FEEDS[key][0]
    return key


def names(keys, catalog=None):
    return "、".join(_source_name(k, catalog) for k in keys)


def local_sources(cfg, catalog=None):
    text = cfg["goal"].casefold()

    def weight(key):
        words = list(AFFINITY.get(key, ()))
        if catalog and key in catalog:
            words.extend(catalog[key].get("keywords") or [])
            words.append(catalog[key]["name"].casefold())
        return sum(rs.match(word.casefold(), text) for word in dict.fromkeys(words) if word)

    return sorted(cfg["feeds"], key=weight, reverse=True)[:2]


def preview(cfg, catalog=None):
    base = rs.plan(cfg)
    if cfg.get("strategy") != "adaptive":
        return base
    first = local_sources(cfg, catalog)
    reserve = [k for k in cfg["feeds"] if k not in first]
    extra = "覆盖不足时补查 " + names(reserve, catalog) if reserve else "已选两个来源，无备用来源"
    return dict(base, initial=first, reserve=reserve, strategy="adaptive",
                tasks=[f"先查 {names(first, catalog)}，限定最近 {cfg['days']} 天",
                       base["tasks"][1], extra, *base["tasks"][2:]])


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    feeds: list[str] = Field(min_length=1, max_length=2)
    terms: list[str] = Field(max_length=6)


def propose(engine, job, state, phase, available, coverage=None, catalog=None):
    cfg = state["config"]
    exact = bool(rs.quoted_terms(cfg["goal"]))
    # Suggestions are literal search terms only. Never send article text to the planner.
    count = 2 if phase == "plan" else len(available)
    prompt = (
        '根据目标规划公开调研。只返回 JSON 对象 {"feeds":["来源编号"],"terms":["检索词"]}。'
        f'从可用来源中选 {count} 个不同编号。'
        + ('双引号限定原词，terms 必须为空数组。' if exact else
           '给出最多6个相关中英文检索词或同义词，每词2至32字符，只允许文字、数字、空格、连字符。')
        + ('首轮优先选择相关来源。' if phase == "plan" else '首轮覆盖不足，补充不同的同义词。')
        + json.dumps(dict(goal=cfg["goal"], available={k: _source_name(k, catalog) for k in available},
                          previous=state.get("planning", {}).get("added", []), coverage=coverage), ensure_ascii=False)
    )

    def validate(content):
        obj = Proposal.model_validate_json(re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", content))
        if len(obj.feeds) != count or len(set(obj.feeds)) != count or not set(obj.feeds) <= set(available):
            raise ValueError("来源越界")
        if exact and obj.terms:
            raise ValueError("不能修改限定检索词")
        terms = [t.strip().casefold() for t in obj.terms]
        if any(not re.fullmatch(r"[a-z0-9\u3400-\u9fff][a-z0-9\u3400-\u9fff -]{1,31}", t)
               or t in rs.STOP for t in terms):
            raise ValueError("无效检索词")
        return dict(feeds=obj.feeds, terms=list(dict.fromkeys(terms)))

    return gateway.invoke(engine, job, phase, prompt, validate)


def choose(engine, job, state, phase, available, coverage=None, catalog=None):
    cfg = state["config"]
    groups = state.get("terms") or rs.keywords(cfg["goal"])
    first = phase == "plan"
    keys = local_sources(cfg, catalog) if first else available
    label = "本地规则"
    new = []
    # For exact searches, an expansion has no remaining model decision.
    if job["model"] != "mock" and (first or not rs.quoted_terms(cfg["goal"])):
        label, decision = propose(engine, job, state, phase, available, coverage, catalog=catalog)
        keys = decision["feeds"]
        known = {term for group in groups for term in group}
        new = [term for term in decision["terms"] if term not in known]
    return keys, groups + [[term] for term in new], label, new


def start(engine, job, state, catalog=None):
    cfg = state["config"]
    keys, groups, label, added = choose(engine, job, state, "plan", cfg["feeds"], catalog=catalog)
    summary = f"{label} 首查 {names(keys, catalog)}，检索 " + "、".join(g[0] for g in groups)
    plan = dict(strategy="adaptive", initial=keys, reserve=[k for k in cfg["feeds"] if k not in keys],
                terms=groups, added=added, planner=label, summary=summary, tasks=[summary])
    return dict(terms=groups, planning=plan, summary=summary)


def collect(state, field, catalog=None):
    keys = state["planning"][field]
    if not keys:
        return dict(summary="无需追加来源")
    batch = rs.discover(dict(state, config=dict(state["config"], feeds=keys)), catalog=catalog)
    # A partial first pass can be repaired. Apply the minimum only after merging.
    merged_specs = dict(state.get("source_specs") or {})
    merged_specs.update(batch.get("source_specs") or {})
    return dict(raw=state.get("raw", []) + batch["raw"],
                sources=state.get("sources", []) + batch["sources"],
                source_specs=merged_specs, summary=batch["summary"])


def adjust(engine, job, state, catalog=None):
    plan = state["planning"]
    goal = state["config"]["limit"]
    ok = sum(s["ok"] for s in state["sources"])
    count = len(state["selected"])
    publishers = len({r["key"] for r in state["selected"]})
    coverage = dict(available=ok, selected=count, publishers=publishers, target=goal)
    reason = None
    if ok < 2:
        reason = "有效来源不足两个"
    elif count < goal:
        reason = "入选篇数不足"
    elif publishers < min(2, goal):
        reason = "入选报道来自单一来源"
    extra, groups, label, added = [], state["terms"], "本地规则", []
    if plan["reserve"] and reason:
        extra, groups, label, added = choose(engine, job, state, "adjust", plan["reserve"], coverage, catalog=catalog)
    action = f"{label} 补查 {names(extra, catalog)}" if extra else ("没有备用来源" if reason else "无需补检")
    reason = reason or "已达到覆盖目标"
    summary = f"首轮入选 {count}/{goal} 篇，{reason}，{action}"
    if added:
        summary += "，追加检索词 " + "、".join(added)
    updated = dict(plan, coverage=coverage, reason=reason, extra=extra, terms=groups,
                   tasks=plan["tasks"]+[summary], added=plan["added"]+added, adjustment=label)
    return dict(terms=groups, planning=updated, summary=summary)


def review(state):
    result = rs.rank(state)
    ok = sum(s["ok"] for s in state["sources"])
    if ok < 2:
        result["error"] = "有效来源不足两个，已停止生成"
    summary = f"最终读取 {ok}/{len(state['sources'])} 个来源，" + result["summary"]
    plan = state["planning"]
    return dict(result, summary=summary, planning=dict(plan, tasks=plan["tasks"]+[summary]))


def advance(engine, job, state, stage, catalog=None):
    if stage == "plan":
        return start(engine, job, state, catalog=catalog)
    if stage == "discover":
        return collect(state, "initial", catalog=catalog)
    if stage == "rank":
        return dict(rs.rank(state), error="")
    if stage == "adjust":
        return adjust(engine, job, state, catalog=catalog)
    if stage == "expand":
        return collect(state, "extra", catalog=catalog)
    if stage == "review":
        return review(state)
    raise ValueError("未知调研步骤")
