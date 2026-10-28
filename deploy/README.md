# 執行機部署

執行機每天自動：抓資料 → 產出明天的 D-Plan → 把關 → 指定要上傳的那一個檔案 → push 紀錄 → Telegram 傳檔 → 自動上傳（#46）。
人只在推播「🚨 自動上傳失敗」時手動上傳 Telegram 收到的檔案；資料包自動下載失敗時，再手動轉傳給 Telegram bot（`workflow/submit_sop.md`）。

| 時間（台北） | 工作 | 做什麼 |
|---|---|---|
| 07:15 | collect-morning | 補前一晚 17:30 以後的重訊 |
| 07:20 | produce-morning | 前一晚沒產出時補產（已有就略過）；早上產出會納入到當下為止的重訊 |
| 07:22 | recheck-morning | 今天已有指定檔案時，納入盤前重訊重跑事件否決；事件調整不同才改版並推播「🔄 改版」，失敗沿用晚上版本 |
| 07:24 | upload-morning | 指定的版本還沒上傳就自動上傳（產出、改版後也會立即上傳；19:30 前產出的由這裡上傳）；失敗推播檔案請人手動上傳 |
| 07:25 | remind | 指定的版本還沒上傳 → 再傳一次檔案 |
| 08:10 | upload-retry | 同 upload-morning，再試一次 |
| 08:40 | escalate | 指定的版本還沒有上傳紀錄 → 緊急告警（截止 08:55） |
| 12:00 | heartbeat | 報平安；**哪天沒收到，就是執行機停了** |
| 19:30 | collect-evening | 抓當天收盤行情、三大法人、除權息、月營收、重訊、處置股 |
| 19:45 | produce-evening | 明天是交易日 → 自動下載資料包（失敗推播提醒、改收轉傳的檔案）→ 產出明天的 D-Plan，Telegram 傳檔。沒有結算後的資料包就先不產出 |
| 20:30、21:30、22:30 | produce-retry-1～3 | 資料包轉傳後重跑（已產出就略過） |

排程在 `deploy/schedule.yaml`，由 `tools/scheduler.py` 依台北時間執行（不看機器時區），重啟後會補跑錯過的工作。

兩種部署方式擇一：

- **A. 一般 Linux（實驗室：SSH 進去的 Ubuntu 容器）**：直接用 Python 虛擬環境執行，下面的步驟
- B. 有 Docker 的主機：`deploy/Dockerfile`、`docker-compose.yml`（見最下方）

## 前置需求

- Ubuntu 22.04 以上，Python **3.11 以上**（建議 3.12；Ubuntu 24.04 內建 3.12）、git、curl、
  **libgomp1**（LightGBM 需要；沒有它選股模型每天都會失敗，`setup.sh` 會檢查）
- 對外連線：`www.twse.com.tw`、`openapi.twse.com.tw`、`www.tpex.org.tw`、`mopsov.twse.com.tw`、
  `www.moneydj.com`、`github.com`、`api.telegram.org`
- GitHub push 權限：**repo 的 deploy key**（只對這個 repo 有寫入權；fine-grained token 無法限定在別人個人帳號下的 repo）

## A. 一般 Linux 部署

**1. 安裝系統套件**（容器內通常是 root，不需要 sudo）

```bash
apt-get update && apt-get install -y git curl ca-certificates python3 python3-venv tzdata libgomp1 procps
```

**2. deploy key**

```bash
mkdir -p ~/.ssh && chmod 700 ~/.ssh
ssh-keygen -t ed25519 -f ~/.ssh/esun_deploy_key -N "" -C "esun-runner@lab"
cat ~/.ssh/esun_deploy_key.pub
```

把 `.pub` 那一行交給隊長：repo → Settings → Deploy keys → Add deploy key，勾選 **Allow write access**。
沒有 `.pub` 的檔案是私鑰，不給任何人。

**3. 取得程式碼（固定在 main）**

```bash
export GIT_SSH_COMMAND="ssh -i $HOME/.ssh/esun_deploy_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"
git clone git@github.com:toolmenj/esun-agent.git ~/esun-agent
cd ~/esun-agent
git config core.sshCommand "ssh -i $HOME/.ssh/esun_deploy_key -o IdentitiesOnly=yes"
```

**4. 初始化**（建立 `.venv`、安裝套件、設定 git、建立 `.env`）

```bash
bash deploy/setup.sh
.venv/bin/python -m pytest tests/ -q
```

**5. 參賽者後台帳號**（自動下載資料包，只讀）：在 `.env` 填 `ESUN_EMAIL`、`ESUN_PASSWORD`（隊員自己的帳號；`.env` 權限 600，不進版控）。

**6. Telegram**：向 @BotFather `/newbot` 取得 token，填入 `.env` 的 `TELEGRAM_BOT_TOKEN`；對 bot（或有 bot 的群組）傳一句話，然後：

```bash
set -a; . ./.env; set +a
.venv/bin/python -m core.ops.notify --whoami      # 印出 TELEGRAM_CHAT_ID=...，填入 .env
set -a; . ./.env; set +a
.venv/bin/python -m core.ops.notify --test        # 手機應收到測試訊息
```

