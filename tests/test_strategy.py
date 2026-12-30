from __future__ import annotations

import math

from backend.backtester import run_backtest
from backend.config import DEFAULT_RULES
from backend.rule_parser import parse_natural_rule
from backend.strategy import evaluate_symbol


def _today() -> str:
    from backend.config import now_ist
    return now_ist().strftime("%Y-%m-%d")


def _base_holding(avg_entry: float = 1000.0, qty: int = 20, prev_close: float = 1000.0) -> dict:
    return {
        "bought_date": _today(),
        "morning_open_date": _today(),
        "swing_high_date": _today(),
        "arm_date": _today(),
        "anchor_date": _today(),
        "anchor_source": "MANUAL",
        "cost_basis_price": avg_entry,
        "symbol": "RELIANCE",
        "enabled": True,
        "state": "HOLDING",
        "avg_entry_price": avg_entry,
        "last_buy_price": avg_entry,
        "anchor_buy_price": avg_entry,
        "quantity": qty,
        "initial_cycle_qty": qty,
        "prev_close": prev_close,
        "morning_open": avg_entry,
        "swing_high": avg_entry,
        "ltp": avg_entry,
        "peak_price": None,
        "sold_price": None,
        "proceeds_capital": 0.0,
        "trough_price": None,
        "dip_buy_done": False,
        "rule_overrides": {},
    }


IND = {"conviction_score": 60, "sizing_multiplier": 1.1}


def test_plus5_measured_from_bought_price_not_day_change():
    # prev_close is 1045 (so day change at 1051 is only +0.57%),
    # BUT bought price is 1000 (so +5.1% above bought price!). MUST arm UPRUN_TRAILING!
    sym = _base_holding(avg_entry=1000.0, qty=20, prev_close=1045.0)
    act = evaluate_symbol(sym, 1051.0, DEFAULT_RULES, IND, 200000.0, 1, bypass_time_window=True)
    assert act.action == "STATE_UPDATE"
    assert act.state_after == "UPRUN_TRAILING"
    assert act.updates["peak_price"] == 1051.0


def test_minus4_measured_from_bought_price_not_day_change():
    # Disable morning open sell-off here to isolate bought-price Rule A dip-add test.
    rules = dict(DEFAULT_RULES)
    rules["enable_morning_open_dip_sell"] = False
    rules["base_order_capital"] = 25000.0  # explicit: default base is Rs 0
    # prev_close is 955 (day change at 949 is -0.63%), bought price is 1000 (-5.1% <= -4% arm!)
    sym = _base_holding(avg_entry=1000.0, qty=20, prev_close=955.0)
    act_arm = evaluate_symbol(sym, 949.0, rules, IND, 200000.0, 1, current_hhmm="09:30")
    assert act_arm.action == "STATE_UPDATE"
    assert act_arm.updates["dip_trough_price"] == 949.0
    sym.update(act_arm.updates)

    # Rebound only +1.5% (963.24) -> MUST WAIT (needs > +2.0%)
    act_wait = evaluate_symbol(sym, 963.24, rules, IND, 200000.0, 1, current_hhmm="09:35")
    assert act_wait.action == "HOLD"

    # Rebound +2.3% (970.83) at 09:40 -> MUST trigger dip-add BUY ONCE!
    act_buy = evaluate_symbol(sym, 970.83, rules, IND, 200000.0, 1, current_hhmm="09:40")
    assert act_buy.action == "BUY"
    assert act_buy.is_dip_add is True
    assert act_buy.quantity > 0
    assert act_buy.updates["dip_buy_done"] is True
    assert act_buy.updates["avg_entry_price"] == 1000.0  # rule anchor unchanged
    assert act_buy.updates["cost_basis_price"] < 1000.0  # blended cost tracked separately

    # Second tick at -5.5% dip MUST NOT buy again (dip_buy_done guard!)
    sym.update(act_buy.updates)
    act2 = evaluate_symbol(sym, 945.0, rules, IND, 180000.0, 1, current_hhmm="09:45")
    assert act2.action == "HOLD"


