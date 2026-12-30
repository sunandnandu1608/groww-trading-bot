from __future__ import annotations

import math
import random
from typing import Any, Dict, List

from backend.config import estimate_cnc_charges
from backend.indicators import analyze_indicators
from backend.strategy import evaluate_symbol


def generate_synthetic_swing_path(
    start_price: float = 1000.0,
    steps: int = 240,
    seed: int = 7,
    regime: str = "volatile_cycles",
) -> List[Dict[str, float]]:
    """
    Generate realistic NSE swing candle path containing morning rallies, upper-range hovers,
    pullbacks, and recoveries to stress-test the exact state machine.
    """
    rng = random.Random(seed)
    candles: List[Dict[str, float]] = []
    price = start_price
    for i in range(steps):
        if regime == "volatile_cycles":
            wave = math.sin(i / 14.0) * 0.011 + math.sin(i / 5.5) * 0.004
            noise = rng.gauss(0.0, 0.0055)
            pct = wave + noise
        elif regime == "strong_uptrend":
            wave = math.sin(i / 16.0) * 0.009 + 0.0022
            noise = rng.gauss(0.0, 0.005)
            pct = wave + noise
        elif regime == "choppy_hover":
            wave = math.sin(i / 7.0) * 0.0045 + (0.003 if i < 25 else 0.0)
            noise = rng.gauss(0.0, 0.003)
            pct = wave + noise
        else:  # drawdown_recovery
            wave = -0.0045 if i < steps * 0.45 else 0.0055
            noise = rng.gauss(0.0, 0.0065)
            pct = wave + noise

        nxt = max(10.0, round(price * (1.0 + pct), 2))
        high = round(max(price, nxt) * (1.0 + rng.uniform(0.001, 0.004)), 2)
        low = round(min(price, nxt) * (1.0 - rng.uniform(0.001, 0.004)), 2)
        vol = round(rng.uniform(10000, 42000), 0)
        candles.append({"t": i, "open": round(price, 2), "high": high, "low": low, "close": nxt, "volume": vol})
        price = nxt
    return candles


def run_backtest(
    symbol: str,
    rules: Dict[str, Any],
    initial_capital: float = 100000.0,
    start_price: float = 1200.0,
    steps: int = 240,
    seed: int = 7,
    regime: str = "volatile_cycles",
    start_invested: bool = True,
    candles: List[Dict[str, float]] | None = None,
    data_source: str = "synthetic",
) -> Dict[str, Any]:
    """Replay the EXACT production strategy state machine across real or synthetic candles."""
    series = candles if candles else generate_synthetic_swing_path(start_price, steps, seed, regime)
    if candles:
        start_price = float(series[0]["close"])
    return _execute_backtest_series(
        symbol=symbol,
        rules=rules,
        candles=series,
        initial_capital=initial_capital,
        start_price=start_price,
        regime=regime if not candles else "groww_historical",
        start_invested=start_invested,
        data_source=data_source if candles else "synthetic",
    )


