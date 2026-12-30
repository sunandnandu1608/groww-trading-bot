from __future__ import annotations

import os
import random
import threading
import uuid
import time
from collections import deque
from typing import Any, Dict, List, Optional, Tuple

from backend.config import GROWW_CONFIG, GROWW_EXPECTED_STATIC_IP, LIVE_PRICE_MAX_AGE_SEC, RATE_LIMITS, redact_error, tick_align
from backend.validation import validate_exchange, validate_symbol


class TokenBucketLimiter:
    """Rate limiter enforcing Groww API & SEBI 2026 order caps (<10 orders/sec)."""

    def __init__(self, max_per_sec: int, max_per_min: int) -> None:
        self.max_per_sec = max_per_sec
        self.max_per_min = max_per_min
        self._hits: deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        now = time.monotonic()
        with self._lock:
            while self._hits and now - self._hits[0] > 60.0:
                self._hits.popleft()
            if len(self._hits) >= self.max_per_min:
                return False
            recent_sec = sum(1 for t in self._hits if now - t <= 1.0)
            if recent_sec >= self.max_per_sec:
                return False
            self._hits.append(now)
            return True


class PaperSimAdapter:
    """
    Realistic NSE market simulator maintaining rolling OHLCV candle series per symbol.
    Supports scripted scenarios so the user can visually verify Rules 1, 2, 3, -4% dip,
    and -10% emergency SL in real time before connecting live Groww credentials.
    """

    def __init__(self) -> None:
        self._rng = random.Random(42)
        self._candles: Dict[str, List[Dict[str, float]]] = {}
        self._scenarios: Dict[str, List[float]] = {}
        self._scenario_names: Dict[str, str] = {}
        self._lock = threading.RLock()

    def ensure_history(self, symbol: str, anchor_price: float, prev_close: float) -> List[Dict[str, float]]:
        sym = symbol.upper()
        with self._lock:
            if sym in self._candles and len(self._candles[sym]) >= 25:
                return self._candles[sym]
            bars: List[Dict[str, float]] = []
            price = prev_close * (1.0 + self._rng.uniform(-0.012, 0.012))
            for i in range(44):
                drift = (anchor_price - price) / max(45 - i, 4) * 0.45
                shock = price * self._rng.uniform(-0.0045, 0.0045)
                nxt = max(1.0, round(price + drift + shock, 2))
                high = round(max(price, nxt) * (1.0 + self._rng.uniform(0.0008, 0.004)), 2)
                low = round(min(price, nxt) * (1.0 - self._rng.uniform(0.0008, 0.004)), 2)
                vol = round(self._rng.uniform(8500, 26000) * (1.6 if i > 38 else 1.0), 0)
                bars.append({
                    "t": i,
                    "open": round(price, 2),
                    "high": high,
                    "low": low,
                    "close": nxt,
                    "volume": vol,
                })
                price = nxt
            # Final bar sits at exact current anchor_price
            bars.append({
                "t": 44,
                "open": round(price, 2),
                "high": round(max(price, anchor_price) * 1.001, 2),
                "low": round(min(price, anchor_price) * 0.999, 2),
                "close": round(anchor_price, 2),
                "volume": round(self._rng.uniform(14000, 34000), 0),
            })
            self._candles[sym] = bars
            return bars

    def get_candles(self, symbol: str, anchor_price: float, prev_close: float) -> List[Dict[str, float]]:
        bars = self.ensure_history(symbol, anchor_price, prev_close)
        with self._lock:
            return list(bars[-90:])

    def queue_scenario(self, symbol: str, scenario: str, base_price: float, entry_or_ref: float) -> str:
        """
        Queue deterministic tick sequence to demonstrate every custom rule live:
          - 'uprun_trail_rebuy': rallies past +8%, dips 2.6% (SELL), drops more, rebounds +1.8% below sell (REBUY!)
          - 'hover_hold': rallies past +6%, hovers between +5.2% and +6.5% (<2% dip -> MUST HOLD!)
          - 'dip_entry': drops -5.6% below prev_close/open -> triggers Dip BUY -> bounces +1.5%
          - 'emergency_sl': plunges -11.2% below avg_entry -> triggers Emergency SL!
        """
        sym = symbol.upper()
        pts: List[float] = []
        base = max(entry_or_ref, 1.0)

        def _interp(start: float, end: float, steps: int) -> List[float]:
            if steps <= 1:
                return [round(end, 2)]
            return [round(start + (end - start) * (k / steps), 2) for k in range(1, steps + 1)]

        if scenario == "uprun_trail_rebuy":
            p0 = base_price
            p_arm = base * 1.055
            p_peak = base * 1.088
            p_hover = p_peak * 0.986   # -1.4% (must HOLD)
            p_sell = p_peak * 0.973    # -2.7% (>2% -> SELL!)
            p_trough = p_sell * 0.962  # negative rally finishes
            p_rebuy = p_trough * 1.022 # +2.2% rebound AND strictly < p_sell -> REBUY!
            p_end = p_rebuy * 1.015
            pts = (
                _interp(p0, p_arm, 5)
                + _interp(p_arm, p_peak, 6)
                + _interp(p_peak, p_hover, 4)
                + _interp(p_hover, p_sell, 4)
                + _interp(p_sell, p_trough, 7)
                + _interp(p_trough, p_rebuy, 6)
                + _interp(p_rebuy, p_end, 4)
            )
            label = "Uprun +8.8% → Hover (-1.4% HOLD) → Dip (-2.7% SELL) → Trough → +2.2% Rebuy"

        elif scenario == "hover_hold":
            p0 = base_price
            p_arm = base * 1.054
            p_hi = base * 1.068
            p_lo = p_hi * 0.984  # only 1.6% off peak -> strictly HOLD!
            pts = (
                _interp(p0, p_arm, 5)
                + _interp(p_arm, p_hi, 5)
                + _interp(p_hi, p_lo, 5)
                + _interp(p_lo, base * 1.065, 5)
                + _interp(base * 1.065, p_hi * 0.987, 5)
                + _interp(p_hi * 0.987, base * 1.072, 6)
            )
            label = "Upper-Range Hover (+5.2% to +7.2%, max drop 1.6% -> STRICT HOLD)"

        elif scenario == "dip_entry":
            p0 = base_price
            p_dip = base * 0.943  # -5.7% dip triggers BUY
            p_bounce = p_dip * 1.025
            pts = (
                _interp(p0, p_dip, 8)
                + _interp(p_dip, p_dip * 0.996, 3)
                + _interp(p_dip * 0.996, p_bounce, 6)
            )
            label = "Morning Dip -5.7% (Triggers Conviction-Sized BUY) → +2.5% Bounce"

        elif scenario == "emergency_sl":
            p0 = base_price
            p_crash = base * 0.888  # -11.2% triggers hard emergency SL
            pts = _interp(p0, p_crash, 10) + _interp(p_crash, p_crash * 0.99, 4)
            label = "Sharp Crash -11.2% (Triggers Hard Emergency SL -> Approval Prompt)"

        elif scenario == "multiday_blocked":
            p0 = base_price
            p_hi = base * 1.058  # +5.8% vs bought price, BUT bought 7 days ago -> MUST BLOCK!
            pts = _interp(p0, p_hi, 8) + _interp(p_hi, base * 1.062, 5)
            label = "Scenario 2: +5.8% After 7 Days (>1 day -> BLOCKED by Same-Day Rule)"

        elif scenario == "dip_rebound_buy":
            p0 = base_price
            p_arm = base * 0.955    # -4.5% arms DIP_TRAILING (do NOT buy yet!)
            p_trough = base * 0.942 # -5.8% lower bottom
            p_buy = p_trough * 1.026# +2.6% (>2%) uprally from trough -> BUY approval!
            pts = _interp(p0, p_arm, 5) + _interp(p_arm, p_trough, 4) + _interp(p_trough, p_buy, 6)
            label = "Rule A: Dip -4.5% (Arm) → -5.8% (Trough) → +2.6% Uprally (BUY Approval)"

        elif scenario == "morning_open_selloff":
            p0 = base_price
            p_sell = base * 0.976   # -2.4% below day's morning_open -> SELL 100% approval!
            p_trough = p_sell * 0.985
            p_rebuy = p_trough * 1.024  # +2.4% rebound below sold price -> REBUY max shares!
            pts = _interp(p0, p_sell, 6) + _interp(p_sell, p_trough, 5) + _interp(p_trough, p_rebuy, 6)
            label = "Rule B: Open -2.4% SELL → Trough → +2.4% Resurge (REBUY Max Shares)"

        else:
            return "Unknown scenario"

        with self._lock:
            self._scenarios[sym] = pts
            self._scenario_names[sym] = label
        return label

    def active_scenario(self, symbol: str) -> Optional[str]:
        with self._lock:
            sym = symbol.upper()
            return self._scenario_names.get(sym) if self._scenarios.get(sym) else None

    def next_tick(self, symbol: str, current_ltp: float, prev_close: float, state: str) -> Tuple[float, Optional[str]]:
        sym = symbol.upper()
        bars = self.ensure_history(sym, current_ltp, prev_close)
        with self._lock:
            scenario_q = self._scenarios.get(sym)
            scenario_label = None
            if scenario_q:
                nxt = float(scenario_q.pop(0))
                scenario_label = self._scenario_names.get(sym)
                if not scenario_q:
                    self._scenarios.pop(sym, None)
                    self._scenario_names.pop(sym, None)
            else:
                # Realistic gentle NSE microstructure drift
                vol_pct = 0.0042 if state in ("UPRUN_TRAILING", "DOWNRUN_WAITING") else 0.0028
                # Subtle mean reversion around prev_close if un-scenario'd
                delta_pct = self._rng.gauss(0.0, vol_pct)
                nxt = max(1.0, round(current_ltp * (1.0 + delta_pct), 2))

            last_t = bars[-1]["t"] if bars else 0
            bar = {
                "t": last_t + 1,
                "open": round(current_ltp, 2),
                "high": round(max(current_ltp, nxt) * (1.0 + self._rng.uniform(0.0002, 0.0018)), 2),
                "low": round(min(current_ltp, nxt) * (1.0 - self._rng.uniform(0.0002, 0.0018)), 2),
                "close": round(nxt, 2),
                "volume": round(self._rng.uniform(9000, 32000) * (1.7 if scenario_label else 1.0), 0),
            }
            bars.append(bar)
            if len(bars) > 120:
                self._candles[sym] = bars[-120:]
            return round(nxt, 2), scenario_label

    def place_order(
        self,
        symbol: str,
        side: str,
        quantity: int,
        price: float,
        limit_protection_pct: float = 0.35,
    ) -> Dict[str, Any]:
        side_u = side.upper()
        if side_u not in ("BUY", "SELL"):
            raise ValueError(f"invalid side {side!r}")
        validate_symbol(symbol)
        if int(quantity) <= 0 or not (price > 0):
            raise ValueError("invalid quantity/price")
        raw_limit = price * (1.0 + limit_protection_pct / 100.0) if side_u == "BUY" \
            else price * (1.0 - limit_protection_pct / 100.0)
        limit_price = tick_align(raw_limit, side_u)
        return {
            "broker_order_id": f"SIM-{uuid.uuid4().hex[:16]}",
            "status": "FILLED",
            "normalized_status": "FILLED",
            "filled_qty": int(quantity),
            "fill_price": round(price, 2),
            "limit_price": limit_price,
            "order_type": "LIMIT",
        }


