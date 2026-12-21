import { formatBJ, formatBJTime, formatIC, formatU, newIdemKey } from "/format.js";

const el = name => document.getElementById("live-" + name);
const labels = {
  DISPATCHED: "推理中", FAILED: "未派发", SETTLED: "已核销", RELEASED: "已释放",
  PENDING_RECONCILIATION: "待对账", RESERVED: "已冻结",
  PRICE_LIMIT: "最高价低于所需卖价", INSUFFICIENT_IC: "持仓不足，请允许自动买入",
  INSUFFICIENT_DEPTH: "可售手数不足", BUDGET_OR_CASH_EXCEEDED: "超出预算或可用资金",
  PARTIAL_FILL: "成交不足，保留已购额度", HTTP_429: "网关限流，未重试",
  OVER_USAGE: "实耗超过冻结额度", TIMEOUT: "网关超时", MISSING_USAGE: "缺少用量",
  BAD_USAGE: "用量异常", ESTIMATED_USAGE: "网关仅提供估算用量",
};

function info(name, rows) {
  el(name).replaceChildren(...rows.map(([title, value]) => {
    const cell = document.createElement("div");
    cell.className = "muted";
    const strong = document.createElement("strong");
    strong.textContent = value;
    cell.append(title, strong);
    return cell;
  }));
}

function draw(job = {}) {
  const r = job.reservation || {}, trades = job.trades || [], orders = job.orders || [];
  const settled = job.state === "SETTLED", pending = job.state === "PENDING_RECONCILIATION";
  const steps = [
    ["采购", orders.length ? orders[0].accepted_ts_ms : null, job.estimate?.buy_lots === 0],
    ["成交", trades[0]?.ts_ms, job.estimate?.buy_lots === 0],
    ["冻结", r.reserved_ts_ms], ["推理", r.dispatched_ts_ms],
    [pending ? "待对账" : r.released_seq ? "释放" : "核销", r.settled_ts_ms || r.released_ts_ms || r.reconcile_ts_ms],
  ];
  el("timeline").replaceChildren(...steps.map(([name, ts, skipped], i) => {
    const item = document.createElement("li"), time = document.createElement("small");
    item.className = (i === 4 && pending) || (i === 3 && job.state === "DISPATCHED")
      ? "pending" : ts || skipped ? "done" : "";
    time.textContent = skipped ? "使用持仓" : ts ? formatBJTime(ts) : "—";
    item.append(name, time);
    return item;
  }));
  el("job").textContent = job.task_id ? job.model + " · " + job.task_id : "";
  el("state").textContent = labels[job.state] || job.state || "待提交";
  el("state").className = "badge " + (settled ? "ok" : job.state ? "running" : "");
  const reason = r.reason || job.reason;
  const fills = trades.map(t => t.trade_id + " · " + t.qty_lots + " 手 × " + t.px_ticks + " ticks · " + formatU(t.turnover_u));
  if (reason && !settled) fills.push(labels[reason] || reason);
  el("fills").textContent = fills.join("\n");
  el("answer").textContent = job.answer || (job.state === "DISPATCHED" ? "等待模型返回…" :
    job.task_id ? "当前没有可显示的回答" : "提交后在这里查看回答");
  if (!job.task_id) {
    el("bill").textContent = "等待用量回执";
    return;
  }
  const u = job.reported;
  info("bill", [
    ["虚拟采购成本", formatU(job.cost_u)], ["可用持仓", formatIC(job.position.free_ic)],
    ["本次预留", formatIC(r.reserved_ic)], ["核销", settled ? formatIC(r.used_ic) : "—"],
    ["释放 / 到期", formatIC(r.released_ic) + " / " + formatIC(r.expired_ic)],
    ["上游权益用量", job.upstream_credit == null ? "费用未报告" : job.upstream_credit + " credit"],
    ["上游报告输入 / 输出", u ? u.total_input + " / " + u.output_tokens + " tokens" : "—"],
    ["其中缓存命中", u?.cache_reported ? u.cached_input + " tokens" : "未报告"],
  ]);
}

