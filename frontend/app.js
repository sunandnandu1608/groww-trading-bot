(() => {
  const $ = (id) => document.getElementById(id);

  let snapshot = null;
  let selectedSymbol = null;
  let stateFilter = null;
  let searchQuery = "";
  let viewMode = "cards"; // 'cards' | 'table'
  let ws = null;
  let rulesFormDirty = false;
  let toastTimer = null;
  let hoverIdx = null;

  const prevStockPrices = new Map();
  const prevIndexPrices = new Map();

  const fmtINR = (v, dec = 2) => {
    const n = Number(v || 0);
    const abs = Math.abs(n).toLocaleString("en-IN", { minimumFractionDigits: dec, maximumFractionDigits: dec });
    return `${n < 0 ? "-" : ""}₹${abs}`;
  };

  const fmtSignedINR = (v, dec = 2) => {
    const n = Number(v || 0);
    const abs = Math.abs(n).toLocaleString("en-IN", { minimumFractionDigits: dec, maximumFractionDigits: dec });
    return `${n >= 0 ? "+" : "-"}₹${abs}`;
  };

  const fmtNum = (v, dec = 2) => Number(v || 0).toLocaleString("en-IN", { minimumFractionDigits: dec, maximumFractionDigits: dec });

  const fmtPct = (v) => {
    const n = Number(v || 0);
    return `${n >= 0 ? "+" : ""}${n.toFixed(2)}%`;
  };

  const escapeHtml = (str) => String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

  const toast = (msg, isError = false) => {
    const el = $("toast");
    el.textContent = msg;
    el.style.borderColor = isError ? "rgba(239,83,80,0.55)" : "rgba(0,208,156,0.45)";
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 3200);
  };

  const apiToken = () => sessionStorage.getItem("botApiToken") || "";
  async function api(path, opts = {}) {
    const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
    if (apiToken()) headers.Authorization = `Bearer ${apiToken()}`;
    const res = await fetch(path, { ...opts, headers });
    if (res.status === 401) {
      const tok = window.prompt("API token required (BOT_API_TOKEN):");
      if (tok) { sessionStorage.setItem("botApiToken", tok); return api(path, opts); }
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
    return data;
  }

  // ── Friendly Plain-English Helpers ────────────────────────
  function friendlyState(state) {
    const map = {
      HOLDING: "Holding",
      UPRUN_TRAILING: "Trailing High (+5%)",
      DOWNRUN_WAITING: "Waiting Re-buy",
      DIP_TRAILING: "Dip Armed (-4%)",
      IDLE_CASH: "Watching Dip",
      STOPPED_COOLDOWN: "SL Review",
    };
    return map[state] || state;
  }

  function nextActionText(s) {
    const cfg = s.effective_rules || {};
    const lv = s.levels || {};
    const armPct = cfg.profit_arm_pct ?? 5;
    const dropPct = cfg.trail_exit_drop_pct ?? 2;
    const dipArmPct = cfg.dip_arm_pct ?? 4;
    const dipRebPct = cfg.dip_rebound_buy_pct ?? 2;
    const openDipPct = cfg.morning_open_dip_sell_pct ?? 2;
    const winA = `${cfg.dip_window_start || "09:00"}–${cfg.dip_window_end || "10:00"}`;

    if (s.has_pending_approval) {
      return `<strong>Action Waiting For You:</strong> Review the amber approval banner above to Approve or Reject this order.`;
    }
    if (s.state === "STOPPED_COOLDOWN") {
      return `<strong>SL Triggered:</strong> Paused for safety after hitting emergency stop-loss. Click <em>Re-arm</em> when ready.`;
    }
    if (s.state === "UPRUN_TRAILING") {
      const eff = lv.effective_trail_exit_price ?? lv.trail_exit_price;
      const floorText = cfg.sell_if_below_profit_arm && lv.arm_price && eff === lv.arm_price
        ? ` (+${armPct}% hard floor)`
        : ` (>${dropPct}% below peak)`;
      return `<strong>Trailing Peak ${fmtINR(s.peak_price)}:</strong> Holding while strong. Will ask to <strong>SELL 100%</strong> if price drops below <strong>${fmtINR(eff)}</strong>${floorText}.`;
    }
    if (s.state === "DOWNRUN_WAITING") {
      const isSelloff = s.rebuy_mode === "MORNING_SELLOFF";
      const pool = fmtINR(s.proceeds_capital || 0, 0);
      if (isSelloff && lv.morning_rebuy_inr_price) {
        return `<strong>Sold @ ${fmtINR(s.sold_price)}:</strong> Holding <strong>${pool}</strong> cash. Will ask to re-buy max shares at <strong>${fmtINR(lv.rebuy_trigger_price)}</strong> (&gt;+${cfg.morning_rebuy_rebound_pct ?? 2}% bounce) <strong>OR</strong> ≤ <strong>${fmtINR(lv.morning_rebuy_inr_price)}</strong>.`;
      }
      return `<strong>Sold @ ${fmtINR(s.sold_price)}:</strong> Holding <strong>${pool}</strong> cash. Will ask to re-buy max shares after bounce to <strong>${fmtINR(lv.rebuy_trigger_price)}</strong> (strictly below ${fmtINR(s.sold_price)}).`;
    }
    if (s.state === "DIP_TRAILING") {
      return `<strong>Dip Armed!</strong> Trough ${fmtINR(s.dip_trough_price ?? s.ltp)}. Waiting for uprally above <strong>${fmtINR(lv.dip_rebound_trigger_price)}</strong> (&gt;+${dipRebPct}%) between <strong>${winA} IST</strong> to ask to BUY.`;
    }
    if (s.state === "HOLDING" && s.quantity > 0) {
      if (cfg.require_same_day_move && !s.is_same_day) {
        const extra = cfg.enable_morning_open_dip_sell && lv.open_dip_sell_price
          ? ` Morning open -${openDipPct}% sell (${fmtINR(lv.open_dip_sell_price)}) still active before 10 AM.`
          : "";
        return `<strong>Multi-Day Hold (${s.days_since_buy}d old):</strong> +${armPct}% / -${dipArmPct}% bought-price rules are blocked (same-day only).${extra}`;
      }
      const openInfo = cfg.enable_morning_open_dip_sell && lv.open_dip_sell_price
        ? ` | Open -${openDipPct}% sell: <strong>${fmtINR(lv.open_dip_sell_price)}</strong> (09–10 AM)`
        : "";
      return `<strong>Watching Today's Move:</strong> Arms Peak-Trail at <strong>${fmtINR(lv.arm_price)}</strong> (+${armPct}% vs buy)${openInfo}.`;
    }
    // IDLE_CASH (Watchlist / Scanner)
    const dist = lv.dip_buy_price ? s.ltp - lv.dip_buy_price : 0;
    const distTxt = dist > 0 ? `${fmtINR(dist)} away` : "dip level reached!";
    return `<strong>Watching for Dip:</strong> Arms when price drops to <strong>${fmtINR(lv.dip_buy_price)}</strong> (-${dipArmPct}% vs ${s.dip_ref_label || "anchor"}, ${distTxt}), then waits for &gt;+${dipRebPct}% bounce in <strong>${winA} IST</strong>.`;
  }

  function makeSparkSVG(points, isUp, w = 84, h = 28) {
    if (!points || points.length < 2) return "";
    const min = Math.min(...points);
    const max = Math.max(...points);
    const span = Math.max(max - min, 0.0001);
    const coords = points.map((p, i) => {
      const x = (i / (points.length - 1)) * w;
      const y = h - 3 - ((p - min) / span) * (h - 6);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    }).join(" ");
    const color = isUp ? "var(--emerald)" : "var(--crimson)";
    const fill = isUp ? "rgba(0,208,156,0.14)" : "rgba(239,83,80,0.14)";
    const area = `0,${h} ${coords} ${w},${h}`;
    return `<svg viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" preserveAspectRatio="none" aria-hidden="true">
      <polygon points="${area}" fill="${fill}"></polygon>
      <polyline points="${coords}" fill="none" stroke="${color}" stroke-width="1.75" stroke-linejoin="round" stroke-linecap="round"></polyline>
    </svg>`;
  }

  // Price Ladder Meter for Owned Stocks (shows where LTP sits vs key rule thresholds)
  function buildOwnedMeter(s) {
    const lv = s.levels || {};
    const ltp = Number(s.ltp);

    if (s.state === "UPRUN_TRAILING" && lv.arm_price && s.peak_price) {
      const exitP = lv.effective_trail_exit_price ?? lv.trail_exit_price ?? lv.arm_price;
      const lo = Math.min(exitP, lv.arm_price, ltp) * 0.995;
      const hi = Math.max(s.peak_price, ltp) * 1.005;
      const pct = (p) => Math.max(2, Math.min(98, ((p - lo) / Math.max(hi - lo, 0.01)) * 100));
      return `<div class="price-meter">
        <div class="pm-labels">
          <span class="neg">Exit ${fmtINR(exitP, 0)}</span>
          <span class="pos">Peak ${fmtINR(s.peak_price, 0)}</span>
        </div>
        <div class="pm-track">
          <div class="pm-fill" style="left:${pct(exitP)}%;width:${Math.max(2, pct(s.peak_price) - pct(exitP))}%;background:var(--amber);"></div>
          <div class="pm-marker" style="left:${pct(exitP)}%;background:var(--crimson);"></div>
          <div class="pm-dot" style="left:${pct(ltp)}%;background:var(--emerald);"></div>
        </div>
      </div>`;
    }

    if (s.state === "DOWNRUN_WAITING" && s.trough_price && s.sold_price) {
      const rebP = lv.rebuy_trigger_price || s.trough_price;
      const lo = Math.min(s.trough_price, ltp) * 0.995;
      const hi = Math.max(s.sold_price, ltp, rebP) * 1.005;
      const pct = (p) => Math.max(2, Math.min(98, ((p - lo) / Math.max(hi - lo, 0.01)) * 100));
      return `<div class="price-meter">
        <div class="pm-labels">
          <span class="info">Trough ${fmtINR(s.trough_price, 0)}</span>
          <span class="info">Buy ${fmtINR(rebP, 0)}</span>
          <span class="neg">Sold ${fmtINR(s.sold_price, 0)}</span>
        </div>
        <div class="pm-track">
          <div class="pm-fill" style="left:${pct(s.trough_price)}%;width:${Math.max(2, pct(rebP) - pct(s.trough_price))}%;background:var(--sky);"></div>
          <div class="pm-marker" style="left:${pct(rebP)}%;background:var(--sky);"></div>
          <div class="pm-dot" style="left:${pct(ltp)}%;background:var(--sky);"></div>
        </div>
      </div>`;
    }

    if (s.avg_entry_price && lv.emergency_sl_price && lv.arm_price) {
      const lo = lv.emergency_sl_price;
      const hi = lv.arm_price;
      const pct = (p) => Math.max(2, Math.min(98, ((p - lo) / Math.max(hi - lo, 0.01)) * 100));
      const dotColor = ltp >= s.avg_entry_price ? "var(--emerald)" : "var(--crimson)";
      return `<div class="price-meter">
        <div class="pm-labels">
          <span class="neg">SL ${fmtINR(lo, 0)}</span>
          <span>Buy ${fmtINR(s.avg_entry_price, 0)}</span>
          <span class="pos">+${s.effective_rules.profit_arm_pct}% ${fmtINR(hi, 0)}</span>
        </div>
        <div class="pm-track">
          <div class="pm-fill" style="left:${Math.min(pct(s.avg_entry_price), pct(ltp))}%;width:${Math.abs(pct(ltp) - pct(s.avg_entry_price))}%;background:${dotColor};"></div>
          <div class="pm-marker" style="left:${pct(s.avg_entry_price)}%;"></div>
          ${lv.open_dip_sell_price ? `<div class="pm-marker" style="left:${pct(lv.open_dip_sell_price)}%;background:var(--crimson);" title="Morning Open -2% Sell"></div>` : ""}
          <div class="pm-dot" style="left:${pct(ltp)}%;background:${dotColor};"></div>
        </div>
      </div>`;
    }
    return "";
  }

  function buildWatchMeter(s) {
    const lv = s.levels || {};
    const ref = Number(s.reference_price || s.prev_close || s.ltp);
    const arm = Number(lv.dip_buy_price || ref * 0.96);
    const ltp = Number(s.ltp);
    const lo = Math.min(arm, ltp, Number(s.dip_trough_price || arm)) * 0.992;
    const hi = Math.max(ref, ltp) * 1.006;
    const pct = (p) => Math.max(2, Math.min(98, ((p - lo) / Math.max(hi - lo, 0.01)) * 100));
    const isArmed = s.state === "DIP_TRAILING";
    return `<div class="price-meter">
      <div class="pm-labels">
        <span class="info">${isArmed ? `Trough ${fmtINR(s.dip_trough_price, 0)}` : `-${s.effective_rules.dip_arm_pct ?? 4}% Arm ${fmtINR(arm, 0)}`}</span>
        <span>${isArmed ? `Buy > ${fmtINR(lv.dip_rebound_trigger_price, 0)}` : `Anchor ${fmtINR(ref, 0)}`}</span>
      </div>
      <div class="pm-track">
        <div class="pm-marker" style="left:${pct(arm)}%;background:var(--sky);"></div>
        ${isArmed && lv.dip_rebound_trigger_price ? `<div class="pm-marker" style="left:${pct(lv.dip_rebound_trigger_price)}%;background:var(--emerald);"></div>` : ""}
        <div class="pm-dot" style="left:${pct(ltp)}%;background:${isArmed ? "var(--sky)" : "var(--amber)"};"></div>
      </div>
    </div>`;
  }

  function buildMiniIndicators(ind) {
    if (!ind) return "";
    const conv = ind.conviction_score ?? 50;
    const convCls = conv >= 65 ? "bull" : conv <= 38 ? "bear" : "";
    const stCls = ind.supertrend === "BULLISH" ? "bull" : "bear";
    const rsi = ind.rsi ?? 50;
    const rsiCls = rsi <= 35 ? "hot" : rsi >= 70 ? "bear" : rsi <= 44 ? "bull" : "";
    const macdH = ind.macd?.histogram ?? 0;
    const macdCls = macdH > 0 ? "bull" : "bear";
    const emaTrend = ind.ema9 > ind.ema21 ? "EMA↑" : "EMA↓";
    const emaCls = ind.ema9 > ind.ema21 ? "bull" : "bear";
    const volCls = (ind.volume_ratio ?? 1) >= 1.5 ? "warn" : "";
    return `
      <span class="ind-mini ${convCls}">Score ${conv}</span>
      <span class="ind-mini ${rsiCls}">RSI ${rsi.toFixed(0)}</span>
      <span class="ind-mini ${stCls}">ST ${ind.supertrend === "BULLISH" ? "Bull" : "Bear"}</span>
      <span class="ind-mini ${macdCls}">MACD ${macdH >= 0 ? "+" : ""}${macdH.toFixed(2)}</span>
      <span class="ind-mini ${emaCls}">${emaTrend}</span>
      <span class="ind-mini ${volCls}">Vol ${(ind.volume_ratio ?? 1).toFixed(1)}x</span>
    `;
  }

  // ── WebSocket Connection ──────────────────────────────────
  function connectWS() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws/live`, apiToken() ? [`token.${apiToken()}`] : undefined);
    ws.onopen = () => {
      $("wsText").textContent = "Live Feed";
      $("wsChip").classList.add("pill-emerald");
    };
    ws.onmessage = (evt) => {
      try {
        snapshot = JSON.parse(evt.data);
        renderAll();
      } catch (e) {
        console.error(e);
      }
    };
    ws.onclose = () => {
      $("wsText").textContent = "Reconnecting…";
      $("wsChip").classList.remove("pill-emerald");
      setTimeout(connectWS, 1500);
    };
  }

  function switchTab(tabName) {
    document.querySelectorAll(".nav-tab").forEach((t) => {
      const on = t.dataset.tab === tabName;
      t.classList.toggle("active", on);
      t.setAttribute("aria-selected", String(on));
    });
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
    if (tabName === "indicators") {
      setTimeout(drawSymbolChart, 30);
    }
  }

  function openSymbolInIndicators(symbol) {
    selectedSymbol = symbol;
    switchTab("indicators");
    renderIndicatorsTab();
    setTimeout(drawSymbolChart, 40);
  }

  // ── Main Render Orchestrator ──────────────────────────────
  function renderAll() {
    if (!snapshot) return;
    const r = snapshot.rules;

    // Header
    $("clockChip").textContent = snapshot.timestamp_ist;
    const winEl = $("windowChip");
    winEl.textContent = snapshot.in_morning_window
      ? `Morning Window OPEN (${r.dip_window_start || "09:00"}–${r.dip_window_end || "10:00"})`
      : `Window ${r.dip_window_start || "09:00"}–${r.dip_window_end || "10:00"} IST`;
    winEl.classList.toggle("pill-amber", !!snapshot.in_morning_window);

    const modeChip = $("modeChip");
    modeChip.className = "pill " + (snapshot.mode === "LIVE" ? "pill-red" : "pill-emerald");
    $("modeText").textContent = snapshot.mode === "LIVE" ? "LIVE GROWW" : "PAPER SIM";

    $("btnAutoTick").textContent = snapshot.auto_tick ? "⏸ Pause Prices" : "▶ Play Prices";
    $("btnPauseBot").textContent = snapshot.paused ? "▶ Resume Bot" : "Pause Bot";
    $("btnKillSwitch").textContent = snapshot.kill_switch ? "Clear Kill Switch" : "Kill Switch";

    // Ensure valid selected symbol
    if (!selectedSymbol || !snapshot.symbols.some((s) => s.symbol === selectedSymbol)) {
      const pref = snapshot.symbols.find((s) => s.source === "PORTFOLIO")
        || snapshot.symbols.find((s) => s.source === "WATCHLIST")
        || snapshot.symbols[0];
      selectedSymbol = pref ? pref.symbol : null;
    }

    renderIndices();
    renderApprovals();
    renderPortfolioHero();
    renderTickerStrip();
    renderRulesGlance();
    renderStateCounts();
    renderStockSections();
    renderIndicatorsTab();
    renderEvents("miniEventFeed", snapshot.events.slice(0, 9));
    renderEvents("fullEventFeed", snapshot.events);
    renderCyclesAndOrders();
    renderRuleHistory();
    renderGrowwStatus();
    if (!rulesFormDirty) populateRulesForm(r);

    // Update previous price caches AFTER rendering deltas/flashes
    (snapshot.indices || []).forEach((i) => prevIndexPrices.set(i.symbol, Number(i.value)));
    (snapshot.symbols || []).forEach((s) => prevStockPrices.set(s.symbol, Number(s.ltp)));
  }

  function renderIndices() {
    const items = snapshot.indices || [];
    if (!items.length) return;
    const isLive = items[0].data_mode === "LIVE";
    $("indicesModeNote").textContent = isLive
      ? "Live exchange data feed connected"
      : "Simulated live ticks • Connect Groww API for live NSE/BSE feed";

    $("indicesStrip").innerHTML = items.map((idx) => {
      const prev = prevIndexPrices.get(idx.symbol);
      const flash = prev !== undefined && prev !== idx.value ? (idx.value > prev ? "tick-up" : "tick-down") : "";
      const isUp = idx.change >= 0;
      const cls = idx.symbol === "INDIA VIX" ? (idx.change <= 0 ? "pos" : "neg") : (isUp ? "pos" : "neg");
      const sparkUp = idx.symbol === "INDIA VIX" ? idx.change <= 0 : isUp;
      return `<div class="index-card ${flash}">
        <div class="idx-top">
          <span class="idx-name">${escapeHtml(idx.symbol)}</span>
          <span class="idx-exch">${escapeHtml(idx.exchange)}</span>
        </div>
        <div class="idx-mid">
          <span class="idx-val mono">${fmtNum(idx.value, 2)}</span>
          <span class="idx-spark">${makeSparkSVG(idx.spark, sparkUp, 58, 22)}</span>
        </div>
        <div class="idx-bot">
          <span class="mono ${cls}">${idx.change >= 0 ? "+" : ""}${fmtNum(idx.change, 2)} (${fmtPct(idx.change_pct)})</span>
        </div>
        <div class="idx-hl mono">H ${fmtNum(idx.high, 0)} · L ${fmtNum(idx.low, 0)}</div>
      </div>`;
    }).join("");
  }

  function renderApprovals() {
    const items = snapshot.pending_approvals || [];
    const chip = $("approvalChip");
    const wrap = $("approvalBannerWrap");
    if (!items.length) {
      chip.style.display = "none";
      wrap.style.display = "none";
      return;
    }
    chip.style.display = "inline-flex";
    chip.textContent = `${items.length} Pending Approval`;
    wrap.style.display = "block";
    $("approvalBannerTitle").textContent = `${items.length} Order${items.length > 1 ? "s" : ""} Awaiting Your Approval`;

    $("approvalList").innerHTML = items.map((a) => `
      <div class="approval-card">
        <div class="approval-card-info">
          <div class="approval-card-title">
            <span class="badge b-${escapeHtml(a.side)}">${escapeHtml(a.side)}</span>
            <strong>${escapeHtml(a.symbol)}</strong>
            <span class="badge b-src">${escapeHtml(a.action_type.replaceAll("_", " "))}</span>
            <span class="mono">${a.quantity} sh @ ${fmtINR(a.price)} (Limit ${fmtINR(a.limit_price)})</span>
            <span class="mono muted">Net ${fmtINR(a.net_value)} · Chg ${fmtINR(a.charges)}</span>
            <span class="badge ${a.mode === "LIVE" ? "b-SELL" : "b-src"}">${escapeHtml(a.mode || "PAPER")}</span>
            <span class="mono muted">Expires ${escapeHtml(a.expires_at || "")}</span>
          </div>
          <div class="approval-card-reason">${escapeHtml(a.reason)}</div>
        </div>
        <div class="approval-card-actions">
          <button class="btn btn-sm btn-primary" data-approve="${a.id}">✓ Approve</button>
          <button class="btn btn-sm btn-danger" data-reject="${a.id}">✕ Reject</button>
        </div>
      </div>
    `).join("");

    $("approvalList").querySelectorAll("[data-approve]").forEach((b) => {
      b.onclick = async () => {
        const a = items.find((x) => String(x.id) === b.dataset.approve);
        if (!window.confirm(`[${a?.mode || "PAPER"}] Approve ${a?.side} ${a?.quantity} ${a?.symbol} @ ${fmtINR(a?.price)} (limit ${fmtINR(a?.limit_price)})?`)) return;
        try {
          const r = await api(`/api/approvals/${b.dataset.approve}/approve`, { method: "POST" });
          toast(r.message);
        } catch (e) { toast(e.message, true); }
      };
    });
    $("approvalList").querySelectorAll("[data-reject]").forEach((b) => {
      b.onclick = async () => {
        try {
          const r = await api(`/api/approvals/${b.dataset.reject}/reject`, { method: "POST" });
          toast(r.message);
        } catch (e) { toast(e.message, true); }
      };
    });
  }

  function renderPortfolioHero() {
    const p = snapshot.portfolio;
    const r = snapshot.rules;
    const owned = snapshot.symbols.filter((s) => s.source === "PORTFOLIO" || s.quantity > 0);
    const totalPnl = Number(p.unrealized_pnl || 0) + Number(p.realized_pnl || 0);
    const totalPct = p.starting_cash > 0 ? (totalPnl / p.starting_cash) * 100 : 0;
    const unrlPct = p.invested_value > 0 ? (p.unrealized_pnl / (p.invested_value - p.unrealized_pnl || 1)) * 100 : 0;

    $("kpiEquity").textContent = fmtINR(p.total_equity);
    const badge = $("kpiTotalPnlBadge");
    badge.textContent = `${fmtSignedINR(totalPnl)} (${fmtPct(totalPct)})`;
    badge.className = `delta-pill ${totalPnl >= 0 ? "pos" : "neg"}`;

    $("kpiInvested").textContent = fmtINR(p.invested_value);
    $("kpiOwnedCountSub").textContent = `${owned.length} owned stock${owned.length === 1 ? "" : "s"}`;
    $("kpiCash").textContent = fmtINR(p.cash_available);
    $("kpiStartingCashSub").textContent = `Start ${fmtINR(p.starting_cash, 0)}`;

    const uEl = $("kpiUnrealized");
    uEl.textContent = fmtSignedINR(p.unrealized_pnl);
    uEl.className = `stat-val mono ${p.unrealized_pnl >= 0 ? "pos" : "neg"}`;
    $("kpiUnrealizedPct").textContent = `${fmtPct(unrlPct)} on holdings`;

    const rzEl = $("kpiRealized");
    rzEl.textContent = fmtSignedINR(p.realized_pnl);
    rzEl.className = `stat-val mono ${p.realized_pnl >= 0 ? "pos" : "neg"}`;
    $("kpiCyclesSub").textContent = `${p.cycles_completed} cycles · +${p.extra_shares_gained} extra sh`;

    $("kpiPool").textContent = fmtINR(p.pending_rebuy_pool);
    $("kpiOrders").textContent = `${snapshot.daily_orders_count} / ${r.max_daily_orders}`;
    $("kpiRuleSummary").textContent = `${r.require_same_day_move ? "Same-day" : "Multi-day"} · ${r.require_manual_approval ? "Approval ON" : "Auto"}`;

    // Allocation bar
    const palette = ["#00d09c", "#38bdf8", "#f59e0b", "#60a5fa", "#fb7185", "#a3e635"];
    const segments = [];
    owned.forEach((s, i) => {
      if (s.position_value > 0) segments.push({ label: s.symbol, val: s.position_value, color: palette[i % palette.length] });
    });
    if (p.pending_rebuy_pool > 0) segments.push({ label: "Re-buy Pool", val: p.pending_rebuy_pool, color: "#0ea5e9" });
    if (p.cash_available > 0) segments.push({ label: "Cash", val: p.cash_available, color: "#475569" });
    const denom = Math.max(segments.reduce((acc, x) => acc + x.val, 0), 1);

    $("allocBar").innerHTML = segments.map((seg) =>
      `<div class="alloc-seg" style="width:${(seg.val / denom) * 100}%;background:${seg.color};" title="${escapeHtml(seg.label)}: ${fmtINR(seg.val, 0)} (${((seg.val / denom) * 100).toFixed(1)}%)"></div>`
    ).join("");
    $("allocLegend").innerHTML = segments.map((seg) =>
      `<span class="alloc-item"><span class="alloc-dot" style="background:${seg.color};"></span>${escapeHtml(seg.label)} <strong class="mono">${((seg.val / denom) * 100).toFixed(1)}%</strong></span>`
    ).join("");
  }

  function renderTickerStrip() {
    $("liveTickerStrip").innerHTML = (snapshot.symbols || []).map((s) => {
      const prev = prevStockPrices.get(s.symbol);
      const flash = prev !== undefined && prev !== s.ltp ? (s.ltp > prev ? "tick-up" : "tick-down") : "";
      const isUp = s.day_change_pct >= 0;
      return `<button class="ticker-chip ${flash}" data-jump="${escapeHtml(s.symbol)}">
        <span class="ticker-sym">${escapeHtml(s.symbol)}</span>
        <span class="mono">${fmtINR(s.ltp)}</span>
        <span class="mono ${isUp ? "pos" : "neg"}">${fmtPct(s.day_change_pct)}</span>
      </button>`;
    }).join("");
    $("liveTickerStrip").querySelectorAll("[data-jump]").forEach((btn) => {
      btn.onclick = () => openSymbolInIndicators(btn.dataset.jump);
    });
  }

  function renderRulesGlance() {
    const r = snapshot.rules;
    $("rulesGlanceStrip").innerHTML = `
      <div class="rg-card">
        <div class="rg-title">Profit Trail (+${r.profit_arm_pct}% Floor)</div>
        <div class="rg-body">Arm at +${r.profit_arm_pct}% vs bought price</div>
        <div class="rg-sub">Sell on &gt;${r.trail_exit_drop_pct}% peak drop ${r.sell_if_below_profit_arm ? "OR below +" + r.profit_arm_pct + "%" : ""}</div>
      </div>
      <div class="rg-card">
        <div class="rg-title">Rule A: Dip Buy (${r.dip_window_start || "09:00"}–${r.dip_window_end || "10:00"})</div>
        <div class="rg-body">Dip -${r.dip_arm_pct ?? 4}% → Buy &gt;+${r.dip_rebound_buy_pct ?? 2}%</div>
        <div class="rg-sub">Only enters on uprally in morning window</div>
      </div>
      <div class="rg-card">
        <div class="rg-title">Rule B: Morning Open Sell</div>
        <div class="rg-body">${r.enable_morning_open_dip_sell ? `Sell at -${r.morning_open_dip_sell_pct ?? 2}% from open` : "Disabled"}</div>
        <div class="rg-sub">Re-buy max sh: &gt;+${r.morning_rebuy_rebound_pct ?? 2}% OR -max(₹${r.morning_rebuy_inr_discount ?? 5}, ${r.morning_rebuy_min_discount_pct ?? 0.4}%)</div>
      </div>
      <div class="rg-card">
        <div class="rg-title">Safety Gates</div>
        <div class="rg-body">${r.require_same_day_move ? "Single-Day Moves Only" : "Multi-Day Allowed"} · ${r.require_manual_approval ? "Approval ON" : "Auto Exec"}</div>
        <div class="rg-sub">Emergency SL: -${r.emergency_sl_pct}% from bought price</div>
      </div>
    `;
  }

  function renderStateCounts() {
    Object.entries(snapshot.state_counts || {}).forEach(([k, v]) => {
      const el = $(`cnt${k}`);
      if (el) el.textContent = v;
    });
    $("btnClearStateFilter").style.display = (stateFilter || searchQuery) ? "inline-flex" : "none";
  }

  function matchesFilter(s) {
    if (stateFilter && s.state !== stateFilter) return false;
    if (searchQuery) {
      const q = searchQuery.toLowerCase();
      return s.symbol.toLowerCase().includes(q)
        || (s.sector || "").toLowerCase().includes(q)
        || (s.source || "").toLowerCase().includes(q)
        || friendlyState(s.state).toLowerCase().includes(q);
    }
    return true;
  }

  function renderStockSections() {
    const allOwned = snapshot.symbols.filter((s) => s.source === "PORTFOLIO" || s.source === "DEMO" || s.quantity > 0);
    const allWatch = snapshot.symbols.filter((s) => s.source === "WATCHLIST" && s.quantity <= 0);
    const allScan = snapshot.symbols.filter((s) => (s.source === "SCANNER" || s.source === "DEMO_SCANNER") && s.quantity <= 0);

    const owned = allOwned.filter(matchesFilter);
    const watch = allWatch.filter(matchesFilter);
    const scan = allScan.filter(matchesFilter);

    $("ownedCountBadge").textContent = owned.length;
    $("watchCountBadge").textContent = watch.length;
    $("scanCountBadge").textContent = scan.length;

    const ownedVal = owned.reduce((acc, s) => acc + Number(s.position_value || 0), 0);
    const ownedPnl = owned.reduce((acc, s) => acc + Number(s.unrealized_pnl || 0), 0);
    $("ownedSectionSummary").innerHTML = `Value: <strong>${fmtINR(ownedVal, 0)}</strong> · P&amp;L: <span class="${ownedPnl >= 0 ? "pos" : "neg"}">${fmtSignedINR(ownedPnl)}</span>`;

    const isCards = viewMode === "cards";
    $("ownedCardsGrid").style.display = isCards ? "grid" : "none";
    $("ownedTableWrap").style.display = isCards ? "none" : "block";
    $("watchCardsGrid").style.display = isCards ? "grid" : "none";
    $("watchTableWrap").style.display = isCards ? "none" : "block";

    // Render Owned Cards
    $("ownedCardsGrid").innerHTML = owned.length ? owned.map((s) => {
      const prev = prevStockPrices.get(s.symbol);
      const flash = prev !== undefined && prev !== s.ltp ? (s.ltp > prev ? "tick-up" : "tick-down") : "";
      const dayCls = s.day_change_pct >= 0 ? "pos" : "neg";
      const buyCls = s.entry_pnl_pct >= 0 ? "pos" : "neg";
      const openCls = (s.open_change_pct ?? 0) >= 0 ? "pos" : "neg";
      const agePill = s.quantity > 0
        ? (s.is_same_day
          ? `<span class="badge b-HOLDING">Bought Today</span>`
          : `<span class="badge b-STOPPED_COOLDOWN">${s.days_since_buy}d Old · Multi-day Blocked</span>`)
        : "";
      const pendPill = s.has_pending_approval ? `<span class="badge b-UPRUN_TRAILING">APPROVE</span>` : "";

      return `<article class="stock-card ${s.has_pending_approval ? "needs-approval" : ""}">
        <div class="sc-head">
          <div>
            <div class="sc-sym-row">
              <span class="sc-sym">${escapeHtml(s.symbol)}</span>
              <span class="badge b-src">${escapeHtml(s.exchange)}</span>
              ${pendPill}
            </div>
            <div class="sc-meta">${escapeHtml(s.sector || "Equity")} · ${agePill}</div>
          </div>
          <span class="badge b-${s.state}">${friendlyState(s.state)}</span>
        </div>

        <div class="sc-price-row">
          <div>
            <div class="sc-ltp mono ${flash}">${fmtINR(s.ltp)}</div>
            <div class="sc-meta mono">Prev Close ${fmtINR(s.prev_close)} · Open ${fmtINR(s.morning_open)}</div>
          </div>
          <div class="sc-spark">${makeSparkSVG(s.chart_closes.slice(-24), s.day_change_pct >= 0, 92, 32)}</div>
        </div>

        <div class="sc-changes">
          <div class="chg-cell">
            <div class="chg-k">Today Change</div>
            <div class="chg-v mono ${dayCls}">${fmtPct(s.day_change_pct)}</div>
            <div class="chg-sub mono">${fmtSignedINR(s.day_change)}</div>
          </div>
          <div class="chg-cell">
            <div class="chg-k">Since Bought</div>
            <div class="chg-v mono ${buyCls}">${s.quantity > 0 ? fmtPct(s.entry_pnl_pct) : "—"}</div>
            <div class="chg-sub mono">${s.quantity > 0 ? fmtSignedINR(s.entry_pnl_diff) + "/sh" : "In cash pool"}</div>
          </div>
          <div class="chg-cell">
            <div class="chg-k">vs Day Open</div>
            <div class="chg-v mono ${openCls}">${fmtPct(s.open_change_pct)}</div>
            <div class="chg-sub mono">${fmtSignedINR(s.open_change)}</div>
          </div>
        </div>

        <div class="sc-pos-row mono">
          ${s.quantity > 0
            ? `<span>Qty: <strong>${s.quantity}</strong> · Avg Buy: <strong>${fmtINR(s.avg_entry_price)}</strong></span>
               <span>P&amp;L: <strong class="${s.unrealized_pnl >= 0 ? "pos" : "neg"}">${fmtSignedINR(s.unrealized_pnl)}</strong></span>`
            : `<span>Re-buy Pool: <strong class="info">${fmtINR(s.proceeds_capital, 0)}</strong></span>
               <span>Realized: <strong class="${s.realized_pnl >= 0 ? "pos" : "neg"}">${fmtSignedINR(s.realized_pnl)}</strong></span>`}
        </div>

        ${buildOwnedMeter(s)}

        <div class="next-action-box">${nextActionText(s)}</div>

        <div class="sc-inds">${buildMiniIndicators(s.indicators)}</div>

        <div class="sc-footer">
          <button class="btn btn-sm btn-primary" data-inspect="${escapeHtml(s.symbol)}">Chart &amp; Indicators</button>
          <div style="display:flex;gap:6px;">
            <button class="btn btn-sm" data-rearm="${escapeHtml(s.symbol)}">Re-arm</button>
            ${s.quantity > 0 ? `<button class="btn btn-sm btn-danger" data-sell="${escapeHtml(s.symbol)}">Sell</button>` : ""}
          </div>
        </div>
      </article>`;
    }).join("") : `<div class="empty-state">No owned stocks match your current filter. Click <strong>+ Add Stock</strong> or sync your real Groww holdings.</div>`;

    // Render Owned Table
    $("ownedTbody").innerHTML = owned.length ? owned.map((s) => `
      <tr>
        <td><div class="sym-name">${escapeHtml(s.symbol)}</div><div class="sym-meta">${escapeHtml(s.sector || "Equity")} · ${s.is_same_day ? "Today" : `${s.days_since_buy}d old`}</div></td>
        <td><span class="badge b-${s.state}">${friendlyState(s.state)}</span></td>
        <td class="mono" style="font-weight:700;">${fmtINR(s.ltp)}</td>
        <td class="mono ${s.day_change_pct >= 0 ? "pos" : "neg"}">${fmtSignedINR(s.day_change)} (${fmtPct(s.day_change_pct)})</td>
        <td class="mono ${s.entry_pnl_pct >= 0 ? "pos" : "neg"}">${s.quantity > 0 ? `${fmtSignedINR(s.entry_pnl_diff)} (${fmtPct(s.entry_pnl_pct)})` : "—"}</td>
        <td class="mono">${s.quantity > 0 ? `${s.quantity} @ ${fmtINR(s.avg_entry_price)}` : `Pool ${fmtINR(s.proceeds_capital, 0)}`}</td>
        <td class="mono" style="font-size:11px;">${s.state === "UPRUN_TRAILING" ? `Exit &lt; ${fmtINR(s.levels.effective_trail_exit_price)}` : s.state === "DOWNRUN_WAITING" ? `Rebuy ${fmtINR(s.levels.rebuy_trigger_price)}` : `+${s.effective_rules.profit_arm_pct}% @ ${fmtINR(s.levels.arm_price)}`}</td>
        <td><span class="ind-mini">Score ${s.indicators?.conviction_score ?? 50}</span> <span class="ind-mini">RSI ${(s.indicators?.rsi ?? 50).toFixed(0)}</span></td>
        <td class="mono ${s.unrealized_pnl >= 0 ? "pos" : "neg"}">${s.quantity > 0 ? fmtSignedINR(s.unrealized_pnl) : fmtSignedINR(s.realized_pnl)}</td>
        <td><button class="btn btn-sm" data-inspect="${escapeHtml(s.symbol)}">Chart</button></td>
      </tr>
    `).join("") : `<tr><td colspan="10" style="text-align:center;color:var(--text-dim);padding:20px;">No owned stocks match your filter.</td></tr>`;

    // Render Watchlist Cards
    $("watchCardsGrid").innerHTML = watch.length ? watch.map((s) => {
      const prev = prevStockPrices.get(s.symbol);
      const flash = prev !== undefined && prev !== s.ltp ? (s.ltp > prev ? "tick-up" : "tick-down") : "";
      const dayCls = s.day_change_pct >= 0 ? "pos" : "neg";
      const refPct = -s.dip_from_ref_pct;
      const refCls = refPct >= 0 ? "pos" : "neg";
      const pendPill = s.has_pending_approval ? `<span class="badge b-UPRUN_TRAILING">APPROVE</span>` : "";

      return `<article class="stock-card ${s.has_pending_approval ? "needs-approval" : ""}">
        <div class="sc-head">
          <div>
            <div class="sc-sym-row">
              <span class="sc-sym">${escapeHtml(s.symbol)}</span>
              <span class="badge b-src">${escapeHtml(s.exchange)}</span>
              ${pendPill}
            </div>
            <div class="sc-meta">${escapeHtml(s.sector || "Equity")} · Watchlist Target ${fmtINR(s.reference_price)}</div>
          </div>
          <span class="badge b-${s.state}">${friendlyState(s.state)}</span>
        </div>

        <div class="sc-price-row">
          <div>
            <div class="sc-ltp mono ${flash}">${fmtINR(s.ltp)}</div>
            <div class="sc-meta mono">Prev Close ${fmtINR(s.prev_close)} · Open ${fmtINR(s.morning_open)}</div>
          </div>
          <div class="sc-spark">${makeSparkSVG(s.chart_closes.slice(-24), s.day_change_pct >= 0, 92, 32)}</div>
        </div>

        <div class="sc-changes">
          <div class="chg-cell">
            <div class="chg-k">Today Change</div>
            <div class="chg-v mono ${dayCls}">${fmtPct(s.day_change_pct)}</div>
            <div class="chg-sub mono">${fmtSignedINR(s.day_change)}</div>
          </div>
          <div class="chg-cell">
            <div class="chg-k">vs ${escapeHtml(s.dip_ref_label || "Anchor")}</div>
            <div class="chg-v mono ${refCls}">${fmtPct(refPct)}</div>
            <div class="chg-sub mono">${fmtSignedINR(s.dip_from_ref_diff)}</div>
          </div>
          <div class="chg-cell">
            <div class="chg-k">Dip Arm (-${s.effective_rules.dip_arm_pct ?? 4}%)</div>
            <div class="chg-v mono info">${fmtINR(s.levels.dip_buy_price)}</div>
            <div class="chg-sub mono">Buy 09–10 AM</div>
          </div>
        </div>

        ${buildWatchMeter(s)}

        <div class="next-action-box">${nextActionText(s)}</div>

        <div class="sc-inds">${buildMiniIndicators(s.indicators)}</div>

        <div class="sc-footer">
          <button class="btn btn-sm btn-primary" data-inspect="${escapeHtml(s.symbol)}">Chart &amp; Indicators</button>
          <button class="btn btn-sm" data-remove="${escapeHtml(s.symbol)}">Remove</button>
        </div>
      </article>`;
    }).join("") : `<div class="empty-state">No watchlist stocks match your current filter. Click <strong>+ Add Watchlist Stock</strong> to start tracking.</div>`;

    // Render Watchlist Table
    $("watchTbody").innerHTML = watch.length ? watch.map((s) => `
      <tr>
        <td><div class="sym-name">${escapeHtml(s.symbol)}</div><div class="sym-meta">${escapeHtml(s.sector || "Equity")}</div></td>
        <td><span class="badge b-${s.state}">${friendlyState(s.state)}</span></td>
        <td class="mono" style="font-weight:700;">${fmtINR(s.ltp)}</td>
        <td class="mono ${s.day_change_pct >= 0 ? "pos" : "neg"}">${fmtSignedINR(s.day_change)} (${fmtPct(s.day_change_pct)})</td>
        <td class="mono ${-s.dip_from_ref_pct >= 0 ? "pos" : "neg"}">${fmtSignedINR(s.dip_from_ref_diff)} (${fmtPct(-s.dip_from_ref_pct)})</td>
        <td class="mono info">${fmtINR(s.levels.dip_buy_price)}</td>
        <td class="mono">${s.levels.dip_rebound_trigger_price ? fmtINR(s.levels.dip_rebound_trigger_price) : "After dip arm"}</td>
        <td><span class="ind-mini">Score ${s.indicators?.conviction_score ?? 50}</span> <span class="ind-mini">RSI ${(s.indicators?.rsi ?? 50).toFixed(0)}</span></td>
        <td><button class="btn btn-sm" data-inspect="${escapeHtml(s.symbol)}">Chart</button></td>
      </tr>
    `).join("") : `<tr><td colspan="9" style="text-align:center;color:var(--text-dim);padding:20px;">No watchlist stocks match your filter.</td></tr>`;

    // Render Dynamic Scanner Grid
    $("scannerCardsGrid").innerHTML = scan.length ? scan.map((s) => {
      const cls = s.day_change_pct >= 0 ? "pos" : "neg";
      return `<div class="scanner-card">
        <div class="sc-head">
          <div>
            <div class="sc-sym-row"><span style="font-size:14px;font-weight:800;">${escapeHtml(s.symbol)}</span><span class="badge b-src">SCAN</span></div>
            <div class="sc-meta">${escapeHtml(s.notes || s.sector || "NSE Candidate")}</div>
          </div>
          <div style="text-align:right;">
            <div class="mono" style="font-weight:800;">${fmtINR(s.ltp)}</div>
            <div class="mono ${cls}" style="font-size:11px;">${fmtPct(s.day_change_pct)}</div>
          </div>
        </div>
        <div class="sc-inds">${buildMiniIndicators(s.indicators)}</div>
        <div style="display:flex;gap:6px;margin-top:2px;">
          <button class="btn btn-sm" data-inspect="${escapeHtml(s.symbol)}" style="flex:1;">Chart</button>
          <button class="btn btn-sm btn-sky" data-promote="${escapeHtml(s.symbol)}" style="flex:1;">+ Watchlist</button>
        </div>
      </div>`;
    }).join("") : `<div class="empty-state">No scanner picks currently shown. Click <strong>↻ Refresh Scanner</strong> to discover NSE momentum &amp; dip setups.</div>`;

    // Bind card/table actions
    document.querySelectorAll("[data-inspect]").forEach((b) => { b.onclick = () => openSymbolInIndicators(b.dataset.inspect); });
    document.querySelectorAll("[data-rearm]").forEach((b) => {
      b.onclick = async () => {
        try { const r = await api(`/api/symbols/${b.dataset.rearm}/rearm`, { method: "POST" }); toast(r.message); }
        catch (e) { toast(e.message, true); }
      };
    });
    document.querySelectorAll("[data-sell]").forEach((b) => {
      b.onclick = async () => {
        const s = snapshot.symbols.find((x) => x.symbol === b.dataset.sell);
        if (!window.confirm(`[${snapshot.mode}] Sell ALL ${s?.quantity} ${b.dataset.sell} @ ${fmtINR(s?.ltp)}?`)) return;
        try { const r = await api(`/api/symbols/${b.dataset.sell}/sell`, { method: "POST" }); toast(r.message); }
        catch (e) { toast(e.message, true); }
      };
    });
    document.querySelectorAll("[data-remove]").forEach((b) => {
      b.onclick = async () => {
        if (!window.confirm(`Remove ${b.dataset.remove} from tracking?`)) return;
        try { await api(`/api/symbols/${b.dataset.remove}`, { method: "DELETE" }); toast(`Removed ${b.dataset.remove}.`); }
        catch (e) { toast(e.message, true); }
      };
    });
    document.querySelectorAll("[data-promote]").forEach((b) => {
      b.onclick = async () => {
        const s = snapshot.symbols.find((x) => x.symbol === b.dataset.promote);
        if (!s) return;
        try {
          await api("/api/symbols", {
            method: "POST",
            body: JSON.stringify({ symbol: s.symbol, source: "WATCHLIST", price: s.ltp, sector: s.sector || "Equity" }),
          });
          toast(`Moved ${s.symbol} to your Watchlist!`);
        } catch (e) { toast(e.message, true); }
      };
    });
  }

  // ── TAB 2: CHARTS & FULL INDICATORS LAB ───────────────────
  function renderIndicatorsTab() {
    const owned = snapshot.symbols.filter((s) => s.source === "PORTFOLIO" || s.quantity > 0);
    const watch = snapshot.symbols.filter((s) => s.source === "WATCHLIST" && s.quantity <= 0);
    const scan = snapshot.symbols.filter((s) => (s.source === "SCANNER" || s.source === "DEMO_SCANNER") && s.quantity <= 0);

    const renderGroup = (arr) => arr.map((s) =>
      `<button class="pick-chip ${s.symbol === selectedSymbol ? "active" : ""}" data-pick="${escapeHtml(s.symbol)}">
        ${escapeHtml(s.symbol)} <span class="mono ${s.day_change_pct >= 0 ? "pos" : "neg"}" style="font-size:10.5px;">${fmtPct(s.day_change_pct)}</span>
      </button>`
    ).join("") || `<span class="field-hint">None</span>`;

    $("pickerOwned").innerHTML = renderGroup(owned);
    $("pickerWatch").innerHTML = renderGroup(watch);
    $("pickerScan").innerHTML = renderGroup(scan);
    document.querySelectorAll("[data-pick]").forEach((btn) => {
      btn.onclick = () => {
        selectedSymbol = btn.dataset.pick;
        hoverIdx = null;
        renderIndicatorsTab();
        drawSymbolChart();
      };
    });

    const s = snapshot.symbols.find((x) => x.symbol === selectedSymbol);
    if (!s) return;

    $("inspTitle").textContent = `${s.symbol} — ${friendlyState(s.state)}`;
    $("inspSubtitle").textContent = `${s.source} · ${s.exchange} CNC · ${s.sector || "Equity"}${s.quantity > 0 ? ` · ${s.is_same_day ? "Bought Today (Active)" : `Bought ${s.days_since_buy}d ago (Multi-day Blocked)`}` : ""}`;
    $("btnInspSell").disabled = s.quantity <= 0;

    const scBox = $("inspScenarioBanner");
    if (s.active_scenario) {
      scBox.style.display = "block";
      scBox.textContent = `Running Live Scenario: ${s.active_scenario}`;
    } else {
      scBox.style.display = "none";
    }

    const dayCls = s.day_change_pct >= 0 ? "pos" : "neg";
    const buyCls = s.entry_pnl_pct >= 0 ? "pos" : "neg";
    $("inspPriceBanner").innerHTML = `
      <span class="ipb-main mono">${fmtINR(s.ltp)}</span>
      <div class="ipb-item"><span class="ipb-k">Today Change</span><span class="ipb-v mono ${dayCls}">${fmtSignedINR(s.day_change)} (${fmtPct(s.day_change_pct)})</span></div>
      ${s.quantity > 0
        ? `<div class="ipb-item"><span class="ipb-k">Since Bought (${fmtINR(s.avg_entry_price)})</span><span class="ipb-v mono ${buyCls}">${fmtSignedINR(s.entry_pnl_diff)}/sh (${fmtPct(s.entry_pnl_pct)})</span></div>
           <div class="ipb-item"><span class="ipb-k">Your Position (${s.quantity} sh)</span><span class="ipb-v mono ${s.unrealized_pnl >= 0 ? "pos" : "neg"}">${fmtSignedINR(s.unrealized_pnl)} P&amp;L</span></div>`
        : `<div class="ipb-item"><span class="ipb-k">vs ${escapeHtml(s.dip_ref_label || "Anchor")} (${fmtINR(s.reference_price)})</span><span class="ipb-v mono ${-s.dip_from_ref_pct >= 0 ? "pos" : "neg"}">${fmtSignedINR(s.dip_from_ref_diff)} (${fmtPct(-s.dip_from_ref_pct)})</span></div>`}
      <div class="ipb-item"><span class="ipb-k">Day Open</span><span class="ipb-v mono">${fmtINR(s.morning_open)}</span></div>
    `;

    $("inspNextAction").innerHTML = nextActionText(s);

    const lv = s.levels || {};
    const levelCells = [
      { k: "Bought / Target Price", v: s.quantity > 0 ? `${fmtINR(s.avg_entry_price)} (${s.quantity} sh)` : fmtINR(s.reference_price) },
      { k: `+${s.effective_rules.profit_arm_pct}% Trail Arm Floor`, v: lv.arm_price ? fmtINR(lv.arm_price) : "—" },
      { k: `-${s.effective_rules.dip_arm_pct ?? 4}% Dip Arm Price`, v: lv.dip_buy_price ? fmtINR(lv.dip_buy_price) : "—" },
      { k: "Morning Open -2% Sell", v: lv.open_dip_sell_price ? fmtINR(lv.open_dip_sell_price) : "—" },
      { k: "Peak / Trail Sell Trigger", v: s.peak_price ? `${fmtINR(s.peak_price)} → ${fmtINR(lv.effective_trail_exit_price)}` : "—" },
      { k: "Emergency SL (-" + s.effective_rules.emergency_sl_pct + "%)", v: lv.emergency_sl_price && s.quantity > 0 ? fmtINR(lv.emergency_sl_price) : "—" },
      { k: "Sold Price / Cash Pool", v: s.sold_price ? `${fmtINR(s.sold_price)} (${fmtINR(s.proceeds_capital, 0)})` : "—" },
      { k: "Trough / Re-buy Trigger", v: lv.rebuy_trigger_price ? `${fmtINR(s.trough_price)} → ${fmtINR(lv.rebuy_trigger_price)}` : (lv.dip_rebound_trigger_price ? fmtINR(lv.dip_rebound_trigger_price) : "—") },
      { k: "Charge-Safe Discount Re-buy", v: lv.morning_rebuy_inr_price ? fmtINR(lv.morning_rebuy_inr_price) : "—" },
    ];
    $("inspLevels").innerHTML = levelCells.map((c) => `<div class="level-cell"><div class="k">${escapeHtml(c.k)}</div><div class="v">${escapeHtml(c.v)}</div></div>`).join("");

    // Conviction Gauge
    const ind = s.indicators || {};
    const conv = ind.conviction_score ?? 50;
    const mult = ind.sizing_multiplier ?? 1.0;
    const convCls = conv >= 65 ? "b-HOLDING" : conv <= 38 ? "b-STOPPED_COOLDOWN" : "b-UPRUN_TRAILING";
    $("inspConvBadge").className = `badge ${convCls}`;
    $("inspConvBadge").textContent = `${conv} / 100`;
    $("convictionGaugeBox").innerHTML = `
      <div class="gauge-bar-lg"><div class="gauge-needle" style="left:${conv}%;"></div></div>
      <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--text-muted);">
        <span>Weak (0.5x)</span>
        <strong class="mono" style="color:var(--text);">Order Size: ${mult.toFixed(2)}×</strong>
        <span>Strong (1.5x)</span>
      </div>
      <div style="font-size:12px;color:var(--text-muted);">
        ${conv >= 65 ? "Strong alignment across trend, momentum, dip support & volume." : conv >= 45 ? "Mixed signals — bot uses moderate conviction sizing." : "Weak setup — bot keeps position sizing cautious or waits."}
      </div>
    `;
    $("inspSignalSummary").innerHTML = (ind.signal_summary || []).length
      ? ind.signal_summary.map((sig) => `<span class="ind-chip">${escapeHtml(sig)}</span>`).join("")
      : `<span class="field-hint">No strong directional triggers right now.</span>`;

    // All 8 Discussed Indicators in Plain English
    const rsi = Number(ind.rsi ?? 50);
    const rsiVerdict = rsi <= 32 ? ["Oversold — Dip Zone", "b-DIP_TRAILING"] : rsi <= 42 ? ["Dip Support", "b-HOLDING"] : rsi >= 72 ? ["Overbought / Extended", "b-STOPPED_COOLDOWN"] : ["Neutral", "b-IDLE_CASH"];
    const macd = ind.macd || { macd: 0, signal: 0, histogram: 0 };
    const macdBull = macd.histogram > 0;
    const bb = ind.bollinger || { upper: 0, middle: 0, lower: 0, pct_b: 0.5 };
    const bbPct = Math.max(0, Math.min(100, (bb.pct_b ?? 0.5) * 100));
    const vwapDiff = ind.vwap ? (((s.ltp - ind.vwap) / ind.vwap) * 100) : 0;
    const emaBull = ind.ema9 > ind.ema21;
    const stBull = ind.supertrend === "BULLISH";
    const volR = Number(ind.volume_ratio ?? 1);

    $("indicatorsDetailGrid").innerHTML = `
      <div class="ind-card">
        <div class="ind-card-head"><span class="ind-card-title">EMA 9 / 21 / 50 (Trend)</span><span class="badge ${emaBull ? "b-HOLDING" : "b-STOPPED_COOLDOWN"}">${emaBull ? "Bullish Cross" : "Bearish Cross"}</span></div>
        <div class="ind-card-val">${fmtNum(ind.ema9)} / ${fmtNum(ind.ema21)}</div>
        <div class="ind-card-desc">EMA 50: <strong class="mono">${fmtINR(ind.ema50)}</strong>. ${emaBull ? "Fast average is above slow average — upward momentum." : "Fast average is below slow average — cautious trend."}</div>
      </div>

      <div class="ind-card">
        <div class="ind-card-head"><span class="ind-card-title">Supertrend (10, 3)</span><span class="badge ${stBull ? "b-HOLDING" : "b-STOPPED_COOLDOWN"}">${escapeHtml(ind.supertrend || "NEUTRAL")}</span></div>
        <div class="ind-card-val ${stBull ? "pos" : "neg"}">${stBull ? "Uptrend Active" : "Downtrend Active"}</div>
        <div class="ind-card-desc">${stBull ? "Price is holding above volatility support — favors holding runners & rebounds." : "Price is under trend resistance — favors waiting for confirmation before buying."}</div>
      </div>

      <div class="ind-card">
        <div class="ind-card-head"><span class="ind-card-title">MACD (12, 26, 9)</span><span class="badge ${macdBull ? "b-HOLDING" : "b-STOPPED_COOLDOWN"}">${macdBull ? "Momentum Up" : "Momentum Down"}</span></div>
        <div class="ind-card-val ${macdBull ? "pos" : "neg"}">${macd.histogram >= 0 ? "+" : ""}${macd.histogram.toFixed(3)}</div>
        <div class="ind-card-desc">MACD <strong class="mono">${macd.macd.toFixed(2)}</strong> vs Signal <strong class="mono">${macd.signal.toFixed(2)}</strong>. Positive histogram confirms upward thrust.</div>
      </div>

      <div class="ind-card">
        <div class="ind-card-head"><span class="ind-card-title">RSI (14) — Dip &amp; Overbought</span><span class="badge ${rsiVerdict[1]}">${rsiVerdict[0]}</span></div>
        <div class="ind-card-val">${rsi.toFixed(1)}</div>
        <div class="zone-meter zone-meter-rsi"><div class="zone-pin" style="left:${Math.max(2, Math.min(98, rsi))}%;"></div></div>
        <div class="ind-card-desc">Blue (&lt;30) = Oversold, Green (30–45) = Dip buy sweet spot, Red (&gt;70) = Extended.</div>
      </div>

      <div class="ind-card">
        <div class="ind-card-head"><span class="ind-card-title">Bollinger Bands (20, 2)</span><span class="badge ${bb.pct_b <= 0.2 ? "b-DIP_TRAILING" : bb.pct_b >= 0.85 ? "b-UPRUN_TRAILING" : "b-IDLE_CASH"}">%B ${bb.pct_b.toFixed(2)}</span></div>
        <div class="ind-card-val">${fmtNum(bb.lower)} – ${fmtNum(bb.upper)}</div>
        <div class="zone-meter"><div class="pm-fill" style="left:0;width:${bbPct}%;background:var(--sky);"></div><div class="zone-pin" style="left:${bbPct}%;"></div></div>
        <div class="ind-card-desc">Middle band: <strong class="mono">${fmtINR(bb.middle)}</strong>. Near 0.0 signals lower support bounce potential.</div>
      </div>

      <div class="ind-card">
        <div class="ind-card-head"><span class="ind-card-title">Breakout &amp; Opening Range</span><span class="badge ${ind.breakout === "BREAKOUT_UP" || ind.breakout === "ABOVE_ORH" ? "b-HOLDING" : ind.breakout === "BREAKDOWN" ? "b-STOPPED_COOLDOWN" : "b-IDLE_CASH"}">${escapeHtml(ind.breakout || "RANGE")}</span></div>
        <div class="ind-card-val">${fmtNum(ind.orl)} – ${fmtNum(ind.orh)}</div>
        <div class="ind-card-desc">ORL <strong class="mono">${fmtINR(ind.orl)}</strong> to ORH <strong class="mono">${fmtINR(ind.orh)}</strong>. Breaks above ORH signal strong intraday buyers.</div>
      </div>

      <div class="ind-card">
        <div class="ind-card-head"><span class="ind-card-title">VWAP (Institutional Avg)</span><span class="badge ${vwapDiff >= 0 ? "b-HOLDING" : "b-STOPPED_COOLDOWN"}">${vwapDiff >= 0 ? "Above VWAP" : "Below VWAP"}</span></div>
        <div class="ind-card-val">${fmtINR(ind.vwap)}</div>
        <div class="ind-card-desc">Price is <strong class="mono ${vwapDiff >= 0 ? "pos" : "neg"}">${fmtPct(vwapDiff)}</strong> from VWAP — institutions tend to defend this line.</div>
      </div>

      <div class="ind-card">
        <div class="ind-card-head"><span class="ind-card-title">Volume Ratio (20-bar Avg)</span><span class="badge ${volR >= 1.5 ? "b-UPRUN_TRAILING" : "b-IDLE_CASH"}">${volR >= 1.5 ? "Volume Spike!" : "Normal"}</span></div>
        <div class="ind-card-val ${volR >= 1.5 ? "warn" : ""}">${volR.toFixed(2)}×</div>
        <div class="zone-meter"><div class="pm-fill" style="left:0;width:${Math.min(100, (volR / 2.5) * 100)}%;background:${volR >= 1.5 ? "var(--amber)" : "var(--emerald)"};"></div></div>
        <div class="ind-card-desc">1.5×+ means strong participation confirming a breakout or dip bounce.</div>
      </div>
    `;

    // Full Comparison Table (Every Owned & Watchlisted Stock)
    const matrixRows = [...owned, ...watch];
    $("indMatrixTbody").innerHTML = matrixRows.map((x) => {
      const i = x.indicators || {};
      const mH = i.macd?.histogram ?? 0;
      return `<tr data-pick="${escapeHtml(x.symbol)}" style="cursor:pointer;${x.symbol === selectedSymbol ? "background:var(--emerald-soft);" : ""}">
        <td class="sym-name">${escapeHtml(x.symbol)}</td>
        <td><span class="badge ${x.source === "PORTFOLIO" || x.quantity > 0 ? "b-HOLDING" : "b-DIP_TRAILING"}">${x.source === "PORTFOLIO" || x.quantity > 0 ? "OWNED" : "WATCH"}</span></td>
        <td class="mono">${fmtINR(x.ltp)} <span class="${x.day_change_pct >= 0 ? "pos" : "neg"}" style="font-size:10.5px;">${fmtPct(x.day_change_pct)}</span></td>
        <td class="mono"><strong>${i.conviction_score ?? 50}</strong> (${(i.sizing_multiplier ?? 1).toFixed(2)}x)</td>
        <td class="mono" style="font-size:11px;">${fmtNum(i.ema9, 1)} / ${fmtNum(i.ema21, 1)} / ${fmtNum(i.ema50, 1)}</td>
        <td><span class="badge ${i.supertrend === "BULLISH" ? "b-HOLDING" : "b-STOPPED_COOLDOWN"}">${i.supertrend || "—"}</span></td>
        <td class="mono ${i.rsi <= 35 ? "info" : i.rsi >= 70 ? "neg" : ""}">${(i.rsi ?? 50).toFixed(1)}</td>
        <td class="mono ${mH > 0 ? "pos" : "neg"}">${mH >= 0 ? "+" : ""}${mH.toFixed(2)}</td>
        <td class="mono">${(i.bollinger?.pct_b ?? 0.5).toFixed(2)}</td>
        <td class="mono">${fmtINR(i.vwap)}</td>
        <td><span class="badge b-src">${escapeHtml(i.breakout || "RANGE")}</span></td>
        <td class="mono ${i.volume_ratio >= 1.5 ? "warn" : ""}">${(i.volume_ratio ?? 1).toFixed(2)}x</td>
      </tr>`;
    }).join("");
    $("indMatrixTbody").querySelectorAll("[data-pick]").forEach((tr) => {
      tr.onclick = () => {
        selectedSymbol = tr.dataset.pick;
        hoverIdx = null;
        renderIndicatorsTab();
        drawSymbolChart();
      };
    });

    drawSymbolChart();
  }

  function calcEMA(arr, period) {
    if (!arr.length) return [];
    const k = 2 / (period + 1);
    const out = [arr[0]];
    for (let i = 1; i < arr.length; i++) out.push(arr[i] * k + out[i - 1] * (1 - k));
    return out;
  }

  function drawSymbolChart() {
    const canvas = $("symbolChart");
    const sym = snapshot?.symbols?.find((x) => x.symbol === selectedSymbol);
    const closes = sym?.chart_closes || [];
    if (!canvas || !sym || !closes.length) return;
    const rect = canvas.parentElement.getBoundingClientRect();
    if (rect.width < 10) return;

    const dpr = window.devicePixelRatio || 1;
    canvas.width = rect.width * dpr;
    canvas.height = rect.height * dpr;
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    const W = rect.width;
    const H = rect.height;
    ctx.clearRect(0, 0, W, H);

    const showLevels = $("ovLevels").checked;
    const showEma9 = $("ovEma9").checked;
    const showEma21 = $("ovEma21").checked;
    const showVwap = $("ovVwap").checked;
    const showBb = $("ovBb").checked;

    const ema9 = calcEMA(closes, 9);
    const ema21 = calcEMA(closes, 21);
    const bbUpper = [];
    const bbLower = [];
    if (showBb) {
      for (let i = 0; i < closes.length; i++) {
        const w = closes.slice(Math.max(0, i - 19), i + 1);
        const m = w.reduce((a, b) => a + b, 0) / w.length;
        const std = Math.sqrt(w.reduce((a, b) => a + (b - m) ** 2, 0) / w.length);
        bbUpper.push(m + 2 * std);
        bbLower.push(m - 2 * std);
      }
    }

    const hlines = [];
    if (showLevels) {
      const lv = sym.levels || {};
      if (sym.avg_entry_price && sym.quantity > 0) hlines.push({ y: sym.avg_entry_price, color: "#94a3b8", label: `Bought ${sym.avg_entry_price.toFixed(1)}`, dash: [3, 3] });
      if (lv.arm_price && sym.state === "HOLDING") hlines.push({ y: lv.arm_price, color: "#f59e0b", label: `+${sym.effective_rules.profit_arm_pct}% ${lv.arm_price.toFixed(1)}`, dash: [5, 4] });
      if (lv.open_dip_sell_price && sym.state === "HOLDING") hlines.push({ y: lv.open_dip_sell_price, color: "#ef5350", label: `Open-2% ${lv.open_dip_sell_price.toFixed(1)}`, dash: [3, 4] });
      if (lv.emergency_sl_price && sym.state === "HOLDING") hlines.push({ y: lv.emergency_sl_price, color: "#ef5350", label: `SL ${lv.emergency_sl_price.toFixed(1)}`, dash: [2, 3] });
      if (sym.peak_price && sym.state === "UPRUN_TRAILING") hlines.push({ y: sym.peak_price, color: "#00d09c", label: `Peak ${sym.peak_price.toFixed(1)}`, dash: [4, 3] });
      if (lv.effective_trail_exit_price && sym.state === "UPRUN_TRAILING") hlines.push({ y: lv.effective_trail_exit_price, color: "#ef5350", label: `Sell < ${lv.effective_trail_exit_price.toFixed(1)}`, dash: [6, 3] });
      if (sym.sold_price && sym.state === "DOWNRUN_WAITING") hlines.push({ y: sym.sold_price, color: "#ef5350", label: `Sold ${sym.sold_price.toFixed(1)}`, dash: [4, 3] });
      if (lv.rebuy_trigger_price && sym.state === "DOWNRUN_WAITING") hlines.push({ y: lv.rebuy_trigger_price, color: "#38bdf8", label: `Rebuy ${lv.rebuy_trigger_price.toFixed(1)}`, dash: [5, 3] });
      if (lv.morning_rebuy_inr_price && sym.state === "DOWNRUN_WAITING") hlines.push({ y: lv.morning_rebuy_inr_price, color: "#00d09c", label: `OR ≤ ${lv.morning_rebuy_inr_price.toFixed(1)}`, dash: [4, 4] });
      if (sym.state === "IDLE_CASH" && lv.dip_buy_price) hlines.push({ y: lv.dip_buy_price, color: "#38bdf8", label: `Dip -${sym.effective_rules.dip_arm_pct ?? 4}% ${lv.dip_buy_price.toFixed(1)}`, dash: [5, 4] });
      if (sym.state === "DIP_TRAILING" && lv.dip_rebound_trigger_price) hlines.push({ y: lv.dip_rebound_trigger_price, color: "#00d09c", label: `Buy > ${lv.dip_rebound_trigger_price.toFixed(1)}`, dash: [5, 3] });
    }
    if (showVwap && sym.indicators?.vwap) hlines.push({ y: sym.indicators.vwap, color: "#eab308", label: `VWAP ${sym.indicators.vwap.toFixed(1)}`, dash: [2, 2] });

    let allP = closes.concat(hlines.map((l) => l.y));
    if (showBb) allP = allP.concat(bbUpper, bbLower);
    const minP = Math.min(...allP) * 0.996;
    const maxP = Math.max(...allP) * 1.004;
    const padL = 10, padR = 118, padT = 22, padB = 18;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const xAt = (i) => padL + (i / Math.max(closes.length - 1, 1)) * plotW;
    const yAt = (p) => padT + ((maxP - p) / Math.max(maxP - minP, 0.01)) * plotH;

    // Grid
    ctx.strokeStyle = "rgba(148,163,184,0.12)";
    ctx.lineWidth = 1;
    for (let g = 0; g <= 4; g++) {
      const gy = padT + (plotH * g) / 4;
      ctx.beginPath(); ctx.moveTo(padL, gy); ctx.lineTo(W - padR, gy); ctx.stroke();
    }

    // Bollinger Band Fill
    if (showBb) {
      ctx.beginPath();
      bbUpper.forEach((p, i) => (i === 0 ? ctx.moveTo(xAt(i), yAt(p)) : ctx.lineTo(xAt(i), yAt(p))));
      for (let i = bbLower.length - 1; i >= 0; i--) ctx.lineTo(xAt(i), yAt(bbLower[i]));
      ctx.closePath();
      ctx.fillStyle = "rgba(56, 189, 248, 0.08)";
      ctx.fill();
    }

    // Price Area
    const grad = ctx.createLinearGradient(0, padT, 0, padT + plotH);
    grad.addColorStop(0, "rgba(0, 208, 156, 0.2)");
    grad.addColorStop(1, "rgba(0, 208, 156, 0.0)");
    ctx.beginPath();
    closes.forEach((p, i) => (i === 0 ? ctx.moveTo(xAt(i), yAt(p)) : ctx.lineTo(xAt(i), yAt(p))));
    ctx.strokeStyle = "#00d09c";
    ctx.lineWidth = 2.2;
    ctx.stroke();
    ctx.lineTo(xAt(closes.length - 1), padT + plotH);
    ctx.lineTo(xAt(0), padT + plotH);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    // EMA 9 & 21 overlays
    if (showEma9) {
      ctx.beginPath();
      ema9.forEach((p, i) => (i === 0 ? ctx.moveTo(xAt(i), yAt(p)) : ctx.lineTo(xAt(i), yAt(p))));
      ctx.strokeStyle = "#38bdf8"; ctx.lineWidth = 1.3; ctx.stroke();
    }
    if (showEma21) {
      ctx.beginPath();
      ema21.forEach((p, i) => (i === 0 ? ctx.moveTo(xAt(i), yAt(p)) : ctx.lineTo(xAt(i), yAt(p))));
      ctx.strokeStyle = "#f59e0b"; ctx.lineWidth = 1.3; ctx.stroke();
    }

    // Threshold lines
    ctx.font = "600 9.5px ui-monospace, SFMono-Regular, Menlo, monospace";
    hlines.forEach((l) => {
      const ly = yAt(l.y);
      ctx.save();
      ctx.setLineDash(l.dash);
      ctx.strokeStyle = l.color;
      ctx.lineWidth = 1.15;
      ctx.beginPath(); ctx.moveTo(padL, ly); ctx.lineTo(W - padR, ly); ctx.stroke();
      ctx.restore();
      ctx.fillStyle = l.color;
      ctx.fillText(l.label, W - padR + 6, Math.min(H - 6, Math.max(12, ly + 3)));
    });

    // Live LTP Dot
    const lastX = xAt(closes.length - 1);
    const lastY = yAt(closes[closes.length - 1]);
    ctx.beginPath(); ctx.arc(lastX, lastY, 4.5, 0, Math.PI * 2); ctx.fillStyle = "#00d09c"; ctx.fill();

    // Hover Crosshair
    if (hoverIdx !== null && hoverIdx >= 0 && hoverIdx < closes.length) {
      const hx = xAt(hoverIdx);
      const hy = yAt(closes[hoverIdx]);
      ctx.save();
      ctx.setLineDash([3, 3]);
      ctx.strokeStyle = "rgba(255,255,255,0.35)";
      ctx.beginPath(); ctx.moveTo(hx, padT); ctx.lineTo(hx, padT + plotH); ctx.stroke();
      ctx.restore();
      ctx.beginPath(); ctx.arc(hx, hy, 4, 0, Math.PI * 2); ctx.fillStyle = "#fff"; ctx.fill();
      $("chartHoverReadout").textContent = `Bar #${hoverIdx + 1}: ${fmtINR(closes[hoverIdx])} (EMA9 ${fmtINR(ema9[hoverIdx])})`;
    } else {
      $("chartHoverReadout").textContent = `LTP ${fmtINR(closes[closes.length - 1])} · Hover chart to inspect`;
    }

    // Store geometry for hover listener
    canvas._chartMeta = { padL, plotW, count: closes.length };
  }

  $("symbolChart").addEventListener("mousemove", (e) => {
    const c = $("symbolChart");
    if (!c._chartMeta) return;
    const rect = c.getBoundingClientRect();
    const x = e.clientX - rect.left;
    const ratio = (x - c._chartMeta.padL) / Math.max(c._chartMeta.plotW, 1);
    hoverIdx = Math.max(0, Math.min(c._chartMeta.count - 1, Math.round(ratio * (c._chartMeta.count - 1))));
    drawSymbolChart();
  });
  $("symbolChart").addEventListener("mouseleave", () => { hoverIdx = null; drawSymbolChart(); });
  ["ovLevels", "ovEma9", "ovEma21", "ovVwap", "ovBb"].forEach((id) => {
    $(id).addEventListener("change", drawSymbolChart);
  });

  // ── Events, Cycles, Orders, History & Setup ───────────────
  function renderEvents(containerId, events) {
    const el = $(containerId);
    if (!el) return;
    if (!events?.length) {
      el.innerHTML = `<div class="muted" style="font-size:12px;">No events logged yet.</div>`;
      return;
    }
    el.innerHTML = events.map((ev) => {
      const cls = ev.level === "TRADE" ? "pos" : ev.level === "WARN" || ev.level === "ERROR" ? "neg" : "info";
      const t = (ev.created_at || "").slice(11, 19);
      return `<div class="event-item">
        <div class="event-head">
          <span><strong class="${cls}">${escapeHtml(ev.category)}</strong>${ev.symbol ? ` · ${escapeHtml(ev.symbol)}` : ""}</span>
          <span class="mono">${t}</span>
        </div>
        <div>${escapeHtml(ev.message)}</div>
      </div>`;
    }).join("");
  }

  function renderCyclesAndOrders() {
    $("cyclesTbody").innerHTML = (snapshot.cycles || []).map((c) => `
      <tr>
        <td class="sym-name">${escapeHtml(c.symbol)}</td>
        <td><span class="badge ${c.status === "COMPLETED" ? "b-HOLDING" : "b-DOWNRUN_WAITING"}">${c.status}</span></td>
        <td class="mono">${c.entry_price ? fmtINR(c.entry_price) : "—"}</td>
        <td class="mono">${c.peak_price ? fmtINR(c.peak_price) : "—"}</td>
        <td class="mono">${fmtINR(c.sold_price)} (${c.sold_qty})</td>
        <td class="mono info">${fmtINR(c.proceeds_capital)}</td>
        <td class="mono">${c.trough_price ? fmtINR(c.trough_price) : "—"}</td>
        <td class="mono">${c.rebuy_price ? `${fmtINR(c.rebuy_price)} (${c.rebuy_qty})` : "Waiting…"}</td>
        <td class="mono ${c.extra_shares > 0 ? "pos" : ""}">${c.status === "COMPLETED" ? `${c.extra_shares >= 0 ? "+" : ""}${c.extra_shares}` : "—"}</td>
        <td class="mono ${c.cycle_pnl >= 0 ? "pos" : "neg"}">${fmtINR(c.cycle_pnl)}</td>
      </tr>
    `).join("") || `<tr><td colspan="10" style="text-align:center;color:var(--text-dim);padding:20px;">No compounding cycles yet.</td></tr>`;

    $("ordersTbody").innerHTML = (snapshot.orders || []).map((o) => `
      <tr>
        <td class="mono" style="font-size:11px;">${(o.created_at || "").slice(11, 19)}</td>
        <td><span class="badge b-src">${o.mode}</span></td>
        <td class="sym-name">${escapeHtml(o.symbol)}</td>
        <td><span class="badge b-${o.side}">${o.side}</span></td>
        <td class="mono">${o.quantity}</td>
        <td class="mono">${fmtINR(o.price)}</td>
        <td class="mono">${fmtINR(o.charges)}</td>
        <td class="mono">${fmtINR(o.net_value)}</td>
        <td style="font-size:11px;color:var(--text-muted);max-width:260px;">${escapeHtml(o.trigger_reason)}</td>
      </tr>
    `).join("") || `<tr><td colspan="9" style="text-align:center;color:var(--text-dim);padding:20px;">No orders executed yet.</td></tr>`;
  }

  function renderRuleHistory() {
    $("ruleHistoryList").innerHTML = (snapshot.rule_history || []).map((h) => `
      <div class="event-item">
        <div class="event-head"><span class="pos">APPLIED</span><span class="mono">${(h.created_at || "").slice(0, 19).replace("T", " ")}</span></div>
        <div style="font-weight:600;margin-bottom:2px;">"${escapeHtml(h.raw_text)}"</div>
        <div style="color:var(--text-muted);font-size:11.5px;">${escapeHtml(h.summary)}</div>
      </div>
    `).join("") || `<div class="muted" style="font-size:12px;">Type a rule in plain English above to customize your bot.</div>`;
  }

  function renderGrowwStatus() {
    const st = snapshot.groww_status || {};
    const tg = snapshot.telegram_status || {};
    const items = [
      { label: "growwapi Python SDK Installed", ok: st.sdk_installed, hint: st.sdk_installed ? "Ready" : "Run: pip install growwapi pyotp" },
      { label: "Groww Access Token / API Key + TOTP", ok: st.access_token_set || (st.api_key_set && (st.api_secret_set || st.totp_secret_set)), hint: "Expires daily at 06:00 AM IST" },
      { label: "Static IP Registered (SEBI April 2026)", ok: st.static_ip_registered, hint: "Set GROWW_STATIC_IP_REGISTERED=true after whitelisting" },
      { label: "Live API Connection Active", ok: st.connected, hint: st.connected ? "Connected" : "Inactive (running Paper Sim safely)" },
      { label: "GrowwFeed WebSocket Stream", ok: st.feed_active, hint: st.feed_active ? `${st.feed_subscribed_count} symbols · last ${st.feed_last_tick_at || "waiting"}` : (st.feed_error || "Inactive (uses Paper ticks)") },
      { label: "Telegram Mobile Approval Alerts", ok: tg.configured, hint: tg.configured ? `Polling ${tg.polling ? "ON" : "OFF"} · Sent ${tg.sent_count}` : "Add TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID in .env" },
    ];
    $("growwChecklist").innerHTML = items.map((it) => `
      <div class="check-item">
        <div><div style="font-weight:600;">${escapeHtml(it.label)}</div><div class="field-hint">${escapeHtml(it.hint)}</div></div>
        <span class="badge ${it.ok ? "b-HOLDING" : "b-IDLE_CASH"}">${it.ok ? "OK" : "PENDING"}</span>
      </div>
    `).join("");
    $("chkBypassMorning").checked = !!snapshot.bypass_morning_window_in_paper;
  }

  // ── Rules Form & Natural Language ─────────────────────────
  const RULE_FIELDS = [
    "profit_arm_pct", "trail_exit_drop_pct", "sell_if_below_profit_arm", "rebound_buy_pct",
    "dip_arm_pct", "dip_rebound_buy_pct", "dip_window_start", "dip_window_end",
    "enable_morning_open_dip_sell", "morning_open_dip_sell_pct", "morning_rebuy_rebound_pct",
    "morning_rebuy_inr_discount", "morning_rebuy_min_discount_pct", "morning_rebuy_charge_safe",
    "morning_selloff_window_start", "morning_selloff_window_end",
    "dip_reference", "allow_dip_add_on_holding", "emergency_sl_pct",
    "require_manual_approval", "require_same_day_move", "apply_same_day_to_emergency_sl",
    "base_order_capital", "max_capital_per_stock",
    "min_conviction_to_buy", "max_open_positions",
    "max_daily_orders", "limit_protection_pct",
    "require_lower_than_sell", "require_net_profit_rebuy", "use_conviction_sizing",
    "morning_window_only", "require_indicator_confirm_dip", "require_indicator_confirm_rebuy",
    "include_delivery_charges", "enable_dynamic_scanner",
  ];

  function populateRulesForm(r) {
    RULE_FIELDS.forEach((k) => {
      const el = $(`r_${k}`);
      if (!el) return;
      if (el.type === "checkbox") el.checked = !!r[k];
      else el.value = r[k];
      const lbl = $(`lbl_${k}`);
      if (lbl) lbl.textContent = `${r[k]}%`;
    });
  }

  RULE_FIELDS.forEach((k) => {
    const el = $(`r_${k}`);
    if (el) el.addEventListener("input", () => { rulesFormDirty = true; });
  });

  $("btnSaveRulesForm").onclick = async () => {
    const patch = {};
    RULE_FIELDS.forEach((k) => {
      const el = $(`r_${k}`);
      if (!el) return;
      if (el.type === "checkbox") patch[k] = el.checked;
      else if (el.type === "number") patch[k] = parseFloat(el.value);
      else patch[k] = el.value;
    });
    if (Object.values(patch).some((v) => typeof v === "number" && !Number.isFinite(v))) {
      return toast("Rule values must be valid numbers.", true);
    }
    try {
      await api("/api/rules", { method: "POST", body: JSON.stringify({ patch }) });
      rulesFormDirty = false;
      toast("Strategy rules saved & live.");
    } catch (e) {
      if (/confirm/i.test(e.message) && window.confirm(`${e.message}\n\nApply safety-weakening change?`)) {
        try {
          await api("/api/rules", { method: "POST", body: JSON.stringify({ patch, confirm_weakening: true }) });
          rulesFormDirty = false;
          toast("Strategy rules saved & live.");
        } catch (e2) { toast(e2.message, true); }
      } else toast(e.message, true);
    }
  };

  async function submitNaturalRule(applyNow, confirmWeakening = false) {
    const text = $("nlRuleInput").value.trim();
    if (!text) return;
    try {
      const res = await api("/api/rules/parse", { method: "POST", body: JSON.stringify({ text, apply_now: applyNow, confirm_weakening: confirmWeakening }) });
      const box = $("rulePreviewBox");
      box.style.display = "flex";
      box.className = "rule-preview" + (res.understood ? "" : " error");
      box.innerHTML = `<div><strong>${res.applied ? "Rule Applied:" : "Preview:"}</strong> ${escapeHtml(res.summary)}</div>` +
        (!res.applied && res.understood
          ? `<button class="btn btn-primary btn-sm" id="btnConfirmParsed">Confirm Apply${res.weakening ? " (safety-weakening)" : ""}</button>`
          : `<button class="btn btn-sm" id="btnDismissPreview">Dismiss</button>`);
      if ($("btnConfirmParsed")) $("btnConfirmParsed").onclick = () => {
        if (res.weakening && !window.confirm("This weakens a safety rule. Apply anyway?")) return;
        submitNaturalRule(true, !!res.weakening);
      };
      if ($("btnDismissPreview")) $("btnDismissPreview").onclick = () => { box.style.display = "none"; };
      if (res.applied) {
        $("nlRuleInput").value = "";
        rulesFormDirty = false;
        toast("Custom rule applied!");
      }
    } catch (e) { toast(e.message, true); }
  }

  $("btnPreviewRule").onclick = () => submitNaturalRule(false);
  $("btnApplyRule").onclick = () => submitNaturalRule(false); // always preview first
  $("nlRuleInput").addEventListener("keydown", (e) => { if (e.key === "Enter") submitNaturalRule(false); });
  document.querySelectorAll(".chip-btn[data-rule]").forEach((btn) => {
    btn.onclick = () => { $("nlRuleInput").value = btn.dataset.rule; submitNaturalRule(false); };
  });

  // ── Navigation & Controls ─────────────────────────────────
  document.querySelectorAll(".nav-tab").forEach((tab) => { tab.onclick = () => switchTab(tab.dataset.tab); });
  $("btnJumpLedger").onclick = () => switchTab("ledger");

  document.querySelectorAll(".seg-btn[data-view]").forEach((btn) => {
    btn.onclick = () => {
      viewMode = btn.dataset.view;
      document.querySelectorAll(".seg-btn[data-view]").forEach((b) => b.classList.toggle("active", b === btn));
      renderStockSections();
    };
  });

  $("stockSearch").addEventListener("input", (e) => {
    searchQuery = e.target.value.trim();
    renderStateCounts();
    renderStockSections();
  });

  document.querySelectorAll(".pipe-node").forEach((node) => {
    node.onclick = () => {
      const target = node.dataset.stateFilter;
      stateFilter = stateFilter === target ? null : target;
      document.querySelectorAll(".pipe-node").forEach((n) => n.classList.toggle("selected", n.dataset.stateFilter === stateFilter));
      renderStateCounts();
      renderStockSections();
    };
  });

  $("btnClearStateFilter").onclick = () => {
    stateFilter = null;
    searchQuery = "";
    $("stockSearch").value = "";
    document.querySelectorAll(".pipe-node").forEach((n) => n.classList.remove("selected"));
    renderStateCounts();
    renderStockSections();
  };

  $("btnAutoTick").onclick = () => api("/api/control", { method: "POST", body: JSON.stringify({ auto_tick: !snapshot?.auto_tick }) });
  $("btnPauseBot").onclick = () => api("/api/control", { method: "POST", body: JSON.stringify({ paused: !snapshot?.paused }) });
  $("btnKillSwitch").onclick = () => api("/api/control", { method: "POST", body: JSON.stringify({ kill_switch: !snapshot?.kill_switch }) });
  $("btnTheme").onclick = () => {
    const isLight = document.body.classList.toggle("light");
    $("btnTheme").textContent = isLight ? "☾ Dark" : "☀ Light";
    drawSymbolChart();
  };
  $("btnStepOnce").onclick = () => api("/api/simulator/step", { method: "POST" });

  const doScan = async () => {
    await api("/api/scanner/refresh", { method: "POST" });
    toast("Dynamic NSE scanner refreshed.");
  };
  $("btnRefreshScanner").onclick = doScan;
  $("btnRefreshScanner2").onclick = doScan;

  // Add Stock Drawer
  const openAddDrawer = (source = "WATCHLIST") => {
    $("addSource").value = source;
    $("addStockBar").style.display = "block";
    $("addSym").focus();
  };
  $("btnToggleAddModal").onclick = () => {
    const open = $("addStockBar").style.display !== "none";
    $("addStockBar").style.display = open ? "none" : "block";
  };
  $("btnCloseAddStock").onclick = () => { $("addStockBar").style.display = "none"; };
  $("btnQuickAddWatch").onclick = () => openAddDrawer("WATCHLIST");

  $("btnSubmitAddStock").onclick = async () => {
    const sym = $("addSym").value.trim().toUpperCase();
    if (!sym) return toast("Enter an NSE symbol.", true);
    const price = parseFloat($("addPrice").value || "1000");
    const qty = parseInt($("addQty").value || "0", 10);
    const entry = $("addEntry").value ? parseFloat($("addEntry").value) : (qty > 0 ? price : null);
    const bought_date = $("addBoughtDate").value || null;
    try {
      await api("/api/symbols", {
        method: "POST",
        body: JSON.stringify({
          symbol: sym,
          source: $("addSource").value,
          sector: $("addSector").value.trim() || "Equity",
          price,
          quantity: qty,
          avg_entry_price: entry,
          bought_date,
        }),
      });
      selectedSymbol = sym;
      $("addSym").value = "";
      $("addStockBar").style.display = "none";
      toast(`Added ${sym}.`);
    } catch (e) { toast(e.message, true); }
  };

  // Inspector actions
  $("btnInspSell").onclick = async () => {
    if (!selectedSymbol) return;
    const s = snapshot?.symbols.find((x) => x.symbol === selectedSymbol);
    if (!window.confirm(`[${snapshot?.mode}] Sell ALL ${s?.quantity} ${selectedSymbol} @ ${fmtINR(s?.ltp)}?`)) return;
    try { toast((await api(`/api/symbols/${selectedSymbol}/sell`, { method: "POST" })).message); }
    catch (e) { toast(e.message, true); }
  };
  $("btnInspRearm").onclick = async () => {
    if (!selectedSymbol) return;
    try { toast((await api(`/api/symbols/${selectedSymbol}/rearm`, { method: "POST" })).message); }
    catch (e) { toast(e.message, true); }
  };
  $("btnInspDelete").onclick = async () => {
    if (!selectedSymbol) return;
    if (!window.confirm(`Remove ${selectedSymbol} from tracking? Pending approvals will be cancelled.`)) return;
    await api(`/api/symbols/${selectedSymbol}`, { method: "DELETE" });
    toast(`Removed ${selectedSymbol}.`);
    selectedSymbol = null;
  };

  document.querySelectorAll("[data-scenario]").forEach((btn) => {
    btn.onclick = async () => {
      if (!selectedSymbol) return;
      try {
        await api("/api/simulator/scenario", {
          method: "POST",
          body: JSON.stringify({ symbol: selectedSymbol, scenario: btn.dataset.scenario }),
        });
        toast(`Scenario started on ${selectedSymbol}`);
      } catch (e) { toast(e.message, true); }
    };
  });

  // Backtester
  $("btnRunBacktest").onclick = async () => {
    try {
      const res = await api("/api/backtest", {
        method: "POST",
        body: JSON.stringify({
          symbol: $("btSymbol").value.trim() || "RELIANCE",
          data_source: $("btSource").value,
          interval_minutes: parseInt($("btInterval").value || "5", 10),
          days: parseInt($("btDays").value || "5", 10),
          initial_capital: parseFloat($("btCap").value || "100000"),
          start_price: parseFloat($("btPrice").value || "1240"),
          regime: $("btRegime").value,
          steps: parseInt($("btSteps").value || "240", 10),
          seed: parseInt($("btSeed").value || "7", 10),
        }),
      });
      $("btResults").style.display = "block";
      $("btKpis").innerHTML = [
        { l: "Strategy Return", v: fmtPct(res.return_pct), c: res.return_pct >= 0 ? "pos" : "neg", s: `Final: ${fmtINR(res.final_equity)}` },
        { l: "Buy & Hold Return", v: fmtPct(res.buy_hold_return_pct), c: res.buy_hold_return_pct >= 0 ? "pos" : "neg", s: `Alpha: ${fmtPct(res.return_pct - res.buy_hold_return_pct)}` },
        { l: "Cycles Completed", v: res.cycles_completed, c: "info", s: `Extra shares: +${res.extra_shares_compounded}` },
        { l: "Max Drawdown", v: `${res.max_drawdown_pct.toFixed(2)}%`, c: "warn", s: `Win rate: ${res.win_rate_pct}%` },
        { l: "Data & Charges", v: fmtINR(res.total_charges), c: "", s: `${res.data_source} · ${res.bars_count || res.total_trades} bars` },
      ].map((k) => `<div class="kpi-card"><div class="kpi-label">${k.l}</div><div class="kpi-value ${k.c}">${k.v}</div><div class="kpi-sub">${k.s}</div></div>`).join("");

      $("btTradesTbody").innerHTML = res.trades.map((t) => `
        <tr>
          <td class="mono">${t.t}</td>
          <td><span class="badge b-${escapeHtml(t.side)}">${escapeHtml(t.side)}</span></td>
          <td class="mono">${fmtINR(t.price)}</td>
          <td class="mono">${t.qty}</td>
          <td class="mono ${t.extra_shares > 0 ? "pos" : ""}">${t.side === "REBUY" ? `+${t.extra_shares}` : "—"}</td>
        </tr>
      `).join("") || `<tr><td colspan="5" style="text-align:center;color:var(--text-dim);">No trades triggered.</td></tr>`;

      drawBacktestChart(res.equity_curve);
      toast("Backtest completed.");
    } catch (e) { toast(e.message, true); }
  };

  function drawBacktestChart(curve) {
    const canvas = $("btChart");
    if (!canvas || !curve?.length) return;
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.parentElement.getBoundingClientRect();
    canvas.width = rect.width * dpr;
    canvas.height = rect.height * dpr;
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    const W = rect.width, H = rect.height;
    ctx.clearRect(0, 0, W, H);
    const eqs = curve.map((c) => c.equity);
    const minE = Math.min(...eqs) * 0.99;
    const maxE = Math.max(...eqs) * 1.01;
    const xAt = (i) => 12 + (i / Math.max(eqs.length - 1, 1)) * (W - 24);
    const yAt = (e) => 16 + ((maxE - e) / Math.max(maxE - minE, 1)) * (H - 32);
    ctx.beginPath();
    eqs.forEach((e, i) => (i === 0 ? ctx.moveTo(xAt(i), yAt(e)) : ctx.lineTo(xAt(i), yAt(e))));
    ctx.strokeStyle = "#00d09c";
    ctx.lineWidth = 2;
    ctx.stroke();
    ctx.font = "600 10.5px ui-monospace, SFMono-Regular, Menlo, monospace";
    ctx.fillStyle = "#98a6b5";
    ctx.fillText(`Peak ${fmtINR(Math.max(...eqs))}`, 14, 14);
    ctx.fillText(`End ${fmtINR(eqs[eqs.length - 1])}`, W - 140, 14);
  }

  // Groww & Telegram Setup
  const showSetupMsg = (msg, ok = true) => {
    const box = $("growwTestResult");
    box.style.display = "block";
    box.className = "rule-preview" + (ok ? "" : " error");
    box.textContent = msg;
  };
  $("btnTestGroww").onclick = async () => {
    const r = await api("/api/groww/test-connection", { method: "POST" });
    showSetupMsg(r.message, r.ok);
  };
  $("btnSyncHoldings").onclick = async () => {
    try {
      const prev = await api("/api/groww/sync-holdings", { method: "POST", body: JSON.stringify({ confirm: false }) });
      showSetupMsg(prev.message, true);
      if (!window.confirm(`${prev.message}\n\nApply this sync?`)) return;
      const r = await api("/api/groww/sync-holdings", { method: "POST", body: JSON.stringify({ confirm: true }) });
      showSetupMsg(r.message, true); toast(r.message);
    } catch (e) { showSetupMsg(e.message, false); }
  };
  $("btnStartFeed").onclick = async () => {
    try { const r = await api("/api/groww/feed/start", { method: "POST" }); showSetupMsg(r.message, true); toast(r.message); }
    catch (e) { showSetupMsg(e.message, false); }
  };
  $("btnStopFeed").onclick = async () => {
    await api("/api/groww/feed/stop", { method: "POST" });
    showSetupMsg("GrowwFeed WebSocket stopped.", true);
  };
  $("btnTestTelegram").onclick = async () => {
    try { const r = await api("/api/telegram/test", { method: "POST" }); showSetupMsg(r.message, true); toast(r.message); }
    catch (e) { showSetupMsg(e.message, false); }
  };
  $("btnModePaper").onclick = () => api("/api/control", { method: "POST", body: JSON.stringify({ mode: "PAPER" }) }).then(() => toast("Mode set to PAPER SIM."));
  $("btnModeLive").onclick = async () => {
    if (!window.confirm("Switch to LIVE Groww mode? Real orders can be placed after your approval.")) return;
    try { await api("/api/control", { method: "POST", body: JSON.stringify({ mode: "LIVE", confirm_live: true }) }); toast("Switched to LIVE Groww mode!"); }
    catch (e) { toast(e.message, true); }
  };
  $("btnResetCash").onclick = () => api("/api/control", { method: "POST", body: JSON.stringify({ reset_paper_cash: 500000 }) }).then(() => toast("Paper cash reset to ₹5,00,000."));
  $("chkBypassMorning").onchange = (e) => api("/api/control", { method: "POST", body: JSON.stringify({ bypass_morning_window_in_paper: e.target.checked }) });
  $("btnCopyEnv").onclick = () => {
    navigator.clipboard?.writeText($("envSnippet").textContent);
    toast(".env template copied to clipboard.");
  };

  window.addEventListener("resize", () => drawSymbolChart());
  connectWS();
})();
