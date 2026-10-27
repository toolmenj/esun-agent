# D-Plan 正確性與提交把關

本輪範圍是文件、交易推導與提交驗證；不更換選股模型、不調整策略參數。

## 判定標準

- `is_submittable()` 保留「沒有拒收項」的意義，供官方正反例比較。
- 正式流程使用 `is_submittable()`：僅 REJECT 阻止提交；WARN 與 SKIP 保留並通知，不阻止上傳。
- `is_clean()` 僅供手動 `--strict`／`--audit` 診斷使用，不是自動提交門檻。
- `run_day` 保存 `validation_state.json`，包含完整精度的持股、現金、官方 `nav_tradable`、交易所前收、行情依據日、benchmark、事件否決清單及 D-Plan hash。
- 指定提交前與實際上傳前都重算，不以舊 `findings.json` 的空陣列代替驗證。缺少旁檔時通知未完成重驗；hash 不符表示檔案與保存輸入不一致，須重新產出，不修改歷史 D-Plan。
- 只有傳輸失敗才通知人工備援上傳；驗證失敗不附上要求人工上傳的檔案。

## 規則對照

| 項目 | 實作與判定 |
|---|---|
| JSON 結構、欄位、長度 | 官方 `docs/official/D-Plan.schema.json`；非有限數、無效日期亦拒絕 |
| ID、引用鏈 | 逐層連續 ID；order → decision → inference → observation → source |
| 持股覆蓋 | 既有持股均須交代；不可重複、同時交易與不交易，或聲稱續抱未持有的股票 |
| 決策與委託 | 每個決策恰好一筆委託；ticker、side、shares、action 均與原持股和官方公式核對 |
| 整張與超賣 | 千股倍數；不得賣超 DataPack 的可交易持股 |
| 委託基準 | 使用 DataPack 的 `nav_tradable`，不用 `aum`，不以本地重算值取代官方淨值；兩者不一致先對帳 |
| posture、資金調度 | 用指南指定的前收估算淨買賣、現金區間與 funding_for 缺口 |
| 檔數、股票池、個股上限、現金 | 用最終 JSON 股數、前收、費稅重算成交後持倉與 NAV；數字讀 `rules/compliance.yaml` |
| 集團與科技主題 | 重新檢查最終持倉，避免目標組合合規、無交易帶或換股後卻失效；屬我方 mandate |
| 事件否決 | 最終持倉不得仍含被否決股票 |
| Active Share | 要有列表中全部 ETF 的可用前15大資料；對最終實際股數權重重算；資料缺漏不可視為通過 |
| 日期、提交 | 核對隊伍、檔名、交易日、前一交易日行情、完成時間、提交窗口及每日次數 |

官方範例只有三檔持股，僅作格式及特定語意的黃金測試，不代表正式組合能通過20–30檔限制。提交流程測試另用完整的22檔合成組合。

## 部署相容性

本輪未變更 Dockerfile、Compose 或套件依賴，也沒有增加作業系統專用分支。產出端與提交端應以同一版本更新：舊計畫沒有 `validation_state.json` 時會通知未完成重驗，不因缺少旁檔直接禁止上傳。新增的拒收檢查仍可能擋下文件或委託錯誤；集團、科技占比、事件否決、Active Share 預估與淨值對帳差異只作提醒。這是提交行為變更，部署前須在原執行環境演練，不能只以單元測試推定每日流程不受影響。

## 使用方式

在專案執行環境中，從 repository 根目錄執行以下指令。Docker 的依賴與啟動方式維持 `deploy/` 的既有設定。

```bash
# 原始官方範例（不啟用正式檔數限制）
python tools/validate_dplan.py tests/golden/D-Plan_TEAM_042_2026-10-27.json \
  --state tests/golden/state_TEAM_042.json --strict

# 現有產物的完整離線重驗，須有同目錄 validation_state.json
python tools/validate_dplan.py <D-Plan.json> --audit

# 產出到診斷目錄，不寫正式 logs/runs、不指定版本、不上傳
python tools/run_day.py --date 2026-10-28 --out-dir logs/smoke/dplan-readiness

python -m pytest tests/ -q
```

`--audit` 驗證保存的輸入與文件；提交時才另外核對當下的交易日曆、截止時間與提交次數。退出碼0表示相應檢查通過，1表示有檢查問題，2表示讀檔或驗證輸入錯誤。

## 策略文件與規則來源

使用者提供的 [HackMD 作戰計畫](https://hackmd.io/VHLvdmN9S2CXmD_ii8H7vA) 包含較早的 M1 波動排序、20% Active Share 與持股 API 設計。現有程式使用 ML 自主校正、前15大／15% 法定門檻及 DataPack，不能把兩版描述當成已完全一致。本輪按 repository 的官方 schema、撰寫指南、DataPack 規格與目前規則設定驗證；未自行套用 HackMD 的模型、權重、每日買進20%等策略變更。

## 驗證結果與界線（2026-10-27）

- 提交政策已恢復為 WARN／SKIP 通知但不阻止上傳；本次相關回歸測試 `tests/test_runner.py tests/test_dplan_audit.py` 共93項通過，使用暫存 Python 3.11 環境。未在部署容器或正式後台驗證。

- 本輪完整測試236項通過；測試涵蓋官方正反例、完整組合及各種拒收情境。此結果不等同已在部署容器完成端到端驗證。
- 本輪未執行後台提交、Telegram傳送、正式版本指定或 git push；修改在修正分支，尚待依協作規範審查合併。

本地驗證能證明文件一致性與「前收、全數成交」情境的預估合規，不能保證未知的當日VWAP、收盤價格或部分成交後仍然合規。實際結算要用次日DataPack對帳；價格漂移寬限、連續Active Share與累計警告等跨日狀態仍以主辦方紀錄為準。個股超限等 WARN 仍通知並允許上傳，不自行將寬限內的情形升級為拒收；Active Share 的單日預估不足也只作提醒，不推定已達連續日數的取消資格條件。

來源網址可讀性、敘事是否忠實支持模型決策及最新官方公告，仍需另行核對；單元測試全過不等於已獲主辦方認證，仍需在部署環境完成端到端驗證。

## 真實 DataPack 後續核對（2026-10-27）

使用 `DataPack_86_2026-10-28.json`，對應TEAM_11105、交易日10/28、結算日10/27；沒有missing、前日委託為executed且沒有排除成交。官方可交易淨值987,643,243.73元，與行情逐檔重算完全相同。

對 repository 已指定的10/28 1945版本做診斷副本重驗，未更動原檔、SUBMIT指標或歷史紀錄：

- 22檔持股，零委託，22筆續抱；現金7.4364%，最高單檔4979為8.8990%。
- 文件、引用、持股覆蓋、官方公式、posture與前收情境的股票池、檔數、個股上限、現金檢查均無發現問題。
- 完整抓取30檔ETF當下可取得的benchmark，資料日期為10/22或10/27；最低Active Share為58.44%（00984A），科技股票占股票部位83.748%。
- **未完整通過：台塑集團實際合計15.0434%，超過我方15%集團上限。** 這是內部mandate缺口，不能稱為官方違規；目前記為 WARN 並通知，不阻止上傳，也不把它標成零問題。

完整診斷與輸入綁定保存在 `logs/smoke/datapack-2026-10-28/verification.json`、`validation_state.json` 和D-Plan副本。該目錄不進版控、不進正式上傳流程。本次完成的是既有計畫的真實輸入重驗，仍未完成新計畫生成至官方結算的端到端驗證。
