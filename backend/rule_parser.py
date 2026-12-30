from __future__ import annotations

import re
from typing import Any, Dict, List, Optional


KNOWN_TICKERS = {
    "RELIANCE", "TCS", "INFY", "HDFCBANK", "ICICIBANK", "TATAMOTORS", "SBIN",
    "ITC", "WIPRO", "BHARTIARTL", "LT", "BAJFINANCE", "HCLTECH", "MARUTI",
    "TRENT", "HAL", "BEL", "INDIGO", "SUNPHARMA", "ADANIENT", "ZOMATO",
    "TITAN", "ASIANPAINT", "AXISBANK", "KOTAKBANK", "NTPC", "POWERGRID",
}

COMMON_WORDS = {
    "THE", "AND", "FOR", "WHEN", "BUY", "SELL", "STOP", "LOSS", "EXIT", "DROP",
    "DIP", "RALLY", "ONLY", "HOLD", "KEEP", "FROM", "WITH", "OVER", "UNDER",
    "MORNING", "IST", "SET", "ADD", "REMOVE", "PAUSE", "RESUME", "DISABLE",
    "ENABLE", "SCANNER", "WATCHLIST", "CAPITAL", "MAX", "MIN", "RULE", "RULES",
    "ARM", "TRAIL", "REBUY", "PEAK", "TARGET", "PROFIT", "CROSS", "CROSSES",
    "ABOVE", "BELOW", "LOWER", "THAN", "MORE", "LESS", "PRICE", "STOCK",
    "ALL", "BOT", "AT", "ON", "IN", "TO", "OF", "IF", "IS", "BE", "OR", "AM",
    "PM", "RS", "INR", "PCT", "PERCENT", "WINDOW", "BETWEEN", "AFTER", "BEFORE",
    "EMERGENCY", "HARD", "SL", "TP", "CNC", "CASH", "DYNAMIC", "RISK", "SIZE",
    "SCORE", "INDICATOR", "CONFIRM", "REQUIRE", "CHECK", "MONEY", "CHARGES",
    "WATCH", "START", "HALT", "KILL", "RESET", "OPEN", "CLOSE", "HIGH", "LOW",
}


def _extract_symbol(text: str, tracked_symbols: List[str]) -> Optional[str]:
    upper = text.upper()
    candidates = set(KNOWN_TICKERS) | {s.upper() for s in tracked_symbols}
    tokens = re.findall(r"\b[A-Z]{2,15}\b", upper)
    for tok in tokens:
        if tok in candidates and tok not in COMMON_WORDS:
            return tok
    return None


