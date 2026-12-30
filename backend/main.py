from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.backtester import run_backtest
from backend.database import Database
from backend.engine import TradingEngine

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"

db = Database()
engine = TradingEngine(db)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await engine.start()
    yield
    await engine.stop()


app = FastAPI(title="GrowwPulse Trading Bot API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class NaturalRuleReq(BaseModel):
    text: str
    apply_now: bool = True


class SymbolAddReq(BaseModel):
    symbol: str
    source: str = "WATCHLIST"
    price: float = 1000.0
    sector: str = "Equity"
    quantity: int = 0
    avg_entry_price: Optional[float] = None
    bought_date: Optional[str] = None


class SymbolOverrideReq(BaseModel):
    enabled: Optional[bool] = None
    rule_overrides: Optional[Dict[str, Any]] = None


class ScenarioReq(BaseModel):
    symbol: str
    scenario: str


class BacktestReq(BaseModel):
    symbol: str = "RELIANCE"
    initial_capital: float = 100000.0
    start_price: float = 1240.0
    steps: int = 240
    seed: int = 7
    regime: str = "volatile_cycles"
    start_invested: bool = True
    data_source: str = "synthetic"  # 'synthetic' | 'groww'
    interval_minutes: int = 5
    days: int = 5
    rule_overrides: Dict[str, Any] = Field(default_factory=dict)


class ControlReq(BaseModel):
    mode: Optional[str] = None
    paused: Optional[bool] = None
    kill_switch: Optional[bool] = None
    auto_tick: Optional[bool] = None
    tick_interval_sec: Optional[float] = None
    bypass_morning_window_in_paper: Optional[bool] = None
    reset_paper_cash: Optional[float] = None


@app.get("/api/snapshot")
async def get_snapshot() -> Dict[str, Any]:
    return engine.build_snapshot()


@app.get("/api/symbol/{symbol}/chart")
async def get_symbol_chart(symbol: str) -> Dict[str, Any]:
    sym = db.get_symbol(symbol)
    if not sym:
        raise HTTPException(status_code=404, detail="Symbol not found")
    rules = db.get_rules()
    enriched = engine._enrich_symbol(sym, rules)
    candles = engine.paper.get_candles(sym["symbol"], float(sym["ltp"]), float(sym["prev_close"]))
    orders = [o for o in db.list_orders(100) if o["symbol"] == sym["symbol"]][:20]
    return {"symbol": enriched, "candles": candles, "orders": orders}


@app.post("/api/approvals/{approval_id}/approve")
async def approve_order(approval_id: int) -> Dict[str, Any]:
    ok, msg = engine.approve_pending(approval_id)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await engine.broadcast()
    return {"ok": True, "message": msg}


@app.post("/api/approvals/{approval_id}/reject")
async def reject_order(approval_id: int) -> Dict[str, Any]:
    ok, msg = engine.reject_pending(approval_id)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await engine.broadcast()
    return {"ok": True, "message": msg}


@app.post("/api/rules")
async def update_global_rules(patch: Dict[str, Any]) -> Dict[str, Any]:
    rules = db.update_rules(patch)
    db.log_event("INFO", "RULE", None, f"Updated strategy parameters: {', '.join(patch.keys())}")
    await engine.broadcast()
    return {"ok": True, "rules": rules}


@app.post("/api/rules/parse")
async def parse_rule(req: NaturalRuleReq) -> Dict[str, Any]:
    result = engine.apply_natural_rule(req.text, apply_now=req.apply_now)
    if req.apply_now and result["understood"]:
        await engine.broadcast()
    return result


@app.post("/api/symbols")
async def add_symbol(req: SymbolAddReq) -> Dict[str, Any]:
    rec = engine.add_symbol(
        symbol=req.symbol,
        source=req.source,
        price=req.price,
        sector=req.sector,
        quantity=req.quantity,
        avg_entry_price=req.avg_entry_price,
        bought_date=req.bought_date,
    )
    await engine.broadcast()
    return {"ok": True, "symbol": rec}


@app.patch("/api/symbols/{symbol}")
async def patch_symbol(symbol: str, req: SymbolOverrideReq) -> Dict[str, Any]:
    sym = db.get_symbol(symbol)
    if not sym:
        raise HTTPException(status_code=404, detail="Symbol not found")
    update_data: Dict[str, Any] = {"symbol": sym["symbol"]}
    if req.enabled is not None:
        update_data["enabled"] = req.enabled
    if req.rule_overrides is not None:
        update_data["rule_overrides"] = req.rule_overrides
    updated = db.upsert_symbol(update_data)
    db.log_event("INFO", "RULE", sym["symbol"], f"Updated symbol settings/overrides for {sym['symbol']}.")
    await engine.broadcast()
    return {"ok": True, "symbol": updated}


@app.delete("/api/symbols/{symbol}")
async def delete_symbol(symbol: str) -> Dict[str, Any]:
    ok = db.delete_symbol(symbol)
    if not ok:
        raise HTTPException(status_code=404, detail="Symbol not found")
    db.log_event("INFO", "WATCHLIST", symbol.upper(), f"Removed {symbol.upper()} from tracking.")
    await engine.broadcast()
    return {"ok": True}


@app.post("/api/symbols/{symbol}/sell")
async def manual_sell(symbol: str) -> Dict[str, Any]:
    ok, msg = engine.trigger_manual_sell(symbol)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await engine.broadcast()
    return {"ok": True, "message": msg}


@app.post("/api/symbols/{symbol}/rearm")
async def rearm_symbol(symbol: str) -> Dict[str, Any]:
    ok, msg = engine.rearm_symbol(symbol)
    if not ok:
        raise HTTPException(status_code=404, detail=msg)
    await engine.broadcast()
    return {"ok": True, "message": msg}


@app.post("/api/scanner/refresh")
async def refresh_scanner() -> Dict[str, Any]:
    picks = engine.refresh_scanner()
    await engine.broadcast()
    return {"ok": True, "picks": picks}


@app.post("/api/simulator/scenario")
async def run_scenario(req: ScenarioReq) -> Dict[str, Any]:
    from datetime import timedelta
    from backend.config import now_ist

    sym = db.get_symbol(req.symbol)
    if not sym:
        raise HTTPException(status_code=404, detail="Symbol not found")
    today_str = now_ist().strftime("%Y-%m-%d")
    week_ago_str = (now_ist() - timedelta(days=7)).strftime("%Y-%m-%d")

    if req.scenario in ("dip_entry", "dip_rebound_buy"):
        sym = db.upsert_symbol({
            "symbol": sym["symbol"],
            "state": "IDLE_CASH",
            "quantity": 0,
            "avg_entry_price": None,
            "anchor_buy_price": float(sym["prev_close"]),
            "peak_price": None,
            "trough_price": None,
            "dip_trough_price": None,
            "rebuy_mode": None,
            "dip_buy_done": False,
            "ltp": sym["prev_close"],
        })
        anchor = float(sym["prev_close"])
    elif req.scenario == "morning_open_selloff":
        base_open = float(sym["ltp"])
        sym = db.upsert_symbol({
            "symbol": sym["symbol"],
            "state": "HOLDING",
            "quantity": max(int(sym["quantity"]), 20),
            "initial_cycle_qty": max(int(sym["quantity"]), 20),
            "avg_entry_price": base_open,
            "last_buy_price": base_open,
            "morning_open": base_open,
            "bought_date": today_str,
            "peak_price": None,
            "trough_price": None,
            "dip_trough_price": None,
            "rebuy_mode": None,
            "dip_buy_done": False,
        })
        anchor = base_open
    elif req.scenario == "multiday_blocked":
        base_entry = float(sym["avg_entry_price"] or sym["ltp"])
        sym = db.upsert_symbol({
            "symbol": sym["symbol"],
            "state": "HOLDING",
            "quantity": max(int(sym["quantity"]), 20),
            "avg_entry_price": base_entry,
            "last_buy_price": base_entry,
            "bought_date": week_ago_str,
            "peak_price": None,
            "trough_price": None,
            "dip_buy_done": False,
        })
        anchor = base_entry
    else:
        # Same-day move scenarios (Scenario 1): set bought_date = today!
        base_entry = float(sym["avg_entry_price"] or sym["ltp"])
        sym = db.upsert_symbol({
            "symbol": sym["symbol"],
            "state": "HOLDING",
            "quantity": max(int(sym["quantity"]), 20),
            "initial_cycle_qty": max(int(sym["quantity"]), 20),
            "avg_entry_price": base_entry,
            "last_buy_price": base_entry,
            "bought_date": today_str,
            "peak_price": None,
            "trough_price": None,
            "dip_buy_done": False,
        })
        anchor = base_entry

    label = engine.paper.queue_scenario(sym["symbol"], req.scenario, float(sym["ltp"]), anchor)
    db.log_event("INFO", "SIMULATOR", sym["symbol"], f"Scenario queued: {label}")
    await engine.broadcast()
    return {"ok": True, "label": label}


@app.post("/api/simulator/step")
async def manual_step() -> Dict[str, Any]:
    return await engine.step_all_symbols()


@app.post("/api/control")
async def update_control(req: ControlReq) -> Dict[str, Any]:
    if req.mode is not None:
        m = req.mode.upper()
        if m not in ("PAPER", "LIVE"):
            raise HTTPException(status_code=400, detail="Mode must be PAPER or LIVE")
        if m == "LIVE":
            st = engine.groww.status()
            if not st["live_ready"]:
                raise HTTPException(
                    status_code=400,
                    detail="LIVE mode blocked: configure .env credentials, install growwapi, and register static IP per SEBI 2026 rules.",
                )
            ok, msg = engine.groww.connect()
            if not ok:
                raise HTTPException(status_code=400, detail=msg)
            syms = [s["symbol"] for s in db.list_symbols()]
            engine.groww.start_live_feed(syms)
        else:
            engine.groww.stop_live_feed()
        db.set_setting("mode", m)
        db.log_event("WARN" if m == "LIVE" else "INFO", "MODE", None, f"Switched bot mode to {m}.")

    if req.paused is not None:
        db.set_setting("paused", req.paused)
        db.log_event("INFO", "CONTROL", None, "Trading engine paused." if req.paused else "Trading engine resumed.")
    if req.kill_switch is not None:
        db.set_setting("kill_switch", req.kill_switch)
        if req.kill_switch:
            db.set_setting("paused", True)
            db.log_event("WARN", "RISK", None, "EMERGENCY KILL SWITCH ACTIVATED — all automated orders halted.")
        else:
            db.log_event("INFO", "RISK", None, "Emergency kill switch cleared.")
    if req.auto_tick is not None:
        engine.auto_tick = req.auto_tick
    if req.tick_interval_sec is not None:
        engine.tick_interval_sec = max(0.3, min(10.0, float(req.tick_interval_sec)))
    if req.bypass_morning_window_in_paper is not None:
        engine.bypass_morning_window_in_paper = req.bypass_morning_window_in_paper
    if req.reset_paper_cash is not None:
        db.set_setting("paper_cash", float(req.reset_paper_cash))
        db.set_setting("starting_cash", float(req.reset_paper_cash))
        db.log_event("INFO", "CONTROL", None, f"Paper cash reset to Rs {req.reset_paper_cash:,.2f}")

    snap = engine.build_snapshot()
    await engine.broadcast(snap)
    return snap


@app.post("/api/backtest")
async def run_bt(req: BacktestReq) -> Dict[str, Any]:
    rules = db.get_rules()
    rules.update(req.rule_overrides or {})
    candles = None
    if req.data_source.lower() == "groww":
        candles, err = engine.groww.get_historical_candles(
            symbol=req.symbol,
            exchange="NSE",
            interval_minutes=req.interval_minutes,
            days=req.days,
        )
        if err:
            raise HTTPException(status_code=400, detail=err)
    return run_backtest(
        symbol=req.symbol,
        rules=rules,
        initial_capital=req.initial_capital,
        start_price=req.start_price,
        steps=req.steps,
        seed=req.seed,
        regime=req.regime,
        start_invested=req.start_invested,
        candles=candles,
        data_source=req.data_source.lower(),
    )


@app.post("/api/groww/test-connection")
async def test_groww_connection() -> Dict[str, Any]:
    ok, msg = engine.groww.connect()
    return {"ok": ok, "message": msg, "status": engine.groww.status()}


@app.post("/api/groww/sync-holdings")
async def sync_groww_holdings() -> Dict[str, Any]:
    ok, msg, count = engine.sync_groww_holdings()
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await engine.broadcast()
    return {"ok": True, "message": msg, "synced_count": count}


@app.post("/api/groww/feed/start")
async def start_groww_feed() -> Dict[str, Any]:
    syms = [s["symbol"] for s in db.list_symbols()]
    ok, msg = engine.groww.start_live_feed(syms)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await engine.broadcast()
    return {"ok": True, "message": msg, "status": engine.groww.status()}


@app.post("/api/groww/feed/stop")
async def stop_groww_feed() -> Dict[str, Any]:
    engine.groww.stop_live_feed()
    await engine.broadcast()
    return {"ok": True, "message": "GrowwFeed WebSocket stopped.", "status": engine.groww.status()}


@app.post("/api/telegram/test")
async def test_telegram() -> Dict[str, Any]:
    ok, msg = await engine.telegram.send_test_message()
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg, "status": engine.telegram.status()}


@app.websocket("/ws/live")
async def ws_live(websocket: WebSocket) -> None:
    await websocket.accept()
    queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue(maxsize=5)

    def _push(data: Dict[str, Any]) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(data)
        except asyncio.QueueFull:
            pass

    engine.subscribe(_push)
    try:
        await websocket.send_json(engine.build_snapshot())
        while True:
            data = await queue.get()
            await websocket.send_json(data)
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        engine.unsubscribe(_push)


if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(str(FRONTEND_DIR / "index.html"))
