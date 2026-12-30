from __future__ import annotations

import math
from datetime import timedelta

from backend.backtester import run_backtest
from backend.config import DEFAULT_RULES, now_ist
from backend.rule_parser import parse_natural_rule
from backend.strategy import evaluate_symbol


def _today() -> str:
    return now_ist().strftime("%Y-%m-%d")


def _yesterday() -> str:
    return (now_ist() - timedelta(days=1)).strftime("%Y-%m-%d")


def _base_holding(avg_entry: float = 1000.0, qty: int = 20, prev_close: float = 1000.0) -> dict:
    return {
        "bought_date": "2020-01-01",  # old holding: bought date must not gate
        "morning_open_date": _today(),
        "prev_close_date": _yesterday(),
        "swing_high_date": _today(),
        "arm_date": _today(),
        "cost_basis_price": avg_entry,
        "symbol": "RELIANCE",
        "source": "PORTFOLIO",
        "enabled": True,
        "state": "HOLDING",
        "avg_entry_price": avg_entry,
        "last_buy_price": avg_entry,
        "quantity": qty,
        "initial_cycle_qty": qty,
        "prev_close": prev_close,
        "morning_open": avg_entry,
        "swing_high": avg_entry,
        "ltp": avg_entry,
        "peak_price": None,
        "arm_reference_price": None,
        "arm_floor_price": None,
        "arm_reference_type": None,
        "sold_price": None,
        "proceeds_capital": 0.0,
        "trough_price": None,
        "rule_overrides": {},
    }


IND = {"conviction_score": 60, "sizing_multiplier": 1.1}


def test_plus5_day_change_vs_prev_close_arms_old_holding():
    # Bought long ago at 800; prev close 1000, open 1010, ltp 1051 = +5.1% vs
    # prev close (only +4.06% vs open) -> arms via PREV_CLOSE, floor 1050.
    sym = _base_holding(avg_entry=800.0, qty=20, prev_close=1000.0)
    sym["morning_open"] = 1010.0
    act = evaluate_symbol(sym, 1051.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="11:00")
    assert act.action == "STATE_UPDATE"
    assert act.state_after == "UPRUN_TRAILING"
    assert act.updates["arm_reference_type"] == "PREV_CLOSE"
    assert act.updates["arm_floor_price"] == 1050.0
    assert act.auto_execute is False


def test_plus5_day_change_vs_open_arms_old_holding():
    # Prev close 1040, open 1000, ltp 1051 = +5.1% vs open (+1.06% vs prev
    # close) -> arms via MORNING_OPEN, floor 1050. Avg entry irrelevant.
    sym = _base_holding(avg_entry=1000.0, qty=20, prev_close=1040.0)
    sym["morning_open"] = 1000.0
    act = evaluate_symbol(sym, 1051.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="11:00")
    assert act.state_after == "UPRUN_TRAILING"
    assert act.updates["arm_reference_type"] == "MORNING_OPEN"
    assert act.updates["arm_floor_price"] == 1050.0


def test_plus5_no_arm_on_missing_or_stale_reference():
    sym = _base_holding(avg_entry=800.0, qty=20, prev_close=1000.0)
    sym["prev_close_date"] = None
    sym["morning_open_date"] = None
    act = evaluate_symbol(sym, 1200.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="11:00")
    assert act.action == "HOLD" and act.state_after == "HOLDING"
    assert act.blocked_code == "DATA_INVALID"
    # Stale open (yesterday) + fresh prev close below +5%: no arm.
    sym["prev_close_date"] = _yesterday()
    sym["morning_open"] = 1000.0
    sym["morning_open_date"] = _yesterday()
    act = evaluate_symbol(sym, 1040.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="11:00")
    assert act.action == "HOLD" and act.state_after == "HOLDING"


