import { formatBJTime, formatIC, formatU, newIdemKey } from "/format.js";

const el = id => document.getElementById("inv-" + id);
const live = id => document.getElementById("live-" + id);
const scaled = n => (n / 10000).toLocaleString("en-US", {maximumFractionDigits: 4}) + " u";
const levels = rows => rows.map(o => o.price_ticks + " × " + o.qty_lots).join("、") || "无";
const labels = {
  NO_BIDS: "当前无买盘，无法立即变现", SELL_PRICE_LIMIT: "买盘低于最低卖价",
  SELF_TRADE: "本人挂单阻断后续成交", SAFETY_STOCK: "扣除安全库存后不足一手",
  NO_WHOLE_LOT: "可用额度不足一整手", PRICE_LIMIT: "卖盘超过补仓限价", NO_CASH: "卖后可用现金不足",
  BUDGET_EXCEEDED: "超出补仓预算", INSUFFICIENT_DEPTH: "补仓卖盘不足", EXPIRED: "合约已到期",
  MARKET_CLOSED: "市场已关闭", ACCOUNT_DISABLED: "账户已停用", ENDPOINT_UNAVAILABLE: "模型不可用",
  ALREADY_SOLD: "本任务已经转售", CONTEXT_OR_OUTPUT_CAP: "超过模型上下文或输出上限",
  PRICE_OUT_OF_RANGE: "最低卖价超过风控上限",
  ORDER_SIZE_LIMIT: "补仓手数超出单笔风控上限",
};

