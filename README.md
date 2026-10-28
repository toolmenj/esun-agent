# ESUN Agent — 2026 玉山 AI CUP Agent 基金經理人

2026 玉山人工智慧公開挑戰賽「Agent 基金經理人：打造你的最佳 ETF 投資組合」參賽專案。

> **這份 README 同時是 2026/12/2 的繳交文件。** 辦法要求說明五項：
> 投資策略核心、投資組合建構與調整邏輯、技術架構與執行流程、
> 使用之模型工具與外部資料源、Agent 自主決策機制。
> 以下五節即對應這五項，目前多為骨架，內容隨開發填入。

## 快速開始

```bash
pip install -r requirements.txt

# 驗證一份 D-Plan
python tools/validate_dplan.py tests/golden/D-Plan_TEAM_042_2026-10-27.json \
    --state tests/golden/state_TEAM_042.json

# 黃金案例測試（官方正例必過、反例必擋）
python -m pytest tests/ -q

# 對新產物作完整離線重驗（需同目錄的 validation_state.json；不提交）
python tools/validate_dplan.py <D-Plan.json> --audit

# 產生 ETF 投資策略說明文件（需先在 config/secrets.env 填入 ANTHROPIC_API_KEY）
python tools/gen_prospectus.py --dry-run   # 只看 prompt
python tools/gen_prospectus.py             # 產出 logs/prospectus/submission.docx
```

---

D-Plan 正式提交僅由拒收錯誤阻止；警告與未驗證項目會保留並通知，不阻止上傳。上傳前仍重新推導最終持倉。
完整檢查範圍、資料需求與驗證限制見 [D-Plan 正確性檢查](docs/dplan_correctness.md)。

## 一、Agent 投資策略核心

初賽排名依 2026/11/27 收盤的最終 NAV 決定，各組取前 6 名晉級（同分時以 MDD 較低者勝出）。
截斷式晉級構成凸報酬函數，因此最佳化目標是**晉級機率**而非期望報酬，
也就是刻意承擔高波動、擴大上檔空間。

**ETF 主題**（規格見 `rules/prospectus.yaml`，說明書由 `tools/gen_prospectus.py` 產出）：

- 主題類型：純因子「高動能成長」，產業軟錨點「以科技成長股為主，不限產業」。
  撰寫指南自我檢查#5 以主題產業占比檢核一致性，錨點讓占比可量測
- 宣告的五個選股因子：價格動能、營收動能、波動率、成交量變化、法人籌碼。
  說明書寫進去的因子，之後每份 D-Plan 的推論都必須對得上
- 組合結構與現金在說明書只寫原則，具體參數留在 `rules/risk_limits.yaml`

- 目標函數與風險預算的量化細節：待補

## 二、投資組合建構與調整邏輯

**決策流程：高波動名單內機器學習排序 + Agent 自主校正，LLM 讀事件後可否決或降權。**
入口 `core/models/signals.build_signals`，策略 `core/models/strategy.py`，研究與回測見 `research/README.md`。

1. 每天取近 20 日波動最高的 50 檔（高波動是範圍，不是加分項）
2. 三種方法影子預測「隔天均價買進、持有 5 日」的報酬：LightGBM、Ridge（皆以五因子的多種版本為特徵，
   每 5 天以已實現資料重訓）、純高波動
3. **自主校正**：依各方法最近 20 個已實現日的預測力（IC）自動配權，全部失準時退回純高波動；
   每日紀錄寫入 `calibration.json`，由 LLM 在 market_view 交代權重變化。開賽期間人不介入
4. 綜合分數轉為名單內百分位 → `SignalSet.return_rank`
5. LLM 讀重大訊息、月營收公告等公開資訊，對候選股產出 `EventAdjustment`
   （veto 乘數 0、downweight 乘數介於 0–1），每一筆都必須附原始證據，沒有證據直接拋錯
6. 組合建構把目標權重乘上 `event_adjust` 的乘數，否決即剔除

