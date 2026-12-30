# GrowwPulse — Custom Groww CNC Trading Bot & Dashboard

A full-stack NSE/BSE Equity Delivery (`CNC`) trading bot built around Sunand's rules
(confirmed 2026-12-30): **owned stocks only, +5% day-change peak-trail, fall
sell-buyback, -10% emergency stop-loss, and manual approval** (one narrow
auto-execution exception below). Watchlist/scanner stocks are **updates only**.
There is **no dip-buy rule**.

## Complete Rule Set

0. **Scope:** trading rules apply **only to stocks Sunand owns** (holdings, including
   buy-back state after a rule sale). Watchlist/scanner/unowned symbols surface
   price/rule alerts in the snapshot (`watchlist_alert`) and **never** create
   orders or approval requests.
1. **Fall sell-buyback (owned):**
   - Sell **100%** when price is **≤ -2% vs today's opening price**, any time in session.
   - **09:15–10:00 IST: executes automatically, no approval.** After 10:00 the
     same sell needs Sunand's manual approval. The auto window is hardcoded —
     no rule update or natural-language command can widen it.
   - Then track the trough (lowest price since sale, **carrying across days**).
     Buy back with net sale proceeds (max whole shares, ₹60,000/stock cap) when
     price rises **≥ +1% from the trough OR recovers to the sold price**,
     whichever first (a gap above the sold price also triggers). Buy-back
     approval timing matches the sell: auto 09:15–10:00, approval after.
     An unfilled buy-back **carries to the next day(s)**; trough/proceeds persist.
2. **`+5%` peak-trail (owned, bought any day — bought date never gates):**
   - Arm when the **day change is ≥ +5% vs previous close OR ≥ +5% vs today's
     open** (either reference; the arming reference/floor `reference × 1.05`
     is stored). Missing/stale reference data fails closed (no arm).
   - Sell **100% with manual approval** (even in the morning) if price falls
     **> 2% from peak** or below the arming floor.
   - Re-buy from proceeds after **≥ +1.5% rebound from trough while below the
     sold price**, with approval.
3. **Hard emergency stop-loss (`-10%` vs average entry price)** — sell 100%
   **with manual approval**, exits to `STOPPED_COOLDOWN`.
4. **Approval:** manual approval is the default hard invariant for every
   buy/sell **except** the fall sell-buyback inside 09:15–10:00 IST. The auto
   path still respects PAPER/LIVE mode gates, kill switch, paused state
   (global and per-symbol), 40 orders/day cap, ₹60,000/stock cap, CNC only,
   base capital ₹0 (no fresh-capital buys), and idempotency/reconciliation
   safety. The max-8-positions cap never blocks sells or buy-backs of
   existing holdings.
5. **Per-symbol pause:** a symbol with `enabled=false` is frozen —
   no price tick, signal, approval, order, or alert — until re-enabled.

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
  natural-language rules, or stored DB rules. The single exception is the
  fall sell-buyback rule inside the hardcoded 09:15–10:00 IST window; the
  engine re-verifies rule + window before auto-executing. Approvals expire after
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
- The fall auto-execution window is fixed at 09:15–10:00 IST on trading
  days; set `BOT_HOLIDAYS` for exchange holidays.
- Paper P&L is indicative (simulated fills at signal price).
