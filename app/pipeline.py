"""Pure, bounded LangGraph for synthetic briefings. No network or model keys."""
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

SOURCES = ["产业观察站", "产品实验室", "市场周刊"]
RECORDS = {
    "人工智能": [
        ("端侧推理进入试点", "样机在离线模式完成语音转写。", "后续应比较耗电量和云端调用成本。"),
        ("客服助手增加引用", "测试版会在回答后列出支持材料。", "可以抽检引用是否支持具体结论。"),
        ("算力服务调整计费", "模拟供应商推出夜间批处理价格。", "可评估将低时效任务移至夜间。"),
    ],
    "新能源": [
        ("园区储能投运", "样本园区新增两套储能设备。", "需观察高峰购电量的变化。"),
        ("换电站试用新接口", "两款测试车通过接口验证。", "可继续跟踪跨品牌兼容性。"),
        ("社区新增充电位", "三处样本社区开放预约。", "需核查夜间使用率。"),
    ],
    "消费零售": [
        ("社区店延长营业", "测试门店夜间延时一小时。", "应对比客流增量与人工成本。"),
        ("自提柜更新提醒", "新版本支持到期前二次通知。", "可观察逾期率变化。"),
        ("生鲜推出小份装", "试点货架增加单人份包装。", "需跟踪损耗与客单价。"),
    ],
}
STAGES = ["collect", "filter", "compose", "verify"]
DAY = 86_400_000


class State(TypedDict, total=False):
    config: dict
    scenario: str
    end: int
    cursor: int
    sources: list
    raw: list
    evidence: list
    claims: list
    generator: str
    body: str
    summary: str
    error: str


def collect(s):
    mode = s["scenario"]
    rows, sources = [], []
    for i, (title, fact, impact) in enumerate(RECORDS[s["config"]["topic"]]):
        failed = i >= {"partial": 2, "partial_empty": 2, "failure": 1}.get(mode, 3)
        present = not failed and mode not in ("empty", "partial_empty")
        sources.append(dict(name=SOURCES[i], ok=not failed, count=int(present)))
        if present:
            rows.append(dict(id=f"S{i+1}", source=SOURCES[i], title=title, fact=fact,
                             impact=impact, published_at=s["end"] - (i + 1)*3_600_000))
    return dict(raw=rows, sources=sources, summary=f"读取 {len(rows)} 条合成资料")


def select(s):
    seen, evidence = set(), []
    for item in s["raw"]:
        fact = item["fact"].strip()
        if s["end"] - DAY <= item["published_at"] < s["end"] and fact not in seen:
            seen.add(fact)
            evidence.append(item)
    ok = sum(src["ok"] for src in s["sources"])
    error = "采集失败，资料不完整" if ok < 2 or (ok < 3 and not evidence) else ""
    return dict(evidence=evidence, summary=error or f"有效证据 {len(evidence)} 条", error=error)


def compose(s):
    claims = s["evidence"][:s["config"]["limit"]]
    return dict(claims=claims, summary=f"模拟模型生成 {len(claims)} 条重点")


def verify(s):
    from datetime import datetime, timezone
    def stamp(ts):
        return datetime.fromtimestamp(ts / 1000, timezone.utc).isoformat()
    lines = [f"# {s['config']['name']}", "合成样本，仅供流程验证。", 
             f"资料窗口：{stamp(s['end'] - DAY)} 至 {stamp(s['end'])}（不含终点）"]
    if s.get("generator"):
        lines.append("生成方式：" + s["generator"])
    for src in s["sources"]:
        if not src["ok"]:
            lines.append("未覆盖来源：" + src["name"])
    if not s["claims"]:
        if s["evidence"]:
            raise ValueError("Missing claims")
        lines.append("本期无新增")
    for row in s["claims"]:
        # Suggestions can be generated. Source metadata and facts must remain unchanged.
        def grounded(src):
            return all(k in row and row[k] == src.get(k)
                       for k in ("id","source","title","fact","published_at"))
        if not any(map(grounded,s["evidence"])) or not any(map(grounded,s["raw"])):
            raise ValueError("Unverified citation")
        lines.extend([f"## {row['title']}", row["fact"], "影响：" + row["impact"],
                      f"出处：[{row['id']}] {row['source']}，{stamp(row['published_at'])}"])
    return dict(body="\n\n".join(lines) + "\n", summary="出处校验通过，草稿已保存")


def build():
    graph = StateGraph(State)
    for name, fn in zip(STAGES, [collect, select, compose, verify]):
        graph.add_node(name, fn)
    graph.add_conditional_edges(START, lambda s: STAGES[s["cursor"]])
    graph.add_edge("collect", "filter")
    graph.add_conditional_edges("filter", lambda s: END if s.get("error") else "compose")
    graph.add_edge("compose", "verify")
    graph.add_edge("verify", END)
    return graph.compile()


pipeline = build()
