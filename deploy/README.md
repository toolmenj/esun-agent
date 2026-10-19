# 執行機部署（實驗室伺服器 Docker 容器）

執行機每天自動：抓資料 → 產出明天的 D-Plan → 把關 → 指定要上傳的那一個檔案 → push 紀錄 → Telegram 傳檔。
人只需要在交易日早上把 Telegram 收到的檔案上傳到競技場（`workflow/submit_sop.md`）。

| 時間（台北） | 工作 | 做什麼 |
|---|---|---|
| 19:30 | collect-evening | 抓當天收盤行情、三大法人、除權息、月營收、重訊、處置股 |
| 19:45 | produce-evening | 明天是交易日 → 產出明天的 D-Plan，Telegram 傳檔 |
| 07:15 | collect-morning | 補前一晚 17:30 以後的重訊 |
| 07:20 | produce-morning | 前一晚沒產出時補產（已有就略過） |
| 07:25 | remind | 今天要上傳的檔案再傳一次 |
| 08:40 | escalate | 今天還沒有上傳紀錄 → 緊急告警（截止 08:55） |

排程在 `deploy/schedule.yaml`；容器內由 `tools/scheduler.py` 依台北時間執行，容器重啟後會補跑錯過的工作。

## 前置需求

- Docker 與 compose plugin（`docker compose version`）
- 對外連線：`www.twse.com.tw`、`openapi.twse.com.tw`、`www.tpex.org.tw`、`mopsov.twse.com.tw`、
  `www.moneydj.com`、`github.com`、`api.telegram.org`
- GitHub push 權限（二選一）：
  - **建議：deploy key**。主機上 `ssh-keygen -t ed25519 -f /srv/esun-secrets/deploy_key -N ""`，
    把 `deploy_key.pub` 交給隊長加到 repo → Settings → Deploy keys，勾選 **Allow write access**。
    只對這個 repo 有效；fine-grained token 無法限定在別人個人帳號下的 repo，所以不用 token。
  - 備案：classic token（`repo` 權限，範圍較大），填 `.env` 的 `GITHUB_TOKEN`

## 部署步驟

以下都在主機 repo 根目錄執行。先定義一個縮寫：

```bash
dc() { docker compose --env-file .env -f deploy/docker-compose.yml "$@"; }
```

**1. 取得程式碼（固定在 main）**：repo 是 private，用 deploy key clone（隊長加好 key 之後）

```bash
sudo mkdir -p /srv/esun-agent && sudo chown "$USER:$USER" /srv/esun-agent
GIT_SSH_COMMAND="ssh -i /srv/esun-secrets/deploy_key -o IdentitiesOnly=yes"   git clone git@github.com:toolmenj/esun-agent.git /srv/esun-agent
cd /srv/esun-agent
git config core.hooksPath .githooks
git config core.sshCommand "ssh -i /srv/esun-secrets/deploy_key -o IdentitiesOnly=yes"
cp deploy/.env.example .env && chmod 600 .env
sed -i "s/^RUNNER_UID=.*/RUNNER_UID=$(id -u)/; s/^RUNNER_GID=.*/RUNNER_GID=$(id -g)/" .env
```

**2. 建置映像並做冒煙測試**

```bash
dc build
dc run --rm runner date                                   # 應顯示 CST（台北時間）
dc run --rm runner python -m pytest tests/ -q             # 全部通過
dc run --rm runner python -m core.data.collect --only market --start 2026-10-14   # 交易所連線
```

**3. Telegram**

向 @BotFather 送出 `/newbot` 取得 token，填入 `.env` 的 `TELEGRAM_BOT_TOKEN`；對 bot 傳一句話，然後：

```bash
dc run --rm runner python -m core.ops.notify --whoami     # 印出 TELEGRAM_CHAT_ID=...，填入 .env
dc run --rm runner python -m core.ops.notify --test       # 手機應收到測試訊息
```

**4. 回補歷史（約 1 小時，中斷後重跑會續抓）**

```bash
dc run --rm runner python -m core.data.collect --start 2026-01-02
dc run --rm runner python -m core.data.collect --only news --start 2026-04-01
```

**5. 啟動**

```bash
dc up -d
docker logs -f esun-runner                                # 應看到「排程啟動」，手機也會收到
dc exec runner python tools/scheduler.py --list           # 今天各工作狀態
```

## 日常

- **看狀態**：`docker logs --tail 100 esun-runner`、`data/scheduler/<日期>.log`、`data/collect.log`
- **立刻跑一次某個工作**：`dc exec runner python tools/scheduler.py --once produce-evening`
- **更新程式**：不用手動；每次產出前會 `git pull --ff-only`。`requirements.txt` 有變動時要重建：`dc build && dc up -d`
- **記錄人工上傳**：`dc exec runner python -m core.dplan.submit <交易日> --record --note "競技場顯示成功"`
- **停止**：`dc down`

## 規則（協作規範）

- 這台是唯一的執行機：其他人不得執行 `tools/daily.py`（正式模式）或提交
- 主機上的 `/srv/esun-agent` 不可手動改程式、不可切分支：工作目錄不乾淨或不在 main 時，產出會停止並告警
- 正式紀錄 `logs/runs/<日期>/` 由執行機 commit 並 push 到 main；開賽前的演練寫 `logs/rehearsal/`（不進 git）
- 模式 `RUNNER_MODE=auto`：目標交易日在開賽日（`config/settings.yaml` 的 `contest.start_date`）之前自動演練，之後自動正式
