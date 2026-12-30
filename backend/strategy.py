from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any, Dict, Optional, Tuple

from backend.config import estimate_cnc_charges, is_auto_fall_window, is_trading_day, now_ist
from backend.validation import SYMBOL_FORBIDDEN, sanitize_stored_rules

# DIP_TRAILING is a legacy state (dip-buy rule removed 2026-12-30); records
# found in it are converted to watchlist/IDLE_CASH, never traded.
KNOWN_STATES = {"HOLDING", "UPRUN_TRAILING", "DOWNRUN_WAITING", "DIP_TRAILING",
                "IDLE_CASH", "STOPPED_COOLDOWN"}

# Sources that can never trade: updates/alerts only.
WATCH_ONLY_SOURCES = {"WATCHLIST", "SCANNER", "DEMO_SCANNER"}


@dataclass
class TradeAction:
    action: str
    side: Optional[str] = None
    quantity: int = 0
    price: float = 0.0
    reason: str = ""
    state_before: str = ""
    state_after: str = ""
    is_rebuy: bool = False
    is_fall_sell: bool = False
    is_fall_rebuy: bool = False
    is_emergency_sl: bool = False
    # True ONLY for fall sell-buyback inside 09:15-10:00 IST. The engine
    # re-verifies the window and rule before executing without approval.
    auto_execute: bool = False
    estimated_charges: float = 0.0
    updates: Dict[str, Any] = field(default_factory=dict)
    blocked_code: Optional[str] = None
    reference_price: Optional[float] = None
    alloc_cap: Optional[float] = None
    signal_date: Optional[str] = None

    # Back-compat aliases (older names for the fall rule).
    @property
    def is_morning_open_sell(self) -> bool:
        return self.is_fall_sell

    @property
    def is_morning_rebuy(self) -> bool:
        return self.is_fall_rebuy

    @property
    def is_dip_add(self) -> bool:
        return False


def effective_rules(global_rules: Dict[str, Any], symbol_record: Dict[str, Any]) -> Dict[str, Any]:
    """Global rules are sanitized; per-symbol overrides are allowlisted and
    tighten-only (never raise caps, disable protections, or touch approval).
    The auto-execution window is hardcoded in config and is not a rule key,
    so no override can widen it."""
    merged = sanitize_stored_rules(global_rules)
    overrides = symbol_record.get("rule_overrides") or {}
    if isinstance(overrides, dict):
        for key, value in overrides.items():
            if key in SYMBOL_FORBIDDEN or key not in merged:
                continue
            candidate = sanitize_stored_rules({**merged, key: value})
            new = candidate[key]
            old = merged[key]
            # Tighten-only checks for the dangerous directions.
            if key in ("emergency_sl_pct", "profit_arm_pct", "trail_exit_drop_pct",
                       "fall_sell_from_open_pct") and float(new) > float(old):
                continue
            if key in ("sell_if_below_profit_arm", "enable_fall_sell_buyback",
                       "require_lower_than_sell") and old is True and new is False:
                continue
            merged[key] = new
    merged["require_manual_approval"] = True
    merged["include_delivery_charges"] = True
    return merged


def _finite_pos(x: Any) -> Optional[float]:
    try:
        v = float(x)
    except Exception:
        return None
    return v if math.isfinite(v) and v > 0 else None


def _valid_date(s: Any) -> Optional[date]:
    try:
        return date.fromisoformat(str(s))
    except Exception:
        return None


def _max_shares_for_proceeds(proceeds_capital: float, price: float, include_charges: bool = True) -> int:
    if not math.isfinite(proceeds_capital) or proceeds_capital <= 0 or price <= 0:
        return 0
    qty = int(math.floor(proceeds_capital / price))
    while qty > 0:
        charges = estimate_cnc_charges("BUY", price, qty, True)
        if qty * price + charges <= proceeds_capital + 1e-6:
            return qty
        qty -= 1
    return 0


def _day_references(rec: Dict[str, Any], today_str: str) -> Tuple[Optional[float], Optional[float]]:
    """(prev_close, morning_open), each only if dated correctly.
    Missing/stale data fails closed: that reference simply does not count."""
    prev_close = None
    pc_date = rec.get("prev_close_date")
    if pc_date is not None and str(pc_date) < today_str:
        prev_close = _finite_pos(rec.get("prev_close"))
    morning_open = None
    if rec.get("morning_open_date") == today_str:
        morning_open = _finite_pos(rec.get("morning_open"))
    return prev_close, morning_open


