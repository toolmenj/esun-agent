# Part A 資料層

負責人：frog8174。範圍：`core/data/`（抓取）、`core/store/`（落盤與讀取）。
對外只交兩樣東西，其他 Part 不需要知道資料從哪裡來：

| 交給誰 | 介面 | 內容 |
|---|---|---|
| C 策略、D 執行 | `core.store.snapshot.load_snapshots(until=None)` → `list[MarketSnapshot]` | 150 檔日行情（已還原除權息與分割）、三大法人、當日已可用的月營收、`snapshot_hash` |
| C 事件否決 | `core.store.news.load_news(since, until)` → `list[NewsItem]` | 150 檔的重大訊息與處置股公告，每則附官方原文網址 |

## 每天怎麼跑

```bash
python -m core.data.collect              # 每日排程：抓今天，並自動補齊近期缺漏
```

一支指令抓全部；可以重複執行，已完整的資料會略過。任何一項失敗時結束碼為 1，排程據此告警，
下次執行會自動補抓。建議每天兩次：

| 時間 | 用途 |
|---|---|
| 19:30 | 當天收盤行情、三大法人、傍晚的重訊 → 給 T-1 19:45 的保底版 D-Plan |
| 07:15 | 補前一晚 17:30 以後的重訊 → 給 T 07:30 的最終版 D-Plan |

第一次使用（或換執行機）先回補歷史，機器學習需要至少 147 個交易日：

```bash
python -m core.data.collect --start 2026-01-02            # 約 50 分鐘；中斷後重跑會續抓
python -m core.data.collect --start 2026-04-01 --only news  # 重訊歷史（回測否決規則用）
```

Windows 工作排程器（在 repo 目錄執行；python 路徑依各機器調整）：

```bat
schtasks /Create /TN "esun-agent collect 1930" /SC DAILY /ST 19:30 ^
  /TR "cmd /c cd /d C:\path\to\esun-agent && python -m core.data.collect >> data\collect.log 2>&1"
schtasks /Create /TN "esun-agent collect 0715" /SC DAILY /ST 07:15 ^
  /TR "cmd /c cd /d C:\path\to\esun-agent && python -m core.data.collect >> data\collect.log 2>&1"
```

## 資料來源（2026-10 實測可用）

| 資料 | 來源 | authority |
|---|---|---|
| 上市日行情 | TWSE `rwd/zh/afterTrading/MI_INDEX` | twse |
| 上市三大法人 | TWSE `rwd/zh/fund/T86` | twse |
| 上櫃日行情 | TPEx `www/zh-tw/afterTrading/otc`（舊的 `stk_quote_result.php` 會忽略日期，不可用） | tpex |
| 上櫃三大法人 | TPEx `www/zh-tw/insti/dailyTrade` | tpex |
| 除權除息 | TWSE `rwd/zh/exRight/TWT49U`、TPEx `www/zh-tw/bulletin/exDailyQ` | twse / tpex |
| 月營收 | MOPS `mopsov.twse.com.tw/nas/t21/{sii,otc}/t21sc03_*`（Big5） | mops |
| 重大訊息 | MOPS `mopsov.twse.com.tw/mops/web/ajax_t05st02`；備援 TWSE / TPEx OpenAPI `t187ap04` | mops |
| 處置股 | TWSE `rwd/zh/announcement/punish`、TPEx `www/zh-tw/bulletin/disposal` | twse / tpex |

## 原始資料（`data/`，不進 git）

```
data/market/daily/<YYYYMMDD>.json      日行情＋三大法人；休市日為 <YYYYMMDD>.closed
data/market/exrights.json              除權除息
data/market/revenue/<YYYY-MM>.json     月營收；first_seen = 各公司第一次被抓到的日期
data/news/mops/<YYYYMMDD>.json         該日重訊頁面（含前一日 17:30 以後）
data/news/mops_openapi/<YYYYMMDD>.json OpenAPI 備援
data/news/disposition/<YYYYMMDD>.json  處置股（每段查詢一檔）
```

`data/market/` 的格式與研究資料 `data/research/` 相同，兩邊可以逐筆比對。

## 保證

- **不用未來資料**：`load_snapshots(until=日期)` 完全不讀該日之後的檔案；月營收只在 `available_from`
  之後出現在快照裡；重訊依發言時間、處置依公布日 18:00 判定可用時點。
- **月營收實際公布日（#16）**：公布期間（次月 1–10 日）每次執行都會記下每家公司第一次出現的日期，
  那天起就可以用；沒有紀錄的仍用法定期限次日（次月 11 日）。這項只能往後記錄，歷史補不回來。
- **可重放**：`snapshot_hash` 是到該日為止全部原始輸入的鏈式 sha256。任何一筆原始資料不同，
  之後每一天的 hash 都不同；之後才出現的資料不會改變之前的 hash。
- **寧可失敗，不存殘缺資料**：行情或三大法人不到 150 檔的九成、回應日期不是查詢日、
  頁面不是預期格式時一律失敗，下次重抓；不會把「沒抓到」當成「沒有資料」。
- **只抓該抓的時間**：當天行情 17:30 以後才抓；週末不抓行情，但重訊每個日曆日都抓。

## 測試

```bash
python -m pytest tests/test_data_news.py tests/test_data_market.py -q
```

全部離線。解析測試的 fixture 是 2026-10 的真實回應（截短，在 `tests/fixtures/data/`）；
快照測試用手造資料，數字可以心算驗證，並與 `research/load.py` 逐欄位比對。
