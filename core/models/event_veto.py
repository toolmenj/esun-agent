"""LLM 事件否決與降權 → SignalSet.event_adjust

流程：
1. 收集候選股（量化排名前段 + 現有持股）在 lookback_days 內發布、且 as_of 前已可取得的事件
   （重大訊息 NewsItem，加上由月營收公告轉成的事件）
2. 沒有事件的標的直接略過，不呼叫 LLM；全部沒有事件就整個不呼叫
3. LLM 對每檔判斷事件類別（rules/event_rules.yaml 的 id 或 none），並引用證據編號
4. 程式依類別套用動作與乘數；引用了不屬於該檔的證據、或類別不存在，該筆作廢

每一筆調整都附原始證據（EventAdjustment 契約強制），之後轉成 D-Plan 的 sources。
"""

from pathlib import Path

import yaml

from core.contracts import EventAdjustment, NewsItem
from core.features.build import MonthlyRevenue
from core.models.llm import llm_config, record, structured_call

RULES_PATH = Path(__file__).resolve().parents[2] / "rules" / "event_rules.yaml"

SYSTEM_PROMPT = """\
你是一檔台股主動型 ETF 的 AI Agent 風控分析師。量化模型已經選出候選股，
你的工作是閱讀每檔股票近期的公開事件，判斷它是否屬於下列「否決」或「降權」類別。

原則：
- 只根據提供的事件內容判斷，不使用事件以外的知識或推測。
- 每個判斷都必須引用支持它的事件編號；引用的事件必須屬於該股票。
- 事件內容不足以確定屬於某一類別時，選 none。寧可漏判，不可誤判。
- 一檔股票有多個符合的類別時，選最嚴重的一個（否決優先於降權）。
- reason 用一句繁體中文寫出事實依據，不寫推測。"""


def load_rules(path=RULES_PATH) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def revenue_events(revenue: list[MonthlyRevenue], as_of: str, since: str) -> list[NewsItem]:
    """把 since～as_of 之間變成可用的月營收公告轉成事件，附上前一個月份的年增率作為對照。"""
    by_ticker: dict[str, list[MonthlyRevenue]] = {}
    for r in revenue:
        by_ticker.setdefault(r.ticker, []).append(r)
    events = []
    for ticker, recs in by_ticker.items():
        recs.sort(key=lambda r: r.period)
        for prev, cur in zip([None] + recs[:-1], recs):
            if not since <= cur.available_from <= as_of:
                continue
            prev_txt = f"，前一月份（{prev.period}）年增率 {prev.yoy_pct:.2f}%" if prev else ""
            y, m = cur.period.split("-")
            events.append(NewsItem(
                title=f"{ticker} {cur.period} 月營收公告：年增率 {cur.yoy_pct:.2f}%",
                url=f"https://mopsov.twse.com.tw/nas/t21/sii/t21sc03_{int(y) - 1911}_{int(m)}_0.html",
                authority="mops",
                published_at=f"{cur.available_from}T00:00:00+08:00",
                fetched_at=f"{cur.available_from}T00:00:00+08:00",
                body=f"{cur.period} 營收 {cur.revenue:,.0f} 千元，年增率 {cur.yoy_pct:.2f}%{prev_txt}。",
                tickers=[ticker],
            ))
    return events


def output_schema(category_ids: list[str]) -> dict:
    return {
        "type": "object",
        "properties": {
            "reviews": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "ticker": {"type": "string"},
                        "category": {"type": "string", "enum": category_ids + ["none"]},
                        "evidence_ids": {"type": "array", "items": {"type": "integer"}},
                        "reason": {"type": "string"},
                    },
                    "required": ["ticker", "category", "evidence_ids", "reason"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["reviews"],
        "additionalProperties": False,
    }


def build_prompt(rules: dict, events_by_ticker: dict[str, list[tuple[int, NewsItem]]]) -> str:
    cats = "\n".join(f"- {c['id']}（{c['label']}，{'否決' if c['action'] == 'veto' else '降權'}）：{c['definition']}"
                     for c in rules["categories"])
    blocks = []
    for ticker, items in sorted(events_by_ticker.items()):
        lines = "\n".join(f"  [{i}] {n.published_at} {n.title}\n      {n.body}" for i, n in items)
        blocks.append(f"<股票 代號=\"{ticker}\">\n{lines}\n</股票>")
    return f"<類別>\n{cats}\n</類別>\n\n<事件>\n" + "\n".join(blocks) + \
        "\n</事件>\n\n請對每一檔股票輸出一筆 review。"


def review(candidates: list[str], news: list[NewsItem], as_of: str, *, client=None,
           llm_cfg: dict | None = None, rules: dict | None = None, log_dir=None) -> dict[str, EventAdjustment]:
    """as_of 為 ISO 日期時間（含時區）或日期；只用 published_at ≤ as_of 的事件。"""
    rules = rules or load_rules()
    cats = {c["id"]: c for c in rules["categories"]}

    numbered: list[NewsItem] = []
    events_by_ticker: dict[str, list[tuple[int, NewsItem]]] = {}
    cand = set(candidates)
    for n in sorted(news, key=lambda n: (n.published_at, n.url, n.title)):
        if n.published_at[:len(as_of)] > as_of:
            continue                                  # 未來資訊，不得使用
        targets = [t for t in n.tickers if t in cand]
        if not targets:
            continue
        numbered.append(n)
        for t in targets:
            events_by_ticker.setdefault(t, []).append((len(numbered), n))

    if not events_by_ticker:
        return {}

    if client is None:
        import anthropic
        client = anthropic.Anthropic()
    llm_cfg = llm_cfg or llm_config()

    prompt = build_prompt(rules, events_by_ticker)
    messages = [{"role": "user", "content": prompt}]
    response, data = structured_call(client, llm_cfg, SYSTEM_PROMPT, messages, output_schema(list(cats)))
    if log_dir:
        record(log_dir, "event_veto", {"system": SYSTEM_PROMPT, "messages": messages,
                                       "response": response, "parsed": data})

    out = {}
    for r in data["reviews"]:
        t, cat = r["ticker"], r["category"]
        if cat == "none" or cat not in cats or t not in events_by_ticker:
            continue
        own = {i: n for i, n in events_by_ticker[t]}
        evidence = [own[i] for i in r["evidence_ids"] if i in own]
        if not evidence:
            continue                                  # 引用的證據不屬於這檔，作廢
        c = cats[cat]
        adj = EventAdjustment(ticker=t, action=c["action"], multiplier=c["multiplier"],
                              reason=f"{c['label']}：{r['reason']}", evidence=evidence)
        prev = out.get(t)
        if prev is None or adj.multiplier < prev.multiplier:
            out[t] = adj
    return out
