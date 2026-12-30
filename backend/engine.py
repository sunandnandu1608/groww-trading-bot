from __future__ import annotations

import asyncio
import random
import time
from typing import Any, Callable, Dict, List, Optional, Set

from backend.config import estimate_cnc_charges, is_in_morning_window, is_in_nse_hours, now_ist
from backend.database import Database
from backend.groww_adapter import GrowwLiveAdapter, PaperSimAdapter
from backend.indicators import analyze_indicators
from backend.rule_parser import parse_natural_rule
from backend.scanner import scan_candidates
from backend.strategy import charge_safe_rebuy_discount, effective_rules, evaluate_symbol
from backend.telegram_notifier import TelegramApprovalNotifier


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
    """Async background loop driving strategy evaluation, broker execution, and live UI broadcasts."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self.paper = PaperSimAdapter()
        self.groww = GrowwLiveAdapter()
        self.telegram = TelegramApprovalNotifier()
        self.tick_interval_sec: float = 1.6
        self.auto_tick: bool = True
        self.bypass_morning_window_in_paper: bool = True  # Allows instant demo/testing anytime
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._subscribers: Set[Callable[[Dict[str, Any]], Any]] = set()
        self._latest_indicators: Dict[str, Dict[str, Any]] = {}
        self._rejected_until: Dict[str, float] = {}
        self._lock = asyncio.Lock()
        self._idx_rng = random.Random(101)
        self._indices: List[Dict[str, Any]] = self._init_indices()

        # Pre-seed indicator snapshots so initial dashboard paint is instant
        for sym in self.db.list_symbols():
            bars = self.paper.get_candles(sym["symbol"], sym["ltp"], sym["prev_close"])
            self._latest_indicators[sym["symbol"]] = analyze_indicators(bars)

    def _init_indices(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for item in _DEFAULT_INDICES:
            pc = float(item["prev_close"])
            cur = float(item["value"])
            vol = float(item["vol"])
            spark: List[float] = []
            p = pc
            for i in range(19):
                drift = (cur - p) / max(20 - i, 2) * 0.45
                p = max(1.0, p + drift + p * self._idx_rng.gauss(0.0, vol * 1.4))
                spark.append(round(p, 2))
            spark.append(round(cur, 2))
            out.append({
                "symbol": item["symbol"],
                "exchange": item["exchange"],
                "prev_close": pc,
                "value": cur,
                "open": spark[0],
                "high": max(spark),
                "low": min(spark),
                "vol": vol,
                "spark": spark,
            })
        return out

    def _tick_indices(self) -> None:
        for idx in self._indices:
            delta = idx["value"] * self._idx_rng.gauss(0.0, idx["vol"])
            nxt = max(1.0, round(idx["value"] + delta, 2))
            # Keep gentle realism around prev_close in paper simulation
            max_drift = idx["prev_close"] * (0.18 if idx["symbol"] == "INDIA VIX" else 0.032)
            if abs(nxt - idx["prev_close"]) > max_drift:
                nxt = round(idx["value"] - delta * 0.8, 2)
            idx["value"] = nxt
            idx["high"] = max(idx["high"], nxt)
            idx["low"] = min(idx["low"], nxt)
            idx["spark"].append(nxt)
            if len(idx["spark"]) > 24:
                idx["spark"] = idx["spark"][-24:]

    def _serialize_indices(self, mode: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        data_mode = "LIVE" if (mode == "LIVE" and self.groww.status()["connected"]) else "SIM"
        for idx in self._indices:
            chg = round(idx["value"] - idx["prev_close"], 2)
            chg_pct = round((chg / idx["prev_close"]) * 100.0, 2) if idx["prev_close"] else 0.0
            out.append({
                "symbol": idx["symbol"],
                "exchange": idx["exchange"],
                "value": round(idx["value"], 2),
                "prev_close": round(idx["prev_close"], 2),
                "open": round(idx["open"], 2),
                "high": round(idx["high"], 2),
                "low": round(idx["low"], 2),
                "change": chg,
                "change_pct": chg_pct,
                "spark": list(idx["spark"]),
                "data_mode": data_mode,
            })
        return out

    def subscribe(self, callback: Callable[[Dict[str, Any]], Any]) -> None:
        self._subscribers.add(callback)

    def unsubscribe(self, callback: Callable[[Dict[str, Any]], Any]) -> None:
        self._subscribers.discard(callback)

    async def _handle_telegram_decision(self, action: str, approval_id: int) -> tuple[bool, str]:
        if action == "approve":
            ok, msg = self.approve_pending(approval_id)
        else:
            ok, msg = self.reject_pending(approval_id)
        await self.broadcast()
        return ok, msg

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop())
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

    async def _loop(self) -> None:
        while self._running:
            try:
                if self.auto_tick:
                    await self.step_all_symbols()
            except Exception as exc:
                self.db.log_event("ERROR", "ENGINE", None, f"Engine tick error: {exc}")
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

    def _enrich_symbol(self, sym: Dict[str, Any], global_rules: Dict[str, Any]) -> Dict[str, Any]:
        cfg = effective_rules(global_rules, sym)
        ltp = float(sym["ltp"])
        avg_entry = sym.get("avg_entry_price")
        qty = int(sym.get("quantity", 0))
        peak = sym.get("peak_price")
        sold = sym.get("sold_price")
        trough = sym.get("trough_price")

        ref_mode = cfg.get("dip_reference", "buy_price")
        if qty > 0 and avg_entry:
            # Held stock: BOTH +5% and -5% are strictly relative to the price you BOUGHT!
            ref_price = float(avg_entry)
            dip_ref_label = "bought"
        elif ref_mode == "morning_open":
            ref_price = float(sym.get("morning_open") or sym["prev_close"])
            dip_ref_label = "open"
        elif ref_mode == "prev_close":
            ref_price = float(sym["prev_close"])
            dip_ref_label = "prev_close"
        elif ref_mode == "swing_high":
            ref_price = float(sym.get("swing_high") or sym["prev_close"])
            dip_ref_label = "swing_high"
        else:
            ref_price = float(sym.get("anchor_buy_price") or sym.get("last_buy_price") or sym["prev_close"])
            dip_ref_label = "anchor"

        day_change = round(ltp - float(sym["prev_close"]), 2) if sym["prev_close"] else 0.0
        day_change_pct = round(((ltp - sym["prev_close"]) / sym["prev_close"]) * 100.0, 2) if sym["prev_close"] else 0.0
        entry_pnl_diff = round(ltp - float(avg_entry), 2) if avg_entry and qty > 0 else 0.0
        dip_from_ref_pct = round(((ref_price - ltp) / ref_price) * 100.0, 2) if ref_price else 0.0
        entry_pnl_pct = round(((ltp - avg_entry) / avg_entry) * 100.0, 2) if avg_entry and qty > 0 else 0.0
        unrealized_pnl = round((ltp - avg_entry) * qty, 2) if avg_entry and qty > 0 else 0.0

        drop_from_peak_pct = round(((peak - ltp) / peak) * 100.0, 2) if peak and peak > 0 else None
        rebound_from_trough_pct = round(((ltp - trough) / trough) * 100.0, 2) if trough and trough > 0 else None

        # Precompute exact trigger price levels for visual dashboard meters
        arm_price = round(avg_entry * (1.0 + float(cfg["profit_arm_pct"]) / 100.0), 2) if avg_entry else None
        trail_exit_price = round(peak * (1.0 - float(cfg["trail_exit_drop_pct"]) / 100.0), 2) if peak else None
        if trail_exit_price is not None and arm_price is not None and cfg.get("sell_if_below_profit_arm", True):
            effective_trail_exit_price = max(trail_exit_price, arm_price)
        else:
            effective_trail_exit_price = trail_exit_price
        dip_arm_pct = float(cfg.get("dip_arm_pct", cfg.get("dip_buy_pct", 4.0)))
        dip_rebound_pct = float(cfg.get("dip_rebound_buy_pct", 2.0))
        dip_trough = sym.get("dip_trough_price")
        morning_open = float(sym.get("morning_open") or 0.0)
        rebuy_mode = sym.get("rebuy_mode") or "PEAK_TRAIL"

        emergency_sl_price = round(avg_entry * (1.0 - float(cfg["emergency_sl_pct"]) / 100.0), 2) if avg_entry else None
        dip_buy_price = round(ref_price * (1.0 - dip_arm_pct / 100.0), 2) if ref_price else None
        dip_rebound_trigger_price = (
            round(float(dip_trough) * (1.0 + dip_rebound_pct / 100.0), 2) if dip_trough else None
        )
        open_dip_sell_price = (
            round(morning_open * (1.0 - float(cfg.get("morning_open_dip_sell_pct", 2.0)) / 100.0), 2)
            if morning_open > 0
            else None
        )
        if rebuy_mode == "MORNING_SELLOFF":
            rebuy_trigger_price = (
                round(float(trough) * (1.0 + float(cfg.get("morning_rebuy_rebound_pct", 2.0)) / 100.0), 2)
                if trough
                else None
            )
            eff_disc = charge_safe_rebuy_discount(
                sold_price=float(sold) if sold else 0.0,
                qty=int(sym.get("initial_cycle_qty") or 1),
                base_inr_discount=float(cfg.get("morning_rebuy_inr_discount", 5.0)),
                charge_safe=bool(cfg.get("morning_rebuy_charge_safe", True)),
                min_discount_pct=float(cfg.get("morning_rebuy_min_discount_pct", 0.4)),
                include_charges=bool(cfg.get("include_delivery_charges", True)),
            )
            morning_rebuy_inr_price = round(float(sold) - eff_disc, 2) if sold else None
        else:
            rebuy_trigger_price = round(trough * (1.0 + float(cfg["rebound_buy_pct"]) / 100.0), 2) if trough else None
            morning_rebuy_inr_price = None

        ind = self._latest_indicators.get(sym["symbol"])
        bars = self.paper.get_candles(sym["symbol"], ltp, sym["prev_close"])
        if not ind:
            ind = analyze_indicators(bars)
            self._latest_indicators[sym["symbol"]] = ind

        # Same-day move eligibility (Scenario 1 vs Scenario 2)
        today_dt = now_ist().date()
        bought_date = sym.get("bought_date")
        days_since_buy = 0
        is_same_day = True
        if bought_date and qty > 0:
            try:
                from datetime import date as _date
                bd = _date.fromisoformat(bought_date)
                days_since_buy = max(0, (today_dt - bd).days)
                is_same_day = days_since_buy == 0
            except Exception:
                is_same_day = True

        return {
            **sym,
            "effective_rules": cfg,
            "reference_price": ref_price,
            "dip_ref_label": dip_ref_label,
            "day_change": day_change,
            "day_change_pct": day_change_pct,
            "open_change": round(ltp - morning_open, 2) if morning_open > 0 else 0.0,
            "open_change_pct": round(((ltp - morning_open) / morning_open) * 100.0, 2) if morning_open > 0 else 0.0,
            "dip_from_ref_diff": round(ltp - ref_price, 2) if ref_price else 0.0,
            "dip_from_ref_pct": dip_from_ref_pct,
            "entry_pnl_diff": entry_pnl_diff,
            "entry_pnl_pct": entry_pnl_pct,
            "unrealized_pnl": unrealized_pnl,
            "drop_from_peak_pct": drop_from_peak_pct,
            "rebound_from_trough_pct": rebound_from_trough_pct,
            "is_same_day": is_same_day,
            "days_since_buy": days_since_buy,
            "has_pending_approval": self.db.has_pending_approval(sym["symbol"]),
            "levels": {
                "arm_price": arm_price,
                "trail_exit_price": trail_exit_price,
                "effective_trail_exit_price": effective_trail_exit_price,
                "emergency_sl_price": emergency_sl_price,
                "dip_buy_price": dip_buy_price,
                "dip_rebound_trigger_price": dip_rebound_trigger_price,
                "open_dip_sell_price": open_dip_sell_price,
                "rebuy_trigger_price": rebuy_trigger_price,
                "morning_rebuy_inr_price": morning_rebuy_inr_price,
                "sold_price": sold,
            },
            "indicators": ind,
            "active_scenario": self.paper.active_scenario(sym["symbol"]),
            "position_value": round(qty * ltp, 2),
            "chart_closes": [round(float(b["close"]), 2) for b in bars[-55:]],
        }

    def build_snapshot(self) -> Dict[str, Any]:
        self.db.reset_daily_counters_if_needed()
        rules = self.db.get_rules()
        mode = self.db.get_setting("mode", "PAPER")
        paused = bool(self.db.get_setting("paused", False))
        kill_switch = bool(self.db.get_setting("kill_switch", False))
        cash = float(self.db.get_setting("paper_cash", 0.0))
        starting_cash = float(self.db.get_setting("starting_cash", 500000.0))

        raw_syms = self.db.list_symbols()
        symbols = [self._enrich_symbol(s, rules) for s in raw_syms]

        invested_value = sum(s["position_value"] for s in symbols)
        pending_rebuy_pool = sum(
            float(s.get("proceeds_capital", 0.0))
            for s in symbols
            if s["state"] == "DOWNRUN_WAITING"
        )
        unrealized_pnl = sum(s["unrealized_pnl"] for s in symbols)
        realized_pnl = sum(float(s.get("realized_pnl", 0.0)) for s in symbols)
        cycles_completed = sum(int(s.get("cycles_completed", 0)) for s in symbols)
        extra_shares = sum(int(s.get("extra_shares_gained", 0)) for s in symbols)

        state_counts = {
            "HOLDING": sum(1 for s in symbols if s["state"] == "HOLDING"),
            "DIP_TRAILING": sum(1 for s in symbols if s["state"] == "DIP_TRAILING"),
            "UPRUN_TRAILING": sum(1 for s in symbols if s["state"] == "UPRUN_TRAILING"),
            "DOWNRUN_WAITING": sum(1 for s in symbols if s["state"] == "DOWNRUN_WAITING"),
            "IDLE_CASH": sum(1 for s in symbols if s["state"] == "IDLE_CASH"),
            "STOPPED_COOLDOWN": sum(1 for s in symbols if s["state"] == "STOPPED_COOLDOWN"),
        }

        dt = now_ist()
        in_morning = is_in_morning_window(rules["morning_start"], rules["morning_end"], dt)
        return {
            "timestamp_ist": dt.strftime("%Y-%m-%d %H:%M:%S IST"),
            "in_nse_hours": is_in_nse_hours(dt),
            "in_morning_window": in_morning,
            "mode": mode,
            "paused": paused,
            "kill_switch": kill_switch,
            "auto_tick": self.auto_tick,
            "tick_interval_sec": self.tick_interval_sec,
            "bypass_morning_window_in_paper": self.bypass_morning_window_in_paper,
            "daily_orders_count": int(self.db.get_setting("daily_orders_count", 0)),
            "daily_realized_pnl": float(self.db.get_setting("daily_realized_pnl", 0.0)),
            "indices": self._serialize_indices(mode),
            "portfolio": {
                "cash_available": round(cash, 2),
                "starting_cash": round(starting_cash, 2),
                "invested_value": round(invested_value, 2),
                "pending_rebuy_pool": round(pending_rebuy_pool, 2),
                "total_equity": round(cash + invested_value, 2),
                "unrealized_pnl": round(unrealized_pnl, 2),
                "realized_pnl": round(realized_pnl, 2),
                "cycles_completed": cycles_completed,
                "extra_shares_gained": extra_shares,
            },
            "state_counts": state_counts,
            "rules": rules,
            "symbols": symbols,
            "pending_approvals": self.db.list_pending_approvals("PENDING", 30),
            "orders": self.db.list_orders(40),
            "cycles": self.db.list_cycles(30),
            "events": self.db.list_events(50),
            "rule_history": self.db.list_rule_history(20),
            "groww_status": self.groww.status(),
            "telegram_status": self.telegram.status(),
        }

    def _execute_order(
        self,
        sym: Dict[str, Any],
        side: str,
        qty: int,
        price: float,
        reason: str,
        state_before: str,
        state_after: str,
        is_rebuy: bool,
        is_emergency_sl: bool,
        charges: float,
        rules: Dict[str, Any],
        is_dip_add: bool = False,
    ) -> bool:
        mode = self.db.get_setting("mode", "PAPER")
        daily_orders = int(self.db.get_setting("daily_orders_count", 0))
        if daily_orders >= int(rules.get("max_daily_orders", 40)):
            self.db.log_event("WARN", "RISK", sym["symbol"], "Max daily orders limit reached; order blocked.")
            return False

        order_ref = f"ORD-{int(time.time() * 1000) % 100000000}-{sym['symbol'][:4]}"
        limit_buf = float(rules.get("limit_protection_pct", 0.35))

        try:
            if mode == "LIVE":
                broker_resp = self.groww.place_order(
                    sym["symbol"], side, qty, price, sym.get("exchange", "NSE"), limit_buf
                )
            else:
                broker_resp = self.paper.place_order(
                    sym["symbol"], side, qty, price, limit_buf
                )
        except Exception as exc:
            self.db.log_event("ERROR", "ORDER", sym["symbol"], f"{side} failed: {exc}")
            return False

        fill_price = float(broker_resp.get("fill_price", price))
        gross = round(fill_price * qty, 2)
        net = round(gross - charges, 2) if side == "SELL" else round(gross + charges, 2)

        self.db.record_order({
            "order_ref": order_ref,
            "broker_order_id": broker_resp.get("broker_order_id"),
            "mode": mode,
            "symbol": sym["symbol"],
            "exchange": sym.get("exchange", "NSE"),
            "side": side,
            "order_type": broker_resp.get("order_type", "LIMIT"),
            "product": "CNC",
            "quantity": qty,
            "price": fill_price,
            "trigger_reason": reason,
            "state_before": state_before,
            "state_after": state_after,
            "gross_value": gross,
            "charges": charges,
            "net_value": net,
            "status": broker_resp.get("status", "FILLED"),
        })
        self.db.set_setting("daily_orders_count", daily_orders + 1)

        cash = float(self.db.get_setting("paper_cash", 0.0))
        daily_pnl = float(self.db.get_setting("daily_realized_pnl", 0.0))

        if side == "SELL":
            if mode == "PAPER":
                cash += net
                self.db.set_setting("paper_cash", round(cash, 2))
            entry_p = float(sym.get("avg_entry_price") or fill_price)
            trade_pnl = round(net - (entry_p * qty), 2)
            self.db.set_setting("daily_realized_pnl", round(daily_pnl + trade_pnl, 2))
            sym["realized_pnl"] = round(float(sym.get("realized_pnl", 0.0)) + trade_pnl, 2)
            if not is_emergency_sl:
                self.db.open_cycle(
                    sym["symbol"],
                    order_ref,
                    entry_p,
                    float(sym.get("peak_price") or fill_price),
                    fill_price,
                    qty,
                    net,
                )
            self.db.log_event(
                "WARN" if is_emergency_sl else "TRADE",
                "EMERGENCY_SL" if is_emergency_sl else "SELL",
                sym["symbol"],
                reason,
                {"qty": qty, "price": fill_price, "net_proceeds": net, "trade_pnl": trade_pnl, "charges": charges},
            )
        else:
            if mode == "PAPER":
                cash = max(0.0, cash - net)
                self.db.set_setting("paper_cash", round(cash, 2))
            if is_rebuy:
                closed = self.db.close_open_cycle(
                    sym["symbol"],
                    order_ref,
                    float(sym.get("trough_price") or fill_price),
                    fill_price,
                    qty,
                )
                extra = int(closed["extra_shares"]) if closed else 0
                sym["cycles_completed"] = int(sym.get("cycles_completed", 0)) + 1
                sym["extra_shares_gained"] = int(sym.get("extra_shares_gained", 0)) + extra
                sym["proceeds_capital"] = 0.0
                self.db.log_event(
                    "TRADE",
                    "REBUY",
                    sym["symbol"],
                    f"{reason} (Compounded {extra:+d} extra shares!)",
                    {"qty": qty, "price": fill_price, "extra_shares": extra, "charges": charges},
                )
            else:
                self.db.log_event(
                    "TRADE",
                    "DIP_ADD" if is_dip_add else "BUY",
                    sym["symbol"],
                    reason,
                    {"qty": qty, "price": fill_price, "cost": net, "charges": charges},
                )
        return True

    async def step_all_symbols(self) -> Dict[str, Any]:
        async with self._lock:
            self.db.reset_daily_counters_if_needed()
            self._tick_indices()
            rules = self.db.get_rules()
            mode = self.db.get_setting("mode", "PAPER")
            paused = bool(self.db.get_setting("paused", False))
            kill_switch = bool(self.db.get_setting("kill_switch", False))

            raw_syms = self.db.list_symbols()
            open_count = sum(1 for s in raw_syms if int(s.get("quantity", 0)) > 0)
            available_cash = float(self.db.get_setting("paper_cash", 0.0))
            starting_cash = float(self.db.get_setting("starting_cash", 500000.0))
            daily_pnl = float(self.db.get_setting("daily_realized_pnl", 0.0))
            loss_kill_hit = daily_pnl <= -(starting_cash * float(rules.get("daily_loss_kill_pct", 5.0)) / 100.0)

            for sym in raw_syms:
                symbol = sym["symbol"]
                if mode == "LIVE" and self.groww.status()["connected"]:
                    live_ltp = self.groww.get_ltp(symbol, sym.get("exchange", "NSE"))
                    ltp = live_ltp if live_ltp else float(sym["ltp"])
                else:
                    ltp, _ = self.paper.next_tick(symbol, float(sym["ltp"]), float(sym["prev_close"]), sym["state"])

                sym["ltp"] = ltp
                if ltp > float(sym.get("swing_high") or 0):
                    sym["swing_high"] = ltp

                bars = self.paper.get_candles(symbol, ltp, float(sym["prev_close"]))
                ind = analyze_indicators(bars)
                self._latest_indicators[symbol] = ind

                if paused or kill_switch:
                    self.db.upsert_symbol(sym)
                    continue

                bypass_window = (mode == "PAPER" and self.bypass_morning_window_in_paper)
                act = evaluate_symbol(
                    symbol_record=sym,
                    ltp=ltp,
                    global_rules=rules,
                    indicators=ind,
                    available_cash=available_cash,
                    open_positions_count=open_count,
                    bypass_time_window=bypass_window,
                )

                if act.action == "BUY" and loss_kill_hit:
                    self.db.log_event("WARN", "RISK", symbol, "Daily loss kill-switch active; BUY blocked.")
                    self.db.upsert_symbol(sym)
                    continue

                if act.action in ("BUY", "SELL") and act.quantity > 0:
                    sym_cfg = effective_rules(rules, sym)
                    if sym_cfg.get("require_manual_approval", True):
                        action_type = (
                            "EMERGENCY_SL" if act.is_emergency_sl
                            else "MORNING_OPEN_SELL" if act.is_morning_open_sell
                            else "MORNING_SELLOFF_REBUY" if act.is_morning_rebuy
                            else "REBUY" if act.is_rebuy
                            else "DIP_ADD" if act.is_dip_add
                            else "PEAK_TRAIL_SELL" if act.action == "SELL"
                            else "DIP_REBOUND_BUY"
                        )
                        rej_key = f"{symbol}:{action_type}"
                        if self.db.has_pending_approval(symbol) or time.monotonic() < self._rejected_until.get(rej_key, 0.0):
                            self.db.upsert_symbol(sym)
                            continue
                        limit_buf = float(sym_cfg.get("limit_protection_pct", 0.35))
                        limit_p = round(
                            act.price * (1.0 + limit_buf / 100.0)
                            if act.action == "BUY"
                            else act.price * (1.0 - limit_buf / 100.0),
                            2,
                        )
                        gross = round(act.price * act.quantity, 2)
                        net = round(gross - act.estimated_charges, 2) if act.action == "SELL" else round(gross + act.estimated_charges, 2)
                        approval = self.db.create_pending_approval({
                            "symbol": symbol,
                            "side": act.side or act.action,
                            "action_type": action_type,
                            "quantity": act.quantity,
                            "price": act.price,
                            "limit_price": limit_p,
                            "gross_value": gross,
                            "charges": act.estimated_charges,
                            "net_value": net,
                            "reason": act.reason,
                            "state_before": act.state_before,
                            "state_after": act.state_after,
                            "is_rebuy": act.is_rebuy,
                            "is_dip_add": act.is_dip_add,
                            "is_emergency_sl": act.is_emergency_sl,
                            "updates": act.updates,
                        })
                        if self.telegram.configured:
                            asyncio.create_task(self.telegram.send_approval_request(approval))
                        self.db.log_event(
                            "WARN",
                            "APPROVAL",
                            symbol,
                            f"Awaiting your approval for {action_type}: {act.side or act.action} {act.quantity} sh @ Rs {act.price:.2f} — {act.reason}",
                        )
                    else:
                        ok = self._execute_order(
                            sym=sym,
                            side=act.side or act.action,
                            qty=act.quantity,
                            price=act.price,
                            reason=act.reason,
                            state_before=act.state_before,
                            state_after=act.state_after,
                            is_rebuy=act.is_rebuy,
                            is_emergency_sl=act.is_emergency_sl,
                            charges=act.estimated_charges,
                            rules=rules,
                            is_dip_add=act.is_dip_add,
                        )
                        if ok:
                            sym.update(act.updates)
                            sym["last_action_at"] = now_ist().isoformat()
                            if act.action == "BUY":
                                if not act.is_dip_add:
                                    open_count += 1
                                available_cash = float(self.db.get_setting("paper_cash", 0.0))
                            else:
                                open_count = max(0, open_count - 1)
                                available_cash = float(self.db.get_setting("paper_cash", 0.0))
                elif act.action == "STATE_UPDATE" and act.updates:
                    prev_state = sym["state"]
                    sym.update(act.updates)
                    if prev_state != sym["state"]:
                        self.db.log_event("INFO", "STATE", symbol, act.reason)
                    elif sym["state"] == "DOWNRUN_WAITING" and "trough_price" in act.updates:
                        self.db.update_open_cycle_trough(symbol, float(act.updates["trough_price"]))

                self.db.upsert_symbol(sym)

            snapshot = self.build_snapshot()
        await self.broadcast(snapshot)
        return snapshot

    def apply_natural_rule(self, text: str, apply_now: bool = True) -> Dict[str, Any]:
        tracked = [s["symbol"] for s in self.db.list_symbols()]
        parsed = parse_natural_rule(text, tracked)
        if apply_now and parsed["understood"]:
            if parsed["global_updates"]:
                self.db.update_rules(parsed["global_updates"])
            if parsed["target_symbol"] and parsed["symbol_updates"]:
                sym = self.db.get_symbol(parsed["target_symbol"])
                if not sym:
                    sym = self.db.upsert_symbol({
                        "symbol": parsed["target_symbol"],
                        "source": "WATCHLIST",
                        "prev_close": 1000.0,
                        "morning_open": 1000.0,
                        "swing_high": 1015.0,
                        "ltp": 995.0,
                    })
                ov = dict(sym.get("rule_overrides") or {})
                ov.update(parsed["symbol_updates"])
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
                    self.db.set_setting("paused", True)

            self.db.add_rule_history(text, parsed["summary"], parsed, applied=True)
            self.db.log_event("INFO", "RULE", parsed.get("target_symbol"), f"Rule applied: {parsed['summary']}")
        return parsed

    def add_symbol(
        self,
        symbol: str,
        source: str = "WATCHLIST",
        price: float = 1000.0,
        sector: str = "Equity",
        quantity: int = 0,
        avg_entry_price: Optional[float] = None,
        bought_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        sym_u = symbol.upper().strip()
        state = "HOLDING" if quantity > 0 and avg_entry_price else "IDLE_CASH"
        today_str = now_ist().strftime("%Y-%m-%d")
        rec = self.db.upsert_symbol({
            "symbol": sym_u,
            "source": source.upper(),
            "sector": sector,
            "state": state,
            "prev_close": price,
            "morning_open": round(price * 0.996, 2),
            "swing_high": round(price * 1.02, 2),
            "anchor_buy_price": price,
            "last_buy_price": avg_entry_price if state == "HOLDING" else None,
            "bought_date": (bought_date or today_str) if state == "HOLDING" else None,
            "ltp": price,
            "quantity": quantity,
            "initial_cycle_qty": quantity,
            "avg_entry_price": avg_entry_price if state == "HOLDING" else None,
        })
        bars = self.paper.get_candles(sym_u, price, price)
        self._latest_indicators[sym_u] = analyze_indicators(bars)
        self.db.log_event("INFO", "WATCHLIST", sym_u, f"Added {sym_u} to {source.upper()} ({state}).")
        return rec

    def refresh_scanner(self) -> List[Dict[str, Any]]:
        rules = self.db.get_rules()
        if not rules.get("enable_dynamic_scanner", True):
            return []
        existing_non_scanner = [s["symbol"] for s in self.db.list_symbols() if s["source"] != "SCANNER"]
        # Remove idle scanner stocks before refreshing
        for s in self.db.list_symbols("SCANNER"):
            if s["state"] == "IDLE_CASH" and s["quantity"] == 0:
                self.db.delete_symbol(s["symbol"])
        still_active = [s["symbol"] for s in self.db.list_symbols()]
        picks = scan_candidates(existing_non_scanner + still_active, int(rules.get("scanner_max_stocks", 4)))
        for p in picks:
            self.db.upsert_symbol({
                "symbol": p["symbol"],
                "source": "SCANNER",
                "sector": p["sector"],
                "state": "IDLE_CASH",
                "prev_close": p["prev_close"],
                "morning_open": p["morning_open"],
                "swing_high": p["swing_high"],
                "anchor_buy_price": p["prev_close"],
                "ltp": p["ltp"],
                "notes": f"{p['tag']} | Vol {p['volume_ratio']}x",
            })
            bars = self.paper.get_candles(p["symbol"], p["ltp"], p["prev_close"])
            self._latest_indicators[p["symbol"]] = analyze_indicators(bars)
        self.db.log_event("INFO", "SCANNER", None, f"Scanner refreshed {len(picks)} NSE candidates.")
        return picks

    def trigger_manual_sell(self, symbol: str) -> Tuple[bool, str]:
        sym = self.db.get_symbol(symbol)
        if not sym or int(sym["quantity"]) <= 0:
            return False, "No open shares to sell."
        rules = self.db.get_rules()
        qty = int(sym["quantity"])
        ltp = float(sym["ltp"])
        charges = estimate_cnc_charges("SELL", ltp, qty, bool(rules.get("include_delivery_charges", True)))
        ok = self._execute_order(
            sym=sym,
            side="SELL",
            qty=qty,
            price=ltp,
            reason=f"Manual override SELL approved directly ({qty} shares @ Rs {ltp:.2f}).",
            state_before=sym["state"],
            state_after="IDLE_CASH",
            is_rebuy=False,
            is_emergency_sl=True,
            charges=charges,
            rules=rules,
        )
        if ok:
            self.db.upsert_symbol({
                "symbol": sym["symbol"],
                "state": "IDLE_CASH",
                "quantity": 0,
                "avg_entry_price": None,
                "peak_price": None,
                "trough_price": None,
                "sold_price": None,
                "proceeds_capital": 0.0,
                "dip_buy_done": False,
                "realized_pnl": sym["realized_pnl"],
            })
            return True, f"Sold {qty} shares of {sym['symbol']} @ Rs {ltp:.2f}."
        return False, "Order execution failed."

    def approve_pending(self, approval_id: int) -> Tuple[bool, str]:
        item = self.db.get_pending_approval(approval_id)
        if not item or item["status"] != "PENDING":
            return False, "Approval item not found or already resolved."
        sym = self.db.get_symbol(item["symbol"])
        if not sym:
            self.db.resolve_pending_approval(approval_id, "EXPIRED")
            return False, f"Symbol {item['symbol']} no longer tracked."
        rules = self.db.get_rules()
        exec_price = float(sym["ltp"]) if float(sym["ltp"]) > 0 else float(item["price"])
        ok = self._execute_order(
            sym=sym,
            side=item["side"],
            qty=int(item["quantity"]),
            price=exec_price,
            reason=f"[USER APPROVED] {item['reason']}",
            state_before=item["state_before"],
            state_after=item["state_after"],
            is_rebuy=bool(item["is_rebuy"]),
            is_emergency_sl=bool(item["is_emergency_sl"]),
            charges=float(item["charges"]),
            rules=rules,
            is_dip_add=bool(item["is_dip_add"]),
        )
        if not ok:
            return False, "Order execution failed; approval remains pending."
        updates = dict(item.get("updates") or {})
        sym.update(updates)
        sym["last_action_at"] = now_ist().isoformat()
        self.db.upsert_symbol(sym)
        self.db.resolve_pending_approval(approval_id, "APPROVED")
        self.db.log_event(
            "TRADE",
            "APPROVED",
            item["symbol"],
            f"Approved & executed {item['action_type']}: {item['side']} {item['quantity']} sh @ Rs {exec_price:.2f}.",
        )
        return True, f"Executed {item['side']} {item['quantity']} {item['symbol']} @ Rs {exec_price:.2f}"

    def reject_pending(self, approval_id: int) -> Tuple[bool, str]:
        item = self.db.get_pending_approval(approval_id)
        if not item or item["status"] != "PENDING":
            return False, "Approval item not found or already resolved."
        self.db.resolve_pending_approval(approval_id, "REJECTED")
        rej_key = f"{item['symbol']}:{item['action_type']}"
        self._rejected_until[rej_key] = time.monotonic() + 60.0
        self.db.log_event(
            "INFO",
            "REJECTED",
            item["symbol"],
            f"Rejected {item['action_type']} ({item['side']} {item['quantity']} sh @ Rs {item['price']:.2f}). Holding position safely (60s cooldown).",
        )
        return True, f"Rejected {item['action_type']} for {item['symbol']}"

    def sync_groww_holdings(self) -> Tuple[bool, str, int]:
        """Pull real CNC holdings from connected Groww account into tracked_symbols."""
        if not self.groww.status()["connected"]:
            return False, "Groww API is not connected. Add credentials in .env and click Test Connection first.", 0
        holdings = self.groww.get_holdings()
        if not holdings:
            err = self.groww.status().get("last_error")
            if err:
                return False, f"Failed to fetch Groww holdings: {err}", 0
            return True, "Connected to Groww — 0 CNC holdings returned.", 0

        synced = 0
        for h in holdings:
            sym = h["symbol"]
            existing = self.db.get_symbol(sym)
            ltp = self.groww.get_ltp(sym, "NSE") or h["avg_entry_price"]
            prev_close = existing["prev_close"] if existing else ltp
            morning_open = existing["morning_open"] if existing else ltp
            swing_high = max(existing["swing_high"] if existing else ltp, ltp)
            # Keep existing bought_date / state if already tracked in an active trailing/rebuy state
            keep_state = existing["state"] if existing and existing["state"] in ("UPRUN_TRAILING", "DOWNRUN_WAITING") else "HOLDING"
            bought_date = existing.get("bought_date") if existing and existing.get("bought_date") else None
            self.db.upsert_symbol({
                "symbol": sym,
                "source": "PORTFOLIO",
                "state": keep_state,
                "quantity": h["quantity"],
                "initial_cycle_qty": h["quantity"],
                "avg_entry_price": h["avg_entry_price"],
                "last_buy_price": h["avg_entry_price"],
                "bought_date": bought_date,
                "ltp": ltp,
                "prev_close": prev_close,
                "morning_open": morning_open,
                "swing_high": swing_high,
            })
            synced += 1

        self.db.log_event("INFO", "SYNC", None, f"Synced {synced} real CNC holdings from Groww account.")
        return True, f"Synced {synced} holdings from Groww.", synced

    def rearm_symbol(self, symbol: str) -> Tuple[bool, str]:
        sym = self.db.get_symbol(symbol)
        if not sym:
            return False, "Symbol not found."
        new_state = "HOLDING" if int(sym["quantity"]) > 0 else "IDLE_CASH"
        self.db.upsert_symbol({
            "symbol": sym["symbol"],
            "state": new_state,
            "enabled": True,
            "peak_price": None,
            "trough_price": None,
        })
        self.db.log_event("INFO", "STATE", sym["symbol"], f"Re-armed {sym['symbol']} into {new_state}.")
        return True, f"{sym['symbol']} re-armed -> {new_state}"
