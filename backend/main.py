from __future__ import annotations

import asyncio
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend.backtester import run_backtest
from backend.config import BOT_API_TOKEN, BOT_ENABLE_DOCS, redact_error
from backend.database import Database
from backend.engine import TradingEngine, DEMO_SOURCES
from backend.validation import RuleValidationError, validate_rule_patch, validate_symbol

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"

db = Database()
engine = TradingEngine(db)


@asynccontextmanager
async def lifespan(_: FastAPI):
    await engine.start()
    yield
    await engine.stop()


app = FastAPI(title="GrowwPulse Trading Bot API", version="1.1.0", lifespan=lifespan,
              docs_url="/api/docs" if BOT_ENABLE_DOCS else None,
              redoc_url=None, openapi_url="/api/openapi.json" if BOT_ENABLE_DOCS else None)

_hits: Dict[str, deque] = defaultdict(deque)


def _is_loopback(host: Optional[str]) -> bool:
    return host in ("127.0.0.1", "::1", "localhost", "testclient")


def _authorized(request: Request) -> bool:
    if BOT_API_TOKEN:
        header = request.headers.get("authorization", "")
        token = header[7:] if header.lower().startswith("bearer ") else request.headers.get("x-api-token", "")
        return bool(token) and secrets.compare_digest(token, BOT_API_TOKEN)
    return _is_loopback(request.client.host if request.client else None)


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/"):
        now = time.time()
        key = request.client.host if request.client else "?"
        bucket = _hits[key]
        while bucket and now - bucket[0] > 60:
            bucket.popleft()
        if len(bucket) >= 300:
            return JSONResponse({"detail": "Rate limit exceeded"}, status_code=429)
        bucket.append(now)
        if int(request.headers.get("content-length") or 0) > 65536:
            return JSONResponse({"detail": "Request too large"}, status_code=413)
        if not _authorized(request):
            return JSONResponse(
                {"detail": "Unauthorized. Set BOT_API_TOKEN and send it as a Bearer token, "
                           "or access from loopback only."}, status_code=401)
    response = await call_next(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self' ws: wss:; frame-ancestors 'none'")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


class NaturalRuleReq(BaseModel):
    text: str = Field(max_length=500)
    apply_now: bool = False
    confirm_weakening: bool = False


class SymbolAddReq(BaseModel):
    symbol: str = Field(max_length=20)
    source: str = Field(default="WATCHLIST", max_length=20)
    price: float = Field(default=1000.0, gt=0, le=1_000_000)
    sector: str = Field(default="Equity", max_length=60)
    quantity: int = Field(default=0, ge=0, le=1_000_000)
    avg_entry_price: Optional[float] = Field(default=None, gt=0)
    bought_date: Optional[str] = Field(default=None, max_length=10)
    exchange: str = Field(default="NSE", max_length=3)


class SymbolOverrideReq(BaseModel):
    enabled: Optional[bool] = None
    rule_overrides: Optional[Dict[str, Any]] = None
    confirm_weakening: bool = False


class ScenarioReq(BaseModel):
    symbol: str = Field(max_length=20)
    scenario: str = Field(max_length=60)


class BacktestReq(BaseModel):
    symbol: str = Field(default="RELIANCE", max_length=20)
    initial_capital: float = Field(default=100000.0, gt=0, le=10_000_000)
    start_price: float = Field(default=1240.0, gt=0)
    steps: int = Field(default=240, ge=10, le=5000)
    seed: int = 7
    regime: str = Field(default="volatile_cycles", max_length=40)
    start_invested: bool = True
    data_source: str = Field(default="synthetic", max_length=20)
    interval_minutes: int = Field(default=5, ge=1, le=60)
    days: int = Field(default=5, ge=1, le=90)
    rule_overrides: Dict[str, Any] = Field(default_factory=dict)


class ControlReq(BaseModel):
    mode: Optional[str] = None
    confirm_live: bool = False
    paused: Optional[bool] = None
    kill_switch: Optional[bool] = None
    auto_tick: Optional[bool] = None
    tick_interval_sec: Optional[float] = Field(default=None, ge=0.3, le=10.0)
    bypass_morning_window_in_paper: Optional[bool] = None
    reset_paper_cash: Optional[float] = Field(default=None, ge=0, le=10_000_000)


class RulesReq(BaseModel):
    patch: Dict[str, Any] = Field(default_factory=dict)
    confirm_weakening: bool = False


class SyncReq(BaseModel):
    confirm: bool = False


@app.get("/api/snapshot")
async def get_snapshot() -> Dict[str, Any]:
    return await asyncio.to_thread(engine.build_snapshot)


@app.get("/api/symbol/{symbol}/chart")
async def get_symbol_chart(symbol: str) -> Dict[str, Any]:
    sym = db.get_symbol(validate_symbol(symbol))
    if not sym:
        raise HTTPException(status_code=404, detail="Symbol not found")
    enriched = engine._enrich_symbol(sym, db.get_rules())
    candles = engine.paper.get_candles(sym["symbol"], float(sym["ltp"] or 100), float(sym["prev_close"] or 100)) \
        if sym.get("source") in DEMO_SOURCES else []
    orders = [o for o in db.list_orders(100) if o["symbol"] == sym["symbol"]][:20]
    return {"symbol": enriched, "candles": candles, "orders": orders,
            "candles_label": "SIMULATED (paper demo)" if candles else "No live candles loaded"}


@app.post("/api/approvals/{approval_id}/approve")
async def approve_order(approval_id: int) -> Dict[str, Any]:
    ok, msg = await asyncio.to_thread(engine.approve_pending, approval_id)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await engine.broadcast()
    return {"ok": True, "message": msg}


@app.post("/api/approvals/{approval_id}/reject")
async def reject_order(approval_id: int) -> Dict[str, Any]:
    ok, msg = await asyncio.to_thread(engine.reject_pending, approval_id)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await engine.broadcast()
    return {"ok": True, "message": msg}


@app.post("/api/rules")
async def update_global_rules(req: RulesReq) -> Dict[str, Any]:
    # Back-compat: frontend may send {patch:{...},confirm_weakening} (new) —
    # raw patch dicts are rejected so weakening confirm cannot be bypassed.
    try:
        rules = await asyncio.to_thread(db.update_rules, req.patch, req.confirm_weakening)
    except RuleValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    db.log_event("INFO", "RULE", None, f"Updated strategy parameters: {', '.join(req.patch.keys())}")
    await engine.broadcast()
    return {"ok": True, "rules": rules}


@app.post("/api/rules/parse")
async def parse_rule(req: NaturalRuleReq) -> Dict[str, Any]:
    result = await asyncio.to_thread(engine.apply_natural_rule, req.text,
                                     req.apply_now, req.confirm_weakening)
    if result.get("applied"):
        await engine.broadcast()
    return result


@app.post("/api/symbols")
async def add_symbol(req: SymbolAddReq) -> Dict[str, Any]:
    try:
        rec = await asyncio.to_thread(engine.add_symbol, req.symbol, req.source, req.price,
                                      req.sector, req.quantity, req.avg_entry_price,
                                      req.bought_date, req.exchange)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await engine.broadcast()
    return {"ok": True, "symbol": rec}


@app.patch("/api/symbols/{symbol}")
async def patch_symbol(symbol: str, req: SymbolOverrideReq) -> Dict[str, Any]:
    sym = db.get_symbol(validate_symbol(symbol))
    if not sym:
        raise HTTPException(status_code=404, detail="Symbol not found")
    update_data: Dict[str, Any] = {"symbol": sym["symbol"]}
    if req.enabled is not None:
        update_data["enabled"] = req.enabled
    if req.rule_overrides is not None:
        try:
            clean, _ = validate_rule_patch(req.rule_overrides, db.get_rules(),
                                           confirm_weakening=req.confirm_weakening,
                                           symbol_scope=True)
        except RuleValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        update_data["rule_overrides"] = {**(sym.get("rule_overrides") or {}), **clean}
    updated = db.upsert_symbol(update_data)
    db.log_event("INFO", "RULE", sym["symbol"], f"Updated symbol settings/overrides for {sym['symbol']}.")
    await engine.broadcast()
    return {"ok": True, "symbol": updated}


@app.delete("/api/symbols/{symbol}")
async def delete_symbol(symbol: str) -> Dict[str, Any]:
    sym = validate_symbol(symbol)
    if not db.delete_symbol(sym):
        raise HTTPException(status_code=404, detail="Symbol not found")
    db.log_event("INFO", "WATCHLIST", sym, f"Removed {sym} from tracking.")
    await engine.broadcast()
    return {"ok": True}


@app.post("/api/symbols/{symbol}/sell")
async def manual_sell(symbol: str) -> Dict[str, Any]:
    ok, msg = await asyncio.to_thread(engine.trigger_manual_sell, validate_symbol(symbol))
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await engine.broadcast()
    return {"ok": True, "message": msg}


@app.post("/api/symbols/{symbol}/rearm")
async def rearm_symbol(symbol: str) -> Dict[str, Any]:
    ok, msg = engine.rearm_symbol(validate_symbol(symbol))
    if not ok:
        raise HTTPException(status_code=404, detail=msg)
    await engine.broadcast()
    return {"ok": True, "message": msg}


@app.post("/api/scanner/refresh")
async def refresh_scanner() -> Dict[str, Any]:
    picks = await asyncio.to_thread(engine.refresh_scanner)
    await engine.broadcast()
    return {"ok": True, "picks": picks}


@app.post("/api/simulator/scenario")
async def run_scenario(req: ScenarioReq) -> Dict[str, Any]:
    from datetime import timedelta
    from backend.config import now_ist
    if db.get_setting("mode", "PAPER") != "PAPER":
        raise HTTPException(status_code=400, detail="Simulator is PAPER-only.")
    sym = db.get_symbol(validate_symbol(req.symbol))
    if not sym:
        raise HTTPException(status_code=404, detail="Symbol not found")
    if sym.get("source") not in DEMO_SOURCES:
        raise HTTPException(status_code=400,
                            detail="Simulator scenarios only run on DEMO symbols (enable BOT_DEMO_SEED).")
    today_str = now_ist().strftime("%Y-%m-%d")
    week_ago_str = (now_ist() - timedelta(days=7)).strftime("%Y-%m-%d")
    if req.scenario in ("dip_entry", "dip_rebound_buy"):
        sym = db.upsert_symbol({"symbol": sym["symbol"], "state": "IDLE_CASH", "quantity": 0,
                                "avg_entry_price": None, "anchor_buy_price": float(sym["prev_close"]),
                                "anchor_date": today_str, "anchor_source": "MANUAL",
                                "peak_price": None, "arm_date": None, "trough_price": None,
                                "dip_trough_price": None, "dip_arm_date": None, "rebuy_mode": None,
                                "dip_buy_done": False, "dip_buy_done_date": None,
                                "morning_open_date": today_str, "ltp": sym["prev_close"]})
        anchor = float(sym["prev_close"])
    elif req.scenario == "morning_open_selloff":
        base_open = float(sym["ltp"])
        sym = db.upsert_symbol({"symbol": sym["symbol"], "state": "HOLDING",
                                "quantity": max(int(sym["quantity"]), 20),
                                "initial_cycle_qty": max(int(sym["quantity"]), 20),
                                "avg_entry_price": base_open, "cost_basis_price": base_open,
                                "last_buy_price": base_open, "morning_open": base_open,
                                "morning_open_date": today_str, "bought_date": today_str,
                                "peak_price": None, "trough_price": None, "dip_trough_price": None,
                                "rebuy_mode": None, "dip_buy_done": False})
        anchor = base_open
    elif req.scenario == "multiday_blocked":
        base_entry = float(sym["avg_entry_price"] or sym["ltp"])
        sym = db.upsert_symbol({"symbol": sym["symbol"], "state": "HOLDING",
                                "quantity": max(int(sym["quantity"]), 20),
                                "avg_entry_price": base_entry, "cost_basis_price": base_entry,
                                "last_buy_price": base_entry, "bought_date": week_ago_str,
                                "morning_open_date": today_str,
                                "peak_price": None, "trough_price": None, "dip_buy_done": False})
        anchor = base_entry
    else:
        base_entry = float(sym["avg_entry_price"] or sym["ltp"])
        sym = db.upsert_symbol({"symbol": sym["symbol"], "state": "HOLDING",
                                "quantity": max(int(sym["quantity"]), 20),
                                "initial_cycle_qty": max(int(sym["quantity"]), 20),
                                "avg_entry_price": base_entry, "cost_basis_price": base_entry,
                                "last_buy_price": base_entry, "bought_date": today_str,
                                "morning_open_date": today_str,
                                "peak_price": None, "arm_date": None, "trough_price": None,
                                "dip_buy_done": False})
        anchor = base_entry
    label = engine.paper.queue_scenario(sym["symbol"], req.scenario, float(sym["ltp"]), anchor)
    db.log_event("INFO", "SIMULATOR", sym["symbol"], f"Scenario queued: {label}")
    await engine.broadcast()
    return {"ok": True, "label": label}


@app.post("/api/simulator/step")
async def manual_step() -> Dict[str, Any]:
    return await engine.step_all_symbols()


@app.post("/api/control")
async def update_control(req: ControlReq, request: Request) -> Dict[str, Any]:
    if req.mode is not None:
        m = req.mode.upper()
        if m == "LIVE" and not BOT_API_TOKEN:
            raise HTTPException(status_code=400,
                                detail="LIVE requires BOT_API_TOKEN to be set (auth) first.")
        if m == "LIVE":
            ok_conn, msg_conn = await asyncio.to_thread(engine.groww.connect)
            if not ok_conn:
                raise HTTPException(status_code=400, detail=msg_conn)
        ok, msg = await asyncio.to_thread(engine.set_mode, m, req.confirm_live)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
    if req.paused is not None:
        db.set_setting("paused", req.paused)
        db.log_event("INFO", "CONTROL", None,
                     "Trading engine paused." if req.paused else "Trading engine resumed.")
    if req.kill_switch is not None:
        db.set_setting("kill_switch", req.kill_switch)
        if req.kill_switch:
            db.set_setting("paused", True)
            db.cancel_pending_approvals()
            db.log_event("WARN", "RISK", None, "EMERGENCY KILL SWITCH ACTIVATED — all orders blocked.")
        else:
            db.log_event("INFO", "RISK", None, "Emergency kill switch cleared.")
    if req.auto_tick is not None:
        engine.auto_tick = req.auto_tick
    if req.tick_interval_sec is not None:
        engine.tick_interval_sec = float(req.tick_interval_sec)
    if req.bypass_morning_window_in_paper is not None:
        engine.bypass_morning_window_in_paper = req.bypass_morning_window_in_paper
    if req.reset_paper_cash is not None:
        if db.get_setting("mode", "PAPER") != "PAPER":
            raise HTTPException(status_code=400, detail="Paper cash reset is PAPER-only.")
        db.set_setting("paper_cash", float(req.reset_paper_cash))
        db.set_setting("starting_cash", float(req.reset_paper_cash))
        db.log_event("INFO", "CONTROL", None, f"Paper cash reset to Rs {req.reset_paper_cash:,.2f}")
    snap = engine.build_snapshot()
    await engine.broadcast(snap)
    return snap


@app.post("/api/backtest")
async def run_bt(req: BacktestReq) -> Dict[str, Any]:
    validate_symbol(req.symbol)
    try:
        clean, _ = validate_rule_patch(req.rule_overrides, db.get_rules(),
                                       confirm_weakening=True) if req.rule_overrides else ({}, [])
    except RuleValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    rules = {**db.get_rules(), **clean}
    candles = None
    if req.data_source.lower() == "groww":
        candles, err = await asyncio.to_thread(engine.groww.get_historical_candles,
                                               req.symbol, "NSE", req.interval_minutes, req.days)
        if err:
            raise HTTPException(status_code=400, detail=redact_error(err))
    return await asyncio.to_thread(
        run_backtest, symbol=req.symbol, rules=rules, initial_capital=req.initial_capital,
        start_price=req.start_price, steps=req.steps, seed=req.seed, regime=req.regime,
        start_invested=req.start_invested, candles=candles, data_source=req.data_source.lower())


@app.post("/api/groww/test-connection")
async def test_groww_connection() -> Dict[str, Any]:
    ok, msg = await asyncio.to_thread(engine.groww.connect)
    return {"ok": ok, "message": redact_error(msg), "status": engine.groww.status()}


@app.post("/api/groww/sync-holdings")
async def sync_groww_holdings(req: SyncReq) -> Dict[str, Any]:
    ok, msg, count, diff = await asyncio.to_thread(engine.sync_groww_holdings, req.confirm)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    await engine.broadcast()
    return {"ok": True, "message": msg, "synced_count": count, "diff": diff,
            "preview": not req.confirm}


@app.post("/api/groww/feed/start")
async def start_groww_feed() -> Dict[str, Any]:
    syms = [s["symbol"] for s in db.list_symbols()]
    ok, msg = await asyncio.to_thread(engine.groww.start_live_feed, syms)
    if not ok:
        raise HTTPException(status_code=400, detail=redact_error(msg))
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
        raise HTTPException(status_code=400, detail=redact_error(msg))
    return {"ok": True, "message": msg, "status": engine.telegram.status()}


@app.websocket("/ws/live")
async def ws_live(websocket: WebSocket) -> None:
    # Auth: Bearer/X-API-Token header, or Sec-WebSocket-Protocol token for browsers.
    proto = websocket.headers.get("sec-websocket-protocol", "")
    accepted_proto = None
    if BOT_API_TOKEN:
        header = websocket.headers.get("authorization", "")
        token = header[7:] if header.lower().startswith("bearer ") else \
            websocket.headers.get("x-api-token", "")
        if proto.startswith("token."):
            token = proto[len("token."):]
            accepted_proto = proto
        if not token or not secrets.compare_digest(token, BOT_API_TOKEN):
            await websocket.close(code=4401)
            return
    elif not _is_loopback(websocket.client.host if websocket.client else None):
        await websocket.close(code=4401)
        return
    await websocket.accept(subprotocol=accepted_proto)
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
