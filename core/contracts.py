"""層與層之間的資料契約。

四個人分頭開發，唯一能保證接得起來的方式是先把交界的資料結構定死。
**改這裡等於改所有人的介面，必須開 PR 並讓另外三人知道。**

資料流：

    L0 資料   →  MarketSnapshot
    L1 特徵   →  FeatureFrame
    L2 模型   →  SignalSet
    L3 決策   →  TargetWeights
    L4 委託   →  list[Order]
    L5 敘事   →  Observation / Inference / MarketView / Decision / NoTradeDecision
    L6 組裝   →  D-Plan（由 core/dplan/build.py 組成，欄位對應官方 schema v4.3）

證據鏈那幾個 dataclass 的欄位名稱與官方 `D-Plan.schema.json` 完全一致，
`to_dict()` 的輸出可直接塞進 D-Plan，不要在這裡自創欄位（schema 的
additionalProperties 是 False，多一個欄位整份被拒）。
"""

from dataclasses import asdict, dataclass, field
from typing import Literal, Optional

Ticker = str  # 4 位數字，例：'2330'

Authority = Literal["twse", "tpex", "taifex", "mops", "fininst", "media", "vendor", "other"]
Regime = Literal["risk_on", "neutral", "risk_off"]
Stance = Literal["aggressive", "neutral", "defensive"]
NetExposure = Literal["increase", "hold", "reduce"]
Action = Literal["BUY", "ADD", "TRIM", "SELL_ALL"]
Side = Literal["BUY", "SELL"]


# ---------------------------------------------------------------- L0 資料層

@dataclass
class Quote:
    """單一標的的單日行情。成交均價是競賽的成交價基準，不可省略。"""
    ticker: Ticker
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: int          # 股數
    turnover: float      # 成交金額
    vwap: float          # 成交均價 = turnover / volume，競賽以此價成交


@dataclass
class MonthlyRevenue:
    """一家公司一個月份的營收公告。available_from 之前（不含）不得使用。"""
    ticker: Ticker
    period: str              # 'YYYY-MM'，營收所屬月份
    available_from: str      # 'YYYY-MM-DD'，法定公告期限（次月 10 日）的次日，回測一律以此為可用日
    revenue: float           # 千元
    yoy_pct: float           # 年增率（%）


@dataclass
class MarketSnapshot:
    """某一交易日收盤後的世界狀態。point-in-time，不得含當日之後的資訊。

    snapshot_hash 是確定性重放的錨：同一個 hash 必須重現同一份 D-Plan。
    """
    date: str
    quotes: dict[Ticker, Quote]
    taiex: dict[str, float]                    # {'close':…, 'chg_pct':…}
    institutional: dict[Ticker, float]         # 三大法人淨買賣超（億元）
    us_close: dict[str, float]                 # {'SOX_chg_pct':…, 'NDX_chg_pct':…}
    adr: dict[str, float]                      # {'TSM_adr_chg_pct':…}
    futures_night: dict[str, float]            # {'txf_night_close':…, 'gap_vs_day_pct':…}
    news: list["NewsItem"] = field(default_factory=list)
    # t 日已可取得的月營收（available_from ≤ date），至少近 13 個月，供營收動能與年增率比較
    revenue: list[MonthlyRevenue] = field(default_factory=list)
    snapshot_hash: str = ""


@dataclass
class NewsItem:
    """新聞或重大訊息。archive_url 在抓取當下就要拿到，事後補不回來。"""
    title: str
    url: str
    authority: Authority           # 報導內容填 media，行情數字填 vendor
    published_at: str
    fetched_at: str
    body: str = ""
    archive_url: Optional[str] = None
    tickers: list[Ticker] = field(default_factory=list)


# ---------------------------------------------------------------- L1/L2 特徵與模型

@dataclass
class FeatureFrame:
    """逐日 × 逐標的的特徵。values[ticker][feature_name] = 值。"""
    date: str
    values: dict[Ticker, dict[str, float]]
    feature_names: list[str]


@dataclass
class EventAdjustment:
    """LLM 讀事件（重訊、月營收公告等）後，對量化候選股的否決或降權。

    L3 組合建構必須套用：目標權重 × multiplier（veto 即剔除）。
    來源不放 source_id——S 編號要到組裝 D-Plan 時才連續編號——而是附原始證據，
    由 core/dplan/build.py 轉成 sources。沒有證據的調整不得產出。
    """
    ticker: Ticker
    action: Literal["veto", "downweight"]
    multiplier: float              # veto 固定 0.0；downweight 介於 0 與 1 之間（不含）
    reason: str                    # 一句話，之後成為 inference.logic 的素材
    evidence: list[NewsItem]

    def __post_init__(self):
        if not self.evidence:
            raise ValueError(f"{self.ticker} 的事件調整沒有證據")
        if self.action == "veto" and self.multiplier != 0.0:
            raise ValueError(f"{self.ticker} veto 的 multiplier 必須是 0.0")
        if self.action == "downweight" and not 0.0 < self.multiplier < 1.0:
            raise ValueError(f"{self.ticker} downweight 的 multiplier 必須介於 0 與 1 之間")