def evaluate_symbol(
    symbol_record: Dict[str, Any],
    ltp: float,
    global_rules: Dict[str, Any],
    indicators: Dict[str, Any],
    available_cash: float,
    open_positions_count: int,
    bypass_time_window: bool = False,
    today_date: Optional[str] = None,
    current_hhmm: Optional[str] = None,
    eval_dt: Optional[datetime] = None,
    is_trading_day_flag: Optional[bool] = None,
    daily_orders_remaining: Optional[int] = None,
    daily_loss_kill_active: bool = False,
) -> TradeAction:
    """One tick of Sunand's rules (2026-12-30).

    Trading rules apply ONLY to owned stocks (holdings, incl. buy-back state
    after a rule sale). Watchlist/scanner/unowned symbols return alert-only
    HOLDs. Priority for owned stocks: emergency SL (-10% vs avg entry,
    approval) > fall sell (-2% vs open; auto 09:15-10:00, approval after)
    > +5% peak-trail (approval). Buy-backs come from sale proceeds only.
    Signal `updates` are intended state; the engine recomputes post-trade
    state from confirmed fills."""
    rec = dict(symbol_record)
    state = rec.get("state", "IDLE_CASH")
    cfg = effective_rules(global_rules, rec)

    # --- evaluation clock ---
    simulated_clock = current_hhmm is not None or today_date is not None
    if eval_dt is None:
        eval_dt = now_ist()
        if today_date:
            d = _valid_date(today_date)
            if d:
                eval_dt = eval_dt.replace(year=d.year, month=d.month, day=d.day)
        if current_hhmm:
            parts = current_hhmm.split(":")
            eval_dt = eval_dt.replace(hour=int(parts[0]), minute=int(parts[1]),
                                      second=int(parts[2]) if len(parts) > 2 else 0, microsecond=0)
    today_str = today_date or eval_dt.strftime("%Y-%m-%d")
    trading = is_trading_day_flag
    if trading is None:
        trading = True if simulated_clock else is_trading_day(eval_dt)
    in_session = bypass_time_window or (trading and time(9, 15) <= eval_dt.time() <= time(15, 30))
    # Auto window is judged on the real clock time, never on the paper bypass.
    auto_window = trading and time(9, 15) <= eval_dt.time() < time(10, 0)
    if not simulated_clock and eval_dt is not None:
        auto_window = is_auto_fall_window(eval_dt)

    def hold(reason: str, updates: Optional[Dict[str, Any]] = None, code: Optional[str] = None,
             after: Optional[str] = None) -> TradeAction:
        u = dict(updates or {})
        u.setdefault("prev_tick_ltp", ltp if _finite_pos(ltp) else rec.get("prev_tick_ltp"))
        u.setdefault("prev_tick_date", today_str)
        meaningful = {k for k in u if k not in ("prev_tick_ltp", "prev_tick_date")}
        return TradeAction(action="STATE_UPDATE" if meaningful else "HOLD", state_before=state,
                           state_after=after or u.get("state", state), price=ltp if _finite_pos(ltp) else 0.0,
                           reason=reason, updates=u, blocked_code=code, signal_date=today_str)

    if not rec.get("enabled", True):
        return TradeAction(action="HOLD", state_before=state, state_after=state, reason="Symbol paused")
    if state not in KNOWN_STATES:
        return hold(f"Unknown state {state!r} — holding, needs review.", code="UNKNOWN_STATE")
    ltp_f = _finite_pos(ltp)
    if ltp_f is None:
        return TradeAction(action="HOLD", state_before=state, state_after=state,
                           reason="Invalid/stale LTP — no action.", blocked_code="DATA_INVALID")
    ltp = ltp_f
    exec_price = round(ltp, 2)

    qty = int(rec.get("quantity") or 0)
    avg_entry = _finite_pos(rec.get("avg_entry_price"))
    if qty < 0:
        return hold("Negative quantity in record — holding, needs review.", code="DATA_INVALID")
    if qty > 0 and avg_entry is None and state in ("HOLDING", "UPRUN_TRAILING"):
        return hold("Holding with missing avg entry price — quantity preserved, needs review.",
                    code="DATA_INVALID")

    source = str(rec.get("source") or "PORTFOLIO").upper()
    watch_only = source in WATCH_ONLY_SOURCES
    rebuy_mode_raw = rec.get("rebuy_mode")
    rebuy_mode = "FALL_SELLOFF" if rebuy_mode_raw == "MORNING_SELLOFF" else rebuy_mode_raw
    in_buyback = state == "DOWNRUN_WAITING" and rebuy_mode in ("FALL_SELLOFF", "PEAK_TRAIL")
    owned = (not watch_only) and qty > 0 and avg_entry is not None \
        and state in ("HOLDING", "UPRUN_TRAILING")

    prev_close, morning_open = _day_references(rec, today_str)

    def watchlist_alert() -> str:
        bits = []
        if prev_close:
            bits.append(f"{(ltp - prev_close) / prev_close * 100.0:+.2f}% vs prev close Rs {prev_close:.2f}")
        if morning_open:
            bits.append(f"{(ltp - morning_open) / morning_open * 100.0:+.2f}% vs open Rs {morning_open:.2f}")
        detail = ", ".join(bits) if bits else "no dated prev-close/open reference"
        return f"Watchlist update only (no trading): Rs {exec_price:.2f}, {detail}."

    # --- legacy dip state / unowned: alerts only, never trade ---
    if state == "DIP_TRAILING":
        return hold(watchlist_alert() + " Legacy dip state cleared.",
                    {"state": "IDLE_CASH", "dip_trough_price": None, "dip_arm_date": None})
    if watch_only or (not owned and not in_buyback and state != "STOPPED_COOLDOWN"):
        if state in ("HOLDING", "UPRUN_TRAILING") and qty == 0:
            return hold(watchlist_alert(),
                        {"state": "IDLE_CASH", "avg_entry_price": None, "quantity": 0,
                         "peak_price": None, "arm_date": None,
                         "arm_reference_price": None, "arm_floor_price": None,
                         "arm_reference_type": None})
        return hold(watchlist_alert(), code="WATCHLIST_ONLY")

    # --- expiry: +5% arm is intraday; peak-trail re-buy same-day;
    #     fall buy-back CARRIES across days (trough/proceeds persist) ---
    expiry_updates: Dict[str, Any] = {}
    if state == "UPRUN_TRAILING" and rec.get("arm_date") not in (None, today_str):
        state = "HOLDING"; rec["state"] = state
        expiry_updates = {"state": "HOLDING", "peak_price": None, "arm_date": None,
                          "arm_reference_price": None, "arm_floor_price": None,
                          "arm_reference_type": None}
        rec.update(expiry_updates)
    elif state == "DOWNRUN_WAITING" and rebuy_mode == "PEAK_TRAIL" \
            and rec.get("sold_date") not in (None, today_str):
        state = "IDLE_CASH"; rec["state"] = state
        expiry_updates = {"state": "IDLE_CASH", "sold_price": None, "proceeds_capital": 0.0,
                          "trough_price": None, "rebuy_mode": None, "sold_date": None}
        rec.update(expiry_updates)
        return hold("Peak-trail re-buy expired (same-day only).", expiry_updates, code="EXPIRED")

    max_cap = float(cfg.get("max_capital_per_stock", 60000.0))
    prev_tick = _finite_pos(rec.get("prev_tick_ltp")) if rec.get("prev_tick_date") in (None, today_str) else None

    def buy_blocked(alloc_cap: float, *, ceiling: Optional[float],
                    allow_at_ceiling: bool = False) -> Optional[Tuple[str, str]]:
        """Proceeds buy-back gates. Position cap never blocks a buy-back of an
        existing holding; base capital Rs0 blocks fresh buys (no such path)."""
        if not in_session:
            return "OUTSIDE_SESSION", "Outside NSE session/trading day — buy blocked."
        if daily_loss_kill_active:
            return "DAILY_LOSS_KILL", "Daily loss kill active — buys blocked."
        if daily_orders_remaining is not None and daily_orders_remaining <= 0:
            return "DAILY_ORDER_CAP", "Daily order cap reached — buy blocked."
        if ceiling is not None:
            if allow_at_ceiling:
                if exec_price < ceiling - 1e-9:
                    return "PRICE_CEILING", f"Buy price Rs {exec_price:.2f} below trigger Rs {ceiling:.2f}."
            elif not exec_price < ceiling:
                return "PRICE_CEILING", f"Buy price Rs {exec_price:.2f} not below ceiling Rs {ceiling:.2f}."
        if alloc_cap <= 0:
            return "NO_NEW_CAPITAL", "No proceeds available — buy blocked."
        return None

    def sell_action(after: str, reason: str, updates: Dict[str, Any], **flags: Any) -> TradeAction:
        charges = estimate_cnc_charges("SELL", exec_price, qty, True)
        proceeds = max(0.0, round(exec_price * qty - charges, 2))
        u = {"state": after, "quantity": 0, "sold_price": exec_price, "sold_date": today_str,
             "proceeds_capital": proceeds, "trough_price": exec_price,
             "prev_tick_ltp": ltp, "prev_tick_date": today_str, **updates}
        return TradeAction(action="SELL", side="SELL", quantity=qty, price=exec_price, reason=reason,
                           state_before=state, state_after=after, estimated_charges=charges,
                           updates=u, signal_date=today_str, **flags)

    def buy_action(buy_qty: int, reason: str, updates: Dict[str, Any], alloc_cap: float, **flags: Any) -> TradeAction:
        charges = estimate_cnc_charges("BUY", exec_price, buy_qty, True)
        u = {"state": "HOLDING", "avg_entry_price": exec_price, "cost_basis_price": exec_price,
             "last_buy_price": exec_price, "bought_date": today_str, "quantity": buy_qty,
             "peak_price": None, "arm_date": None,
             "arm_reference_price": None, "arm_floor_price": None, "arm_reference_type": None,
             "rebuy_mode": None, "prev_tick_ltp": ltp, "prev_tick_date": today_str,
             "tranches": [{"qty": buy_qty, "price": exec_price, "bought_date": today_str,
                           "source": flags.get("_tranche_source", "BUY")}],
             **updates}
        u.pop("_tranche_source", None)
        return TradeAction(action="BUY", side="BUY", quantity=buy_qty, price=exec_price, reason=reason,
                           state_before=state, state_after="HOLDING", estimated_charges=charges,
                           updates=u, alloc_cap=alloc_cap, signal_date=today_str,
                           **{k: v for k, v in flags.items() if not k.startswith("_")})

    pnl_pct = ((ltp - avg_entry) / avg_entry * 100.0) if owned else 0.0

    # --- protection: emergency SL first in every owned state (approval) ---
    if owned and pnl_pct <= -float(cfg.get("emergency_sl_pct", 10.0)):
        if not in_session:
            return hold("Emergency SL level reached but outside session — will signal at open.",
                        expiry_updates, code="OUTSIDE_SESSION")
        return sell_action(
            "STOPPED_COOLDOWN",
            f"Emergency SL: {pnl_pct:.2f}% vs bought Rs {avg_entry:.2f} (<= -{float(cfg['emergency_sl_pct']):.2f}%). "
            f"Sell {qty} sh @ Rs {exec_price:.2f} (approval required).",
            {"peak_price": None, "arm_date": None,
             "arm_reference_price": None, "arm_floor_price": None, "arm_reference_type": None,
             "rebuy_mode": None, "anchor_buy_price": None, "anchor_date": None, "anchor_source": None,
             "tranches": []},
            is_emergency_sl=True)

    # --- fall sell: -2% vs today's open, all session ---
    if owned and cfg.get("enable_fall_sell_buyback", True) and morning_open is not None:
        drop_open = (morning_open - ltp) / morning_open * 100.0
        if drop_open >= float(cfg.get("fall_sell_from_open_pct", 2.0)):
            if not in_session:
                return hold("Fall-sell level reached but outside session — will signal at open.",
                            expiry_updates, code="OUTSIDE_SESSION")
            if auto_window and daily_orders_remaining is not None and daily_orders_remaining <= 0:
                return hold("Fall-sell level reached but daily order cap hit — auto sell blocked.",
                            expiry_updates, code="DAILY_ORDER_CAP")
            how = "auto (09:15-10:00, no approval)" if auto_window else "approval required (after 10:00)"
            return sell_action(
                "DOWNRUN_WAITING",
                f"Fall sell: -{drop_open:.2f}% vs open Rs {morning_open:.2f}. "
                f"Sell {qty} sh @ Rs {exec_price:.2f}, {how}; buy back max shares from proceeds "
                f"after >=+{float(cfg['fall_rebuy_rebound_pct']):.1f}% rise from trough or recovery "
                f"to sold price (carries to next day).",
                {"peak_price": None, "arm_date": None,
                 "arm_reference_price": None, "arm_floor_price": None, "arm_reference_type": None,
                 "initial_cycle_qty": qty, "rebuy_mode": "FALL_SELLOFF", "tranches": []},
                is_fall_sell=True, auto_execute=auto_window)

    if not in_session and state != "STOPPED_COOLDOWN":
        return hold("Outside NSE session/trading day — no signals.", expiry_updates,
                    code="OUTSIDE_SESSION")

    # --- UPRUN_TRAILING (+5% peak-trail, approval) ---
    if state == "UPRUN_TRAILING":
        if not owned:
            return hold("Empty UPRUN position — resetting to IDLE_CASH.",
                        {"state": "IDLE_CASH", "peak_price": None, "arm_date": None,
                         "arm_reference_price": None, "arm_floor_price": None,
                         "arm_reference_type": None})
        peak = max(_finite_pos(rec.get("peak_price")) or ltp, ltp)
        drop_peak = (peak - ltp) / peak * 100.0
        arm_floor = _finite_pos(rec.get("arm_floor_price")) \
            or avg_entry * (1.0 + float(cfg["profit_arm_pct"]) / 100.0)
        hit_trail = drop_peak > float(cfg["trail_exit_drop_pct"])
        hit_floor = bool(cfg.get("sell_if_below_profit_arm", True)) and ltp < arm_floor
        if hit_trail or hit_floor:
            why = (f"Floor SELL: Rs {exec_price:.2f} below +{float(cfg['profit_arm_pct']):.2f}% arming floor "
                   f"Rs {arm_floor:.2f} (peak Rs {peak:.2f})." if hit_floor and not hit_trail else
                   f"Peak-trail SELL: dropped {drop_peak:.2f}% (> {float(cfg['trail_exit_drop_pct']):.2f}%) "
                   f"from peak Rs {peak:.2f}.")
            return sell_action("DOWNRUN_WAITING",
                               why + " Sell 100% (approval required); re-buy max shares after "
                                     "rebound below sold price.",
                               {"peak_price": peak, "arm_date": None,
                                "arm_reference_price": None, "arm_floor_price": None,
                                "arm_reference_type": None,
                                "initial_cycle_qty": qty, "rebuy_mode": "PEAK_TRAIL",
                                "tranches": []})
        updates = dict(expiry_updates)
        if peak > float(rec.get("peak_price") or 0):
            updates["peak_price"] = peak
        return hold(f"Peak-trail HOLD: peak Rs {peak:.2f}, drop {drop_peak:.2f}%, "
                    f"floor Rs {arm_floor:.2f}.", updates)

    # --- HOLDING: +5% day-change arm (either reference, any bought date) ---
    if state == "HOLDING":
        if not owned:
            return hold("Holding data inconsistent — preserved, needs review.", code="DATA_INVALID")
        arm_pct = float(cfg["profit_arm_pct"])
        candidates = []
        if prev_close is not None and ltp >= prev_close * (1.0 + arm_pct / 100.0):
            candidates.append(("PREV_CLOSE", prev_close, prev_close * (1.0 + arm_pct / 100.0)))
        if morning_open is not None and ltp >= morning_open * (1.0 + arm_pct / 100.0):
            candidates.append(("MORNING_OPEN", morning_open, morning_open * (1.0 + arm_pct / 100.0)))
        if candidates:
            # Highest floor among triggered references = most protective.
            ref_type, ref_price, floor = max(candidates, key=lambda c: c[2])
            return hold(f"Day change +{(ltp - ref_price) / ref_price * 100.0:.2f}% vs "
                        f"{'prev close' if ref_type == 'PREV_CLOSE' else 'open'} Rs {ref_price:.2f} "
                        f"crossed +{arm_pct:.2f}% — peak-trail armed, peak Rs {ltp:.2f}, "
                        f"floor Rs {floor:.2f}.",
                        {"state": "UPRUN_TRAILING", "peak_price": ltp, "arm_date": today_str,
                         "arm_reference_price": ref_price, "arm_floor_price": round(floor, 2),
                         "arm_reference_type": ref_type})
        if prev_close is None and morning_open is None:
            return hold(f"Holding ({pnl_pct:+.2f}% vs bought Rs {avg_entry:.2f}); "
                        "no dated prev-close/open — +5% arm blocked (fail closed).",
                        expiry_updates, code="DATA_INVALID")
        return hold(f"Holding ({pnl_pct:+.2f}% vs bought Rs {avg_entry:.2f}).", expiry_updates)

    # --- DOWNRUN_WAITING (buy-backs from proceeds) ---
    if state == "DOWNRUN_WAITING":
        sold_price = _finite_pos(rec.get("sold_price"))
        proceeds = float(rec.get("proceeds_capital") or 0.0)
        trough = min(_finite_pos(rec.get("trough_price")) or ltp, ltp)
        if sold_price is None or proceeds <= 0:
            return hold("Buy-back record missing sold price/proceeds — holding, needs review.",
                        expiry_updates, code="DATA_INVALID")
        rebound = (ltp - trough) / trough * 100.0
        alloc = min(proceeds, max_cap, max(0.0, available_cash) if available_cash > 0 else proceeds)
        # available_cash in LIVE is proceeds-earmarked by engine; if engine passes
        # 0/unknown we still cap by proceeds + Rs60k here and engine rechecks funds.
        if rebuy_mode == "FALL_SELLOFF":
            trigger = min(sold_price, trough * (1.0 + float(cfg["fall_rebuy_rebound_pct"]) / 100.0))
            if exec_price >= trigger - 1e-9:
                blocked = buy_blocked(alloc, ceiling=None)
                if blocked:
                    return hold(blocked[1], {"trough_price": trough}, code=blocked[0])
                buy_qty = _max_shares_for_proceeds(alloc, exec_price, True)
                if buy_qty <= 0:
                    return hold("Fall buy-back ready but proceeds buy 0 shares.",
                                {"trough_price": trough}, code="INSUFFICIENT_CAPITAL")
                how = "auto (09:15-10:00, no approval)" if auto_window \
                    else "approval required (after 10:00)"
                return buy_action(buy_qty,
                                  f"Fall buy-back: trough Rs {trough:.2f}, trigger Rs {trigger:.2f} "
                                  f"(sold Rs {sold_price:.2f}); max {buy_qty} sh @ Rs {exec_price:.2f} "
                                  f"from proceeds Rs {proceeds:,.2f}, {how}.",
                                  {"proceeds_capital": 0.0, "sold_price": None, "sold_date": None,
                                   "trough_price": trough, "initial_cycle_qty": buy_qty,
                                   "_tranche_source": "FALL_REBUY"},
                                  alloc, is_rebuy=True, is_fall_rebuy=True,
                                  auto_execute=auto_window)
            updates = dict(expiry_updates)
            if trough < float(rec.get("trough_price") or float("inf")):
                updates["trough_price"] = trough
            return hold(f"Waiting fall buy-back: trough Rs {trough:.2f}, rebound {rebound:+.2f}%, "
                        f"trigger Rs {trigger:.2f} (sold Rs {sold_price:.2f}); carries to next day.",
                        updates)
        # Peak-trail rebuy (approval, below sold price)
        if rebound >= float(cfg["rebound_buy_pct"]) and exec_price < sold_price:
            crossed = prev_tick is None or (prev_tick - trough) / trough * 100.0 < float(cfg["rebound_buy_pct"])
            blocked = None if crossed else ("NO_UPWARD_CROSSING", "Rebound already exceeded on prior tick — trough reset.")
            if blocked is None:
                blocked = buy_blocked(alloc, ceiling=sold_price)
            if blocked:
                return hold(blocked[1], {"trough_price": ltp}, code=blocked[0])
            buy_qty = _max_shares_for_proceeds(alloc, exec_price, True)
            if buy_qty <= 0:
                return hold("Rebuy ready but proceeds buy 0 shares.", {"trough_price": ltp},
                            code="INSUFFICIENT_CAPITAL")
            return buy_action(buy_qty,
                              f"Peak-trail rebuy: +{rebound:.2f}% from trough Rs {trough:.2f}, below sold "
                              f"Rs {sold_price:.2f}; max {buy_qty} sh @ Rs {exec_price:.2f} "
                              f"(approval required).",
                              {"proceeds_capital": 0.0, "sold_price": None, "sold_date": None,
                               "trough_price": trough, "initial_cycle_qty": buy_qty,
                               "_tranche_source": "PEAK_TRAIL_REBUY"},
                              alloc, is_rebuy=True)
        updates = dict(expiry_updates)
        if trough < float(rec.get("trough_price") or float("inf")):
            updates["trough_price"] = trough
        blocked_note = " BLOCKED: price >= sold price." if exec_price >= sold_price else ""
        return hold(f"Waiting peak-trail rebuy: trough Rs {trough:.2f}, rebound {rebound:+.2f}%/"
                    f"{float(cfg['rebound_buy_pct']):.2f}%.{blocked_note}", updates)

    # STOPPED_COOLDOWN
    return hold("Emergency SL cooldown — review and re-arm manually.", expiry_updates)