def test_rule1_and_rule2_hover_holds_and_over_2pct_dip_sells():
    sym = _base_holding(avg_entry=1000.0, qty=20)
    sym["state"] = "UPRUN_TRAILING"
    sym["peak_price"] = 1080.0  # +8% above bought price

    # Rule 2: hovers at 1058.40 (exact 2.00% drop — NOT strictly more than 2%!) -> MUST HOLD
    act_exact = evaluate_symbol(sym, 1058.40, DEFAULT_RULES, IND, 200000.0, 1, bypass_time_window=True)
    assert act_exact.action == "HOLD"
    assert act_exact.state_after == "UPRUN_TRAILING"

    # Rule 2: hovers higher at 1065 (-1.39% from peak) -> MUST HOLD
    act_hover = evaluate_symbol(sym, 1065.0, DEFAULT_RULES, IND, 200000.0, 1, bypass_time_window=True)
    assert act_hover.action == "HOLD"

    # New peak at 1100 -> updates peak_price and keeps holding
    act_new_peak = evaluate_symbol(sym, 1100.0, DEFAULT_RULES, IND, 200000.0, 1, bypass_time_window=True)
    assert act_new_peak.action == "STATE_UPDATE"
    assert act_new_peak.updates["peak_price"] == 1100.0
    sym.update(act_new_peak.updates)

    # Rule 1: drops to 1076.0 (2.18% > 2.0% from peak 1100) -> MUST SELL 100%!
    act_sell = evaluate_symbol(sym, 1076.0, DEFAULT_RULES, IND, 200000.0, 1, bypass_time_window=True)
    assert act_sell.action == "SELL"
    assert act_sell.quantity == 20
    assert act_sell.state_after == "DOWNRUN_WAITING"
    assert act_sell.updates["sold_price"] == 1076.0
    assert act_sell.updates["proceeds_capital"] > 20000.0
    assert act_sell.updates["dip_buy_done"] is False


def test_rule3_rebuy_requires_rebound_AND_strictly_lower_than_sold():
    sym = _base_holding(avg_entry=1000.0, qty=0)
    sym["state"] = "DOWNRUN_WAITING"
    sym["sold_price"] = 1076.0
    sym["proceeds_capital"] = 21470.0
    sym["trough_price"] = 1070.0

    # Rebounds +1.6% from trough 1070 -> ltp = 1087.12, BUT >= sold_price 1076.0 -> MUST BLOCK!
    act_blocked = evaluate_symbol(sym, 1087.12, DEFAULT_RULES, IND, 200000.0, 0, bypass_time_window=True)
    assert act_blocked.action == "HOLD"
    assert "BLOCKED" in act_blocked.reason

    # Drops further to trough 1020 -> updates trough
    act_trough = evaluate_symbol(sym, 1020.0, DEFAULT_RULES, IND, 200000.0, 0, bypass_time_window=True)
    assert act_trough.action == "STATE_UPDATE"
    assert act_trough.updates["trough_price"] == 1020.0
    sym.update(act_trough.updates)

    # Rebounds only +1.2% (1032.24) -> MUST WAIT
    act_too_soon = evaluate_symbol(sym, 1032.24, DEFAULT_RULES, IND, 200000.0, 0, bypass_time_window=True)
    assert act_too_soon.action == "HOLD"

    # Rebounds +1.6% (1036.32) AND strictly < sold_price 1076.0 -> MUST REBUY using exact proceeds!
    act_rebuy = evaluate_symbol(sym, 1036.32, DEFAULT_RULES, IND, 200000.0, 0, bypass_time_window=True)
    assert act_rebuy.action == "BUY"
    assert act_rebuy.is_rebuy is True
    assert act_rebuy.state_after == "HOLDING"
    # Should buy floor(21470 / limit_price) -> 20 shares (or more if cheaper!)
    assert act_rebuy.quantity == 20
    assert act_rebuy.updates["avg_entry_price"] == 1036.32


