from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from backend.config import BOT_MODE, DB_PATH, DEFAULT_RULES, STARTING_PAPER_CASH, now_ist


class Database:
    """Thread-safe SQLite store for bot state, rules, orders, cycles, and events."""

    def __init__(self, db_path: str = DB_PATH) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()
        self._seed_defaults()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tracked_symbols (
                    symbol TEXT PRIMARY KEY,
                    exchange TEXT NOT NULL DEFAULT 'NSE',
                    source TEXT NOT NULL DEFAULT 'WATCHLIST',
                    sector TEXT NOT NULL DEFAULT 'Equity',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    state TEXT NOT NULL DEFAULT 'IDLE_CASH',
                    avg_entry_price REAL,
                    quantity INTEGER NOT NULL DEFAULT 0,
                    initial_cycle_qty INTEGER NOT NULL DEFAULT 0,
                    prev_close REAL NOT NULL,
                    morning_open REAL NOT NULL,
                    swing_high REAL NOT NULL,
                    ltp REAL NOT NULL,
                    peak_price REAL,
                    sold_price REAL,
                    proceeds_capital REAL NOT NULL DEFAULT 0.0,
                    trough_price REAL,
                    last_action_at TEXT,
                    cycles_completed INTEGER NOT NULL DEFAULT 0,
                    extra_shares_gained INTEGER NOT NULL DEFAULT 0,
                    realized_pnl REAL NOT NULL DEFAULT 0.0,
                    dip_buy_done INTEGER NOT NULL DEFAULT 0,
                    last_buy_price REAL,
                    anchor_buy_price REAL,
                    bought_date TEXT,
                    dip_trough_price REAL,
                    rebuy_mode TEXT,
                    rule_overrides TEXT NOT NULL DEFAULT '{}',
                    notes TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_approvals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    action_type TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    price REAL NOT NULL,
                    limit_price REAL NOT NULL,
                    gross_value REAL NOT NULL,
                    charges REAL NOT NULL DEFAULT 0.0,
                    net_value REAL NOT NULL,
                    reason TEXT NOT NULL,
                    state_before TEXT,
                    state_after TEXT,
                    is_rebuy INTEGER NOT NULL DEFAULT 0,
                    is_dip_add INTEGER NOT NULL DEFAULT 0,
                    is_emergency_sl INTEGER NOT NULL DEFAULT 0,
                    updates_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );

                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_ref TEXT UNIQUE NOT NULL,
                    broker_order_id TEXT,
                    mode TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    exchange TEXT NOT NULL DEFAULT 'NSE',
                    side TEXT NOT NULL,
                    order_type TEXT NOT NULL DEFAULT 'LIMIT',
                    product TEXT NOT NULL DEFAULT 'CNC',
                    quantity INTEGER NOT NULL,
                    price REAL NOT NULL,
                    trigger_reason TEXT NOT NULL,
                    state_before TEXT,
                    state_after TEXT,
                    gross_value REAL NOT NULL,
                    charges REAL NOT NULL DEFAULT 0.0,
                    net_value REAL NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cycles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    symbol TEXT NOT NULL,
                    sell_order_ref TEXT,
                    rebuy_order_ref TEXT,
                    entry_price REAL,
                    peak_price REAL,
                    sold_price REAL NOT NULL,
                    sold_qty INTEGER NOT NULL,
                    proceeds_capital REAL NOT NULL,
                    trough_price REAL,
                    rebuy_price REAL,
                    rebuy_qty INTEGER,
                    extra_shares INTEGER NOT NULL DEFAULT 0,
                    cycle_pnl REAL NOT NULL DEFAULT 0.0,
                    status TEXT NOT NULL DEFAULT 'OPEN_REBUY',
                    started_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    level TEXT NOT NULL,
                    category TEXT NOT NULL,
                    symbol TEXT,
                    message TEXT NOT NULL,
                    details TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS rule_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    raw_text TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    changes_json TEXT NOT NULL,
                    applied INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );
                """
            )
            # Lightweight migration for pre-existing bot.db files
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(tracked_symbols)").fetchall()}
            if "dip_buy_done" not in cols:
                conn.execute("ALTER TABLE tracked_symbols ADD COLUMN dip_buy_done INTEGER NOT NULL DEFAULT 0")
            if "last_buy_price" not in cols:
                conn.execute("ALTER TABLE tracked_symbols ADD COLUMN last_buy_price REAL")
            if "anchor_buy_price" not in cols:
                conn.execute("ALTER TABLE tracked_symbols ADD COLUMN anchor_buy_price REAL")
            if "bought_date" not in cols:
                conn.execute("ALTER TABLE tracked_symbols ADD COLUMN bought_date TEXT")
            if "dip_trough_price" not in cols:
                conn.execute("ALTER TABLE tracked_symbols ADD COLUMN dip_trough_price REAL")
            if "rebuy_mode" not in cols:
                conn.execute("ALTER TABLE tracked_symbols ADD COLUMN rebuy_mode TEXT")
            conn.commit()

    def _seed_defaults(self) -> None:
        with self._lock, self._conn() as conn:
            defaults = {
                "mode": BOT_MODE if BOT_MODE in ("PAPER", "LIVE") else "PAPER",
                "paused": False,
                "kill_switch": False,
                "paper_cash": STARTING_PAPER_CASH,
                "starting_cash": STARTING_PAPER_CASH,
                "daily_orders_count": 0,
                "daily_realized_pnl": 0.0,
                "daily_date": now_ist().strftime("%Y-%m-%d"),
                "rules": DEFAULT_RULES,
            }
            for key, value in defaults.items():
                row = conn.execute("SELECT key FROM settings WHERE key = ?", (key,)).fetchone()
                if not row:
                    conn.execute(
                        "INSERT INTO settings (key, value) VALUES (?, ?)",
                        (key, json.dumps(value)),
                    )
            conn.commit()

        # Seed realistic NSE demo stocks on first run so the dashboard is immediately alive
        if not self.list_symbols():
            from datetime import timedelta
            now_dt = now_ist()
            ts = now_dt.isoformat()
            today_str = now_dt.strftime("%Y-%m-%d")
            week_ago_str = (now_dt - timedelta(days=7)).strftime("%Y-%m-%d")
            seed_stocks = [
                # Portfolio / Holdings (RELIANCE & TCS bought TODAY = Scenario 1 eligible!)
                {
                    "symbol": "RELIANCE",
                    "source": "PORTFOLIO",
                    "sector": "Energy & Retail",
                    "state": "HOLDING",
                    "avg_entry_price": 1240.00,
                    "last_buy_price": 1240.00,
                    "bought_date": today_str,
                    "quantity": 30,
                    "initial_cycle_qty": 30,
                    "prev_close": 1292.00,
                    "morning_open": 1295.00,
                    "swing_high": 1308.00,
                    "ltp": 1298.50,
                },
                {
                    "symbol": "TCS",
                    "source": "PORTFOLIO",
                    "sector": "IT Services",
                    "state": "UPRUN_TRAILING",
                    "avg_entry_price": 3880.00,
                    "last_buy_price": 3880.00,
                    "bought_date": today_str,
                    "quantity": 10,
                    "initial_cycle_qty": 10,
                    "prev_close": 4050.00,
                    "morning_open": 4070.00,
                    "swing_high": 4135.00,
                    "ltp": 4118.00,
                    "peak_price": 4135.00,
                },
                {
                    "symbol": "INFY",
                    "source": "PORTFOLIO",
                    "sector": "IT Services",
                    "state": "DOWNRUN_WAITING",
                    "avg_entry_price": 1680.00,
                    "last_buy_price": 1680.00,
                    "bought_date": today_str,
                    "quantity": 0,
                    "initial_cycle_qty": 20,
                    "prev_close": 1768.00,
                    "morning_open": 1760.00,
                    "swing_high": 1812.00,
                    "ltp": 1732.00,
                    "peak_price": 1812.00,
                    "sold_price": 1772.00,
                    "proceeds_capital": 35370.40,
                    "trough_price": 1718.00,
                },
                # HDFCBANK bought 1 week ago (Scenario 2: multi-day move >1 day -> blocked!)
                {
                    "symbol": "HDFCBANK",
                    "source": "PORTFOLIO",
                    "sector": "Banking",
                    "state": "HOLDING",
                    "avg_entry_price": 1600.00,
                    "last_buy_price": 1600.00,
                    "bought_date": week_ago_str,
                    "quantity": 22,
                    "initial_cycle_qty": 22,
                    "prev_close": 1680.00,
                    "morning_open": 1682.00,
                    "swing_high": 1695.00,
                    "ltp": 1688.00,
                },
                # Watchlist (waiting in cash for -5% morning dip entries)
                {
                    "symbol": "TATAMOTORS",
                    "source": "WATCHLIST",
                    "sector": "Auto",
                    "state": "IDLE_CASH",
                    "avg_entry_price": None,
                    "quantity": 0,
                    "initial_cycle_qty": 0,
                    "prev_close": 820.00,
                    "morning_open": 808.00,
                    "swing_high": 838.00,
                    "ltp": 794.00,
                },
                {
                    "symbol": "SBIN",
                    "source": "WATCHLIST",
                    "sector": "Banking",
                    "state": "IDLE_CASH",
                    "avg_entry_price": None,
                    "quantity": 0,
                    "initial_cycle_qty": 0,
                    "prev_close": 815.00,
                    "morning_open": 810.00,
                    "swing_high": 828.00,
                    "ltp": 798.50,
                },
                {
                    "symbol": "ICICIBANK",
                    "source": "WATCHLIST",
                    "sector": "Banking",
                    "state": "IDLE_CASH",
                    "avg_entry_price": None,
                    "quantity": 0,
                    "initial_cycle_qty": 0,
                    "prev_close": 1280.00,
                    "morning_open": 1278.00,
                    "swing_high": 1295.00,
                    "ltp": 1269.00,
                },
                {
                    "symbol": "ITC",
                    "source": "WATCHLIST",
                    "sector": "FMCG",
                    "state": "IDLE_CASH",
                    "avg_entry_price": None,
                    "quantity": 0,
                    "initial_cycle_qty": 0,
                    "prev_close": 482.00,
                    "morning_open": 480.00,
                    "swing_high": 490.00,
                    "ltp": 476.25,
                },
                # Dynamic Scanner Picks
                {
                    "symbol": "TRENT",
                    "source": "SCANNER",
                    "sector": "Retail",
                    "state": "IDLE_CASH",
                    "avg_entry_price": None,
                    "quantity": 0,
                    "initial_cycle_qty": 0,
                    "prev_close": 6850.00,
                    "morning_open": 6640.00,
                    "swing_high": 6980.00,
                    "ltp": 6580.00,
                },
                {
                    "symbol": "HAL",
                    "source": "SCANNER",
                    "sector": "Defence",
                    "state": "IDLE_CASH",
                    "avg_entry_price": None,
                    "quantity": 0,
                    "initial_cycle_qty": 0,
                    "prev_close": 4240.00,
                    "morning_open": 4180.00,
                    "swing_high": 4310.00,
                    "ltp": 4145.00,
                },
            ]
            for s in seed_stocks:
                s["updated_at"] = ts
                self.upsert_symbol(s)

            # Seed one open cycle for INFY matching its DOWNRUN_WAITING state
            with self._lock, self._conn() as conn:
                conn.execute(
                    """
                    INSERT INTO cycles (
                        symbol, sell_order_ref, entry_price, peak_price, sold_price,
                        sold_qty, proceeds_capital, trough_price, status, started_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "INFY",
                        "ORD-SEED-INFY-1",
                        1680.00,
                        1812.00,
                        1772.00,
                        20,
                        35370.40,
                        1718.00,
                        "OPEN_REBUY",
                        ts,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO orders (
                        order_ref, mode, symbol, exchange, side, order_type, product,
                        quantity, price, trigger_reason, state_before, state_after,
                        gross_value, charges, net_value, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "ORD-SEED-INFY-1",
                        "PAPER",
                        "INFY",
                        "NSE",
                        "SELL",
                        "LIMIT",
                        "CNC",
                        20,
                        1772.00,
                        "Peak-trail exit: dropped 2.21% (> 2.0%) from peak Rs 1812.00 after crossing +5% target",
                        "UPRUN_TRAILING",
                        "DOWNRUN_WAITING",
                        35440.00,
                        69.60,
                        35370.40,
                        "FILLED",
                        ts,
                    ),
                )
                conn.commit()

            self.log_event(
                "INFO",
                "SYSTEM",
                None,
                "GrowwPulse Bot initialized in PAPER mode with Morning Peak-Trail & Dip-Rebound strategy.",
            )

    # --- Settings ---
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return json.loads(row["value"]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )
            conn.commit()

    def get_rules(self) -> Dict[str, Any]:
        stored = self.get_setting("rules", {}) or {}
        merged = dict(DEFAULT_RULES)
        merged.update(stored)
        return merged

    def update_rules(self, patch: Dict[str, Any]) -> Dict[str, Any]:
        rules = self.get_rules()
        for k, v in patch.items():
            if k in DEFAULT_RULES:
                rules[k] = v
        self.set_setting("rules", rules)
        return rules

    def reset_daily_counters_if_needed(self) -> None:
        today = now_ist().strftime("%Y-%m-%d")
        if self.get_setting("daily_date") != today:
            self.set_setting("daily_date", today)
            self.set_setting("daily_orders_count", 0)
            self.set_setting("daily_realized_pnl", 0.0)

    # --- Symbols ---
    def _row_to_symbol(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["enabled"] = bool(d["enabled"])
        d["dip_buy_done"] = bool(d.get("dip_buy_done", 0))
        d["rule_overrides"] = json.loads(d["rule_overrides"] or "{}")
        return d

    def list_symbols(self, source: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            if source and source.upper() != "ALL":
                rows = conn.execute(
                    "SELECT * FROM tracked_symbols WHERE source = ? ORDER BY symbol",
                    (source.upper(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tracked_symbols ORDER BY "
                    "CASE state WHEN 'UPRUN_TRAILING' THEN 0 WHEN 'DOWNRUN_WAITING' THEN 1 "
                    "WHEN 'DIP_TRAILING' THEN 2 WHEN 'HOLDING' THEN 3 WHEN 'IDLE_CASH' THEN 4 ELSE 5 END, symbol"
                ).fetchall()
            return [self._row_to_symbol(r) for r in rows]

    def get_symbol(self, symbol: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM tracked_symbols WHERE symbol = ?",
                (symbol.upper(),),
            ).fetchone()
            return self._row_to_symbol(row) if row else None

    def upsert_symbol(self, data: Dict[str, Any]) -> Dict[str, Any]:
        sym = data["symbol"].upper()
        existing = self.get_symbol(sym) or {}
        now = now_ist().isoformat()
        overrides = data.get("rule_overrides", existing.get("rule_overrides", {}))
        if isinstance(overrides, str):
            overrides = json.loads(overrides)
        avg_entry = data.get("avg_entry_price", existing.get("avg_entry_price"))
        prev_close = float(data.get("prev_close", existing.get("prev_close", 100.0)))
        record = {
            "symbol": sym,
            "exchange": data.get("exchange", existing.get("exchange", "NSE")),
            "source": data.get("source", existing.get("source", "WATCHLIST")).upper(),
            "sector": data.get("sector", existing.get("sector", "Equity")),
            "enabled": 1 if data.get("enabled", existing.get("enabled", True)) else 0,
            "state": data.get("state", existing.get("state", "IDLE_CASH")),
            "avg_entry_price": avg_entry,
            "quantity": int(data.get("quantity", existing.get("quantity", 0))),
            "initial_cycle_qty": int(data.get("initial_cycle_qty", existing.get("initial_cycle_qty", 0))),
            "prev_close": prev_close,
            "morning_open": float(data.get("morning_open", existing.get("morning_open", 100.0))),
            "swing_high": float(data.get("swing_high", existing.get("swing_high", 100.0))),
            "ltp": float(data.get("ltp", existing.get("ltp", 100.0))),
            "peak_price": data.get("peak_price", existing.get("peak_price")),
            "sold_price": data.get("sold_price", existing.get("sold_price")),
            "proceeds_capital": float(data.get("proceeds_capital", existing.get("proceeds_capital", 0.0))),
            "trough_price": data.get("trough_price", existing.get("trough_price")),
            "last_action_at": data.get("last_action_at", existing.get("last_action_at")),
            "cycles_completed": int(data.get("cycles_completed", existing.get("cycles_completed", 0))),
            "extra_shares_gained": int(data.get("extra_shares_gained", existing.get("extra_shares_gained", 0))),
            "realized_pnl": float(data.get("realized_pnl", existing.get("realized_pnl", 0.0))),
            "dip_buy_done": 1 if data.get("dip_buy_done", existing.get("dip_buy_done", False)) else 0,
            "last_buy_price": data.get("last_buy_price", existing.get("last_buy_price", avg_entry)),
            "anchor_buy_price": data.get("anchor_buy_price", existing.get("anchor_buy_price", prev_close)),
            "bought_date": data.get("bought_date", existing.get("bought_date")),
            "dip_trough_price": data.get("dip_trough_price", existing.get("dip_trough_price")),
            "rebuy_mode": data.get("rebuy_mode", existing.get("rebuy_mode")),
            "rule_overrides": json.dumps(overrides),
            "notes": data.get("notes", existing.get("notes", "")),
            "updated_at": now,
        }
        cols = list(record.keys())
        placeholders = ", ".join("?" for _ in cols)
        updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "symbol")
        with self._lock, self._conn() as conn:
            conn.execute(
                f"INSERT INTO tracked_symbols ({', '.join(cols)}) VALUES ({placeholders}) "
                f"ON CONFLICT(symbol) DO UPDATE SET {updates}",
                [record[c] for c in cols],
            )
            conn.commit()
        return self.get_symbol(sym) or {}

    def delete_symbol(self, symbol: str) -> bool:
        with self._lock, self._conn() as conn:
            cur = conn.execute("DELETE FROM tracked_symbols WHERE symbol = ?", (symbol.upper(),))
            conn.commit()
            return cur.rowcount > 0

    # --- Orders ---
    def record_order(self, order: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock, self._conn() as conn:
            conn.execute(
                """
                INSERT INTO orders (
                    order_ref, broker_order_id, mode, symbol, exchange, side, order_type,
                    product, quantity, price, trigger_reason, state_before, state_after,
                    gross_value, charges, net_value, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order["order_ref"],
                    order.get("broker_order_id"),
                    order["mode"],
                    order["symbol"],
                    order.get("exchange", "NSE"),
                    order["side"],
                    order.get("order_type", "LIMIT"),
                    order.get("product", "CNC"),
                    int(order["quantity"]),
                    float(order["price"]),
                    order["trigger_reason"],
                    order.get("state_before"),
                    order.get("state_after"),
                    float(order["gross_value"]),
                    float(order.get("charges", 0.0)),
                    float(order["net_value"]),
                    order.get("status", "FILLED"),
                    order.get("created_at", now_ist().isoformat()),
                ),
            )
            conn.commit()
        return order

    def list_orders(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Cycles ---
    def open_cycle(
        self,
        symbol: str,
        sell_order_ref: str,
        entry_price: float,
        peak_price: float,
        sold_price: float,
        sold_qty: int,
        proceeds_capital: float,
    ) -> int:
        cycle_pnl = round(proceeds_capital - (entry_price * sold_qty), 2)
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO cycles (
                    symbol, sell_order_ref, entry_price, peak_price, sold_price,
                    sold_qty, proceeds_capital, trough_price, cycle_pnl, status, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN_REBUY', ?)
                """,
                (
                    symbol.upper(),
                    sell_order_ref,
                    entry_price,
                    peak_price,
                    sold_price,
                    sold_qty,
                    proceeds_capital,
                    sold_price,
                    cycle_pnl,
                    now_ist().isoformat(),
                ),
            )
            conn.commit()
            return int(cur.lastrowid)

    def update_open_cycle_trough(self, symbol: str, trough_price: float) -> None:
        with self._lock, self._conn() as conn:
            conn.execute(
                "UPDATE cycles SET trough_price = ? WHERE symbol = ? AND status = 'OPEN_REBUY'",
                (trough_price, symbol.upper()),
            )
            conn.commit()

    def close_open_cycle(
        self,
        symbol: str,
        rebuy_order_ref: str,
        trough_price: float,
        rebuy_price: float,
        rebuy_qty: int,
    ) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM cycles WHERE symbol = ? AND status = 'OPEN_REBUY' ORDER BY id DESC LIMIT 1",
                (symbol.upper(),),
            ).fetchone()
            if not row:
                return None
            extra_shares = rebuy_qty - int(row["sold_qty"])
            conn.execute(
                """
                UPDATE cycles SET
                    rebuy_order_ref = ?,
                    trough_price = ?,
                    rebuy_price = ?,
                    rebuy_qty = ?,
                    extra_shares = ?,
                    status = 'COMPLETED',
                    completed_at = ?
                WHERE id = ?
                """,
                (
                    rebuy_order_ref,
                    trough_price,
                    rebuy_price,
                    rebuy_qty,
                    extra_shares,
                    now_ist().isoformat(),
                    row["id"],
                ),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM cycles WHERE id = ?", (row["id"],)).fetchone()
            return dict(updated) if updated else None

    def list_cycles(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM cycles ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Events ---
    def log_event(
        self,
        level: str,
        category: str,
        symbol: Optional[str],
        message: str,
        details: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        ts = now_ist().isoformat()
        det = details or {}
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO events (level, category, symbol, message, details, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (level.upper(), category.upper(), symbol.upper() if symbol else None, message, json.dumps(det), ts),
            )
            conn.commit()
        return {"level": level.upper(), "category": category.upper(), "symbol": symbol, "message": message, "details": det, "created_at": ts}

    def list_events(self, limit: int = 120) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["details"] = json.loads(d["details"] or "{}")
                out.append(d)
            return out

    # --- Rule History ---
    def add_rule_history(self, raw_text: str, summary: str, changes: Dict[str, Any], applied: bool = True) -> None:
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO rule_history (raw_text, summary, changes_json, applied, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (raw_text, summary, json.dumps(changes), 1 if applied else 0, now_ist().isoformat()),
            )
            conn.commit()

    def list_rule_history(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM rule_history ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["changes"] = json.loads(d["changes_json"] or "{}")
                d["applied"] = bool(d["applied"])
                out.append(d)
            return out

    # --- Pending Manual Approvals ---
    def _row_to_approval(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["is_rebuy"] = bool(d["is_rebuy"])
        d["is_dip_add"] = bool(d["is_dip_add"])
        d["is_emergency_sl"] = bool(d["is_emergency_sl"])
        d["updates"] = json.loads(d.get("updates_json") or "{}")
        return d

    def has_pending_approval(self, symbol: str) -> bool:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT id FROM pending_approvals WHERE symbol = ? AND status = 'PENDING' LIMIT 1",
                (symbol.upper(),),
            ).fetchone()
            return row is not None

    def create_pending_approval(self, data: Dict[str, Any]) -> Dict[str, Any]:
        ts = now_ist().isoformat()
        with self._lock, self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO pending_approvals (
                    symbol, side, action_type, quantity, price, limit_price,
                    gross_value, charges, net_value, reason, state_before, state_after,
                    is_rebuy, is_dip_add, is_emergency_sl, updates_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (
                    data["symbol"].upper(),
                    data["side"].upper(),
                    data["action_type"],
                    int(data["quantity"]),
                    float(data["price"]),
                    float(data["limit_price"]),
                    float(data["gross_value"]),
                    float(data.get("charges", 0.0)),
                    float(data["net_value"]),
                    data["reason"],
                    data.get("state_before"),
                    data.get("state_after"),
                    1 if data.get("is_rebuy") else 0,
                    1 if data.get("is_dip_add") else 0,
                    1 if data.get("is_emergency_sl") else 0,
                    json.dumps(data.get("updates") or {}),
                    ts,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM pending_approvals WHERE id = ?", (cur.lastrowid,)).fetchone()
            return self._row_to_approval(row)

    def get_pending_approval(self, approval_id: int) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM pending_approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            return self._row_to_approval(row) if row else None

    def list_pending_approvals(self, status: Optional[str] = "PENDING", limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM pending_approvals WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status.upper(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM pending_approvals ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return [self._row_to_approval(r) for r in rows]

    def resolve_pending_approval(self, approval_id: int, status: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._conn() as conn:
            conn.execute(
                "UPDATE pending_approvals SET status = ?, resolved_at = ? WHERE id = ?",
                (status.upper(), now_ist().isoformat(), approval_id),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM pending_approvals WHERE id = ?", (approval_id,)).fetchone()
            return self._row_to_approval(row) if row else None

