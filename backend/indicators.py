from __future__ import annotations

import math
from typing import Any, Dict, List


def _ema(values: List[float], period: int) -> List[float]:
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def compute_rsi(closes: List[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        delta = closes[i] - closes[i - 1]
        if delta >= 0:
            gains += delta
        else:
            losses -= delta
    avg_gain = gains / period
    avg_loss = losses / period
    for i in range(period + 1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gain = delta if delta > 0 else 0.0
        loss = -delta if delta < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def compute_macd(closes: List[float]) -> Dict[str, float]:
    if len(closes) < 10:
        return {"macd": 0.0, "signal": 0.0, "histogram": 0.0}
    ema12 = _ema(closes, 12)
    ema26 = _ema(closes, 26)
    macd_line = [a - b for a, b in zip(ema12, ema26)]
    sig_line = _ema(macd_line, 9)
    return {
        "macd": round(macd_line[-1], 3),
        "signal": round(sig_line[-1], 3),
        "histogram": round(macd_line[-1] - sig_line[-1], 3),
    }


def compute_bollinger(closes: List[float], period: int = 20, num_std: float = 2.0) -> Dict[str, float]:
    window = closes[-period:] if len(closes) >= period else closes
    mean = sum(window) / max(len(window), 1)
    variance = sum((x - mean) ** 2 for x in window) / max(len(window), 1)
    std = math.sqrt(variance)
    upper = mean + num_std * std
    lower = mean - num_std * std
    ltp = closes[-1]
    pct_b = (ltp - lower) / (upper - lower) if upper > lower else 0.5
    return {
        "upper": round(upper, 2),
        "middle": round(mean, 2),
        "lower": round(lower, 2),
        "pct_b": round(pct_b, 3),
    }


def compute_supertrend_direction(candles: List[Dict[str, float]], period: int = 10, mult: float = 3.0) -> str:
    """Real Supertrend: Wilder ATR, basic bands, final-band ratchet, flip on
    close crossing the final band."""
    if len(candles) < period + 2:
        return "NEUTRAL"
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs[:period]) / period
    final_upper = final_lower = None
    direction = "BULLISH"
    for i in range(period, len(candles)):
        atr = (atr * (period - 1) + trs[i - 1]) / period
        hl2 = (candles[i]["high"] + candles[i]["low"]) / 2.0
        basic_upper, basic_lower = hl2 + mult * atr, hl2 - mult * atr
        prev_close = candles[i - 1]["close"]
        if final_upper is None or basic_upper < final_upper or prev_close > final_upper:
            final_upper = basic_upper
        if final_lower is None or basic_lower > final_lower or prev_close < final_lower:
            final_lower = basic_lower
        close = candles[i]["close"]
        if close > final_upper:
            direction = "BULLISH"
        elif close < final_lower:
            direction = "BEARISH"
    return direction


def _session_candles(candles):
    """Candles from the last candle's session, if session stamps exist."""
    def sess(c):
        for k in ("date", "session_date", "timestamp", "time", "t"):
            v = c.get(k)
            if isinstance(v, str) and len(v) >= 10:
                return v[:10]
        return None
    last = sess(candles[-1]) if candles else None
    if last is None:
        return None
    out = [c for c in candles if sess(c) == last]
    return out or None


def compute_vwap(candles: List[Dict[str, float]]):
    session = _session_candles(candles)
    if not session:
        return None
    cum_pv = 0.0
    cum_v = 0.0
    for c in session:
        typical = (c["high"] + c["low"] + c["close"]) / 3.0
        vol = max(c.get("volume", 1.0), 1.0)
        cum_pv += typical * vol
        cum_v += vol
    return round(cum_pv / max(cum_v, 1.0), 2)


def analyze_indicators(candles: List[Dict[str, float]]) -> Dict[str, Any]:
    """
    Combine Trend/Momentum (EMA, Supertrend, MACD), Mean Reversion (RSI, Bollinger),
    Breakout (ORH/ORL & 20-bar range), and Price Action/Volume (VWAP, volume spike)
    into a unified Conviction Score (0-100) for smart risk-based CNC sizing.
    """
    cleaned = []
    for c in candles or []:
        try:
            o, h, l, cl = float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"])
            v = float(c.get("volume", 0.0) or 0.0)
        except Exception:
            continue
        if not all(math.isfinite(x) and x > 0 for x in (o, h, l, cl)) or v < 0:
            continue
        if h < max(o, cl) or l > min(o, cl) or h < l:
            continue
        cleaned.append({**c, "open": o, "high": h, "low": l, "close": cl, "volume": v})
    candles = cleaned
    if len(candles) < 50:
        return {
            "ema9": 0.0, "ema21": 0.0, "ema50": 0.0, "rsi": None,
            "macd": {"macd": 0.0, "signal": 0.0, "histogram": 0.0},
            "bollinger": {"upper": 0.0, "middle": 0.0, "lower": 0.0, "pct_b": 0.5},
            "supertrend": "NEUTRAL", "vwap": None, "volume_ratio": None,
            "breakout": "RANGE", "orh": None, "orl": None,
            "conviction_score": None, "sizing_multiplier": 0.0,
            "data_sufficient": False, "signal_summary": ["Insufficient candle data"],
        }

    closes = [float(c["close"]) for c in candles]
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]
    vols = [float(c.get("volume", 1000.0)) for c in candles]
    ltp = closes[-1]

    ema9 = round(_ema(closes, 9)[-1], 2)
    ema21 = round(_ema(closes, 21)[-1], 2)
    ema50 = round(_ema(closes, 50)[-1], 2)
    rsi = compute_rsi(closes, 14)
    macd = compute_macd(closes)
    bb = compute_bollinger(closes, 20, 2.0)
    supertrend = compute_supertrend_direction(candles)
    vwap = compute_vwap(candles)

    avg_vol = sum(vols[-20:]) / max(len(vols[-20:]), 1)
    volume_ratio = round(vols[-1] / max(avg_vol, 1.0), 2)

    session = _session_candles(candles)
    if session:
        or_window = session[: min(6, len(session))]
        orh = round(max(float(c["high"]) for c in or_window), 2)
        orl = round(min(float(c["low"]) for c in or_window), 2)
    else:
        orh = orl = None
    lookback_h = max(highs[-20:-1]) if len(highs) > 2 else highs[-1]
    lookback_l = min(lows[-20:-1]) if len(lows) > 2 else lows[-1]

    if ltp > lookback_h:
        breakout = "BREAKOUT_UP"
    elif ltp < lookback_l:
        breakout = "BREAKDOWN"
    elif orh is not None and ltp > orh:
        breakout = "ABOVE_ORH"
    elif orl is not None and ltp < orl:
        breakout = "BELOW_ORL"
    else:
        breakout = "RANGE"

    # Weighted conviction score tuned for buying quality dips / rebounds & holding trends
    score = 50
    signals: List[str] = []

    # Trend / Momentum
    if ema9 > ema21:
        score += 10
        signals.append("EMA9>EMA21")
    else:
        score -= 10

    if ltp > ema50:
        score += 6
        signals.append("Above EMA50")
    else:
        score -= 6

    if supertrend == "BULLISH":
        score += 8
        signals.append("Supertrend Bull")
    else:
        score -= 8

    if macd["histogram"] > 0:
        score += 8
        signals.append("MACD+ Turning Up")
    else:
        score -= 8

    # Mean Reversion (high value on dip-buying!)
    if rsi <= 32:
        score += 16
        signals.append(f"RSI Oversold ({rsi})")
    elif rsi <= 42:
        score += 8
        signals.append(f"RSI Dip Zone ({rsi})")
    elif rsi >= 72:
        score -= 8
        signals.append(f"RSI Extended ({rsi})")

    if bb["pct_b"] <= 0.15:
        score += 10
        signals.append("Lower BB Support")
    elif bb["pct_b"] >= 0.90:
        score -= 6

    # Breakout & Price Action / Volume
    if breakout in ("BREAKOUT_UP", "ABOVE_ORH"):
        score += 6
        signals.append("Breakout Up")
    elif breakout == "BREAKDOWN":
        score -= 6

    if vwap is not None and ltp >= vwap:
        score += 5
        signals.append("Above VWAP")

    if volume_ratio >= 1.5:
        score += 7
        signals.append(f"Vol Spike {volume_ratio}x")
    elif volume_ratio < 0.7:
        score -= 5

    conviction = max(0, min(100, int(round(score))))
    # Risk-based sizing multiplier: 0.5x (weak setup) to 1.5x (high-conviction alignment)
    sizing_multiplier = round(0.5 + (conviction / 100.0) * 1.0, 2)

    return {
        "ema9": ema9,
        "ema21": ema21,
        "ema50": ema50,
        "rsi": rsi,
        "macd": macd,
        "bollinger": bb,
        "supertrend": supertrend,
        "vwap": vwap,
        "volume_ratio": volume_ratio,
        "breakout": breakout,
        "orh": orh,
        "orl": orl,
        "conviction_score": conviction,
        "sizing_multiplier": sizing_multiplier,
        "data_sufficient": True,
        "signal_summary": signals[:5],
    }
