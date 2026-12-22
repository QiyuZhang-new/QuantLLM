import { formatBJ, formatBJTime, formatIC, formatRemaining, formatU, newIdemKey } from "/format.js";
import { actionText, bindChoices, decisionText, renderQuote } from "/comparison.js";
import { bindInventory } from "/inventory.js";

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
  const target = typeof name === "string" ? el(name) : name;
  target.replaceChildren(...rows.map(([title, value]) => {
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
  const quote = job.estimate?.comparison;
  if (quote) steps.unshift(["比价", quote.quoted_ms]);
  el("history").textContent = decisionText(quote);
  el("receipt").textContent = job.task_id ? "网关请求编号摘要 " + (job.gateway_request_id || "未报告") +
    "\n本地回执 " + (r.receipt_id || "—") : "";
  el("timeline").replaceChildren(...steps.map(([name, ts, skipped]) => {
    const item = document.createElement("li"), time = document.createElement("small");
    item.className = name === "待对账" || (name === "推理" && job.state === "DISPATCHED")
      ? "pending" : ts || skipped ? "done" : "";
    time.textContent = skipped ? "使用持仓" : ts ? formatBJTime(ts) : "—";
    item.append(name, time);
    return item;
  }));
  el("job").textContent = job.task_id ? job.model + " · " + job.task_id : "";
  el("state").textContent = labels[job.state] || job.state || "待提交";
  el("state").className = "badge " + (settled ? "ok" : job.state ? "running" : "");
  const reason = r.reason || job.reason;
  const fills = trades.map(t => t.trade_id + " · " + t.seller_account_id + " 卖出 " + t.qty_lots + " 手 × " + t.px_ticks + " ticks · 收入 " + formatU(t.turnover_u));
  if (reason && !settled) fills.push(labels[reason] || reason);
  el("fills").textContent = fills.join("\n");
  el("answer").textContent = job.answer || (job.state === "DISPATCHED" ? "等待模型返回…" :
    job.task_id ? "当前没有可显示的回答" : "提交后在这里查看回答");
  if (!job.task_id) {
    el("bill").textContent = "等待用量回执";
    return;
  }
  const u = job.reported, lots = trades.reduce((n, t) => n + t.qty_lots, 0);
  const ticks = trades.reduce((n, t) => n + t.qty_lots * t.px_ticks, 0);
  info("bill", [
    ["本次实际支出 · 虚拟资金", formatU(job.cost_u)], ["当前可用持仓", formatIC(job.position.free_ic)],
    ["实际成交均价", lots ? (ticks / lots).toLocaleString("en-US") + " ticks" : "无成交"],
    ["场内额外现金扣费", r.charged_u == null ? "—" : formatU(r.charged_u)],
    ["本次预留", formatIC(r.reserved_ic)], ["核销", settled ? formatIC(r.used_ic) : "—"],
    ["释放 / 到期", formatIC(r.released_ic) + " / " + formatIC(r.expired_ic)],
    ["上游实际费用", "未知 · 未报告"],
    ...(job.upstream_credit == null ? [] : [["上游报告权益用量", job.upstream_credit + " credit"]]),
    [job.simulated_gateway ? "模拟回执 · 输入 / 输出" : "上游实测 · 输入 / 输出", u ? u.total_input + " / " + u.output_tokens + " tokens" : "—"],
    ["其中缓存命中", u?.cache_reported ? u.cached_input + " tokens" : "未报告"],
  ]);
}

export function bindLive(state, api, prefix) {
  let generation = 0, market, preview, key, activeJob, timer, busy = false;
  const choices = bindChoices(invalidate);
  const allowed = () => state.runState?.live_enabled && !state.replayId &&
    state.auth.role !== "observer" && state.accountId === "BUYER";
  const here = () => allowed() && state.page === "live";
  const post = (path, body, idem = newIdemKey()) => api(prefix() + "/live/" + path, {
    method: "POST", body: JSON.stringify(body), headers: { "Idempotency-Key": idem },
  });
  const inventory = bindInventory({post, here, refresh, poll, info});
  function invalidate() {
    preview = null;
    key = null;
    el("confirm").disabled = true;
    el("confirm").textContent = "请先试算";
    el("rows").replaceChildren();
    el("why").textContent = "先试算各模型买齐所需额度的总支出。";
    el("detail").textContent = el("snapshot").textContent = "";
    el("quote").textContent = "按冷输入预留，1 手 = 1,000 IC，1 tick = 100 u/手";
    el("error").textContent = "";
  }
  function reset() {
    ++generation;
    clearTimeout(timer);
    busy = false;
    activeJob = market = null;
    inventory.reset();
    el("form").reset();
    choices.reset();
    el("steps").classList.add("hidden");
    el("action").textContent = "";
    el("used").value = "";
    el("model").replaceChildren();
    el("market").replaceChildren();
    el("pending").replaceChildren();
    el("recent").replaceChildren();
    el("recent-label").classList.add("hidden");
    el("review").classList.add("hidden");
    el("contract").textContent = "";
    el("supply").textContent = "";
    el("estimate").disabled = false;
    invalidate();
    draw();
  }
  function showMarket() {
    const m = market?.models.find(i => i.instrument_id === el("model").value);
    if (!m) return;
    el("target").textContent = "操作 " + m.model;
    const s = m.light;
    el("supply").textContent = s ? "LIGHT " + (market.simulated_gateway && !market.autonomous ? "课堂预测" : "临期预测") +
      " · 自用 " + formatIC(s.forecast_ic) + " · 安全库存 " + formatIC(s.safety_ic) +
      " · 闲置 " + formatIC(s.surplus_ic) + " · 已挂 " + formatIC(s.order_ic) : "";
    const levels = rows => rows.map(a => a.price_ticks + " × " + a.qty_lots).join(" · ") || "暂无报价";
    el("contract").textContent = m.instrument_id + " · " + (m.verified ? "本盘已核销验证" : "仅目录可见") +
      " · " + formatBJ(market.expiry_ms) + " 到期 · 剩余 " + formatRemaining(market.expiry_ms - Date.now());
    info("market", [
      ["可用额度 / 冻结", formatIC(m.position.free_ic) + " / " + formatIC(m.position.call_ic + m.position.order_ic)],
      ["虚拟可用资金", formatU(market.cash_free_u)],
      ["卖盘 · ticks × 手", levels(m.asks)], ["买盘 · ticks × 手", levels(m.bids)],
    ]);
  }
  async function refresh() {
    const g = generation;
    const data = await api(prefix() + "/live");
    if (g !== generation || !here()) return;
    market = data;
    const demo = data.simulated_gateway;
    el("steps").classList.toggle("hidden", data.profile === "paper");
    el("controls").classList.toggle("hidden", !demo || state.auth.role !== "operator");
    inventory.updateMarket(data);
    el("profile").textContent = (demo ? "课堂 · 回环模拟网关" : "PAPER · 真实推理") +
      (data.autonomous ? " · 自主报价开启" : demo ? " · 仅分步触发" : " · 虚拟资金");
    el("badge").textContent = demo ? "模拟网关 · BUYER" : "真实调用 · BUYER";
    el("warning").textContent = demo ? "仅访问本机模拟模型。虚拟资金采购，按模拟回执核销 IC。" :
      "发送将消耗真实上游权益。采购使用虚拟资金，调用核销 IC。请勿输入密钥。";
    el("example").classList.toggle("hidden", !demo || data.models.length !== 2);
    choices.populate(data.models);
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
    inventory.display(result);
    busy = ["DISPATCHED", "RESERVED"].includes(result.state);
    el("estimate").disabled = busy;
    clearTimeout(timer);
    if (busy) timer = setTimeout(() => poll(result.task_id).catch(error), 600);
    else refresh().catch(error);
  }
  function activate() {
    el("tab").textContent = state.runState?.simulated_gateway ? "模拟推理" : "真实推理";
    el("tab").classList.toggle("hidden", !allowed());
    if (state.page === "live" && state.runId && !allowed()) {
      document.querySelector('[data-page="terminal"]').click();
    }
    if (!here()) return;
    refresh().catch(error);
    if (activeJob) poll(activeJob).catch(error);
  }
  el("form").addEventListener("input", e => {
    if (e.target !== el("model") || !choices.comparing()) invalidate();
  });
  el("model").addEventListener("change", showMarket);
  el("example").onclick = () => {
    if (busy || !market?.simulated_gateway) return;
    choices.example();
    showMarket();
  };
  el("controls").onclick = async event => {
    const action = event.target.dataset.action;
    if (!here() || busy || !action || state.auth.role !== "operator") return;
    const m = market.models.find(i => i.instrument_id === el("model").value);
    if (!m) return;
    const g = generation;
    const buttons = el("controls").querySelectorAll("button");
    buttons.forEach(b => b.disabled = true);
    try {
      const data = await post("actions", { action, instrument_id: m.instrument_id });
      if (g !== generation || !here()) return;
      await refresh();
      if (g !== generation || !here()) return;
      const current = market.models.find(i => i.instrument_id === m.instrument_id);
      el("action").textContent = actionText(data, m.model, m.asks, current.asks);
      if (preview?.quote_id) el("error").textContent = "盘口已更新，表内保留原报价。确认时将复核。";
      else invalidate();
    } catch (e) { if (g === generation) error(e); }
    finally { buttons.forEach(b => b.disabled = false); }
  };
  function enableConfirm(body, model, amount) {
    preview = body;
    key = newIdemKey("live");
    el("confirm").disabled = false;
    el("confirm").textContent = "确认 " + model + (body.quote_id ? " · 最多 " : " · 预计 ") +
      formatU(amount) + (market.simulated_gateway ? " · 模拟调用一次" : " · 真实调用一次");
  }
  function showComparison(body, q, change) {
    invalidate();
    renderQuote(q, change);
    const best = q.candidates.find(r => r.instrument_id === q.recommended_id);
    if (!best) return;
    info("quote", [["预计冻结", formatIC(best.required_ic)], ["推荐补仓", best.buy_lots + " 手"]]);
    enableConfirm({...body, quote_id: q.quote_id, instrument_id: q.recommended_id, max_cost_u: q.max_cost_u},
      best.model, q.max_cost_u);
  }
  el("form").addEventListener("submit", async event => {
    event.preventDefault();
    if (!here() || busy || !market) return;
    invalidate();
    const g = generation;
    const compare = choices.comparing();
    const body = {
      ...(compare ? choices.params() : {instrument_id: el("model").value}), prompt: el("prompt").value,
      budget_u: Number(el("budget").value), max_price_ticks: Number(el("limit").value),
      output_cap: Number(el("cap").value), auto_buy: el("buy").checked,
    };
    preview = body;
    try {
      const p = await post(compare ? "quotes" : "estimate", body);
      if (g !== generation || preview !== body || !here()) return;
      if (compare) return showComparison(body, p);
      info("quote", [["预计冷输入上限", p.input_upper + " tokens"], ["预计冻结", formatIC(p.required_ic)],
        ["需要买入", p.buy_lots + " 手"], ["预计虚拟采购成本", p.estimated_cost_u == null ? "深度不足" : formatU(p.estimated_cost_u)]]);
      if (p.reason) el("error").textContent = labels[p.reason] || p.reason;
      else enableConfirm(body, el("model").selectedOptions[0].text, p.estimated_cost_u);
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
      const result = await post(body.quote_id ? "confirm" : "calls", { ...body, confirm_live: true }, requestKey);
      if (g !== generation) return;
      key = null;
      preview = null;
      el("confirm").textContent = "已提交 · 查看交割进度";
      display(result);
    } catch (e) {
      if (g !== generation) return;
      busy = false;
      el("estimate").disabled = false;
      if (e.data?.code === "REQUOTE_REQUIRED" && preview === body) {
        showComparison(body, e.data.details.quote, e.data.details.reason);
        refresh().catch(error);
        return;
      }
      el("confirm").disabled = preview !== body;
      error(e);
    }
  });
  el("refresh").onclick = () => refresh().catch(error);
  el("pending").onchange = el("recent").onchange = event => {
    const id = event.target.value;
    el("used").value = "";
    if (!id || busy) return;
    inventory.reset();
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
