"""
Central configuration for the BTC 5-min Polymarket bot.
All thresholds live here — nothing is hardcoded in logic modules.

"""
from dataclasses import dataclass, field
from typing import Optional
import os
from dotenv import load_dotenv

load_dotenv()


# ──────────────────────────────────────────────
# CREDENTIALS
# ──────────────────────────────────────────────
# PRIVATE_KEY authenticates trading — execution/order_manager.py's
# AsyncSecureClient (polymarket-client) derives its own L2 API auth from it,
# and auto-detects the wallet type (EOA / proxy / Gnosis Safe / deposit
# wallet) on-chain. No separate CLOB_API_KEY/SECRET/PASSPHRASE or
# SIGNATURE_TYPE config is needed or read anywhere in this codebase.
PRIVATE_KEY: str = os.getenv("PRIVATE_KEY", "")
POLYMARKET_HOST: str = "https://clob.polymarket.com"
GAMMA_HOST: str = "https://gamma-api.polymarket.com"
# Powers polymarket.com's own Profit/Loss widget — the dashboard reads its
# cumulative P&L series from here (live mode) so the curve/number match the
# site exactly instead of drifting from a locally-recomputed figure.
USER_PNL_HOST: str = "https://user-pnl-api.polymarket.com"
CHAIN_ID: int = 137  # Polygon mainnet

# Polymarket wraps most accounts (browser-wallet connect, email/Magic login,
# deposit wallets) in a proxy contract that actually custodies funds —
# PRIVATE_KEY only signs on behalf of that proxy, it doesn't hold the pUSD
# itself. If your Polymarket UI wallet address differs from the address
# derived from PRIVATE_KEY, set FUNDER_ADDRESS to that UI address so balance
# checks and orders target the right account.
FUNDER_ADDRESS: str = os.getenv("FUNDER_ADDRESS", "")

# Dashboard balance (live mode only) is read directly from FUNDER_ADDRESS's
# on-chain pUSD balance via a Polygon RPC call, rather than through the CLOB
# API — this always matches what polymarket.com's UI shows regardless of
# how the CLOB backend resolves the account internally.
POLYGON_RPC_URL: str = os.getenv("POLYGON_RPC_URL", "https://polygon-bor.publicnode.com")
# Polymarket's April 28 2026 "CLOB V2" upgrade replaced USDC.e with pUSD as the
# collateral token traders actually hold — FUNDER_ADDRESS's pUSD balance is
# what polymarket.com's UI shows now, not its USDC.e balance.
PUSD_CONTRACT_ADDRESS: str = os.getenv(
    "PUSD_CONTRACT_ADDRESS", "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
)  # pUSD — Polymarket's collateral token since the April 2026 CLOB V2 upgrade


# ──────────────────────────────────────────────
# OPERATIONAL MODE
# ──────────────────────────────────────────────
PAPER_TRADING: bool = os.getenv("PAPER_TRADING", "true").lower() == "true"
LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
# Comma-separated logger names to run at DEBUG while everything else stays at
# LOG_LEVEL — e.g. "__main__" shows every skip reason in evaluate_market without
# the rest of the DEBUG firehose. Empty = off.
LOG_DEBUG_MODULES: list = [
    m.strip() for m in os.getenv("LOG_DEBUG_MODULES", "").split(",") if m.strip()
]

# Dashboard "pause/resume trading" button (web/server.py's /api/trading/toggle)
# is gated on this fixed password — new trade entries stop while paused, but
# existing open positions still get managed (value exits/risk exits/reconciliation).
# Left blank by default so the endpoint always rejects until explicitly set.
TRADING_CONTROL_PASSWORD: str = os.getenv("TRADING_CONTROL_PASSWORD", "")

# Total USD ever deposited into the trading wallet — shown on the dashboard.
# No Polymarket API reports this (deposits are plain on-chain transfers, not
# an "activity" type their API tracks), so it's maintained by hand: bump this
# in .env whenever a real deposit is made. Display only — not used in sizing/
# risk logic.
TOTAL_DEPOSITS_USD: float = float(os.getenv("TOTAL_DEPOSITS_USD", "0.0"))

# The dashboard header's avatar is NOT configured here — it's a static file in
# the repo root (pol-profile-pic.png) served by web/server.py at /avatar.png.
# Replace that file to change the picture; no config or restart-time value needed.