**7. 回補歷史**（從 2024-10-01 起，與研究資料、回測期間一致（#52）；約 3–4 小時，中斷後重跑會續抓；`nohup` 讓登出 SSH 也不中斷）

```bash
nohup sh -c '.venv/bin/python -m core.data.collect --start 2024-10-01 && .venv/bin/python -m core.data.collect --only news --start 2026-04-01' > data/backfill.log 2>&1 &
tail -f data/backfill.log
```

**8. 啟動**

```bash
bash deploy/start.sh       # 背景執行，登出也繼續；手機會收到「執行機排程已啟動」
bash deploy/status.sh      # 排程是否在跑、今天各工作狀態、最近紀錄
```

### 日常

| 要做什麼 | 指令 |
|---|---|
| 看狀態 | `bash deploy/status.sh` |
| 立刻跑一次某個工作 | `set -a; . ./.env; set +a; .venv/bin/python tools/scheduler.py --once produce-evening` |
| 記錄人工上傳 | `.venv/bin/python -m core.dplan.submit <交易日> --record --note "競技場顯示成功"` |
| 停止／重新啟動 | `bash deploy/stop.sh`、`bash deploy/start.sh` |
| 更新程式 | 不用手動：每次產出前會 `git pull --ff-only`。`requirements.txt` 有變動時：`bash deploy/setup.sh` 後 `stop` 再 `start` |

**重放封存要保留**：`data/archive/`（每次產出用到的輸入，12/2 資格審查重放用，約首日 5 MB、之後每天增加不多）
不在 git 裡，不可刪除；每週備份一次：`.venv/bin/python tools/replay_day.py --export ~/replay_archive_$(date +%F).tar.gz`。
抽查某天能否重放：`.venv/bin/python tools/replay_day.py <交易日>`（逐位元相同才算通過）。

**容器重啟後**：容器沒有 systemd，排程不會自己起來，要再執行一次 `bash deploy/start.sh`（錯過的工作會在時限內補跑）。
每天 12:00 的心跳就是用來發現這件事：沒收到就登入檢查。

### 外部監控（執行機斷網時也會告警）

10/27 執行機從清晨斷網到 08:55：自動上傳、所有 Telegram 推播都送不出去，沒有人被通知。
執行機自己發的告警擋不住這種事，所以另外有兩層「收不到消息就叫人」的監控，都不在執行機上：

1. **healthchecks.io 心跳**（斷網、當機、排程卡住 → 約 35 分鐘內告警）
   - 到 https://healthchecks.io 註冊（免費），New Check：Period **5 分鐘**、Grace **30 分鐘**
     （產出一次 1–2 分鐘、工作逾時 60 分鐘，排程跑工作時不會 ping）
   - Integrations 加 Telegram（和全隊的群組）與 Email
   - 把 ping 網址填進 `.env` 的 `HEALTHCHECK_URL`，再 `bash deploy/stop.sh && bash deploy/start.sh`
2. **GitHub 交易日巡檢**（`.github/workflows/watchdog.yml` → `tools/watchdog.py`，台北 07:45、08:25）
   - 檢查 main 上今天有沒有 `SUBMIT.json` 和對應 hash 的上傳紀錄；沒有就推播 Telegram，並讓 workflow 失敗（GitHub 寄信）
   - repo → Settings → Secrets and variables → Actions：新增 `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`（和 `.env` 相同）
   - 執行機上傳後自動 push 上傳紀錄；人工上傳後的 `python -m core.dplan.submit <日期> --record` 也會 push。
     沒 push 上去的紀錄，下一次 upload 工作（07:24、08:10）會補推
   - 手動測試：Actions → 執行機巡檢 → Run workflow（可填日期）

## 規則（協作規範）

- 這台是唯一的執行機：其他人不得執行 `tools/daily.py`（正式模式）或提交
- 執行機上的 repo 不可手動改程式、不可切分支：工作目錄不乾淨或不在 main 時，產出會停止並告警
- 正式紀錄 `logs/runs/<日期>/` 由執行機 commit 並 push 到 main；開賽前的演練寫 `logs/rehearsal/`（不進 git）
- `RUNNER_MODE=auto`：目標交易日在開賽日（`config/settings.yaml` 的 `contest.start_date`）之前自動演練，之後自動正式
- `RUNNER_LLM=1`：LLM 事件否決（需要 `ANTHROPIC_API_KEY`；失敗時當天不調整、照常產出並告警）

## B. 有 Docker 的主機

```bash
dc() { docker compose --env-file .env -f deploy/docker-compose.yml "$@"; }
cp deploy/.env.example .env && chmod 600 .env     # RUNNER_UID/GID 填 id -u / id -g，DEPLOY_KEY_PATH 填私鑰路徑
dc build && dc run --rm runner python -m pytest tests/ -q
dc up -d && docker logs -f esun-runner
```

映像只固定執行環境（Python 3.12.9 與套件，凍結在 `/opt/pip-freeze.txt`），程式碼掛載主機上的 repo；
`entrypoint.sh` 以 deploy key（`/run/secrets/deploy_key`）設定 push。其餘指令在前面加 `dc run --rm runner` 即可。
