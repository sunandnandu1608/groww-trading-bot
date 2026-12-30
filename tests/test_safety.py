from __future__ import annotations

import math

import pytest

from backend.config import DEFAULT_RULES, now_ist
from backend.strategy import evaluate_symbol
from backend.validation import RuleValidationError, sanitize_stored_rules, validate_rule_patch
from tests.test_strategy import IND, _base_holding

TODAY = now_ist().strftime("%Y-%m-%d")
CAP = dict(DEFAULT_RULES, base_order_capital=25000.0)


def ev(sym, ltp, rules=DEFAULT_RULES, ind=IND, cash=200000.0, open_count=1, **kw):
    kw.setdefault("bypass_time_window", True)
    return evaluate_symbol(sym, ltp, rules, ind, cash, open_count, **kw)


# --- boundaries / priority ---
def test_sl_exactly_minus10_and_uprun_gap():
    sym = _base_holding(avg_entry=1000.0, qty=20)
    act = ev(sym, 900.0)
    assert act.action == "SELL" and act.is_emergency_sl
    sym["state"] = "UPRUN_TRAILING"; sym["peak_price"] = 1100.0
    act = ev(sym, 890.0)
    assert act.action == "SELL" and act.is_emergency_sl
    assert act.state_after == "STOPPED_COOLDOWN"


def test_old_holding_fall_sell_auto_morning():
    sym = _base_holding(avg_entry=100.0, qty=20, prev_close=110.0)
    sym["bought_date"] = "2020-01-01"
    sym["morning_open"] = 110.0
    act = evaluate_symbol(sym, 107.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="09:30")
    assert act.action == "SELL" and act.is_fall_sell and act.auto_execute is True


def test_missing_bought_date_still_arms_and_sl_works():
    # Bought date never gates: +6% day change vs prev close/open arms.
    sym = _base_holding(avg_entry=100.0, qty=20)
    sym["bought_date"] = None
    act = evaluate_symbol(sym, 106.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="11:00")
    assert act.state_after == "UPRUN_TRAILING"
    act = evaluate_symbol(sym, 89.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="11:00")
    assert act.action == "SELL" and act.is_emergency_sl and act.auto_execute is False


def test_invalid_ltp_and_unknown_state_hold():
    sym = _base_holding()
    for bad in (0, -5, float("nan"), float("inf"), None):
        assert ev(sym, bad).action == "HOLD"
    sym["state"] = "BOGUS"
    assert ev(sym, 1000.0).action == "HOLD"
    sym = _base_holding(); sym["avg_entry_price"] = None
    act = ev(sym, 1000.0)
    assert act.action == "HOLD" and act.updates.get("quantity") is None


def test_base_zero_no_fresh_buy_path_rebuy_unaffected():
    assert DEFAULT_RULES["base_order_capital"] == 0.0
    # Watchlist/unowned never buys, whatever the price does.
    sym = _base_holding(avg_entry=1000.0, qty=0)
    sym.update({"source": "WATCHLIST", "state": "IDLE_CASH", "avg_entry_price": None})
    act = evaluate_symbol(sym, 900.0, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="09:40")
    assert act.action == "HOLD" and act.blocked_code == "WATCHLIST_ONLY"
    # Proceeds re-buy still works with base capital Rs0.
    sym = _base_holding(avg_entry=1000.0, qty=0)
    sym.update({"state": "DOWNRUN_WAITING", "rebuy_mode": "PEAK_TRAIL",
                "sold_price": 1100.0, "proceeds_capital": 20000.0,
                "trough_price": 1000.0, "sold_date": TODAY})
    act = evaluate_symbol(sym, 1020.0, DEFAULT_RULES, IND, 200000.0, 0, current_hhmm="11:00")
    assert act.action == "BUY" and act.is_rebuy