回測（2025/5–2026/10，扣費稅、價格還原除權息）：+459%，150 檔等權 +187%；任意 24 日報酬中位數 +13.8%、
正報酬機率 87%、衝進前 6 名（勝過隨機隊伍前 4%）機率 46%。參數由一個月最佳化選定（`research/results/optimize.md`），
各設定比較見 `research/results/compare/compare.html`。
最近 4.5 個月（2026/5–10）−6.7%、基準 +11.8%，詳見 `research/README.md`。

資料契約定義在 `core/contracts.py`，樣本在 `tests/fixtures/`。

- 核心／衛星結構（參數見 `rules/risk_limits.yaml`）
- 三層再平衡：①權重逼近上限強制減碼 ②維持組合變異數 ③alpha 換股
- 無交易帶與換手成本控制
- 合規約束如何前置於下單（`rules/compliance.yaml`）

## 三、Agent 技術架構與執行流程

**每日執行（目前可用的端到端版本）**：

```bash
python -m core.data.collect                                     # Part A 資料層：行情、法人、除權息、月營收、重訊、處置股（首次先加 --start 2026-01-02 回補）
python tools/run_day.py --date <交易日>                          # 選股 → 組合 → D-Plan → 官方驗證 → logs/runs/<交易日>/
python tools/run_day.py --date <交易日> --llm                    # 另啟用 LLM 事件否決（呼叫 API）
python tools/run_day.py --start 2026-09-01 --days 24 --simulate  # 歷史空跑（寫 logs/dryrun/，不進版控）
python tools/daily.py produce                                    # 執行機每日主流程：明天是交易日 → 產出 → 把關 → 指定待上傳檔案 → push → 推播
```

**執行機**：實驗室伺服器上的 Docker 容器（`deploy/`），依台北時間 19:30 抓資料、19:45 產出明天的 D-Plan，
Telegram 傳送指定的檔案，交易日早上 07:30–08:30 人工上傳（`workflow/submit_sop.md`；主辦方提供提交 API 後改自動）。

24 個交易日模擬（2026/9/1–10/6）：每天都可提交、零拒收零警告；現金 3–9%、持股 22 檔、單檔最高 9.9%。
同期淨值 +1.4%，150 檔等權 +5.9%。尚缺：提交 API（主辦方未提供規格）、持股 API 對帳、排程與推播。

```
L0 資料   core/data/      TWSE / TPEx / TAIFEX / MOPS / 美股 ADR / 新聞 + 存檔
L1 特徵   core/features/  point-in-time，嚴禁未來函數
L2 模型   core/models/    M1 波動度 / M2 報酬排序 / M3 隔夜收斂 / M4 市場 regime
L3 決策   core/portfolio/ 目標權重建構與三層再平衡
L4 合規   core/dplan/validator.py  結構層 + 語意層 C 檢查
L5 敘事   skills/         6 個受限 Skill，產出證據鏈各層
L6 維運   tools/daily.py  每日主流程、交易日曆、提交前把關、指定版本、推播（deploy/ 為容器部署）
```

每日流程與降級路徑見 `workflow/daily.yaml`、`workflow/fallback.yaml`。

## 四、使用之模型、工具及外部資料來源

- LLM：`claude-opus-5`，adaptive thinking、effort `high`（`config/models.yaml`）。
  Opus 5 不接受 `temperature`，確定性改靠原始輸入輸出錄製與重放
- ETF 說明書產生器：`tools/gen_prospectus.py`，用 structured outputs 取得三欄位，
  程式檢查官方字數、名稱格式、因子與產業錨點覆蓋，不合格回饋重寫，最多 3 輪