def _execute_backtest_series(
    symbol: str,
    rules: Dict[str, Any],
    candles: List[Dict[str, float]],
    initial_capital: float,
    start_price: float,
    regime: str,
    start_invested: bool,
    data_source: str = "synthetic",
) -> Dict[str, Any]:
    include_charges = bool(rules.get("include_delivery_charges", True))

    cash = initial_capital
    qty = 0
    avg_entry = None
    if start_invested:
        unit_cost = start_price * (1.0012 if include_charges else 1.0)
        qty = int(math.floor(initial_capital * 0.9 / unit_cost))
        buy_cost = qty * start_price
        ch = estimate_cnc_charges("BUY", start_price, qty, include_charges)
        cash -= buy_cost + ch
        avg_entry = start_price

    rec: Dict[str, Any] = {
        "symbol": symbol.upper(),
        "enabled": True,
        "state": "HOLDING" if qty > 0 else "IDLE_CASH",
        "avg_entry_price": avg_entry,
        "quantity": qty,
        "initial_cycle_qty": qty,
        "prev_close": start_price,
        "morning_open": start_price,
        "swing_high": start_price,
        "anchor_buy_price": start_price,
        "last_buy_price": avg_entry,
        "dip_buy_done": False,
        "ltp": start_price,
        "peak_price": None,
        "sold_price": None,
        "proceeds_capital": 0.0,
        "trough_price": None,
        "rule_overrides": {},
    }

    trades: List[Dict[str, Any]] = []
    equity_curve: List[Dict[str, Any]] = []
    peak_equity = initial_capital
    max_dd_pct = 0.0
    total_charges = 0.0
    cycles_completed = 0
    extra_shares_total = 0
    pending_cycle_sold_qty = 0
    winning_sells = 0
    total_sells = 0

    bt_rules = dict(rules)
    bt_rules["require_same_day_move"] = False  # Synthetic bars share no calendar dates

    for i, bar in enumerate(candles):
        ltp = float(bar["close"])
        window = candles[max(0, i - 50): i + 1]
        ind = analyze_indicators(window)
        rec["ltp"] = ltp
        rec["swing_high"] = max(rec["swing_high"], ltp)

        act = evaluate_symbol(
            symbol_record=rec,
            ltp=ltp,
            global_rules=bt_rules,
            indicators=ind,
            available_cash=cash,
            open_positions_count=1 if rec["quantity"] > 0 else 0,
            bypass_time_window=True,
        )

        if act.action == "SELL" and act.quantity > 0:
            gross = act.price * act.quantity
            charges = act.estimated_charges
            net = gross - charges
            cash += net
            total_charges += charges
            total_sells += 1
            if rec.get("avg_entry_price") and act.price > float(rec["avg_entry_price"]):
                winning_sells += 1
            pending_cycle_sold_qty = act.quantity
            trades.append({
                "t": i,
                "side": "SELL",
                "price": act.price,
                "qty": act.quantity,
                "reason": act.reason,
                "charges": charges,
                "net_value": round(net, 2),
                "is_emergency_sl": act.is_emergency_sl,
            })
            rec.update(act.updates)

        elif act.action == "BUY" and act.quantity > 0:
            gross = act.price * act.quantity
            charges = act.estimated_charges
            total_cost = gross + charges
            if total_cost <= cash + 1e-6:
                cash -= total_cost
                total_charges += charges
                extra = 0
                if act.is_rebuy and pending_cycle_sold_qty > 0:
                    extra = act.quantity - pending_cycle_sold_qty
                    extra_shares_total += extra
                    cycles_completed += 1
                    pending_cycle_sold_qty = 0
                trades.append({
                    "t": i,
                    "side": "REBUY" if act.is_rebuy else ("DIP_ADD" if act.is_dip_add else "BUY"),
                    "price": act.price,
                    "qty": act.quantity,
                    "extra_shares": extra,
                    "reason": act.reason,
                    "charges": charges,
                    "net_value": round(total_cost, 2),
                })
                rec.update(act.updates)
        elif act.updates:
            rec.update(act.updates)

        equity = round(cash + rec["quantity"] * ltp, 2)
        if equity > peak_equity:
            peak_equity = equity
        dd = ((peak_equity - equity) / peak_equity) * 100.0 if peak_equity > 0 else 0.0
        if dd > max_dd_pct:
            max_dd_pct = dd
        equity_curve.append({
            "t": i,
            "price": ltp,
            "equity": equity,
            "state": rec["state"],
        })

    final_equity = equity_curve[-1]["equity"] if equity_curve else initial_capital
    bh_qty = int(math.floor(initial_capital / start_price))
    bh_equity = round((initial_capital - bh_qty * start_price) + bh_qty * candles[-1]["close"], 2)

    return {
        "symbol": symbol.upper(),
        "regime": regime,
        "data_source": data_source,
        "bars_count": len(candles),
        "initial_capital": round(initial_capital, 2),
        "final_equity": round(final_equity, 2),
        "return_pct": round(((final_equity - initial_capital) / initial_capital) * 100.0, 2),
        "buy_hold_return_pct": round(((bh_equity - initial_capital) / initial_capital) * 100.0, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "cycles_completed": cycles_completed,
        "extra_shares_compounded": extra_shares_total,
        "total_trades": len(trades),
        "win_rate_pct": round((winning_sells / total_sells) * 100.0, 1) if total_sells else 0.0,
        "total_charges": round(total_charges, 2),
        "ending_state": rec["state"],
        "ending_shares": rec["quantity"],
        "trades": trades,
        "equity_curve": equity_curve,
    }
