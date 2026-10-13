"""把 research/replay.py 的結果做成一頁互動網頁：淨值曲線 + 點任一天看當天選股與隔天的買賣。

    python research/make_replay_page.py      # 讀 results/replay/*.csv → results/replay/replay.html
"""

import json
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from research.backtest_factors import vwap_panel  # noqa: E402
from research.load import load_snapshots  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DIR = ROOT / "research" / "results" / "replay"
FACTOR_LABELS = {"price_momentum": "中期動能", "revenue_momentum": "營收動能", "volatility": "波動率",
                 "volume_change": "成交量", "institutional": "法人"}


def main():
    daily = pd.read_csv(DIR / "daily.csv", dtype={"date": str})
    picks = pd.read_csv(DIR / "picks.csv", dtype={"date": str, "ticker": str})
    trades = pd.read_csv(DIR / "trades.csv", dtype={"date": str, "ticker": str})
    summary = json.loads((DIR / "summary.json").read_text(encoding="utf-8"))
    calib_path = DIR / "calibration.csv"
    calib = pd.read_csv(calib_path, dtype={"date": str}) if calib_path.exists() else None
    fmode = "pct" if "pct_price_momentum" in picks.columns else "z"

    # 選後 20 天實際報酬（t+1 均價進、t+20 均價出）。只用來事後檢視，選股當下看不到
    vw = vwap_panel([s for s in load_snapshots() if s.date >= picks["date"].min()])
    vdates = list(vw.index)
    def fwd(d, t, h=20):
        i = vdates.index(d) if d in vdates else None
        if i is None or i + h >= len(vdates):
            return None
        a, b = vw.iloc[i + 1].get(t), vw.iloc[i + h].get(t)
        return None if pd.isna(a) or pd.isna(b) else round(float(b / a - 1), 4)
    picks["fwd20"] = [fwd(d, t) for d, t in zip(picks["date"], picks["ticker"])]

    data = {
        "summary": summary,
        "factors": FACTOR_LABELS,
        "daily": [[r.date, round(r.nav_index, 5), round(r.bench_index, 5), round(r.cash_pct, 4), int(r.holdings),
                   round(r.turnover_pct, 4)] for r in daily.itertuples()],
        "fmode": fmode,
        "calib": {} if calib is None else {r["date"]: [r["mode"], {c[2:]: round(float(r[c]), 2) for c in calib.columns
                                                              if c.startswith("w_") and pd.notna(r[c]) and r[c] > 0}]
                                         for _, r in calib.iterrows()},
        "picks": {d: [[r.ticker, r.name, r.role, r.rank_pct, None if pd.isna(r.fwd20) else r.fwd20] + [None if pd.isna(r[f"{fmode}_{k}"]) else r[f"{fmode}_{k}"] for k in FACTOR_LABELS]
                      for _, r in g.iterrows()] for d, g in picks.groupby("date")},
        "fwdAll": {d: (None if (i := vdates.index(d)) + 20 >= len(vdates) else
                       round(float((vw.iloc[i + 20] / vw.iloc[i + 1] - 1).mean()), 4)) for d in picks["date"].unique()},
        "trades": {d: [[r.ticker, r.name, r.side, int(r.shares), int(r.amount)] for _, r in g.iterrows()]
                   for d, g in trades.groupby("date")},
    }
    html = TEMPLATE.replace("__DATA__", json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    (DIR / "replay.html").write_text(html, encoding="utf-8")
    print(f"寫入 {DIR / 'replay.html'}")


TEMPLATE = r"""<title>逐日選股回放</title>
<style>
:root{
  --bg:#F4F5F2; --surface:#FCFCFB; --sunk:#ECEEEA; --ink:#121714; --ink-2:#4F5953; --ink-3:#7C857F; --line:#D7DCD8; --grid:#E6E9E6;
  --s1:#2a78d6; --bench:#8B928D; --pos:#1f7a4d; --neg:#c23b3b; --sel:#2a78d6;
  --mono:"IBM Plex Mono",ui-monospace,Consolas,monospace; --sans:"Noto Sans TC","PingFang TC","Microsoft JhengHei",system-ui,sans-serif;
}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){color-scheme:dark;
  --bg:#121614; --surface:#1A1F1C; --sunk:#222825; --ink:#ECF0ED; --ink-2:#B4BDB7; --ink-3:#86908A; --line:#323A35; --grid:#29302C;
  --s1:#3987e5; --bench:#8E9691; --pos:#4cc38a; --neg:#ef7a7a; --sel:#3987e5;}}
:root[data-theme="dark"]{color-scheme:dark;
  --bg:#121614; --surface:#1A1F1C; --sunk:#222825; --ink:#ECF0ED; --ink-2:#B4BDB7; --ink-3:#86908A; --line:#323A35; --grid:#29302C;
  --s1:#3987e5; --bench:#8E9691; --pos:#4cc38a; --neg:#ef7a7a; --sel:#3987e5;}
*{box-sizing:border-box}
body{background:var(--bg);color:var(--ink);font-family:var(--sans);font-size:14.5px;line-height:1.6;padding-inline:16px;padding-block:28px 56px;margin:0}
.wrap{max-width:1120px;margin:0 auto;display:grid;gap:22px}
h1{font-size:clamp(24px,4vw,32px);margin:0;font-weight:900;text-wrap:balance}
h2{font-size:17px;margin:0}
.lede{margin:4px 0 0;color:var(--ink-2);max-width:78ch}
.note{font-size:12.5px;color:var(--ink-3)}
.num{font-family:var(--mono);font-variant-numeric:tabular-nums}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px}
.tile{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:12px 14px;display:grid;gap:2px}
.tile .k{font-size:12.5px;color:var(--ink-2)}
.tile .v{font-family:var(--mono);font-size:22px;font-weight:600}
.tile .s{font-size:12px;color:var(--ink-3);font-family:var(--mono)}
.card{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:16px;display:grid;gap:10px}
.legend{display:flex;gap:16px;font-size:12.5px;color:var(--ink-2);flex-wrap:wrap}
.legend i{display:inline-block;width:18px;height:2px;vertical-align:middle;margin-right:6px}
.chart-wrap{position:relative}
svg{display:block;width:100%;height:auto}
.tip{position:absolute;pointer-events:none;background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:8px 10px;font-size:12.5px;box-shadow:0 4px 14px rgba(0,0,0,.12);min-width:160px;display:grid;gap:2px}
.tip[hidden]{display:none}
.tip .row{display:flex;justify-content:space-between;gap:12px}
.day-bar{display:flex;flex-wrap:wrap;align-items:center;gap:10px}
.day-bar input[type=range]{flex:1;min-width:200px;accent-color:var(--sel)}
button{font:inherit;font-size:13px;border:1px solid var(--line);background:var(--surface);color:var(--ink);padding:4px 12px;border-radius:7px;cursor:pointer}
button:hover{border-color:var(--sel)}
button:focus-visible,input:focus-visible{outline:2px solid var(--sel);outline-offset:2px}
.day-title{font-family:var(--mono);font-size:15px;font-weight:600}
.cols{display:grid;grid-template-columns:minmax(0,2.2fr) minmax(0,1fr);gap:16px}
@media (max-width:860px){.cols{grid-template-columns:1fr}}
.tbl{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:13px}
th,td{text-align:left;padding:5px 8px;border-bottom:1px solid var(--grid);white-space:nowrap}
th{color:var(--ink-2);font-weight:600;font-size:12px}
td.r,th.r{text-align:right}
.pill{font-size:11.5px;padding:1px 7px;border-radius:99px;background:var(--sunk);color:var(--ink-2)}
.pill.core{color:var(--s1);font-weight:700}
.up{color:var(--pos)} .dn{color:var(--neg)}
.new{font-size:11px;color:var(--pos);margin-left:4px}
.empty{color:var(--ink-3);font-size:13px}
</style>

<div class="wrap">
  <header>
    <h1>逐日選股回放</h1>
    <p class="lede">正式策略的逐日回放：每天先篩出波動最高的 50 檔，四個模型（LightGBM、Ridge、純高波動、短期反轉）滾動預測，
    Agent 依各模型最近 20 天的實績自動配權，選出 22 檔；隔天以成交均價成交。每 5 天換股、續抱前 35 名、無交易帶 3%，
    價格已還原除權息，已扣手續費與證交稅，不含 LLM 否決。組合規則是簡化版（核心 10 檔各 8.8%、衛星 12 檔各 0.9%）。</p>
    <p class="note" id="period"></p>
  </header>

  <div class="tiles" id="tiles"></div>

  <section class="card">
    <h2>淨值（起始 = 1.00）</h2>
    <div class="legend"><span><i style="background:var(--s1)"></i>策略</span><span><i style="background:var(--bench);height:0;border-top:2px dashed var(--bench)"></i>150 檔等權（基準）</span></div>
    <div class="chart-wrap" id="chart-wrap">
      <svg id="chart" viewBox="0 0 1000 340" role="img" aria-label="策略與基準的淨值走勢"></svg>
      <div class="tip" id="tip" hidden></div>
    </div>
    <p class="note">點圖上任一天，下方會切到那天的選股。</p>
  </section>

  <section class="card">
    <div class="day-bar">
      <button type="button" id="prev">← 前一天</button>
      <span class="day-title" id="day-title"></span>
      <button type="button" id="next">後一天 →</button>
      <input type="range" id="slider" aria-label="選擇日期">
    </div>
    <p class="note" id="day-note"></p>
    <div class="cols">
      <div>
        <h2 style="margin-bottom:6px">當天收盤後的選股（22 檔）</h2>
        <div class="tbl"><table id="picks"></table></div>
        <p class="note">「選後20天報酬」是隔天均價買進、持有 20 個交易日的實際報酬，<b>選股當下看不到</b>，放在這裡供事後檢視；表頭下方顯示 22 檔平均與 150 檔全體平均。
        因子欄是選股當下該特徵在 150 檔內的百分位（50 = 中間，越高越強；正式策略）或 z 分數（五因子版），是「為什麼選它」，不是報酬。</p>
        <p class="note" id="fwd-summary"></p>
      </div>
      <div>
        <h2 style="margin-bottom:6px" id="trades-title">隔天成交</h2>
        <div class="tbl"><table id="trades"></table></div>
      </div>
    </div>
  </section>
</div>

<script>
const D = __DATA__;
const fk = Object.keys(D.factors);
const days = D.daily.map(r => r[0]);
const pickDays = Object.keys(D.picks).sort();
const pct = (x, d=2) => (x*100).toFixed(d) + "%";
const S = D.summary;

document.getElementById("period").textContent = "期間：" + S["期間"] + "。資料只有數個月，結果只用來看機制與方向，不代表比賽期間的績效。";
const tiles = [
  ["總報酬", S["總報酬%"] + "%", "基準 " + S["基準總報酬%"] + "%"],
  ["年化波動", S["年化波動%"] + "%", "基準 " + S["基準年化波動%"] + "%"],
  ["最大回撤", S["最大回撤%"] + "%", ""],
  ["24 日報酬標準差", S["24日報酬_標準差%"] + "%", "基準 " + S["基準24日報酬_標準差%"] + "%"],
  ["24 日報酬區間", S["24日報酬_最差%"] + "% ~ " + S["24日報酬_最佳%"] + "%", "中位數 " + S["24日報酬_中位數%"] + "%"],
  ["24 日勝過基準", S["24日勝過基準比例%"] + "%", "平均日換手 " + S["平均日換手%"] + "%"],
];
document.getElementById("tiles").innerHTML = tiles.map(t => `<div class="tile"><span class="k">${t[0]}</span><span class="v">${t[1]}</span><span class="s">${t[2]}</span></div>`).join("");

// ---------------- chart
const svg = document.getElementById("chart"), W = 1000, H = 340, m = {l:52, r:76, t:14, b:30};
const vals = D.daily.flatMap(r => [r[1], r[2]]);
let lo = Math.min(...vals), hi = Math.max(...vals);
const step = (hi - lo) > 0.4 ? 0.1 : 0.05;
lo = Math.floor(lo / step) * step; hi = Math.ceil(hi / step) * step;
const x = i => m.l + i * (W - m.l - m.r) / (days.length - 1);
const y = v => m.t + (hi - v) * (H - m.t - m.b) / (hi - lo);
const ns = "http://www.w3.org/2000/svg";
const el = (tag, attrs, parent=svg) => { const e = document.createElementNS(ns, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); parent.appendChild(e); return e; };
for (let v = lo; v <= hi + 1e-9; v += step) {
  el("line", {x1:m.l, x2:W-m.r, y1:y(v), y2:y(v), stroke:"var(--grid)", "stroke-width":1});
  const t = el("text", {x:m.l-8, y:y(v)+4, "text-anchor":"end", "font-size":11, fill:"var(--ink-3)", "font-family":"var(--mono)"}); t.textContent = v.toFixed(2);
}
el("line", {x1:m.l, x2:W-m.r, y1:y(1), y2:y(1), stroke:"var(--ink-3)", "stroke-width":1});
const ticks = [0, Math.floor(days.length/3), Math.floor(2*days.length/3), days.length-1];
ticks.forEach(i => { const t = el("text", {x:x(i), y:H-8, "text-anchor": i===0?"start":i===days.length-1?"end":"middle", "font-size":11, fill:"var(--ink-3)", "font-family":"var(--mono)"}); t.textContent = days[i]; });
const path = idx => D.daily.map((r, i) => (i ? "L" : "M") + x(i).toFixed(1) + "," + y(r[idx]).toFixed(1)).join("");
el("path", {d:path(2), fill:"none", stroke:"var(--bench)", "stroke-width":2, "stroke-dasharray":"5 4", "stroke-linejoin":"round"});
el("path", {d:path(1), fill:"none", stroke:"var(--s1)", "stroke-width":2, "stroke-linejoin":"round"});
const last = D.daily[D.daily.length-1];
const lab = (v, txt, color, dy) => { const t = el("text", {x:W-m.r+8, y:y(v)+4+dy, "font-size":12, fill:"var(--ink-2)", "font-family":"var(--mono)"}); t.textContent = txt; el("circle", {cx:x(days.length-1), cy:y(v), r:4, fill:color, stroke:"var(--surface)", "stroke-width":2}); };
const sep = Math.abs(y(last[1]) - y(last[2])) < 14 ? (last[1] > last[2] ? [-7, 7] : [7, -7]) : [0, 0];
lab(last[1], "策略 " + last[1].toFixed(2), "var(--s1)", sep[0]);
lab(last[2], "基準 " + last[2].toFixed(2), "var(--bench)", sep[1]);
const cross = el("line", {y1:m.t, y2:H-m.b, stroke:"var(--ink-3)", "stroke-width":1, visibility:"hidden"});
const selLine = el("line", {y1:m.t, y2:H-m.b, stroke:"var(--sel)", "stroke-width":1, "stroke-dasharray":"2 3"});
const dot1 = el("circle", {r:4, fill:"var(--s1)", stroke:"var(--surface)", "stroke-width":2, visibility:"hidden"});
const dot2 = el("circle", {r:4, fill:"var(--bench)", stroke:"var(--surface)", "stroke-width":2, visibility:"hidden"});
const hit = el("rect", {x:m.l, y:m.t, width:W-m.l-m.r, height:H-m.t-m.b, fill:"transparent", style:"cursor:crosshair"});
const tip = document.getElementById("tip"), wrap = document.getElementById("chart-wrap");
const idxAt = ev => { const r = svg.getBoundingClientRect(); const px = (ev.clientX - r.left) * W / r.width; return Math.max(0, Math.min(days.length-1, Math.round((px - m.l) / ((W - m.l - m.r) / (days.length-1))))); };
hit.addEventListener("pointermove", ev => {
  const i = idxAt(ev), r = D.daily[i];
  for (const [e, v] of [[dot1, r[1]], [dot2, r[2]]]) { e.setAttribute("cx", x(i)); e.setAttribute("cy", y(v)); e.setAttribute("visibility", "visible"); }
  cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("visibility", "visible");
  tip.innerHTML = `<b class="num">${r[0]}</b><div class="row"><span>策略</span><span class="num">${r[1].toFixed(3)}</span></div><div class="row"><span>基準</span><span class="num">${r[2].toFixed(3)}</span></div><div class="row"><span>持股 / 現金</span><span class="num">${r[4]} 檔 / ${pct(r[3],1)}</span></div><div class="row"><span>當日換手</span><span class="num">${pct(r[5],1)}</span></div>`;
  tip.hidden = false;
  const wr = wrap.getBoundingClientRect(), sr = svg.getBoundingClientRect();
  const left = (x(i) * sr.width / W) + (sr.left - wr.left);
  tip.style.left = Math.min(left + 12, wr.width - tip.offsetWidth - 4) + "px";
  tip.style.top = "8px";
});
hit.addEventListener("pointerleave", () => { tip.hidden = true; [cross, dot1, dot2].forEach(e => e.setAttribute("visibility", "hidden")); });
hit.addEventListener("click", ev => { const d = days[idxAt(ev)]; const j = pickDays.indexOf(d); show(j >= 0 ? j : pickDays.length - 1); });

// ---------------- day panel
const slider = document.getElementById("slider");
slider.min = 0; slider.max = pickDays.length - 1; slider.step = 1;
let cur = pickDays.length - 1;
const zcell = D.fmode === "pct"
  ? v => v == null ? `<td class="r num">—</td>` : `<td class="r num ${v >= 70 ? "up" : v <= 30 ? "dn" : ""}">${Math.round(v)}</td>`
  : v => v == null ? `<td class="r num">—</td>` : `<td class="r num ${v > 0.5 ? "up" : v < -0.5 ? "dn" : ""}">${v > 0 ? "+" : ""}${Number(v).toFixed(1)}</td>`;
function show(j) {
  cur = Math.max(0, Math.min(pickDays.length - 1, j)); slider.value = cur;
  const d = pickDays[cur], prev = cur > 0 ? new Set(D.picks[pickDays[cur-1]].map(p => p[0])) : new Set();
  const di = days.indexOf(d), next = days[di + 1];
  document.getElementById("day-title").textContent = d;
  selLine.setAttribute("x1", x(di)); selLine.setAttribute("x2", x(di));
  const nav = D.daily[di];
  const cb = D.calib[d];
  const modeTxt = cb ? `｜自主校正（${{weighted:"依實績配權", failsafe:"全部失準→等權", warmup:"暖機等權"}[cb[0]] || cb[0]}）：` + Object.entries(cb[1]).map(([k, w]) => `${k} ${Math.round(w*100)}%`).join("、") : "";
  document.getElementById("day-note").textContent = `當天收盤：策略淨值 ${nav[1].toFixed(3)}、基準 ${nav[2].toFixed(3)}、持股 ${nav[4]} 檔、現金 ${pct(nav[3],1)}` + modeTxt;
  const rows = D.picks[d].slice().sort((a, b) => b[3] - a[3]);
  document.getElementById("picks").innerHTML = `<thead><tr><th>角色</th><th>代號</th><th>名稱</th><th class="r">排名</th><th class="r">選後20天報酬</th>${fk.map(k => `<th class="r">${D.factors[k]}</th>`).join("")}</tr></thead><tbody>` +
    rows.map(p => `<tr><td><span class="pill ${p[2]==="核心"?"core":""}">${p[2]}</span></td><td class="num">${p[0]}</td><td>${p[1]}${cur>0 && !prev.has(p[0]) ? '<span class="new">新進</span>' : ""}</td><td class="r num">${p[3].toFixed(2)}</td><td class="r num ${p[4]==null?"":p[4]>0?"up":"dn"}">${p[4]==null?"—":(p[4]>0?"+":"")+(p[4]*100).toFixed(1)+"%"}</td>${p.slice(5).map(zcell).join("")}</tr>`).join("") + "</tbody>";
  const f = rows.map(p => p[4]).filter(v => v != null);
  const all = D.fwdAll[d];
  document.getElementById("fwd-summary").textContent = f.length
    ? `這 22 檔選後 20 天平均 ${(f.reduce((a,b)=>a+b,0)/f.length*100).toFixed(2)}%，上漲 ${f.filter(v=>v>0).length} 檔；同期 150 檔全體平均 ${all==null?"—":(all*100).toFixed(2)+"%"}`
    : "這天之後不足 20 個交易日，還看不到選後報酬";
  const tr = (next && D.trades[next]) || [];
  document.getElementById("trades-title").textContent = next ? `隔天（${next}）成交 ${tr.length} 筆` : "隔天成交";
  document.getElementById("trades").innerHTML = tr.length ? `<thead><tr><th>方向</th><th>代號</th><th>名稱</th><th class="r">張數</th><th class="r">金額（萬）</th></tr></thead><tbody>` +
    tr.slice().sort((a, b) => a[2].localeCompare(b[2]) || b[4] - a[4]).map(t => `<tr><td class="${t[2]==="BUY"?"up":"dn"}">${t[2]==="BUY"?"買進":"賣出"}</td><td class="num">${t[0]}</td><td>${t[1]}</td><td class="r num">${(t[3]/1000).toLocaleString()}</td><td class="r num">${Math.round(t[4]/1e4).toLocaleString()}</td></tr>`).join("") + "</tbody>"
    : `<tbody><tr><td class="empty">${next ? "沒有交易（權重偏離都在無交易帶內）" : "資料最後一天，沒有隔天"}</td></tr></tbody>`;
}
slider.addEventListener("input", () => show(+slider.value));
document.getElementById("prev").addEventListener("click", () => show(cur - 1));
document.getElementById("next").addEventListener("click", () => show(cur + 1));
document.addEventListener("keydown", e => { if (e.target === slider) return; if (e.key === "ArrowLeft") show(cur - 1); if (e.key === "ArrowRight") show(cur + 1); });
show(cur);
</script>
"""

if __name__ == "__main__":
    main()