def test_emergency_sl_from_bought_price():
    sym = _base_holding(avg_entry=1000.0, qty=20)
    sym["dip_buy_done"] = True
    act = evaluate_symbol(sym, 895.0, DEFAULT_RULES, IND, 200000.0, 1, bypass_time_window=True)
    assert act.action == "SELL"
    assert act.is_emergency_sl is True
    assert act.state_after == "STOPPED_COOLDOWN"


def test_idle_cash_uses_anchor_buy_price():
    sym = {
        "symbol": "TATAMOTORS",
        "enabled": True,
        "state": "IDLE_CASH",
        "avg_entry_price": None,
        "last_buy_price": None,
        "anchor_buy_price": 800.0,
        "quantity": 0,
        "prev_close": 765.0,
        "morning_open": 765.0,
        "swing_high": 800.0,
        "ltp": 760.0,
        "dip_trough_price": None,
        "rebuy_mode": None,
        "morning_open_date": _today(),
        "anchor_date": _today(),
        "anchor_source": "MANUAL",
        "rule_overrides": {},
    }
    # Step 1: Crosses -4% (768) -> hits 760 (-5% below anchor 800) -> ARMS DIP_TRAILING (does NOT buy yet!)
    act_arm = evaluate_symbol(sym, 760.0, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="09:20")
    assert act_arm.action == "STATE_UPDATE"
    assert act_arm.state_after == "DIP_TRAILING"
    assert act_arm.updates["dip_trough_price"] == 760.0
    sym.update(act_arm.updates)

    # Step 2: Rebounds +2.5% (779.0) at 10:15 AM (AFTER 10:00 cutoff!) -> MUST BLOCK!
    act_late = evaluate_symbol(sym, 779.0, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="10:15")
    assert act_late.action in ("HOLD", "STATE_UPDATE")  # disarms for the day
    assert act_late.state_after == "IDLE_CASH"
    assert "window" in act_late.reason
    sym.update(act_late.updates)
    # Re-arm inside window for step 3
    act_rearm = evaluate_symbol(sym, 760.0, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="09:30")
    sym.update(act_rearm.updates)

    # Step 3: Rebounds +2.5% (779.0) at 09:45 AM (inside 09:00-10:00) -> MUST BUY!
    rules_cap = dict(DEFAULT_RULES, base_order_capital=25000.0)
    act_buy = evaluate_symbol(sym, 779.0, rules_cap, IND, 200000.0, 0, current_hhmm="09:45")
    assert act_buy.action == "BUY"
    assert act_buy.state_after == "HOLDING"
    assert act_buy.updates["avg_entry_price"] == 779.0


