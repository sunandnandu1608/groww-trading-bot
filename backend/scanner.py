from __future__ import annotations

import random
from typing import Any, Dict, List


# High-liquidity NSE equity universe eligible for dynamic morning scanning
SCANNER_UNIVERSE: List[Dict[str, Any]] = [
    {"symbol": "TRENT", "sector": "Retail", "base_price": 6850.0},
    {"symbol": "HAL", "sector": "Defence", "base_price": 4240.0},
    {"symbol": "BEL", "sector": "Defence", "base_price": 302.0},
    {"symbol": "ZOMATO", "sector": "Consumer Tech", "base_price": 268.0},
    {"symbol": "INDIGO", "sector": "Aviation", "base_price": 4420.0},
    {"symbol": "ADANIENT", "sector": "Conglomerate", "base_price": 2580.0},
    {"symbol": "SUNPHARMA", "sector": "Pharma", "base_price": 1825.0},
    {"symbol": "BAJFINANCE", "sector": "NBFC", "base_price": 6980.0},
    {"symbol": "LT", "sector": "Infra", "base_price": 3620.0},
    {"symbol": "MARUTI", "sector": "Auto", "base_price": 11420.0},
    {"symbol": "HCLTECH", "sector": "IT Services", "base_price": 1890.0},
    {"symbol": "BHARTIARTL", "sector": "Telecom", "base_price": 1610.0},
]


def scan_candidates(existing_symbols: List[str], max_results: int = 4) -> List[Dict[str, Any]]:
    """
    Simulate / compute dynamic morning scanner picks highlighting sharp opening dips,
    unusual volume spikes, and high-liquidity rebound setups.
    """
    rng = random.Random()
    existing = {s.upper() for s in existing_symbols}
    candidates = []
    for item in SCANNER_UNIVERSE:
        if item["symbol"] in existing:
            continue
        prev_close = item["base_price"]
        # Favor morning gap-down / dip opportunities near -3% to -6.5% plus occasional momentum runners
        dip_pct = rng.choice([
            rng.uniform(-6.2, -3.4),
            rng.uniform(-4.8, -1.8),
            rng.uniform(2.5, 6.0),
        ])
        open_p = round(prev_close * (1.0 + (dip_pct * 0.65) / 100.0), 2)
        ltp = round(prev_close * (1.0 + dip_pct / 100.0), 2)
        vol_x = round(rng.uniform(1.4, 3.8), 2)
        tag = "MORNING DIP" if dip_pct <= -4.0 else ("WATCH DIP" if dip_pct < 0 else "MOMENTUM BREAKOUT")
        candidates.append({
            "symbol": item["symbol"],
            "sector": item["sector"],
            "prev_close": prev_close,
            "morning_open": open_p,
            "swing_high": round(prev_close * 1.035, 2),
            "ltp": ltp,
            "change_pct": round(dip_pct, 2),
            "volume_ratio": vol_x,
            "tag": tag,
        })
    candidates.sort(key=lambda x: (0 if x["change_pct"] <= -4.0 else 1, -x["volume_ratio"]))
    return candidates[:max_results]
