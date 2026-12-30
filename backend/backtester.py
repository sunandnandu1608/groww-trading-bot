from __future__ import annotations

import math
import random
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List, Optional

from backend.config import estimate_cnc_charges
from backend.indicators import analyze_indicators
from backend.strategy import evaluate_symbol
from backend.validation import sanitize_stored_rules

BARS_PER_DAY = 75  # 5-minute bars, 09:15-15:30


def _next_weekday(d: date) -> date:
    d += timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def generate_synthetic_swing_path(start_price: float = 1000.0, steps: int = 240,
                                  seed: int = 7, regime: str = "volatile_cycles") -> List[Dict[str, Any]]:
    """Synthetic weekday 5-min candles with timestamps. Sanity check only —
    not evidence about real-market performance."""
    rng = random.Random(seed)
    candles: List[Dict[str, Any]] = []
    price = start_price
    day = date(2026, 1, 5)  # Monday
    for i in range(steps):
        bar_in_day = i % BARS_PER_DAY
        if i and bar_in_day == 0:
            day = _next_weekday(day)
        if regime == "volatile_cycles":
            pct = math.sin(i / 14.0) * 0.011 + math.sin(i / 5.5) * 0.004 + rng.gauss(0.0, 0.0055)
        elif regime == "strong_uptrend":
            pct = math.sin(i / 16.0) * 0.009 + 0.0022 + rng.gauss(0.0, 0.005)
        elif regime == "choppy_hover":
            pct = math.sin(i / 7.0) * 0.0045 + (0.003 if i < 25 else 0.0) + rng.gauss(0.0, 0.003)
        else:
            pct = (-0.0045 if i < steps * 0.45 else 0.0055) + rng.gauss(0.0, 0.0065)
        nxt = max(10.0, round(price * (1.0 + pct), 2))
        minutes = 9 * 60 + 15 + bar_in_day * 5
        ts = datetime.combine(day, time(minutes // 60, minutes % 60))
        candles.append({"t": i, "date": day.isoformat(), "timestamp": ts.isoformat(),
                        "open": round(price, 2),
                        "high": round(max(price, nxt) * (1.0 + rng.uniform(0.001, 0.004)), 2),
                        "low": round(min(price, nxt) * (1.0 - rng.uniform(0.001, 0.004)), 2),
                        "close": nxt, "volume": round(rng.uniform(10000, 42000), 0)})
        price = nxt
    return candles


def run_backtest(symbol: str, rules: Dict[str, Any], initial_capital: float = 100000.0,
                 start_price: float = 1200.0, steps: int = 240, seed: int = 7,
                 regime: str = "volatile_cycles", start_invested: bool = True,
                 candles: Optional[List[Dict[str, Any]]] = None,
                 data_source: str = "synthetic", slippage_bps: float = 5.0) -> Dict[str, Any]:
    """Replay production rules with next-bar fills, slippage, charges and caps.
    Signals use bar close; fills happen at next bar open +/- slippage.
    Intrabar high/low are not used for triggers (close-signal only)."""
    series = candles if candles else generate_synthetic_swing_path(start_price, steps, seed, regime)
    if candles:
        start_price = float(series[0]["close"])
    return _execute(symbol, rules, series, initial_capital, start_price,
                    regime if not candles else "groww_historical", start_invested,
                    data_source if candles else "synthetic", slippage_bps)


def _candle_dt(bar: Dict[str, Any], idx: int) -> tuple[datetime, bool]:
    ts = bar.get("timestamp") or bar.get("date")
    if isinstance(ts, str) and len(ts) >= 10:
        try:
            dt = datetime.fromisoformat(ts)
            if len(ts) == 10:
                bar_in_day = idx % BARS_PER_DAY
                minutes = 9 * 60 + 15 + bar_in_day * 5
                dt = dt.replace(hour=minutes // 60, minute=minutes % 60)
            return dt, False
        except Exception:
            pass
    # Assumed calendar: weekdays, 75 bars/day from a Monday.
    day = date(2026, 1, 5)
    for _ in range(idx // BARS_PER_DAY):
        day = _next_weekday(day)
    minutes = 9 * 60 + 15 + (idx % BARS_PER_DAY) * 5
    return datetime.combine(day, time(minutes // 60, minutes % 60)), True


def _execute(symbol, rules, candles, initial_capital, start_price, regime,
             start_invested, data_source, slippage_bps) -> Dict[str, Any]:
    cfg = sanitize_stored_rules(rules)
    max_cap = float(cfg["max_capital_per_stock"])
    cash = float(initial_capital)
    qty = 0
    avg_entry = None
    first_dt, calendar_assumed = _candle_dt(candles[0], 0) if candles else (datetime(2026, 1, 5, 9, 15), True)
    first_day = first_dt.strftime("%Y-%m-%d")
    if start_invested:
        # Existing holding (not a new base-capital buy), capped at Rs60k/stock.
        alloc = min(initial_capital * 0.9, max_cap)
        qty = int(math.floor(alloc / start_price))
        while qty > 0 and qty * start_price + estimate_cnc_charges("BUY", start_price, qty, True) > alloc:
            qty -= 1
        if qty > 0:
            cash -= qty * start_price + estimate_cnc_charges("BUY", start_price, qty, True)
            avg_entry = start_price
    rec: Dict[str, Any] = {
        "symbol": symbol.upper(), "enabled": True,
        "state": "HOLDING" if qty else "IDLE_CASH", "avg_entry_price": avg_entry,
        "cost_basis_price": avg_entry, "quantity": qty, "initial_cycle_qty": qty,
        "prev_close": start_price, "prev_close_date": None,
        "morning_open": start_price, "morning_open_date": first_day,
        "swing_high": start_price, "swing_high_date": first_day,
        "anchor_buy_price": start_price, "anchor_date": first_day, "anchor_source": "MANUAL",
        "last_buy_price": avg_entry, "bought_date": first_day if qty else None,
        "dip_buy_done": False, "dip_buy_done_date": None, "ltp": start_price,
        "peak_price": None, "arm_date": None, "sold_price": None, "sold_date": None,
        "proceeds_capital": 0.0, "trough_price": None, "dip_trough_price": None,
        "dip_arm_date": None, "rebuy_mode": None, "rule_overrides": {},
        "tranches": ([{"qty": qty, "price": start_price, "bought_date": first_day,
                       "source": "START_INVESTED"}] if qty else []),
    }
    trades, equity_curve = [], []
    peak_equity, max_dd, total_charges = initial_capital, 0.0, 0.0
    cycles, extra_total, pending_sold_qty = 0, 0, 0
    winning_sells, total_sells = 0, 0
    orders_by_day: Dict[str, int] = {}
    daily_pnl_by_day: Dict[str, float] = {}
    pending = None  # (action, signal_idx)
    current_day = first_day
    prev_day_close = start_price

    for i, bar in enumerate(candles):
        dt, assumed = _candle_dt(bar, i)
        calendar_assumed = calendar_assumed or assumed
        day = dt.strftime("%Y-%m-%d")
        if day != current_day:
            rec["prev_close"] = prev_day_close
            rec["prev_close_date"] = current_day
            rec["morning_open"] = float(bar["open"])
            rec["morning_open_date"] = day
            rec["swing_high"] = float(bar["high"])
            rec["swing_high_date"] = day
            rec["dip_buy_done"] = False
            current_day = day
        # Fill pending signal at this bar's open +/- slippage.
        if pending is not None:
            act, _sig_i = pending
            pending = None
            slip = slippage_bps / 10000.0
            fill = round(float(bar["open"]) * (1 + slip if act.action == "BUY" else 1 - slip), 2)
            orders_today = orders_by_day.get(day, 0)
            loss_kill = daily_pnl_by_day.get(day, 0.0) <= -initial_capital * float(cfg["daily_loss_kill_pct"]) / 100.0
            cancelled = None
            if orders_today >= int(cfg["max_daily_orders"]) and act.action == "BUY":
                cancelled = "daily order cap"
            elif act.action == "BUY" and loss_kill:
                cancelled = "daily loss kill"
            elif act.action == "SELL" and act.quantity > int(rec["quantity"]):
                cancelled = "qty exceeds holding"
            elif act.action == "BUY":
                cost = fill * act.quantity + estimate_cnc_charges("BUY", fill, act.quantity, True)
                invested = float(rec.get("avg_entry_price") or 0) * int(rec["quantity"]) if act.is_dip_add else 0.0
                if cost > cash + 1e-6:
                    cancelled = "insufficient cash at fill"
                elif invested + fill * act.quantity > max_cap + 1e-6:
                    cancelled = "Rs60k cap at fill"
            if cancelled:
                trades.append({"t": i, "side": "CANCELLED", "price": fill, "qty": act.quantity,
                               "reason": f"{act.action} cancelled at fill: {cancelled}",
                               "charges": 0.0, "net_value": 0.0})
            elif act.action == "SELL":
                charges = estimate_cnc_charges("SELL", fill, act.quantity, True)
                net = round(fill * act.quantity - charges, 2)
                cash += net
                total_charges += charges
                total_sells += 1
                cost_basis = float(rec.get("cost_basis_price") or rec.get("avg_entry_price") or fill)
                if net > cost_basis * act.quantity:
                    winning_sells += 1
                daily_pnl_by_day[day] = daily_pnl_by_day.get(day, 0.0) + (net - cost_basis * act.quantity)
                pending_sold_qty = act.quantity
                orders_by_day[day] = orders_today + 1
                trades.append({"t": i, "side": "SELL", "price": fill, "qty": act.quantity,
                               "reason": act.reason, "charges": charges, "net_value": net,
                               "is_emergency_sl": act.is_emergency_sl})
                rec.update(act.updates)
                rec["sold_price"] = fill if act.state_after == "DOWNRUN_WAITING" else None
                rec["proceeds_capital"] = net if act.state_after == "DOWNRUN_WAITING" else 0.0
                rec["quantity"] = 0
                rec["tranches"] = []
            else:  # BUY fill
                charges = estimate_cnc_charges("BUY", fill, act.quantity, True)
                cost = round(fill * act.quantity + charges, 2)
                cash -= cost
                total_charges += charges
                orders_by_day[day] = orders_today + 1
                extra = 0
                if act.is_rebuy and pending_sold_qty:
                    extra = act.quantity - pending_sold_qty
                    extra_total += extra
                    cycles += 1
                    pending_sold_qty = 0
                trades.append({"t": i, "side": "REBUY" if act.is_rebuy else
                               ("DIP_ADD" if act.is_dip_add else "BUY"),
                               "price": fill, "qty": act.quantity, "extra_shares": extra,
                               "reason": act.reason, "charges": charges, "net_value": cost})
                held = int(rec["quantity"]) if act.is_dip_add else 0
                rec.update(act.updates)
                rec["quantity"] = held + act.quantity
                rec["avg_entry_price"] = rec["avg_entry_price"] if act.is_dip_add else fill
                rec["cost_basis_price"] = fill if not act.is_dip_add else rec.get("cost_basis_price")
                rec["bought_date"] = rec.get("bought_date") if act.is_dip_add else day
                rec["proceeds_capital"] = 0.0
        ltp = float(bar["close"])
        rec["ltp"] = ltp
        rec["swing_high"] = max(float(rec["swing_high"] or ltp), ltp)
        ind = analyze_indicators(candles[max(0, i - 80): i + 1])
        act = evaluate_symbol(
            symbol_record=rec, ltp=ltp, global_rules=cfg, indicators=ind,
            available_cash=cash, open_positions_count=1 if rec["quantity"] else 0,
            bypass_time_window=False, today_date=day, eval_dt=dt,
            is_trading_day_flag=dt.weekday() < 5,
            daily_orders_remaining=max(0, int(cfg["max_daily_orders"]) - orders_by_day.get(day, 0)),
            daily_loss_kill_active=daily_pnl_by_day.get(day, 0.0) <=
            -initial_capital * float(cfg["daily_loss_kill_pct"]) / 100.0)
        if act.action in ("BUY", "SELL") and act.quantity > 0:
            pending = (act, i)  # fills next bar; expires unfilled at series end
        elif act.updates:
            rec.update(act.updates)
        prev_day_close = ltp
        equity = round(cash + int(rec["quantity"]) * ltp, 2)
        peak_equity = max(peak_equity, equity)
        if peak_equity > 0:
            max_dd = max(max_dd, (peak_equity - equity) / peak_equity * 100.0)
        equity_curve.append({"t": i, "price": ltp, "equity": equity, "state": rec["state"]})

    final_close = float(candles[-1]["close"]) if candles else start_price
    final_equity = equity_curve[-1]["equity"] if equity_curve else initial_capital
    end_qty = int(rec["quantity"])
    liq_charges = estimate_cnc_charges("SELL", final_close, end_qty, True) if end_qty else 0.0
    final_liquidated = round(final_equity - liq_charges, 2)
    # Benchmark: same starting allocation/charges as strategy start.
    bh_qty = qty if start_invested else int(math.floor(min(initial_capital * 0.9, max_cap) / start_price))
    bh_cash = initial_capital - bh_qty * start_price - estimate_cnc_charges("BUY", start_price, bh_qty, True)
    bh_equity = round(bh_cash + bh_qty * final_close, 2)
    bh_liquidated = round(bh_equity - (estimate_cnc_charges("SELL", final_close, bh_qty, True) if bh_qty else 0), 2)
    return {
        "symbol": symbol.upper(), "regime": regime, "data_source": data_source,
        "data_label": ("synthetic — sanity check only" if data_source == "synthetic"
                       else "historical candles, next-bar fills"),
        "calendar_assumed": calendar_assumed, "slippage_bps": slippage_bps,
        "bars_count": len(candles), "initial_capital": round(initial_capital, 2),
        "final_equity": round(final_equity, 2), "final_equity_liquidated": final_liquidated,
        "return_pct": round((final_liquidated - initial_capital) / initial_capital * 100.0, 2),
        "buy_hold_return_pct": round((bh_liquidated - initial_capital) / initial_capital * 100.0, 2),
        "max_drawdown_pct": round(max_dd, 2), "cycles_completed": cycles,
        "extra_shares_compounded": extra_total, "total_trades": len(trades),
        "win_rate_pct": round(winning_sells / total_sells * 100.0, 1) if total_sells else 0.0,
        "total_charges": round(total_charges, 2), "ending_state": rec["state"],
        "ending_shares": end_qty, "trades": trades, "equity_curve": equity_curve,
    }
