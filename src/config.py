import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

ROOT_DIR = Path(__file__).resolve().parent.parent

# Where state that must survive a redeploy/restart is kept (daily state, eval
# history, the trade logs). On Railway, attach a Volume: Railway sets
# RAILWAY_VOLUME_MOUNT_PATH to its mount path and this picks it up. Locally it
# falls back to data/. Override with PERSIST_DIR.
PERSIST_DIR = Path(os.getenv("PERSIST_DIR") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or (ROOT_DIR / "data"))


def _get_float(name: str, default: float) -> float:
    val = os.getenv(name)
    return float(val) if val else default


def _get_int(name: str, default: int) -> int:
    val = os.getenv(name)
    return int(val) if val else default


def _get_bool(name: str, default: bool) -> bool:
    val = os.getenv(name)
    return val.strip().lower() in ("1", "true", "yes") if val else default


# Angel One SmartAPI (read-only: quotes & historical candles only, never order placement)
ANGEL_API_KEY = os.getenv("ANGEL_API_KEY", "")
ANGEL_CLIENT_CODE = os.getenv("ANGEL_CLIENT_CODE", "")
ANGEL_PIN = os.getenv("ANGEL_PIN", "")
ANGEL_TOTP_SECRET = os.getenv("ANGEL_TOTP_SECRET", "")

# Telegram
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

# Risk / budget — all overridable via env vars so budget can change day to day
# without touching code (Railway lets you edit env vars per run/redeploy).
MAX_BUDGET = _get_float("MAX_BUDGET", 50000.0)
RISK_PER_TRADE_PCT = _get_float("RISK_PER_TRADE_PCT", 0.01)
MAX_PICKS = _get_int("MAX_PICKS", 3)
SQUARE_OFF_TIME = os.getenv("SQUARE_OFF_TIME", "15:15")

# Requires price to be on the "right side" of the day's VWAP (above for a
# LONG, below for a SHORT) before confirming a trigger -- a standard,
# well-evidenced intraday order-flow filter. Can't be backtested against
# our free NSE data (VWAP needs real intraday candles, which the daily
# bhavcopy doesn't have), so this is validated by watching live results,
# not a historical backtest. Set REQUIRE_VWAP_CONFIRMATION=false to
# disable if it turns out not to help.
REQUIRE_VWAP_CONFIRMATION = _get_bool("REQUIRE_VWAP_CONFIRMATION", True)

# Which stocks the screener looks at. "csv" = the hand-made list in
# data/universe.csv (~50 large caps); "liquid" = every NSE EQ stock in the
# daily bhavcopy that passes the liquidity/price floors below.
UNIVERSE_MODE = os.getenv("UNIVERSE_MODE", "csv").strip().lower()
# Minimum 20-day average daily traded value (close x volume), in rupees, and
# minimum price -- screens out illiquid names and penny stocks whose tick size
# is a big fraction of price. Apply in both modes (the large caps clear them).
UNIVERSE_MIN_DAILY_VALUE = _get_float("UNIVERSE_MIN_DAILY_VALUE", 50_000_000)  # Rs 5 crore
UNIVERSE_MIN_PRICE = _get_float("UNIVERSE_MIN_PRICE", 20)

# Stream live ticks over Angel's WebSocket instead of polling REST (see
# src/stream.py). Falls back to REST polling automatically whenever the stream
# is down; set STREAM_ENABLED=false to disable it entirely.
STREAM_ENABLED = _get_bool("STREAM_ENABLED", True)

# At most this many watchlist picks from one sector (0 = no cap). The picks
# are ranked by a technical score, and a trending sector can fill the whole
# list with what is really one correlated bet. Sectors come from the `sector`
# column of data/universe.csv (stocks without one are never capped).
MAX_PER_SECTOR = _get_int("MAX_PER_SECTOR", 2)