def test_no_dip_buy_owned_or_watchlist():
    # Owned stock down -6% vs avg entry but only -1% vs open: no dip-add buy,
    # no fall sell (needs -2% vs open). Just HOLD.
    sym = _base_holding(avg_entry=1000.0, qty=20, prev_close=950.0)
    sym["morning_open"] = 950.0
    act = evaluate_symbol(sym, 940.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="09:30")
    assert act.action == "HOLD"
    # Watchlist stock crashing: alert only, never BUY/SELL/approval.
    watch = _base_holding(avg_entry=1000.0, qty=0, prev_close=1000.0)
    watch.update({"source": "WATCHLIST", "state": "IDLE_CASH", "avg_entry_price": None})
    for price in (900.0, 940.0, 1100.0):
        act = evaluate_symbol(watch, price, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="09:30")
        assert act.action == "HOLD" and act.blocked_code == "WATCHLIST_ONLY"
        assert "Watchlist update only" in act.reason
    # Scanner source likewise, even with a quantity recorded.
    scan = _base_holding(avg_entry=1000.0, qty=10, prev_close=1000.0)
    scan["source"] = "SCANNER"
    act = evaluate_symbol(scan, 970.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="09:30")
    assert act.action == "HOLD" and act.blocked_code == "WATCHLIST_ONLY"


def test_peak_trail_hover_and_over_2pct_drop_sells_with_approval():
    sym = _base_holding(avg_entry=800.0, qty=20, prev_close=1000.0)
    sym.update({"state": "UPRUN_TRAILING", "peak_price": 1080.0,
                "arm_reference_price": 1000.0, "arm_floor_price": 1050.0,
                "arm_reference_type": "PREV_CLOSE", "morning_open": 1000.0})
    # Exact 2.00% drop from peak, above floor -> HOLD (strictly >2% needed).
    act = evaluate_symbol(sym, 1058.40, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="09:30")
    assert act.action == "HOLD"
    # New peak updates.
    act = evaluate_symbol(sym, 1100.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="09:35")
    assert act.action == "STATE_UPDATE" and act.updates["peak_price"] == 1100.0
    sym.update(act.updates)
    # >2% drop from peak 1100 -> SELL 100%, approval (not auto, even morning).
    act = evaluate_symbol(sym, 1076.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="09:40")
    assert act.action == "SELL" and act.quantity == 20
    assert act.state_after == "DOWNRUN_WAITING"
    assert act.updates["rebuy_mode"] == "PEAK_TRAIL"
    assert act.auto_execute is False


def test_peak_trail_floor_sell_below_arming_floor():
    sym = _base_holding(avg_entry=800.0, qty=25, prev_close=1000.0)
    sym.update({"state": "UPRUN_TRAILING", "peak_price": 1060.0,
                "arm_reference_price": 1000.0, "arm_floor_price": 1050.0,
                "arm_reference_type": "PREV_CLOSE", "morning_open": 1000.0})
    act = evaluate_symbol(sym, 1050.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="11:00")
    assert act.action == "HOLD"
    act = evaluate_symbol(sym, 1049.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="11:05")
    assert act.action == "SELL" and "Floor SELL" in act.reason
    assert act.auto_execute is False


def test_peak_trail_rebuy_requires_rebound_and_below_sold():
    sym = _base_holding(avg_entry=1000.0, qty=0)
    sym.update({"state": "DOWNRUN_WAITING", "rebuy_mode": "PEAK_TRAIL",
                "sold_price": 1076.0, "sold_date": _today(),
                "proceeds_capital": 21470.0, "trough_price": 1070.0})
    # Rebound but >= sold price -> blocked.
    act = evaluate_symbol(sym, 1087.12, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="11:00")
    assert act.action == "HOLD" and "BLOCKED" in act.reason
    act = evaluate_symbol(sym, 1020.0, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="11:05")
    assert act.action == "STATE_UPDATE" and act.updates["trough_price"] == 1020.0
    sym.update(act.updates)
    act = evaluate_symbol(sym, 1032.24, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="11:10")
    assert act.action == "HOLD"  # +1.2% < 1.5%
    act = evaluate_symbol(sym, 1036.32, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="11:15")
    assert act.action == "BUY" and act.is_rebuy and act.auto_execute is False
    assert act.quantity == 20


def test_emergency_sl_from_avg_entry_approval_even_morning():
    sym = _base_holding(avg_entry=1000.0, qty=20, prev_close=1000.0)
    sym["morning_open"] = 1000.0
    act = evaluate_symbol(sym, 895.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="09:30")
    assert act.action == "SELL" and act.is_emergency_sl
    assert act.state_after == "STOPPED_COOLDOWN"
    assert act.auto_execute is False


