"""推播到手機（Telegram bot）。失敗告警、每日摘要、把當天要上傳的 D-Plan 檔案直接傳到手機；
反方向收下人轉傳給 bot 的資料包（fetch_documents）。

設定（.env 或 config/secrets.env，不進版控）：
    TELEGRAM_BOT_TOKEN=<向 @BotFather 申請>
    TELEGRAM_CHAT_ID=<python -m core.ops.notify --whoami 查詢>

    python -m core.ops.notify --whoami      # 先對 bot 傳一句話，再執行：列出 chat id
    python -m core.ops.notify --test        # 送一則測試訊息

原則：推播是旁路，**永遠不讓主流程失敗**。沒設定或送不出去時回傳 False 並印到 stderr，
呼叫端照常往下走（排程的結束碼與 log 仍會記錄失敗）。錯誤訊息會遮掉 token。
"""

import argparse
import os
import sys
from pathlib import Path

import requests

from core.ledger.api import load_secrets

API = "https://api.telegram.org/bot{token}/{method}"
FILE = "https://api.telegram.org/file/bot{token}/{path}"
MAX_TEXT = 4000          # Telegram 上限 4096
MAX_CAPTION = 1000       # 檔案說明上限 1024


def _config():
    load_secrets()
    return os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")


def _call(method, token, data, files=None):
    url = API.format(token=token, method=method)
    last = None
    for _ in range(2):
        try:
            r = requests.post(url, data=data, files=files, timeout=20)
            body = r.json()
            if r.ok and body.get("ok"):
                return body
            last = f"HTTP {r.status_code} {body.get('description', '')}"
        except (requests.RequestException, ValueError) as exc:
            last = str(exc)
    raise RuntimeError(str(last).replace(token, "<token>"))


def send(text: str, file: Path | str | None = None) -> bool:
    """送出文字；附 file 時以檔案送出、text 當說明。成功回傳 True。"""
    token, chat = _config()
    if not token or not chat:
        print(f"[notify 未設定，只記錄] {text}", file=sys.stderr)
        return False
    try:
        if file:
            p = Path(file)
            with p.open("rb") as fh:
                _call("sendDocument", token, {"chat_id": chat, "caption": text[:MAX_CAPTION]},
                      files={"document": (p.name, fh, "application/json")})
            if len(text) > MAX_CAPTION:
                _call("sendMessage", token, {"chat_id": chat, "text": text[:MAX_TEXT]})
        else:
            _call("sendMessage", token, {"chat_id": chat, "text": text[:MAX_TEXT]})
        return True
    except (RuntimeError, OSError) as exc:
        print(f"[notify 送出失敗] {exc}\n{text}", file=sys.stderr)
        return False


def whoami() -> list[tuple[str, str]]:
    """最近對 bot 說過話的聊天室：(chat id, 名稱)。"""
    token, _ = _config()
    if not token:
        raise SystemExit("缺少 TELEGRAM_BOT_TOKEN")
    seen = {}
    for u in _call("getUpdates", token, {})["result"]:
        chat = (u.get("message") or u.get("channel_post") or {}).get("chat")
        if chat:
            seen[str(chat["id"])] = chat.get("title") or chat.get("username") or chat.get("first_name", "")
    return list(seen.items())


def fetch_documents(dest: Path | str) -> list[Path]:
    """收下 TELEGRAM_CHAT_ID 這個聊天室傳給 bot 的 .json 檔，原樣存進 dest（檔名前加訊息編號）。
    只收這個聊天室：其他人傳給 bot 的一律略過。處理過的訊息記在 dest/.telegram_offset，不會重複下載。
    回傳這次新存的檔案；未設定時回傳空清單，失敗丟 RuntimeError（訊息已遮掉 token）。"""
    token, chat = _config()
    if not token or not chat:
        return []
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    mark = dest / ".telegram_offset"
    offset = int(mark.read_text()) if mark.exists() else 0
    saved = []
    for u in _call("getUpdates", token, {"offset": offset, "timeout": 0})["result"]:
        msg = u.get("message") or {}
        doc = msg.get("document") or {}
        name = Path(doc.get("file_name", "")).name
        if str(msg.get("chat", {}).get("id")) == str(chat) and name.lower().endswith(".json"):
            path = _call("getFile", token, {"file_id": doc["file_id"]})["result"]["file_path"]
            try:
                r = requests.get(FILE.format(token=token, path=path), timeout=30)
                r.raise_for_status()
            except requests.RequestException as exc:
                raise RuntimeError(str(exc).replace(token, "<token>")) from None
            p = dest / f"{u['update_id']}_{name}"
            p.write_bytes(r.content)
            saved.append(p)
        mark.write_text(str(u["update_id"] + 1))
    return saved


def main(argv=None):
    ap = argparse.ArgumentParser(description="Telegram 推播")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--whoami", action="store_true", help="列出對 bot 說過話的 chat id")
    g.add_argument("--test", action="store_true", help="送一則測試訊息")
    args = ap.parse_args(argv)
    if args.whoami:
        rows = whoami()
        if not rows:
            print("沒有找到：先在 Telegram 對你的 bot 傳一句話，再執行一次")
        for cid, name in rows:
            print(f"TELEGRAM_CHAT_ID={cid}    # {name}")
        return 0
    from core.ops import clock
    return 0 if send(f"ESUN Agent 推播測試 {clock.now_ts()}") else 1


if __name__ == "__main__":
    sys.exit(main())
