from __future__ import annotations

import math
from datetime import datetime
from typing import Any, Dict, List, Optional

from backend.config import now_ist

SCANNER_UNIVERSE: List[Dict[str, Any]] = [
    {"symbol": s, "sector": sec} for s, sec in [
        ("TRENT", "Retail"), ("HAL", "Defence"), ("BEL", "Defence"),
        ("ZOMATO", "Consumer Tech"), ("INDIGO", "Aviation"),
        ("ADANIENT", "Conglomerate"), ("SUNPHARMA", "Pharma"),
        ("BAJFINANCE", "NBFC"), ("LT", "Infra"), ("MARUTI", "Auto"),
        ("HCLTECH", "IT Services"), ("BHARTIARTL", "Telecom"),
    ]
]


def scan_candidates(existing_symbols: List[str], max_results: int = 4,
                    quotes: Optional[Dict[str, Dict[str, Any]]] = None,
                    now: Optional[datetime] = None,
                    max_quote_age_sec: float = 60.0) -> List[Dict[str, Any]]:
    """Rank scanner candidates from real, timestamped quotes only.

    No quotes (or stale/invalid quotes) => no candidates. Prices are never
    fabricated. quotes[symbol] needs ltp, prev_close, morning_open,
    morning_open_date, quote_ts (epoch seconds or ISO), optional
    volume/avg_volume."""
    if not quotes:
        return []
    now = now or now_ist()
    today = now.strftime("%Y-%m-%d")
    existing = {s.upper() for s in existing_symbols}
    out = []
    for item in SCANNER_UNIVERSE:
        sym = item["symbol"]
        if sym in existing:
            continue
        q = quotes.get(sym) or quotes.get(sym.lower())
        if not isinstance(q, dict):
            continue
        try:
            ltp = float(q["ltp"]); prev_close = float(q["prev_close"])
            morning_open = float(q["morning_open"])
        except Exception:
            continue
        if not all(math.isfinite(x) and x > 0 for x in (ltp, prev_close, morning_open)):
            continue
        if q.get("morning_open_date") != today:
            continue
        ts = q.get("quote_ts")
        try:
            if isinstance(ts, (int, float)):
                age = now.timestamp() - float(ts)
            else:
                age = (now - datetime.fromisoformat(str(ts))).total_seconds()
        except Exception:
            continue
        if age < -5 or age > max_quote_age_sec:
            continue
        change_pct = round((ltp - prev_close) / prev_close * 100.0, 2)
        vol_ratio = None
        try:
            if q.get("volume") is not None and float(q.get("avg_volume") or 0) > 0:
                vol_ratio = round(float(q["volume"]) / float(q["avg_volume"]), 2)
        except Exception:
            vol_ratio = None
        out.append({
            "symbol": sym, "sector": item["sector"], "prev_close": prev_close,
            "morning_open": morning_open, "morning_open_date": today,
            "swing_high": max(morning_open, ltp), "ltp": ltp,
            "change_pct": change_pct, "volume_ratio": vol_ratio,
            "tag": "GAP DOWN (watch only)" if change_pct <= -4.0 else ("DOWN (watch only)" if change_pct < 0 else "MOMENTUM (watch only)"),
            "quote_ts": ts, "source": q.get("source", "LIVE_QUOTE"),
        })
    out.sort(key=lambda x: (0 if x["change_pct"] <= -4.0 else 1,
                            -(x["volume_ratio"] or 0.0)))
    return out[:max(0, min(4, int(max_results)))]
