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
```

---

## 一、Agent 投資策略核心

<!-- TODO -->
初賽排名依 2026/11/27 收盤的最終 NAV 決定，各組取前 6 名晉級（同分時以 MDD 較低者勝出）。
截斷式晉級構成凸報酬函數，因此最佳化目標是**晉級機率**而非期望報酬。

- 目標函數與風險預算：待補
- 為何採高波動配置：待補
- 與 ETF 公開說明書宣告主題的對應：待補

## 二、投資組合建構與調整邏輯

<!-- TODO -->
- 核心／衛星結構（參數見 `rules/risk_limits.yaml`）
- 三層再平衡：①權重逼近上限強制減碼 ②維持組合變異數 ③alpha 換股
- 無交易帶與換手成本控制
- 合規約束如何前置於下單（`rules/compliance.yaml`）

## 三、Agent 技術架構與執行流程

<!-- TODO -->

```
L0 資料   core/data/      TWSE / TPEx / TAIFEX / MOPS / 美股 ADR / 新聞 + 存檔
L1 特徵   core/features/  point-in-time，嚴禁未來函數
L2 模型   core/models/    M1 波動度 / M2 報酬排序 / M3 隔夜收斂 / M4 市場 regime
L3 決策   core/portfolio/ 目標權重建構與三層再平衡
L4 合規   core/dplan/validator.py  結構層 + 語意層 C 檢查
L5 敘事   skills/         6 個受限 Skill，產出證據鏈各層
L6 維運   workflow/       三段式排程、自動選版、提交與回執
```

每日流程與降級路徑見 `workflow/daily.yaml`、`workflow/fallback.yaml`。

## 四、使用之模型、工具及外部資料來源

<!-- TODO -->
- LLM：見 `config/models.yaml`
- 量化模型：M1–M4，方法與驗證數字待補
- 外部資料源與 `authority` 分類對應表：待補
- 新聞類來源一律送 web.archive.org 存檔並填入 `archive_url`

## 五、Agent 自主決策機制

<!-- TODO -->
辦法五(三)：繳交內容須透過 AI Agent 產製，不可透過人為方式產製。
本專案的人機界線如下，三項皆可驗證：

1. **確定性重放** — 給定當日資料快照，重跑可重現逐位元相同的 D-Plan
   （`tools/replay_day.py`，LLM temperature=0 且原始回應錄製落盤）
2. **版本對帳** — 每份 D-Plan 的 `agent_metadata.code_version` 對應當天實際執行的 git commit；
   初賽期間不改寫歷史，無改動日亦有 commit
3. **選版自動化** — 同日多版一律取「最後一個通過 validator 的版本」，人不得挑選
   （`workflow/daily.yaml` 的 `submit_selection`）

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
| `logs/runs/` | 每日執行紀錄（稽核證據） |
| `代辦.md` | 待辦與倒數 |

## 注意事項

- `rules/risk_limits.yaml`、`config/models.yaml` 與所有提示詞**都算程式碼的一部分**
  （撰寫指南⑦）。改動即為改版，必須換新的 `code_version`。
- 持股基準一律以 `GET /api/portfolio/holdings/` 為準，不可自行推算。賣超即整份拒收。