def parse_natural_rule(text: str, tracked_symbols: List[str]) -> Dict[str, Any]:
    """
    Deterministic plain-English rule parser for the 'Tell the Bot a Rule' command bar.
    Returns structured changes, target scope (GLOBAL or symbol), and human-readable summary.
    """
    clean = text.strip()
    lower = clean.lower()
    symbol = _extract_symbol(clean, tracked_symbols)

    global_updates: Dict[str, Any] = {}
    symbol_updates: Dict[str, Any] = {}
    actions: List[Dict[str, Any]] = []
    notes: List[str] = []

    target_bucket = symbol_updates if symbol else global_updates
    scope_label = f"symbol {symbol}" if symbol else "all stocks (global defaults)"

    # 1. Watchlist / Scanner management
    if any(w in lower for w in ("add ", "watch ", "track ")) and symbol and "watchlist" in lower:
        actions.append({"type": "ADD_SYMBOL", "symbol": symbol, "source": "WATCHLIST"})
        notes.append(f"Add {symbol} to Watchlist")
    elif any(w in lower for w in ("remove ", "delete ", "unwatch ")) and symbol:
        actions.append({"type": "REMOVE_SYMBOL", "symbol": symbol})
        notes.append(f"Remove {symbol} from tracking")

    # 2. Global pause / resume / kill switch
    if "kill switch" in lower or "emergency stop all" in lower or "halt all" in lower:
        actions.append({"type": "KILL_SWITCH", "value": True})
        notes.append("Activate emergency kill switch (blocks all orders)")
    elif any(p in lower for p in ("pause bot", "stop bot", "halt bot")):
        actions.append({"type": "SET_PAUSED", "value": True})
        notes.append("Pause trading engine")
    elif any(p in lower for p in ("resume bot", "start bot", "unpause")):
        actions.append({"type": "SET_PAUSED", "value": False})
        notes.append("Resume trading engine")

    # 3. Profit arm target (+5% etc.)
    m = re.search(
        r"(?:arm|profit\s*target|target|cross(?:es)?|rise(?:s)?|uprun|tp)\s*(?:at|above|over|of|=|is)?\s*\+?(\d+(?:\.\d+)?)\s*%",
        lower,
    )
    if m:
        val = float(m.group(1))
        if 0.5 <= val <= 50:
            target_bucket["profit_arm_pct"] = val
            notes.append(f"Arm peak-trail at +{val:.2f}% ({scope_label})")

    # 4. Trailing dip exit (> 2% drop from peak) — supports both word orders:
    #    "sell on >2.5% dip from peak" AND "sell when it drops more than 2.5% from peak"
    m = re.search(
        r"(?:trail(?:ing)?(?:\s*exit|\s*stop|\s*drop)?|drop(?:s)?\s*(?:of|by)?|sell\s*(?:on|when|after|if)\s*(?:more\s*than|>|a)?\s*(?:dip|drop|fall)(?:\s*of|\s*more\s*than|\s*by)?)\s*(?:more\s*than|>|of|by)?\s*-?(\d+(?:\.\d+)?)\s*%",
        lower,
    ) or re.search(
        r"(?:more\s*than|>|sell\s*(?:on|when|after|if)\s*(?:a\s*)?(?:more\s*than|>)?)\s*-?(\d+(?:\.\d+)?)\s*%\s*(?:dip|drop|fall)(?:\s*from\s*peak)?",
        lower,
    )
    if m:
        val = float(m.group(1))
        if 0.2 <= val <= 25:
            target_bucket["trail_exit_drop_pct"] = val
            notes.append(f"Sell when drop from peak > {val:.2f}% ({scope_label})")

    # 5. Rebound re-buy rally (+1.5% from trough)
    m = re.search(
        r"(?:rebound|re[-\s]?buy|upward\s*rally|recovery|bounce)(?:[^\d]{0,35})\+?(\d+(?:\.\d+)?)\s*%",
        lower,
    )
    if m:
        val = float(m.group(1))
        if 0.2 <= val <= 20:
            target_bucket["rebound_buy_pct"] = val
            notes.append(f"Re-buy after +{val:.2f}% upward rally from trough ({scope_label})")

    # 6. Dip-buy was removed completely (2026-12-30): never parse it back in.
    if any(p in lower for p in ("dip buy", "buy the dip", "buy on dip", "dip add")):
        notes.append("Dip-buy rule is removed and cannot be re-enabled by rule text. No change made.")

    # 7. Emergency stop-loss (-10%)
    m = re.search(
        r"(?:emergency\s*s(?:top)?[-\s]*l(?:oss)?|hard\s*s(?:top)?[-\s]*l(?:oss)?|\bsl\b|stop[-\s]*loss)\s*(?:at|of|=|is)?\s*-?(\d+(?:\.\d+)?)\s*%",
        lower,
    )
    if m:
        val = float(m.group(1))
        if 1.0 <= val <= 40:
            target_bucket["emergency_sl_pct"] = val
            notes.append(f"Hard emergency SL at -{val:.2f}% ({scope_label})")

    # 8. Capital per order / max per stock
    m = re.search(
        r"(?:max\s*(?:capital|allocation|per\s*stock))\s*(?:of|is|=|to)?\s*(?:rs\.?|inr|₹)?\s*(\d+(?:,\d+)*(?:\.\d+)?)\s*(k)?",
        lower,
    )
    if m:
        amt = float(m.group(1).replace(",", "")) * (1000.0 if m.group(2) else 1.0)
        if 0 <= amt <= 60000:
            target_bucket["max_capital_per_stock"] = amt
            notes.append(f"Max capital per stock ₹{amt:,.0f} ({scope_label})")

    m = re.search(
        r"(?:order\s*(?:size|capital)|base\s*(?:capital|allocation)|capital|invest|allocate|with)\s*(?:of|is|=|to)?\s*(?:rs\.?|inr|₹)?\s*(\d+(?:,\d+)*(?:\.\d+)?)\s*(k)?",
        lower,
    )
    if m and "max_capital_per_stock" not in target_bucket:
        amt = float(m.group(1).replace(",", "")) * (1000.0 if m.group(2) else 1.0)
        if 0 <= amt <= 60000:
            target_bucket["base_order_capital"] = amt
            notes.append(f"Base order capital ₹{amt:,.0f} ({scope_label})")

    # 9. Lower-than-sell & net-profit guardrails
    if any(p in lower for p in ("below sell", "lower than sell", "lower price than", "cheaper than sell")) or (
        "only buy" in lower and "lower" in lower
    ):
        target_bucket["require_lower_than_sell"] = True
        notes.append("Enforce re-buy ONLY below previous sell price")
    if "after charges" in lower or "net profit" in lower or "cover brokerage" in lower:
        target_bucket["require_net_profit_rebuy"] = True
        notes.append("Require re-buy discount to cover CNC delivery charges")

    # 10. Auto window is hardcoded 09:15-10:00 IST for the fall rule only;
    # rule text can never widen auto-approval.
    if re.search(r"\d{1,2}:\d{2}\s*(?:am|pm)?\s*(?:to|and|-|–)\s*\d{1,2}:\d{2}", lower) \
            or "all day" in lower or "full market" in lower:
        notes.append("Auto-execution window is fixed 09:15-10:00 IST (fall sell-buyback only) "
                     "and cannot be widened. No change made.")

    # 11. Scanner & Indicator confirmation toggles
    if "disable scanner" in lower or "turn off scanner" in lower:
        global_updates["enable_dynamic_scanner"] = False
        notes.append("Disabled dynamic scanner")
    elif "enable scanner" in lower or "turn on scanner" in lower:
        global_updates["enable_dynamic_scanner"] = True
        notes.append("Enabled dynamic scanner")

    if "disable conviction" in lower or "fixed size" in lower:
        target_bucket["use_conviction_sizing"] = False
        notes.append("Use fixed order size (conviction multiplier off)")
    elif "conviction" in lower or "risk leverage" in lower or "risk-based" in lower:
        target_bucket["use_conviction_sizing"] = True
        notes.append("Enabled conviction-scaled risk sizing (0.5x–1.5x CNC cash)")

    if "confirm" in lower and "indicator" in lower:
        if "rebuy" in lower or "re-buy" in lower or "rebound" in lower:
            target_bucket["require_indicator_confirm_rebuy"] = True
            notes.append("Require indicator confirmation on +1.5% re-buys")

    if "disable indicator confirm" in lower or "no indicator confirm" in lower:
        target_bucket["require_indicator_confirm_rebuy"] = False
        notes.append("Disabled mandatory indicator confirmation gate")

    # 12. References are fixed: +5% vs prev close OR open; fall vs open.
    if any(p in lower for p in ("prev close", "previous close", "opening price", "morning open")):
        notes.append("References are fixed: +5% day change vs previous close or today's open; "
                     "fall sell vs today's open. No change made.")

    # 13. Bought date never gates the +5% day-change rule.
    if any(p in lower for p in ("single day", "same day", "same-day", "multi day", "multi-day", "any day")):
        notes.append("+5% is a day-change rule (vs prev close/open); bought date does not gate it. "
                     "No change made.")

    negated_auto = any(p in lower for p in (
        "do not auto", "don't auto", "dont auto", "never auto", "no auto",
        "not auto", "do not disable approval", "don't disable approval",
        "keep approval", "keep manual", "always ask", "always confirm"))
    if negated_auto or any(p in lower for p in ("ask approval", "manual approval", "my approval", "confirm before")):
        global_updates["require_manual_approval"] = True
        notes.append("Manual approval stays on (only fall sell-buyback 09:15-10:00 IST is automatic)")
    elif any(p in lower for p in ("auto execute", "disable approval", "no approval", "without approval")):
        notes.append("Approval cannot be widened beyond fall sell-buyback 09:15-10:00 IST. No change made.")

    if any(p in lower for p in ("disable floor", "no floor", "turn off floor")):
        target_bucket["sell_if_below_profit_arm"] = False
        notes.append("Disabled immediate sell if price drops below +5% arm floor")
    elif any(p in lower for p in ("below +5", "below 5%", "floor exit", "fall below", "falls below")):
        target_bucket["sell_if_below_profit_arm"] = True
        notes.append("Enabled immediate SELL if trailing price falls strictly below +5% arm floor")

    # 14. Fall sell-buyback: -X% vs open sell; +Y% trough rebound buy-back.
    m = re.search(r"(?:fall|open(?:ing)?\s*(?:price)?\s*(?:sell|drop|fall)|from\s*open|below\s*open)\s*(?:at|of|by)?\s*-?(\d+(?:\.\d+)?)\s*%", lower)
    if m:
        val = float(m.group(1))
        if 0.2 <= val <= 15:
            target_bucket["fall_sell_from_open_pct"] = val
            notes.append(f"Fall rule: sell owned stock at -{val:.1f}% vs opening price "
                         f"(auto 09:15-10:00, approval after) ({scope_label})")
    m = re.search(r"(?:fall\s*(?:re[\s-]?buy|buy[\s-]?back)|buy[\s-]?back[^\d]{0,25})\+?(\d+(?:\.\d+)?)\s*%", lower)
    if m:
        val = float(m.group(1))
        if 0.2 <= val <= 20:
            target_bucket["fall_rebuy_rebound_pct"] = val
            notes.append(f"Fall buy-back after +{val:.1f}% rise from trough ({scope_label})")
    if any(p in lower for p in ("disable fall", "turn off fall", "disable open sell")):
        target_bucket["enable_fall_sell_buyback"] = False
        notes.append("Disabled fall sell-buyback rule")
    elif any(p in lower for p in ("enable fall", "enable open sell")):
        target_bucket["enable_fall_sell_buyback"] = True
        notes.append("Enabled fall sell-buyback rule")

    weakening_keys = {"sell_if_below_profit_arm", "enable_fall_sell_buyback",
                      "enable_dynamic_scanner"}
    weakening = any(
        (k in weakening_keys and v is False)
        or (k == "enable_dynamic_scanner" and v is True)
        or k in ("base_order_capital", "max_capital_per_stock", "emergency_sl_pct",
                 "profit_arm_pct", "trail_exit_drop_pct")
        for k, v in {**global_updates, **symbol_updates}.items())
    weakening = weakening or any(
        a["type"] == "REMOVE_SYMBOL"
        or (a["type"] in ("SET_PAUSED", "KILL_SWITCH") and not a["value"])
        for a in actions)
    understood = bool(global_updates or symbol_updates or actions or notes)
    return {
        "weakening": weakening,
        "understood": understood,
        "raw_text": clean,
        "target_symbol": symbol,
        "global_updates": global_updates,
        "symbol_updates": symbol_updates,
        "actions": actions,
        "summary": "; ".join(notes) if notes else "Could not parse a rule change. Try e.g. 'Arm at +6%, sell on >2.5% drop from peak, rebuy after +1.5% rebound below sell price'.",
    }
