/**
 * TokenX Trading Terminal Controller (§12.1–12.4).
 * Zero fake data: all books, trades, bars, tasks, decisions, and ledgers come directly from the C++20 engine via REST + WS.
 */
import {
  escapeHtml, formatBJ, formatBJTime, formatIC, formatRemaining,
  formatU, formatYuan, newIdemKey, notionalU, parseStrictPositiveInt,
} from "/format.js";
import { TokenXWsClient } from "/ws_client.js";
import { bindLive } from "/live.js";
import { drawDepthChart, drawKlineChart, drawLineSeriesChart } from "/charts.js";

const state = {
  auth: { authenticated: false, role: null, actor_id: null, account_id: null, csrf_token: "", available_accounts: [] },
  page: "terminal",
  runId: null,
  replayId: null,
  replayInfo: null,
  runState: null,
  instrumentId: "FAST-202612",
  accountId: "DEMO",
  interval: "1m",
  acctTab: "open-orders",
  orderSide: "BUY",
  instruments: {},
  books: {},
  trades: {},
  bars: [],
  orders: [],
  balances: null,
  ledger: [],
  tasks: [],
  selectedTaskId: null,
  selectedTaskTimeline: null,
  strategies: [],
  inventoryHistory: {},
  decisions: [],
  quotes: [],
  indices: [],
  shocks: [],
  metrics: null,
  wsSynced: false,
  lastDrawMs: 0,
};

const $ = (id) => document.getElementById(id);

function apiBasePrefix() {
  if (state.replayId) return `/api/v1/replays/${encodeURIComponent(state.replayId)}`;
  return `/api/v1/runs/${encodeURIComponent(state.runId)}`;
}