def test_rule_b_morning_open_selloff_and_dual_or_rebuy():
    # Owned stock opens at Rs 500, bought at Rs 500 (20 shares)
    sym = _base_holding(avg_entry=500.0, qty=20, prev_close=500.0)
    sym["morning_open"] = 500.0

    # At 10:15 AM (after 10 AM window), -2.2% below open (489) does NOT trigger Rule B sell-off
    act_after10 = evaluate_symbol(sym, 489.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="10:15")
    assert act_after10.action != "SELL"

    # At 09:25 AM (before 10 AM), -2.2% below opening price (489.0 <= 490.0) -> SELL 100%!
    act_sell = evaluate_symbol(sym, 489.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="09:25")
    assert act_sell.action == "SELL"
    assert act_sell.is_morning_open_sell is True
    assert act_sell.quantity == 20
    assert act_sell.state_after == "DOWNRUN_WAITING"
    assert act_sell.updates["rebuy_mode"] == "MORNING_SELLOFF"

    # OR Gate 2: price falls Rs 5 below sold_price (489 - 5 = 484.0) with NO rebound yet -> MUST REBUY MAX shares!
    sym_disc = dict(sym)
    sym_disc.update(act_sell.updates)
    act_disc = evaluate_symbol(sym_disc, 484.0, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="09:40")
    assert act_disc.action == "BUY"
    assert act_disc.is_morning_rebuy is True
    assert act_disc.quantity == 20

    # OR Gate 1: trough drops to 486.0 (only Rs 3 below 489, NOT Rs 5),
    # then resurges +2.1% to 496.21 (>= 489 sold!) -> MUST NOT buy because >= sold_price!
    sym_reb = dict(sym)
    sym_reb.update(act_sell.updates)
    sym_reb["trough_price"] = 486.0
    act_too_high = evaluate_symbol(sym_reb, 496.21, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="09:45")
    assert act_too_high.action == "HOLD"

    # If trough fell to 476.0 and resurges +2.2% to 486.47 (< 489 sold, though > 484 disc) ->
    # Wait: test with a price where cond_rebound fires cleanly: sold=489, trough=485 -> need +2.1% -> 495 (blocked).
    # Use a higher-priced stock (sold=1000, disc=995): trough=996? No, trough=975? Use 2000 stock!
    sym_hi = _base_holding(avg_entry=2000.0, qty=0, prev_close=2000.0)
    sym_hi["state"] = "DOWNRUN_WAITING"
    sym_hi["rebuy_mode"] = "MORNING_SELLOFF"
    sym_hi["sold_price"] = 1000.0
    sym_hi["proceeds_capital"] = 20000.0
    sym_hi["trough_price"] = 996.0  # -4 INR (not yet -5)
    # With discount=5 INR, any >+2% rebound below 1000 from 996 would be > 1000.
    # Verify custom discount=50 INR isolates OR Gate 1 cleanly:
    r_iso = dict(DEFAULT_RULES)
    r_iso["morning_rebuy_inr_discount"] = 50.0
    sym_hi["trough_price"] = 970.0  # -30 INR (not yet -50 discount)
    act_reb_ok = evaluate_symbol(sym_hi, 991.0, r_iso, IND, 200000.0, 0, current_hhmm="09:50")  # +2.16% & < 1000
    assert act_reb_ok.action == "BUY"
    assert act_reb_ok.is_morning_rebuy is True
    assert act_reb_ok.quantity == 20  # max shares affordable with Rs 20,000 (after CNC charges -> 20!)


def test_natural_rule_parser():
    p = parse_natural_rule(
        "For RELIANCE arm at +6%, sell on >2.5% dip from peak, rebuy after +2% rebound below sell price",
        ["RELIANCE", "TCS"],
    )
    assert p["understood"] is True
    assert p["target_symbol"] == "RELIANCE"
    assert p["symbol_updates"]["profit_arm_pct"] == 6.0
    assert p["symbol_updates"]["trail_exit_drop_pct"] == 2.5
    assert p["symbol_updates"]["rebound_buy_pct"] == 2.0
    assert p["symbol_updates"]["require_lower_than_sell"] is True


def test_backtester_runs_cleanly():
    res = run_backtest("RELIANCE", DEFAULT_RULES, initial_capital=100000.0, start_price=1200.0, steps=200, seed=7)
    assert res["final_equity"] > 0
    assert len(res["equity_curve"]) == 200
    assert math.isfinite(res["return_pct"])