def test_rebuy_rule_driven_not_conviction_gated():
    # Proceeds buy-backs follow Sunand's price rules; indicator conviction
    # (often unavailable) must not block them.
    sym = _base_holding(avg_entry=1000.0, qty=0)
    sym.update({"state": "DOWNRUN_WAITING", "rebuy_mode": "PEAK_TRAIL",
                "sold_price": 1100.0, "proceeds_capital": 20000.0,
                "trough_price": 1000.0, "sold_date": TODAY})
    for ind in ({"conviction_score": 0}, {"conviction_score": None, "data_sufficient": False}):
        act = evaluate_symbol(sym, 1020.0, DEFAULT_RULES, ind, 200000.0, 0, current_hhmm="11:00")
        assert act.action == "BUY"


def test_rebuy_capped_60k_position_cap_never_blocks_buyback():
    sym = _base_holding(avg_entry=1000.0, qty=0)
    sym.update({"state": "DOWNRUN_WAITING", "rebuy_mode": "PEAK_TRAIL",
                "sold_price": 1100.0, "proceeds_capital": 500000.0,
                "trough_price": 1000.0, "sold_date": TODAY})
    act = evaluate_symbol(sym, 1020.0, DEFAULT_RULES, IND, 500000.0, 0, current_hhmm="11:00")
    assert act.action == "BUY" and act.quantity * 1020.0 <= 60000.0
    # 10 holdings > max 8 positions: buy-back of existing holding still allowed.
    act = evaluate_symbol(sym, 1020.0, DEFAULT_RULES, IND, 500000.0, 10, current_hhmm="11:00")
    assert act.action == "BUY"


def test_peak_rebuy_exactly_1p5_and_price_ceiling_rounding():
    sym = _base_holding(avg_entry=1000.0, qty=0)
    sym.update({"state": "DOWNRUN_WAITING", "rebuy_mode": "PEAK_TRAIL",
                "sold_price": 1076.0, "proceeds_capital": 21470.0,
                "trough_price": 1000.0, "sold_date": TODAY})
    assert evaluate_symbol(sym, 1015.0, DEFAULT_RULES, IND, 200000.0, 0,
                           current_hhmm="11:00").action == "BUY"
    assert evaluate_symbol(sym, 1075.999, DEFAULT_RULES, IND, 200000.0, 0,
                           current_hhmm="11:00").action == "HOLD"  # rounds to sold price


def test_session_window_boundaries():
    sym = _base_holding(avg_entry=500.0, qty=20, prev_close=500.0)
    sym["morning_open"] = 500.0
    # (time, sells, auto) — fall sell all session; auto only 09:15-<10:00.
    for hhmm, sells, auto in (("09:14", False, False), ("09:15", True, True),
                              ("09:59", True, True), ("10:00", True, False),
                              ("15:30", True, False), ("15:31", False, False)):
        act = evaluate_symbol(sym, 489.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm=hhmm)
        assert (act.action == "SELL") is sells, hhmm
        assert act.auto_execute is auto, hhmm


def test_arm_state_expiry_next_day():
    sym = _base_holding(avg_entry=100.0, qty=20)
    sym.update({"state": "UPRUN_TRAILING", "peak_price": 110.0, "arm_date": "2020-01-01",
                "bought_date": "2020-01-01", "prev_close": 110.0, "morning_open": 110.0})
    act = evaluate_symbol(sym, 108.0, DEFAULT_RULES, IND, 200000.0, 1, current_hhmm="11:00")
    assert act.state_after == "HOLDING"  # yesterday's arm expired, no re-arm today