# ──────────────────────────────────────────────
# SQLITE — position storage
# ──────────────────────────────────────────────
# Database file path. Relative paths resolve against the working directory
# (/data in Docker, which is the mounted ./data volume).
SQLITE_PATH: str = os.getenv("SQLITE_PATH", "polymarket_bot.db")

# BTC spot price feed source. Binance WS can return HTTP 451 (geo-blocked)
# depending on the server's region — switch source via env var, no code change.
#   "binance" (default) | "okx"
BTC_PRICE_SOURCE: str = os.getenv("BTC_PRICE_SOURCE", "binance").lower()

# Chainlink BTC/USD — the price Polymarket's BTC 5m markets actually resolve
# on, streamed from authenticated PolyBolt through the SDK.
# Used for the window-start reference and fair-value model.
CHAINLINK_API_KEY: str = os.getenv("CHAINLINK_API_KEY", "").strip()
CHAINLINK_SYMBOL: str = "btcusd"

# Master proxy switch. When True (default), feeds use the system HTTP_PROXY/
# HTTPS_PROXY env vars if set (needed when Polymarket's CLOB returns HTTP 403
# for this server's IP). When False, ALL feeds connect directly and ignore
# HTTP_PROXY/HTTPS_PROXY for the project's direct feed connections.
# PolyBolt uses the SDK's transport and system proxy handling independently.
PROXY_ENABLED: bool = os.getenv("PROXY_ENABLED", "true").lower() == "true"

# Local file backup of trade/position records (SQLite is the source of truth
# for stats/PnL; these files are kept only for manual inspection/debugging).
TRADE_LOG_FILE: str = "trades.jsonl"


MARKET_DURATION_SECONDS: int = 300
SPREAD_MAX_ALLOWED: float = 0.04
DEPTH_LEVELS_TO_CHECK: int = 5
MAX_CONCURRENT_POSITIONS: int = 2
MAX_DAILY_LOSS_USD: float = float(os.getenv("MAX_DAILY_LOSS_USD", "10000.0"))
ACCOUNT_BALANCE_USD: float = float(os.getenv("ACCOUNT_BALANCE_USD", "10000.0"))
ORDER_FILL_TIMEOUT_SECONDS: int = 8
SCANNER_POLL_INTERVAL: int = 15
MARKET_MIN_VOLUME_USD: float = 100.0

FAIR_VALUE_MIN_EDGE: float = float(os.getenv("FAIR_VALUE_MIN_EDGE", "0.03"))
FAIR_VALUE_VOL_LOOKBACK: int = 300
FAIR_VALUE_VOL_FLOOR_PER_S: float = 0.00002
FEE_PER_SHARE: float = float(os.getenv("FEE_PER_SHARE", "0.0"))
EDGE_TRADE_BUDGET_USD: float = float(os.getenv("EDGE_TRADE_BUDGET_USD", "5.0"))
EDGE_EXIT_MARGIN: float = float(os.getenv("EDGE_EXIT_MARGIN", "0.02"))
EDGE_EXIT_CONFIRM_BOOKS: int = int(os.getenv("EDGE_EXIT_CONFIRM_BOOKS", "1"))
EDGE_EXIT_CONFIRM_SECONDS: float = float(os.getenv("EDGE_EXIT_CONFIRM_SECONDS", "0"))
PAPER_VALIDATION_MARGIN: float = float(os.getenv("PAPER_VALIDATION_MARGIN", "0.02"))
EDGE_MAX_BOOK_AGE_SECONDS: float = 3.0
EDGE_MIN_ENTRY_REMAINING: float = 15.0
EDGE_FEES_CONFIGURED: bool = "FEE_PER_SHARE" in os.environ
EDGE_VOL_MIN_SAMPLES: int = 30
EDGE_VOL_MIN_SPAN_SECONDS: float = 60.0

SNAPSHOT_ENABLED: bool = os.getenv("SNAPSHOT_ENABLED", "true").lower() == "true"
SNAPSHOT_RETENTION_DAYS: int = int(os.getenv("SNAPSHOT_RETENTION_DAYS", "30"))
SNAPSHOT_OUTCOME_BACKFILL_MAX_AGE_S: int = 6 * 3600


