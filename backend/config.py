from __future__ import annotations

import math
import os
import re
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Dict

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

IST = timezone(timedelta(hours=5, minutes=30))

def _env_float(name, default, lo=None, hi=None):
    try:
        v=float(os.getenv(name,"").strip() or default)
    except Exception:
        v=float(default)
    if not math.isfinite(v): v=float(default)
    if lo is not None: v=max(lo,v)
    if hi is not None: v=min(hi,v)
    return v

def _env_int(name, default, lo=None, hi=None):
    try:
        v=int(float(os.getenv(name,"").strip() or default))
    except Exception:
        v=int(default)
    if lo is not None: v=max(lo,v)
    if hi is not None: v=min(hi,v)
    return v

def _env_bool(name, default=False):
    raw=os.getenv(name)
    if raw is None: return default
    return raw.strip().lower() in ("1","true","yes","on")

# Auth / binding: loopback by default; a token is required for any non-loopback
# client and for switching to LIVE (enforced in backend.main / engine).
BOT_HOST = os.getenv("BOT_HOST", "127.0.0.1").strip() or "127.0.0.1"
BOT_PORT = _env_int("BOT_PORT", 8000, 1, 65535)
BOT_API_TOKEN = os.getenv("BOT_API_TOKEN", "").strip()
BOT_DEMO_SEED = _env_bool("BOT_DEMO_SEED", False)
BOT_ENABLE_DOCS = _env_bool("BOT_ENABLE_DOCS", False)
APPROVAL_EXPIRY_MINUTES = _env_int("APPROVAL_EXPIRY_MINUTES", 5, 1, 30)
LIVE_PRICE_MAX_AGE_SEC = _env_float("LIVE_PRICE_MAX_AGE_SEC", 10.0, 2.0, 60.0)
TICK_SIZE = _env_float("TICK_SIZE", 0.05, 0.01, 1.0)
GROWW_EXPECTED_STATIC_IP = os.getenv("GROWW_EXPECTED_STATIC_IP", "").strip()
TELEGRAM_USER_ID = os.getenv("TELEGRAM_USER_ID", "").strip()
# Comma-separated YYYY-MM-DD exchange holidays (in addition to weekends).
BOT_HOLIDAYS = {x.strip() for x in os.getenv("BOT_HOLIDAYS", "").split(",") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", x.strip())}

# Groww Trading API rate limits (per SEBI April 2026 & Groww docs)
RATE_LIMITS = {
    "orders_per_sec": _env_int("MAX_ORDERS_PER_SECOND", 8, 1, 8),  # hard clamp: SEBI cap < 10/s
    "orders_per_min": 250,
    "live_data_per_sec": 10,
    "live_data_per_min": 300,
    "non_trading_per_sec": 20,
    "non_trading_per_min": 500,
}

# Startup mode is always PAPER; LIVE must be explicitly re-armed after
# restart/reconnect (see TradingEngine.set_mode). BOT_MODE is advisory only.
BOT_MODE = "PAPER"
DB_PATH = str(BASE_DIR / os.getenv("BOT_DB_PATH", "data/bot.db"))
STARTING_PAPER_CASH = _env_float("STARTING_PAPER_CASH", 500000.0, 0.0, 100000000.0)

GROWW_CONFIG = {
    "access_token_set": bool(os.getenv("GROWW_API_ACCESS_TOKEN", "").strip()),
    "api_key_set": bool(os.getenv("GROWW_API_KEY", "").strip()),
    "api_secret_set": bool(os.getenv("GROWW_API_SECRET", "").strip()),
    "totp_secret_set": bool(os.getenv("GROWW_TOTP_SECRET", "").strip()),
    "static_ip_registered": os.getenv("GROWW_STATIC_IP_REGISTERED", "false").lower() == "true",
}

DEFAULT_RULES: Dict[str, Any] = {
    # Sunand's rules (confirmed 2026-12-30). Trading rules apply ONLY to
    # stocks he owns (holdings + buy-back state after a rule sale).
    # Watchlist/scanner/unowned symbols are updates/alerts only — never
    # bought, sold, or put up for approval. There is NO dip-buy rule.
    #
    # +5% peak-trail (owned, bought any day — bought date never gates):
    # arm when the day change is >= +5% vs previous close OR >= +5% vs
    # today's open (either reference; missing/stale reference = no arm).
    "profit_arm_pct": 5.0,            # Day change >= +5% vs prev close OR open arms peak tracker
    "trail_exit_drop_pct": 2.0,       # Sell 100% (approval) when drop from peak is STRICTLY > 2.0%
    "sell_if_below_profit_arm": True, # Also sell (approval) if price falls below the +5% arming floor
    "rebound_buy_pct": 1.5,           # Peak-trail re-buy: >= +1.5% rebound from trough, below sold price, approval
    "require_lower_than_sell": True,  # Peak-trail re-buy ONLY if current price < sold_price
    "require_net_profit_rebuy": False,# Optional extra buffer to cover delivery charges on re-buy

    # Fall sell-buyback (owned): sell 100% at <= -2% vs today's open, any
    # time in session. 09:15-10:00 IST executes automatically with NO
    # approval (hardcoded window, not rule-configurable); after 10:00 the
    # same sell/buy-back needs manual approval. Buy back with net sale
    # proceeds (max whole shares, Rs60k cap) when price rises >= 1% from
    # the trough OR recovers to the sold price, whichever first. An
    # unfilled buy-back carries to the next day(s); trough/proceeds persist.
    "enable_fall_sell_buyback": True,
    "fall_sell_from_open_pct": 2.0,   # Sell 100% at <= -2.0% vs today's opening price
    "fall_rebuy_rebound_pct": 1.0,    # Buy back after >= +1.0% rise from trough (or at sold price)

    "emergency_sl_pct": 10.0,         # Hard emergency stop-loss (-10% vs avg_entry_price), approval required
    "require_manual_approval": True,  # Approval for every buy/sell EXCEPT fall sell-buyback 09:15-10:00 IST
    "require_indicator_confirm_rebuy": False,# Require indicator support on rebound rebuy

    # Risk caps (CNC 1x cash)
    "base_order_capital": 0.0,        # No fresh-capital buys (watchlist never trades anyway)
    "max_capital_per_stock": 60000.0, # Hard cap per stock (INR)
    "use_conviction_sizing": True,    # Legacy sizing knob; no fresh-buy path uses it
    "min_conviction_to_buy": 35,      # Legacy conviction floor; proceeds re-buys are rule-driven
    "max_open_positions": 8,          # New-position cap; never blocks sells/buy-backs of existing holdings
    "limit_protection_pct": 0.35,     # Market-price-protection buffer for LIMIT orders (SEBI 2026)

    "include_delivery_charges": True, # Estimate Groww CNC brokerage/STT/DP charges

    # Scanner & global controls
    "enable_dynamic_scanner": True,
    "scanner_max_stocks": 4,
    "max_daily_orders": _env_int("MAX_DAILY_ORDERS", 40, 1, 40),
    "daily_loss_kill_pct": 5.0,       # Halt new buys if realized loss today exceeds % of capital
}

TELEGRAM_CONFIG = {
    "enabled": os.getenv("TELEGRAM_APPROVALS_ENABLED", "true").lower() == "true",
    "bot_token_set": bool(os.getenv("TELEGRAM_BOT_TOKEN", "").strip()),
    "chat_id_set": bool(os.getenv("TELEGRAM_CHAT_ID", "").strip()),
}


def now_ist() -> datetime:
    return datetime.now(IST)


def parse_hhmm(value: str) -> time:
    h, m = value.strip().split(":")
    return time(int(h), int(m))


def is_trading_day(dt: datetime | None = None) -> bool:
    dt = dt or now_ist()
    return dt.weekday() < 5 and dt.strftime("%Y-%m-%d") not in BOT_HOLIDAYS


def is_in_nse_hours(dt: datetime | None = None) -> bool:
    dt = dt or now_ist()
    if not is_trading_day(dt):
        return False
    return time(9, 15) <= dt.time() <= time(15, 30)


# Fall sell-buyback auto-execution window (IST). HARDCODED on purpose:
# no rule update, NL command, or stored DB value can widen it.
AUTO_FALL_START = time(9, 15)
AUTO_FALL_END = time(10, 0)  # exclusive: at/after 10:00 approval is required


def is_auto_fall_window(dt: datetime | None = None) -> bool:
    dt = dt or now_ist()
    return is_trading_day(dt) and AUTO_FALL_START <= dt.time() < AUTO_FALL_END


def is_in_morning_window(start_str: str, end_str: str, dt: datetime | None = None) -> bool:
    """Morning window, clamped to the actual session. Invalid window strings
    fail closed (False) instead of silently widening. End is exclusive, so
    09:00-10:00 means 09:15 <= t < 10:00 on a trading day."""
    dt = dt or now_ist()
    if not is_trading_day(dt):
        return False
    try:
        start_t = parse_hhmm(start_str)
        end_t = parse_hhmm(end_str)
    except Exception:
        return False
    start_t = max(start_t, time(9, 15))
    end_t = min(end_t, time(15, 30))
    if end_t <= start_t:
        return False
    return start_t <= dt.time() < end_t


def tick_align(price: float, side: str, tick: float | None = None) -> float:
    """Align a limit price to the tick grid: BUY rounds up, SELL rounds down,
    so the sent limit is never worse than intended by rounding."""
    tick = tick or TICK_SIZE
    if not math.isfinite(price) or price <= 0 or tick <= 0:
        raise ValueError("invalid price/tick")
    units = price / tick
    aligned = (math.ceil(units - 1e-9) if side.upper() == "BUY" else math.floor(units + 1e-9)) * tick
    return round(max(aligned, tick), 2)


def redact_error(exc: object, limit: int = 200) -> str:
    """Error text safe to store/show: strips URLs (Telegram bot-token URLs),
    long token-like strings, and credential-looking key=value pairs."""
    text = str(exc)
    text = re.sub(r"https?://\S+", "<url>", text)
    text = re.sub(r"(?i)(token|secret|password|api[_-]?key|totp|authorization)\s*[:=]\s*\S+", r"\1=<redacted>", text)
    text = re.sub(r"\b[A-Za-z0-9_\-]{32,}\b", "<redacted>", text)
    return text[:limit]


def estimate_cnc_charges(side: str, price: float, qty: int, enabled: bool = True) -> float:
    """
    Estimate realistic Groww Equity Delivery (CNC) charges in INR.
    - Brokerage: 0.1% or Rs 20 (whichever is lower; min Rs 5)
    - STT: 0.1% on both buy and sell
    - Exchange txn (NSE): 0.00297%
    - SEBI turnover fee: 0.0001%
    - Stamp duty: 0.015% on buy only
    - GST: 18% on (brokerage + exchange txn + SEBI)
    - DP charge: ~Rs 16.5 + 18% GST on sell (approx Rs 19.47)
    """
    # Charges are always estimated for sizing/proceeds safety, even if a
    # legacy include_delivery_charges=false is stored.
    if qty <= 0 or price <= 0 or not math.isfinite(price):
        return 0.0
    if side.upper() not in ("BUY", "SELL"):
        raise ValueError(f"invalid side {side!r}")
    turnover = price * qty
    brokerage = min(20.0, max(5.0, turnover * 0.001))
    stt = turnover * 0.001
    exchange_txn = turnover * 0.0000297
    sebi_fee = turnover * 0.000001
    stamp_duty = turnover * 0.00015 if side.upper() == "BUY" else 0.0
    gst = 0.18 * (brokerage + exchange_txn + sebi_fee)
    dp_charge = 19.47 if side.upper() == "SELL" else 0.0
    return round(brokerage + stt + exchange_txn + sebi_fee + stamp_duty + gst + dp_charge, 2)
