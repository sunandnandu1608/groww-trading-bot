# Fixes map — CODE_REVIEW.md findings

Status key: **Fixed** = implemented + tested where practical. **Partial** =
safer behaviour implemented but a piece needs Sunand's decision or real-SDK
verification. Nothing was pushed to GitHub; no live orders, no real credentials.

Design choices made (safer option, preserving Sunand's rules):
- Protection first: emergency SL > morning sell-off (Rule B) > peak-trail/+5%
  arm > dip-add. In 09:15–10:00 Rule B beats dip-add unless drop-from-open <2%.
- Approval expiry 5 min (env `APPROVAL_EXPIRY_MINUTES`, clamped 1–30), bound to
  mode, revalidated against fresh price vs approved limit at execution.
- Arm states expire EOD (dip/downrun/uprun); morning re-buy same-day only.
- Auth: `BOT_API_TOKEN` bearer if set (required for LIVE); otherwise loopback
  clients only. No CORS. Bind `127.0.0.1` by default.
- Kill switch blocks everything including manual sell (clear it first).
- Base ₹0 stays: fresh-capital buys blocked; proceeds re-buys capped ₹60k.
  LIVE fresh-capital buys blocked until a verified broker funds source exists.

## Critical
- **C1 Fixed** — `backend/main.py`: token/loopback auth on `/api/*` + WS
  (subprotocol token), CORS removed, CSP/security headers, docs off by
  default, rate limit + body cap. `config.py`: `BOT_HOST=127.0.0.1`.
  Frontend prompts for token, `sessionStorage` only. README updated.
- **C2 Fixed** — `backend/validation.py` typed/range schema + hard ceilings
  (base/max ≤₹60k, positions ≤8, orders ≤40, loss-kill ≤5%, conviction ≥35,
  limit buffer ≤1%); approval/charges cannot be disabled; per-symbol
  overrides allowlisted + tighten-only; weakening needs confirm (API + NL);
  NL negation ("do not auto execute" keeps approval; "auto execute" refused).
  Engine has no auto-execute path.
- **C3 Fixed** — approvals store mode/expiry/nonce/reservations; execution
  revalidates mode, expiry, pause/kill, session, fresh price vs approved
  limit, qty, caps, cash; kill switch checked in `_execute_order` choke point.
- **C4 Partial** — `groww_adapter._normalize_order_response`: only explicit
  FILLED/COMPLETE is filled; OPEN/PARTIAL/REJECTED/CANCELLED/UNKNOWN handled;
  unknown/open mutates nothing and pauses for reconciliation; partial fills
  apply filled qty only. *Remaining:* order-status polling only calls a status
  method if the SDK exposes one (`hasattr`-guarded) — unverified against real
  `growwapi`; explicit FILLED with no qty field assumes full fill at limit
  (flagged in code). Sunand must verify SDK response shapes before LIVE.
- **C5 Partial** — atomic approval claim (`UPDATE ... WHERE status='PENDING'`),
  order intent + UUID client_order_id persisted before broker call, ambiguous
  outcome pauses with no blind retry, startup reconciliation pauses on
  ambiguous orders. *Remaining:* client_order_id is internal only (no verified
  SDK parameter to send it), so broker-side dedupe is not guaranteed.
- **C6 Fixed** — demo seed opt-in (`BOT_DEMO_SEED`, paper, source DEMO,
  cash adjusted); scanner needs timestamped quotes, paper-sim labelled
  DEMO_SCANNER, disabled in LIVE; simulator PAPER + DEMO symbols only;
  LIVE blocked while demo symbols present; demo cannot trade LIVE.
- **C7 Fixed** — LIVE needs fresh broker LTP (age-checked cache, exchange
  checked); no simulated/stale fallback; LIVE indicators from real candles
  only, insufficient data blocks buys; indices always labelled SIM.
- **C8 Fixed** — missing/invalid/future `bought_date` (or mixed tranches)
  fails closed for +5%/−4%; SL/morning protection still act; add/sync no
  longer default bought_date to today.

## High
- **H1 Fixed** — SL first in HOLDING and UPRUN_TRAILING (gap-through tested).
- **H2 Fixed** — stored rules sanitized; legacy rules_version resets
  safety-critical values (base ₹0, approval, caps); startup forces PAPER;
  effective rules in snapshot.
- **H3 Fixed** — engine sync lock around mutations + atomic DB claim +
  guarded resolve; tick runs in threadpool under lock.
- **H4 Fixed** — approvals expire (5 min) + sweep each tick; SL supersedes
  lower-priority pendings; rejection cooldown persisted 15 min.
- **H5 Partial** — holdings sync is diff-preview then confirm; error ≠ empty;
  missing holdings cleared only on confirm; qty changes clear peak/trough/
  proceeds; new holdings bought_date/morning-open unknown. *Remaining:*
  exchange/sellable-qty mapped only if present in response (unverified);
  unknown-exchange holdings skipped until confirmed.
- **H6 Fixed** — daily rollover (prev close dated, morning open invalidated,
  arm states expired, dip-buy-done reset, approvals cancelled) + strategy-side
  expiry + dated references.
- **H7 Fixed** — pending approvals reserve cash/slots; caps rechecked at
  execution incl. rebuys (₹60k, max-8, proceeds, cash); order cap blocks buys,
  sells allowed; loss kill blocks buys.
- **H8 Fixed** — priority SL > Rule B > arm > dip-add (see design choices).
- **H9 Fixed** — session 09:15–15:30 trading days (`BOT_HOLIDAYS`), morning
  windows intersect session, end 10:00:00 inclusive, arm expiry EOD.
- **H10 Fixed** — price ceilings (dip < reference, dip-add < entry, rebuy <
  sold), upward-crossing requirement, trough reset when blocked.
- **H11 Fixed** — base ₹0 semantics documented; tests use explicit capital
  override + base-0 no-buy/rebuy tests.
- **H12 Fixed** — min conviction 35 for every buy; insufficient indicator
  data blocks buys; score/multiplier clamped.
- **H13 Fixed** — invalid LTP/fields/unknown state → HOLD, quantity preserved.
- **H14 Fixed** — post-trade state/cash/PnL/proceeds recomputed from confirmed
  fills; dip-add tranches + separate cost basis, original bought_date kept;
  manual sell not labelled SL, no orphan rebuy cycle.
- **H15 Fixed** — Telegram errors redacted (token/URLs stripped), private
  chat + `TELEGRAM_USER_ID` callback check, nonce + expiry in buttons,
  mode/expiry in message, plain text, persisted update offset.
- **H16 Partial** — LIVE requires `GROWW_EXPECTED_STATIC_IP` and matching
  egress IP (checked in `place_order`, cached 5 min, failure blocks LIVE),
  connected client, confirmed holdings sync, no demo/ambiguous orders.
  *Remaining:* egress check uses an external IP-echo service (api.ipify.org);
  Sunand must set the expected IP once the server exists.
- **H17 Fixed** — symbol/exchange/source validation server-side; frontend
  escapes remaining interpolations (exchange, side, labels, level cells,
  backtest); CSP added.
- **H18 Fixed** — strict side/exchange/symbol/qty/price/buffer validation
  (typo never becomes SELL/BSE); tick-aligned limits (BUY up/SELL down,
  `TICK_SIZE` default 0.05); approved limit = sent limit.
- **H19 Fixed** — daily order count derived from orders by IST date;
  rollover does not wipe executed orders.
- **H20 Fixed** — per-symbol try/except in tick, loop supervisor with
  heartbeat in snapshot, redacted logging, Telegram task error callback.

## Medium
- **M1 Fixed** — charge-safe discount computed from qty + actual round-trip
  charges (floor max(₹5, 0.4%) widened when charges require; e.g. ₹1250×20
  → ₹6.11). Charges always estimated even if legacy flag off.
- **M2 Fixed** — unrounded thresholds, gates on rounded exec price, discount
  ceil-to-paise; odd-price tests.
- **M3 Fixed** — dated anchor source/expiry, no fallback chain, SL clears
  anchor, re-arm sets fresh anchor + clears sold/proceeds/trough/dip state.
- **M4 Fixed** — real Supertrend (Wilder ATR + band ratchet), session-anchored
  VWAP/opening range, ≥50 bars else insufficient, malformed candles filtered,
  symmetric scoring.
- **M5 Fixed** — backtester: next-bar fills + slippage, production rules/caps,
  per-day rollover, ₹60k-capped start_invested, benchmark same allocation +
  charges, win rate net of charges, liquidated equity, synthetic labelled
  sanity-check only.
- **M6 Fixed** — delete cancels approvals + closes cycles; scanner refresh
  only removes idle scanner rows, never overwrites holdings.
- **M7 Partial** — WAL + busy_timeout + FK pragma, migrations for all new
  columns, indexes, event retention pruning, validation in code.
  *Remaining:* no CHECK constraints/triggers or formal schema-version table
  on pre-existing DBs (rules_version setting covers rule migration).
- **M8 Fixed** — dip/morning keys unified everywhere (parser, validation,
  strategy); invalid windows fail closed; env parsing fail-safe/clamped.
- **M9 Partial** — static-token failure falls back to TOTP/secret; errors
  redacted; requirements split (prod/dev/live, pyotp in live); `.gitignore`
  broadened. *Remaining:* `growwapi` unpinned (verify version on server),
  no hash-locked requirements; TOTP secret on server remains a trade-off.
- **M10 Partial** — env clamps (orders/sec ≤8), API rate limit + body cap,
  pydantic input caps, threadpool for sync work. *Remaining:* rate limit is
  simple per-IP fixed window, not per-endpoint buckets.
- **M11 Partial** — holdings error ≠ empty, feed staleness watchdog, redacted
  errors in snapshot/events. *Remaining:* snapshot still dashboard-complete
  (now behind auth); feed tick errors still skipped per-symbol.
- **M12 Fixed** — confirm dialogs for approve/sell/LIVE/delete/sync with
  mode/qty/limit; approval card shows mode + expiry; pendings expire on
  mode switch.
- **M13 Fixed** — startup: PAPER forced, pendings expired, ambiguous orders
  pause + reconcile message, cooldowns/Telegram offset persisted, re-arm
  clears stale state.

## Low
- **Fixed** — stale −5% text → −4% (config/parser/adapter/test name), exact
  rebuy-qty assertions, Telegram mode/expiry, UUID paper order ids, NL/symbol
  length limits, snapshot N+1 pending check removed, no write-on-read.
- **Partial** — credential-presence flags still in status (now behind auth).

## Deferred / Sunand must decide
1. Verify real `growwapi` order-status/fill/funds/holdings fields on the
   static-IP server before LIVE (C4/C5/H5). Until then LIVE buys with fresh
   capital are blocked and ambiguous orders pause for manual reconciliation.
2. Set `BOT_API_TOKEN`, `GROWW_EXPECTED_STATIC_IP`, `TELEGRAM_USER_ID`,
   `BOT_HOLIDAYS` in `.env` (chmod 600) on the server.
3. Confirm Rule B beating dip-add in the morning window (H8) is intended.
4. Pin `growwapi` version + hash-lock requirements once installed (M9).

## Rules update 2026-12-30 (Sunand's clarified rules)
- Trading rules apply ONLY to owned stocks; watchlist/scanner/unowned are
  updates/alerts only and never create orders/approvals.
- -4% dip-buy rule removed completely (config, validation, parser,
  backtester, frontend); legacy DIP_TRAILING records convert to watchlist.
- Fall sell-buyback: sell 100% at <=-2% vs today's open all session;
  09:15-10:00 IST auto-executes with no approval (hardcoded window, engine
  re-verifies), after 10:00 approval required. Buy back from proceeds at
  min(sold price, trough x 1.01); carries across days; old charge-safe
  discount-floor immediate rebuy removed.
- +5% peak-trail arms on day change vs previous close OR today's open
  (either reference, dated data only, fail closed), any bought date;
  arming reference/floor stored. Sell/re-buy still approval-required.
- -10% emergency SL vs avg entry, approval required.
- Max-8-positions cap never blocks sells/buy-backs of existing holdings.
- Per-symbol pause (enabled=false) freezes the symbol: no tick/signal/alert.
- Rules version bumped to 3; stored legacy dip keys are dropped on load.