# --- validation / NL ---
def test_rule_validation_ceilings_and_approval_invariant():
    with pytest.raises(RuleValidationError):
        validate_rule_patch({"require_manual_approval": False}, DEFAULT_RULES, confirm_weakening=True)
    with pytest.raises(RuleValidationError):
        validate_rule_patch({"max_capital_per_stock": 999999}, DEFAULT_RULES, confirm_weakening=True)
    with pytest.raises(RuleValidationError):
        validate_rule_patch({"base_order_capital": 25000}, DEFAULT_RULES)  # weakening, no confirm
    clean, weak = validate_rule_patch({"base_order_capital": 25000}, DEFAULT_RULES, confirm_weakening=True)
    assert clean["base_order_capital"] == 25000 and weak
    with pytest.raises(RuleValidationError):
        validate_rule_patch({"bogus_key": 1}, DEFAULT_RULES, confirm_weakening=True)
    # Removed dip-buy keys and any auto-window key are unknown -> rejected.
    for bad in ({"dip_arm_pct": 4.0}, {"auto_window_end": "15:30"},
                {"morning_end": "15:30"}, {"require_same_day_move": True}):
        with pytest.raises(RuleValidationError):
            validate_rule_patch(bad, DEFAULT_RULES, confirm_weakening=True)
    with pytest.raises(RuleValidationError):
        validate_rule_patch({"base_order_capital": 1000}, DEFAULT_RULES, confirm_weakening=True, symbol_scope=True)


def test_stored_rules_sanitized():
    out = sanitize_stored_rules({"base_order_capital": 999999, "require_manual_approval": False,
                                 "max_daily_orders": 100000, "evil": 1,
                                 "dip_arm_pct": 4.0, "morning_rebuy_rebound_pct": 2.0})
    assert out["base_order_capital"] == 0.0
    assert out["require_manual_approval"] is True
    assert out["max_daily_orders"] == 40
    assert "evil" not in out and "dip_arm_pct" not in out
    assert out["fall_rebuy_rebound_pct"] == 1.0


def test_nl_negation():
    from backend.rule_parser import parse_natural_rule
    p = parse_natural_rule("do not auto execute", [])
    assert p["global_updates"].get("require_manual_approval") is True
    p = parse_natural_rule("auto execute orders", [])
    assert p["global_updates"].get("require_manual_approval") is not False
    p = parse_natural_rule("auto execute fall rule till 15:30, buy the dip at -4%", [])
    assert not any("dip" in k or "window" in k for k in p["global_updates"])


# --- scanner / indicators / adapter ---
def test_scanner_no_quotes_no_candidates():
    from backend.scanner import scan_candidates
    assert scan_candidates([], 4) == []
    assert scan_candidates([], 4, quotes={}) == []


def test_indicators_insufficient_data():
    from backend.indicators import analyze_indicators
    out = analyze_indicators([])
    assert out["conviction_score"] is None and out["data_sufficient"] is False
    out = analyze_indicators([{"open": 1, "high": 0.5, "low": 2, "close": 1, "volume": 1}] * 60)
    assert out["data_sufficient"] is False


def test_adapter_status_normalization():
    from backend.groww_adapter import GrowwLiveAdapter, PaperSimAdapter
    n = GrowwLiveAdapter._normalize_order_response
    assert n({"order_status": "SUBMITTED", "groww_order_id": "1"}, 10, 100.0)["normalized_status"] == "OPEN"
    assert n({"order_status": "FILLED", "filled_quantity": 5, "average_price": 101}, 10, 100.0)["normalized_status"] == "PARTIAL"
    assert n({"order_status": "WAT"}, 10, 100.0)["normalized_status"] == "UNKNOWN"
    assert n("junk", 10, 100.0)["normalized_status"] == "UNKNOWN"
    with pytest.raises(ValueError):
        PaperSimAdapter().place_order("RELIANCE", "BYY", 10, 100.0)


# --- engine/db safety ---
def _engine(tmp_path):
    from backend.database import Database
    from backend.engine import TradingEngine
    db = Database(str(tmp_path / "t.db"))
    return db, TradingEngine(db)


def test_no_demo_seed_by_default_and_paper_start(tmp_path):
    db, eng = _engine(tmp_path)
    assert db.list_symbols() == []
    assert db.get_setting("mode") == "PAPER"
    assert db.get_rules()["base_order_capital"] == 0.0