def test_fall_sell_auto_morning_approval_after_10():
    sym = _base_holding(avg_entry=500.0, qty=20, prev_close=500.0)
    sym["morning_open"] = 500.0
    # -2.2% vs open at 09:25 -> SELL auto, no approval.
    act = evaluate_symbol(sym, 489.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="09:25")
    assert act.action == "SELL" and act.is_fall_sell and act.auto_execute is True
    assert act.quantity == 20 and act.state_after == "DOWNRUN_WAITING"
    assert act.updates["rebuy_mode"] == "FALL_SELLOFF"
    # Same fall at 10:15 -> SELL but approval required.
    act = evaluate_symbol(sym, 489.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="10:15")
    assert act.action == "SELL" and act.is_fall_sell and act.auto_execute is False
    # Exactly 10:00 -> approval. 09:59 -> auto. Before open / after close: none.
    assert evaluate_symbol(sym, 489.0, DEFAULT_RULES, IND, 200000.0, 1,
                           current_hhmm="09:59").auto_execute is True
    assert evaluate_symbol(sym, 489.0, DEFAULT_RULES, IND, 200000.0, 1,
                           current_hhmm="10:00").auto_execute is False
    assert evaluate_symbol(sym, 489.0, DEFAULT_RULES, IND, 200000.0, 1,
                           current_hhmm="09:14").action != "SELL"
    assert evaluate_symbol(sym, 489.0, DEFAULT_RULES, IND, 200000.0, 1,
                           current_hhmm="15:31").action != "SELL"
    # Above -2% vs open: no sell.
    assert evaluate_symbol(sym, 491.0, DEFAULT_RULES, IND, 200000.0, 1,
                           current_hhmm="09:25").action == "HOLD"


def _fall_waiting(sold=98.0, trough=98.0, proceeds=9790.0, sold_date=None):
    sym = _base_holding(avg_entry=100.0, qty=0, prev_close=100.0)
    sym.update({"state": "DOWNRUN_WAITING", "rebuy_mode": "FALL_SELLOFF",
                "sold_price": sold, "sold_date": sold_date or _today(),
                "proceeds_capital": proceeds, "trough_price": trough,
                "initial_cycle_qty": 100, "morning_open": 100.0})
    return sym


def test_fall_buyback_1pct_from_trough():
    # Open 100, sold 98, trough 95 (-5%): trigger = min(98, 95*1.01=95.95).
    sym = _fall_waiting(sold=98.0, trough=95.0)
    act = evaluate_symbol(sym, 95.50, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="09:40")
    assert act.action == "HOLD"  # still falling / <1% rise: no buy
    act = evaluate_symbol(sym, 95.95, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="09:45")
    assert act.action == "BUY" and act.is_fall_rebuy and act.auto_execute is True
    assert act.quantity > 100  # cheaper than sold -> more shares from proceeds
    # After 10:00 same trigger needs approval.
    act = evaluate_symbol(sym, 96.0, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="10:30")
    assert act.action == "BUY" and act.auto_execute is False


def test_fall_buyback_shallow_trough_recovers_to_sold_price():
    # Trough 97.50: trough*1.01 = 98.475 > sold 98, so trigger = 98.
    sym = _fall_waiting(sold=98.0, trough=97.50)
    act = evaluate_symbol(sym, 97.90, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="09:40")
    assert act.action == "HOLD"
    act = evaluate_symbol(sym, 98.0, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="09:45")
    assert act.action == "BUY" and act.is_fall_rebuy


def test_fall_buyback_gap_above_sold_and_next_day_carry():
    # Sold yesterday, trough persisted; gap above sold price triggers.
    sym = _fall_waiting(sold=98.0, trough=94.0, sold_date=_yesterday())
    act = evaluate_symbol(sym, 99.50, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="09:20")
    assert act.action == "BUY" and act.is_fall_rebuy and act.auto_execute is True
    # Still falling next day: trough updates, no expiry, no buy.
    act = evaluate_symbol(sym, 93.0, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="11:00")
    assert act.action == "STATE_UPDATE" and act.updates["trough_price"] == 93.0
    assert act.state_after == "DOWNRUN_WAITING"


