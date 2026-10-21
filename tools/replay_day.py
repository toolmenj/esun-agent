"""確定性重放：用封存的輸入與當天的程式版本，重新產出 D-Plan，逐位元比對（12/2 資格審查用）。

    python tools/replay_day.py 2026-10-27                    # 重放當天指定上傳的版本（SUBMIT.json）
    python tools/replay_day.py 2026-10-27 --version 1945     # 指定版本
    python tools/replay_day.py 2026-10-27 --runs logs/rehearsal
    python tools/replay_day.py --all                         # 重放所有交易日的指定版本
    python tools/replay_day.py --export replay_archive.tar.gz   # 12/2：所有清單用到的輸入打包
    python tools/replay_day.py --import replay_archive.tar.gz   # 審查方：匯入封存包

做法：
1. 讀 versions/<時分>/inputs.json（core/ops/archive.py 寫的清單），從 data/archive 還原每一個輸入並驗證 hash
2. 在清單記錄的 commit 開一個暫時的 git worktree（程式、參數、提示詞都是當天那一版）
3. 在 worktree 裡呼叫 run_day，注入：封存的行情（只讀依據日以前）、重訊全文、Active Share benchmark、
   完整精度的結算持股與現金、LLM 錄製回應（請求內容不同就判定偏離）、當天的時間戳記
4. 比對重放產出與當天產出的 D-Plan sha256；另比對 snapshot_hash 與執行環境
結束碼：0 逐位元相同；1 不同；2 無法重放（缺封存、缺清單）
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

RUNS = ROOT / "logs" / "runs"
LLM_ERROR_PREFIX = "LLM 事件否決失敗，當天不做事件調整："


# ---------------------------------------------------------------- 注入物（在當天那一版程式碼裡執行）


class ReplayMismatch(RuntimeError):
    pass


def _ns(obj):
    """錄製的 SDK 回應（dict）→ 有屬性的物件；保留 to_dict() 讓 llm.record 照樣能落盤。"""
    if isinstance(obj, dict):
        ns = SimpleNamespace(**{k: _ns(v) for k, v in obj.items()})
        ns.to_dict = lambda o=obj: o
        return ns
    if isinstance(obj, list):
        return [_ns(x) for x in obj]
    return obj


class ReplayLLM:
    """依序回放錄製的 LLM 回應。請求（system、messages）與錄製不同時拋 ReplayMismatch。
    當天 LLM 失敗的話，拋出同名、同訊息的例外，讓告警與 D-Plan 走同一條路徑。"""

    def __init__(self, llm_dir: Path):
        llm_dir = Path(llm_dir)
        self.records = [json.loads(p.read_text(encoding="utf-8"))
                        for p in sorted(llm_dir.glob("event_veto_*.json")) if p.name != "event_veto_error.json"]
        err = llm_dir / "event_veto_error.json"
        self.error = json.loads(err.read_text(encoding="utf-8"))["error"] if err.exists() else None
        self.calls, self.mismatches = 0, []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        if self.calls >= len(self.records):
            if self.error:
                name, _, msg = self.error.removeprefix(LLM_ERROR_PREFIX).partition(": ")
                raise type(name, (Exception,), {})(msg)
            raise ReplayMismatch(f"第 {self.calls + 1} 次 LLM 呼叫沒有錄製回應")
        rec = self.records[self.calls]
        self.calls += 1
        if kwargs.get("system") != rec["system"] or kwargs.get("messages") != rec["messages"]:
            self.mismatches.append(f"第 {self.calls} 次 LLM 請求與錄製不同")
            raise ReplayMismatch(self.mismatches[-1])
        return _ns(rec["response"])


class ReplayLedger:
    """結算後持股與現金照錄製值（完整精度），不呼叫主辦方 API。"""

    def __init__(self, settled: dict):
        self.settled = settled

    def load(self, trade_date, snap, out_dir):
        from core.ledger.settlement import Settled
        s = self.settled
        return Settled({t: int(n) for t, n in s["holdings"].items()}, s["cash"], s["days_since_rebalance"],
                       s["record"], list(s["alerts"]))


def inner(manifest_path: Path, inputs: Path, out: Path) -> dict:
    """在當天那一版程式碼（worktree）裡執行：重放並回傳比對結果。"""
    import hashlib

    from core.contracts import NewsItem
    from core.ops import archive
    from core.store.snapshot import load_snapshots
    from run_day import _Unavailable, run_day

    man = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    inputs, out = Path(inputs), Path(out)
    snaps = load_snapshots(inputs / "market", until=man["as_of"])
    news = None
    if (inputs / "news_items.json").exists():
        news = [NewsItem(**d) for d in json.loads((inputs / "news_items.json").read_text(encoding="utf-8"))]
    elif man["use_llm"]:
        news = []
    bench_file = inputs / "benchmarks" / f"{man['benchmarks_day']}.json"
    if bench_file.exists():
        benchmarks = json.loads(bench_file.read_text(encoding="utf-8"))["etfs"]
    else:
        benchmarks = _Unavailable(RuntimeError(man.get("benchmarks_error") or "benchmark 未封存"))
    llm = ReplayLLM(inputs / "llm")
    result = run_day(man["trade_date"], use_llm=man["use_llm"], snaps=snaps, quiet=True,
                     ledger=ReplayLedger(man["settled"]), out_dir=out, runs_dir=out, news=news,
                     benchmarks=benchmarks, llm_client=llm, timestamps=tuple(man["timestamps"]),
                     news_until=man.get("news_until"))
    replayed = Path(result["dplan_path"]).read_bytes()
    sha = hashlib.sha256(replayed).hexdigest()
    env = archive.environment()
    env_diff = {k: [man["environment"]["packages"].get(k), v] for k, v in env["packages"].items()
                if man["environment"]["packages"].get(k) != v}
    if man["environment"]["python"] != env["python"]:
        env_diff["python"] = [man["environment"]["python"], env["python"]]
    return {"trade_date": man["trade_date"], "identical": sha == man["dplan_sha256"],
            "dplan_sha256": {"recorded": man["dplan_sha256"], "replayed": sha},
            "snapshot_hash_match": result["snapshot_hash"] == man["snapshot_hash"],
            "llm": {"recorded_calls": len(llm.records), "replayed_calls": llm.calls, "mismatches": llm.mismatches},
            "environment_diff": env_diff, "replayed_path": result["dplan_path"]}


# ---------------------------------------------------------------- 外層：還原輸入、開 worktree、比對


def _git(*args, cwd=ROOT, check=True) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    if check and r.returncode != 0:
        raise SystemExit(f"git {' '.join(args)} 失敗：{(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout.strip()


def version_dir(trade_date: str, runs: Path, version: str | None) -> Path:
    day = Path(runs) / trade_date
    if version is None:
        ptr = day / "SUBMIT.json"
        if not ptr.exists():
            raise SystemExit(f"{day} 沒有 SUBMIT.json：用 --version 指定要重放的版本")
        version = json.loads(ptr.read_text(encoding="utf-8"))["version"]
    vdir = day / "versions" / version
    if not (vdir / "inputs.json").exists():
        raise SystemExit(f"{vdir} 沒有 inputs.json（重放封存清單）")
    return vdir


def replay(vdir: Path, keep: bool = False, log=print) -> dict:
    from core.ops import archive

    vdir = Path(vdir).resolve()            # 重放在 worktree 裡執行（工作目錄不同），路徑一律用絕對路徑
    man = json.loads((vdir / "inputs.json").read_text(encoding="utf-8"))
    lost = archive.missing(man)
    if lost:
        raise SystemExit(f"封存缺少 {len(lost)} 個輸入（例：{lost[0]}）：先 --import 封存包，或確認 data/archive 完整")
    tmp = Path(tempfile.mkdtemp(prefix=f"replay_{man['trade_date']}_"))
    try:
        archive.materialize(man, tmp / "inputs")
        commit = man["commit"]
        here = _git("rev-parse", "HEAD")
        dirty = _git("status", "--porcelain", "--untracked-files=no")
        if commit == here and not dirty:
            code = ROOT
        else:
            if subprocess.run(["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=ROOT,
                              capture_output=True).returncode != 0:
                _git("fetch", "--quiet", "origin")               # 當天的 commit 不在本機：先從 GitHub 取回
            code = tmp / "code"
            _git("worktree", "add", "--quiet", "--detach", str(code), commit)
        log(f"重放 {man['trade_date']}（{vdir.name}，commit {commit[:7]}{'，於暫時 worktree' if code != ROOT else ''}）")
        r = subprocess.run([sys.executable, str(code / "tools" / "replay_day.py"), "--inner", str(vdir / "inputs.json"),
                            "--inputs", str(tmp / "inputs"), "--out", str(tmp / "out")],
                           cwd=code, capture_output=True, text=True, encoding="utf-8", errors="replace")
        lines = [x for x in r.stdout.splitlines() if x.startswith("REPLAY_RESULT ")]
        if r.returncode != 0 or not lines:
            raise SystemExit(f"重放執行失敗（結束碼 {r.returncode}）：\n{(r.stderr or r.stdout)[-2000:]}")
        res = json.loads(lines[-1].removeprefix("REPLAY_RESULT "))
        if not res["identical"]:
            res["diff"] = _diff(vdir / man["dplan"], Path(res["replayed_path"]))
        res["version"] = vdir.name
        return res
    finally:
        if (tmp / "code").exists():
            _git("worktree", "remove", "--force", str(tmp / "code"), check=False)
        if not keep:
            shutil.rmtree(tmp, ignore_errors=True)


def _diff(a: Path, b: Path, limit=10) -> list[str]:
    """兩份 D-Plan 不同的欄位路徑（前 limit 個）。"""
    out = []

    def walk(x, y, path):
        if len(out) >= limit:
            return
        if type(x) is not type(y):
            out.append(f"{path}: {str(x)[:60]} ≠ {str(y)[:60]}")
        elif isinstance(x, dict):
            for k in sorted(set(x) | set(y)):
                walk(x.get(k), y.get(k), f"{path}.{k}")
        elif isinstance(x, list):
            if len(x) != len(y):
                out.append(f"{path}: 長度 {len(x)} ≠ {len(y)}")
            for i, (u, v) in enumerate(zip(x, y)):
                walk(u, v, f"{path}[{i}]")
        elif x != y:
            out.append(f"{path}: {str(x)[:60]} ≠ {str(y)[:60]}")

    walk(json.loads(a.read_text(encoding="utf-8")), json.loads(b.read_text(encoding="utf-8")), "$")
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("trade_date", nargs="?")
    ap.add_argument("--version")
    ap.add_argument("--runs", default=str(RUNS))
    ap.add_argument("--all", action="store_true", help="重放所有交易日的指定版本")
    ap.add_argument("--keep", action="store_true", help="保留暫存目錄（除錯用）")
    ap.add_argument("--export", metavar="TAR", help="打包所有清單用到的輸入")
    ap.add_argument("--import", dest="import_", metavar="TAR", help="匯入封存包")
    ap.add_argument("--inner", metavar="MANIFEST", help=argparse.SUPPRESS)
    ap.add_argument("--inputs", help=argparse.SUPPRESS)
    ap.add_argument("--out", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    from core.ops import archive

    if args.inner:
        res = inner(Path(args.inner), Path(args.inputs), Path(args.out))
        print("REPLAY_RESULT " + json.dumps(res, ensure_ascii=False))
        return 0
    if args.import_:
        print(f"匯入 {archive.import_tar(Path(args.import_))} 個封存內容")
        return 0
    runs = Path(args.runs)
    if args.export:
        manifests = sorted(runs.glob("*/versions/*/inputs.json"))
        info = archive.export(manifests, Path(args.export))
        print(f"已打包 {info['manifests']} 份清單、{info['objects']} 個輸入 → {info['path']}")
        return 0
    if args.all:
        dirs = [version_dir(d.name, runs, None) for d in sorted(runs.glob("????-??-??")) if (d / "SUBMIT.json").exists()]
    elif args.trade_date:
        dirs = [version_dir(args.trade_date, runs, args.version)]
    else:
        ap.error("請指定交易日，或用 --all")
    worst = 0
    for vdir in dirs:
        res = replay(vdir, keep=args.keep)
        print(json.dumps(res, ensure_ascii=False, indent=1))
        print(("✅ 逐位元相同" if res["identical"] else "❌ 與當天產出不同") + f"：{res['trade_date']} 版本 {res['version']}")
        worst = max(worst, 0 if res["identical"] else 1)
    return worst


if __name__ == "__main__":
    sys.exit(main())