async function apiFetch(url, opts = {}) {
  const headers = Object.assign({ "Accept": "application/json" }, opts.headers || {});
  if (opts.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
  if (opts.method && opts.method !== "GET" && state.auth.csrf_token) {
    headers["X-CSRF-Token"] = state.auth.csrf_token;
  }
  const resp = await fetch(url, Object.assign({}, opts, { headers, credentials: "same-origin" }));
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const err = new Error(data.message || data.code || `HTTP ${resp.status}`);
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

const live = bindLive(state, apiFetch, apiBasePrefix);

const wsClient = new TokenXWsClient({
  onStatus(cls, text) {
    const dot = $("ws-dot");
    dot.className = `dot ${cls === "ok" ? "ok" : cls === "sync" ? "sync" : ""}`;
    $("ws-status").textContent = text;
    state.wsSynced = cls === "ok";
    updateOrderFormAvailability();
  },
  async fetchSnapshot(runId, cutSeq, sub) {
    const q = new URLSearchParams({
      instrument_id: sub.instruments[0] || state.instrumentId,
      depth: "10",
      cut_seq: String(cutSeq),
    });
    if (sub.account_id) q.set("account_id", sub.account_id);
    return apiFetch(`/api/v1/runs/${encodeURIComponent(runId)}/snapshot?${q.toString()}`);
  },
  onSnapshot(snap) {
    applySnapshot(snap);
    renderAll();
    refreshBarsAndExtras();
  },
  onBatch(batch) {
    applyBatch(batch);
    throttledRender();
  },
});

function syncUrlState() {
  const p = new URLSearchParams();
  p.set("page", state.page);
  if (state.instrumentId) p.set("instrument", state.instrumentId);
  if (state.accountId) p.set("account", state.accountId);
  if (state.selectedTaskId) p.set("task", state.selectedTaskId);
  window.history.replaceState(null, "", `?${p.toString()}`);
}

function readUrlState() {
  const p = new URLSearchParams(window.location.search);
  if (p.get("page")) state.page = p.get("page");
  if (p.get("instrument")) state.instrumentId = p.get("instrument");
  if (p.get("account")) state.accountId = p.get("account");
  if (p.get("task")) state.selectedTaskId = p.get("task");
}

function applySnapshot(snap) {
  if (snap.last_seq != null) $("seq-badge").textContent = String(snap.last_seq);
  if (snap.ts_ms && state.runState) state.runState.ts_ms = snap.ts_ms;
  if (Array.isArray(snap.instruments)) {
    state.instruments = {};
    for (const inst of snap.instruments) state.instruments[inst.id] = inst;
    if (!state.instruments[state.instrumentId] && snap.instruments.length > 0) {
      state.instrumentId = snap.instruments[0].id;
    }
  }
  if (snap.books) {
    for (const [iid, b] of Object.entries(snap.books)) state.books[iid] = b;
  }
  if (snap.trades) {
    for (const [iid, trs] of Object.entries(snap.trades)) state.trades[iid] = trs.slice(-500);
  }
  if (snap.balances) state.balances = snap.balances;
  if (snap.orders) state.orders = snap.orders;
  if (snap.tasks) state.tasks = snap.tasks;
  if (snap.shocks) state.shocks = snap.shocks;
  if (snap.indices) state.indices = snap.indices;
}

function applyBatch(batch) {
  $("seq-badge").textContent = String(batch.last_seq);
  if (batch.ts_ms && state.runState) state.runState.ts_ms = batch.ts_ms;
  let needBars = false;
  let needTaskRefresh = false;

  for (const ev of batch.events || []) {
    const p = ev.payload || {};
    if (ev.kind === "BookDelta") {
      const iid = p.instrument_id;
      const b = state.books[iid] || { instrument_id: iid, bids: [], asks: [] };
      const arrKey = p.side === "BUY" ? "bids" : "asks";
      const map = new Map((b[arrKey] || []).map((l) => [l.price_ticks, l.qty_lots]));
      if (p.remaining_lots <= 0) map.delete(p.price_ticks);
      else map.set(p.price_ticks, p.remaining_lots);
      const arr = Array.from(map.entries()).map(([price_ticks, qty_lots]) => ({ price_ticks, qty_lots }));
      arr.sort((x, y) => p.side === "BUY" ? y.price_ticks - x.price_ticks : x.price_ticks - y.price_ticks);
      b[arrKey] = arr.slice(0, 10);
      state.books[iid] = b;
    } else if (ev.kind === "TradeExecuted") {
      const iid = p.instrument_id;
      const list = state.trades[iid] || [];
      if (!list.some((t) => t.trade_id === p.trade_id)) {
        list.push(Object.assign({}, p, { ts_ms: ev.ts_ms, seq: ev.seq }));
        if (list.length > 500) list.splice(0, list.length - 500);
        state.trades[iid] = list;
        if (state.instruments[iid]) state.instruments[iid].last_trade_ticks = p.px_ticks;
        needBars = true;
      }
    } else if (ev.kind === "PhaseChanged" || ev.kind === "InstrumentExpired") {
      const iid = p.instrument_id;
      if (state.instruments[iid]) {
        state.instruments[iid].phase = p.phase;
        if (ev.kind === "InstrumentExpired") state.instruments[iid].status = "EXPIRED";
      }
      if (state.books[iid]) state.books[iid].phase = p.phase;
    } else if (ev.kind === "QuoteUpdated") {
      if (p.instrument_id && state.instruments[p.instrument_id]) {
        state.instruments[p.instrument_id].ref_ticks = p.ref_ticks;
      }
    } else if (ev.kind === "BalanceChanged") {
      if (p.account_id === state.accountId) {
        const cur = state.balances || { account_id: p.account_id, positions: {} };
        cur.cash_free_u = p.cash_free_u;
        cur.cash_order_u = p.cash_order_u;
        cur.cash_call_u = p.cash_call_u;
        cur.cash_total_u = p.cash_total_u;
        cur.positions = cur.positions || {};
        for (const pos of p.positions || []) cur.positions[pos.instrument_id] = pos;
        state.balances = cur;
      }
    } else if (ev.kind === "OrderAccepted" || ev.kind === "OrderUpdated" || ev.kind === "OrderCancelled") {
      if (p.account_id === state.accountId || state.auth.role === "operator") {
        const idx = state.orders.findIndex((o) => o.order_id === p.order_id);
        if (idx >= 0) state.orders[idx] = Object.assign({}, state.orders[idx], p);
        else state.orders.unshift(p);
      }
    } else if (ev.kind === "TaskCreated" || ev.kind === "TaskUpdated" || ev.kind === "CallSettled") {
      needTaskRefresh = true;
    } else if (ev.kind === "ShockStarted" || ev.kind === "ShockEnded") {
      refreshShocks();
    }
  }
  if (needBars) refreshBars();
  if (needTaskRefresh) refreshTasks();
}

function throttledRender() {
  const now = performance.now();
  if (now - state.lastDrawMs < 100) return;
  state.lastDrawMs = now;
  renderAll();
}

// --- Data Loaders ---

async function initApp() {
  readUrlState();
  bindEvents();
  switchPage(state.page, false);

  try {
    const sess = await apiFetch("/api/v1/session");
    state.auth = sess;
  } catch {}

  if (!state.auth.authenticated) {
    $("auth-modal").classList.remove("hidden");
    return;
  }
  await loadActiveRunAndConnect();
}

async function loadActiveRunAndConnect() {
  const ready = await apiFetch("/api/v1/ready");
  if (!ready.active_run_id) {
    $("run-id-tag").textContent = "无活动运行";
    return;
  }
  state.runId = ready.active_run_id;
  state.runState = await apiFetch(`/api/v1/runs/${encodeURIComponent(state.runId)}/state`);

  // Populate account switcher
  const sel = $("account-select");
  const accts = state.auth.available_accounts && state.auth.available_accounts.length
    ? state.auth.available_accounts
    : (state.runState.default_demo_account ? [state.runState.default_demo_account] : []);
  sel.innerHTML = "";
  const preferred = state.runState.default_demo_account || state.auth.account_id || accts[0] || "";
  if (!accts.includes(state.accountId)) state.accountId = preferred;
  const topPriority = ["DEMO", "DESK", "M00", "M01", "H00", "L00", "B00", "S00", "C", "A", "B", "D"];
  const sortedAccts = [
    ...topPriority.filter((a) => accts.includes(a)),
    ...accts.filter((a) => !topPriority.includes(a)),
  ];
  for (const a of sortedAccts) {
    const opt = document.createElement("option");
    opt.value = a;
    opt.textContent = a;
    if (a === state.accountId) opt.selected = true;
    sel.appendChild(opt);
  }
  if (state.auth.role === "observer") {
    sel.innerHTML = `<option value="">observer (只读公开)</option>`;
    sel.disabled = true;
  } else {
    sel.disabled = state.auth.role === "trader";
  }

  $("env-badge").textContent = `${state.runState.mode} 虚拟资金 · 行情:${state.runState.quote_source} · 推理:${state.runState.inference_source} · ${state.auth.role}`;
  $("run-id-tag").textContent = state.runId;
  $("speed-select").value = String(state.runState.speed);

  live.reset();
  document.body.classList.toggle("paper-live", Boolean(state.runState.live_enabled));
  if (state.runState.live_enabled) {
    const catalog = await apiFetch(`${apiBasePrefix()}/instruments`);
    state.instruments = Object.fromEntries(catalog.instruments.map(i => [i.id, i]));
    if (!state.instruments[state.instrumentId]) state.instrumentId = catalog.instruments[0]?.id;
  }
  connectWs();
  await refreshAllCurrentPage();
}

function connectWs() {
  if (!state.runId || state.replayId) return;
  wsClient.connect(state.runId, {
    instruments: Object.keys(state.instruments).length ? Object.keys(state.instruments) : ["FAST-202612", "PRO-202612"],
    channels: ["book", "trades", "orders", "balances", "tasks", "clock", "shocks", "decisions"],
    depth: 10,
    account_id: state.auth.role === "observer" ? null : state.accountId,
  });
}

async function refreshBars() {
  if (!state.runId && !state.replayId) return;
  try {
    const res = await apiFetch(`${apiBasePrefix()}/bars?instrument_id=${encodeURIComponent(state.instrumentId)}&interval=${encodeURIComponent(state.interval)}`);
    state.bars = res.bars || [];
    const inst = state.instruments[state.instrumentId];
    drawKlineChart($("kline-canvas"), state.bars, inst?.ref_ticks, state.shocks);
  } catch {}
}

async function refreshBarsAndExtras() {
  await Promise.all([
    refreshBars(),
    refreshAccountData(),
    refreshShocks(),
  ]);
  renderAll();
}

async function refreshAccountData() {
  if ((!state.runId && !state.replayId) || state.auth.role === "observer" || !state.accountId) return;
  try {
    const [bal, ords, led] = await Promise.all([
      apiFetch(`${apiBasePrefix()}/accounts/${encodeURIComponent(state.accountId)}/balances`),
      apiFetch(`${apiBasePrefix()}/orders?account_id=${encodeURIComponent(state.accountId)}`),
      apiFetch(`${apiBasePrefix()}/accounts/${encodeURIComponent(state.accountId)}/ledger`),
    ]);
    state.balances = bal;
    state.orders = ords.orders || [];
    state.ledger = led.entries || [];
  } catch {}
}

async function refreshTasks() {
  if ((!state.runId && !state.replayId) || state.auth.role === "observer") return;
  try {
    const res = await apiFetch(`${apiBasePrefix()}/tasks?account_id=${encodeURIComponent(state.accountId)}`);
    state.tasks = res.tasks || [];
    if (state.selectedTaskId) {
      state.selectedTaskTimeline = await apiFetch(`${apiBasePrefix()}/tasks/${encodeURIComponent(state.selectedTaskId)}/timeline`).catch(() => null);
    }
    if (state.page === "tasks") renderTasksPage();
  } catch {}
}

async function refreshStrategiesPage() {
  if (!state.runId && !state.replayId) return;
  try {
    const [stRes, decRes, metRes] = await Promise.all([
      state.auth.role === "observer" ? Promise.resolve({ strategies: [], inventory_history: {} }) : apiFetch(`${apiBasePrefix()}/strategies`),
      state.auth.role === "observer" ? Promise.resolve({ decisions: [] }) : apiFetch(`${apiBasePrefix()}/decisions`),
      apiFetch(`${apiBasePrefix()}/metrics`),
    ]);
    state.strategies = stRes.strategies || [];
    state.inventoryHistory = stRes.inventory_history || {};
    state.decisions = decRes.decisions || [];
    state.metrics = metRes;
    renderStrategiesPage();
  } catch {}
}

async function refreshIndicesPage() {
  if (!state.runId && !state.replayId) return;
  try {
    const [qRes, iRes] = await Promise.all([
      apiFetch(`${apiBasePrefix()}/quotes`),
      apiFetch(`${apiBasePrefix()}/indices`),
    ]);
    state.quotes = qRes.quotes || [];
    state.indices = iRes.indices || [];
    renderIndicesPage();
  } catch {}
}

async function refreshShocks() {
  if (!state.runId && !state.replayId) return;
  try {
    const s = await apiFetch(`${apiBasePrefix()}/shocks`);
    state.shocks = s.shocks || [];
    if (state.page === "control") renderControlPage();
  } catch {}
}

async function refreshControlPage() {
  if (!state.runId && !state.replayId) return;
  try {
    const [s, m, st] = await Promise.all([
      apiFetch(`${apiBasePrefix()}/shocks`),
      apiFetch(`${apiBasePrefix()}/metrics`),
      apiFetch(`${apiBasePrefix()}/state`),
    ]);
    state.shocks = s.shocks || [];
    state.metrics = m;
    if (!state.replayId) state.runState = st;
    renderControlPage();
  } catch {}
}

async function refreshAllCurrentPage() {
  if (state.replayId) {
    const snap = await apiFetch(`${apiBasePrefix()}/snapshot?instrument_id=${encodeURIComponent(state.instrumentId)}&depth=10&account_id=${encodeURIComponent(state.accountId || "")}`);
    applySnapshot(snap);
  } else if (state.runId) {
    state.runState = await apiFetch(`/api/v1/runs/${encodeURIComponent(state.runId)}/state`);
    const snap = await apiFetch(`${apiBasePrefix()}/snapshot?instrument_id=${encodeURIComponent(state.instrumentId)}&depth=10&account_id=${encodeURIComponent(state.accountId || "")}`);
    applySnapshot(snap);
  }
  await refreshBarsAndExtras();
  if (state.page === "tasks") await refreshTasks();
  if (state.page === "strategies") await refreshStrategiesPage();
  if (state.page === "indices") await refreshIndicesPage();
  if (state.page === "control") await refreshControlPage();
  live.activate();
  renderAll();
}

// --- Renderers ---

function renderTopbar() {
  const rs = state.runState;
  const ts = state.replayId ? (state.replayInfo?.ts_ms || rs?.ts_ms) : rs?.live_enabled ? Date.now() : rs?.ts_ms;
  $("clock-bj").textContent = formatBJ(ts);
  $("clock-rem").textContent = rs?.expiry_ms ? formatRemaining(rs.expiry_ms - (ts || 0)) : "--";

  const inst = state.instruments[state.instrumentId];
  const ph = inst?.phase || "--";
  const pb = $("phase-badge");
  pb.textContent = ph === "CLOB" ? "CLOB 连续" : ph === "FBA" ? "FBA 集合" : ph;
  pb.className = `badge ${String(ph).toLowerCase()}`;

  const pp = $("btn-play-pause");
  if (rs) {
    $("clock-quick").classList.toggle("hidden", Boolean(rs.live_enabled));
    pp.textContent = rs.paused ? "▶ 继续" : "⏸ 暂停";
    pp.disabled = Boolean(state.replayId) || state.auth.role !== "operator";
    $("btn-step").disabled = Boolean(state.replayId) || state.auth.role !== "operator";
    $("speed-select").disabled = Boolean(state.replayId) || state.auth.role !== "operator";
  }

  const rb = $("replay-banner");
  if (state.replayId && state.replayInfo) {
    rb.classList.remove("hidden");
    $("replay-source").textContent = state.replayInfo.source_run_id;
    $("replay-seq").textContent = String(state.replayInfo.actual_seq);
    $("replay-max").textContent = String(state.replayInfo.max_seq);
  } else {
    rb.classList.add("hidden");
  }
}

function renderTerminalPage() {
  // 1. Instrument list
  const listEl = $("instrument-list");
  listEl.innerHTML = Object.values(state.instruments)
    .sort((a, b) => a.id.localeCompare(b.id))
    .map((inst) => {
      const active = inst.id === state.instrumentId ? "active" : "";
      const last = inst.last_trade_ticks != null ? `${inst.last_trade_ticks} t` : "暂无成交";
      const ref = inst.ref_ticks != null ? `${inst.ref_ticks} t` : "--";
      return `
        <div class="inst-card ${active}" data-inst="${escapeHtml(inst.id)}">
          <div class="inst-row">
            <strong>${escapeHtml(inst.id)}</strong>
            <span class="badge ${String(inst.phase).toLowerCase()}">${escapeHtml(inst.phase)}</span>
          </div>
          <div class="inst-row mono" style="margin-top:4px;font-size:12px;">
            <span>最新: <strong>${escapeHtml(last)}</strong></span>
            <span class="muted">REF: ${escapeHtml(ref)}</span>
          </div>
          <div class="muted" style="font-size:11px;margin-top:2px;">模型: ${escapeHtml(inst.model)}${state.runState?.live_enabled ? "" : " · 质量 " + (inst.quality_code_bps || 8000) + " bps"}</div>
        </div>
      `;
    }).join("");

  // 2. Account summary
  const sumEl = $("account-summary");
  if (state.auth.role === "observer") {
    sumEl.innerHTML = `<div class="muted">observer 角色仅可查看公开行情</div>`;
  } else if (state.balances) {
    const b = state.balances;
    const pos = (b.positions || {})[state.instrumentId] || { free_ic: 0, order_ic: 0, call_ic: 0, used_ic: 0, expired_ic: 0 };
    sumEl.innerHTML = `
      <div class="kv"><span>可用现金</span><span class="mono buy-txt">${formatYuan(b.cash_free_u)}</span></div>
      <div class="kv"><span>挂单冻结</span><span class="mono">${formatU(b.cash_order_u)}</span></div>
      <div class="kv"><span>调用冻结</span><span class="mono">${formatU(b.cash_call_u)}</span></div>
      <div class="kv"><span>${escapeHtml(state.instrumentId)} 可用</span><span class="mono buy-txt">${formatIC(pos.free_ic)}</span></div>
      <div class="kv"><span>卖出冻结 / 在途</span><span class="mono">${pos.order_ic} / ${pos.call_ic}</span></div>
      <div class="kv"><span>已核销 / 已作废</span><span class="mono">${pos.used_ic} / ${pos.expired_ic}</span></div>
    `;
  }

  // 3. Charts
  const curInst = state.instruments[state.instrumentId];
  const curBook = state.books[state.instrumentId] || { bids: [], asks: [], phase: curInst?.phase };
  $("chart-inst-title").textContent = `${state.instrumentId} (${curInst?.model || ""})`;
  if (state.bars.length > 0) {
    const lb = state.bars[state.bars.length - 1];
    $("chart-ohcl-readout").textContent = `O:${lb.open} H:${lb.high} L:${lb.low} C:${lb.close} 量:${lb.volume_lots}手 VWAP:${lb.vwap_ticks || "--"}`;
  } else {
    $("chart-ohcl-readout").textContent = "暂无成交";
  }
  drawKlineChart($("kline-canvas"), state.bars, curInst?.ref_ticks, state.shocks);
  drawDepthChart($("depth-canvas"), curBook);

  // 4. Order Book
  const asks = (curBook.asks || []).slice(0, 10).reverse();
  const bids = (curBook.bids || []).slice(0, 10);
  const bestAsk = curBook.asks?.[0]?.price_ticks;
  const bestBid = curBook.bids?.[0]?.price_ticks;
  $("spread-readout").textContent = (bestAsk != null && bestBid != null) ? `价差: ${bestAsk - bestBid} ticks` : "价差: --";

  const askRows = asks.map((l) => `
    <div class="book-row ask" data-px="${l.price_ticks}" data-side="BUY">
      <span class="px">${l.price_ticks}</span>
      <span>${l.qty_lots} 手</span>
      <span class="muted">${(l.qty_lots * 1000).toLocaleString()} IC</span>
    </div>`).join("") || `<div class="muted" style="padding:4px 6px;">卖盘为空</div>`;
  const bidRows = bids.map((l) => `
    <div class="book-row bid" data-px="${l.price_ticks}" data-side="SELL">
      <span class="px">${l.price_ticks}</span>
      <span>${l.qty_lots} 手</span>
      <span class="muted">${(l.qty_lots * 1000).toLocaleString()} IC</span>
    </div>`).join("") || `<div class="muted" style="padding:4px 6px;">买盘为空</div>`;

  const lastTxt = curInst?.last_trade_ticks != null ? `最新成交: ${curInst.last_trade_ticks} ticks` : "暂无成交";
  $("order-book-view").innerHTML = `
    <div class="book-hdr"><span>价格 (ticks)</span><span>数量</span><span>额度</span></div>
    ${askRows}
    <div class="book-mid">${lastTxt} <span class="muted" style="font-weight:400;">| REF ${curInst?.ref_ticks ?? "--"}</span></div>
    ${bidRows}
  `;

  // 5. Trades or FBA Indicative
  const trList = (state.trades[state.instrumentId] || []).slice().reverse();
  if (curInst?.phase === "FBA") {
    $("trades-panel-title").textContent = "集合竞价指示 (FBA Indicative)";
    $("trades-count").textContent = "统一出清";
    const ind = curBook.indicative;
    $("trades-or-fba-view").innerHTML = ind ? `
      <div class="kv"><span>指示出清价</span><strong class="auc-txt">${ind.px_ticks != null ? ind.px_ticks + " ticks" : "无交叉 (null)"}</strong></div>
      <div class="kv"><span>预计可撮合量</span><strong>${ind.qty_lots} 手</strong></div>
      <div class="kv"><span>不平衡量</span><span>${ind.imbalance_lots} 手</span></div>
      <div class="kv"><span>累计买 / 卖委托</span><span>${ind.total_buy_lots} / ${ind.total_sell_lots} 手</span></div>
      <div class="kv"><span>参考锚价</span><span>${ind.anchor_ticks} ticks</span></div>
    ` : `<div class="muted" style="padding:8px;">等待集合竞价批次委托...</div>`;
  } else {
    $("trades-panel-title").textContent = "逐笔成交 (Trades)";
    $("trades-count").textContent = `${trList.length} 笔`;
    $("trades-or-fba-view").innerHTML = trList.length ? trList.slice(0, 80).map((t) => {
      const cls = t.aggressor === "BUY" ? "buy-txt" : t.aggressor === "SELL" ? "sell-txt" : "auc-txt";
      const tag = t.aggressor === "BUY" ? "▲买" : t.aggressor === "SELL" ? "▼卖" : "◆竞";
      return `<div class="trade-row">
        <span class="muted">${formatBJTime(t.ts_ms)}</span>
        <span class="${cls}">${tag} ${t.px_ticks}</span>
        <span>${t.qty_lots}手</span>
        <span class="muted">${formatU(t.turnover_u)}</span>
      </div>`;
    }).join("") : `<div class="muted" style="padding:10px;text-align:center;">暂无成交</div>`;
  }

  // 6. Account Bottom Tabs
  renderAccountTab();
  updateOrderFormAvailability();
  updateOrderPreview();
}

function renderAccountTab() {
  const el = $("acct-tab-body");
  if (state.auth.role === "observer") {
    el.innerHTML = `<div class="empty-state">observer 角色无法查看私有委托与账本。</div>`;
    return;
  }
  if (state.acctTab === "open-orders" || state.acctTab === "all-orders") {
    const rows = state.acctTab === "open-orders"
      ? state.orders.filter((o) => o.status === "OPEN" || o.status === "PARTIALLY_FILLED")
      : state.orders;
    if (!rows.length) { el.innerHTML = `<div class="empty-state">暂无委托记录</div>`; return; }
    el.innerHTML = `
      <table class="data-table mono">
        <thead><tr><th>订单号</th><th>合约</th><th>方向</th><th>类型/TIF</th><th>价格</th><th>成交/总量</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>${rows.map((o) => {
          const canCxl = !state.replayId && (o.status === "OPEN" || o.status === "PARTIALLY_FILLED");
          return `<tr>
            <td><button class="link-btn" data-view-order="${escapeHtml(o.order_id)}">${escapeHtml(o.order_id)}</button></td>
            <td>${escapeHtml(o.instrument_id)}</td>
            <td class="${o.side === "BUY" ? "buy-txt" : "sell-txt"}">${escapeHtml(o.side)}</td>
            <td>${escapeHtml(o.type || "LIMIT")}/${escapeHtml(o.tif || "GTC")}</td>
            <td>${o.price_ticks}</td>
            <td>${o.filled_lots}/${o.qty_lots}</td>
            <td><span class="badge ${String(o.status).toLowerCase()}">${escapeHtml(o.status)}</span> ${o.last_reason ? `<span class="muted">${escapeHtml(o.last_reason)}</span>` : ""}</td>
            <td>${canCxl ? `<button class="btn btn-xs btn-danger" data-cancel-order="${escapeHtml(o.order_id)}">撤单</button>` : "--"}</td>
          </tr>`;
        }).join("")}</tbody>
      </table>`;
  } else if (state.acctTab === "positions") {
    const posMap = state.balances?.positions || {};
    const rows = Object.values(posMap);
    el.innerHTML = `
      <table class="data-table mono">
        <thead><tr><th>合约</th><th>可用 free_ic</th><th>卖出冻结 order_ic</th><th>推理保留 call_ic</th><th>累计核销 used_ic</th><th>到期作废 expired_ic</th></tr></thead>
        <tbody>${rows.map((p) => `
          <tr>
            <td><strong>${escapeHtml(p.instrument_id)}</strong></td>
            <td class="buy-txt">${formatIC(p.free_ic)}</td>
            <td>${formatIC(p.order_ic)}</td>
            <td>${formatIC(p.call_ic)}</td>
            <td>${formatIC(p.used_ic)}</td>
            <td class="sell-txt">${formatIC(p.expired_ic)}</td>
          </tr>`).join("")}
        </tbody>
      </table>`;
  } else {
    if (!state.ledger.length) { el.innerHTML = `<div class="empty-state">暂无账本分录</div>`; return; }
    el.innerHTML = `
      <table class="data-table mono">
        <thead><tr><th>SEQ</th><th>分录号</th><th>资产</th><th>桶</th><th>变动 delta</th><th>变动后</th><th>原因</th><th>关联引用</th></tr></thead>
        <tbody>${state.ledger.slice().reverse().slice(0, 120).map((e) => `
          <tr>
            <td>${e.seq}</td>
            <td>${escapeHtml(e.posting_id)}</td>
            <td>${escapeHtml(e.asset)}</td>
            <td>${escapeHtml(e.bucket)}</td>
            <td class="${e.delta >= 0 ? "buy-txt" : "sell-txt"}">${e.delta >= 0 ? "+" : ""}${e.delta}</td>
            <td>${e.after}</td>
            <td>${escapeHtml(e.reason)}</td>
            <td>${escapeHtml(e.ref_id)}</td>
          </tr>`).join("")}
        </tbody>
      </table>`;
  }
}

function updateOrderFormAvailability() {
  const inst = state.instruments[state.instrumentId];
  const ph = inst?.phase || "CLOB";
  $("form-phase-hint").textContent = ph;
  $("form-phase-hint").className = `badge ${String(ph).toLowerCase()}`;

  const typeEl = $("ord-type");
  const tifEl = $("ord-tif");
  const poEl = $("ord-post-only");

  if (ph === "FBA") {
    typeEl.value = "LIMIT";
    typeEl.disabled = true;
    tifEl.value = "BATCH";
    tifEl.disabled = true;
    poEl.checked = false;
    poEl.disabled = true;
  } else {
    typeEl.disabled = false;
    tifEl.disabled = false;
    if (typeEl.value === "MARKET") {
      tifEl.value = "IOC";
      tifEl.disabled = true;
      poEl.checked = false;
      poEl.disabled = true;
      $("ord-px-label").textContent = state.orderSide === "BUY" ? "最高保护价 (ticks, 必填)" : "最低保护价 (ticks, 必填)";
    } else {
      if (tifEl.value === "BATCH") tifEl.value = "GTC";
      poEl.disabled = tifEl.value !== "GTC";
      if (tifEl.value !== "GTC") poEl.checked = false;
      $("ord-px-label").textContent = "限价 (ticks)";
    }
  }

  const disabled = Boolean(state.replayId) || ph === "EXPIRED" || state.auth.role === "observer" || !state.auth.authenticated;
  const btn = $("btn-submit-order");
  btn.disabled = disabled;
  btn.textContent = state.orderSide === "BUY" ? "提交买入委托 (BUY)" : "提交卖出委托 (SELL)";
  btn.className = `btn btn-full ${state.orderSide === "BUY" ? "btn-primary" : "btn-danger"}`;
}

function updateOrderPreview() {
  const px = parseStrictPositiveInt($("ord-px").value);
  const qty = parseStrictPositiveInt($("ord-qty").value);
  const prev = $("ord-preview");
  if (!px || !qty) {
    prev.textContent = "请输入正整数价格(ticks)和手数(lots)，拒绝小数自动取整。";
    return;
  }
  const ic = qty * 1000n;
  const maxU = notionalU(px, qty);
  if (state.orderSide === "BUY") {
    const avail = BigInt(state.balances?.cash_free_u ?? 0);
    const ok = avail >= maxU ? "资金充足" : "⚠ 可用资金不足";
    prev.textContent = `买入 ${qty} 手 (${ic.toLocaleString()} IC) @ ${px} ticks · 最大冻结 ${maxU.toLocaleString()} u (${formatYuan(maxU)}) · ${ok}`;
  } else {
    const availIc = BigInt(state.balances?.positions?.[state.instrumentId]?.free_ic ?? 0);
    const ok = availIc >= ic ? "额度充足" : "⚠ 可用 IC 不足";
    prev.textContent = `卖出 ${qty} 手 (${ic.toLocaleString()} IC) @ ≥${px} ticks · 最低成交额 ${formatYuan(maxU)} · ${ok}`;
  }
}

function renderTasksPage() {
  const listEl = $("task-list");
  if (!state.tasks.length) {
    listEl.innerHTML = `<div class="empty-state">尚未提交任务，可点击上方“填入课堂模板”一键演示。</div>`;
  } else {
    listEl.innerHTML = `
      <table class="data-table mono">
        <thead><tr><th>任务号</th><th>策略</th><th>进度</th><th>已付 / 冻结 / 预算</th><th>状态</th></tr></thead>
        <tbody>${state.tasks.map((t) => `
          <tr style="cursor:pointer;" data-select-task="${escapeHtml(t.task_id)}">
            <td><button class="link-btn" data-select-task="${escapeHtml(t.task_id)}">${escapeHtml(t.task_id)}</button></td>
            <td>${escapeHtml(t.policy)}</td>
            <td>${t.completed_count || 0}/${t.target_count}${t.late_count ? ` (+${t.late_count}晚)` : ""}</td>
            <td>${formatYuan(t.spent_u)} / ${formatU(t.committed_u)} / ${formatYuan(t.budget_u)}</td>
            <td><span class="badge ${String(t.state).toLowerCase()}">${escapeHtml(t.state)}</span></td>
          </tr>`).join("")}
        </tbody>
      </table>`;
  }

  const detEl = $("task-detail");
  const cxlBtn = $("btn-cancel-selected-task");
  const tl = state.selectedTaskTimeline;
  if (!tl || !tl.task) {
    cxlBtn.classList.add("hidden");
    return;
  }
  const t = tl.task;
  const terminal = ["COMPLETED", "PARTIAL", "FAILED", "CANCELLED"].includes(t.state);
  cxlBtn.classList.toggle("hidden", terminal || Boolean(state.replayId));
  const remBudget = Math.max(0, (t.budget_u || 0) - (t.spent_u || 0) - (t.committed_u || 0));
  const totalUsedIc = (tl.reservations || []).reduce((s, r) => s + Number(r.used_ic || 0), 0);
  const totalExtU = (tl.reservations || []).reduce((s, r) => s + Number(r.charged_u || 0), 0);

  detEl.innerHTML = `
    <div class="kpi-grid">
      <div class="kpi-card"><div class="kpi-label">任务状态</div><div class="kpi-val">${escapeHtml(t.state)}</div></div>
      <div class="kpi-card"><div class="kpi-label">按时完成</div><div class="kpi-val mono">${t.completed_count || 0} / ${t.target_count}</div></div>
      <div class="kpi-card"><div class="kpi-label">现金已付 / 预算余额</div><div class="kpi-val mono">${formatYuan(t.spent_u)} / ${formatYuan(remBudget)}</div></div>
      <div class="kpi-card"><div class="kpi-label">内部核销 IC / 外部直付</div><div class="kpi-val mono">${formatIC(totalUsedIc)} / ${formatYuan(totalExtU)}</div></div>
    </div>
    <div class="sub-hdr" style="margin-top:12px;">子单列表 (${(tl.child_orders || []).length})</div>
    <div class="table-wrap" style="max-height:140px;">
      <table class="data-table mono">
        <thead><tr><th>子单号</th><th>合约</th><th>价格</th><th>成交/总量</th><th>状态</th></tr></thead>
        <tbody>${(tl.child_orders || []).map((o) => `
          <tr>
            <td><button class="link-btn" data-view-order="${escapeHtml(o.order_id)}">${escapeHtml(o.order_id)}</button></td>
            <td>${escapeHtml(o.instrument_id)}</td>
            <td>${o.price_ticks}</td>
            <td>${o.filled_lots}/${o.qty_lots}</td>
            <td>${escapeHtml(o.status)}</td>
          </tr>`).join("") || `<tr><td colspan="5" class="muted">无市场采购子单（直接使用自有库存或外部兜底）</td></tr>`}
        </tbody>
      </table>
    </div>
    <div class="sub-hdr" style="margin-top:12px;">推理预留与核销回执 (${(tl.reservations || []).length})</div>
    <div class="table-wrap" style="max-height:140px;">
      <table class="data-table mono">
        <thead><tr><th>预留号</th><th>渠道</th><th>端点</th><th>状态</th><th>核销 IC</th><th>外部扣款</th></tr></thead>
        <tbody>${(tl.reservations || []).slice(0, 50).map((r) => `
          <tr>
            <td>${escapeHtml(r.reservation_id)}</td>
            <td>${escapeHtml(r.source)}</td>
            <td>${escapeHtml(r.endpoint_id)}</td>
            <td>${escapeHtml(r.state)}</td>
            <td>${r.used_ic ?? 0}</td>
            <td>${formatU(r.charged_u ?? 0)}</td>
          </tr>`).join("") || `<tr><td colspan="6" class="muted">等待推理派发...</td></tr>`}
        </tbody>
      </table>
    </div>
    <div class="sub-hdr" style="margin-top:12px;">因果决策与执行时间线 (${(tl.timeline || []).length})</div>
    <div class="table-wrap" style="max-height:220px;">
      ${(tl.timeline || []).slice(-60).map((item) => `
        <div class="timeline-item mono">
          <strong>[seq ${item.seq}] ${escapeHtml(item.kind)}</strong> <span class="muted">${formatBJTime(item.ts_ms)}</span>
          <div class="muted" style="white-space:pre-wrap;margin-top:2px;">${escapeHtml(JSON.stringify(item.data))}</div>
        </div>`).join("") || `<div class="muted">暂无时间线</div>`}
    </div>
  `;
}

function renderStrategiesPage() {
  const mms = state.metrics?.market_makers || {};
  const cards = Object.entries(mms).map(([aid, info]) => `
    <div class="kpi-card">
      <div class="kpi-label">${escapeHtml(aid)} 保守估值盈亏</div>
      <div class="kpi-val mono ${info.conservative_pnl_u >= 0 ? "buy-txt" : "sell-txt"}">${formatYuan(info.conservative_pnl_u)}</div>
      <div class="muted mono" style="font-size:11px;">现金 ${formatYuan(info.cash_total_u)} · 无买盘覆盖 ${info.uncovered_lots} 手</div>
    </div>`).join("");
  $("mm-pnl-cards").innerHTML = cards || `<div class="muted">当前场景无做市商或无权限查看</div>`;

  const series = {};
  for (const [aid, hist] of Object.entries(state.inventoryHistory || {})) {
    series[aid] = hist.map((pt, i) => ({ x: i, y: pt.total_lots }));
  }
  drawLineSeriesChart($("inventory-canvas"), series, "做市商持仓随时间变化轨迹");

  $("strategy-table").innerHTML = `
    <table class="data-table mono">
      <thead><tr><th>策略 ID</th><th>账户</th><th>合约</th><th>状态</th><th>控制</th></tr></thead>
      <tbody>${state.strategies.slice(0, 60).map((s) => `
        <tr>
          <td>${escapeHtml(s.strategy_id)}</td>
          <td>${escapeHtml(s.account_id)}</td>
          <td>${escapeHtml(s.instrument_id || "--")}</td>
          <td><span class="badge ${s.enabled ? "ok" : "cancelled"}">${s.enabled ? "运行中" : "已停用"}</span></td>
          <td><button class="btn btn-xs btn-outline" data-toggle-strat="${escapeHtml(s.strategy_id)}" data-next="${s.enabled ? "false" : "true"}" ${state.replayId ? "disabled" : ""}>${s.enabled ? "停用并撤单" : "启用"}</button></td>
        </tr>`).join("")}
      </tbody>
    </table>`;

  $("decision-feed").innerHTML = `
    <table class="data-table mono">
      <thead><tr><th>SEQ</th><th>策略</th><th>原因码</th><th>观测水位</th><th>特征摘要</th></tr></thead>
      <tbody>${state.decisions.slice().reverse().slice(0, 80).map((d) => `
        <tr>
          <td>${d.seq}</td>
          <td>${escapeHtml(d.strategy_id)}</td>
          <td><span class="badge open">${escapeHtml(d.reason_code)}</span></td>
          <td>${d.observed_seq}</td>
          <td class="muted" style="max-width:340px;overflow:hidden;text-overflow:ellipsis;">${escapeHtml(JSON.stringify(d.features))}</td>
        </tr>`).join("") || `<tr><td colspan="5" class="muted">暂无策略决策记录</td></tr>`}
      </tbody>
    </table>`;
}

function renderIndicesPage() {
  const latest = state.indices.length ? state.indices[state.indices.length - 1] : null;
  const vals = latest?.values || {};
  $("tpi-cards").innerHTML = ["TPI-ALL", "TPI-CODE", "TPI-REASON", "TPI-INPUT", "TPI-OUTPUT", "TPI-AGENT"].map((k) => {
    const v = vals[k];
    const comp = latest?.components?.[k.replace("TPI-", "")];
    return `
      <div class="kpi-card">
        <div class="kpi-label">${k} (${comp?.coverage || "--"})</div>
        <div class="kpi-val mono">${v != null ? v : '<span class="sell-txt">缺值</span>'}</div>
        <div class="muted mono" style="font-size:11px;">基期 100.0000 · ${latest?.source_kind || "fixture"}</div>
      </div>`;
  }).join("");

  const series = { "TPI-ALL": [], "TPI-CODE": [], "TPI-AGENT": [] };
  state.indices.forEach((snap, idx) => {
    for (const k of Object.keys(series)) {
      const v = snap.values?.[k];
      series[k].push({ x: idx, y: v != null ? Number(v) : null });
    }
  });
  drawLineSeriesChart($("tpi-canvas"), series, "TPI 指数历史曲线");

  $("quotes-table").innerHTML = `
    <table class="data-table mono">
      <thead><tr><th>模型</th><th>供应商 / Tag</th><th>输入 (μ$/M)</th><th>输出 (μ$/M)</th><th>缓存读</th><th>批次</th><th>状态</th></tr></thead>
      <tbody>${state.quotes.slice().reverse().slice(0, 60).map((q) => `
        <tr>
          <td>${escapeHtml(q.model_id || q.instrument_id || "--")}</td>
          <td>${escapeHtml(q.provider_name || q.source || "--")} / ${escapeHtml(q.endpoint_tag || q.quote_id || "")}</td>
          <td>${escapeHtml(q.in_pm ?? (q.ref_ticks != null ? `ref=${q.ref_ticks}t` : "--"))}</td>
          <td>${escapeHtml(q.out_pm ?? "--")}</td>
          <td>${escapeHtml(q.read_pm ?? "--")}</td>
          <td>${escapeHtml(q.batch_id || "--")}</td>
          <td><span class="badge ${q.stale ? "expired" : "ok"}">${q.stale ? "已过期" : "有效"}</span></td>
        </tr>`).join("") || `<tr><td colspan="7" class="muted">暂无外部报价</td></tr>`}
      </tbody>
    </table>`;
}

function renderControlPage() {
  $("shock-list").innerHTML = `
    <table class="data-table mono">
      <thead><tr><th>冲击 ID</th><th>类型</th><th>目标</th><th>生效时间</th><th>状态</th><th>参数</th></tr></thead>
      <tbody>${state.shocks.map((s) => `
        <tr>
          <td>${escapeHtml(s.shock_id)}</td>
          <td><strong>${escapeHtml(s.kind)}</strong></td>
          <td>${escapeHtml(s.target_id)}</td>
          <td>${formatBJ(s.effective_ms)}</td>
          <td><span class="badge ${s.active ? "fba" : "cancelled"}">${s.active ? "生效中" : "已结束"}</span></td>
          <td class="muted">${escapeHtml(JSON.stringify(s.params || {}))}</td>
        </tr>`).join("") || `<tr><td colspan="6" class="muted">尚未注入市场冲击</td></tr>`}
      </tbody>
    </table>`;
  if (state.metrics) {
    $("metrics-box").textContent = JSON.stringify(state.metrics, null, 2);
  }
}

function renderAll() {
  renderTopbar();
  if (state.page === "terminal") renderTerminalPage();
  else if (state.page === "tasks") renderTasksPage();
  else if (state.page === "strategies") renderStrategiesPage();
  else if (state.page === "indices") renderIndicesPage();
  else if (state.page === "control") renderControlPage();
}

function switchPage(page, updateUrl = true) {
  state.page = page;
  document.querySelectorAll(".nav-btn").forEach((b) => b.classList.toggle("active", b.dataset.page === page));
  document.querySelectorAll(".page").forEach((p) => p.classList.toggle("active", p.id === `page-${page}`));
  if (updateUrl) syncUrlState();
  if (page === "tasks") refreshTasks();
  if (page === "strategies") refreshStrategiesPage();
  if (page === "indices") refreshIndicesPage();
  if (page === "control") refreshControlPage();
  live.activate();
  renderAll();
}

function showFeedback(id, ok, msg) {
  const el = $(id);
  el.textContent = msg;
  el.className = `form-feedback ${ok ? "ok" : "err"}`;
}

async function openOrderDrilldown(orderId) {
  try {
    const det = await apiFetch(`${apiBasePrefix()}/orders/${encodeURIComponent(orderId)}`);
    $("order-modal-title").textContent = `订单追溯 · ${orderId}`;
    $("order-modal-body").innerHTML = `
      <div class="sub-hdr">订单快照</div>
      <div class="code-box mono">${escapeHtml(JSON.stringify(det.order, null, 2))}</div>
      <div class="sub-hdr" style="margin-top:10px;">关联成交 (${(det.trades || []).length})</div>
      <table class="data-table mono">
        <thead><tr><th>成交号</th><th>价格</th><th>手数</th><th>成交额</th><th>主动方</th><th>时间</th></tr></thead>
        <tbody>${(det.trades || []).map((t) => `
          <tr><td>${escapeHtml(t.trade_id)}</td><td>${t.px_ticks}</td><td>${t.qty_lots}</td><td>${formatU(t.turnover_u)}</td><td>${escapeHtml(t.aggressor)}</td><td>${formatBJTime(t.ts_ms)}</td></tr>
        `).join("") || `<tr><td colspan="6" class="muted">无成交</td></tr>`}</tbody>
      </table>
      <div class="sub-hdr" style="margin-top:10px;">双边账本分录 (${(det.ledger || []).length})</div>
      <table class="data-table mono">
        <thead><tr><th>分录号</th><th>主体</th><th>资产</th><th>桶</th><th>增量</th><th>变动后</th><th>原因</th></tr></thead>
        <tbody>${(det.ledger || []).map((e) => `
          <tr><td>${escapeHtml(e.posting_id)}</td><td>${escapeHtml(e.owner)}</td><td>${escapeHtml(e.asset)}</td><td>${escapeHtml(e.bucket)}</td><td class="${e.delta >= 0 ? "buy-txt" : "sell-txt"}">${e.delta >= 0 ? "+" : ""}${e.delta}</td><td>${e.after}</td><td>${escapeHtml(e.reason)}</td></tr>
        `).join("")}</tbody>
      </table>
    `;
    $("order-modal").classList.remove("hidden");
  } catch (err) {
    alert(`查询订单失败: ${err.message}`);
  }
}

// --- Event Bindings ---

function bindEvents() {
  // Navigation
  $("nav-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest(".nav-btn");
    if (btn) switchPage(btn.dataset.page);
  });

  // Auth modal
  $("btn-auth").addEventListener("click", () => $("auth-modal").classList.remove("hidden"));
  $("btn-close-auth").addEventListener("click", () => $("auth-modal").classList.add("hidden"));
  $("btn-close-order-modal").addEventListener("click", () => $("order-modal").classList.add("hidden"));

  $("auth-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await apiFetch("/api/v1/session", {
        method: "POST",
        body: JSON.stringify({ credential: $("auth-cred").value.trim() }),
      });
      state.auth = Object.assign({ authenticated: true }, res);
      $("auth-cred").value = "";
      $("auth-modal").classList.add("hidden");
      await loadActiveRunAndConnect();
    } catch (err) {
      showFeedback("auth-feedback", false, `登录失败: ${err.message}`);
    }
  });

  // Account switch
  $("account-select").addEventListener("change", async (e) => {
    state.accountId = e.target.value;
    live.reset();
    live.activate();
    syncUrlState();
    connectWs();
    await refreshAccountData();
    await refreshTasks();
    renderAll();
  });

  // Instrument click
  $("instrument-list").addEventListener("click", async (e) => {
    const card = e.target.closest(".inst-card");
    if (!card) return;
    state.instrumentId = card.dataset.inst;
    syncUrlState();
    if (state.runState.live_enabled) await refreshAllCurrentPage();
    await refreshBars();
    renderAll();
  });

  // Click price level in order book -> fill form
  $("order-book-view").addEventListener("click", (e) => {
    const row = e.target.closest(".book-row");
    if (!row) return;
    $("ord-px").value = row.dataset.px;
    updateOrderPreview();
  });

  // Bar intervals
  $("interval-grp").addEventListener("click", async (e) => {
    const btn = e.target.closest(".tab-sm");
    if (!btn) return;
    state.interval = btn.dataset.iv;
    $("interval-grp").querySelectorAll(".tab-sm").forEach((b) => b.classList.toggle("active", b === btn));
    await refreshBars();
  });

  // Account bottom tabs
  $("acct-subtabs").addEventListener("click", (e) => {
    const btn = e.target.closest(".tab-sm");
    if (!btn) return;
    state.acctTab = btn.dataset.subtab;
    $("acct-subtabs").querySelectorAll(".tab-sm").forEach((b) => b.classList.toggle("active", b === btn));
    renderAccountTab();
  });
  $("btn-refresh-acct").addEventListener("click", async () => { await refreshAccountData(); renderAll(); });

  // Order side & inputs
  document.querySelectorAll(".side-btn").forEach((b) => {
    b.addEventListener("click", () => {
      state.orderSide = b.dataset.side;
      document.querySelectorAll(".side-btn").forEach((x) => x.classList.toggle("active", x === b));
      updateOrderFormAvailability();
      updateOrderPreview();
    });
  });
  ["ord-type", "ord-tif", "ord-post-only", "ord-px", "ord-qty"].forEach((id) => {
    $(id).addEventListener("input", () => { updateOrderFormAvailability(); updateOrderPreview(); });
    $(id).addEventListener("change", () => { updateOrderFormAvailability(); updateOrderPreview(); });
  });

  // Submit order
  $("order-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const px = parseStrictPositiveInt($("ord-px").value);
    const qty = parseStrictPositiveInt($("ord-qty").value);
    if (!px || !qty) {
      showFeedback("ord-feedback", false, "价格与手数必须为正整数。");
      return;
    }
    const idem = newIdemKey("ord");
    const body = {
      client_order_id: idem,
      instrument_id: state.instrumentId,
      account_id: state.accountId,
      side: state.orderSide,
      type: $("ord-type").value,
      tif: $("ord-tif").value,
      post_only: $("ord-post-only").checked,
      price_ticks: Number(px),
      qty_lots: Number(qty),
    };
    const btn = $("btn-submit-order");
    btn.disabled = true;
    try {
      const res = await apiFetch(`/api/v1/runs/${encodeURIComponent(state.runId)}/orders`, {
        method: "POST",
        headers: { "Idempotency-Key": idem },
        body: JSON.stringify(body),
      });
      const r = res.result || {};
      showFeedback("ord-feedback", true, `委托成功 ${r.order_id || res.command_id} · 状态 ${r.status || res.status} · 成交 ${r.filled_lots ?? 0} 手`);
      await refreshAllCurrentPage();
    } catch (err) {
      const d = err.data || {};
      showFeedback("ord-feedback", false, `拒单 [${d.code || err.status}]: ${d.message || err.message}`);
    } finally {
      updateOrderFormAvailability();
    }
  });

  // Delegated clicks: cancel order, view order, select task, toggle strategy
  document.body.addEventListener("click", async (e) => {
    const viewBtn = e.target.closest("[data-view-order]");
    if (viewBtn) { openOrderDrilldown(viewBtn.dataset.viewOrder); return; }

    const cxlBtn = e.target.closest("[data-cancel-order]");
    if (cxlBtn && !state.replayId) {
      const oid = cxlBtn.dataset.cancelOrder;
      try {
        await apiFetch(`/api/v1/runs/${encodeURIComponent(state.runId)}/orders/${encodeURIComponent(oid)}/cancel`, {
          method: "POST",
          headers: { "Idempotency-Key": newIdemKey("cxl") },
          body: JSON.stringify({ reason: "USER_CANCEL" }),
        });
        await refreshAllCurrentPage();
      } catch (err) { alert(`撤单失败: ${err.message}`); }
      return;
    }

    const tkEl = e.target.closest("[data-select-task]");
    if (tkEl) {
      state.selectedTaskId = tkEl.dataset.selectTask;
      syncUrlState();
      await refreshTasks();
      return;
    }

    const stBtn = e.target.closest("[data-toggle-strat]");
    if (stBtn && !state.replayId) {
      const sid = stBtn.dataset.toggleStrat;
      const enabled = stBtn.dataset.next === "true";
      try {
        await apiFetch(`/api/v1/runs/${encodeURIComponent(state.runId)}/strategies/${encodeURIComponent(sid)}/control`, {
          method: "POST",
          headers: { "Idempotency-Key": newIdemKey("st") },
          body: JSON.stringify({ enabled, cancel_open_orders: !enabled }),
        });
        await refreshStrategiesPage();
      } catch (err) { alert(`策略控制失败: ${err.message}`); }
    }
  });

  // Clock quick controls
  $("btn-play-pause").addEventListener("click", async () => {
    if (!state.runId || !state.runState) return;
    const action = state.runState.paused ? "RESUME" : "PAUSE";
    state.runState = await apiFetch(`/api/v1/runs/${encodeURIComponent(state.runId)}/control`, {
      method: "POST", body: JSON.stringify({ action }),
    });
    renderTopbar();
  });

  $("btn-step").addEventListener("click", async () => {
    if (!state.runId) return;
    state.runState = await apiFetch(`/api/v1/runs/${encodeURIComponent(state.runId)}/control`, {
      method: "POST", body: JSON.stringify({ action: "STEP", steps: 1 }),
    });
    await refreshAllCurrentPage();
  });

  $("speed-select").addEventListener("change", async (e) => {
    if (!state.runId) return;
    const v = e.target.value === "max" ? "max" : Number(e.target.value);
    state.runState = await apiFetch(`/api/v1/runs/${encodeURIComponent(state.runId)}/control`, {
      method: "POST", body: JSON.stringify({ action: "SET_SPEED", speed: v }),
    });
    renderTopbar();
  });

  // Task form & classroom template
  $("btn-fill-classroom-task").addEventListener("click", () => {
    $("tk-cid").value = `class-code-${Date.now().toString().slice(-4)}`;
    $("tk-kind").value = "CODE_EVAL";
    $("tk-wl").value = "classroom-code-100";
    $("tk-count").value = "100";
    $("tk-budget").value = "6000000";
    $("tk-quality").value = "7800";
    $("tk-dl-mins").value = "60";
    $("tk-insts").value = "FAST-202612,PRO-202612";
    $("tk-exts").value = "mock-fast,mock-pro";
    $("tk-allow-ext").checked = true;
    $("tk-allow-switch").checked = true;
    $("tk-policy").value = "DEADLINE";
  });

  $("task-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const nowMs = state.runState?.ts_ms || Date.now();
    const dlMins = Number($("tk-dl-mins").value || 60);
    const body = {
      client_task_id: $("tk-cid").value.trim(),
      account_id: state.accountId,
      kind: $("tk-kind").value,
      workload_id: $("tk-wl").value.trim(),
      target_count: Number($("tk-count").value),
      budget_u: Number(parseStrictPositiveInt($("tk-budget").value) || 0),
      deadline_ms: nowMs + dlMins * 60000,
      allowed_instruments: $("tk-insts").value.split(",").map((s) => s.trim()).filter(Boolean),
      allowed_external_models: $("tk-exts").value.split(",").map((s) => s.trim()).filter(Boolean),
      quality_min_bps: Number($("tk-quality").value),
      allow_external: $("tk-allow-ext").checked,
      allow_switch: $("tk-allow-switch").checked,
      max_parallel: Number($("tk-parallel").value),
      policy: $("tk-policy").value,
      max_child_lots: Number($("tk-maxlots").value),
      slippage_bps: 200,
      auto_sell_surplus: false,
    };
    try {
      const res = await apiFetch(`/api/v1/runs/${encodeURIComponent(state.runId)}/tasks`, {
        method: "POST",
        headers: { "Idempotency-Key": newIdemKey("tk") },
        body: JSON.stringify(body),
      });
      state.selectedTaskId = res.result?.task_id;
      showFeedback("tk-feedback", true, `任务已提交: ${state.selectedTaskId}（点击“继续”或推进时钟观察子单采购与推理核销）`);
      await refreshTasks();
    } catch (err) {
      const d = err.data || {};
      showFeedback("tk-feedback", false, `任务拒绝 [${d.code || err.status}]: ${d.message || err.message}`);
    }
  });

  $("btn-cancel-selected-task").addEventListener("click", async () => {
    if (!state.selectedTaskId || !state.runId) return;
    await apiFetch(`/api/v1/runs/${encodeURIComponent(state.runId)}/tasks/${encodeURIComponent(state.selectedTaskId)}/cancel`, {
      method: "POST",
      headers: { "Idempotency-Key": newIdemKey("tkcxl") },
      body: JSON.stringify({}),
    });
    await refreshTasks();
  });
  $("btn-refresh-tasks").addEventListener("click", refreshTasks);
  $("btn-refresh-strats").addEventListener("click", refreshStrategiesPage);

  // Control page: jump buttons
  document.querySelectorAll(".jump-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!state.runId || state.replayId) return;
      const targetMs = Date.parse(btn.dataset.iso);
      btn.disabled = true;
      try {
        state.runState = await apiFetch(`/api/v1/runs/${encodeURIComponent(state.runId)}/control`, {
          method: "POST",
          body: JSON.stringify({ action: "SEEK_FORWARD", target_ms: targetMs }),
        });
        await refreshAllCurrentPage();
      } catch (err) {
        alert(`快进失败: ${err.message}`);
      } finally {
        btn.disabled = false;
      }
    });
  });

  // Shock form defaults
  $("sh-kind").addEventListener("change", (e) => {
    const k = e.target.value;
    if (k === "PRICE_CUT") { $("sh-params").value = '{"cut_pct":50}'; $("sh-dur-mins").value = ""; }
    else if (k === "OUTAGE") { $("sh-params").value = "{}"; $("sh-dur-mins").value = "30"; $("sh-target").value = "mock-pro"; }
    else if (k === "RATE_LIMIT") { $("sh-params").value = '{"reduce_pct":75}'; $("sh-dur-mins").value = "60"; }
    else if (k === "WHALE_SWEEP") { $("sh-params").value = '{"qty_lots":12}'; $("sh-dur-mins").value = ""; $("sh-target").value = "FAST-202612"; }
    else if (k === "DEADLINE_RUSH") { $("sh-params").value = '{"jobs_per_h":4}'; $("sh-dur-mins").value = "60"; }
    else if (k === "MODEL_LAUNCH") { $("sh-params").value = '{"endpoint_id":"ext-new-v2","model":"pro-v2","in_u_per_mtok":15000000,"out_u_per_mtok":60000000,"quality_code_bps":9500}'; }
  });

  $("shock-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    let params = {};
    try { params = JSON.parse($("sh-params").value || "{}"); } catch { showFeedback("sh-feedback", false, "参数 JSON 格式错误"); return; }
    const durMins = $("sh-dur-mins").value.trim();
    const sid = `sh-${Date.now().toString().slice(-6)}`;
    const body = {
      shock_id: sid,
      kind: $("sh-kind").value,
      target_id: $("sh-target").value,
      effective_ms: 0,
      params,
    };
    if (durMins) body.duration_ms = Number(durMins) * 60000;
    try {
      await apiFetch(`/api/v1/runs/${encodeURIComponent(state.runId)}/shocks`, {
        method: "POST",
        headers: { "Idempotency-Key": newIdemKey("sh") },
        body: JSON.stringify(body),
      });
      showFeedback("sh-feedback", true, `冲击已生效: ${sid} (${body.kind} → ${body.target_id})`);
      await refreshAllCurrentPage();
    } catch (err) {
      showFeedback("sh-feedback", false, `注入失败: ${err.message}`);
    }
  });

  // Audit check
  $("btn-audit-check").addEventListener("click", async () => {
    try {
      const res = await apiFetch(`${apiBasePrefix()}/audit/check`);
      $("audit-box").textContent = JSON.stringify(res, null, 2);
    } catch (err) {
      $("audit-box").textContent = `审计查询失败: ${err.message}`;
    }
  });

  // Replay
  $("btn-start-replay").addEventListener("click", async () => {
    if (!state.runId) return;
    const tseq = Number($("rep-target-seq").value || state.runState?.last_seq || 0);
    try {
      const rep = await apiFetch("/api/v1/replays", {
        method: "POST",
        body: JSON.stringify({ source_run_id: state.runId, target_seq: tseq }),
      });
      wsClient.disconnect();
      state.replayId = rep.replay_id;
      live.reset();
      state.replayInfo = rep;
      $("btn-seek-replay").classList.remove("hidden");
      $("replay-info").textContent = `已进入只读回放 ${rep.replay_id} · 命令边界 actual_seq=${rep.actual_seq} / max_seq=${rep.max_seq}`;
      await refreshAllCurrentPage();
    } catch (err) {
      alert(`启动回放失败: ${err.message}`);
    }
  });

  $("btn-seek-replay").addEventListener("click", async () => {
    if (!state.replayId) return;
    const tseq = Number($("rep-target-seq").value || 0);
    const rep = await apiFetch(`/api/v1/replays/${encodeURIComponent(state.replayId)}/seek`, {
      method: "POST",
      body: JSON.stringify({ target_seq: tseq }),
    });
    state.replayInfo = rep;
    $("replay-info").textContent = `定位完成: requested=${rep.requested_seq} → actual_seq=${rep.actual_seq} / max_seq=${rep.max_seq}`;
    await refreshAllCurrentPage();
  });

  $("btn-exit-replay").addEventListener("click", async () => {
    state.replayId = null;
    state.replayInfo = null;
    $("btn-seek-replay").classList.add("hidden");
    $("replay-info").textContent = "";
    connectWs();
    await refreshAllCurrentPage();
  });

  setInterval(() => { if (state.runState?.live_enabled && !state.replayId) renderTopbar(); }, 1000);
  window.addEventListener("resize", () => throttledRender());
}

initApp();
