from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any, Dict, Optional, Tuple

from backend.config import estimate_cnc_charges, is_in_morning_window, is_trading_day, now_ist
from backend.validation import SYMBOL_FORBIDDEN, sanitize_stored_rules

KNOWN_STATES = {"HOLDING", "UPRUN_TRAILING", "DOWNRUN_WAITING", "DIP_TRAILING", "IDLE_CASH", "STOPPED_COOLDOWN"}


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
    is_dip_add: bool = False
    is_morning_open_sell: bool = False
    is_morning_rebuy: bool = False
    is_emergency_sl: bool = False
    estimated_charges: float = 0.0
    updates: Dict[str, Any] = field(default_factory=dict)
    blocked_code: Optional[str] = None
    reference_price: Optional[float] = None
    alloc_cap: Optional[float] = None
    signal_date: Optional[str] = None


def effective_rules(global_rules: Dict[str, Any], symbol_record: Dict[str, Any]) -> Dict[str, Any]:
    """Global rules are sanitized; per-symbol overrides are allowlisted and
    tighten-only (never raise caps, disable protections, or touch approval)."""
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
                       "dip_arm_pct", "dip_buy_pct", "morning_open_dip_sell_pct") and float(new) > float(old):
                continue
            if key in ("require_same_day_move", "sell_if_below_profit_arm",
                       "enable_morning_open_dip_sell", "require_lower_than_sell",
                       "morning_rebuy_charge_safe") and old is True and new is False:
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


def _reference_price(rec: Dict[str, Any], cfg: Dict[str, Any], today: str) -> Optional[float]:
    """Exactly the configured source, with date validity. No fallback chain."""
    mode = cfg.get("dip_reference", "buy_price")
    if mode == "morning_open":
        if rec.get("morning_open_date") not in (None, today):
            return None
        return _finite_pos(rec.get("morning_open"))
    if mode == "prev_close":
        d = rec.get("prev_close_date")
        if d is not None and str(d) >= today:
            return None
        return _finite_pos(rec.get("prev_close"))
    if mode == "swing_high":
        if rec.get("swing_high_date") not in (None, today):
            return None
        return _finite_pos(rec.get("swing_high"))
    # buy_price: anchor with provenance; scanner anchors are valid today only.
    if rec.get("anchor_source") == "SCANNER_PREV_CLOSE" and rec.get("anchor_date") != today:
        return None
    return _finite_pos(rec.get("anchor_buy_price"))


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


