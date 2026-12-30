(() => {
  const $ = (id) => document.getElementById(id);

  let snapshot = null;
  let selectedSymbol = null;
  let activeSource = "ALL";
  let stateFilter = null;
  let ws = null;
  let chartPayload = null;
  let rulesFormDirty = false;
  let toastTimer = null;

  const fmtINR = (v) => {
    const n = Number(v || 0);
    return "₹" + n.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  };

  const fmtPct = (v) => {
    const n = Number(v || 0);
    return `${n >= 0 ? "+" : ""}${n.toFixed(2)}%`;
  };

  const toast = (msg, isError = false) => {
    const el = $("toast");
    el.textContent = msg;
    el.style.borderColor = isError ? "rgba(239,68,68,0.5)" : "rgba(0,208,156,0.45)";
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 3200);
  };

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `Request failed (${res.status})`);
    return data;
  }

  // ── WebSocket Live Connection ─────────────────────────────
  function connectWS() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws/live`);
    ws.onopen = () => {
      $("wsText").textContent = "Live Feed";
      $("wsChip").classList.add("live-paper");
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
      $("wsChip").classList.remove("live-paper");
      setTimeout(connectWS, 1500);
    };
  }

  async function refreshChart(symbol) {
    if (!symbol) return;
    try {
      chartPayload = await api(`/api/symbol/${encodeURIComponent(symbol)}/chart`);
      drawSymbolChart();
    } catch (_) {}
  }

  // ── Rendering ─────────────────────────────────────────────
  function renderAll() {
    if (!snapshot) return;

    // Header status
    $("clockChip").textContent = snapshot.timestamp_ist;
    const r = snapshot.rules;
    const winEl = $("windowChip");
    winEl.textContent = snapshot.in_morning_window
      ? `Morning Window OPEN (${r.morning_start}–${r.morning_end})`
      : `Window ${r.morning_start}–${r.morning_end} IST`;
    winEl.classList.toggle("window-on", snapshot.in_morning_window);

    const modeChip = $("modeChip");
    modeChip.className = "status-chip " + (snapshot.mode === "LIVE" ? "live-real" : "live-paper");
    $("modeText").textContent = snapshot.mode === "LIVE" ? "LIVE GROWW" : "PAPER SIM";

    $("btnAutoTick").textContent = snapshot.auto_tick ? "⏸ Pause Ticks" : "▶ Play Ticks";
    $("btnPauseBot").textContent = snapshot.paused ? "▶ Resume Bot" : "Pause Bot";
    $("btnKillSwitch").textContent = snapshot.kill_switch ? "Clear Kill Switch" : "Kill Switch";

    // KPIs
    const p = snapshot.portfolio;
    $("kpiEquity").textContent = fmtINR(p.total_equity);
    $("kpiCashSub").textContent = `Cash: ${fmtINR(p.cash_available)} • Invested: ${fmtINR(p.invested_value)}`;
    const rz = $("kpiRealized");
    rz.textContent = fmtINR(p.realized_pnl);
    rz.className = "kpi-value " + (p.realized_pnl >= 0 ? "pos" : "neg");
    $("kpiUnrealizedSub").innerHTML = `Unrealized: <span class="mono ${p.unrealized_pnl >= 0 ? "pos" : "neg"}">${fmtINR(p.unrealized_pnl)}</span>`;
    $("kpiCycles").textContent = p.cycles_completed;
    $("kpiExtraShares").textContent = `Extra shares gained: ${p.extra_shares_gained >= 0 ? "+" : ""}${p.extra_shares_gained}`;
    $("kpiPool").textContent = fmtINR(p.pending_rebuy_pool);
    $("kpiOrders").textContent = `${snapshot.daily_orders_count} / ${r.max_daily_orders}`;
    $("kpiRuleSummary").textContent = `${r.require_same_day_move ? "Same-Day" : "Multi-Day"} • ${r.require_manual_approval ? "Approval ON" : "Auto Exec"}`;

    // State counts
    Object.entries(snapshot.state_counts).forEach(([k, v]) => {
      const el = $(`cnt${k}`);
      if (el) el.textContent = v;
    });

    // Ensure valid selected symbol
    if (!selectedSymbol || !snapshot.symbols.some((s) => s.symbol === selectedSymbol)) {
      const preferred = snapshot.symbols.find((s) => s.state === "UPRUN_TRAILING")
        || snapshot.symbols.find((s) => s.state === "DOWNRUN_WAITING")
        || snapshot.symbols[0];
      selectedSymbol = preferred ? preferred.symbol : null;
    }

    renderApprovals();
    renderStocksTable();
    renderInspector();
    renderEvents("miniEventFeed", snapshot.events.slice(0, 12));
    renderEvents("fullEventFeed", snapshot.events);
    renderCyclesAndOrders();
    renderRuleHistory();
    renderGrowwStatus();
    if (!rulesFormDirty) populateRulesForm(r);
    drawSymbolChart();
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
            <span class="badge b-${a.side}">${a.side}</span>
            <strong>${a.symbol}</strong>
            <span class="badge b-src">${a.action_type.replaceAll("_", " ")}</span>
            <span class="mono">${a.quantity} sh @ ₹${Number(a.price).toFixed(2)} (Limit ₹${Number(a.limit_price).toFixed(2)})</span>
            <span class="mono" style="color:var(--text-muted);">Net ${fmtINR(a.net_value)} • Chg ₹${Number(a.charges).toFixed(2)}</span>
          </div>
          <div class="approval-card-reason">${a.reason}</div>
        </div>
        <div class="approval-card-actions">
          <button class="btn btn-sm btn-primary" data-approve="${a.id}">✓ Approve &amp; Execute</button>
          <button class="btn btn-sm btn-danger" data-reject="${a.id}">✕ Reject</button>
        </div>
      </div>
    `).join("");

    $("approvalList").querySelectorAll("[data-approve]").forEach((b) => {
      b.addEventListener("click", async () => {
        try {
          const r = await api(`/api/approvals/${b.dataset.approve}/approve`, { method: "POST" });
          toast(r.message);
        } catch (e) { toast(e.message, true); }
      });
    });
    $("approvalList").querySelectorAll("[data-reject]").forEach((b) => {
      b.addEventListener("click", async () => {
        try {
          const r = await api(`/api/approvals/${b.dataset.reject}/reject`, { method: "POST" });
          toast(r.message);
        } catch (e) { toast(e.message, true); }
      });
    });
  }

  function renderStocksTable() {
    const tbody = $("stocksTbody");
    const rows = snapshot.symbols.filter((s) => {
      if (activeSource !== "ALL" && s.source !== activeSource) return false;
      if (stateFilter && s.state !== stateFilter) return false;
      return true;
    });

    $("btnClearStateFilter").style.display = stateFilter ? "inline-flex" : "none";

    if (!rows.length) {
      tbody.innerHTML = `<tr><td colspan="7" style="text-align:center;color:var(--text-dim);padding:26px;">No stocks match this filter.</td></tr>`;
      return;
    }

    tbody.innerHTML = rows.map((s) => {
      const isSel = s.symbol === selectedSymbol ? "selected-row" : "";
      const conv = s.indicators?.conviction_score ?? 50;
      const mult = s.indicators?.sizing_multiplier ?? 1.0;

      let triggerText = "—";
      if (s.state === "HOLDING" && s.levels.arm_price) {
        const openNote = s.effective_rules.enable_morning_open_dip_sell && s.levels.open_dip_sell_price
          ? `Open-${s.effective_rules.morning_open_dip_sell_pct}% ₹${s.levels.open_dip_sell_price}`
          : (s.dip_buy_done ? "Dip add used" : `Dip -${s.effective_rules.dip_arm_pct ?? 4}% @ ₹${s.levels.dip_buy_price}`);
        triggerText = `<span class="warn mono">+${s.effective_rules.profit_arm_pct}% @ ₹${s.levels.arm_price}</span><div class="sym-meta mono">${openNote}</div>`;
      } else if (s.state === "DIP_TRAILING") {
        triggerText = `<span class="info mono">Trough ₹${s.dip_trough_price ?? s.ltp}</span><div class="sym-meta mono">Buy &gt; ₹${s.levels.dip_rebound_trigger_price ?? "—"} (09–10 AM)</div>`;
      } else if (s.state === "UPRUN_TRAILING" && s.levels.trail_exit_price) {
        const effExit = s.levels.effective_trail_exit_price ?? s.levels.trail_exit_price;
        const floorActive = s.effective_rules.sell_if_below_profit_arm && s.levels.arm_price && effExit === s.levels.arm_price;
        triggerText = `<span class="warn mono">Peak ₹${s.peak_price}</span><div class="sym-meta mono">Exit &lt; ₹${effExit}${floorActive ? " (+5% flr)" : ` (-${s.drop_from_peak_pct?.toFixed(2)}%)`}</div>`;
      } else if (s.state === "DOWNRUN_WAITING" && s.levels.rebuy_trigger_price) {
        const isSelloff = s.rebuy_mode === "MORNING_SELLOFF";
        const orText = isSelloff && s.levels.morning_rebuy_inr_price ? ` OR ≤₹${s.levels.morning_rebuy_inr_price}` : "";
        const blocked = !isSelloff && s.ltp >= s.sold_price ? ' <span class="neg">(≥sold)</span>' : "";
        triggerText = `<span class="info mono">${isSelloff ? "Open-Sell" : "Trough"} ₹${s.trough_price}</span><div class="sym-meta mono">Rebuy ₹${s.levels.rebuy_trigger_price}${orText}${blocked}</div>`;
      } else if (s.state === "IDLE_CASH" && s.levels.dip_buy_price) {
        triggerText = `<span class="mono">Arm -${s.effective_rules.dip_arm_pct ?? 4}% @ ₹${s.levels.dip_buy_price}</span><div class="sym-meta mono">${(-s.dip_from_ref_pct).toFixed(2)}% vs ${s.dip_ref_label || "anchor"}</div>`;
      }

      const relPct = s.quantity > 0 ? s.entry_pnl_pct : -s.dip_from_ref_pct;
      const relLabel = s.quantity > 0 ? "vs buy" : `vs ${s.dip_ref_label || "anchor"}`;

      const pnlCell = s.quantity > 0
        ? `<div class="mono ${s.unrealized_pnl >= 0 ? "pos" : "neg"}">${fmtINR(s.unrealized_pnl)}</div><div class="sym-meta mono">${fmtPct(s.entry_pnl_pct)} • ${s.cycles_completed} cyc</div>`
        : `<div class="mono">${fmtINR(s.realized_pnl)}</div><div class="sym-meta mono">${s.cycles_completed} cyc • +${s.extra_shares_gained} sh</div>`;

      const dayAgeTag = s.quantity > 0
        ? (s.is_same_day
            ? `<span class="badge b-HOLDING" style="font-size:9px;padding:1px 5px;">Today</span>`
            : `<span class="badge b-STOPPED_COOLDOWN" style="font-size:9px;padding:1px 5px;">${s.days_since_buy}d &gt;1d</span>`)
        : "";
      const pendTag = s.has_pending_approval
        ? `<span class="badge b-UPRUN_TRAILING" style="font-size:9px;padding:1px 5px;">APPROVE</span>`
        : "";

      return `<tr class="${isSel}" data-sym="${s.symbol}">
        <td>
          <div class="sym-name">${s.symbol} ${pendTag}</div>
          <div class="sym-meta"><span class="badge b-src">${s.source}</span>${dayAgeTag}</div>
        </td>
        <td><span class="badge b-${s.state}">${s.state.replace("_", " ")}</span></td>
        <td>
          <div class="mono" style="font-weight:700;">₹${s.ltp.toFixed(2)}</div>
          <div class="sym-meta mono ${relPct >= 0 ? "pos" : "neg"}">${fmtPct(relPct)} ${relLabel}</div>
        </td>
        <td class="mono">
          ${s.quantity > 0 ? `<div>${s.quantity} sh</div><div class="sym-meta">@ ₹${s.avg_entry_price?.toFixed(2)}</div>` : (s.state === "DOWNRUN_WAITING" ? `<div class="info">Pool</div><div class="sym-meta">₹${Math.round(s.proceeds_capital).toLocaleString("en-IN")}</div>` : `<div class="sym-meta">Ref ₹${s.reference_price?.toFixed(2)}</div>`)}
        </td>
        <td>${triggerText}</td>
        <td>
          <div class="conviction-bar">
            <div class="conviction-track"><div class="conviction-fill" style="width:${conv}%;"></div></div>
            <span class="mono" style="font-size:11px;">${conv}</span>
          </div>
          <div class="sym-meta mono">${mult.toFixed(2)}x size</div>
        </td>
        <td>${pnlCell}</td>
      </tr>`;
    }).join("");

    tbody.querySelectorAll("tr[data-sym]").forEach((tr) => {
      tr.addEventListener("click", () => {
        selectedSymbol = tr.dataset.sym;
        renderStocksTable();
        renderInspector();
        refreshChart(selectedSymbol);
      });
    });
  }

  function renderInspector() {
    const s = snapshot.symbols.find((x) => x.symbol === selectedSymbol);
    if (!s) return;

    $("inspTitle").textContent = `${s.symbol} — ${s.state.replace("_", " ")}`;
    const subPct = s.quantity > 0 ? `${fmtPct(s.entry_pnl_pct)} vs bought` : `${fmtPct(-s.dip_from_ref_pct)} vs ${s.dip_ref_label || "anchor"}`;
    $("inspSubtitle").textContent = `${s.source} • ${s.exchange} CNC • LTP ₹${s.ltp.toFixed(2)} (${subPct})`;

    const scBox = $("inspScenarioBanner");
    if (s.active_scenario) {
      scBox.style.display = "block";
      scBox.textContent = `Running Scenario: ${s.active_scenario}`;
    } else {
      scBox.style.display = "none";
    }

    $("btnInspSell").disabled = s.quantity <= 0;

    const lv = s.levels;
    const cells = [
      { k: "Bought Price / Ref", v: s.avg_entry_price && s.quantity > 0 ? `${fmtINR(s.avg_entry_price)} (${s.quantity} sh)` : `${fmtINR(s.reference_price)} (${s.dip_ref_label || "anchor"})` },
      { k: `+${s.effective_rules.profit_arm_pct}% Arm (vs Bought)`, v: lv.arm_price ? fmtINR(lv.arm_price) : "—" },
      { k: `-${s.effective_rules.dip_buy_pct}% Dip Buy (vs Bought)`, v: lv.dip_buy_price ? `${fmtINR(lv.dip_buy_price)}${s.dip_buy_done ? " (used)" : ""}` : "—" },
      { k: "Peak / Trail Exit (>2%)", v: s.peak_price ? `${fmtINR(s.peak_price)} → ${fmtINR(lv.trail_exit_price)}` : "—" },
      { k: "Sold / Re-buy Pool", v: s.sold_price ? `${fmtINR(s.sold_price)} (${fmtINR(s.proceeds_capital)})` : "—" },
      { k: "Trough / Re-buy / SL", v: s.trough_price && s.state === "DOWNRUN_WAITING" ? `${fmtINR(s.trough_price)} → ${fmtINR(lv.rebuy_trigger_price)}` : (lv.emergency_sl_price && s.quantity > 0 ? `SL ${fmtINR(lv.emergency_sl_price)}` : "—") },
    ];
    $("inspLevels").innerHTML = cells.map((c) => `<div class="level-cell"><div class="k">${c.k}</div><div class="v">${c.v}</div></div>`).join("");

    const ind = s.indicators || {};
    const chips = [
      `Score ${ind.conviction_score ?? 50}/100 (${(ind.sizing_multiplier ?? 1).toFixed(2)}x)`,
      `EMA9/21 ${ind.ema9 ?? "-"}/${ind.ema21 ?? "-"}`,
      `ST ${ind.supertrend ?? "-"}`,
      `RSI ${ind.rsi ?? "-"}`,
      `MACD ${ind.macd?.histogram ?? 0}`,
      `VWAP ₹${ind.vwap ?? "-"}`,
      `Vol ${ind.volume_ratio ?? 1}x`,
      `${ind.breakout ?? "RANGE"}`,
    ];
    $("inspIndicators").innerHTML = chips.map((t) => `<span class="ind-chip">${t}</span>`).join("");
  }

  function drawSymbolChart() {
    const canvas = $("symbolChart");
    const sym = snapshot?.symbols?.find((x) => x.symbol === selectedSymbol);
    const closes = sym?.chart_closes || chartPayload?.candles?.map((c) => c.close) || [];
    if (!canvas || !sym || !closes.length) return;
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.parentElement.getBoundingClientRect();
    canvas.width = Math.max(200, rect.width) * dpr;
    canvas.height = Math.max(180, rect.height) * dpr;
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    const W = rect.width;
    const H = rect.height;
    ctx.clearRect(0, 0, W, H);

    // Gather reference horizontal lines (all anchored to BOUGHT price when holding)
    const hlines = [];
    if (sym.avg_entry_price && sym.quantity > 0) hlines.push({ y: sym.avg_entry_price, color: "#94a3b8", label: `Bought ${sym.avg_entry_price.toFixed(1)}`, dash: [3, 3] });
    if (sym.levels.arm_price && sym.state === "HOLDING") hlines.push({ y: sym.levels.arm_price, color: "#f59e0b", label: `+${sym.effective_rules.profit_arm_pct}% ${sym.levels.arm_price.toFixed(1)}`, dash: [5, 4] });
    if (sym.levels.dip_buy_price && sym.state === "HOLDING" && !sym.dip_buy_done) hlines.push({ y: sym.levels.dip_buy_price, color: "#38bdf8", label: `-${sym.effective_rules.dip_buy_pct}% ${sym.levels.dip_buy_price.toFixed(1)}`, dash: [5, 4] });
    if (sym.levels.emergency_sl_price && sym.state === "HOLDING") hlines.push({ y: sym.levels.emergency_sl_price, color: "#ef4444", label: `SL ${sym.levels.emergency_sl_price.toFixed(1)}`, dash: [2, 3] });
    if (sym.peak_price && sym.state === "UPRUN_TRAILING") hlines.push({ y: sym.peak_price, color: "#00d09c", label: `Peak ${sym.peak_price.toFixed(1)}`, dash: [4, 3] });
    if (sym.levels.arm_price && sym.state === "UPRUN_TRAILING" && sym.effective_rules.sell_if_below_profit_arm) hlines.push({ y: sym.levels.arm_price, color: "#f59e0b", label: `+${sym.effective_rules.profit_arm_pct}% Flr ${sym.levels.arm_price.toFixed(1)}`, dash: [4, 4] });
    if (sym.levels.trail_exit_price && sym.state === "UPRUN_TRAILING") {
      const eff = sym.levels.effective_trail_exit_price ?? sym.levels.trail_exit_price;
      hlines.push({ y: eff, color: "#ef4444", label: `Sell < ${eff.toFixed(1)}`, dash: [6, 3] });
    }
    if (sym.sold_price && sym.state === "DOWNRUN_WAITING") hlines.push({ y: sym.sold_price, color: "#ef4444", label: `Sold ${sym.sold_price.toFixed(1)}`, dash: [4, 3] });
    if (sym.levels.rebuy_trigger_price && sym.state === "DOWNRUN_WAITING") hlines.push({ y: sym.levels.rebuy_trigger_price, color: "#38bdf8", label: `Rebuy ${sym.levels.rebuy_trigger_price.toFixed(1)}`, dash: [5, 3] });
    if (sym.state === "IDLE_CASH" && sym.levels.dip_buy_price) hlines.push({ y: sym.levels.dip_buy_price, color: "#38bdf8", label: `Dip Buy ${sym.levels.dip_buy_price.toFixed(1)}`, dash: [5, 4] });

    const allPrices = closes.concat(hlines.map((l) => l.y));
    const minP = Math.min(...allPrices) * 0.996;
    const maxP = Math.max(...allPrices) * 1.004;
    const padL = 8, padR = 112, padT = 22, padB = 16;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const xAt = (i) => padL + (i / Math.max(closes.length - 1, 1)) * plotW;
    const yAt = (p) => padT + ((maxP - p) / Math.max(maxP - minP, 0.01)) * plotH;

    // Subtle horizontal guide lines
    ctx.strokeStyle = "rgba(148,163,184,0.12)";
    ctx.lineWidth = 1;
    for (let g = 0; g <= 3; g++) {
      const gy = padT + (plotH * g) / 3;
      ctx.beginPath();
      ctx.moveTo(padL, gy);
      ctx.lineTo(W - padR, gy);
      ctx.stroke();
    }

    // Price line + soft gradient fill
    const grad = ctx.createLinearGradient(0, padT, 0, padT + plotH);
    grad.addColorStop(0, "rgba(0, 208, 156, 0.22)");
    grad.addColorStop(1, "rgba(0, 208, 156, 0.0)");

    ctx.beginPath();
    closes.forEach((p, i) => {
      if (i === 0) ctx.moveTo(xAt(i), yAt(p));
      else ctx.lineTo(xAt(i), yAt(p));
    });
    ctx.strokeStyle = "#00d09c";
    ctx.lineWidth = 2;
    ctx.stroke();

    ctx.lineTo(xAt(closes.length - 1), padT + plotH);
    ctx.lineTo(xAt(0), padT + plotH);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    // Strategy threshold lines
    ctx.font = "600 9.5px ui-monospace, SFMono-Regular, Menlo, monospace";
    hlines.forEach((l) => {
      const ly = yAt(l.y);
      ctx.save();
      ctx.setLineDash(l.dash);
      ctx.strokeStyle = l.color;
      ctx.lineWidth = 1.25;
      ctx.beginPath();
      ctx.moveTo(padL, ly);
      ctx.lineTo(W - padR, ly);
      ctx.stroke();
      ctx.restore();
      ctx.fillStyle = l.color;
      ctx.fillText(l.label, W - padR + 6, Math.min(H - 6, Math.max(12, ly + 3)));
    });

    // Live LTP dot + clean top-left readout (never overlaps curve)
    const lastX = xAt(closes.length - 1);
    const lastY = yAt(closes[closes.length - 1]);
    ctx.beginPath();
    ctx.arc(lastX, lastY, 4, 0, Math.PI * 2);
    ctx.fillStyle = "#00d09c";
    ctx.fill();
    ctx.font = "700 11px ui-monospace, SFMono-Regular, Menlo, monospace";
    ctx.fillStyle = getComputedStyle(document.body).getPropertyValue("--text").trim() || "#eef2f6";
    ctx.fillText(`LTP ₹${closes[closes.length - 1].toFixed(2)}`, padL + 2, 13);
  }

  function renderEvents(containerId, events) {
    const el = $(containerId);
    if (!el) return;
    if (!events?.length) {
      el.innerHTML = `<div style="color:var(--text-dim);font-size:12px;">No events logged yet.</div>`;
      return;
    }
    el.innerHTML = events.map((ev) => {
      const cls = ev.level === "TRADE" ? "pos" : ev.level === "WARN" || ev.level === "ERROR" ? "neg" : "info";
      const t = (ev.created_at || "").slice(11, 19);
      return `<div class="event-item">
        <div class="event-head">
          <span><strong class="${cls}">${ev.category}</strong>${ev.symbol ? ` • ${ev.symbol}` : ""}</span>
          <span class="mono">${t}</span>
        </div>
        <div>${ev.message}</div>
      </div>`;
    }).join("");
  }

  function renderCyclesAndOrders() {
    $("cyclesTbody").innerHTML = (snapshot.cycles || []).map((c) => `
      <tr>
        <td class="sym-name">${c.symbol}</td>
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
        <td class="sym-name">${o.symbol}</td>
        <td><span class="badge b-${o.side}">${o.side}</span></td>
        <td class="mono">${o.quantity}</td>
        <td class="mono">₹${Number(o.price).toFixed(2)}</td>
        <td class="mono">₹${Number(o.charges).toFixed(2)}</td>
        <td class="mono">${fmtINR(o.net_value)}</td>
        <td style="font-size:11px;color:var(--text-muted);max-width:260px;">${o.trigger_reason}</td>
      </tr>
    `).join("") || `<tr><td colspan="9" style="text-align:center;color:var(--text-dim);padding:20px;">No orders executed yet.</td></tr>`;
  }

  function renderRuleHistory() {
    $("ruleHistoryList").innerHTML = (snapshot.rule_history || []).map((h) => `
      <div class="event-item">
        <div class="event-head"><span class="pos">APPLIED</span><span class="mono">${(h.created_at || "").slice(0, 19).replace("T", " ")}</span></div>
        <div style="font-weight:600;margin-bottom:2px;">"${h.raw_text}"</div>
        <div style="color:var(--text-muted);font-size:11.5px;">${h.summary}</div>
      </div>
    `).join("") || `<div style="color:var(--text-dim);font-size:12px;">Use the "Tell Bot a Rule" bar at the top to add custom rules in plain English.</div>`;
  }

  function renderGrowwStatus() {
    const st = snapshot.groww_status || {};
    const tg = snapshot.telegram_status || {};
    const items = [
      { label: "growwapi Python SDK Installed", ok: st.sdk_installed, hint: st.sdk_installed ? "Ready" : "Run: pip install growwapi pyotp" },
      { label: "Groww Access Token / API Key + TOTP", ok: st.access_token_set || (st.api_key_set && (st.api_secret_set || st.totp_secret_set)), hint: "Expires daily at 06:00 AM IST" },
      { label: "Static IP Registered (SEBI April 2026)", ok: st.static_ip_registered, hint: "Set GROWW_STATIC_IP_REGISTERED=true after whitelisting" },
      { label: "Live API Connection Active", ok: st.connected, hint: st.connected ? "Connected" : "Inactive (running Paper Sim safely)" },
      { label: "GrowwFeed WebSocket Stream", ok: st.feed_active, hint: st.feed_active ? `${st.feed_subscribed_count} symbols • last ${st.feed_last_tick_at || "waiting"}` : (st.feed_error || "Inactive (uses REST / Paper ticks)") },
      { label: "Telegram Mobile Approval Alerts", ok: tg.configured, hint: tg.configured ? `Polling ${tg.polling ? "ON" : "OFF"} • Sent ${tg.sent_count}` : "Add TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID in .env" },
    ];
    $("growwChecklist").innerHTML = items.map((it) => `
      <div class="check-item">
        <div><div style="font-weight:600;">${it.label}</div><div class="field-hint">${it.hint}</div></div>
        <span class="badge ${it.ok ? "b-HOLDING" : "b-IDLE_CASH"}">${it.ok ? "OK" : "PENDING"}</span>
      </div>
    `).join("");
    $("chkBypassMorning").checked = !!snapshot.bypass_morning_window_in_paper;
  }

  // ── Rules Form ────────────────────────────────────────────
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

  $("btnSaveRulesForm").addEventListener("click", async () => {
    const patch = {};
    RULE_FIELDS.forEach((k) => {
      const el = $(`r_${k}`);
      if (!el) return;
      if (el.type === "checkbox") patch[k] = el.checked;
      else if (el.type === "number") patch[k] = parseFloat(el.value);
      else patch[k] = el.value;
    });
    try {
      await api("/api/rules", { method: "POST", body: JSON.stringify(patch) });
      rulesFormDirty = false;
      toast("Strategy rules saved & applied live.");
    } catch (e) {
      toast(e.message, true);
    }
  });

  // ── Natural Language Rule Composer ────────────────────────
  async function submitNaturalRule(applyNow) {
    const text = $("nlRuleInput").value.trim();
    if (!text) return;
    try {
      const res = await api("/api/rules/parse", {
        method: "POST",
        body: JSON.stringify({ text, apply_now: applyNow }),
      });
      const box = $("rulePreviewBox");
      box.style.display = "flex";
      box.className = "rule-preview" + (res.understood ? "" : " error");
      box.innerHTML = `<div><strong>${applyNow && res.understood ? "Rule Applied:" : "Preview:"}</strong> ${res.summary}</div>` +
        (!applyNow && res.understood
          ? `<button class="btn btn-primary btn-sm" id="btnConfirmParsed">Confirm Apply</button>`
          : `<button class="btn btn-sm" id="btnDismissPreview">Dismiss</button>`);
      const cBtn = $("btnConfirmParsed");
      if (cBtn) cBtn.onclick = () => submitNaturalRule(true);
      const dBtn = $("btnDismissPreview");
      if (dBtn) dBtn.onclick = () => { box.style.display = "none"; };
      if (applyNow && res.understood) {
        $("nlRuleInput").value = "";
        rulesFormDirty = false;
        toast("Custom rule applied!");
      }
    } catch (e) {
      toast(e.message, true);
    }
  }

  $("btnPreviewRule").addEventListener("click", () => submitNaturalRule(false));
  $("btnApplyRule").addEventListener("click", () => submitNaturalRule(true));
  $("nlRuleInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") submitNaturalRule(false);
  });
  document.querySelectorAll(".chip-btn[data-rule]").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("nlRuleInput").value = btn.dataset.rule;
      submitNaturalRule(false);
    });
  });

  // ── Tabs & Filters ────────────────────────────────────────
  document.querySelectorAll(".nav-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".nav-tab").forEach((t) => t.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
      tab.classList.add("active");
      $(`tab-${tab.dataset.tab}`).classList.add("active");
      if (tab.dataset.tab === "overview") setTimeout(drawSymbolChart, 30);
    });
  });

  document.querySelectorAll("#sourceTabs .sub-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll("#sourceTabs .sub-tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeSource = btn.dataset.source;
      renderStocksTable();
    });
  });

  document.querySelectorAll(".pipe-node").forEach((node) => {
    node.addEventListener("click", () => {
      const target = node.dataset.stateFilter;
      stateFilter = stateFilter === target ? null : target;
      document.querySelectorAll(".pipe-node").forEach((n) => n.classList.toggle("selected", n.dataset.stateFilter === stateFilter));
      renderStocksTable();
    });
  });
  $("btnClearStateFilter").addEventListener("click", () => {
    stateFilter = null;
    document.querySelectorAll(".pipe-node").forEach((n) => n.classList.remove("selected"));
    renderStocksTable();
  });

  // ── Topbar Controls ───────────────────────────────────────
  $("btnAutoTick").addEventListener("click", () => api("/api/control", { method: "POST", body: JSON.stringify({ auto_tick: !snapshot?.auto_tick }) }));
  $("btnPauseBot").addEventListener("click", () => api("/api/control", { method: "POST", body: JSON.stringify({ paused: !snapshot?.paused }) }));
  $("btnKillSwitch").addEventListener("click", () => api("/api/control", { method: "POST", body: JSON.stringify({ kill_switch: !snapshot?.kill_switch }) }));
  $("btnTheme").addEventListener("click", () => {
    const isLight = document.body.classList.toggle("light");
    $("btnTheme").textContent = isLight ? "☾ Dark" : "☀ Light";
    drawSymbolChart();
  });
  $("btnStepOnce").addEventListener("click", () => api("/api/simulator/step", { method: "POST" }));
  $("btnRefreshScanner").addEventListener("click", async () => {
    await api("/api/scanner/refresh", { method: "POST" });
    toast("Dynamic NSE scanner refreshed.");
  });

  // ── Add / Manage Stocks ───────────────────────────────────
  $("btnToggleAddModal").addEventListener("click", () => {
    const el = $("addStockBar");
    el.style.display = el.style.display === "none" ? "block" : "none";
  });
  $("btnSubmitAddStock").addEventListener("click", async () => {
    const sym = $("addSym").value.trim().toUpperCase();
    if (!sym) return toast("Enter an NSE symbol.", true);
    const price = parseFloat($("addPrice").value || "1000");
    const qty = parseInt($("addQty").value || "0", 10);
    const entry = $("addEntry").value ? parseFloat($("addEntry").value) : (qty > 0 ? price : null);
    const bought_date = $("addBoughtDate").value || null;
    await api("/api/symbols", {
      method: "POST",
      body: JSON.stringify({ symbol: sym, source: $("addSource").value, price, quantity: qty, avg_entry_price: entry, bought_date }),
    });
    selectedSymbol = sym;
    $("addSym").value = "";
    $("addStockBar").style.display = "none";
    toast(`Added ${sym}.`);
  });

  $("btnInspSell").addEventListener("click", async () => {
    if (!selectedSymbol) return;
    try {
      const r = await api(`/api/symbols/${selectedSymbol}/sell`, { method: "POST" });
      toast(r.message);
    } catch (e) { toast(e.message, true); }
  });
  $("btnInspRearm").addEventListener("click", async () => {
    if (!selectedSymbol) return;
    const r = await api(`/api/symbols/${selectedSymbol}/rearm`, { method: "POST" });
    toast(r.message);
  });
  $("btnInspDelete").addEventListener("click", async () => {
    if (!selectedSymbol) return;
    await api(`/api/symbols/${selectedSymbol}`, { method: "DELETE" });
    toast(`Removed ${selectedSymbol}.`);
    selectedSymbol = null;
  });

  // ── Scenarios ─────────────────────────────────────────────
  document.querySelectorAll("[data-scenario]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!selectedSymbol) return;
      try {
        const res = await api("/api/simulator/scenario", {
          method: "POST",
          body: JSON.stringify({ symbol: selectedSymbol, scenario: btn.dataset.scenario }),
        });
        toast(`Scenario started on ${selectedSymbol}`);
        refreshChart(selectedSymbol);
      } catch (e) { toast(e.message, true); }
    });
  });

  // ── Backtester ────────────────────────────────────────────
  $("btnRunBacktest").addEventListener("click", async () => {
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
        { l: "Data & Charges", v: fmtINR(res.total_charges), c: "", s: `${res.data_source} • ${res.bars_count || res.total_trades} bars` },
      ].map((k) => `<div class="kpi-card"><div class="kpi-label">${k.l}</div><div class="kpi-value ${k.c}">${k.v}</div><div class="kpi-sub">${k.s}</div></div>`).join("");

      $("btTradesTbody").innerHTML = res.trades.map((t) => `
        <tr>
          <td class="mono">${t.t}</td>
          <td><span class="badge b-${t.side}">${t.side}</span></td>
          <td class="mono">₹${t.price.toFixed(2)}</td>
          <td class="mono">${t.qty}</td>
          <td class="mono ${t.extra_shares > 0 ? "pos" : ""}">${t.side === "REBUY" ? `+${t.extra_shares}` : "—"}</td>
        </tr>
      `).join("") || `<tr><td colspan="5" style="text-align:center;color:var(--text-dim);">No trades triggered.</td></tr>`;

      drawBacktestChart(res.equity_curve);
      toast("Backtest completed.");
    } catch (e) { toast(e.message, true); }
  });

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
    ctx.fillStyle = "#93a1b0";
    ctx.fillText(`Peak ${fmtINR(Math.max(...eqs))}`, 14, 14);
    ctx.fillText(`End ${fmtINR(eqs[eqs.length - 1])}`, W - 135, 14);
  }

  // ── Groww Setup Controls ──────────────────────────────────
  const showSetupMsg = (msg, ok = true) => {
    const box = $("growwTestResult");
    box.style.display = "block";
    box.className = "rule-preview" + (ok ? "" : " error");
    box.textContent = msg;
  };
  $("btnTestGroww").addEventListener("click", async () => {
    const r = await api("/api/groww/test-connection", { method: "POST" });
    showSetupMsg(r.message, r.ok);
  });
  $("btnSyncHoldings").addEventListener("click", async () => {
    try {
      const r = await api("/api/groww/sync-holdings", { method: "POST" });
      showSetupMsg(r.message, true);
      toast(r.message);
    } catch (e) { showSetupMsg(e.message, false); }
  });
  $("btnStartFeed").addEventListener("click", async () => {
    try {
      const r = await api("/api/groww/feed/start", { method: "POST" });
      showSetupMsg(r.message, true);
      toast(r.message);
    } catch (e) { showSetupMsg(e.message, false); }
  });
  $("btnStopFeed").addEventListener("click", async () => {
    const r = await api("/api/groww/feed/stop", { method: "POST" });
    showSetupMsg(r.message, true);
  });
  $("btnTestTelegram").addEventListener("click", async () => {
    try {
      const r = await api("/api/telegram/test", { method: "POST" });
      showSetupMsg(r.message, true);
      toast(r.message);
    } catch (e) { showSetupMsg(e.message, false); }
  });
  $("btnModePaper").addEventListener("click", () => api("/api/control", { method: "POST", body: JSON.stringify({ mode: "PAPER" }) }).then(() => toast("Mode set to PAPER SIM.")));
  $("btnModeLive").addEventListener("click", async () => {
    try {
      await api("/api/control", { method: "POST", body: JSON.stringify({ mode: "LIVE" }) });
      toast("Switched to LIVE Groww mode!");
    } catch (e) { toast(e.message, true); }
  });
  $("btnResetCash").addEventListener("click", () => api("/api/control", { method: "POST", body: JSON.stringify({ reset_paper_cash: 500000 }) }).then(() => toast("Paper cash reset to ₹5,00,000.")));
  $("chkBypassMorning").addEventListener("change", (e) => api("/api/control", { method: "POST", body: JSON.stringify({ bypass_morning_window_in_paper: e.target.checked }) }));
  $("btnCopyEnv").addEventListener("click", () => {
    navigator.clipboard?.writeText($("envSnippet").textContent);
    toast(".env template copied to clipboard.");
  });

  window.addEventListener("resize", () => drawSymbolChart());
  connectWS();
})();