# --- Opening-gap fade for cheap liquid stocks (src/penny.py) -----------------
# Each morning the live stream reads every cheap, liquid stock's opening gap
# right after 09:15: a gap UP of PENNY_GAP_MIN or more is a SHORT alert, a gap
# DOWN of that size a BUY alert, with a percentage target and stop.
# The original Nifty-50 breakout strategy (watchlist, confirmations, summary,
# eval). Off: the service now runs only the gap-fade (penny) scan. Set
# MAIN_ENABLED=true to bring it back.
MAIN_ENABLED = _get_bool("MAIN_ENABLED", False)
# Overnight shock watch: after a big US sell-off, a Telegram note (and /shock) on
# which Indian stocks have historically gapped down the most on such mornings.
OVERNIGHT_ENABLED = _get_bool("OVERNIGHT_ENABLED", True)
OVERNIGHT_SHOCK_SPX = _get_float("OVERNIGHT_SHOCK_SPX", 0.015)  # S&P fell at least this much
# Nightly news report (RSS headlines read by Claude; needs ANTHROPIC_API_KEY and
# costs one API call per report). Sent at NEWS_TIME IST ahead of each trading day.
NEWS_ENABLED = _get_bool("NEWS_ENABLED", True)
NEWS_TIME = os.getenv("NEWS_TIME", "23:45")  # the day's news, for the next session
NEWS_MODEL = os.getenv("NEWS_MODEL", "claude-opus-5-5")
NEWS_EVAL_AI = _get_bool("NEWS_EVAL_AI", True)  # a second call after the close to explain the day's big movers
PENNY_ENABLED = _get_bool("PENNY_ENABLED", True)
# Market-wide opening gap (Nifty ETF, which is how overnight US moves and
# geopolitical shocks show up at the Indian open). Beyond this the gap fade has
# worked far less (265-day test: +0.2% vs +0.9% per trade); alerts say so, and
# with PENNY_SKIP_ON_SHOCK=true they are skipped on such days.
PENNY_SHOCK_GAP = _get_float("PENNY_SHOCK_GAP", 0.01)
PENNY_SKIP_ON_SHOCK = _get_bool("PENNY_SKIP_ON_SHOCK", False)
PENNY_PRICE_MIN = _get_float("PENNY_PRICE_MIN", 10)
PENNY_PRICE_MAX = _get_float("PENNY_PRICE_MAX", 100)
PENNY_MIN_DAILY_VALUE = _get_float("PENNY_MIN_DAILY_VALUE", 30_000_000)  # Rs 3 crore/day
PENNY_GAP_MIN = _get_float("PENNY_GAP_MIN", 0.02)  # 2%
PENNY_GAP_MAX = _get_float("PENNY_GAP_MAX", 0.05)  # beyond this: news/circuit/corporate action. Backtest: gaps >5% lost money, skip
PENNY_TARGET_PCT = _get_float("PENNY_TARGET_PCT", 0.03)
PENNY_STOP_PCT = _get_float("PENNY_STOP_PCT", 0.02)
PENNY_MAX_ALERTS = _get_int("PENNY_MAX_ALERTS", 3)  # per day
PENNY_MAX_DRIFT = _get_float("PENNY_MAX_DRIFT", 0.01)  # skip if already >1% off the open when seen
PENNY_ALLOW_SHORTS = _get_bool("PENNY_ALLOW_SHORTS", True)
# Heads-up around 09:10 from NSE's indicative pre-open prices, if Angel's feed
# carries them (experimental: what the feed shows before 09:15 is also recorded
# to penny_preopen.jsonl so we can check). Set false to skip the heads-up.
PENNY_PREOPEN = _get_bool("PENNY_PREOPEN", True)
PENNY_BUDGET = _get_float("PENNY_BUDGET", MAX_BUDGET)  # split evenly across PENNY_MAX_ALERTS

# Don't enter once price is already more than this many ATRs past the
# trigger -- a chase, with a stop sitting right back at the broken level.
# Backtest (realistic fills): entries >0.5 ATR past the trigger lost money
# and excluding them took 120 days from Rs -3.8k to Rs -0.9k. 0 disables.
MAX_CHASE_ATR = _get_float("MAX_CHASE_ATR", 0.5)

# Daily LLM-powered eval agent (src/eval_agent.py) -- optional. Without an
# API key it just skips itself (no error), same as Telegram being
# unconfigured. This is the one real recurring cost in this project: a
# small per-day charge to your Anthropic account for one API call, unlike
# everything else here which is free.
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
EVAL_MODEL = os.getenv("EVAL_MODEL", "claude-sonnet-5")

# Lets the eval agent open a GitHub PR proposing a tweak to one of a
# pre-approved whitelist of numeric constants (src/github_pr.py), which
# you approve or reject by replying to the Telegram message that names
# it. Optional -- without GITHUB_TOKEN set, this step is skipped and the
# eval just gives its prose analysis as before. Use a fine-grained PAT
# scoped to ONLY this one repo, with Contents + Pull requests read/write
# and nothing else.
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
GITHUB_REPO = os.getenv("GITHUB_REPO", "")  # "owner/repo"
GITHUB_BASE_BRANCH = os.getenv("GITHUB_BASE_BRANCH", "master")

MARKET_HOLIDAYS_FILE = ROOT_DIR / "data" / "market_holidays.txt"
UNIVERSE_CSV = ROOT_DIR / "data" / "universe.csv"
SCRIP_MASTER_URL = (
    "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
)
SCRIP_MASTER_CACHE = ROOT_DIR / "data" / "scrip_master_cache.json"