class GrowwLiveAdapter:
    """
    Official Groww Trading API wrapper using `growwapi` SDK (NSE/BSE Equity CASH, CNC).
    Enforces:
      - Rate limit buckets (Orders 8/s & 250/min, Live Data 10/s & 300/min)
      - SEBI April 2026 Market-Price-Protection LIMIT orders (no naked market orders)
      - Safe readiness diagnostics without ever exposing raw secrets
    """

    def __init__(self) -> None:
        self._client = None
        self._access_token: Optional[str] = None
        self._feed = None
        self._feed_active = False
        self._feed_error: Optional[str] = None
        self._feed_last_tick_at: Optional[str] = None
        self._feed_symbols: List[str] = []
        self._ltp_cache: Dict[str, Any] = {}  # symbol -> (price, epoch_ts, exchange)
        self._cache_lock = threading.RLock()
        self._order_limiter = TokenBucketLimiter(
            RATE_LIMITS["orders_per_sec"], RATE_LIMITS["orders_per_min"]
        )
        self._data_limiter = TokenBucketLimiter(
            RATE_LIMITS["live_data_per_sec"], RATE_LIMITS["live_data_per_min"]
        )
        self._sdk_available = False
        self._last_error: Optional[str] = None
        self._try_import_sdk()

    def _try_import_sdk(self) -> None:
        try:
            import growwapi  # noqa: F401
            self._sdk_available = True
        except Exception:
            self._sdk_available = False

    def status(self) -> Dict[str, Any]:
        access_token = bool(os.getenv("GROWW_API_ACCESS_TOKEN", "").strip())
        api_key = bool(os.getenv("GROWW_API_KEY", "").strip())
        api_secret = bool(os.getenv("GROWW_API_SECRET", "").strip())
        totp = bool(os.getenv("GROWW_TOTP_SECRET", "").strip())
        static_ip = os.getenv("GROWW_STATIC_IP_REGISTERED", "false").lower() == "true"
        expected_ip_set = bool(GROWW_EXPECTED_STATIC_IP)
        feed_stale = False
        if self._feed_active and self._ltp_cache:
            ages = [self.cached_ltp_age(s) for s in list(self._ltp_cache)]
            feed_stale = all(a is None or a > LIVE_PRICE_MAX_AGE_SEC for a in ages)
            if feed_stale:
                self._feed_active = False
                self._feed_error = "Feed stale — no fresh ticks."
        ready = (self._sdk_available and (access_token or (api_key and (api_secret or totp)))
                 and static_ip and expected_ip_set)
        return {
            "sdk_installed": self._sdk_available,
            "access_token_set": access_token,
            "api_key_set": api_key,
            "api_secret_set": api_secret,
            "totp_secret_set": totp,
            "static_ip_registered": static_ip,
            "connected": self._client is not None,
            "live_ready": ready,
            "feed_active": self._feed_active,
            "feed_subscribed_count": len(self._feed_symbols),
            "feed_last_tick_at": self._feed_last_tick_at,
            "feed_error": redact_error(self._feed_error) if self._feed_error else None,
            "expected_static_ip_set": expected_ip_set,
            "last_error": redact_error(self._last_error) if self._last_error else None,
            "sebi_rules_note": (
                "SEBI April 2026: Live API order placement requires a whitelisted Static IP, "
                "daily 2FA/token refresh (expires 06:00 AM IST), LIMIT price protection, and <10 orders/sec."
            ),
            "env_flags": GROWW_CONFIG,
        }

    def connect(self) -> Tuple[bool, str]:
        self._try_import_sdk()
        if not self._sdk_available:
            self._last_error = "growwapi SDK not installed. Run: pip install growwapi"
            return False, self._last_error

        token = os.getenv("GROWW_API_ACCESS_TOKEN", "").strip()
        api_key = os.getenv("GROWW_API_KEY", "").strip()
        api_secret = os.getenv("GROWW_API_SECRET", "").strip()
        totp_secret = os.getenv("GROWW_TOTP_SECRET", "").strip()

        try:
            from growwapi import GrowwAPI

            access = None
            errors = []
            if token:
                try:
                    self._client = GrowwAPI(token)
                    self._access_token = token
                    self._last_error = None
                    return True, "Connected to Groww Trading API successfully."
                except Exception as exc:
                    errors.append(redact_error(exc))
            if api_key and totp_secret:
                import pyotp
                totp = pyotp.TOTP(totp_secret).now()
                access = GrowwAPI.get_access_token(api_key=api_key, totp=totp)
            elif api_key and api_secret:
                access = GrowwAPI.get_access_token(api_key=api_key, secret=api_secret)
            elif not access:
                self._last_error = "No usable Groww credentials (static token failed and no TOTP/secret fallback)."
                return False, self._last_error

            self._client = GrowwAPI(access)
            self._access_token = access
            self._last_error = None
            return True, "Connected to Groww Trading API successfully."
        except Exception as exc:
            self._last_error = redact_error(exc)
            self._client = None
            self._access_token = None
            return False, f"Groww connection failed: {redact_error(exc)}"

    def start_live_feed(self, symbols: List[str]) -> Tuple[bool, str]:
        """Start official GrowwFeed WebSocket stream for NSE equity CASH symbols."""
        if not self._sdk_available or not self._access_token:
            self._feed_error = "Connect Groww API first before starting GrowwFeed."
            return False, self._feed_error
        self.stop_live_feed()
        unique_syms = sorted({validate_symbol(s) for s in symbols if s})
        if not unique_syms:
            return False, "No symbols to subscribe."
        try:
            from datetime import datetime, timezone
            from growwapi import GrowwAPI, GrowwFeed

            feed = GrowwFeed(self._access_token)

            def _on_data(_meta: Any = None) -> None:
                for sym in unique_syms:
                    try:
                        val = feed.get_stocks_ltp(sym, timeout=0.1)
                        price = None
                        if isinstance(val, (int, float)):
                            price = float(val)
                        elif isinstance(val, dict):
                            p = val.get("ltp") or val.get("last_price")
                            price = float(p) if p is not None else None
                        if price and price > 0:
                            with self._cache_lock:
                                self._ltp_cache[sym] = (round(price, 2), time.time(), "NSE")
                            self._feed_last_tick_at = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
                    except Exception:
                        continue

            for sym in unique_syms:
                feed.subscribe_live_data(
                    GrowwAPI.SEGMENT_CASH,
                    sym,
                    on_data_received=_on_data,
                )
            self._feed = feed
            self._feed_symbols = unique_syms
            self._feed_active = True
            self._feed_error = None
            return True, f"GrowwFeed WebSocket subscribed to {len(unique_syms)} symbols."
        except Exception as exc:
            self._feed_active = False
            self._feed_error = redact_error(exc)
            return False, f"GrowwFeed WebSocket failed: {redact_error(exc)}"

    def stop_live_feed(self) -> None:
        if self._feed is not None:
            try:
                if hasattr(self._feed, "unsubscribe_live_data"):
                    from growwapi import GrowwAPI
                    for sym in self._feed_symbols:
                        try:
                            self._feed.unsubscribe_live_data(GrowwAPI.SEGMENT_CASH, sym)
                        except Exception:
                            pass
            except Exception:
                pass
        self._feed = None
        self._feed_active = False
        self._feed_symbols = []

    def get_cached_ltp(self, symbol: str, exchange: Optional[str] = None,
                       max_age_sec: Optional[float] = None) -> Optional[float]:
        with self._cache_lock:
            entry = self._ltp_cache.get(symbol.upper())
        if not entry:
            return None
        price, ts, exch = entry if isinstance(entry, tuple) else (entry, 0.0, "NSE")
        if exchange and exch != exchange.upper():
            return None
        age_limit = LIVE_PRICE_MAX_AGE_SEC if max_age_sec is None else max_age_sec
        if time.time() - ts > age_limit:
            return None
        return price

    def cached_ltp_age(self, symbol: str) -> Optional[float]:
        with self._cache_lock:
            entry = self._ltp_cache.get(symbol.upper())
        if not entry or not isinstance(entry, tuple):
            return None
        return max(0.0, time.time() - entry[1])

    def verify_egress_ip(self) -> Tuple[bool, str]:
        """LIVE requires GROWW_EXPECTED_STATIC_IP and matching egress IP."""
        if not GROWW_EXPECTED_STATIC_IP:
            return False, "GROWW_EXPECTED_STATIC_IP not set — LIVE blocked."
        now = time.time()
        cached = getattr(self, "_egress_cache", None)
        if cached and now - cached[0] < 300:
            return cached[1], cached[2]
        try:
            import urllib.request
            with urllib.request.urlopen("https://api.ipify.org", timeout=5) as resp:
                actual = resp.read().decode().strip()
            ok = actual == GROWW_EXPECTED_STATIC_IP
            msg = "Egress IP matches registered static IP." if ok else \
                "Egress IP does not match GROWW_EXPECTED_STATIC_IP — LIVE blocked."
        except Exception as exc:
            ok, msg = False, f"Egress IP check failed ({redact_error(exc)}) — LIVE blocked."
        self._egress_cache = (now, ok, msg)
        return ok, msg

    def get_ltp(self, symbol: str, exchange: str = "NSE") -> Optional[float]:
        exchange = validate_exchange(exchange)
        validate_symbol(symbol)
        cached = self.get_cached_ltp(symbol, exchange=exchange)
        if cached is not None and self._feed_active:
            return cached
        if not self._client or not self._data_limiter.allow():
            return cached  # fresh-only (age-checked above); never stale
        try:
            resp = self._client.get_ltp(
                segment=self._client.SEGMENT_CASH,
                exchange_trading_symbols=(f"{exchange}_{symbol.upper()}",),
            )
            key = f"{exchange}_{symbol.upper()}"
            if isinstance(resp, dict) and key in resp:
                price = float(resp[key])
                if not (price > 0):
                    return None
                with self._cache_lock:
                    self._ltp_cache[symbol.upper()] = (round(price, 2), time.time(), exchange)
                return price
            return None
        except Exception as exc:
            self._last_error = redact_error(exc)
            return None

    def get_historical_candles(
        self,
        symbol: str,
        exchange: str = "NSE",
        interval_minutes: int = 5,
        days: int = 5,
    ) -> Tuple[List[Dict[str, float]], Optional[str]]:
        """Fetch real historical NSE/BSE equity candles from Groww API for backtesting."""
        exchange = validate_exchange(exchange)
        validate_symbol(symbol)
        if not self._client:
            return [], "Groww API is not connected. Configure .env and connect first."
        if not self._data_limiter.allow():
            return [], "Live Data rate limit reached (max 10 req/s, 300/min). Retry shortly."
        try:
            from datetime import datetime, timedelta
            end_dt = datetime.now()
            start_dt = end_dt - timedelta(days=max(1, min(90, int(days))))
            start_str = start_dt.strftime("%Y-%m-%d %H:%M:%S")
            end_str = end_dt.strftime("%Y-%m-%d %H:%M:%S")
            ex_const = self._client.EXCHANGE_NSE if exchange == "NSE" else self._client.EXCHANGE_BSE

            if hasattr(self._client, "get_historical_candle_data"):
                resp = self._client.get_historical_candle_data(
                    trading_symbol=symbol.upper(),
                    exchange=ex_const,
                    segment=self._client.SEGMENT_CASH,
                    start_time=start_str,
                    end_time=end_str,
                    interval_in_minutes=int(interval_minutes),
                )
            elif hasattr(self._client, "get_historical_candles"):
                resp = self._client.get_historical_candles(
                    exchange=ex_const,
                    segment=self._client.SEGMENT_CASH,
                    groww_symbol=f"{exchange}-{symbol.upper()}",
                    start_time=start_str,
                    end_time=end_str,
                    candle_interval=f"{int(interval_minutes)}minute",
                )
            else:
                return [], "Installed growwapi SDK does not expose historical candle method."

            raw_candles = resp.get("candles", []) if isinstance(resp, dict) else []
            out: List[Dict[str, Any]] = []
            for idx, row in enumerate(raw_candles):
                try:
                    if isinstance(row, (list, tuple)) and len(row) >= 5:
                        ts_raw = row[0]
                        o, h, l, c = (float(row[1]), float(row[2]), float(row[3]), float(row[4]))
                        vol = float(row[5]) if len(row) > 5 and row[5] is not None else 0.0
                    elif isinstance(row, dict):
                        ts_raw = row.get("timestamp") or row.get("time") or row.get("date")
                        o, h, l, c = (float(row["open"]), float(row["high"]),
                                      float(row["low"]), float(row["close"]))
                        vol = float(row.get("volume", 0) or 0)
                    else:
                        continue
                except Exception:
                    continue
                if not all(x > 0 for x in (o, h, l, c)) or h < max(o, c) or l > min(o, c) or vol < 0:
                    continue
                date_str = str(ts_raw)[:10] if isinstance(ts_raw, str) and len(str(ts_raw)) >= 10 else None
                out.append({"t": idx, "date": date_str, "timestamp": ts_raw,
                            "open": round(o, 2), "high": round(h, 2), "low": round(l, 2),
                            "close": round(c, 2), "volume": vol})
            if not out:
                return [], f"Groww returned 0 candles for {symbol.upper()}."
            return out, None
        except Exception as exc:
            self._last_error = redact_error(exc)
            return [], f"Historical candles fetch failed: {redact_error(exc)}"

    def get_holdings(self) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """(holdings, error). Error is distinct from genuinely empty holdings."""
        if not self._client:
            return [], "Groww client not connected."
        try:
            resp = self._client.get_holdings_for_user(timeout=5)
            if not isinstance(resp, dict) or "holdings" not in resp:
                return [], "Unexpected holdings response shape — not applying."
            items = resp.get("holdings") or []
            out = []
            for h in items:
                if not isinstance(h, dict):
                    continue
                sym = str(h.get("trading_symbol", "")).upper()
                try:
                    qty = int(h.get("quantity", 0))
                    avg = float(h.get("average_price", 0.0))
                except Exception:
                    continue
                exch = h.get("exchange")
                exch = str(exch).upper() if isinstance(exch, str) and str(exch).upper() in ("NSE", "BSE") else None
                sellable = h.get("sellable_quantity", h.get("available_quantity"))
                try:
                    sellable = int(sellable) if sellable is not None else None
                except Exception:
                    sellable = None
                if sym and qty > 0:
                    out.append({"symbol": sym, "quantity": qty, "avg_entry_price": avg,
                                "exchange": exch, "sellable_quantity": sellable})
            return out, None
        except Exception as exc:
            self._last_error = redact_error(exc)
            return [], redact_error(exc)

    def place_order(
        self,
        symbol: str,
        side: str,
        quantity: int,
        price: float,
        exchange: str = "NSE",
        limit_protection_pct: float = 0.35,
    ) -> Dict[str, Any]:
        side_u = side.upper()
        if side_u not in ("BUY", "SELL"):
            raise ValueError(f"invalid side {side!r} — refusing to guess")
        exchange = validate_exchange(exchange)
        validate_symbol(symbol)
        if int(quantity) <= 0 or not (price > 0):
            raise ValueError("invalid quantity/price")
        if not (0.0 <= float(limit_protection_pct) <= 1.0):
            raise ValueError("limit protection buffer out of range")
        if not self._client:
            raise RuntimeError("Groww live client is not connected.")
        ok_ip, ip_msg = self.verify_egress_ip()
        if not ok_ip:
            raise RuntimeError(ip_msg)
        if not self._order_limiter.allow():
            raise RuntimeError("Rate limit guard triggered (max 8 orders/sec, 250/min).")
        raw_limit = price * (1.0 + limit_protection_pct / 100.0) if side_u == "BUY" \
            else price * (1.0 - limit_protection_pct / 100.0)
        limit_price = tick_align(raw_limit, side_u)
        tx_type = (self._client.TRANSACTION_TYPE_BUY if side_u == "BUY"
                   else self._client.TRANSACTION_TYPE_SELL)
        resp = self._client.place_order(
            trading_symbol=symbol.upper(),
            quantity=int(quantity),
            validity=self._client.VALIDITY_DAY,
            exchange=self._client.EXCHANGE_NSE if exchange == "NSE" else self._client.EXCHANGE_BSE,
            segment=self._client.SEGMENT_CASH,
            product=self._client.PRODUCT_CNC,
            order_type=self._client.ORDER_TYPE_LIMIT,
            transaction_type=tx_type,
            price=limit_price,
        )
        return self._normalize_order_response(resp, int(quantity), limit_price)

    @staticmethod
    def _normalize_order_response(resp: Any, quantity: int, limit_price: float) -> Dict[str, Any]:
        """Defensive normalization. Only explicit filled/complete statuses are
        FILLED; unknown statuses stay UNKNOWN (caller must not mutate state)."""
        if not isinstance(resp, dict):
            return {"broker_order_id": None, "status": "UNKNOWN",
                    "normalized_status": "UNKNOWN", "filled_qty": 0,
                    "fill_price": None, "limit_price": limit_price, "order_type": "LIMIT"}
        raw_status = str(resp.get("order_status") or resp.get("status") or "").upper().strip()
        filled_qty = None
        for k in ("filled_quantity", "executed_quantity", "filled_qty", "quantity_filled"):
            if resp.get(k) is not None:
                try:
                    filled_qty = int(resp[k])
                except Exception:
                    filled_qty = None
                break
        fill_price = None
        for k in ("average_price", "avg_price", "fill_price", "executed_price", "average_traded_price"):
            if resp.get(k) is not None:
                try:
                    v = float(resp[k])
                    fill_price = v if v > 0 else None
                except Exception:
                    fill_price = None
                break
        if raw_status in ("FILLED", "COMPLETE", "COMPLETED", "EXECUTED", "TRADED"):
            normalized = "FILLED"
            if filled_qty is None:
                filled_qty = quantity  # explicit FILLED with no qty field: assume full, flagged
            if fill_price is None:
                fill_price = limit_price
            if filled_qty is not None and 0 <= filled_qty < quantity:
                normalized = "PARTIAL"
        elif raw_status in ("PARTIALLY_FILLED", "PARTIAL", "PARTIALLY_EXECUTED"):
            normalized = "PARTIAL"
            filled_qty = filled_qty or 0
        elif raw_status in ("REJECTED", "CANCELLED", "CANCELED", "EXPIRED", "FAILED"):
            normalized = "REJECTED" if raw_status == "REJECTED" else "CANCELLED"
            filled_qty = filled_qty or 0
        elif raw_status in ("SUBMITTED", "OPEN", "PENDING", "ACCEPTED", "PLACED", "NEW",
                            "TRIGGER_PENDING", "AMO_SUBMITTED"):
            normalized = "OPEN"
            filled_qty = filled_qty or 0
            if filled_qty and 0 < filled_qty < quantity:
                normalized = "PARTIAL"
        else:
            normalized = "UNKNOWN"
            filled_qty = filled_qty or 0
        return {
            "broker_order_id": resp.get("groww_order_id") or resp.get("order_id"),
            "status": raw_status or "UNKNOWN",
            "normalized_status": normalized,
            "filled_qty": max(0, min(int(filled_qty or 0), quantity)),
            "fill_price": fill_price,
            "limit_price": limit_price,
            "order_type": "LIMIT",
        }

    def poll_order_status(self, broker_order_id: str, quantity: int,
                          limit_price: float) -> Optional[Dict[str, Any]]:
        """Poll only if the SDK exposes a status method; never invent one."""
        if not self._client or not broker_order_id:
            return None
        for name in ("get_order_status", "get_order", "fetch_order_status"):
            fn = getattr(self._client, name, None)
            if callable(fn):
                try:
                    try:
                        resp = fn(groww_order_id=broker_order_id)
                    except TypeError:
                        resp = fn(broker_order_id)
                    if isinstance(resp, dict) and isinstance(resp.get("order"), dict):
                        resp = resp["order"]
                    return self._normalize_order_response(resp, quantity, limit_price)
                except Exception as exc:
                    self._last_error = redact_error(exc)
                    return None
        return None
