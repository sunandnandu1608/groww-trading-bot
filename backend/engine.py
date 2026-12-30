from __future__ import annotations

import asyncio
import math
import random
import secrets
import threading
import time
import uuid
from datetime import timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from backend.config import (
    APPROVAL_EXPIRY_MINUTES, estimate_cnc_charges, is_auto_fall_window,
    is_in_nse_hours, is_trading_day, now_ist, redact_error, tick_align,
)
from backend.database import Database
from backend.groww_adapter import GrowwLiveAdapter, PaperSimAdapter
from backend.indicators import analyze_indicators
from backend.rule_parser import parse_natural_rule
from backend.scanner import scan_candidates
from backend.strategy import effective_rules, evaluate_symbol
from backend.telegram_notifier import TelegramApprovalNotifier
from backend.validation import validate_rule_patch, validate_symbol

DEMO_SOURCES = {"DEMO", "DEMO_SCANNER"}
REJECTION_COOLDOWN_SEC = 15 * 60

_DEFAULT_INDICES: List[Dict[str, Any]] = [
    {"symbol": "NIFTY 50", "exchange": "NSE", "prev_close": 24180.50, "value": 24295.35, "vol": 0.00075},
    {"symbol": "SENSEX", "exchange": "BSE", "prev_close": 79840.20, "value": 80212.80, "vol": 0.00072},
    {"symbol": "NIFTY BANK", "exchange": "NSE", "prev_close": 52110.40, "value": 52348.75, "vol": 0.00095},
    {"symbol": "NIFTY IT", "exchange": "NSE", "prev_close": 43620.15, "value": 43498.60, "vol": 0.0011},
    {"symbol": "MIDCAP 100", "exchange": "NSE", "prev_close": 57420.80, "value": 57690.15, "vol": 0.00115},
    {"symbol": "NIFTY NEXT 50", "exchange": "NSE", "prev_close": 69850.00, "value": 70112.40, "vol": 0.0010},
    {"symbol": "NIFTY FMCG", "exchange": "NSE", "prev_close": 56940.30, "value": 57085.20, "vol": 0.00065},
    {"symbol": "NIFTY PHARMA", "exchange": "NSE", "prev_close": 22915.70, "value": 23064.10, "vol": 0.0009},
    {"symbol": "INDIA VIX", "exchange": "NSE", "prev_close": 14.28, "value": 13.94, "vol": 0.0045},
]


