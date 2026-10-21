"""重放輸入封存：每次產出 D-Plan 用到的全部輸入，存進內容定址倉庫，清單進 git。

12/2 資格審查要能證明「這份 D-Plan 就是這些輸入、這一版程式產出的」（README 第五節：確定性重放）。
原始資料在 data/（不進 git），而且會變：月營收檔會補上 first_seen、重訊頁面隔天會再抓到更多。
所以每次產出都把**當下**用到的檔案收進倉庫：

    data/archive/objects/<sha256 前 2 碼>/<sha256>     內容（同樣的檔案只存一份）
    logs/runs/<日期>/versions/<時分>/inputs.json       清單：每個輸入的邏輯路徑 → sha256（進 git）

輸入（邏輯路徑）：
    market/daily/<YYYYMMDD>.json    依據日以前的日行情＋三大法人（休市日列在 closed）
    market/exrights.json            除權除息
    market/revenue/<YYYY-MM>.json   月營收（含當下的 first_seen）
    news_items.json                 事件否決實際用到的重訊與處置股全文
    benchmarks/<日期>.json          Active Share 用的主動 ETF 前 10 大（當天快取）
    llm/<檔名>                      LLM 原始請求與回應（event_veto_*.json、event_veto_error.json）
另外記錄完整精度的結算持股與現金（ledger.json 的現金四捨五入到小數兩位，不能拿來重放）、時間戳記、
commit 與執行環境（Python 與關鍵套件版本）。

    python tools/replay_day.py --export archive.tar.gz   # 12/2：清單用到的內容全部打包
"""

import hashlib
import json
import platform
import subprocess
import tarfile
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STORE = ROOT / "data" / "archive" / "objects"
SCHEMA = "replay/1"
KEY_PACKAGES = ("lightgbm", "numpy", "pandas", "scikit-learn", "scipy", "anthropic", "jsonschema", "pyyaml")


class ArchiveError(RuntimeError):
    pass


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _obj(sha: str, store=STORE) -> Path:
    return Path(store) / sha[:2] / sha


def put(path: Path, store=STORE) -> str:
    data = Path(path).read_bytes()
    sha = sha256_bytes(data)
    dest = _obj(sha, store)
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(dest)
    return sha


def get(sha: str, store=STORE) -> bytes:
    p = _obj(sha, store)
    if not p.exists():
        raise ArchiveError(f"封存缺少內容 {sha[:12]}…（data/archive/objects 遺失或沒有匯入）")
    data = p.read_bytes()
    if sha256_bytes(data) != sha:
        raise ArchiveError(f"封存內容 {sha[:12]}… 的 hash 不符（檔案被改動）")
    return data


def environment() -> dict:
    pkgs = {}
    for name in KEY_PACKAGES:
        try:
            pkgs[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            pkgs[name] = None
    return {"python": platform.python_version(), "platform": platform.platform(), "packages": pkgs}


def _git(*args) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True).stdout.strip()


def record(out_dir: Path, result: dict, *, market: Path, active_etf: Path, store=STORE) -> Path:
    """產出後呼叫：收下輸入、寫 inputs.json。result 是 run_day 的回傳值。"""
    out_dir, market = Path(out_dir), Path(market)
    as_of = result["as_of"]
    files: dict[str, str] = {}
    cutoff = as_of.replace("-", "")
    daily = market / "daily"
    for p in sorted(daily.glob("*.json")):
        if p.stem <= cutoff:
            files[f"market/daily/{p.name}"] = put(p, store)
    closed = sorted(p.stem for p in daily.glob("*.closed") if p.stem <= cutoff)
    if (market / "exrights.json").exists():
        files["market/exrights.json"] = put(market / "exrights.json", store)
    for p in sorted((market / "revenue").glob("*.json")):
        files[f"market/revenue/{p.name}"] = put(p, store)
    if (out_dir / "news_items.json").exists():
        files["news_items.json"] = put(out_dir / "news_items.json", store)
    if result.get("benchmarks_day"):
        b = Path(active_etf) / f"{result['benchmarks_day']}.json"
        if b.exists():
            files[f"benchmarks/{b.name}"] = put(b, store)
    for p in sorted(out_dir.glob("event_veto_*.json")):
        files[f"llm/{p.name}"] = put(p, store)

    dplan = Path(result["dplan_path"])
    manifest = {
        "schema": SCHEMA,
        "trade_date": result["trade_date"], "as_of": as_of,
        "dplan": dplan.name, "dplan_sha256": sha256_bytes(dplan.read_bytes()),
        "snapshot_hash": result.get("snapshot_hash"),
        "commit": _git("rev-parse", "HEAD"), "code_version": result.get("code_version"),
        "timestamps": [result["run_started_at"], result["run_completed_at"]],
        "use_llm": result.get("use_llm", False),
        "news_until": result.get("news_until"),
        "benchmarks_day": result.get("benchmarks_day"),
        "benchmarks_error": (result.get("active_share") or {}).get("error"),
        "settled": result["settled"],
        "closed": closed,
        "files": files,
        "environment": environment(),
    }
    path = out_dir / "inputs.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    return path


def materialize(manifest: dict, dest: Path, store=STORE) -> Path:
    """把清單上的輸入還原到 dest（驗證每個 hash）。market/ 的目錄結構與 data/market 相同。"""
    dest = Path(dest)
    for logical, sha in manifest["files"].items():
        target = dest / logical
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(get(sha, store))
    (dest / "market" / "daily").mkdir(parents=True, exist_ok=True)
    for d in manifest.get("closed", []):
        (dest / "market" / "daily" / f"{d}.closed").touch()
    return dest


def missing(manifest: dict, store=STORE) -> list[str]:
    return [k for k, sha in manifest["files"].items() if not _obj(sha, store).exists()]


def export(manifests: list[Path], tar_path: Path, store=STORE) -> dict:
    """12/2 繳交：清單用到的內容與清單本身打包成一個檔案。"""
    shas, names = set(), []
    with tarfile.open(tar_path, "w:gz") as tar:
        for m in manifests:
            man = json.loads(Path(m).read_text(encoding="utf-8"))
            for sha in man["files"].values():
                if sha not in shas:
                    get(sha, store)                              # 先驗證
                    tar.add(_obj(sha, store), arcname=f"objects/{sha[:2]}/{sha}")
                    shas.add(sha)
            arc = f"manifests/{man['trade_date']}_{Path(m).parent.name}.json"
            tar.add(m, arcname=arc)
            names.append(arc)
    return {"manifests": len(names), "objects": len(shas), "path": str(tar_path)}


def import_tar(tar_path: Path, store=STORE) -> int:
    """審查方：把封存包的內容匯入倉庫（只接受 objects/ 底下、hash 正確的檔案）。"""
    n = 0
    with tarfile.open(tar_path, "r:gz") as tar:
        for member in tar.getmembers():
            if not member.isfile() or not member.name.startswith("objects/"):
                continue
            sha = Path(member.name).name
            data = tar.extractfile(member).read()
            if sha256_bytes(data) != sha:
                raise ArchiveError(f"封存包內容 {sha[:12]}… hash 不符")
            dest = _obj(sha, store)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            n += 1
    return n