def test_same_day_move_only_scenario1_vs_scenario2():
    today = "2026-12-30"
    week_ago = "2026-12-23"

    # Scenario 1: bought TODAY at 100, rises to 105 TODAY -> MUST ACT (arm UPRUN_TRAILING)
    sym1 = _base_holding(avg_entry=100.0, qty=50, prev_close=100.0)
    sym1["bought_date"] = today
    act1 = evaluate_symbol(sym1, 105.0, DEFAULT_RULES, IND, 200000.0, 1, bypass_time_window=True, today_date=today)
    assert act1.action == "STATE_UPDATE"
    assert act1.state_after == "UPRUN_TRAILING"

    # Scenario 2: bought 1 WEEK AGO at 100, reaches 105 TODAY -> MUST NOT ACT!
    sym2 = _base_holding(avg_entry=100.0, qty=50, prev_close=104.0)
    sym2["bought_date"] = week_ago
    act2 = evaluate_symbol(sym2, 105.0, DEFAULT_RULES, IND, 200000.0, 1, bypass_time_window=True, today_date=today)
    assert act2.action == "HOLD"
    assert act2.state_after == "HOLDING"
    assert "Multi-day" in act2.reason

    # Scenario 2 dip: bought 1 WEEK AGO at 100, drops to 95 TODAY (after 10 AM open sell-off window) -> MUST NOT dip-add!
    r_no_open_sell = dict(DEFAULT_RULES)
    r_no_open_sell["enable_morning_open_dip_sell"] = False
    act2_dip = evaluate_symbol(sym2, 95.0, r_no_open_sell, IND, 200000.0, 1, bypass_time_window=True, today_date=today)
    assert act2_dip.action == "HOLD"
    assert "Multi-day" in act2_dip.reason


def test_manual_approval_gate_queues_without_executing(tmp_path):
    import asyncio
    from backend.database import Database
    from backend.engine import TradingEngine
    from backend.config import now_ist

    db = Database(str(tmp_path / "test.db"))
    eng = TradingEngine(db)
    # Remove seed stocks and create one stock about to trigger a Peak-Trail SELL
    for s in db.list_symbols():
        db.delete_symbol(s["symbol"])

    today = now_ist().strftime("%Y-%m-%d")
    db.upsert_symbol({
        "symbol": "TESTCO",
        "source": "PORTFOLIO",
        "state": "UPRUN_TRAILING",
        "avg_entry_price": 100.0,
        "last_buy_price": 100.0,
        "bought_date": today,
        "quantity": 10,
        "prev_close": 100.0,
        "morning_open": 100.0,
        "swing_high": 110.0,
        "peak_price": 110.0,
        "arm_date": today,
        "morning_open_date": today,
        "ltp": 107.0,  # -2.73% below peak 110 -> triggers SELL!
    })
    eng.paper.queue_scenario("TESTCO", "emergency_sl", 107.0, 110.0)
    # Force exact sell price tick on next step
    eng.paper._scenarios["TESTCO"] = [107.0]

    orders_before = len(db.list_orders(100))
    asyncio.run(eng.step_all_symbols())

    # MUST NOT have executed an order automatically!
    assert len(db.list_orders(100)) == orders_before
    pending = db.list_pending_approvals("PENDING")
    assert len(pending) == 1
    assert pending[0]["symbol"] == "TESTCO"
    assert pending[0]["side"] == "SELL"

    # Once user clicks APPROVE -> executes immediately & updates state!
    ok, _ = eng.approve_pending(pending[0]["id"])
    assert ok is True
    assert len(db.list_orders(100)) == orders_before + 1
    assert db.get_symbol("TESTCO")["state"] == "DOWNRUN_WAITING"


