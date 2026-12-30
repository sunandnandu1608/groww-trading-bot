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
    # Core custom strategy parameters (Morning Peak-Trail & Dip-Rebound Compounder)
    # BOTH +5% and -4% are measured strictly from the price you BOUGHT the stock (avg_entry_price),
    # NOT % change in a single trading day.
    "profit_arm_pct": 5.0,            # Cross +5% above avg_entry_price to arm uprun peak tracker
    "trail_exit_drop_pct": 2.0,       # Sell only when drop from peak is STRICTLY > 2.0%
    "sell_if_below_profit_arm": True, # Also SELL IMMEDIATELY if price falls strictly below +5% arm price
    "rebound_buy_pct": 1.5,           # After sell, wait for >= +1.5% upward rally from trough
    "require_lower_than_sell": True,  # ONLY re-buy if current price < sold_price
    "require_net_profit_rebuy": False,# Optional extra buffer to cover delivery charges on re-buy
    "dip_buy_pct": 4.0,               # Legacy alias kept in sync with dip_arm_pct
    "dip_arm_pct": 4.0,               # Rule A: dip must cross -4% before arming rebound tracker (do NOT buy yet!)
    "dip_rebound_buy_pct": 2.0,       # Rule A: after -4% dip, uprally must cross > +2.0% from trough to buy
    "dip_window_start": "09:00",      # Rule A: strictly allowed between 09:00 AM and 10:00 AM IST
    "dip_window_end": "10:00",
    "dip_reference": "buy_price",     # 'buy_price' (avg_entry_price / anchor) | 'prev_close' | 'morning_open'
    "allow_dip_add_on_holding": True, # When HOLDING dips -4% below avg_entry_price, wait for >+2% rebound (once)

    # Rule B: Morning opening sell-off protection on OWNED stocks before 10:00 AM IST
    "enable_morning_open_dip_sell": True,     # Sell 100% if owned stock dips >= 2% from day's opening price before 10 AM
    "morning_open_dip_sell_pct": 2.0,         # -2.0% dip from morning_open
    "morning_selloff_window_start": "09:00",  # Active 09:00 AM – 10:00 AM IST
    "morning_selloff_window_end": "10:00",
    "morning_rebuy_rebound_pct": 2.0,         # OR Gate 1: resurge STRICTLY > +2.0% from trough AND < sold_price
    "morning_rebuy_inr_discount": 5.0,        # OR Gate 2: price <= sold_price - max(Rs 5.00, 0.4% of sold_price)
    "morning_rebuy_charge_safe": True,        # Enable max(Rs 5.00, min_discount_pct% of sold_price) floor
    "morning_rebuy_min_discount_pct": 0.4,    # 0.4% of sold_price minimum discount (beats CNC round-trip charges)

    "emergency_sl_pct": 10.0,         # Hard emergency stop-loss (-10% from avg_entry_price)
    "require_same_day_move": True,    # Only act on +5% / -4% if achieved in a SINGLE trading day (bought_date == today)
    "apply_same_day_to_emergency_sl": False,  # Keep -10% emergency SL active across days for capital protection
    "require_manual_approval": True,  # ALWAYS ask for explicit user approval BEFORE executing any buy or sell
    "require_indicator_confirm_dip": False,  # Require indicator support on dip buy
    "require_indicator_confirm_rebuy": False,# Require indicator support on rebound rebuy

    # Smart risk-based sizing (CNC 1x cash, conviction-scaled)
    "base_order_capital": 0.0,        # Base allocation per initial dip entry (INR)
    "max_capital_per_stock": 60000.0, # Hard cap per stock (INR)
    "use_conviction_sizing": True,    # Scale 0.5x–1.5x of base capital by indicator conviction
    "min_conviction_to_buy": 35,      # Skip initial dip buys below this score if enabled
    "max_open_positions": 8,
    "limit_protection_pct": 0.35,     # Market-price-protection buffer for LIMIT orders (SEBI 2026)

    # Market timing window (IST)
    "morning_window_only": _env_bool("ENABLE_MORNING_WINDOW_ONLY", True),
    "morning_start": os.getenv("MORNING_WINDOW_START", "09:00"),
    "morning_end": os.getenv("MORNING_WINDOW_END", "10:00"),
    "enforce_morning_on_exits": False,# Protect profits/SL across entire NSE session by default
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
