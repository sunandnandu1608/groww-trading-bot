# GrowwPulse — Custom Groww CNC Trading Bot & Dashboard

A full-stack NSE/BSE Equity Delivery (`CNC`) trading bot built around your custom **Peak-Trail, Dip-Rebound, Morning Open Sell-Off, Same-Day Move, and Manual Approval** strategy.

## Complete Rule Set

1. **`+5%` / `-4%` Measured Strictly From Bought Price (`avg_entry_price`)** — not daily % change. Unowned Watchlist/Scanner stocks measure against your target `anchor_buy_price`.
2. **Single-Day Move Guard (`require_same_day_move = True`)** — `+5%` / `-4%` triggers act only when `bought_date == today` (multi-day/1-week moves are blocked).
3. **`UPRUN_TRAILING` (Rules 1 & 2 + Hard `+5%` Floor):**
   - Crosses `+5%` above bought price → **do not sell immediately**, track `peak_price`.
   - Hold while hovering in upper range.
   - Trigger **SELL 100%** as soon as **either** happens:
     - Drop from peak is strictly **`> 2.0%`**, **OR**
     - Price falls strictly **below `+5%`** above your bought price (`sell_if_below_profit_arm = True`).
4. **Rule 3 — Peak-Trail Re-buy (`DOWNRUN_WAITING`, `rebuy_mode="PEAK_TRAIL"`):**
   - Wait for negative rally to finish (`trough_price`), then re-buy **max whole shares** with exact net `proceeds_capital` when rebound `≥ +1.5%` **AND** `ltp < sold_price`.
5. **Rule A — Two-Step Dip Buying (`09:00–10:00 AM IST`):**
   - Dip crosses **`-4.0%`** → arms `DIP_TRAILING` (does **not** buy yet).
   - Tracks `dip_trough_price`; triggers **BUY** only after uprally is strictly **`> +2.0%`** from trough between **`09:00` and `10:00` AM IST**.
6. **Rule B — Morning Open Sell-Off & Dual-OR Max-Share Re-buy (Owned Stocks Before `10:00 AM IST`):**
   - If an owned stock dips **`≥ 2.0%`** from today's `morning_open` between `09:00–10:00 AM IST`, trigger **SELL 100%** and enter `DOWNRUN_WAITING` (`rebuy_mode="MORNING_SELLOFF"`).
   - Re-buy **maximum whole shares** affordable with previous sell proceeds when **either** triggers:
     - Resurgence strictly **`> +2.0%`** from trough **AND** `ltp < sold_price`, **OR**
     - Price **`≤ sold_price − max(₹5.00, 0.4% of sold_price)`** (charge-safe floor so high-priced stocks clear Groww CNC round-trip + DP fees).
7. **Hard Emergency Stop-Loss (`-10%` below bought price)** — exits to `STOPPED_COOLDOWN`.
8. **Mandatory Manual Approval Gate (`require_manual_approval = True`)** — **no** buy or sell ever executes automatically; approve/reject from the web dashboard **or** your phone via Telegram inline buttons.

## Integrations & Features

- **Natural-Language Rule Bar ("Tell Bot a Rule")** with preview diff & history.
- **3 Stock Sources:** Portfolio / Holdings (with one-click **↻ Sync Groww Holdings**), Watchlist, and Dynamic NSE Scanner.
- **Combined Signal Alignment (Conviction Sizing):** EMA 9/21/50, Supertrend, MACD, RSI-14, Bollinger Bands, Opening Range/20-bar Breakout, VWAP, and Volume Spike (`0.5×–1.5×` CNC cash).
- **Live Groww WebSocket Feed (`GrowwFeed`)** with rate-limited REST fallback (`8 orders/sec`, `250/min`).
- **Dual-Mode Backtester:** Synthetic multi-regime simulator **or** real Groww historical candles (`1m–60m`).
- **Telegram Mobile Approval Alerts:** Inline `Approve & Execute` / `Reject` buttons locked strictly to your `TELEGRAM_CHAT_ID`.
- **SEBI April 2026 Ready:** `.env`-only secrets, Static IP readiness check, `LIMIT` price protection buffer, and daily token refresh notice (06:00 AM IST).

## Quick Start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
pytest -q
uvicorn backend.main:app --host 127.0.0.1 --port 8000  # loopback by default; see Security
```

Open `http://localhost:8000` in your browser.

### Optional Live Groww & Telegram Setup (inside `.env` only)

1. Install live SDK: `pip install growwapi pyotp`
2. Whitelist your static public IP in the Groww API Keys dashboard (SEBI April 2026 requirement).
3. Fill `GROWW_API_ACCESS_TOKEN` (or `GROWW_API_KEY` + `GROWW_TOTP_SECRET`) and `GROWW_STATIC_IP_REGISTERED=true` in `.env`.
4. (Optional) Create a bot via `@BotFather`, add `TELEGRAM_BOT_TOKEN` and your numeric `TELEGRAM_CHAT_ID` to `.env`.
5. Use the **Groww API & SEBI Setup** tab to click **Test Connection**, **↻ Sync Holdings**, **Start GrowwFeed WS**, and **Test Telegram Alert**.

> **Disclaimer:** Automated trading carries financial risk and does not guarantee profits. Test thoroughly in Paper mode and Backtester before risking real capital.


## Security & safety notes (post-review fixes)

- **Bind loopback / VPN only.** Default `BOT_HOST=127.0.0.1`. If you expose the
  dashboard beyond loopback, set a strong `BOT_API_TOKEN` (required for LIVE);
  the frontend prompts for it and stores it in `sessionStorage` only. There is
  no CORS `*`; API docs are off unless `BOT_ENABLE_DOCS=true`.
- **Manual approval is a hard invariant** — it cannot be disabled via API,
  natural-language rules, or stored DB rules. Approvals expire after
  `APPROVAL_EXPIRY_MINUTES` (default 5), are bound to PAPER/LIVE mode, and are
  revalidated (fresh price vs approved limit, caps, cash, quantity) at execution.
- **Base order capital is Rs 0** by default: no fresh-capital buys. Sells and
  proceeds-funded re-buys (capped at Rs 60,000/stock) remain possible. LIVE
  fresh-capital buys additionally need a verified broker funds source, which is
  not wired up — they are blocked rather than guessed.
- **Demo data is opt-in** (`BOT_DEMO_SEED=true`, paper only, source `DEMO`).
  Simulator/scanner data never drives LIVE orders; LIVE signals need a fresh
  broker price (`LIVE_PRICE_MAX_AGE_SEC`).
- **LIVE gating:** connected Groww client, holdings sync confirmed via diff
  preview, no demo symbols, no ambiguous orders, and egress IP matching
  `GROWW_EXPECTED_STATIC_IP` (checked via an external IP-echo service; failure
  blocks LIVE). Unknown/open broker order status pauses trading for manual
  reconciliation — the bot never blind-retries.
- Morning windows configured 09:00-10:00 IST take effect 09:15-10:00 (NSE open)
  on trading days; set `BOT_HOLIDAYS` for exchange holidays.
- Paper P&L is indicative (simulated fills at signal price).