def test_sell_immediately_if_below_plus5_floor():
    # Bought at 100.0 -> +5% arm floor = 105.00. Peak reached 106.00 (+6%).
    # Notice: 2% drop from 106.00 would be 103.88, which is BELOW +5%.
    sym = _base_holding(avg_entry=100.0, qty=25)
    sym["state"] = "UPRUN_TRAILING"
    sym["peak_price"] = 106.0

    # At exactly 105.00 (+5.00%, drop 0.94% from peak) -> HOLD
    act_exact = evaluate_symbol(sym, 105.00, DEFAULT_RULES, IND, 200000.0, 1, bypass_time_window=True)
    assert act_exact.action == "HOLD"

    # At 104.90 (+4.90% < +5% floor, even though only -1.04% from peak!) -> IMMEDIATE SELL!
    act_floor = evaluate_symbol(sym, 104.90, DEFAULT_RULES, IND, 200000.0, 1, bypass_time_window=True)
    assert act_floor.action == "SELL"
    assert act_floor.quantity == 25
    assert act_floor.state_after == "DOWNRUN_WAITING"
    assert "Floor SELL" in act_floor.reason

    # When peak is high enough (112.0 -> 2% trail = 109.76 > 105.00 floor),
    # the 2% peak-trail triggers first!
    sym["peak_price"] = 112.0
    act_hold = evaluate_symbol(sym, 109.90, DEFAULT_RULES, IND, 200000.0, 1, bypass_time_window=True)
    assert act_hold.action == "HOLD"
    act_trail = evaluate_symbol(sym, 109.70, DEFAULT_RULES, IND, 200000.0, 1, bypass_time_window=True)
    assert act_trail.action == "SELL"
    assert "Peak-trail SELL" in act_trail.reason


def test_charge_safe_max_rs5_or_0_4_pct_discount():
    from backend.strategy import charge_safe_rebuy_discount

    # Rs 500 stock: 0.4% = Rs 2.00 < Rs 5.00 -> stays Rs 5.00
    assert charge_safe_rebuy_discount(500.0, 20, 5.0, True, 0.4) == 5.0
    # Rs 1,250 stock: 0.4% = Rs 5.00 floor, but actual round-trip charges for
    # 20 shares widen it to Rs 6.11 (charge-safe means net proceeds cover re-buy)
    assert charge_safe_rebuy_discount(1250.0, 20, 5.0, True, 0.4) == 6.11
    # Rs 4,000 stock (TCS): 0.4% = Rs 16.00 > Rs 5.00 -> enforces Rs 16.00!
    assert charge_safe_rebuy_discount(4000.0, 10, 5.0, True, 0.4) == 16.0

    # Verify in state machine: TCS sold at 4000 MUST block 3995 (-Rs 5), and BUY at 3984 (-Rs 16)!
    sym = _base_holding(avg_entry=4000.0, qty=0)
    sym["state"] = "DOWNRUN_WAITING"
    sym["rebuy_mode"] = "MORNING_SELLOFF"
    sym["initial_cycle_qty"] = 10
    sym["sold_price"] = 4000.0
    sym["proceeds_capital"] = 39920.0
    sym["trough_price"] = 3995.0

    act_blocked = evaluate_symbol(sym, 3995.0, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="09:40")
    assert act_blocked.action == "HOLD"
    assert "3984.00" in act_blocked.reason

    act_ok = evaluate_symbol(sym, 3984.0, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="09:42")
    assert act_ok.action == "BUY"
    assert act_ok.is_morning_rebuy is True
    assert act_ok.quantity == 10


def test_real_candle_backtest_and_integrations_safe(tmp_path):
    from backend.database import Database
    from backend.engine import TradingEngine
    from backend.telegram_notifier import TelegramApprovalNotifier

    # Real candle array replay
    real_candles = [
        {"t": i, "open": 100.0 + i * 0.5, "high": 101.0 + i * 0.5, "low": 99.5 + i * 0.5, "close": 100.0 + i * 0.5, "volume": 12000.0}
        for i in range(40)
    ]
    res = run_backtest("INFY", DEFAULT_RULES, initial_capital=50000.0, candles=real_candles, data_source="groww")
    assert res["data_source"] == "groww"
    assert res["bars_count"] == 40
    assert res["final_equity"] > 0

    # Telegram unconfigured reports cleanly without throwing
    tg = TelegramApprovalNotifier()
    st = tg.status()
    assert "configured" in st

    # Sync holdings refuses safely when Groww isn't connected
    db = Database(str(tmp_path / "sync.db"))
    eng = TradingEngine(db)
    ok, msg, cnt, _diff = eng.sync_groww_holdings()
    assert ok is False
    assert cnt == 0
    assert "not connected" in msg.lower()



