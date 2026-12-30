from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from backend.config import estimate_cnc_charges, is_in_morning_window, now_ist


@dataclass
class TradeAction:
    action: str  # "HOLD" | "BUY" | "SELL" | "STATE_UPDATE"
    side: Optional[str] = None  # "BUY" | "SELL"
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


def effective_rules(global_rules: Dict[str, Any], symbol_record: Dict[str, Any]) -> Dict[str, Any]:
    merged = dict(global_rules)
    overrides = symbol_record.get("rule_overrides") or {}
    merged.update(overrides)
    return merged


def _reference_price(symbol_record: Dict[str, Any], rule_cfg: Dict[str, Any]) -> float:
    """Reference price for unowned (IDLE_CASH / DIP_TRAILING) stocks."""
    ref_mode = rule_cfg.get("dip_reference", "buy_price")
    if ref_mode == "morning_open":
        return float(symbol_record.get("morning_open") or symbol_record["prev_close"])
    if ref_mode == "prev_close":
        return float(symbol_record["prev_close"])
    if ref_mode == "swing_high":
        return float(symbol_record.get("swing_high") or symbol_record["prev_close"])
    return float(
        symbol_record.get("anchor_buy_price")
        or symbol_record.get("last_buy_price")
        or symbol_record["prev_close"]
    )