class TradingEngine:
    """Strategy loop + execution choke point.

    Safety invariants: manual approval for every order EXCEPT the fall
    sell-buyback rule inside the hardcoded 09:15-10:00 IST window (engine
    re-verifies rule + window before auto-executing); trading rules apply
    only to owned stocks, watchlist/scanner are updates-only; approvals are
    mode-bound and expire; execution revalidates session, caps,
    cash, quantity and price; broker fills (not signals) drive state; unknown
    broker status mutates nothing and pauses trading; fake/simulator/scanner
    data never drives LIVE orders."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.paper = PaperSimAdapter()
        self.groww = GrowwLiveAdapter()
        self.telegram = TelegramApprovalNotifier(db=db)
        self.tick_interval_sec: float = 1.6
        self.auto_tick: bool = True
        self.bypass_morning_window_in_paper: bool = False  # paper signals respect session by default
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._subscribers: Set[Callable[[Dict[str, Any]], Any]] = set()
        self._latest_indicators: Dict[str, Dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self._sync_lock = threading.RLock()
        self._idx_rng = random.Random(101)
        self._indices = self._init_indices()
        self.last_heartbeat: Optional[str] = None
        self.live_blockers: List[str] = []
        self._startup_reconcile()
        for sym in self.db.list_symbols():
            if sym.get("source") in DEMO_SOURCES:
                bars = self.paper.get_candles(sym["symbol"], sym["ltp"] or 100.0, sym["prev_close"] or 100.0)
                self._latest_indicators[sym["symbol"]] = analyze_indicators(bars)

    # --- startup / indices ---
    def _startup_reconcile(self) -> None:
        self.db.expire_pending_approvals("2999-01-01T00:00:00+05:30")
        self.db.cancel_pending_approvals()
        ambiguous = [o for o in self.db.list_orders(200)
                     if o.get("intent_status") in ("SENT", "UNKNOWN", "OPEN", "PARTIAL")]
        executing = self.db.list_pending_approvals("EXECUTING", 50)
        if ambiguous or executing:
            self.db.set_setting("paused", True)
            self.db.log_event("ERROR", "RECONCILE", None,
                              f"{len(ambiguous)} ambiguous order(s) / {len(executing)} executing "
                              "approval(s) from before restart — paused; reconcile with broker "
                              "before resuming. No blind retry.")
        self.db.set_setting("mode", "PAPER")

    def _init_indices(self) -> List[Dict[str, Any]]:
        out = []
        for item in _DEFAULT_INDICES:
            pc, cur, vol = float(item["prev_close"]), float(item["value"]), float(item["vol"])
            spark, p = [], pc
            for i in range(19):
                drift = (cur - p) / max(20 - i, 2) * 0.45
                p = max(1.0, p + drift + p * self._idx_rng.gauss(0.0, vol * 1.4))
                spark.append(round(p, 2))
            spark.append(round(cur, 2))
            out.append({"symbol": item["symbol"], "exchange": item["exchange"],
                        "prev_close": pc, "value": cur, "open": spark[0],
                        "high": max(spark), "low": min(spark), "vol": vol, "spark": spark})
        return out

    def _tick_indices(self) -> None:
        for idx in self._indices:
            delta = idx["value"] * self._idx_rng.gauss(0.0, idx["vol"])
            nxt = max(1.0, round(idx["value"] + delta, 2))
            max_drift = idx["prev_close"] * (0.18 if idx["symbol"] == "INDIA VIX" else 0.032)
            if abs(nxt - idx["prev_close"]) > max_drift:
                nxt = round(idx["value"] - delta * 0.8, 2)
            idx["value"] = nxt
            idx["high"] = max(idx["high"], nxt)
            idx["low"] = min(idx["low"], nxt)
            idx["spark"].append(nxt)
            idx["spark"] = idx["spark"][-24:]

    def _serialize_indices(self, mode: str) -> List[Dict[str, Any]]:
        # No real index feed exists; always labelled SIM, never LIVE.
        out = []
        for idx in self._indices:
            chg = round(idx["value"] - idx["prev_close"], 2)
            out.append({"symbol": idx["symbol"], "exchange": idx["exchange"],
                        "value": round(idx["value"], 2), "prev_close": round(idx["prev_close"], 2),
                        "open": round(idx["open"], 2), "high": round(idx["high"], 2),
                        "low": round(idx["low"], 2), "change": chg,
                        "change_pct": round(chg / idx["prev_close"] * 100.0, 2) if idx["prev_close"] else 0.0,
                        "spark": list(idx["spark"]), "data_mode": "SIM"})
        return out

    def subscribe(self, callback: Callable[[Dict[str, Any]], Any]) -> None:
        self._subscribers.add(callback)

    def unsubscribe(self, callback: Callable[[Dict[str, Any]], Any]) -> None:
        self._subscribers.discard(callback)

    async def _handle_telegram_decision(self, action: str, approval_id: int,
                                        nonce: Optional[str] = None) -> Tuple[bool, str]:
        item = self.db.get_pending_approval(approval_id)
        if not item or item["status"] != "PENDING":
            return False, "Approval no longer pending."
        if item.get("nonce") and nonce != item["nonce"]:
            return False, "Approval button expired/invalid."
        if action == "approve":
            ok, msg = await asyncio.to_thread(self.approve_pending, approval_id)
        else:
            ok, msg = await asyncio.to_thread(self.reject_pending, approval_id)
        await self.broadcast()
        return ok, msg

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._supervise())
        self.telegram.start_polling(self._handle_telegram_decision)

    async def stop(self) -> None:
        self._running = False
        self.groww.stop_live_feed()
        await self.telegram.stop_polling()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _supervise(self) -> None:
        while self._running:
            try:
                await self._loop()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.db.log_event("ERROR", "ENGINE", None,
                                  f"Engine loop crashed, restarting: {redact_error(exc)}")
                await asyncio.sleep(2.0)

    async def _loop(self) -> None:
        while self._running:
            try:
                if self.auto_tick:
                    await self.step_all_symbols()
                self.last_heartbeat = now_ist().isoformat()
            except Exception as exc:
                self.db.log_event("ERROR", "ENGINE", None, f"Engine tick error: {redact_error(exc)}")
            await asyncio.sleep(max(0.3, self.tick_interval_sec))

    async def broadcast(self, payload: Optional[Dict[str, Any]] = None) -> None:
        data = payload or self.build_snapshot()
        dead = []
        for cb in list(self._subscribers):
            try:
                res = cb(data)
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                dead.append(cb)
        for cb in dead:
            self._subscribers.discard(cb)

    # --- daily rollover ---
    def _daily_rollover_if_needed(self) -> None:
        today = now_ist().strftime("%Y-%m-%d")
        if self.db.get_setting("daily_date") == today:
            return
        self.db.set_setting("daily_date", today)
        self.db.set_setting("daily_orders_count", 0)
        self.db.set_setting("daily_realized_pnl", 0.0)
        self.db.cancel_pending_approvals()
        for sym in self.db.list_symbols():
            if not sym.get("enabled", True):
                continue  # paused symbols stay frozen across rollover
            updates: Dict[str, Any] = {"symbol": sym["symbol"]}
            if sym.get("ltp"):
                updates["prev_close"] = sym["ltp"]
                from datetime import date as _d, timedelta as _td
                updates["prev_close_date"] = (_d.fromisoformat(today) - _td(days=1)).isoformat()
            updates["morning_open_date"] = None
            updates["swing_high_date"] = None
            if sym["state"] == "UPRUN_TRAILING" and sym.get("arm_date") != today:
                updates.update({"state": "HOLDING", "peak_price": None, "arm_date": None,
                                "arm_reference_price": None, "arm_floor_price": None,
                                "arm_reference_type": None})
            elif sym["state"] == "DIP_TRAILING":
                updates.update({"state": "IDLE_CASH", "dip_trough_price": None, "dip_arm_date": None})
            elif sym["state"] == "DOWNRUN_WAITING" and sym.get("sold_date") != today \
                    and sym.get("rebuy_mode") == "PEAK_TRAIL":
                updates.update({"state": "IDLE_CASH", "sold_price": None, "proceeds_capital": 0.0,
                                "trough_price": None, "rebuy_mode": None, "sold_date": None})
            # FALL_SELLOFF buy-back carries: sold_price/proceeds/trough persist.
            if sym.get("anchor_source") == "SCANNER_PREV_CLOSE" and sym.get("anchor_date") != today:
                updates.update({"anchor_buy_price": None, "anchor_date": None, "anchor_source": None})
            self.db.upsert_symbol(updates)
        self.db.log_event("INFO", "SYSTEM", None, f"Daily rollover for {today}: approvals expired, arm states reset.")

    # --- snapshot / enrichment ---
    def _enrich_symbol(self, sym: Dict[str, Any], global_rules: Dict[str, Any],
                       pending_symbols: Optional[Set[str]] = None) -> Dict[str, Any]:
        cfg = effective_rules(global_rules, sym)
        ltp = float(sym.get("ltp") or 0.0)
        avg_entry = sym.get("avg_entry_price")
        qty = int(sym.get("quantity") or 0)
        peak, sold, trough = sym.get("peak_price"), sym.get("sold_price"), sym.get("trough_price")
        today = now_ist().strftime("%Y-%m-%d")
        prev_close = float(sym.get("prev_close") or 0.0) \
            if sym.get("prev_close_date") and str(sym["prev_close_date"]) < today else 0.0
        morning_open = float(sym.get("morning_open") or 0.0) \
            if sym.get("morning_open_date") == today else 0.0
        arm_floor = sym.get("arm_floor_price")
        arm_price = round(float(arm_floor), 2) if arm_floor else None
        trail_exit_price = round(peak * (1 - float(cfg["trail_exit_drop_pct"]) / 100.0), 2) if peak else None
        eff_trail = max(trail_exit_price, arm_price) if (
            trail_exit_price is not None and arm_price is not None
            and cfg.get("sell_if_below_profit_arm", True)) else trail_exit_price
        rebuy_mode = sym.get("rebuy_mode")
        if rebuy_mode in ("FALL_SELLOFF", "MORNING_SELLOFF"):
            rebuy_trigger = round(min(float(sold), float(trough) * (1 + float(cfg["fall_rebuy_rebound_pct"]) / 100.0)), 2) \
                if trough and sold else None
        elif trough:
            rebuy_trigger = round(float(trough) * (1 + float(cfg["rebound_buy_pct"]) / 100.0), 2)
        else:
            rebuy_trigger = None
        ind = self._latest_indicators.get(sym["symbol"]) or {
            "conviction_score": None, "sizing_multiplier": 0.0, "data_sufficient": False,
            "signal_summary": ["No indicator data yet"]}
        bought_date = sym.get("bought_date")
        days_since = 0
        if bought_date:
            try:
                from datetime import date as _d
                days_since = max(0, (now_ist().date() - _d.fromisoformat(bought_date)).days)
            except Exception:
                days_since = 0
        watch_only = str(sym.get("source") or "").upper() in ("WATCHLIST", "SCANNER", "DEMO_SCANNER")
        trading_eligible = (not watch_only) and (
            (qty > 0 and bool(avg_entry)) or sym["state"] == "DOWNRUN_WAITING")
        day_pct = round((ltp - prev_close) / prev_close * 100.0, 2) if prev_close else None
        open_pct = round((ltp - morning_open) / morning_open * 100.0, 2) if morning_open else None
        alert = None
        if watch_only or not trading_eligible:
            bits = []
            if day_pct is not None:
                bits.append(f"{day_pct:+.2f}% vs prev close")
            if open_pct is not None:
                bits.append(f"{open_pct:+.2f}% vs open")
            alert = "Watchlist update only (no trading)" + (f": {', '.join(bits)}" if bits else "")
        bars = self.paper.get_candles(sym["symbol"], ltp or 100.0, prev_close or 100.0) \
            if sym.get("source") in DEMO_SOURCES else []
        return {
            **sym,
            "effective_rules": cfg,
            "paused": not bool(sym.get("enabled", True)),
            "reference_price": morning_open or prev_close or (float(avg_entry) if avg_entry else 0.0),
            "is_same_day": bool(bought_date) and bought_date == today and qty > 0,
            "trading_eligible": trading_eligible,
            "watchlist_alert": alert,
            "day_change": round(ltp - prev_close, 2) if prev_close else 0.0,
            "day_change_pct": day_pct if day_pct is not None else 0.0,
            "open_change": round(ltp - morning_open, 2) if morning_open else 0.0,
            "open_change_pct": open_pct if open_pct is not None else 0.0,
            "entry_pnl_diff": round(ltp - float(avg_entry), 2) if avg_entry and qty else 0.0,
            "entry_pnl_pct": round((ltp - float(avg_entry)) / float(avg_entry) * 100.0, 2) if avg_entry and qty else 0.0,
            "unrealized_pnl": round((ltp - float(avg_entry)) * qty, 2) if avg_entry and qty else 0.0,
            "drop_from_peak_pct": round((peak - ltp) / peak * 100.0, 2) if peak else None,
            "rebound_from_trough_pct": round((ltp - trough) / trough * 100.0, 2) if trough else None,
            "days_since_buy": days_since,
            "has_pending_approval": (sym["symbol"] in pending_symbols) if pending_symbols is not None
                                    else self.db.has_pending_approval(sym["symbol"]),
            "levels": {
                "arm_price": arm_price, "trail_exit_price": trail_exit_price,
                "effective_trail_exit_price": eff_trail,
                "emergency_sl_price": round(avg_entry * (1 - float(cfg["emergency_sl_pct"]) / 100.0), 2) if avg_entry else None,
                "fall_sell_price": round(morning_open * (1 - float(cfg["fall_sell_from_open_pct"]) / 100.0), 2) if morning_open else None,
                "open_dip_sell_price": round(morning_open * (1 - float(cfg["fall_sell_from_open_pct"]) / 100.0), 2) if morning_open else None,
                "rebuy_trigger_price": rebuy_trigger,
                "sold_price": sold,
            },
            "indicators": ind,
            "active_scenario": self.paper.active_scenario(sym["symbol"]) if sym.get("source") in DEMO_SOURCES else None,
            "position_value": round(qty * ltp, 2),
            "chart_closes": [round(float(b["close"]), 2) for b in bars[-55:]],
        }

    def build_snapshot(self) -> Dict[str, Any]:
        rules = self.db.get_rules()
        mode = self.db.get_setting("mode", "PAPER")
        cash = float(self.db.get_setting("paper_cash", 0.0))
        starting_cash = float(self.db.get_setting("starting_cash", 500000.0))
        pendings = self.db.list_pending_approvals("PENDING", 30)
        pending_symbols = {p["symbol"] for p in pendings}
        symbols = [self._enrich_symbol(s, rules, pending_symbols) for s in self.db.list_symbols()]
        invested = sum(s["position_value"] for s in symbols)
        dt = now_ist()
        return {
            "timestamp_ist": dt.strftime("%Y-%m-%d %H:%M:%S IST"),
            "in_nse_hours": is_in_nse_hours(dt),
            "in_morning_window": is_auto_fall_window(dt),  # fall auto window 09:15-10:00 IST
            "in_auto_fall_window": is_auto_fall_window(dt),
            "mode": mode,
            "paused": bool(self.db.get_setting("paused", False)),
            "kill_switch": bool(self.db.get_setting("kill_switch", False)),
            "auto_tick": self.auto_tick,
            "tick_interval_sec": self.tick_interval_sec,
            "bypass_morning_window_in_paper": self.bypass_morning_window_in_paper,
            "daily_orders_count": self.db.orders_today_count(),
            "daily_realized_pnl": float(self.db.get_setting("daily_realized_pnl", 0.0)),
            "indices": self._serialize_indices(mode),
            "portfolio": {
                "cash_available": round(cash, 2), "starting_cash": round(starting_cash, 2),
                "invested_value": round(invested, 2),
                "pending_rebuy_pool": round(sum(float(s.get("proceeds_capital") or 0)
                                                for s in symbols if s["state"] == "DOWNRUN_WAITING"), 2),
                "total_equity": round(cash + invested, 2),
                "unrealized_pnl": round(sum(s["unrealized_pnl"] for s in symbols), 2),
                "realized_pnl": round(sum(float(s.get("realized_pnl") or 0) for s in symbols), 2),
                "cycles_completed": sum(int(s.get("cycles_completed") or 0) for s in symbols),
                "extra_shares_gained": sum(int(s.get("extra_shares_gained") or 0) for s in symbols),
                "cash_label": "PAPER cash (indicative)" if mode == "PAPER" else "Paper cash — live funds not fetched; re-buys capped by proceeds",
            },
            "state_counts": {st: sum(1 for s in symbols if s["state"] == st) for st in
                             ("HOLDING", "DIP_TRAILING", "UPRUN_TRAILING", "DOWNRUN_WAITING", "IDLE_CASH", "STOPPED_COOLDOWN")},
            "rules": rules,
            "symbols": symbols,
            "pending_approvals": pendings,
            "orders": self.db.list_orders(40),
            "cycles": self.db.list_cycles(30),
            "events": self.db.list_events(50),
            "rule_history": self.db.list_rule_history(20),
            "groww_status": self.groww.status(),
            "telegram_status": self.telegram.status(),
            "health": {"last_heartbeat": self.last_heartbeat, "live_blockers": self.live_blockers},
        }

    # --- mode control ---
    def set_mode(self, mode: str, confirm: bool = False) -> Tuple[bool, str]:
        mode = mode.upper()
        if mode not in ("PAPER", "LIVE"):
            return False, "Mode must be PAPER or LIVE."
        with self._sync_lock:
            current = self.db.get_setting("mode", "PAPER")
            if mode == current:
                return True, f"Already in {mode} mode."
            if mode == "LIVE":
                if not confirm:
                    return False, "Switching to LIVE requires explicit confirmation."
                blockers = []
                status = self.groww.status()
                if not status["live_ready"]:
                    blockers.append("Groww not live-ready (SDK/credentials/static-IP registration/expected IP).")
                if not status["connected"]:
                    blockers.append("Groww client not connected.")
                ok_ip, ip_msg = self.groww.verify_egress_ip()
                if not ok_ip:
                    blockers.append(ip_msg)
                if not self.db.get_setting("holdings_synced_at"):
                    blockers.append("Holdings not synced/confirmed from Groww yet.")
                demo = [s["symbol"] for s in self.db.list_symbols() if s.get("source") in DEMO_SOURCES]
                if demo:
                    blockers.append(f"Demo symbols present ({', '.join(demo)}) — remove them before LIVE.")
                ambiguous = [o for o in self.db.list_orders(200)
                             if o.get("intent_status") in ("SENT", "UNKNOWN", "OPEN", "PARTIAL")]
                if ambiguous:
                    blockers.append("Ambiguous/open orders need reconciliation first.")
                self.live_blockers = blockers
                if blockers:
                    return False, "LIVE blocked: " + " ".join(blockers)
            self.db.cancel_pending_approvals()
            self.db.set_setting("mode", mode)
            if mode == "PAPER":
                self.groww.stop_live_feed()
            else:
                syms = [s["symbol"] for s in self.db.list_symbols()]
                self.groww.start_live_feed(syms)
            self.db.log_event("WARN", "MODE", None, f"Mode switched to {mode}; pending approvals cancelled.")
            return True, f"Mode switched to {mode}. Pending approvals cancelled; fresh signals required."

    # --- execution choke point ---
    def _loss_kill_active(self, rules: Dict[str, Any]) -> bool:
        starting = float(self.db.get_setting("starting_cash", 500000.0))
        daily_pnl = float(self.db.get_setting("daily_realized_pnl", 0.0))
        unrealized = sum((float(s.get("ltp") or 0) - float(s.get("avg_entry_price") or 0)) * int(s.get("quantity") or 0)
                         for s in self.db.list_symbols() if s.get("avg_entry_price") and s.get("quantity"))
        limit = starting * float(rules.get("daily_loss_kill_pct", 5.0)) / 100.0
        return (daily_pnl + min(0.0, unrealized)) <= -limit

    def _execute_order(self, sym: Dict[str, Any], side: str, qty: int, price: float,
                       reason: str, state_before: str, state_after: str, is_rebuy: bool,
                       is_emergency_sl: bool, charges: float, rules: Dict[str, Any],
                       is_dip_add: bool = False, approval_id: Optional[int] = None,
                       limit_price: Optional[float] = None,
                       manual: bool = False) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Single choke point. Returns (ok, message, fill_info). State/cash/PnL
        mutate only from confirmed fills (full or partial)."""
        with self._sync_lock:
            mode = self.db.get_setting("mode", "PAPER")
            side = side.upper()
            if side not in ("BUY", "SELL") or qty <= 0 or not (price > 0) or not math.isfinite(price):
                return False, "Invalid order parameters.", None
            if self.db.get_setting("kill_switch"):
                return False, "Kill switch active — clear it before any order (including manual sell).", None
            if self.db.get_setting("paused") and not manual:
                return False, "Bot paused.", None
            if mode == "LIVE":
                if sym.get("source") in DEMO_SOURCES:
                    return False, "Demo symbol cannot trade LIVE.", None
                if not is_in_nse_hours(now_ist()):
                    return False, "Outside NSE session — LIVE order blocked.", None
                fresh = self.groww.get_cached_ltp(sym["symbol"], exchange=sym.get("exchange", "NSE"))
                if fresh is None:
                    return False, "No fresh broker price — LIVE order blocked.", None
            orders_today = self.db.orders_today_count()
            if orders_today >= int(rules.get("max_daily_orders", 40)) and side == "BUY":
                return False, "Daily order cap reached — buy blocked (sells still allowed).", None
            if side == "BUY" and self._loss_kill_active(rules):
                return False, "Daily loss kill active — buy blocked.", None
            held = int(sym.get("quantity") or 0)
            if side == "SELL" and qty > held:
                return False, f"Sell qty {qty} exceeds holding {held}.", None
            # caps / cash
            pendings = [p for p in self.db.list_pending_approvals("PENDING", 100)
                        if p["id"] != approval_id]
            if side == "BUY":
                if price * qty > float(rules.get("max_capital_per_stock", 60000.0)) + 1e-6:
                    return False, "Rs 60,000/stock cap would be breached.", None
                # Position cap applies to NEW positions only; a proceeds
                # buy-back of an existing holding is never blocked by it
                # (Sunand may hold more than max_open_positions).
                if not is_rebuy and held == 0:
                    open_count = sum(1 for s in self.db.list_symbols() if int(s.get("quantity") or 0) > 0)
                    reserved_slots = sum(1 for p in pendings if p.get("reserved_slot"))
                    if open_count + reserved_slots >= int(rules.get("max_open_positions", 8)):
                        return False, "Max open positions (incl. pending reservations) reached.", None
                est_net = price * qty + estimate_cnc_charges("BUY", price, qty, True)
                if mode == "PAPER":
                    reserved = sum(float(p.get("reserved_cash") or 0) for p in pendings)
                    cash = float(self.db.get_setting("paper_cash", 0.0))
                    if est_net > cash - reserved + 1e-6:
                        return False, "Insufficient paper cash (incl. pending reservations).", None
                elif is_rebuy:
                    if est_net > float(sym.get("proceeds_capital") or 0) + 1e-6:
                        return False, "Re-buy exceeds proceeds pool.", None
                elif float(rules.get("base_order_capital", 0.0)) <= 0:
                    return False, "Base capital Rs 0 — no fresh-capital LIVE buys.", None
                else:
                    return False, ("LIVE fresh-capital buys blocked: no verified broker funds "
                                   "source. Re-buys from proceeds remain available."), None
            limit_buf = float(rules.get("limit_protection_pct", 0.35))
            if limit_price is None:
                raw = price * (1 + limit_buf / 100.0) if side == "BUY" else price * (1 - limit_buf / 100.0)
                limit_price = tick_align(raw, side)
            client_order_id = f"bot-{uuid.uuid4().hex}"
            order_ref = f"ORD-{uuid.uuid4().hex[:12]}-{sym['symbol'][:4]}"
            # Persist intent BEFORE broker call (idempotency/audit).
            self.db.record_order({
                "order_ref": order_ref, "broker_order_id": None, "mode": mode,
                "symbol": sym["symbol"], "exchange": sym.get("exchange", "NSE"), "side": side,
                "order_type": "LIMIT", "product": "CNC", "quantity": qty, "price": price,
                "trigger_reason": reason, "state_before": state_before, "state_after": state_after,
                "gross_value": round(price * qty, 2), "charges": charges,
                "net_value": round(price * qty - charges, 2) if side == "SELL" else round(price * qty + charges, 2),
                "status": "INTENT", "client_order_id": client_order_id,
                "approval_id": approval_id, "intent_status": "SENT",
            })
            try:
                if mode == "LIVE":
                    resp = self.groww.place_order(sym["symbol"], side, qty, price,
                                                  sym.get("exchange", "NSE"), limit_buf)
                    # place_order recomputes limit from price; ensure it equals approved limit
                    if abs(float(resp.get("limit_price", limit_price)) - limit_price) > 0.001:
                        self.db.log_event("WARN", "ORDER", sym["symbol"],
                                          "Broker limit differs from approved limit — flagged.")
                else:
                    resp = self.paper.place_order(sym["symbol"], side, qty, price, limit_buf)
            except Exception as exc:
                self.db.update_order(order_ref, status="UNKNOWN", intent_status="UNKNOWN",
                                     broker_status="EXCEPTION")
                self.db.set_setting("paused", True)
                msg = (f"{side} outcome UNKNOWN ({redact_error(exc)}). Paused; reconcile with "
                       "broker before any retry — do not blind-retry.")
                self.db.log_event("ERROR", "ORDER", sym["symbol"], msg)
                return False, msg, None
            normalized = resp.get("normalized_status", "UNKNOWN")
            if normalized in ("OPEN", "PARTIAL") and mode == "LIVE":
                polled = self.groww.poll_order_status(resp.get("broker_order_id") or "", qty, limit_price)
                if polled:
                    resp, normalized = polled, polled.get("normalized_status", "UNKNOWN")
            filled_qty = int(resp.get("filled_qty") or 0)
            fill_price = resp.get("fill_price")
            self.db.update_order(order_ref, broker_order_id=resp.get("broker_order_id"),
                                 status=str(resp.get("status", normalized)),
                                 broker_status=str(resp.get("status", "")),
                                 filled_qty=filled_qty,
                                 avg_fill_price=float(fill_price) if fill_price else None,
                                 intent_status=normalized)
            if normalized in ("REJECTED", "CANCELLED"):
                self.db.log_event("WARN", "ORDER", sym["symbol"],
                                  f"{side} {normalized} by broker — no state/cash change.")
                return False, f"Broker {normalized.lower()} the order; nothing changed.", None
            if normalized == "UNKNOWN" or (normalized == "OPEN" and filled_qty == 0):
                self.db.set_setting("paused", True)
                msg = (f"Order {normalized} at broker — paused for reconciliation; "
                       "holdings/cash unchanged, no blind retry.")
                self.db.log_event("ERROR", "ORDER", sym["symbol"], msg)
                return False, msg, None
            if filled_qty <= 0 or not fill_price:
                self.db.set_setting("paused", True)
                return False, "Ambiguous fill — paused for reconciliation.", None
            fill_price = float(fill_price)
            fill_charges = estimate_cnc_charges(side, fill_price, filled_qty, True)
            gross = round(fill_price * filled_qty, 2)
            net = round(gross - fill_charges, 2) if side == "SELL" else round(gross + fill_charges, 2)
            self.db.update_order(order_ref, gross_value=gross, charges=fill_charges, net_value=net)
            today = now_ist().strftime("%Y-%m-%d")
            if side == "SELL":
                if mode == "PAPER":
                    cash = float(self.db.get_setting("paper_cash", 0.0)) + net
                    self.db.set_setting("paper_cash", round(cash, 2))
                cost_basis = float(sym.get("cost_basis_price") or sym.get("avg_entry_price") or fill_price)
                trade_pnl = round(net - cost_basis * filled_qty, 2)
                daily = float(self.db.get_setting("daily_realized_pnl", 0.0))
                self.db.set_setting("daily_realized_pnl", round(daily + trade_pnl, 2))
                sym["realized_pnl"] = round(float(sym.get("realized_pnl") or 0) + trade_pnl, 2)
                remaining = held - filled_qty
                if remaining > 0:
                    # Partial sell: stay owned; proceeds locked in cash, no rebuy state.
                    self.db.upsert_symbol({"symbol": sym["symbol"], "quantity": remaining,
                                           "state": "HOLDING", "peak_price": None, "arm_date": None,
                                           "realized_pnl": sym["realized_pnl"]})
                    self.db.log_event("WARN", "ORDER", sym["symbol"],
                                      f"Partial sell {filled_qty}/{qty} @ Rs {fill_price:.2f}; "
                                      f"{remaining} remain HOLDING.")
                    return True, f"Partially sold {filled_qty}/{qty}; {remaining} remain.", \
                        {"filled_qty": filled_qty, "fill_price": fill_price, "net": net, "partial": True}
                if not is_emergency_sl and not manual:
                    self.db.open_cycle(sym["symbol"], order_ref,
                                       float(sym.get("avg_entry_price") or fill_price),
                                       float(sym.get("peak_price") or fill_price),
                                       fill_price, filled_qty, net)
                self.db.log_event("WARN" if is_emergency_sl else "TRADE",
                                  "EMERGENCY_SL" if is_emergency_sl else "SELL",
                                  sym["symbol"], reason,
                                  {"qty": filled_qty, "price": fill_price, "net_proceeds": net,
                                   "trade_pnl": trade_pnl, "charges": fill_charges})
                return True, f"Sold {filled_qty} @ Rs {fill_price:.2f}.", \
                    {"filled_qty": filled_qty, "fill_price": fill_price, "net": net, "partial": False}
            # BUY fill
            if mode == "PAPER":
                cash = max(0.0, float(self.db.get_setting("paper_cash", 0.0)) - net)
                self.db.set_setting("paper_cash", round(cash, 2))
            if is_rebuy:
                closed = self.db.close_open_cycle(sym["symbol"], order_ref,
                                                  float(sym.get("trough_price") or fill_price),
                                                  fill_price, filled_qty)
                extra = int(closed["extra_shares"]) if closed else 0
                sym["cycles_completed"] = int(sym.get("cycles_completed") or 0) + 1
                sym["extra_shares_gained"] = int(sym.get("extra_shares_gained") or 0) + extra
                self.db.log_event("TRADE", "REBUY", sym["symbol"],
                                  f"{reason} ({extra:+d} extra shares)", 
                                  {"qty": filled_qty, "price": fill_price, "charges": fill_charges})
            else:
                self.db.log_event("TRADE", "BUY", sym["symbol"], reason,
                                  {"qty": filled_qty, "price": fill_price, "cost": net,
                                   "charges": fill_charges})
            partial = filled_qty < qty
            return True, f"Bought {filled_qty} @ Rs {fill_price:.2f}." + (" (partial)" if partial else ""), \
                {"filled_qty": filled_qty, "fill_price": fill_price, "net": net, "partial": partial}

    # --- main tick ---
    async def step_all_symbols(self) -> Dict[str, Any]:
        async with self._lock:
            snapshot = await asyncio.to_thread(self._step_sync)
        await self.broadcast(snapshot)
        return snapshot

    def _step_sync(self) -> Dict[str, Any]:
        with self._sync_lock:
            self._daily_rollover_if_needed()
            self.db.expire_pending_approvals()
            self._tick_indices()
            rules = self.db.get_rules()
            mode = self.db.get_setting("mode", "PAPER")
            paused = bool(self.db.get_setting("paused", False))
            kill = bool(self.db.get_setting("kill_switch", False))
            raw_syms = self.db.list_symbols()
            pendings = self.db.list_pending_approvals("PENDING", 100)
            reserved_cash = sum(float(p.get("reserved_cash") or 0) for p in pendings)
            reserved_slots = sum(1 for p in pendings if p.get("reserved_slot"))
            open_count = sum(1 for s in raw_syms if int(s.get("quantity") or 0) > 0) + reserved_slots
            paper_cash = float(self.db.get_setting("paper_cash", 0.0))
            available_cash = max(0.0, paper_cash - reserved_cash) if mode == "PAPER" else 0.0
            # LIVE: fresh buys blocked by base-0/funds gate in _execute_order;
            # rebuys use proceeds pool. Strategy cash cap uses proceeds via alloc.
            if mode == "LIVE":
                available_cash = sum(float(s.get("proceeds_capital") or 0) for s in raw_syms)
            orders_remaining = max(0, int(rules.get("max_daily_orders", 40)) - self.db.orders_today_count())
            loss_kill = self._loss_kill_active(rules)
            cooldowns = self.db.get_setting("rejection_cooldowns", {}) or {}
            now_ts = time.time()
            for sym in raw_syms:
                symbol = sym["symbol"]
                try:
                    self._step_symbol(sym, rules, mode, paused, kill, available_cash,
                                      open_count, orders_remaining, loss_kill, cooldowns, now_ts)
                except Exception as exc:
                    self.db.log_event("ERROR", "ENGINE", symbol,
                                      f"Symbol step failed, others continue: {redact_error(exc)}")
            return self.build_snapshot()

    def _step_symbol(self, sym, rules, mode, paused, kill, available_cash,
                     open_count, orders_remaining, loss_kill, cooldowns, now_ts) -> None:
        symbol = sym["symbol"]
        if not sym.get("enabled", True):
            return  # per-symbol paused: frozen — no tick, signal, approval or alert
        is_demo = sym.get("source") in DEMO_SOURCES
        if mode == "LIVE":
            if is_demo:
                return  # demo never drives LIVE; set_mode blocks LIVE while present
            ltp = self.groww.get_ltp(symbol, sym.get("exchange", "NSE"))
            if ltp is None:
                return  # no fresh broker price -> no signals/approvals
            sym["ltp"] = ltp
            today = now_ist().strftime("%Y-%m-%d")
            if sym.get("morning_open_date") != today and is_in_nse_hours(now_ist()):
                # First fresh tick of the day approximates open only if near open;
                # otherwise leave unknown (fall rule disabled) rather than fabricate.
                if now_ist().strftime("%H:%M") <= "09:20":
                    sym["morning_open"] = ltp
                    sym["morning_open_date"] = today
                    sym["swing_high"] = ltp
                    sym["swing_high_date"] = today
            if ltp > float(sym.get("swing_high") or 0):
                sym["swing_high"] = ltp
                sym["swing_high_date"] = today
            candles, err = self.groww.get_historical_candles(symbol, sym.get("exchange", "NSE"))
            ind = analyze_indicators(candles) if candles else {
                "conviction_score": None, "sizing_multiplier": 0.0, "data_sufficient": False,
                "signal_summary": [f"No live candles: {err or 'unavailable'}"]}
            self._latest_indicators[symbol] = ind
            bypass = False
        else:
            # PAPER: simulator ticks (labelled paper) so rules can be tested.
            # Never fabricate a dated open/prev-close for real holdings:
            # without real references the +5%/fall rules fail closed.
            base_ltp = float(sym.get("ltp") or sym.get("prev_close") or 100.0)
            ltp, _ = self.paper.next_tick(symbol, base_ltp, float(sym.get("prev_close") or base_ltp), sym["state"])
            sym["ltp"] = ltp
            today = now_ist().strftime("%Y-%m-%d")
            if is_demo and sym.get("morning_open_date") is None:
                sym["morning_open_date"] = today
            if ltp > float(sym.get("swing_high") or 0):
                sym["swing_high"] = ltp
                sym["swing_high_date"] = today
            bars = self.paper.get_candles(symbol, ltp, float(sym.get("prev_close") or ltp))
            ind = analyze_indicators(bars)
            self._latest_indicators[symbol] = ind
            bypass = self.bypass_morning_window_in_paper
        if paused or kill:
            self.db.upsert_symbol(sym)
            return
        act = evaluate_symbol(
            symbol_record=sym, ltp=ltp, global_rules=rules, indicators=ind,
            available_cash=available_cash, open_positions_count=open_count,
            bypass_time_window=bypass, eval_dt=now_ist(),
            is_trading_day_flag=is_trading_day(now_ist()) if mode == "LIVE" else None,
            daily_orders_remaining=orders_remaining, daily_loss_kill_active=loss_kill)
        # Persist tick/state updates (prev_tick, trough, arm/expiry) always.
        if act.updates and act.action in ("HOLD", "STATE_UPDATE"):
            sym.update(act.updates)
            if act.action == "STATE_UPDATE" and act.state_before != act.state_after:
                self.db.log_event("INFO", "STATE", symbol, act.reason)
            if sym["state"] == "DOWNRUN_WAITING" and act.updates.get("trough_price"):
                self.db.update_open_cycle_trough(symbol, float(act.updates["trough_price"]))
            self.db.upsert_symbol(sym)
            return
        if act.action in ("BUY", "SELL") and act.quantity > 0:
            action_type = ("EMERGENCY_SL" if act.is_emergency_sl else
                           "FALL_SELL" if act.is_fall_sell else
                           "FALL_REBUY" if act.is_fall_rebuy else
                           "REBUY" if act.is_rebuy else
                           "PEAK_TRAIL_SELL" if act.action == "SELL" else "BUY")
            existing = [p for p in self.db.list_pending_approvals("PENDING", 100)
                        if p["symbol"] == symbol]
            if act.auto_execute:
                # ONLY fall sell-buyback, ONLY 09:15-10:00 IST. Re-verify
                # everything here; strategy flags alone never execute.
                auto_ok = (
                    action_type in ("FALL_SELL", "FALL_REBUY")
                    and is_auto_fall_window(now_ist())
                    and not paused and not kill
                    and sym.get("enabled", True)
                    and not existing
                    and float(cooldowns.get(f"{symbol}:AUTO_FALL", 0)) <= now_ts
                    and self.db.orders_today_count() < int(rules.get("max_daily_orders", 40))
                )
                if not auto_ok:
                    self.db.upsert_symbol(sym)
                    return
                cfg = effective_rules(rules, sym)
                limit_buf = float(cfg.get("limit_protection_pct", 0.35))
                raw_limit = act.price * (1 + limit_buf / 100.0) if act.action == "BUY" \
                    else act.price * (1 - limit_buf / 100.0)
                limit_p = tick_align(raw_limit, act.action)
                ok, msg, fill = self._execute_order(
                    sym=sym, side=act.action, qty=act.quantity, price=act.price,
                    reason=f"[AUTO fall rule 09:15-10:00, no approval] {act.reason}",
                    state_before=act.state_before, state_after=act.state_after,
                    is_rebuy=act.is_rebuy, is_emergency_sl=False,
                    charges=act.estimated_charges, rules=rules, limit_price=limit_p)
                if ok and fill:
                    self._apply_fill_state(sym, {
                        "side": act.action, "action_type": action_type,
                        "state_after": act.state_after, "is_rebuy": act.is_rebuy,
                        "is_emergency_sl": False}, fill)
                    self.db.log_event("TRADE", "AUTO_FALL", symbol,
                                      f"[{mode}] Auto-executed {action_type}: {act.action} "
                                      f"{fill['filled_qty']} sh @ Rs {fill['fill_price']:.2f} "
                                      f"(09:15-10:00 fall rule, no approval).")
                else:
                    cooldowns[f"{symbol}:AUTO_FALL"] = now_ts + 300
                    self.db.set_setting("rejection_cooldowns", cooldowns)
                    self.db.log_event("WARN", "AUTO_FALL", symbol,
                                      f"Auto {action_type} not executed: {msg} "
                                      "5-min cooldown before retry.")
                    self.db.upsert_symbol(sym)
                return
            # Everything else: mandatory manual approval.
            rej_key = f"{symbol}:{action_type}"
            if float(cooldowns.get(rej_key, 0)) > now_ts and not act.is_emergency_sl:
                self.db.upsert_symbol(sym)
                return
            if existing:
                if act.is_emergency_sl and not any(p.get("is_emergency_sl") for p in existing):
                    self.db.cancel_pending_approvals(symbol=symbol, only_lower_priority=True)
                else:
                    self.db.upsert_symbol(sym)
                    return
            cfg = effective_rules(rules, sym)
            limit_buf = float(cfg.get("limit_protection_pct", 0.35))
            raw_limit = act.price * (1 + limit_buf / 100.0) if act.action == "BUY" \
                else act.price * (1 - limit_buf / 100.0)
            limit_p = tick_align(raw_limit, act.action)
            gross = round(act.price * act.quantity, 2)
            net = round(gross - act.estimated_charges, 2) if act.action == "SELL" \
                else round(gross + act.estimated_charges, 2)
            expires = (now_ist() + timedelta(minutes=APPROVAL_EXPIRY_MINUTES)).isoformat()
            approval = self.db.create_pending_approval({
                "symbol": symbol, "side": act.side or act.action, "action_type": action_type,
                "quantity": act.quantity, "price": act.price, "limit_price": limit_p,
                "gross_value": gross, "charges": act.estimated_charges, "net_value": net,
                "reason": act.reason, "state_before": act.state_before,
                "state_after": act.state_after, "is_rebuy": act.is_rebuy,
                "is_dip_add": False, "is_emergency_sl": act.is_emergency_sl,
                "updates": act.updates, "mode": mode, "expires_at": expires,
                "nonce": secrets.token_hex(8),
                "reserved_cash": net if act.action == "BUY" else 0.0,
                "reserved_slot": bool(act.action == "BUY" and not act.is_rebuy
                                      and int(sym.get("quantity") or 0) == 0),
            })
            if self.telegram.configured:
                try:
                    loop = asyncio.get_running_loop()
                    task = loop.create_task(self.telegram.send_approval_request(approval))
                    task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                except RuntimeError:
                    pass
            self.db.log_event("WARN", "APPROVAL", symbol,
                              f"[{mode}] Awaiting approval ({APPROVAL_EXPIRY_MINUTES} min): "
                              f"{action_type} {act.action} {act.quantity} sh @ Rs {act.price:.2f} "
                              f"(limit Rs {limit_p:.2f}) — {act.reason}")
        self.db.upsert_symbol(sym)

    # --- approvals ---
    def approve_pending(self, approval_id: int) -> Tuple[bool, str]:
        with self._sync_lock:
            item = self.db.get_pending_approval(approval_id)
            if not item or item["status"] != "PENDING":
                return False, "Approval not found or already resolved."
            mode = self.db.get_setting("mode", "PAPER")
            if item.get("mode") != mode:
                self.db.resolve_pending_approval(approval_id, "EXPIRED")
                return False, "Approval was created in a different mode — expired."
            if item.get("expires_at") and item["expires_at"] <= now_ist().isoformat():
                self.db.resolve_pending_approval(approval_id, "EXPIRED")
                return False, "Approval expired — wait for a fresh signal."
            sym = self.db.get_symbol(item["symbol"])
            if not sym:
                self.db.resolve_pending_approval(approval_id, "EXPIRED")
                return False, "Symbol no longer tracked."
            if self.db.get_setting("kill_switch") or self.db.get_setting("paused"):
                return False, "Paused/kill switch active — approval not executed."
            # Fresh price + approved-limit check (execute at approved price, not LTP).
            if mode == "LIVE":
                fresh = self.groww.get_cached_ltp(sym["symbol"], exchange=sym.get("exchange", "NSE"))
                if fresh is None:
                    return False, "No fresh broker price — approval held."
            else:
                fresh = float(sym.get("ltp") or item["price"])
            if item["side"] == "BUY" and fresh > float(item["limit_price"]) + 1e-9:
                self.db.resolve_pending_approval(approval_id, "EXPIRED")
                return False, f"Price Rs {fresh:.2f} above approved limit Rs {item['limit_price']:.2f} — expired."
            if item["side"] == "SELL" and fresh < float(item["limit_price"]) - 1e-9:
                self.db.resolve_pending_approval(approval_id, "EXPIRED")
                return False, f"Price Rs {fresh:.2f} below approved limit Rs {item['limit_price']:.2f} — expired."
            claimed = self.db.claim_pending_approval(approval_id)
            if not claimed:
                return False, "Approval already claimed/resolved."
            rules = self.db.get_rules()
            ok, msg, fill = self._execute_order(
                sym=sym, side=item["side"], qty=int(item["quantity"]),
                price=float(item["price"]), reason=f"[USER APPROVED] {item['reason']}",
                state_before=item["state_before"], state_after=item["state_after"],
                is_rebuy=bool(item["is_rebuy"]), is_emergency_sl=bool(item["is_emergency_sl"]),
                charges=float(item["charges"]), rules=rules,
                is_dip_add=bool(item["is_dip_add"]), approval_id=approval_id,
                limit_price=float(item["limit_price"]))
            if not ok or not fill:
                # Broker rejected/unknown: approval does not stay executable.
                status = "NEEDS_RECONCILIATION" if "UNKNOWN" in msg or "reconciliation" in msg else "EXPIRED"
                self.db.resolve_pending_approval(approval_id, status)
                return False, msg
            self._apply_fill_state(sym, item, fill)
            self.db.resolve_pending_approval(approval_id, "APPROVED")
            self.db.log_event("TRADE", "APPROVED", item["symbol"],
                              f"[{mode}] Approved & executed {item['action_type']}: {item['side']} "
                              f"{fill['filled_qty']} sh @ Rs {fill['fill_price']:.2f}.")
            return True, msg

    def _apply_fill_state(self, sym: Dict[str, Any], item: Dict[str, Any],
                          fill: Dict[str, Any]) -> None:
        """Post-trade state recomputed from confirmed fill, not signal updates."""
        today = now_ist().strftime("%Y-%m-%d")
        filled, fill_price, net = fill["filled_qty"], fill["fill_price"], fill["net"]
        held = int(sym.get("quantity") or 0)
        if item["side"] == "SELL":
            if fill.get("partial"):
                return  # _execute_order already set remaining HOLDING
            rebuy_mode = None
            if item["action_type"] in ("FALL_SELL", "MORNING_OPEN_SELL"):
                rebuy_mode = "FALL_SELLOFF"
            elif item["action_type"] == "PEAK_TRAIL_SELL":
                rebuy_mode = "PEAK_TRAIL"
            state_after = item["state_after"] if rebuy_mode else (
                "STOPPED_COOLDOWN" if item.get("is_emergency_sl") else "IDLE_CASH")
            updates = {"symbol": sym["symbol"], "state": state_after, "quantity": 0,
                       "sold_price": fill_price if rebuy_mode else None,
                       "sold_date": today if rebuy_mode else None,
                       "proceeds_capital": net if rebuy_mode else 0.0,
                       "trough_price": fill_price if rebuy_mode else None,
                       "rebuy_mode": rebuy_mode, "peak_price": None, "arm_date": None,
                       "arm_reference_price": None, "arm_floor_price": None, "arm_reference_type": None,
                       "dip_trough_price": None, "dip_arm_date": None,
                       "initial_cycle_qty": filled, "tranches": [],
                       "last_action_at": now_ist().isoformat()}
            if item.get("is_emergency_sl"):
                updates.update({"anchor_buy_price": None, "anchor_date": None, "anchor_source": None})
            self.db.upsert_symbol(updates)
            return
        # BUY (proceeds buy-back)
        proceeds_left = 0.0
        if item.get("is_rebuy"):
            proceeds_left = max(0.0, round(float(sym.get("proceeds_capital") or 0) - net, 2)) \
                if fill.get("partial") else 0.0
        fresh = self.db.get_symbol(sym["symbol"]) or sym
        self.db.upsert_symbol({"symbol": sym["symbol"], "state": "HOLDING",
                               "quantity": filled, "avg_entry_price": fill_price,
                               "cost_basis_price": fill_price, "last_buy_price": fill_price,
                               "bought_date": today, "initial_cycle_qty": filled,
                               "proceeds_capital": proceeds_left,
                               "sold_price": None, "sold_date": None, "trough_price": None,
                               "rebuy_mode": None, "peak_price": None, "arm_date": None,
                               "arm_reference_price": None, "arm_floor_price": None, "arm_reference_type": None,
                               "dip_trough_price": None, "dip_arm_date": None,
                               "dip_buy_done": False, "dip_buy_done_date": None,
                               "cycles_completed": fresh.get("cycles_completed", sym.get("cycles_completed", 0)),
                               "extra_shares_gained": fresh.get("extra_shares_gained", sym.get("extra_shares_gained", 0)),
                               "realized_pnl": fresh.get("realized_pnl", sym.get("realized_pnl", 0.0)),
                               "tranches": [{"qty": filled, "price": fill_price,
                                             "bought_date": today, "source": item["action_type"]}],
                               "last_action_at": now_ist().isoformat()})

    def reject_pending(self, approval_id: int) -> Tuple[bool, str]:
        with self._sync_lock:
            item = self.db.get_pending_approval(approval_id)
            if not item or item["status"] != "PENDING":
                return False, "Approval not found or already resolved."
            self.db.resolve_pending_approval(approval_id, "REJECTED")
            cooldowns = self.db.get_setting("rejection_cooldowns", {}) or {}
            cooldowns[f"{item['symbol']}:{item['action_type']}"] = time.time() + REJECTION_COOLDOWN_SEC
            self.db.set_setting("rejection_cooldowns", cooldowns)
            self.db.log_event("INFO", "REJECTED", item["symbol"],
                              f"Rejected {item['action_type']} ({item['side']} {item['quantity']} sh). "
                              f"15-min cooldown for this signal type.")
            return True, f"Rejected {item['action_type']} for {item['symbol']}"

    # --- rules / symbols ---
    def apply_natural_rule(self, text: str, apply_now: bool = False,
                           confirm_weakening: bool = False) -> Dict[str, Any]:
        tracked = [s["symbol"] for s in self.db.list_symbols()]
        parsed = parse_natural_rule(text, tracked)
        parsed["applied"] = False
        if not apply_now or not parsed["understood"]:
            self.db.add_rule_history(text, parsed["summary"], parsed, applied=False)
            return parsed
        weakening = bool(parsed.get("weakening")) or any(
            a["type"] in ("REMOVE_SYMBOL",) or (a["type"] == "SET_PAUSED" and not a["value"])
            or (a["type"] == "KILL_SWITCH" and not a["value"]) for a in parsed["actions"])
        if weakening and not confirm_weakening:
            parsed["needs_confirm"] = True
            parsed["summary"] += " (safety-weakening — preview only; confirm to apply)"
            self.db.add_rule_history(text, parsed["summary"], parsed, applied=False)
            return parsed
        try:
            if parsed["global_updates"]:
                self.db.update_rules(parsed["global_updates"], confirm_weakening=confirm_weakening)
            if parsed["target_symbol"] and parsed["symbol_updates"]:
                sym = self.db.get_symbol(parsed["target_symbol"])
                if sym:
                    clean, _ = validate_rule_patch(parsed["symbol_updates"],
                                                   self.db.get_rules(),
                                                   confirm_weakening=confirm_weakening,
                                                   symbol_scope=True)
                    ov = {**(sym.get("rule_overrides") or {}), **clean}
                    self.db.upsert_symbol({"symbol": sym["symbol"], "rule_overrides": ov})
            for act in parsed["actions"]:
                if act["type"] == "ADD_SYMBOL":
                    self.add_symbol(act["symbol"], act.get("source", "WATCHLIST"))
                elif act["type"] == "REMOVE_SYMBOL":
                    self.db.delete_symbol(act["symbol"])
                elif act["type"] == "SET_PAUSED":
                    self.db.set_setting("paused", bool(act["value"]))
                elif act["type"] == "KILL_SWITCH":
                    self.db.set_setting("kill_switch", bool(act["value"]))
                    if act["value"]:
                        self.db.set_setting("paused", True)
        except Exception as exc:
            parsed["understood"] = False
            parsed["summary"] = f"Rejected: {redact_error(exc)}"
            self.db.add_rule_history(text, parsed["summary"], parsed, applied=False)
            return parsed
        parsed["applied"] = True
        self.db.add_rule_history(text, parsed["summary"], parsed, applied=True)
        self.db.log_event("INFO", "RULE", parsed.get("target_symbol"), f"Rule applied: {parsed['summary']}")
        return parsed

    def add_symbol(self, symbol: str, source: str = "WATCHLIST", price: float = 1000.0,
                   sector: str = "Equity", quantity: int = 0,
                   avg_entry_price: Optional[float] = None,
                   bought_date: Optional[str] = None, exchange: str = "NSE",
                   enabled: bool = True) -> Dict[str, Any]:
        sym_u = validate_symbol(symbol)
        if price is None or not math.isfinite(float(price)) or float(price) <= 0:
            raise ValueError("price must be positive")
        if quantity < 0:
            raise ValueError("quantity must be >= 0")
        state = "HOLDING" if quantity > 0 and avg_entry_price else "IDLE_CASH"
        today = now_ist().strftime("%Y-%m-%d")
        rec = self.db.upsert_symbol({
            "symbol": sym_u, "exchange": exchange.upper(), "source": source.upper(),
            "sector": sector, "state": state, "enabled": enabled,
            "prev_close": float(price), "prev_close_date": None,
            "morning_open": float(price), "morning_open_date": None,
            "swing_high": float(price), "swing_high_date": None,
            "anchor_buy_price": None, "anchor_date": None, "anchor_source": None,
            "last_buy_price": avg_entry_price if state == "HOLDING" else None,
            "bought_date": bought_date if state == "HOLDING" else None,
            "ltp": float(price), "quantity": quantity, "initial_cycle_qty": quantity,
            "avg_entry_price": avg_entry_price if state == "HOLDING" else None,
            "cost_basis_price": avg_entry_price if state == "HOLDING" else None,
            "tranches": ([{"qty": quantity, "price": avg_entry_price,
                           "bought_date": bought_date, "source": "MANUAL"}]
                         if state == "HOLDING" else []),
        })
        self.db.log_event("INFO", "WATCHLIST", sym_u, f"Added {sym_u} to {source.upper()} ({state})" + ("" if enabled else " PAUSED") + ".")
        return rec

    def refresh_scanner(self) -> List[Dict[str, Any]]:
        rules = self.db.get_rules()
        mode = self.db.get_setting("mode", "PAPER")
        if not rules.get("enable_dynamic_scanner", True):
            return []
        if mode == "LIVE":
            self.db.log_event("WARN", "SCANNER", None,
                              "Scanner disabled in LIVE (no verified live quote universe).")
            return []
        # Paper scanner uses simulated quotes for demo symbols only, labelled.
        quotes: Dict[str, Dict[str, Any]] = {}
        from backend.scanner import SCANNER_UNIVERSE
        today = now_ist().strftime("%Y-%m-%d")
        for item in SCANNER_UNIVERSE:
            base = 1000.0 + (hash(item["symbol"]) % 500)
            quotes[item["symbol"]] = {
                "ltp": round(base * 0.95, 2), "prev_close": base,
                "morning_open": round(base * 0.98, 2), "morning_open_date": today,
                "quote_ts": time.time(), "source": "PAPER_SIM",
                "volume": 20000, "avg_volume": 10000}
        existing = [s["symbol"] for s in self.db.list_symbols()
                    if s["source"] not in ("SCANNER", "DEMO_SCANNER") or s["state"] != "IDLE_CASH"
                    or int(s.get("quantity") or 0) > 0]
        for s in self.db.list_symbols():
            if s["source"] in ("SCANNER", "DEMO_SCANNER") and s["state"] == "IDLE_CASH" \
                    and int(s.get("quantity") or 0) == 0:
                self.db.delete_symbol(s["symbol"])
        picks = scan_candidates(existing, int(rules.get("scanner_max_stocks", 4)), quotes=quotes)
        for p in picks:
            self.db.upsert_symbol({
                "symbol": p["symbol"], "source": "DEMO_SCANNER", "sector": p["sector"],
                "state": "IDLE_CASH", "prev_close": p["prev_close"],
                "prev_close_date": today, "morning_open": p["morning_open"],
                "morning_open_date": today, "swing_high": p["swing_high"],
                "swing_high_date": today, "anchor_buy_price": p["prev_close"],
                "anchor_date": today, "anchor_source": "SCANNER_PREV_CLOSE",
                "ltp": p["ltp"], "notes": f"PAPER SIM scanner | {p['tag']}"})
        self.db.log_event("INFO", "SCANNER", None,
                          f"Paper scanner refreshed {len(picks)} demo candidates (simulated quotes).")
        return picks

    def trigger_manual_sell(self, symbol: str) -> Tuple[bool, str]:
        with self._sync_lock:
            sym = self.db.get_symbol(symbol)
            if not sym or int(sym.get("quantity") or 0) <= 0:
                return False, "No open shares to sell."
            mode = self.db.get_setting("mode", "PAPER")
            if mode == "LIVE":
                fresh = self.groww.get_cached_ltp(sym["symbol"], exchange=sym.get("exchange", "NSE"))
                if fresh is None:
                    return False, "No fresh broker price — manual LIVE sell blocked."
                price = fresh
            else:
                price = float(sym.get("ltp") or 0)
            if price <= 0:
                return False, "No valid price."
            qty = int(sym["quantity"])
            rules = self.db.get_rules()
            charges = estimate_cnc_charges("SELL", price, qty, True)
            self.db.cancel_pending_approvals(symbol=sym["symbol"])
            ok, msg, fill = self._execute_order(
                sym=sym, side="SELL", qty=qty, price=price,
                reason=f"Manual sell approved by user click ({qty} @ Rs {price:.2f}).",
                state_before=sym["state"], state_after="IDLE_CASH", is_rebuy=False,
                is_emergency_sl=False, charges=charges, rules=rules, manual=True)
            if ok and fill and not fill.get("partial"):
                fresh_sym = self.db.get_symbol(sym["symbol"]) or sym
                self.db.upsert_symbol({
                    "symbol": sym["symbol"], "state": "IDLE_CASH", "quantity": 0,
                    "avg_entry_price": None, "cost_basis_price": None, "peak_price": None,
                    "arm_date": None, "trough_price": None, "sold_price": None,
                    "sold_date": None, "proceeds_capital": 0.0, "rebuy_mode": None,
                    "dip_trough_price": None, "dip_arm_date": None, "dip_buy_done": False,
                    "dip_buy_done_date": None, "tranches": [],
                    "realized_pnl": fresh_sym.get("realized_pnl", sym.get("realized_pnl", 0.0))})
                with self._sync_lock:
                    pass
                # close any open rebuy cycle
                self.db.cancel_pending_approvals(symbol=sym["symbol"])
                return True, msg
            return ok, msg

    def sync_groww_holdings(self, confirm: bool = False) -> Tuple[bool, str, int, Optional[Dict[str, Any]]]:
        """Preview diff first; apply only with confirm=True."""
        if not self.groww.status()["connected"]:
            return False, "Groww API is not connected.", 0, None
        holdings, err = self.groww.get_holdings()
        if err:
            return False, f"Failed to fetch Groww holdings: {err}", 0, None
        tracked = {s["symbol"]: s for s in self.db.list_symbols()
                   if s.get("source") not in DEMO_SOURCES}
        broker = {h["symbol"]: h for h in holdings}
        diff = {
            "new": sorted(set(broker) - set(tracked)),
            "missing": sorted(s for s in tracked
                              if s not in broker and int(tracked[s].get("quantity") or 0) > 0),
            "changed": sorted(s for s in set(broker) & set(tracked)
                              if int(broker[s]["quantity"]) != int(tracked[s].get("quantity") or 0)),
            "unknown_exchange": sorted(s for s, h in broker.items() if not h.get("exchange")),
        }
        if not confirm:
            return True, ("Preview only — review diff and confirm to apply. "
                          f"New {diff['new']}, missing {diff['missing']}, changed {diff['changed']}.",
                          0, diff)
        synced = 0
        today = now_ist().strftime("%Y-%m-%d")
        for h in holdings:
            sym = h["symbol"]
            existing = tracked.get(sym)
            exch = h.get("exchange") or (existing.get("exchange") if existing else None)
            if not exch:
                continue  # unknown exchange: skip until user confirms exchange
            ltp = self.groww.get_ltp(sym, exch) or h["avg_entry_price"]
            keep_state = existing["state"] if existing and existing["state"] in (
                "UPRUN_TRAILING", "DOWNRUN_WAITING") and \
                int(existing.get("quantity") or 0) == int(h["quantity"]) else "HOLDING"
            qty_changed = existing and int(existing.get("quantity") or 0) != int(h["quantity"])
            self.db.upsert_symbol({
                "symbol": sym, "exchange": exch, "source": "PORTFOLIO", "state": keep_state,
                "quantity": h["quantity"], "initial_cycle_qty": h["quantity"],
                "avg_entry_price": h["avg_entry_price"], "cost_basis_price": h["avg_entry_price"],
                "last_buy_price": h["avg_entry_price"],
                "bought_date": existing.get("bought_date") if existing else None,
                "ltp": ltp,
                "prev_close": existing["prev_close"] if existing else ltp,
                "prev_close_date": existing.get("prev_close_date") if existing else None,
                "morning_open": existing["morning_open"] if existing else ltp,
                "morning_open_date": existing.get("morning_open_date") if existing else None,
                "swing_high": max(existing["swing_high"] if existing else ltp, ltp),
                "peak_price": None if qty_changed else (existing.get("peak_price") if existing else None),
                "trough_price": None if qty_changed else (existing.get("trough_price") if existing else None),
                "proceeds_capital": 0.0 if qty_changed else (existing.get("proceeds_capital", 0.0) if existing else 0.0),
            })
            synced += 1
        for sym in diff["missing"]:
            self.db.cancel_pending_approvals(symbol=sym)
            self.db.upsert_symbol({"symbol": sym, "quantity": 0, "state": "IDLE_CASH",
                                   "peak_price": None, "trough_price": None,
                                   "proceeds_capital": 0.0, "sold_price": None,
                                   "rebuy_mode": None})
        self.db.set_setting("holdings_synced_at", now_ist().isoformat())
        self.db.log_event("INFO", "SYNC", None,
                          f"Synced {synced} holdings (confirmed diff); missing cleared: {diff['missing']}.")
        return True, f"Synced {synced} holdings from Groww.", synced, diff

    def rearm_symbol(self, symbol: str) -> Tuple[bool, str]:
        sym = self.db.get_symbol(symbol)
        if not sym:
            return False, "Symbol not found."
        today = now_ist().strftime("%Y-%m-%d")
        new_state = "HOLDING" if int(sym.get("quantity") or 0) > 0 else "IDLE_CASH"
        anchor = float(sym.get("ltp") or 0) or None
        self.db.upsert_symbol({
            "symbol": sym["symbol"], "state": new_state, "enabled": True,
            "peak_price": None, "arm_date": None, "trough_price": None,
            "dip_trough_price": None, "dip_arm_date": None, "sold_price": None,
            "sold_date": None, "proceeds_capital": 0.0, "rebuy_mode": None,
            "dip_buy_done": False, "dip_buy_done_date": None,
            "arm_reference_price": None, "arm_floor_price": None, "arm_reference_type": None,
            "anchor_buy_price": None, "anchor_date": None, "anchor_source": None,
        })
        self.db.log_event("INFO", "STATE", sym["symbol"],
                          f"Re-armed {sym['symbol']} into {new_state}.")
        return True, f"{sym['symbol']} re-armed -> {new_state}"
