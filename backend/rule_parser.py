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

    # 6. Initial dip buy (-4%)
    m = re.search(
        r"(?:buy\s*(?:on|at|when).*?(?:dip|drop|fall)|initial\s*dip|dip\s*buy|dip\s*of)\s*(?:at|of|by)?\s*-?(\d+(?:\.\d+)?)\s*%",
        lower,
    )
    if m and "trail" not in m.group(0) and "peak" not in lower[max(0, m.start() - 12):m.end() + 12]:
        val = float(m.group(1))
        if 0.5 <= val <= 30:
            target_bucket["dip_buy_pct"] = val
            target_bucket["dip_arm_pct"] = val
            notes.append(f"Initial dip-buy threshold at -{val:.2f}% ({scope_label})")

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

    # 10. Morning window HH:MM - HH:MM
    m = re.search(r"(\d{1,2}:\d{2})\s*(?:am|pm)?\s*(?:to|and|-|–)\s*(\d{1,2}:\d{2})", lower)
    if m:
        s_raw, e_raw = m.group(1), m.group(2)
        sh, sm = map(int, s_raw.split(":"))
        eh, em = map(int, e_raw.split(":"))
        if 0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59:
            for _k in ("morning_start", "dip_window_start", "morning_selloff_window_start"):
                global_updates[_k] = f"{sh:02d}:{sm:02d}"
            for _k in ("morning_end", "dip_window_end", "morning_selloff_window_end"):
                global_updates[_k] = f"{eh:02d}:{em:02d}"
            notes.append(f"Morning trading window set to {sh:02d}:{sm:02d}–{eh:02d}:{em:02d} IST")

    if "all day" in lower or "full market" in lower:
        notes.append("Morning windows stay as configured; exits already run all session. "
                     "Widen the window explicitly if intended (needs confirm).")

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
        if "dip" in lower:
            target_bucket["require_indicator_confirm_dip"] = True
            notes.append("Require indicator confirmation on -4% dip entries")
        if "rebuy" in lower or "re-buy" in lower or "rebound" in lower:
            target_bucket["require_indicator_confirm_rebuy"] = True
            notes.append("Require indicator confirmation on +1.5% re-buys")

    if "disable indicator confirm" in lower or "no indicator confirm" in lower:
        target_bucket["require_indicator_confirm_dip"] = False
        target_bucket["require_indicator_confirm_rebuy"] = False
        notes.append("Disabled mandatory indicator confirmation gate")

    # 12. Dip reference mode (default = bought price!)
    if any(p in lower for p in ("from buy", "bought price", "buy price", "entry price", "avg entry", "my price")):
        target_bucket["dip_reference"] = "buy_price"
        notes.append("Measure +5% / -4% strictly from your bought price (avg entry)")
    elif "morning open" in lower or "opening price" in lower:
        target_bucket["dip_reference"] = "morning_open"
        notes.append("Measure unowned dip against morning open price")
    elif "prev close" in lower or "previous close" in lower:
        target_bucket["dip_reference"] = "prev_close"
        notes.append("Measure unowned dip against previous close")
    elif "swing high" in lower:
        target_bucket["dip_reference"] = "swing_high"
        notes.append("Measure unowned dip against recent swing high")

    if "disable dip add" in lower or "no dip add" in lower:
        target_bucket["allow_dip_add_on_holding"] = False
        notes.append("Disabled -4% dip buy on already held stocks")
    elif "enable dip add" in lower or "buy dip on holding" in lower:
        target_bucket["allow_dip_add_on_holding"] = True
        notes.append("Enabled one-time -4% dip buy below bought price")

    # 13. Same-day move rule & manual approval gate
    if any(p in lower for p in ("single day", "same day", "same-day", "1 day")):
        target_bucket["require_same_day_move"] = True
        notes.append("Require +5% / -4% move to occur within a SINGLE day (bought today)")
    elif any(p in lower for p in ("multi day", "multi-day", "allow multiday", "any day")):
        target_bucket["require_same_day_move"] = False
        notes.append("Allow multi-day +5% / -4% moves")

    negated_auto = any(p in lower for p in (
        "do not auto", "don't auto", "dont auto", "never auto", "no auto",
        "not auto", "do not disable approval", "don't disable approval",
        "keep approval", "keep manual", "always ask", "always confirm"))
    if negated_auto or any(p in lower for p in ("ask approval", "manual approval", "my approval", "confirm before")):
        global_updates["require_manual_approval"] = True
        notes.append("Require manual approval before every buy and sell (hard invariant)")
    elif any(p in lower for p in ("auto execute", "disable approval", "no approval", "without approval")):
        notes.append("Manual approval cannot be disabled — it is a hard invariant. No change made.")

    if any(p in lower for p in ("disable floor", "no floor", "turn off floor")):
        target_bucket["sell_if_below_profit_arm"] = False
        notes.append("Disabled immediate sell if price drops below +5% arm floor")
    elif any(p in lower for p in ("below +5", "below 5%", "floor exit", "fall below", "falls below")):
        target_bucket["sell_if_below_profit_arm"] = True
        notes.append("Enabled immediate SELL if trailing price falls strictly below +5% arm floor")

    # 14. Rule A: dip arm % + uprally % + 09:00-10:00 window
    m = re.search(r"dip\s*(?:arm|cross(?:es|ed)?)?\s*-?(\d+(?:\.\d+)?)\s*%", lower)
    if m and "open" not in lower[max(0, m.start() - 10):m.end() + 10]:
        val = float(m.group(1))
        if 0.5 <= val <= 30:
            target_bucket["dip_arm_pct"] = val
            target_bucket["dip_buy_pct"] = val
            notes.append(f"Rule A: arm dip tracker at -{val:.1f}%")
    m = re.search(r"(?:uprally|up\s*rally|dip\s*rebound)\s*(?:cross(?:es)?|>|of)?\s*\+?(\d+(?:\.\d+)?)\s*%", lower)
    if m:
        val = float(m.group(1))
        if 0.2 <= val <= 20:
            target_bucket["dip_rebound_buy_pct"] = val
            notes.append(f"Rule A: buy dip only after > +{val:.1f}% uprally")

    # 15. Rule B: morning opening sell-off & Rs INR discount re-buy
    m = re.search(r"(?:open(?:ing)?\s*(?:price)?\s*(?:dip|sell|drop)|from\s*open)\s*(?:at|of|by)?\s*-?(\d+(?:\.\d+)?)\s*%", lower)
    if m:
        val = float(m.group(1))
        if 0.2 <= val <= 15:
            target_bucket["morning_open_dip_sell_pct"] = val
            target_bucket["enable_morning_open_dip_sell"] = True
            notes.append(f"Rule B: sell owned stock at -{val:.1f}% below opening price before 10:00 AM")
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:inr|rs\.?|rupees?)\s*(?:less|below|discount)", lower)
    if m:
        val = float(m.group(1))
        if 0.5 <= val <= 500:
            target_bucket["morning_rebuy_inr_discount"] = val
            notes.append(f"Rule B: OR re-buy when price <= sold price - ₹{val:.2f}")

    if "disable open sell" in lower or "turn off open sell" in lower:
        target_bucket["enable_morning_open_dip_sell"] = False
        notes.append("Disabled Rule B morning open -2% sell-off exit")
    elif "enable open sell" in lower:
        target_bucket["enable_morning_open_dip_sell"] = True
        notes.append("Enabled Rule B morning open -2% sell-off exit")

    if "disable charge safe" in lower or "turn off charge safe" in lower:
        target_bucket["morning_rebuy_charge_safe"] = False
        notes.append("Disabled charge-safe discount guard on Rule B re-buy")
    elif "charge safe" in lower or "cover charges" in lower:
        target_bucket["morning_rebuy_charge_safe"] = True
        notes.append("Enabled charge-safe discount guard on Rule B re-buy")

    weakening_keys = {"require_same_day_move", "sell_if_below_profit_arm",
                      "enable_morning_open_dip_sell", "morning_rebuy_charge_safe",
                      "allow_dip_add_on_holding", "enable_dynamic_scanner"}
    weakening = any(
        (k in weakening_keys and v is False and k != "allow_dip_add_on_holding")
        or (k == "allow_dip_add_on_holding" and v is True)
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
        "summary": "; ".join(notes) if notes else "Could not parse a rule change. Try e.g. 'Arm at +6%, sell on >2.5% dip, rebuy after +1.5% rebound below sell price'.",
    }