def _max_shares_for_proceeds(proceeds_capital: float, price: float, include_charges: bool) -> int:
    """
    Calculate the MAXIMUM whole number of CNC shares affordable with `proceeds_capital`
    so that `qty * price + estimated_cnc_charges("BUY", price, qty) <= proceeds_capital`.
    """
    if proceeds_capital <= 0 or price <= 0:
        return 0
    qty = int(math.floor(proceeds_capital / price))
    while qty > 0:
        charges = estimate_cnc_charges("BUY", price, qty, include_charges)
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
    """
    Compute the effective INR discount below `sold_price` for Rule B OR Gate 2.
    When `charge_safe=True`, enforces `max(base_inr_discount [Rs 5], min_discount_pct [0.4%] of sold_price)`:
      - Rs 500 stock  -> max(Rs 5.00, Rs 2.00)  = Rs 5.00
      - Rs 1,250 stock -> max(Rs 5.00, Rs 5.00) = Rs 5.00
      - Rs 4,000 stock -> max(Rs 5.00, Rs 16.00) = Rs 16.00 (clears CNC round-trip + DP charges!)
    """
    if sold_price <= 0 or not charge_safe:
        return round(max(0.0, float(base_inr_discount)), 2)
    pct_floor = sold_price * (max(0.0, float(min_discount_pct)) / 100.0)
    return round(max(float(base_inr_discount), pct_floor), 2)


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
) -> TradeAction:
    """
    Evaluate one tick for the user's custom Morning Peak-Trail & Dip-Rebound Compounder.

    RULES:
      1. +5% arm / -4% dip-arm on owned stocks are measured from avg_entry_price (bought price),
         strictly same-day when require_same_day_move=True.
      2. UPRUN_TRAILING: hold while hovering; SELL 100% if drop from peak > 2.0%
         OR immediately if price falls strictly below +5% arm price (sell_if_below_profit_arm=True).
      3. Rule A — Dip-Buying Scenario (09:00 AM – 10:00 AM IST):
         After dip crosses -4.0% (arms trough tracker — do NOT buy yet!), wait for upward rally
         strictly > +2.0% from trough, then BUY (only between 09:00 and 10:00 AM IST).
      4. Rule B — Morning Opening Sell-Off Protection (owned stocks before 10:00 AM IST):
         If owned stock dips >= 2.0% from today's morning_open between 09:00 and 10:00 AM IST,
         SELL 100% and enter DOWNRUN_WAITING (rebuy_mode="MORNING_SELLOFF").
         Re-buy MAX whole shares affordable with previous sell proceeds when EITHER:
           (OR 1) resurgence strictly > +2.0% from trough AND ltp < sold_price
           (OR 2) ltp <= sold_price - Rs 5.00
      5. Rule 3 (after Peak-Trail exit, rebuy_mode="PEAK_TRAIL"):
         Re-buy MAX whole shares with previous sell proceeds when rebound >= +1.5% from trough
         AND ltp < sold_price.
      6. Manual approval gate is enforced in TradingEngine on EVERY BUY and SELL.
    """
    state = symbol_record.get("state", "IDLE_CASH")
    if not symbol_record.get("enabled", True):
        return TradeAction(action="HOLD", state_before=state, state_after=state, reason="Symbol paused")

    cfg = effective_rules(global_rules, symbol_record)
    profit_arm_pct = float(cfg.get("profit_arm_pct", 5.0))
    trail_exit_drop_pct = float(cfg.get("trail_exit_drop_pct", 2.0))
    sell_if_below_arm = bool(cfg.get("sell_if_below_profit_arm", True))
    rebound_buy_pct = float(cfg.get("rebound_buy_pct", 1.5))
    require_lower = bool(cfg.get("require_lower_than_sell", True))
    require_net_profit = bool(cfg.get("require_net_profit_rebuy", False))

    # Rule A params
    dip_arm_pct = float(cfg.get("dip_arm_pct", cfg.get("dip_buy_pct", 4.0)))
    dip_rebound_buy_pct = float(cfg.get("dip_rebound_buy_pct", 2.0))
    dip_win_start = str(cfg.get("dip_window_start", "09:00"))
    dip_win_end = str(cfg.get("dip_window_end", "10:00"))
    allow_dip_add = bool(cfg.get("allow_dip_add_on_holding", True))

    # Rule B params
    enable_open_sell = bool(cfg.get("enable_morning_open_dip_sell", True))
    open_dip_sell_pct = float(cfg.get("morning_open_dip_sell_pct", 2.0))
    selloff_win_start = str(cfg.get("morning_selloff_window_start", "09:00"))
    selloff_win_end = str(cfg.get("morning_selloff_window_end", "10:00"))
    morning_rebuy_rebound_pct = float(cfg.get("morning_rebuy_rebound_pct", 2.0))
    morning_rebuy_inr_discount = float(cfg.get("morning_rebuy_inr_discount", 5.0))

    emergency_sl_pct = float(cfg.get("emergency_sl_pct", 10.0))
    require_same_day = bool(cfg.get("require_same_day_move", True))
    apply_same_day_to_sl = bool(cfg.get("apply_same_day_to_emergency_sl", False))
    include_charges = bool(cfg.get("include_delivery_charges", True))
    conviction = int(indicators.get("conviction_score", 50))
    sizing_mult = float(indicators.get("sizing_multiplier", 1.0))

    dt_now = now_ist()
    if current_hhmm:
        from datetime import datetime as _dt
        h, m = map(int, current_hhmm.split(":"))
        eval_dt = dt_now.replace(hour=h, minute=m, second=0, microsecond=0)
    else:
        eval_dt = dt_now

    today_str = today_date or eval_dt.strftime("%Y-%m-%d")
    bought_date = symbol_record.get("bought_date")
    is_same_day = (bought_date == today_str) if bought_date else True
    same_day_ok = (not require_same_day) or is_same_day

    dip_window_ok = bypass_time_window or is_in_morning_window(dip_win_start, dip_win_end, eval_dt)
    selloff_window_ok = bypass_time_window or is_in_morning_window(selloff_win_start, selloff_win_end, eval_dt)
    exit_window_ok = bypass_time_window or (not cfg.get("enforce_morning_on_exits", False)) or dip_window_ok

    qty = int(symbol_record.get("quantity", 0))
    avg_entry = symbol_record.get("avg_entry_price")
    morning_open = float(symbol_record.get("morning_open") or 0.0)
    dip_buy_done = bool(symbol_record.get("dip_buy_done", False))
    dip_trough = symbol_record.get("dip_trough_price")

    # ── STATE 1: HOLDING ──────────────────────────────────────────────
    if state == "HOLDING":
        if not avg_entry or qty <= 0:
            return TradeAction(
                action="STATE_UPDATE",
                state_before=state,
                state_after="IDLE_CASH",
                reason="No quantity held; returning to IDLE_CASH",
                updates={"state": "IDLE_CASH", "avg_entry_price": None, "quantity": 0, "dip_buy_done": False, "dip_trough_price": None},
            )
        pnl_pct = ((ltp - avg_entry) / avg_entry) * 100.0

        # Priority 1: +5% same-day arm -> UPRUN_TRAILING
        if pnl_pct >= profit_arm_pct:
            if not same_day_ok:
                return TradeAction(
                    action="HOLD",
                    state_before="HOLDING",
                    state_after="HOLDING",
                    price=ltp,
                    reason=(
                        f"BLOCKED (Multi-day >1d): {pnl_pct:+.2f}% above bought price Rs {avg_entry:.2f}, "
                        f"but bought on {bought_date} (not today {today_str}). Same-day move rule active."
                    ),
                )
            return TradeAction(
                action="STATE_UPDATE",
                state_before="HOLDING",
                state_after="UPRUN_TRAILING",
                price=ltp,
                reason=(
                    f"Same-day move! Crossed +{profit_arm_pct:.2f}% above bought price Rs {avg_entry:.2f} "
                    f"({pnl_pct:+.2f}% at Rs {ltp:.2f} today). Armed UPRUN_TRAILING — waiting for uprun "
                    f"to finish (> {trail_exit_drop_pct:.2f}% dip from peak OR < +{profit_arm_pct:.2f}% floor)."
                ),
                updates={
                    "state": "UPRUN_TRAILING",
                    "peak_price": ltp,
                    "dip_trough_price": None,
                },
            )

        # Priority 2: Hard Emergency Stop-Loss (-10% below bought price)
        sl_same_day_ok = (not apply_same_day_to_sl) or same_day_ok
        if pnl_pct <= -emergency_sl_pct and exit_window_ok and sl_same_day_ok:
            sell_price = round(ltp, 2)
            charges = estimate_cnc_charges("SELL", sell_price, qty, include_charges)
            return TradeAction(
                action="SELL",
                side="SELL",
                quantity=qty,
                price=sell_price,
                state_before="HOLDING",
                state_after="STOPPED_COOLDOWN",
                is_emergency_sl=True,
                estimated_charges=charges,
                reason=(
                    f"Emergency SL triggered at {pnl_pct:.2f}% below bought price Rs {avg_entry:.2f} "
                    f"(<= -{emergency_sl_pct:.2f}%). Needs approval to sell {qty} shares @ Rs {sell_price:.2f}."
                ),
                updates={
                    "state": "STOPPED_COOLDOWN",
                    "quantity": 0,
                    "peak_price": None,
                    "sold_price": sell_price,
                    "proceeds_capital": max(0.0, round(sell_price * qty - charges, 2)),
                    "trough_price": sell_price,
                    "dip_buy_done": False,
                    "dip_trough_price": None,
                    "rebuy_mode": None,
                },
            )

        # Priority 3 (Rule B): Morning Open Sell-Off Protection (owned stock, before 10:00 AM IST)
        if enable_open_sell and selloff_window_ok and morning_open > 0:
            drop_from_open_pct = ((morning_open - ltp) / morning_open) * 100.0
            if drop_from_open_pct >= open_dip_sell_pct:
                sell_price = round(ltp, 2)
                charges = estimate_cnc_charges("SELL", sell_price, qty, include_charges)
                proceeds = max(0.0, round(sell_price * qty - charges, 2))
                return TradeAction(
                    action="SELL",
                    side="SELL",
                    quantity=qty,
                    price=sell_price,
                    state_before="HOLDING",
                    state_after="DOWNRUN_WAITING",
                    is_morning_open_sell=True,
                    estimated_charges=charges,
                    reason=(
                        f"Morning Open Sell-Off (Rule B): dropped -{drop_from_open_pct:.2f}% "
                        f"(>= -{open_dip_sell_pct:.2f}%) from day's open Rs {morning_open:.2f} before {selloff_win_end} IST. "
                        f"Sell {qty} sh @ Rs {sell_price:.2f}, lock Rs {proceeds:,.2f} -> rebuy max shares when "
                        f"rebound > +{morning_rebuy_rebound_pct:.1f}% (< Rs {sell_price:.2f}) OR <= Rs {sell_price - morning_rebuy_inr_discount:.2f}."
                    ),
                    updates={
                        "state": "DOWNRUN_WAITING",
                        "quantity": 0,
                        "peak_price": None,
                        "sold_price": sell_price,
                        "proceeds_capital": proceeds,
                        "trough_price": sell_price,
                        "initial_cycle_qty": qty,
                        "dip_buy_done": False,
                        "dip_trough_price": None,
                        "rebuy_mode": "MORNING_SELLOFF",
                    },
                )

        # Priority 4 (Rule A on held stock): Dip crosses -4% -> wait for > +2% uprally (09:00–10:00 AM IST)
        if allow_dip_add and not dip_buy_done:
            if dip_trough is None:
                if pnl_pct <= -dip_arm_pct:
                    if not same_day_ok:
                        return TradeAction(
                            action="HOLD",
                            state_before="HOLDING",
                            state_after="HOLDING",
                            price=ltp,
                            reason=(
                                f"BLOCKED (Multi-day >1d): {pnl_pct:.2f}% below bought price Rs {avg_entry:.2f}, "
                                f"but bought on {bought_date} (not today {today_str}). Same-day move rule active."
                            ),
                        )
                    return TradeAction(
                        action="STATE_UPDATE",
                        state_before="HOLDING",
                        state_after="HOLDING",
                        price=ltp,
                        reason=(
                            f"Dip-Add Armed (Rule A): {pnl_pct:.2f}% crossed -{dip_arm_pct:.1f}% below bought Rs {avg_entry:.2f}. "
                            f"Tracking trough Rs {ltp:.2f} — will buy ONLY after > +{dip_rebound_buy_pct:.1f}% rebound ({dip_win_start}–{dip_win_end} IST)."
                        ),
                        updates={"dip_trough_price": ltp},
                    )
            else:
                trough = min(float(dip_trough), ltp)
                rebound_pct = ((ltp - trough) / trough) * 100.0 if trough > 0 else 0.0
                if rebound_pct > dip_rebound_buy_pct:
                    if not dip_window_ok:
                        return TradeAction(
                            action="HOLD",
                            state_before="HOLDING",
                            state_after="HOLDING",
                            price=ltp,
                            reason=(
                                f"Dip rebound +{rebound_pct:.2f}% ready, BLOCKED outside {dip_win_start}–{dip_win_end} IST window."
                            ),
                        )
                    if not same_day_ok:
                        return TradeAction(
                            action="HOLD",
                            state_before="HOLDING",
                            state_after="HOLDING",
                            price=ltp,
                            reason=f"BLOCKED (Multi-day >1d): bought on {bought_date} (not today {today_str}).",
                        )
                    ind_ok = (not cfg.get("require_indicator_confirm_dip", False)) or (
                        conviction >= int(cfg.get("min_conviction_to_buy", 35))
                    )
                    if ind_ok:
                        current_invested = avg_entry * qty
                        base_cap = float(cfg.get("base_order_capital", 25000.0))
                        max_cap = float(cfg.get("max_capital_per_stock", 60000.0))
                        remaining_room = max(0.0, max_cap - current_invested)
                        target_cap = base_cap * sizing_mult if cfg.get("use_conviction_sizing", True) else base_cap
                        alloc_cap = min(target_cap, remaining_room, max(available_cash, 0.0))
                        add_qty = _max_shares_for_proceeds(alloc_cap, ltp, include_charges)
                        if add_qty > 0:
                            buy_price = round(ltp, 2)
                            new_qty = qty + add_qty
                            new_avg = round((avg_entry * qty + buy_price * add_qty) / new_qty, 2)
                            charges = estimate_cnc_charges("BUY", buy_price, add_qty, include_charges)
                            return TradeAction(
                                action="BUY",
                                side="BUY",
                                quantity=add_qty,
                                price=buy_price,
                                state_before="HOLDING",
                                state_after="HOLDING",
                                is_dip_add=True,
                                estimated_charges=charges,
                                reason=(
                                    f"Dip-Rebound BUY (Rule A): crossed -{dip_arm_pct:.1f}% then surged +{rebound_pct:.2f}% "
                                    f"(> +{dip_rebound_buy_pct:.1f}%) from trough Rs {trough:.2f}. "
                                    f"Add {add_qty} sh @ Rs {buy_price:.2f} (new avg Rs {new_avg:.2f})."
                                ),
                                updates={
                                    "state": "HOLDING",
                                    "quantity": new_qty,
                                    "avg_entry_price": new_avg,
                                    "last_buy_price": buy_price,
                                    "bought_date": today_str,
                                    "dip_buy_done": True,
                                    "dip_trough_price": None,
                                },
                            )
                trough_upd = trough < float(dip_trough)
                return TradeAction(
                    action="STATE_UPDATE" if trough_upd else "HOLD",
                    state_before="HOLDING",
                    state_after="HOLDING",
                    price=ltp,
                    reason=(
                        f"Dip-Add Armed: trough Rs {trough:.2f}, rebound {rebound_pct:+.2f}% / >+{dip_rebound_buy_pct:.1f}% needed "
                        f"({dip_win_start}–{dip_win_end} IST)."
                    ),
                    updates={"dip_trough_price": trough} if trough_upd else {},
                )

        age_note = "same-day eligible" if is_same_day else f"bought {bought_date} (>1d blocked)"
        dip_note = "dip add used" if dip_buy_done else f"dip -{dip_arm_pct:.1f}%->+{dip_rebound_buy_pct:.1f}%"
        return TradeAction(
            action="HOLD",
            state_before=state,
            state_after=state,
            price=ltp,
            reason=(
                f"Holding ({pnl_pct:+.2f}% vs bought Rs {avg_entry:.2f}, {age_note}); "
                f"+{profit_arm_pct:.1f}% arm / {dip_note}"
            ),
        )

    # ── STATE 2: UPRUN_TRAILING (Rules 1 & 2 + Hard +5% Floor) ────────
    if state == "UPRUN_TRAILING":
        if not avg_entry or qty <= 0:
            return TradeAction(
                action="STATE_UPDATE",
                state_before=state,
                state_after="IDLE_CASH",
                reason="Empty position in UPRUN_TRAILING; resetting to IDLE_CASH",
                updates={"state": "IDLE_CASH", "peak_price": None},
            )

        peak = max(float(symbol_record.get("peak_price") or ltp), ltp)
        drop_from_peak_pct = ((peak - ltp) / peak) * 100.0 if peak > 0 else 0.0
        arm_price = round(avg_entry * (1.0 + profit_arm_pct / 100.0), 2)

        hit_peak_trail = drop_from_peak_pct > trail_exit_drop_pct
        hit_arm_floor = sell_if_below_arm and (ltp < arm_price)

        if (hit_peak_trail or hit_arm_floor) and exit_window_ok:
            sell_price = round(ltp, 2)
            charges = estimate_cnc_charges("SELL", sell_price, qty, include_charges)
            proceeds = max(0.0, round(sell_price * qty - charges, 2))
            if hit_arm_floor and not hit_peak_trail:
                trigger_msg = (
                    f"+{profit_arm_pct:.2f}% Floor SELL (immediate): price Rs {sell_price:.2f} fell below "
                    f"arm floor Rs {arm_price:.2f} (bought Rs {avg_entry:.2f}, peak Rs {peak:.2f}, "
                    f"drop {drop_from_peak_pct:.2f}%). "
                )
            else:
                trigger_msg = (
                    f"Peak-trail SELL (Rule 1/2): dropped {drop_from_peak_pct:.2f}% "
                    f"(> {trail_exit_drop_pct:.2f}%) from peak Rs {peak:.2f} (bought Rs {avg_entry:.2f}). "
                )
            return TradeAction(
                action="SELL",
                side="SELL",
                quantity=qty,
                price=sell_price,
                state_before="UPRUN_TRAILING",
                state_after="DOWNRUN_WAITING",
                estimated_charges=charges,
                reason=(
                    f"{trigger_msg}"
                    f"Locked Rs {proceeds:,.2f} net proceeds -> waiting for negative rally & "
                    f"+{rebound_buy_pct:.2f}% rebound below Rs {sell_price:.2f}."
                ),
                updates={
                    "state": "DOWNRUN_WAITING",
                    "quantity": 0,
                    "peak_price": peak,
                    "sold_price": sell_price,
                    "proceeds_capital": proceeds,
                    "trough_price": sell_price,
                    "initial_cycle_qty": qty,
                    "dip_buy_done": False,
                    "dip_trough_price": None,
                    "rebuy_mode": "PEAK_TRAIL",
                },
            )

        updates = {"peak_price": peak} if peak > float(symbol_record.get("peak_price") or 0) else {}
        floor_note = f" | floor Rs {arm_price:.2f}" if sell_if_below_arm else ""
        return TradeAction(
            action="STATE_UPDATE" if updates else "HOLD",
            state_before="UPRUN_TRAILING",
            state_after="UPRUN_TRAILING",
            price=ltp,
            reason=(
                f"Upper-range HOLD (Rule 2): peak Rs {peak:.2f}, drop {drop_from_peak_pct:.2f}% "
                f"(<= {trail_exit_drop_pct:.2f}% exit trigger{floor_note})."
            ),
            updates=updates,
        )

    # ── STATE 3: DOWNRUN_WAITING (Rule 3 OR Rule B Dual-OR Re-Buy) ────
    if state == "DOWNRUN_WAITING":
        sold_price = float(symbol_record.get("sold_price") or ltp)
        proceeds_capital = float(symbol_record.get("proceeds_capital") or 0.0)
        trough = min(float(symbol_record.get("trough_price") or ltp), ltp)
        rebound_pct = ((ltp - trough) / trough) * 100.0 if trough > 0 else 0.0
        trough_updated = trough < float(symbol_record.get("trough_price") or float("inf"))
        rebuy_mode = symbol_record.get("rebuy_mode") or "PEAK_TRAIL"

        if rebuy_mode == "MORNING_SELLOFF":
            # Rule B: OR Gate 1 (resurge STRICTLY > +2% AND below sold price)
            #      OR Gate 2 (<= sold_price - max(Rs 5, round-trip charges + buffer) when charge-safe enabled)
            cond_rebound = (rebound_pct > morning_rebuy_rebound_pct) and (ltp < sold_price)
            eff_discount = charge_safe_rebuy_discount(
                sold_price=sold_price,
                qty=int(symbol_record.get("initial_cycle_qty") or 1),
                base_inr_discount=morning_rebuy_inr_discount,
                charge_safe=bool(cfg.get("morning_rebuy_charge_safe", True)),
                min_discount_pct=float(cfg.get("morning_rebuy_min_discount_pct", 0.4)),
                include_charges=include_charges,
            )
            discount_target = round(sold_price - eff_discount, 2)
            cond_discount = ltp <= discount_target
            gate_ind = True
            if cfg.get("require_indicator_confirm_rebuy", False):
                gate_ind = conviction >= int(cfg.get("min_conviction_to_buy", 35))

            if (cond_rebound or cond_discount) and gate_ind and proceeds_capital > 0:
                buy_price = round(ltp, 2)
                buy_qty = _max_shares_for_proceeds(proceeds_capital, buy_price, include_charges)
                if buy_qty <= 0:
                    return TradeAction(
                        action="HOLD",
                        state_before=state,
                        state_after=state,
                        price=ltp,
                        reason=f"Morning rebuy ready, but proceeds Rs {proceeds_capital:,.2f} < 1 share @ Rs {buy_price:.2f}.",
                    )
                charges = estimate_cnc_charges("BUY", buy_price, buy_qty, include_charges)
                why = (
                    f"resurged +{rebound_pct:.2f}% (> +{morning_rebuy_rebound_pct:.1f}%) from trough Rs {trough:.2f} below sold Rs {sold_price:.2f}"
                    if cond_rebound
                    else f"hit charge-safe discount Rs {eff_discount:.2f} below sold Rs {sold_price:.2f} (target <= Rs {discount_target:.2f})"
                )
                return TradeAction(
                    action="BUY",
                    side="BUY",
                    quantity=buy_qty,
                    price=buy_price,
                    state_before="DOWNRUN_WAITING",
                    state_after="HOLDING",
                    is_rebuy=True,
                    is_morning_rebuy=True,
                    estimated_charges=charges,
                    reason=(
                        f"Morning Sell-Off REBUY (Rule B): {why}. "
                        f"Buying MAX {buy_qty} sh @ Rs {buy_price:.2f} using sell proceeds Rs {proceeds_capital:,.2f}!"
                    ),
                    updates={
                        "state": "HOLDING",
                        "avg_entry_price": buy_price,
                        "last_buy_price": buy_price,
                        "bought_date": today_str,
                        "quantity": buy_qty,
                        "peak_price": None,
                        "trough_price": trough,
                        "dip_buy_done": False,
                        "dip_trough_price": None,
                        "rebuy_mode": None,
                    },
                )

            return TradeAction(
                action="STATE_UPDATE" if trough_updated else "HOLD",
                state_before="DOWNRUN_WAITING",
                state_after="DOWNRUN_WAITING",
                price=ltp,
                reason=(
                    f"Waiting Rule B rebuy: trough Rs {trough:.2f}, rebound {rebound_pct:+.2f}%/>+{morning_rebuy_rebound_pct:.1f}% "
                    f"(< Rs {sold_price:.2f}) OR <= Rs {discount_target:.2f} (-Rs {eff_discount:.2f})."
                ),
                updates={"trough_price": trough} if trough_updated else {},
            )

        # Standard Rule 3 (after Peak-Trail exit)
        gate_rebound = rebound_pct >= rebound_buy_pct
        gate_lower = (ltp < sold_price) if require_lower else True
        if gate_lower and require_net_profit and sold_price > 0:
            gate_lower = ltp < sold_price * 0.9975
        gate_ind = True
        if cfg.get("require_indicator_confirm_rebuy", False):
            gate_ind = conviction >= int(cfg.get("min_conviction_to_buy", 35))

        if gate_rebound and gate_lower and gate_ind and proceeds_capital > 0:
            buy_price = round(ltp, 2)
            buy_qty = _max_shares_for_proceeds(proceeds_capital, buy_price, include_charges)
            if buy_qty <= 0:
                return TradeAction(
                    action="HOLD",
                    state_before=state,
                    state_after=state,
                    price=ltp,
                    reason=(
                        f"Rebuy signal ready (+{rebound_pct:.2f}% from Rs {trough:.2f}), "
                        f"but proceeds Rs {proceeds_capital:,.2f} < 1 share @ Rs {ltp:.2f}."
                    ),
                )
            charges = estimate_cnc_charges("BUY", buy_price, buy_qty, include_charges)
            return TradeAction(
                action="BUY",
                side="BUY",
                quantity=buy_qty,
                price=buy_price,
                state_before="DOWNRUN_WAITING",
                state_after="HOLDING",
                is_rebuy=True,
                estimated_charges=charges,
                reason=(
                    f"Rebuy Compounding (Rule 3): +{rebound_pct:.2f}% rally from trough Rs {trough:.2f} "
                    f"AND Rs {buy_price:.2f} < sold Rs {sold_price:.2f}. "
                    f"Reinvesting proceeds Rs {proceeds_capital:,.2f} into MAX {buy_qty} shares!"
                ),
                updates={
                    "state": "HOLDING",
                    "avg_entry_price": buy_price,
                    "last_buy_price": buy_price,
                    "bought_date": today_str,
                    "quantity": buy_qty,
                    "peak_price": None,
                    "trough_price": trough,
                    "dip_buy_done": False,
                    "dip_trough_price": None,
                    "rebuy_mode": None,
                },
            )

        reason_parts = [f"trough Rs {trough:.2f}", f"rebound {rebound_pct:+.2f}%/{rebound_buy_pct:.2f}%"]
        if require_lower and ltp >= sold_price:
            reason_parts.append(f"BLOCKED: LTP Rs {ltp:.2f} >= sold Rs {sold_price:.2f}")
        elif not gate_ind:
            reason_parts.append(f"waiting indicator score {conviction}/{cfg.get('min_conviction_to_buy', 35)}")
        return TradeAction(
            action="STATE_UPDATE" if trough_updated else "HOLD",
            state_before="DOWNRUN_WAITING",
            state_after="DOWNRUN_WAITING",
            price=ltp,
            reason=f"Waiting for downrun end (Rule 3): {', '.join(reason_parts)}.",
            updates={"trough_price": trough} if trough_updated else {},
        )

    # ── STATE 4: IDLE_CASH (Rule A — wait for dip to cross -4%, DO NOT buy yet!) ──
    if state == "IDLE_CASH":
        ref_price = _reference_price(symbol_record, cfg)
        if ref_price <= 0:
            return TradeAction(action="HOLD", state_before=state, state_after=state, reason="Invalid reference price")

        dip_pct = ((ref_price - ltp) / ref_price) * 100.0
        if dip_pct >= dip_arm_pct:
            return TradeAction(
                action="STATE_UPDATE",
                state_before="IDLE_CASH",
                state_after="DIP_TRAILING",
                price=ltp,
                reason=(
                    f"Dip Armed (Rule A): crossed -{dip_pct:.2f}% (<= -{dip_arm_pct:.1f}%) below Rs {ref_price:.2f}. "
                    f"Tracking trough Rs {ltp:.2f} — will buy ONLY after uprally > +{dip_rebound_buy_pct:.1f}% "
                    f"between {dip_win_start}–{dip_win_end} IST."
                ),
                updates={"state": "DIP_TRAILING", "dip_trough_price": ltp},
            )

        return TradeAction(
            action="HOLD",
            state_before=state,
            state_after=state,
            price=ltp,
            reason=f"Watching -{dip_arm_pct:.1f}% dip arm below anchor Rs {ref_price:.2f} (currently {-dip_pct:+.2f}%)",
        )

    # ── STATE 5: DIP_TRAILING (Rule A — buy ONLY after > +2% uprally, 09:00–10:00 AM IST) ──
    if state == "DIP_TRAILING":
        trough = min(float(symbol_record.get("dip_trough_price") or ltp), ltp)
        rebound_pct = ((ltp - trough) / trough) * 100.0 if trough > 0 else 0.0
        trough_upd = trough < float(symbol_record.get("dip_trough_price") or float("inf"))

        if rebound_pct > dip_rebound_buy_pct:
            if not dip_window_ok:
                return TradeAction(
                    action="STATE_UPDATE" if trough_upd else "HOLD",
                    state_before="DIP_TRAILING",
                    state_after="DIP_TRAILING",
                    price=ltp,
                    reason=(
                        f"Uprally +{rebound_pct:.2f}% ready, BLOCKED outside {dip_win_start}–{dip_win_end} IST window."
                    ),
                    updates={"dip_trough_price": trough} if trough_upd else {},
                )
            if open_positions_count >= int(cfg.get("max_open_positions", 8)):
                return TradeAction(
                    action="HOLD",
                    state_before=state,
                    state_after=state,
                    price=ltp,
                    reason="Dip rebound ready, but max open positions cap reached.",
                )
            if cfg.get("require_indicator_confirm_dip", False) and conviction < int(cfg.get("min_conviction_to_buy", 35)):
                return TradeAction(
                    action="HOLD",
                    state_before=state,
                    state_after=state,
                    price=ltp,
                    reason=f"Dip rebound ready, waiting indicator score ({conviction} < {cfg.get('min_conviction_to_buy', 35)}).",
                )

            base_cap = float(cfg.get("base_order_capital", 25000.0))
            max_cap = float(cfg.get("max_capital_per_stock", 60000.0))
            target_cap = base_cap * sizing_mult if cfg.get("use_conviction_sizing", True) else base_cap
            alloc_cap = min(target_cap, max_cap, max(available_cash, 0.0))
            buy_price = round(ltp, 2)
            buy_qty = _max_shares_for_proceeds(alloc_cap, buy_price, include_charges)
            if buy_qty <= 0:
                return TradeAction(
                    action="HOLD",
                    state_before=state,
                    state_after=state,
                    price=ltp,
                    reason=f"Dip rebound ready, insufficient cash (Rs {alloc_cap:,.2f} < Rs {buy_price:.2f}).",
                )
            charges = estimate_cnc_charges("BUY", buy_price, buy_qty, include_charges)
            return TradeAction(
                action="BUY",
                side="BUY",
                quantity=buy_qty,
                price=buy_price,
                state_before="DIP_TRAILING",
                state_after="HOLDING",
                estimated_charges=charges,
                reason=(
                    f"Dip-Rebound BUY (Rule A): crossed -{dip_arm_pct:.1f}% then uprally +{rebound_pct:.2f}% "
                    f"(> +{dip_rebound_buy_pct:.1f}%) from trough Rs {trough:.2f} in {dip_win_start}–{dip_win_end} IST. "
                    f"Conviction {conviction}/100 ({sizing_mult:.2f}x) -> {buy_qty} sh @ Rs {buy_price:.2f}."
                ),
                updates={
                    "state": "HOLDING",
                    "avg_entry_price": buy_price,
                    "last_buy_price": buy_price,
                    "bought_date": today_str,
                    "quantity": buy_qty,
                    "initial_cycle_qty": buy_qty,
                    "peak_price": None,
                    "sold_price": None,
                    "trough_price": None,
                    "dip_buy_done": False,
                    "dip_trough_price": None,
                    "rebuy_mode": None,
                },
            )

        return TradeAction(
            action="STATE_UPDATE" if trough_upd else "HOLD",
            state_before="DIP_TRAILING",
            state_after="DIP_TRAILING",
            price=ltp,
            reason=(
                f"Tracking dip bottom (Rule A): trough Rs {trough:.2f}, rebound {rebound_pct:+.2f}% / >+{dip_rebound_buy_pct:.1f}% needed "
                f"({dip_win_start}–{dip_win_end} IST)."
            ),
            updates={"dip_trough_price": trough} if trough_upd else {},
        )

    # ── STATE 6: STOPPED_COOLDOWN ─────────────────────────────────────
    return TradeAction(
        action="HOLD",
        state_before=state,
        state_after=state,
        price=ltp,
        reason="Emergency SL cooldown — review chart and click Re-arm to resume trading.",
    )
