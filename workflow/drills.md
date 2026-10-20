# 降級演練紀錄（#26）

- 執行時間：2026-10-20T10:08:31+08:00　程式版本：`git:1d580f7`　指令：`python tools/drill.py`
- 目標交易日 2026-10-21（依據 2026-10-19 收盤，真實行情與程式；只把外部服務換成故障）
- 結果：**8 / 8 通過**
- 「合法 D-Plan」= 提交前把關（`core/dplan/submit.preflight`）沒有擋下的問題；降級規則見 `workflow/fallback.yaml`

| 情境 | 模擬方式 | 預期 | 結果 | 實際告警／說明 |
|---|---|---|---|---|
| 正常（基準） | 持股 API、MoneyDJ、LLM、重訊都正常 | 合法 D-Plan，沒有告警 | ✅ | （無）（決策 22 筆，5.2 秒） |
| 持股 API 故障 | 持股 API 拋出錯誤 | 合法 D-Plan；改用保守持股並告警 | ✅ | 持股 API 失敗，改用保守持股：持股 API 無回應（演練）（決策 22 筆，2.8 秒） |
| Active Share 資料源故障 | MoneyDJ 連線失敗 | 合法 D-Plan；跳過 Active Share 換股並告警 | ✅ | Active Share benchmark 抓取失敗：ConnectionError('MoneyDJ 無回應（演練）（決策 22 筆，2.4 秒） |
| LLM 逾時 | LLM 呼叫逾時 | 合法 D-Plan；當天不做事件調整並告警 | ✅ | LLM 事件否決失敗，當天不做事件調整：TimeoutError: Request timed out（演練）（決策 22 筆，2.7 秒） |
| 重訊資料讀取失敗 | data/news 讀取拋錯 | 合法 D-Plan；事件否決只用月營收並告警 | ✅ | 重訊讀取失敗，事件否決只用月營收：data/news 讀取失敗（演練）（決策 22 筆，2.4 秒） |
| 斷網（以上全部同時故障） | 持股 API、MoneyDJ、LLM、重訊同時失敗 | 合法 D-Plan；三到四項告警（沒有重訊時若也沒有營收事件，LLM 不會被呼叫） | ✅ | 持股 API 失敗，改用保守持股：持股 API 無回應（演練）；重訊讀取失敗，事件否決只用月營收：data/news 讀取失敗（演練）；Active Share benchmark 抓取失敗：ConnectionError('MoneyDJ 無回應（演練）（決策 22 筆，2.8 秒） |
| 行情資料源故障 | 前一交易日的收盤行情抓不到（補抓也失敗） | 不產出、不指定上傳檔案；緊急告警（07:20 自動重試） | ✅ | 2026-10-21 的 D-Plan 未產出：2026-10-20 收盤行情抓不到（資料源異常），下次排程會重試 |
| 推播故障 | Telegram API 連線失敗 | 推播回報失敗，不讓主流程中斷 | ✅ | send() 回傳 False |

沒有涵蓋：主辦方提交 API（尚無規格，人工上傳見 `workflow/submit_sop.md`）、執行機停機（由每日 12:00 心跳發現）。