- 量化模型：M1–M4，方法與驗證數字待補
- 外部資料源（全部是交易所與公開資訊觀測站的官方公開資料，細節見 `core/data/README.md`）：

  | 資料 | 來源 | authority |
  |---|---|---|
  | 日行情、三大法人、除權除息 | TWSE（上市 100 檔）、TPEx（上櫃 50 檔） | `twse` / `tpex` |
  | 月營收、重大訊息 | 公開資訊觀測站（MOPS） | `mops` |
  | 處置股公告 | TWSE、TPEx | `twse` / `tpex` |
  | 主動型 ETF 前 10 大持股（Active Share） | MoneyDJ | `vendor` |

  每筆資料記錄發布時間與抓取時間，讀取時依時點過濾；每份市場快照帶 `snapshot_hash`（到該日為止全部原始輸入的鏈式 sha256）。
  重訊與處置公告的 `url` 指向官方單則原文，不需另外存檔
- 新聞類（`media`）來源一律送 web.archive.org 存檔並填入 `archive_url`（目前未使用新聞媒體）

## 五、Agent 自主決策機制

<!-- TODO -->
辦法五(三)：繳交內容須透過 AI Agent 產製，不可透過人為方式產製。
本專案的人機界線如下，三項皆可驗證：

1. **確定性重放** — 每次產出都把用到的輸入封存（行情、重訊全文、Active Share benchmark、LLM 原始請求與回應、
   完整精度的結算持股與現金、時間戳記），清單 `logs/runs/<日期>/versions/<時分>/inputs.json` 進 git、內容進
   `data/archive`（`core/ops/archive.py`）。`python tools/replay_day.py <日期>` 在當天的 commit 開暫時 worktree 重跑，
   LLM 讀錄製回應而非重新呼叫，與當天的 D-Plan 逐位元比對；`--export` 打包全部封存供審查。
   外部服務故障時的降級行為見 `workflow/drills.md`（`python tools/drill.py`）
2. **版本對帳** — 每份 D-Plan 的 `agent_metadata.code_version` 對應當天實際執行的 git commit；
   初賽期間不改寫歷史，無改動日亦有 commit
3. **選版自動化** — 每個交易日由程式指定唯一一個通過提交前把關的版本（`SUBMIT.json`，含檔案 hash），
   人只上傳該檔案，上傳紀錄會比對 hash（`core/dplan/submit.py`、`workflow/daily.yaml` 的 `submit_selection`）

人工在開賽期間僅得：修復程式錯誤後讓系統自行重跑、重送系統已產出的檔案、停止提交。
不得手改 D-Plan 任何欄位、不得在版本間挑選、不得依當日盤勢調整參數。
完整界線見 `workflow/fallback.yaml`。

---

## 目錄結構

| 路徑 | 內容 |
|---|---|
| `docs/official/` | 官方文件原件（辦法、schema、正反例、撰寫指南、150 檔清單、主動 ETF 列表） |
| `rules/` | 硬約束與策略參數（validator 的唯一真相來源） |
| `skills/` | 6 個受限 Skill 的提示詞、IO 契約與測試 |
| `workflow/` | 每日排程與降級路徑 |
| `core/` | 資料、特徵、模型、組合、委託、記帳、D-Plan 組裝與驗證 |
| `tools/` | CLI：驗證、重放、回測、證據鏈圖、對帳 |
| `tests/golden/` | 官方正反例黃金測試 |
| `tests/fixtures/` | 各層契約的樣本資料（合成資料，只測介面，不可回測） |
| `logs/runs/` | 每日執行紀錄（稽核證據） |
| `logs/prospectus/` | 說明書產生紀錄與可繳交的 `submission.docx` |
| `代辦.md` | 待辦與倒數 |
| `分工.md` | 四個 Part 的負責人、要做的事、完成標準 |

## 注意事項

- `rules/risk_limits.yaml`、`config/models.yaml` 與所有提示詞**都算程式碼的一部分**
  （撰寫指南⑦）。改動即為改版，必須換新的 `code_version`。
- 持股基準一律以主辦方資料包（後台「文件繳交」頁下載，轉傳給 Telegram bot）為準，不可自行推算。賣超即整份拒收。