@dataclass
class Valuation:
    """Probability estimate with data validity and supporting inputs."""
    passed: bool
    reason: str
    details: dict = field(default_factory=dict)


@dataclass
class TradeDecision:
    """Executable settlement-value trade within a fixed risk budget."""
    should_trade: bool
    side: str
    market_id: str
    token_id: str
    entry_price: float
    net_edge: float
    valuation_details: dict
    market_end_ts: float = 0.0
    trade_size_usd: float = 0.0
    tick_size: Optional[str] = None
    min_order_size: float = 0.0
    neg_risk: bool = False
    limit_price: float = 0.0
    shares: float = 0.0
    fee_per_share: float = 0.0
    evaluated_at: float = 0.0
    fair_probability: float = 0.0
    decision_id: str = ""

    def __str__(self) -> str:
        return f"TRADE {self.side} @ {self.entry_price:.3f} net_edge={self.net_edge:+.4f}"

# Validation-stage limits. Existing fixed budget is an additional ceiling.
RISK_SINGLE_FRACTION = float(os.getenv("RISK_SINGLE_FRACTION", "0.005"))
RISK_TOTAL_FRACTION = float(os.getenv("RISK_TOTAL_FRACTION", "0.01"))
RISK_DAILY_FRACTION = float(os.getenv("RISK_DAILY_FRACTION", "0.02"))
PAPER_VALIDATION_BUDGET = float(os.getenv("PAPER_VALIDATION_BUDGET", "5"))
PAPER_VALIDATION_SINGLE_CAP = float(os.getenv("PAPER_VALIDATION_SINGLE_CAP", "5"))
PAPER_VALIDATION_TOTAL_CAP = float(os.getenv("PAPER_VALIDATION_TOTAL_CAP", "10"))
PAPER_VALIDATION_DAILY_CAP = float(os.getenv("PAPER_VALIDATION_DAILY_CAP", "20"))
CALIBRATION_PATH = os.getenv("CALIBRATION_PATH", "")
CALIBRATION_REVIEW_PATH = os.getenv("CALIBRATION_REVIEW_PATH", "")
AI_ANALYSIS_ENABLED = os.getenv("AI_ANALYSIS_ENABLED", "false").lower() == "true"
AI_ANALYSIS_BASE_URL = os.getenv("AI_ANALYSIS_BASE_URL", "https://cf.api.fan/v1").rstrip("/")
AI_ANALYSIS_API_KEY = os.getenv("AI_ANALYSIS_API_KEY", "")
AI_ANALYSIS_MODEL = os.getenv("AI_ANALYSIS_MODEL", "")
AI_ANALYSIS_LOSS_THRESHOLD = float(os.getenv("AI_ANALYSIS_LOSS_THRESHOLD", str(MAX_DAILY_LOSS_USD)))

# ──────────────────────────────────────────────
# LOSS OPTIMIZATION — 快速止损与动态退出
# ──────────────────────────────────────────────
# 快速止损：入场后多少秒内edge转负立即退出
EDGE_FAST_STOP_WINDOW = float(os.getenv("EDGE_FAST_STOP_WINDOW", "30.0"))
# 快速止损的edge阈值：入场后如果edge低于此值触发快速止损
EDGE_FAST_STOP_THRESHOLD = float(os.getenv("EDGE_FAST_STOP_THRESHOLD", "0.0"))
# Z值反转止损：入场后Z值反转超过此标准差数触发止损
EDGE_Z_REVERSAL_THRESHOLD = float(os.getenv("EDGE_Z_REVERSAL_THRESHOLD", "1.5"))
# 临期强制平仓：距离到期少于此秒数强制平掉所有持仓
EDGE_FORCE_CLOSE_BEFORE_EXPIRY = float(os.getenv("EDGE_FORCE_CLOSE_BEFORE_EXPIRY", "180.0"))
# 动态退出：edge低于此值时立即评估退出（不等待确认）
EDGE_DYNAMIC_EXIT_THRESHOLD = float(os.getenv("EDGE_DYNAMIC_EXIT_THRESHOLD", "0.02"))
# 持仓最短时间：除非触发止损，否则至少持有此时间（避免过早退出盈利仓位）
EDGE_MIN_HOLD_SECONDS = float(os.getenv("EDGE_MIN_HOLD_SECONDS", "60.0"))
