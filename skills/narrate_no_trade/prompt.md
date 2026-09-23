# Skill: narrate_no_trade

**職責**：為每一檔續抱持股生成不交易理由

**輸入**：持股清單 + inferences
**輸出**：no_trade_decisions[]

## 約束
持股 20-30 檔時這裡每天要產 20+ 筆，且 maxItems=30。
inferences 上限 60 筆，故不交易理由應歸併到共用 inference，不要一檔一筆。

## 提示詞
<!-- TODO: 撰寫提示詞本體。
     注意：提示詞模板算程式碼的一部分（撰寫指南⑦），
     改提示詞 = 改版 = 必須換新的 code_version。 -->

## 版本
- v0.1 (未實作)