export function bindLive(state, api, prefix) {
  let generation = 0, market, preview, key, activeJob, timer, busy = false;
  const allowed = () => state.runState?.live_enabled && !state.replayId &&
    state.auth.role !== "observer" && state.accountId === "BUYER";
  const here = () => allowed() && state.page === "live";
  const post = (path, body, idem = newIdemKey()) => api(prefix() + "/live/" + path, {
    method: "POST", body: JSON.stringify(body), headers: { "Idempotency-Key": idem },
  });
  function invalidate() {
    preview = null;
    key = null;
    el("confirm").disabled = true;
    el("quote").textContent = "按冷输入预留，1 手 = 1,000 IC，1 tick = 100 u/手";
    el("error").textContent = "";
  }
  function reset() {
    ++generation;
    clearTimeout(timer);
    busy = false;
    activeJob = market = null;
    el("form").reset();
    el("used").value = "";
    el("model").replaceChildren();
    el("market").replaceChildren();
    el("pending").replaceChildren();
    el("recent").replaceChildren();
    el("recent-label").classList.add("hidden");
    el("review").classList.add("hidden");
    el("contract").textContent = "";
    el("estimate").disabled = false;
    invalidate();
    draw();
  }
  function showMarket() {
    const m = market?.models.find(i => i.instrument_id === el("model").value);
    if (!m) return;
    const ask = m.asks[0];
    el("contract").textContent = m.instrument_id + " · 到期 " + formatBJ(market.expiry_ms);
    info("market", [
      ["可用额度", formatIC(m.position.free_ic)], ["已冻结", formatIC(m.position.call_ic)],
      ["卖一", ask ? ask.price_ticks + " ticks · " + ask.qty_lots + " 手" : "暂无报价"],
      ["虚拟资金", formatU(market.cash_free_u)],
    ]);
  }
  async function refresh() {
    const g = generation;
    const data = await api(prefix() + "/live");
    if (g !== generation || !here()) return;
    market = data;
    const previous = el("model").value;
    el("model").replaceChildren(...market.models.map(m => new Option(m.model, m.instrument_id)));
    if (market.models.some(m => m.instrument_id === previous)) el("model").value = previous;
    if (!market.models.length) el("error").textContent = "当前运行没有可用模型";
    showMarket();
    el("recent-label").classList.toggle("hidden", !data.recent.length);
    el("recent").replaceChildren(new Option("查看历史交割", ""), ...data.recent.map(t => new Option(t, t)));
    if (data.recent.includes(activeJob)) el("recent").value = activeJob;
    const id = el("pending").value;
    el("pending").replaceChildren(new Option("选择待对账任务", ""), ...market.pending.map(t => new Option(t, t)));
    if (market.pending.includes(id)) el("pending").value = id;
    el("review").classList.toggle("hidden", !market.pending.length);
    el("resolve").classList.toggle("hidden", state.auth.role !== "operator");
  }
  function error(e) { el("error").textContent = e.message; }
  async function poll(id) {
    const g = generation;
    const result = await api(prefix() + "/live/calls/" + encodeURIComponent(id));
    if (generation !== g || activeJob !== id || !here()) return;
    display(result);
  }
  function display(result) {
    if (!here()) {
      activeJob = result.task_id;
      return;
    }
    activeJob = result.task_id;
    draw(result);
    busy = ["DISPATCHED", "RESERVED"].includes(result.state);
    el("estimate").disabled = busy;
    clearTimeout(timer);
    if (busy) timer = setTimeout(() => poll(result.task_id).catch(error), 600);
    else refresh().catch(error);
  }
  function activate() {
    el("tab").classList.toggle("hidden", !allowed());
    if (state.page === "live" && state.runId && !allowed()) {
      document.querySelector('[data-page="terminal"]').click();
    }
    if (!here()) return;
    refresh().catch(error);
    if (activeJob) poll(activeJob).catch(error);
  }
  el("form").addEventListener("input", invalidate);
  el("model").addEventListener("change", showMarket);
  el("form").addEventListener("submit", async event => {
    event.preventDefault();
    if (!here() || busy) return;
    invalidate();
    const g = generation;
    const body = {
      instrument_id: el("model").value, prompt: el("prompt").value,
      budget_u: Number(el("budget").value), max_price_ticks: Number(el("limit").value),
      output_cap: Number(el("cap").value), auto_buy: el("buy").checked,
    };
    preview = body;
    try {
      const p = await post("estimate", body);
      if (g !== generation || preview !== body || !here()) return;
      info("quote", [["预计冷输入上限", p.input_upper + " tokens"], ["预计冻结", formatIC(p.required_ic)],
        ["需要买入", p.buy_lots + " 手"], ["预计虚拟采购成本", p.estimated_cost_u == null ? "深度不足" : formatU(p.estimated_cost_u)]]);
      if (p.reason) el("error").textContent = labels[p.reason] || p.reason;
      else {
        key = newIdemKey("live");
        el("confirm").disabled = false;
      }
    } catch (e) { if (preview === body) error(e); }
  });
  el("confirm").addEventListener("click", async () => {
    if (!here() || busy || !preview || !key) return;
    const g = generation;
    const body = preview, requestKey = key;
    busy = true;
    el("confirm").disabled = el("estimate").disabled = true;
    el("error").textContent = "";
    try {
      const result = await post("calls", { ...body, confirm_live: true }, requestKey);
      if (g !== generation) return;
      key = null;
      preview = null;
      display(result);
    } catch (e) {
      if (g !== generation) return;
      busy = false;
      el("estimate").disabled = false;
      el("confirm").disabled = preview !== body;
      error(e);
    }
  });
  el("refresh").onclick = () => refresh().catch(error);
  el("pending").onchange = el("recent").onchange = event => {
    const id = event.target.value;
    el("used").value = "";
    if (!id || busy) return;
    invalidate();
    if (event.target === el("recent")) el("pending").value = id;
    activeJob = id;
    poll(id).catch(error);
  };
  el("resolve").onsubmit = async event => {
    event.preventDefault();
    const id = el("pending").value;
    const used_ic = Number(el("used").value);
    if (!here() || busy || !id || activeJob !== id || state.auth.role !== "operator") return;
    if (!window.confirm("已核实网关记录，确认核销 " + used_ic + " IC 并释放其余额度？")) return;
    const g = generation;
    try {
      const result = await post("calls/" + encodeURIComponent(id) + "/reconcile", { used_ic, confirmed: true });
      if (g === generation) display(result);
    } catch (e) { error(e); }
  };
  setInterval(() => {
    if (here() && !document.hidden) refresh().catch(error);
  }, 10000);
  draw();
  return { reset, activate };
}