@dataclass
class SignalSet:
    """模型輸出。缺值就不要放進 dict，不要用 0 或 NaN 填。"""
    date: str
    vol_forecast: dict[Ticker, float] = field(default_factory=dict)      # M1 預測日波動度
    return_rank: dict[Ticker, float] = field(default_factory=dict)       # M2 當日 150 檔內百分位，0–1，1 最看好
    overnight: dict[Ticker, float] = field(default_factory=dict)         # M3 隔夜收斂訊號
    regime: Optional[Regime] = None                                      # M4 → market_view.regime
    regime_confidence: Optional[float] = None
    event_adjust: dict[Ticker, EventAdjustment] = field(default_factory=dict)  # LLM 否決／降權


# ---------------------------------------------------------------- L3 組合層

@dataclass
class Holding:
    ticker: Ticker
    shares: int          # 必為 1000 的倍數


@dataclass
class Portfolio:
    """持股與現金。

    ⚠️ holdings 一律來自主辦方資料包（core/ledger/datapack.py），不可自行推算。
       委託未必全部成交，實際持股只有結算後才確定；賣超 → 整份 D-Plan 拒收（C13）。
    """
    date: str
    holdings: dict[Ticker, int]      # ticker → 股數
    cash: float
    nav: float

    def weight(self, ticker: Ticker, price: float) -> float:
        return self.holdings.get(ticker, 0) * price / self.nav if self.nav else 0.0

    def cash_pct(self) -> float:
        return self.cash / self.nav if self.nav else 0.0


@dataclass
class TargetWeights:
    """目標權重。組合層的輸出、委託層的輸入。

    合規檢查在這裡就要過，不要留到產生委託之後：
    檔數 20–30、單檔 ≤10%（2330 ≤25%）、現金 0–25%、Active Share ≥20%。
    """
    date: str
    weights: dict[Ticker, float]
    rationale: dict[Ticker, str] = field(default_factory=dict)   # 給 L5 敘事層當素材


# ---------------------------------------------------------------- L4 委託層

@dataclass
class Order:
    """委託。欄位對應 D-Plan schema；derivation_detail 是選填但強烈建議填。

    官方公式（不可手調）：
        target_shares = floor(target_weight × prev_nav ÷ prev_close ÷ 1000) × 1000
        order_shares  = target_shares − current_shares
    """
    ticker: Ticker
    side: Side
    shares: int
    decision_ref: str
    derivation_detail: Optional[str] = None

    def to_dict(self) -> dict:
        d = asdict(self)
        return {k: v for k, v in d.items() if v is not None}


# ---------------------------------------------------------------- L5 證據鏈

@dataclass
class Source:
    source_id: str                 # S1, S2, ... 從 1 連續遞增
    authority: Authority
    url: str
    content_as_of: str             # 內容「描述的時點」，不是抓取時間
    name: Optional[str] = None
    fetched_at: Optional[str] = None
    archive_url: Optional[str] = None
    published_at: Optional[str] = None

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class Observation:
    """只寫事實，不寫判斷。判斷屬於 Inference。"""
    obs_id: str                    # O1, O2, ...
    source_ref: list[str]
    statement: str
    values: dict[str, float]
    topic: Optional[str] = None

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class MarketView:
    """每日一份。posture 是承諾不是敘述——委託加總必須與它相符（C9）。"""
    basis_refs: list[str]
    logic: str
    regime: Regime
    stance: Stance
    net_exposure_intent: NetExposure
    target_cash_pct_range: tuple[float, float]
    counter_evidence: Optional[str]        # 沒有就填 None，欄位不可省略
    confidence: Optional[float] = None

    def to_dict(self) -> dict:
        out = {
            "basis_refs": self.basis_refs,
            "logic": self.logic,
            "regime": self.regime,
            "stance": self.stance,
            "posture": {
                "net_exposure_intent": self.net_exposure_intent,
                "target_cash_pct_range": list(self.target_cash_pct_range),
            },
            "counter_evidence": self.counter_evidence,
        }
        if self.confidence is not None:
            out["confidence"] = self.confidence
        return out


@dataclass
class Inference:
    inf_id: str                    # I1, I2, ...
    premise_refs: list[str]
    logic: str
    counter_evidence: Optional[str]        # 沒有就填 None，欄位不可省略
    conclusion: Optional[str] = None
    confidence: Optional[float] = None

    def to_dict(self) -> dict:
        out = asdict(self)
        out["counter_evidence"] = self.counter_evidence     # 保留 None
        return {k: v for k, v in out.items()
                if v is not None or k == "counter_evidence"}


@dataclass
class Decision:
    decision_id: str               # D1, D2, ...
    ticker: Ticker
    action: Action
    target_weight: float
    inference_refs: list[str]
    risk_check: Optional[str] = None
    funding_for: Optional[list[str]] = None    # 指向同日的 BUY/ADD 決策

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class NoTradeDecision:
    """每一檔續抱持股都要有一筆。上限 30 筆，且 inferences 上限 60 筆，
    所以理由要歸併到共用 inference，不要一檔配一個 inference。"""
    ticker: Ticker
    reason_refs: list[str]
    reason: Optional[str] = None

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class AgentMetadata:
    model_provider: str
    model_version: str
    run_started_at: str
    run_completed_at: str
    code_version: str              # git:<short hash>，跑之前自動 commit 取得
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    tool_use_count: Optional[int] = None

    def to_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}