export function bindInventory({post, here, refresh, poll, info}) {
  let job, market, current, selected, key, revision = 0;

  function clear() {
    revision++;
    current = selected = key = null;
    el("preview").classList.add("hidden");
    el("error").textContent = "";
    el("percent").textContent = (Number(el("prob").value) / 100).toFixed(2) + "%";
    el("quote").textContent = el("custom").checked ? "按上方消息试算" : "复用本次预留并试算";
    el("confirm").disabled = true;
    el("confirm").textContent = "请选择要卖的手数";
  }
  function reset() {
    job = null;
    el("panel").classList.add("hidden");
    el("form").reset();
    el("controls").disabled = false;
    el("receipt").textContent = "";
    clear();
  }
  function flows(f) {
    info(el("actual"), [["累计采购", formatU(f.purchases_u)], ["转售回款", formatU(f.resale_u)],
      ["场内额外扣费", formatU(f.charged_u)], ["实际净支出", formatU(f.net_u)],
      ["可用", formatIC(f.free_ic)], ["挂单 / 调用冻结", f.order_ic + " / " + f.call_ic + " IC"],
      ["累计核销", formatIC(f.used_ic)], ["到期作废", formatIC(f.expired_ic)]]);
  }
  function updateMarket(data) {
    market = data;
    if (!job || !market) return;
    const m = market.models.find(m => m.instrument_id === job.instrument_id);
    el("book").textContent = m ? "当前盘口 · ticks × 手　买 " + levels(m.bids) + "　卖 " + levels(m.asks) : "目录暂不可用";
    const bid = market.classroom_bid;
    const visible = market.simulated_gateway && bid?.model === job.model;
    el("bid").classList.toggle("hidden", !visible);
    if (visible) el("bid").textContent = "课堂 · WHALE 挂买单 " + bid.price_ticks + " × " + bid.qty_lots;
  }
  function display(result) {
    if (result.state !== "SETTLED") return reset();
    if (job?.task_id !== result.task_id) {
      reset();
      el("max").value = result.max_price_ticks;
      el("budget").value = result.budget_u;
    }
    job = result;
    const sale = result.inventory_sale;
    el("panel").classList.remove("hidden");
    el("form").classList.toggle("hidden", !!sale);
    el("model").textContent = result.model + " · " + result.instrument_id;
    flows(result.flows);
    updateMarket(market);
    if (sale) {
      clear();
      const d = sale.decision;
      el("receipt").textContent = [
        "已成交 · " + sale.order_id + " · LIMIT FOK · 最低 " + sale.order.price_ticks + " ticks/手",
        ...sale.trades.map(t => t.trade_id + " · " + t.buyer_account_id + " 买入 " + t.qty_lots +
          " 手 × " + t.px_ticks + " ticks · " + formatU(t.turnover_u)),
        "实际回款 " + formatU(sale.proceeds_u) + " · 成交后可用 " + formatIC(sale.remaining_ic) +
          " · 当时净支出 " + formatU(sale.net_u),
        "报价 #" + d.asof_seq + " · 再来概率 " + d.constraints.p_bps / 100 + "% · 预留 " + formatIC(d.required_ic) +
          " · 当时预计净支出 " + scaled(d.expected_net_x10000),
        "只转移额度所有权。未自动补仓或调用模型。",
      ].join("\n");
    }
  }
  function params() {
    const req = {task_id: job.task_id, instrument_id: job.instrument_id, p_bps: Number(el("prob").value),
      safety_ic: Number(el("safety").value), min_price_ticks: Number(el("min").value),
      max_price_ticks: Number(el("max").value), budget_u: Number(el("budget").value)};
    if (el("custom").checked) req.next_request = {prompt: live("prompt").value, output_cap: Number(live("cap").value)};
    return req;
  }
  function select(row) {
    selected = row;
    key = newIdemKey("inventory");
    el("confirm").disabled = !row.sell_lots;
    el("confirm").textContent = row.sell_lots ?
      "确认卖出 " + job.model + " " + row.sell_lots + " 手 · 最低 " + current.req.min_price_ticks +
      " ticks/手 · 至少收回 " + formatU(row.proceeds_u) : "已选择保留 · 不发委托";
    el("levels").textContent = "立即卖出 " + levels(row.sell_levels) + "　若再来则补仓 " +
      (row.rebuy_block ? labels[row.rebuy_block] || row.rebuy_block : levels(row.buy_levels)) + "。仅卖出需确认。";
  }
  function render(req, q) {
    clear();
    current = {req, q};
    flows(q.flows);
    el("preview").classList.remove("hidden");
    el("details").textContent = "行情 #" + q.asof_seq + " · 有效至 " + formatBJTime(q.expires_ms) +
      " · 下次预留 " + formatIC(q.required_ic) + " · 可成交买盘 " + q.bid_depth_lots + " 手";
    const winner = q.recommended_lots;
    const headline = winner == null ? "" : winner ? "推荐卖 " + winner + " 手。" : "推荐保留。";
    const advantage = q.advantage_x10000;
    el("why").textContent = headline + (advantage > 0 ? "预计比次优方案少花 " + scaled(advantage) + "。" : q.explanation) +
      (q.sell_block ? " " + (labels[q.sell_block] || q.sell_block) + "。" : "");
    const ratio = q.break_even;
    const notes = [];
    if (ratio) {
      const [hold, sell] = q.plans;
      const expression = row => formatU(q.flows.net_u - row.proceeds_u) +
        (row.rebuy_u ? " + " + formatU(row.rebuy_u) + " × p" : "");
      notes.push("保留 " + expression(hold) + "，卖一手 " + expression(sell) + "。");
      notes.push("分界点 " + ratio.numerator + "/" + ratio.denominator + " ≈ " +
        (100 * ratio.numerator / ratio.denominator).toFixed(2) + "%，低于它卖一手，达到或超过就保留。");
    } else if (q.threshold_case === "NO_ADDED_COST") notes.push("卖出不增加补仓成本，没有分界点。");
    else if (q.threshold_case === "ABOVE_ONE") notes.push("回款超过补仓增量，分界点高于 100%。");
    if (!req.p_bps) notes.push("概率为零，补仓约束不影响选择。");
    el("threshold").textContent = notes.join(" ");
    el("rows").replaceChildren(...q.plans.map(row => {
      const tr = document.createElement("tr"), title = row.sell_lots ? "卖 " + row.sell_lots + " 手" : "保留";
      const cell = tr.insertCell();
      if (row.reason) {
        tr.className = "muted";
        cell.textContent = title;
      } else {
        const radio = document.createElement("input"), label = document.createElement("label");
        radio.type = "radio";
        radio.name = "inventory-choice";
        radio.value = row.sell_lots;
        radio.onchange = () => select(row);
        label.className = "live-check";
        label.append(radio, title);
        cell.append(label);
        if (winner === row.sell_lots) tr.className = "best";
      }
      const diff = row.vs_hold_x10000;
      for (const value of [formatU(row.proceeds_u), formatIC(row.remaining_ic),
        row.buy_lots + " 手 · " + (row.rebuy_u == null ? "—" : formatU(row.rebuy_u)),
        row.reason ? labels[row.reason] || row.reason : scaled(row.expected_net_x10000),
        diff == null ? "—" : diff === 0 ? "持平" : (diff < 0 ? "少花 " : "多花 ") + scaled(Math.abs(diff))]) {
        tr.insertCell().textContent = value;
      }
      return tr;
    }));
    el("levels").textContent = "累计期望净支出 = 已付净额 − 回款 + 再来概率 × 补仓成本。保留无需提交。";
  }
  async function preview() {
    if (!job || !here() || el("controls").disabled || !el("form").reportValidity()) return;
    clear();
    const id = revision, req = params();
    try {
      const q = await post("inventory/quote", req);
      if (id === revision && here()) render(req, q);
    } catch (e) { if (id === revision) el("error").textContent = e.message; }
  }
  el("form").onsubmit = e => { e.preventDefault(); preview(); };
  el("form").oninput = e => { if (e.target.type !== "radio") clear(); };
  for (const name of ["prompt", "cap"]) live(name).addEventListener("input", () => {
    if (el("custom").checked && !el("controls").disabled) clear();
  });
  el("prob").onchange = preview;
  for (const name of ["low", "high"]) el(name).onclick = () => {
    el("prob").value = el(name).dataset.bps;
    preview();
  };
  el("bid").onclick = async () => {
    if (!job || !here() || !market?.simulated_gateway) return;
    clear();
    const id = revision;
    el("controls").disabled = true;
    try {
      await post("actions", {action: "INVENTORY_BID", instrument_id: job.instrument_id});
      await refresh();
      if (id === revision) {
        el("controls").disabled = false;
        await preview();
      }
    } catch (e) { if (id === revision) el("error").textContent = e.message; }
    finally { if (id === revision) el("controls").disabled = false; }
  };
  el("confirm").onclick = async () => {
    if (!here() || !current || !selected?.sell_lots || el("controls").disabled) return;
    const {req, q} = current, id = revision;
    el("controls").disabled = true;
    el("error").textContent = "";
    try {
      const sale = await post("inventory/confirm", {...req, quote_id:q.quote_id, sell_lots:selected.sell_lots,
        min_proceeds_u:selected.proceeds_u, confirm_sale:true}, key);
      if (id !== revision || !here()) return;
      el("controls").disabled = false;
      display({...job, inventory_sale:sale});
      await poll(req.task_id);
    } catch (e) {
      if (id !== revision) return;
      el("controls").disabled = false;
      if (e.data?.code === "REQUOTE_REQUIRED") {
        render(req, e.data.details.quote);
        el("error").textContent = "报价已更新，本次未发委托。请重新选择手数并确认。";
        refresh().catch(() => {});
      } else el("error").textContent = e.message;
    } finally { if (id === revision) el("controls").disabled = false; }
  };
  el("next").onclick = () => {
    if (!job || !here() || el("controls").disabled) return;
    live("mode").value = "single";
    live("mode").dispatchEvent(new Event("input", {bubbles:true}));
    live("mode").dispatchEvent(new Event("change"));
    live("model").value = job.instrument_id;
    live("model").dispatchEvent(new Event("change"));
    live("limit").value = el("max").value;
    live("budget").value = el("budget").value;
    live("form").scrollIntoView({block:"center"});
    live("form").requestSubmit();
  };
  return {display, reset, updateMarket};
}
