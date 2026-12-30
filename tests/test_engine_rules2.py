from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import backend.engine as engine_mod
from backend.database import Database
from backend.engine import TradingEngine

IST = timezone(timedelta(hours=5, minutes=30))
TODAY = "2026-12-30"  # Wednesday
YESTERDAY = "2026-12-29"


def _engine(tmp_path, monkeypatch, hhmm="09:30"):
    hh, mm = map(int, hhmm.split(":"))
    fixed = datetime(2026, 12, 30, hh, mm, tzinfo=IST)
    monkeypatch.setattr(engine_mod, "now_ist", lambda: fixed)
    db = Database(str(tmp_path / "t.db"))
    return db, TradingEngine(db)


def _holding(db, **over):
    rec = {"symbol": "TESTCO", "source": "PORTFOLIO", "state": "HOLDING",
           "quantity": 100, "avg_entry_price": 100.0, "cost_basis_price": 100.0,
           "prev_close": 100.0, "prev_close_date": YESTERDAY,
           "morning_open": 100.0, "morning_open_date": TODAY,
           "swing_high": 100.0, "ltp": 100.0, "bought_date": "2020-01-01",
           "enabled": True}
    rec.update(over)
    return db.upsert_symbol(rec)


def test_engine_auto_fall_sell_and_buyback_in_window(tmp_path, monkeypatch):
    db, eng = _engine(tmp_path, monkeypatch, "09:30")
    _holding(db)
    eng.paper._scenarios["TESTCO"] = [97.90]  # -2.1% vs open -> auto sell
    asyncio.run(eng.step_all_symbols())
    sym = db.get_symbol("TESTCO")
    assert sym["state"] == "DOWNRUN_WAITING" and sym["quantity"] == 0
    assert sym["rebuy_mode"] == "FALL_SELLOFF"
    assert db.list_pending_approvals("PENDING") == []
    orders = db.list_orders(10)
    assert len(orders) == 1 and orders[0]["side"] == "SELL" and orders[0]["mode"] == "PAPER"
    # Fall finishes at 95, then +1% rise trigger 95.95: auto buy-back.
    db.upsert_symbol({"symbol": "TESTCO", "trough_price": 95.0, "ltp": 95.0})
    eng.paper._scenarios["TESTCO"] = [96.0]
    asyncio.run(eng.step_all_symbols())
    sym = db.get_symbol("TESTCO")
    assert sym["state"] == "HOLDING" and sym["quantity"] > 100
    assert db.list_pending_approvals("PENDING") == []
    assert len(db.list_orders(10)) == 2


def test_engine_fall_sell_after_10_needs_approval(tmp_path, monkeypatch):
    db, eng = _engine(tmp_path, monkeypatch, "10:30")
    _holding(db)
    eng.paper._scenarios["TESTCO"] = [97.90]
    asyncio.run(eng.step_all_symbols())
    assert db.list_orders(10) == []  # nothing executed
    pending = db.list_pending_approvals("PENDING")
    assert len(pending) == 1
    assert pending[0]["action_type"] == "FALL_SELL" and pending[0]["side"] == "SELL"
    assert db.get_symbol("TESTCO")["quantity"] == 100


def test_engine_watchlist_never_trades(tmp_path, monkeypatch):
    db, eng = _engine(tmp_path, monkeypatch, "09:30")
    _holding(db, symbol="WATCHCO", source="WATCHLIST", state="IDLE_CASH",
             quantity=0, avg_entry_price=None, cost_basis_price=None)
    eng.paper._scenarios["WATCHCO"] = [90.0]  # -10% crash: still no trade
    asyncio.run(eng.step_all_symbols())
    assert db.list_orders(10) == []
    assert db.list_pending_approvals("PENDING") == []
    snap = eng.build_snapshot()
    watch = [s for s in snap["symbols"] if s["symbol"] == "WATCHCO"][0]
    assert watch["trading_eligible"] is False
    assert "update only" in watch["watchlist_alert"]


def test_engine_paused_symbol_frozen(tmp_path, monkeypatch):
    db, eng = _engine(tmp_path, monkeypatch, "09:30")
    _holding(db, enabled=False, ltp=124.87)
    for _ in range(5):
        asyncio.run(eng.step_all_symbols())
    sym = db.get_symbol("TESTCO")
    assert sym["ltp"] == 124.87 and sym["quantity"] == 100 and sym["state"] == "HOLDING"
    assert db.list_orders(10) == []
    assert db.list_pending_approvals("PENDING") == []
    snap = eng.build_snapshot()
    assert snap["symbols"][0]["paused"] is True


def test_engine_add_symbol_paused(tmp_path, monkeypatch):
    db, eng = _engine(tmp_path, monkeypatch, "09:30")
    rec = eng.add_symbol("PAUSEDCO", "PORTFOLIO", 124.87, "Equity", 276, 130.33,
                         None, "NSE", enabled=False)
    assert rec["enabled"] is False and rec["state"] == "HOLDING"
    assert rec["quantity"] == 276 and rec["avg_entry_price"] == 130.33
    assert rec["prev_close_date"] is None and rec["morning_open_date"] is None