def test_fall_buyback_not_blocked_by_position_cap_or_base_zero():
    assert DEFAULT_RULES["base_order_capital"] == 0.0
    sym = _fall_waiting(sold=98.0, trough=95.0)
    act = evaluate_symbol(sym, 96.0, DEFAULT_RULES, IND, 200000.0, 10, current_hhmm="09:45")
    assert act.action == "BUY"  # 10 open positions > cap 8: buy-back still allowed


def test_natural_rule_parser():
    p = parse_natural_rule(
        "For RELIANCE arm at +6%, sell on >2.5% drop from peak, rebuy after +2% rebound below sell price",
        ["RELIANCE", "TCS"],
    )
    assert p["understood"] is True
    assert p["target_symbol"] == "RELIANCE"
    assert p["symbol_updates"]["profit_arm_pct"] == 6.0
    assert p["symbol_updates"]["trail_exit_drop_pct"] == 2.5
    assert p["symbol_updates"]["rebound_buy_pct"] == 2.0
    # Dip-buy and auto-widening can never be parsed back in.
    p = parse_natural_rule("buy the dip at -4% and auto execute all day 09:15 to 15:30", [])
    assert not any("dip" in k for k in p["global_updates"])
    assert p["global_updates"].get("require_manual_approval") is not False


def test_backtester_runs_cleanly():
    res = run_backtest("RELIANCE", DEFAULT_RULES, initial_capital=100000.0, start_price=1200.0, steps=200, seed=7)
    assert res["final_equity"] > 0
    assert len(res["equity_curve"]) == 200
    assert math.isfinite(res["return_pct"])


def test_manual_approval_gate_queues_without_executing(tmp_path):
    import asyncio
    from backend.database import Database
    from backend.engine import TradingEngine

    db = Database(str(tmp_path / "test.db"))
    eng = TradingEngine(db)
    eng.bypass_morning_window_in_paper = True  # test outside session hours
    today = _today()
    db.upsert_symbol({
        "symbol": "TESTCO", "source": "PORTFOLIO", "state": "UPRUN_TRAILING",
        "avg_entry_price": 80.0, "last_buy_price": 80.0, "bought_date": "2020-01-01",
        "quantity": 10, "prev_close": 100.0, "prev_close_date": _yesterday(),
        "morning_open": 100.0, "swing_high": 110.0, "peak_price": 110.0,
        "arm_date": today, "arm_reference_price": 100.0, "arm_floor_price": 105.0,
        "arm_reference_type": "PREV_CLOSE", "morning_open_date": today, "ltp": 107.0,
    })
    eng.paper._scenarios["TESTCO"] = [107.0]  # -2.73% below peak -> peak-trail SELL
    asyncio.run(eng.step_all_symbols())
    assert db.list_orders(100) == []  # nothing auto-executed
    pending = db.list_pending_approvals("PENDING")
    assert len(pending) == 1 and pending[0]["side"] == "SELL"
    ok, _ = eng.approve_pending(pending[0]["id"])
    assert ok is True
    assert len(db.list_orders(100)) == 1
    assert db.get_symbol("TESTCO")["state"] == "DOWNRUN_WAITING"


def test_real_candle_backtest_and_integrations_safe(tmp_path):
    from backend.database import Database
    from backend.engine import TradingEngine
    from backend.telegram_notifier import TelegramApprovalNotifier

    real_candles = [
        {"t": i, "open": 100.0 + i * 0.5, "high": 101.0 + i * 0.5, "low": 99.5 + i * 0.5, "close": 100.0 + i * 0.5, "volume": 12000.0}
        for i in range(40)
    ]
    res = run_backtest("INFY", DEFAULT_RULES, initial_capital=50000.0, candles=real_candles, data_source="groww")
    assert res["data_source"] == "groww"
    assert res["bars_count"] == 40
    assert res["final_equity"] > 0

    tg = TelegramApprovalNotifier()
    assert "configured" in tg.status()

    db = Database(str(tmp_path / "sync.db"))
    eng = TradingEngine(db)
    ok, msg, cnt, _diff = eng.sync_groww_holdings()
    assert ok is False and cnt == 0 and "not connected" in msg.lower()