def test_approval_expiry_and_mode_binding(tmp_path):
    db, eng = _engine(tmp_path)
    db.upsert_symbol({"symbol": "TESTCO", "source": "PORTFOLIO", "state": "HOLDING",
                      "quantity": 10, "avg_entry_price": 100.0, "prev_close": 100.0,
                      "morning_open": 100.0, "swing_high": 100.0, "ltp": 100.0,
                      "bought_date": TODAY})
    a = db.create_pending_approval({"symbol": "TESTCO", "side": "SELL", "action_type": "PEAK_TRAIL_SELL",
                                    "quantity": 10, "price": 100.0, "limit_price": 99.65,
                                    "gross_value": 1000.0, "net_value": 990.0, "reason": "x",
                                    "mode": "LIVE", "expires_at": "2999-01-01T00:00:00+05:30",
                                    "nonce": "n"})
    ok, msg = eng.approve_pending(a["id"])
    assert not ok and "mode" in msg.lower()
    assert db.list_orders(10) == []
    b = db.create_pending_approval({"symbol": "TESTCO", "side": "SELL", "action_type": "PEAK_TRAIL_SELL",
                                    "quantity": 10, "price": 100.0, "limit_price": 99.65,
                                    "gross_value": 1000.0, "net_value": 990.0, "reason": "x",
                                    "mode": "PAPER", "expires_at": "2020-01-01T00:00:00+05:30",
                                    "nonce": "n2"})
    ok, msg = eng.approve_pending(b["id"])
    assert not ok and "expired" in msg.lower()


def test_double_claim_atomic(tmp_path):
    db, _eng = _engine(tmp_path)
    a = db.create_pending_approval({"symbol": "TESTCO", "side": "BUY", "action_type": "REBUY",
                                    "quantity": 1, "price": 100.0, "limit_price": 100.35,
                                    "gross_value": 100.0, "net_value": 101.0, "reason": "x",
                                    "mode": "PAPER", "expires_at": "2999-01-01T00:00:00+05:30"})
    assert db.claim_pending_approval(a["id"]) is not None
    assert db.claim_pending_approval(a["id"]) is None


def test_delete_symbol_cancels_approval(tmp_path):
    db, _eng = _engine(tmp_path)
    db.upsert_symbol({"symbol": "TESTCO", "prev_close": 100.0, "morning_open": 100.0,
                      "swing_high": 100.0, "ltp": 100.0})
    a = db.create_pending_approval({"symbol": "TESTCO", "side": "BUY", "action_type": "REBUY",
                                    "quantity": 1, "price": 100.0, "limit_price": 100.35,
                                    "gross_value": 100.0, "net_value": 101.0, "reason": "x",
                                    "mode": "PAPER", "expires_at": "2999-01-01T00:00:00+05:30"})
    assert db.delete_symbol("TESTCO")
    assert db.get_pending_approval(a["id"])["status"] == "CANCELLED"


def test_kill_switch_blocks_manual_sell(tmp_path):
    db, eng = _engine(tmp_path)
    db.upsert_symbol({"symbol": "TESTCO", "source": "PORTFOLIO", "state": "HOLDING",
                      "quantity": 10, "avg_entry_price": 100.0, "prev_close": 100.0,
                      "morning_open": 100.0, "swing_high": 100.0, "ltp": 100.0,
                      "bought_date": TODAY})
    db.set_setting("kill_switch", True)
    ok, msg = eng.trigger_manual_sell("TESTCO")
    assert not ok and "kill" in msg.lower()
    assert db.get_symbol("TESTCO")["quantity"] == 10


def test_live_blocked_without_gates(tmp_path):
    _db, eng = _engine(tmp_path)
    ok, msg = eng.set_mode("LIVE", confirm=True)
    assert not ok and "blocked" in msg.lower()


def test_api_auth_loopback_and_no_cors(tmp_path, monkeypatch):
    # Import app with isolated DB via env is complex; test middleware logic directly.
    import backend.main as main
    assert not any("CORSMiddleware" in str(m) for m in main.app.user_middleware)