def charge_safe_rebuy_discount(
    sold_price: float,
    qty: int,
    base_inr_discount: float,
    charge_safe: bool = True,
    min_discount_pct: float = 0.4,
    include_charges: bool = True,
) -> float:
    """max(Rs5, 0.4% of sold) floor, widened when actual round-trip charges
    for this quantity require a larger discount to re-buy the same shares."""
    if sold_price <= 0 or not math.isfinite(sold_price):
        return round(max(0.0, float(base_inr_discount)), 2)
    if not charge_safe:
        return round(max(0.0, float(base_inr_discount)), 2)
    floor = max(float(base_inr_discount), sold_price * max(0.0, float(min_discount_pct)) / 100.0)
    discount = math.ceil(floor * 100.0 - 1e-9) / 100.0
    if qty and qty > 0:
        sell_charges = estimate_cnc_charges("SELL", sold_price, qty, True)
        net_proceeds = qty * sold_price - sell_charges
        # Smallest paise discount >= floor whose re-buy of qty shares fits net proceeds.
        for _ in range(100000):
            target = sold_price - discount
            if target <= 0:
                break
            buy_charges = estimate_cnc_charges("BUY", target, qty, True)
            if qty * target + buy_charges <= net_proceeds + 1e-6:
                break
            discount = round(discount + 0.01, 2)
    return round(discount, 2)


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
    """One tick of Sunand's rules. Priority for owned stocks:
    emergency SL (-10%) > morning sell-off (Rule B) > peak-trail/+5% arm >
    dip-add (Rule A). Buys are gated by session, window, same-day, price
    ceiling, conviction >= min, caps/cash/positions, and upward crossing.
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

    def window_ok(start: str, end: str) -> bool:
        if bypass_time_window:
            return True
        if not trading:
            return False
        # is_in_morning_window clamps to session and fails closed on bad strings;
        # end inclusive at exactly HH:MM:00 per review test plan.
        if is_in_morning_window(start, end, eval_dt):
            return True
        try:
            from backend.config import parse_hhmm
            return eval_dt.time() == parse_hhmm(end) and time(9, 15) <= eval_dt.time() <= time(15, 30)
        except Exception:
            return False

    dip_window_ok = window_ok(str(cfg.get("dip_window_start", "09:00")), str(cfg.get("dip_window_end", "10:00")))
    selloff_window_ok = window_ok(str(cfg.get("morning_selloff_window_start", "09:00")),
                                  str(cfg.get("morning_selloff_window_end", "10:00")))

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

    # --- expiry of arm states (EOD) ---
    expiry_updates: Dict[str, Any] = {}
    if state == "UPRUN_TRAILING" and rec.get("arm_date") not in (None, today_str):
        state = "HOLDING"; rec["state"] = state
        expiry_updates = {"state": "HOLDING", "peak_price": None, "arm_date": None}
        rec.update(expiry_updates)
    elif state == "DIP_TRAILING" and rec.get("dip_arm_date") not in (None, today_str):
        state = "IDLE_CASH"; rec["state"] = state
        expiry_updates = {"state": "IDLE_CASH", "dip_trough_price": None, "dip_arm_date": None}
        rec.update(expiry_updates)
    elif state == "DOWNRUN_WAITING" and rec.get("sold_date") not in (None, today_str):
        state = "IDLE_CASH"; rec["state"] = state
        expiry_updates = {"state": "IDLE_CASH", "sold_price": None, "proceeds_capital": 0.0,
                          "trough_price": None, "rebuy_mode": None, "sold_date": None}
        rec.update(expiry_updates)
    if rec.get("dip_trough_price") is not None and rec.get("dip_arm_date") not in (None, today_str) and state == "HOLDING":
        expiry_updates.update({"dip_trough_price": None, "dip_arm_date": None})
        rec.update(expiry_updates)

    # --- same-day (fail closed) ---
    bought = _valid_date(rec.get("bought_date"))
    tranches = rec.get("tranches") or []
    tranche_dates = [_valid_date(t.get("bought_date")) for t in tranches if isinstance(t, dict)]
    if tranche_dates:
        is_same_day = all(d is not None and d.isoformat() == today_str for d in tranche_dates)
    else:
        is_same_day = bought is not None and bought.isoformat() == today_str
    same_day_ok = (not cfg.get("require_same_day_move", True)) or is_same_day

    conviction_raw = (indicators or {}).get("conviction_score")
    indicators_ok = (indicators or {}).get("data_sufficient", True) is not False and conviction_raw is not None
    conviction = max(0, min(100, int(conviction_raw))) if indicators_ok else None
    sizing_mult = max(0.5, min(1.5, float((indicators or {}).get("sizing_multiplier", 1.0) or 1.0)))
    min_conviction = int(cfg.get("min_conviction_to_buy", 35))
    max_cap = float(cfg.get("max_capital_per_stock", 60000.0))
    base_cap = float(cfg.get("base_order_capital", 0.0))
    prev_tick = _finite_pos(rec.get("prev_tick_ltp")) if rec.get("prev_tick_date") in (None, today_str) else None

    def buy_blocked(alloc_cap: float, *, new_position: bool, ceiling: Optional[float]) -> Optional[Tuple[str, str]]:
        if not in_session:
            return "OUTSIDE_SESSION", "Outside NSE session/trading day — buy blocked."
        if daily_loss_kill_active:
            return "DAILY_LOSS_KILL", "Daily loss kill active — new buys blocked."
        if daily_orders_remaining is not None and daily_orders_remaining <= 0:
            return "DAILY_ORDER_CAP", "Daily order cap reached — buy blocked."
        if ceiling is not None and not exec_price < ceiling:
            return "PRICE_CEILING", f"Buy price Rs {exec_price:.2f} not below ceiling Rs {ceiling:.2f}."
        if not indicators_ok:
            return "INSUFFICIENT_INDICATOR_DATA", "Indicator data insufficient — buy blocked."
        if conviction is not None and conviction < min_conviction:
            return "LOW_CONVICTION", f"Conviction {conviction} < minimum {min_conviction} — buy blocked."
        if new_position and open_positions_count >= int(cfg.get("max_open_positions", 8)):
            return "MAX_POSITIONS", "Max open positions reached — buy blocked."
        if alloc_cap <= 0:
            return "NO_NEW_CAPITAL", "Base capital Rs 0 — no new-capital buys (proceeds re-buys unaffected)."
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
             "peak_price": None, "arm_date": None, "dip_trough_price": None, "dip_arm_date": None,
             "rebuy_mode": None, "prev_tick_ltp": ltp, "prev_tick_date": today_str,
             "tranches": [{"qty": buy_qty, "price": exec_price, "bought_date": today_str,
                           "source": flags.get("_tranche_source", "BUY")}],
             **updates}
        u.pop("_tranche_source", None)
        return TradeAction(action="BUY", side="BUY", quantity=buy_qty, price=exec_price, reason=reason,
                           state_before=state, state_after="HOLDING", estimated_charges=charges,
                           updates=u, alloc_cap=alloc_cap, signal_date=today_str,
                           **{k: v for k, v in flags.items() if not k.startswith("_")})

    owned = qty > 0 and avg_entry is not None and state in ("HOLDING", "UPRUN_TRAILING")
    pnl_pct = ((ltp - avg_entry) / avg_entry * 100.0) if owned else 0.0

    # --- protection: emergency SL first in every owned state ---
    if owned and pnl_pct <= -float(cfg.get("emergency_sl_pct", 10.0)):
        if not in_session:
            return hold("Emergency SL level reached but outside session — will signal at open.",
                        expiry_updates, code="OUTSIDE_SESSION")
        return sell_action(
            "STOPPED_COOLDOWN",
            f"Emergency SL: {pnl_pct:.2f}% vs bought Rs {avg_entry:.2f} (<= -{float(cfg['emergency_sl_pct']):.2f}%). "
            f"Sell {qty} sh @ Rs {exec_price:.2f}.",
            {"peak_price": None, "arm_date": None, "dip_trough_price": None, "dip_arm_date": None,
             "rebuy_mode": None, "anchor_buy_price": None, "anchor_date": None, "anchor_source": None,
             "tranches": []},
            is_emergency_sl=True)

    # --- protection: morning sell-off (dated open, window, any bought date) ---
    morning_open = _finite_pos(rec.get("morning_open"))
    morning_open_valid = morning_open is not None and rec.get("morning_open_date") in (None, today_str)
    if (owned and cfg.get("enable_morning_open_dip_sell", True) and selloff_window_ok
            and morning_open_valid):
        drop_open = (morning_open - ltp) / morning_open * 100.0
        if drop_open >= float(cfg.get("morning_open_dip_sell_pct", 2.0)):
            return sell_action(
                "DOWNRUN_WAITING",
                f"Morning Open Sell-Off (Rule B): -{drop_open:.2f}% from open Rs {morning_open:.2f}. "
                f"Sell {qty} sh @ Rs {exec_price:.2f}; re-buy max shares on >+{float(cfg['morning_rebuy_rebound_pct']):.1f}% "
                f"rebound below sold, or <= sold - max(Rs {float(cfg['morning_rebuy_inr_discount']):.2f}, "
                f"{float(cfg['morning_rebuy_min_discount_pct']):.2f}%).",
                {"peak_price": None, "arm_date": None, "initial_cycle_qty": qty,
                 "dip_buy_done": False, "dip_buy_done_date": None, "dip_trough_price": None,
                 "dip_arm_date": None, "rebuy_mode": "MORNING_SELLOFF", "tranches": []},
                is_morning_open_sell=True)

    if not in_session and state not in ("STOPPED_COOLDOWN",):
        return hold("Outside NSE session/trading day — no signals.", expiry_updates,
                    code="OUTSIDE_SESSION")

    # --- UPRUN_TRAILING ---
    if state == "UPRUN_TRAILING":
        if not owned:
            return hold("Empty UPRUN position — resetting to IDLE_CASH.",
                        {"state": "IDLE_CASH", "peak_price": None, "arm_date": None})
        peak = max(_finite_pos(rec.get("peak_price")) or ltp, ltp)
        drop_peak = (peak - ltp) / peak * 100.0
        arm_floor = avg_entry * (1.0 + float(cfg["profit_arm_pct"]) / 100.0)
        hit_trail = drop_peak > float(cfg["trail_exit_drop_pct"])
        hit_floor = bool(cfg.get("sell_if_below_profit_arm", True)) and ltp < arm_floor
        if hit_trail or hit_floor:
            why = (f"Floor SELL: Rs {exec_price:.2f} below +{float(cfg['profit_arm_pct']):.2f}% floor "
                   f"Rs {arm_floor:.2f} (peak Rs {peak:.2f})." if hit_floor and not hit_trail else
                   f"Peak-trail SELL: dropped {drop_peak:.2f}% (> {float(cfg['trail_exit_drop_pct']):.2f}%) "
                   f"from peak Rs {peak:.2f} (bought Rs {avg_entry:.2f}).")
            return sell_action("DOWNRUN_WAITING", why + " Re-buy max shares after rebound below sold price.",
                               {"peak_price": peak, "arm_date": None, "initial_cycle_qty": qty,
                                "dip_buy_done": False, "dip_buy_done_date": None,
                                "dip_trough_price": None, "dip_arm_date": None,
                                "rebuy_mode": "PEAK_TRAIL", "tranches": []})
        updates = dict(expiry_updates)
        if peak > float(rec.get("peak_price") or 0):
            updates["peak_price"] = peak
        return hold(f"Upper-range HOLD: peak Rs {peak:.2f}, drop {drop_peak:.2f}%.", updates)

    # --- HOLDING ---
    if state == "HOLDING":
        if not owned:
            if qty == 0:
                return hold("No quantity held — IDLE_CASH.",
                            {"state": "IDLE_CASH", "avg_entry_price": None, "quantity": 0,
                             "dip_trough_price": None, "dip_arm_date": None})
            return hold("Holding data inconsistent — preserved, needs review.", code="DATA_INVALID")
        # +5% arm (same-day only); multi-day note falls through to dip logic.
        if pnl_pct >= float(cfg["profit_arm_pct"]):
            if same_day_ok:
                return hold(f"Same-day +{pnl_pct:.2f}% crossed +{float(cfg['profit_arm_pct']):.2f}% — "
                            f"UPRUN_TRAILING armed, peak Rs {ltp:.2f}.",
                            {"state": "UPRUN_TRAILING", "peak_price": ltp, "arm_date": today_str,
                             "dip_trough_price": None, "dip_arm_date": None})
            # fall through: protections already checked; dip-add cannot trigger at +5%.
            return hold(f"Multi-day hold: +{pnl_pct:.2f}% vs bought Rs {avg_entry:.2f}, bought "
                        f"{rec.get('bought_date') or 'unknown date'} — same-day rule blocks peak-trail arm.",
                        expiry_updates, code="MULTI_DAY_BLOCK")
        # Dip-add (Rule A on holding), once per day, arm+buy inside window.
        dip_done_today = bool(rec.get("dip_buy_done")) and rec.get("dip_buy_done_date") in (None, today_str)
        if cfg.get("allow_dip_add_on_holding", True) and not dip_done_today:
            dip_trough = _finite_pos(rec.get("dip_trough_price"))
            if dip_trough is None:
                if pnl_pct <= -float(cfg["dip_arm_pct"]):
                    if not same_day_ok:
                        return hold(f"Multi-day/unknown bought date: dip-add blocked at {pnl_pct:.2f}%.",
                                    expiry_updates, code="MULTI_DAY_BLOCK")
                    if not dip_window_ok:
                        return hold("Dip level reached outside morning window — not arming.",
                                    expiry_updates, code="OUTSIDE_WINDOW")
                    return hold(f"Dip-Add Armed (Rule A): {pnl_pct:.2f}% vs bought Rs {avg_entry:.2f}; "
                                f"trough Rs {ltp:.2f}, buy only after >+{float(cfg['dip_rebound_buy_pct']):.1f}% rebound.",
                                {"dip_trough_price": ltp, "dip_arm_date": today_str})
            else:
                trough = min(dip_trough, ltp)
                rebound = (ltp - trough) / trough * 100.0
                if rebound > float(cfg["dip_rebound_buy_pct"]):
                    crossed = prev_tick is None or (prev_tick - trough) / trough * 100.0 <= float(cfg["dip_rebound_buy_pct"])
                    alloc = min(base_cap * sizing_mult if cfg.get("use_conviction_sizing", True) else base_cap,
                                max(0.0, max_cap - avg_entry * qty), max(0.0, available_cash))
                    blocked = None
                    if not dip_window_ok:
                        blocked = ("OUTSIDE_WINDOW", "Dip rebound ready outside morning window.")
                    elif not same_day_ok:
                        blocked = ("MULTI_DAY_BLOCK", "Dip-add blocked: not bought today.")
                    elif not crossed:
                        blocked = ("NO_UPWARD_CROSSING", "Dip rebound already exceeded on prior tick — trough reset.")
                    else:
                        blocked = buy_blocked(alloc, new_position=False, ceiling=avg_entry)
                    if blocked:
                        return hold(blocked[1] + " Trough reset; fresh rebound required.",
                                    {"dip_trough_price": ltp, "dip_arm_date": today_str}, code=blocked[0])
                    add_qty = _max_shares_for_proceeds(alloc, exec_price, True)
                    if add_qty <= 0:
                        return hold(f"Dip rebound ready but allocation Rs {alloc:,.2f} buys 0 shares.",
                                    {"dip_trough_price": ltp, "dip_arm_date": today_str}, code="INSUFFICIENT_CAPITAL")
                    cost_basis = _finite_pos(rec.get("cost_basis_price")) or avg_entry
                    new_qty = qty + add_qty
                    new_cost = round((cost_basis * qty + exec_price * add_qty) / new_qty, 2)
                    new_tranches = list(tranches) + [{"qty": add_qty, "price": exec_price,
                                                      "bought_date": today_str, "source": "DIP_ADD"}]
                    act = buy_action(add_qty,
                                     f"Dip-Rebound BUY (Rule A): +{rebound:.2f}% from trough Rs {trough:.2f}; "
                                     f"add {add_qty} sh @ Rs {exec_price:.2f}.",
                                     {"quantity": new_qty, "avg_entry_price": avg_entry,
                                      "cost_basis_price": new_cost, "bought_date": rec.get("bought_date"),
                                      "dip_buy_done": True, "dip_buy_done_date": today_str,
                                      "tranches": new_tranches, "_tranche_source": "DIP_ADD"},
                                     alloc, is_dip_add=True)
                    return act
                updates = dict(expiry_updates)
                if trough < dip_trough:
                    updates["dip_trough_price"] = trough
                return hold(f"Dip-Add Armed: trough Rs {trough:.2f}, rebound {rebound:+.2f}% "
                            f"(>+{float(cfg['dip_rebound_buy_pct']):.1f}% needed).", updates)
        return hold(f"Holding ({pnl_pct:+.2f}% vs bought Rs {avg_entry:.2f}).", expiry_updates)

    # --- DOWNRUN_WAITING (re-buys from proceeds) ---
    if state == "DOWNRUN_WAITING":
        sold_price = _finite_pos(rec.get("sold_price"))
        proceeds = float(rec.get("proceeds_capital") or 0.0)
        trough = min(_finite_pos(rec.get("trough_price")) or ltp, ltp)
        if sold_price is None or proceeds <= 0:
            return hold("Downrun record missing sold price/proceeds — holding, needs review.",
                        expiry_updates, code="DATA_INVALID")
        rebound = (ltp - trough) / trough * 100.0
        mode = rec.get("rebuy_mode") or "PEAK_TRAIL"
        alloc = min(proceeds, max_cap, max(0.0, available_cash) if available_cash > 0 else proceeds)
        # available_cash in LIVE is proceeds-earmarked by engine; if engine passes
        # 0/unknown we still cap by proceeds + Rs60k here and engine rechecks funds.
        if mode == "MORNING_SELLOFF":
            if rec.get("sold_date") not in (None, today_str):
                return hold("Morning re-buy expired (same-day only).", expiry_updates, code="EXPIRED")
            eff_discount = charge_safe_rebuy_discount(
                sold_price, int(rec.get("initial_cycle_qty") or 0),
                float(cfg["morning_rebuy_inr_discount"]), bool(cfg.get("morning_rebuy_charge_safe", True)),
                float(cfg["morning_rebuy_min_discount_pct"]), True)
            target = sold_price - eff_discount
            cond_rebound = rebound > float(cfg["morning_rebuy_rebound_pct"]) and exec_price < sold_price
            cond_discount = int(rec.get("initial_cycle_qty") or 0) > 0 and exec_price <= target + 1e-9
            if cond_rebound or cond_discount:
                crossed = True
                if cond_rebound and not cond_discount:
                    crossed = prev_tick is None or (prev_tick - trough) / trough * 100.0 <= float(cfg["morning_rebuy_rebound_pct"])
                blocked = None if crossed else ("NO_UPWARD_CROSSING", "Morning rebound already exceeded — trough reset.")
                if blocked is None:
                    blocked = buy_blocked(alloc, new_position=True, ceiling=sold_price)
                if blocked:
                    return hold(blocked[1], {"trough_price": ltp}, code=blocked[0])
                buy_qty = _max_shares_for_proceeds(alloc, exec_price, True)
                if buy_qty <= 0:
                    return hold("Morning re-buy ready but proceeds buy 0 shares.", {"trough_price": ltp},
                                code="INSUFFICIENT_CAPITAL")
                return buy_action(buy_qty,
                                  f"Morning Sell-Off REBUY (Rule B): max {buy_qty} sh @ Rs {exec_price:.2f} "
                                  f"from proceeds Rs {proceeds:,.2f} (discount floor Rs {eff_discount:.2f}).",
                                  {"proceeds_capital": 0.0, "sold_price": None, "sold_date": None,
                                   "trough_price": trough, "initial_cycle_qty": buy_qty,
                                   "dip_buy_done": False, "dip_buy_done_date": None,
                                   "_tranche_source": "MORNING_REBUY"},
                                  alloc, is_rebuy=True, is_morning_rebuy=True)
            updates = dict(expiry_updates)
            if trough < float(rec.get("trough_price") or float("inf")):
                updates["trough_price"] = trough
            return hold(f"Waiting Rule B rebuy: trough Rs {trough:.2f}, rebound {rebound:+.2f}%, "
                        f"discount target <= Rs {target:.2f}.", updates)
        # Peak-trail rebuy
        if rebound >= float(cfg["rebound_buy_pct"]) and exec_price < sold_price:
            crossed = prev_tick is None or (prev_tick - trough) / trough * 100.0 < float(cfg["rebound_buy_pct"])
            blocked = None if crossed else ("NO_UPWARD_CROSSING", "Rebound already exceeded on prior tick — trough reset.")
            if blocked is None:
                blocked = buy_blocked(alloc, new_position=True, ceiling=sold_price)
            if blocked:
                return hold(blocked[1], {"trough_price": ltp}, code=blocked[0])
            buy_qty = _max_shares_for_proceeds(alloc, exec_price, True)
            if buy_qty <= 0:
                return hold("Rebuy ready but proceeds buy 0 shares.", {"trough_price": ltp},
                            code="INSUFFICIENT_CAPITAL")
            return buy_action(buy_qty,
                              f"Rebuy (Rule 3): +{rebound:.2f}% from trough Rs {trough:.2f}, below sold "
                              f"Rs {sold_price:.2f}; max {buy_qty} sh @ Rs {exec_price:.2f}.",
                              {"proceeds_capital": 0.0, "sold_price": None, "sold_date": None,
                               "trough_price": trough, "initial_cycle_qty": buy_qty,
                               "dip_buy_done": False, "dip_buy_done_date": None,
                               "_tranche_source": "PEAK_TRAIL_REBUY"},
                              alloc, is_rebuy=True)
        updates = dict(expiry_updates)
        if trough < float(rec.get("trough_price") or float("inf")):
            updates["trough_price"] = trough
        blocked_note = " BLOCKED: price >= sold price." if exec_price >= sold_price else ""
        return hold(f"Waiting downrun rebuy: trough Rs {trough:.2f}, rebound {rebound:+.2f}%/"
                    f"{float(cfg['rebound_buy_pct']):.2f}%.{blocked_note}", updates)

    # --- IDLE_CASH ---
    if state == "IDLE_CASH":
        ref = _reference_price(rec, cfg, today_str)
        if ref is None:
            return hold("No valid dated reference/anchor price — dip arm blocked.",
                        expiry_updates, code="DATA_INVALID")
        dip_pct = (ref - ltp) / ref * 100.0
        if dip_pct >= float(cfg["dip_arm_pct"]):
            if not dip_window_ok:
                return hold("Dip level reached outside morning window — not arming.",
                            expiry_updates, code="OUTSIDE_WINDOW")
            return hold(f"Dip Armed (Rule A): -{dip_pct:.2f}% below reference Rs {ref:.2f}; "
                        f"trough Rs {ltp:.2f}.",
                        {"state": "DIP_TRAILING", "dip_trough_price": ltp, "dip_arm_date": today_str})
        return hold(f"Watching -{float(cfg['dip_arm_pct']):.1f}% dip below reference Rs {ref:.2f} "
                    f"(currently {-dip_pct:+.2f}%).", expiry_updates)

    # --- DIP_TRAILING ---
    if state == "DIP_TRAILING":
        ref = _reference_price(rec, cfg, today_str)
        trough = min(_finite_pos(rec.get("dip_trough_price")) or ltp, ltp)
        rebound = (ltp - trough) / trough * 100.0
        if rebound > float(cfg["dip_rebound_buy_pct"]):
            crossed = prev_tick is None or (prev_tick - trough) / trough * 100.0 <= float(cfg["dip_rebound_buy_pct"])
            alloc = min(base_cap * sizing_mult if cfg.get("use_conviction_sizing", True) else base_cap,
                        max_cap, max(0.0, available_cash))
            blocked = None
            if not dip_window_ok:
                blocked = ("OUTSIDE_WINDOW", "Dip rebound ready outside 09:00–10:00 IST window.")
            elif not crossed:
                blocked = ("NO_UPWARD_CROSSING", "Dip rebound already exceeded — trough reset.")
            elif ref is None:
                blocked = ("DATA_INVALID", "Reference price invalid/expired — dip buy blocked.")
            else:
                blocked = buy_blocked(alloc, new_position=True, ceiling=ref)
            if blocked:
                # Window expiry: after window, disarm instead of carrying trough.
                if blocked[0] == "OUTSIDE_WINDOW" and not bypass_time_window:
                    return hold(blocked[1] + " Disarmed for today.",
                                {"state": "IDLE_CASH", "dip_trough_price": None, "dip_arm_date": None},
                                code=blocked[0])
                return hold(blocked[1], {"dip_trough_price": ltp, "dip_arm_date": today_str}, code=blocked[0])
            buy_qty = _max_shares_for_proceeds(alloc, exec_price, True)
            if buy_qty <= 0:
                return hold(f"Dip rebound ready but allocation Rs {alloc:,.2f} buys 0 shares.",
                            {"dip_trough_price": ltp, "dip_arm_date": today_str}, code="INSUFFICIENT_CAPITAL")
            return buy_action(buy_qty,
                              f"Dip-Rebound BUY (Rule A): +{rebound:.2f}% from trough Rs {trough:.2f}; "
                              f"{buy_qty} sh @ Rs {exec_price:.2f}.",
                              {"initial_cycle_qty": buy_qty, "sold_price": None, "sold_date": None,
                               "trough_price": None, "dip_buy_done": False, "dip_buy_done_date": None,
                               "_tranche_source": "DIP_BUY"},
                              alloc)
        updates = dict(expiry_updates)
        if trough < float(rec.get("dip_trough_price") or float("inf")):
            updates["dip_trough_price"] = trough
        return hold(f"Tracking dip bottom: trough Rs {trough:.2f}, rebound {rebound:+.2f}% "
                    f"(>+{float(cfg['dip_rebound_buy_pct']):.1f}% needed).", updates)

    # STOPPED_COOLDOWN
    return hold("Emergency SL cooldown — review and re-arm manually.", expiry_updates)
