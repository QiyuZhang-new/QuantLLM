import { formatBJTime, formatIC, formatU } from "/format.js";

const el = name => document.getElementById("live-" + name);
const reasons = {
  BUDGET_EXCEEDED: "超出预算", NO_CASH: "可用资金不足", ACCOUNT_DISABLED: "账户停用",
  PRICE_LIMIT: "超出最高单价", SELF_TRADE: "本人卖单阻断撮合", INSUFFICIENT_IC: "不允许补仓",
  INSUFFICIENT_DEPTH: "卖盘不足", EXPIRED: "合约已到期", MARKET_CLOSED: "市场已关闭",
  LIVE_DISABLED: "推理未启用", NOT_IN_WHITELIST: "不在授权目录", ENDPOINT_UNHEALTHY: "端点不可用",
  RESERVATION_LIMIT: "预留数已达上限", CONTEXT_OR_OUTPUT_CAP: "超过上下文或输出上限",
  MODEL_CHANGED: "推荐模型已变", REQUEST_CHANGED: "确认条件已变", QUOTE_EXPIRED: "报价已过期",
  COST_INCREASED: "采购额上涨", UNKNOWN_QUOTE: "报价已失效", NO_ROUTE: "没有可行模型",
};
const reason = code => reasons[code] || (/RPM|TPM|INFLIGHT|RATE_LIMIT/.test(code) ? "请求或用量受限" : code);
const levels = orders => orders.map(o => o.price_ticks + " × " + o.qty_lots).join(" → ");
const cost = row => row.estimated_cost_u == null ? "—" : formatU(row.estimated_cost_u);

export function renderQuote(q, change) {
  const winner = q.candidates.find(r => r.instrument_id === q.recommended_id);
  el("snapshot").textContent = (winner ? "预计冻结 " + formatIC(winner.required_ic) + " · " : "") +
    "行情 #" + q.asof_seq + " · 有效至 " + formatBJTime(q.expires_ms);
  el("why").textContent = q.explanation;
  const detail = [];
  el("rows").replaceChildren(...q.candidates.map(r => {
    const tr = document.createElement("tr"), a = r.best_ask, avg = r.average_ticks;
    const best = q.recommended_id === r.instrument_id;
    tr.className = best ? "best" : r.reason ? "muted" : "";
    const price = avg ? (avg.sum_ticks / avg.lots).toLocaleString("en-US", {maximumFractionDigits: 2}) : "—";
    const cells = [
      (best ? "推荐 · " : "") + r.model + "\n" + (a ? a.price_ticks + " × " + a.qty_lots : "无卖盘"),
      r.free_ic + " / " + (r.missing_ic ?? "—"),
      r.reason ? reason(r.reason) : levels(r.orders) || "使用持仓",
      price + " / " + (r.worst_ticks ?? "—"), cost(r) + "\n" + formatU(r.premium_u),
      r.score_u == null ? "—" : formatU(r.score_u),
    ];
    for (const text of cells) tr.insertCell().textContent = text;
    if (r.orders.length > 1) {
      const [first, second] = r.orders;
      detail.push(r.model + " 首档只够 " + first.qty_lots + " 手，第 " + (first.qty_lots + 1) +
        " 手要 " + second.price_ticks + " ticks。");
    }
    if (r.reason && r.executable_lots != null && r.executable_lots < r.buy_lots)
      detail.push(r.model + " 需补 " + r.buy_lots + " 手，最多成交 " + r.executable_lots + " 手，本次不采购。");
    return tr;
  }));
  el("detail").textContent = [...detail, "报价 " + q.quote_id + " · 各档按限价 IOC 采购"].join("\n");
  el("error").textContent = change ? reason(change) + "。本次零买单、零派发。已重新报价，请核对后再确认。" : "";
}

export function decisionText(q) {
  if (!q) return "";
  return [
    (q.task_kind === "CODE" ? "代码" : "文档") + " · 行情 #" + q.asof_seq + " · " + q.quote_id,
    q.explanation,
    ...q.candidates.map(r => (r.instrument_id === q.recommended_id ? "确认 " : "同快照备选 ") + r.model +
      " · " + cost(r) + (r.reason ? " · " + reason(r.reason) : " · " + (levels(r.orders) || "使用持仓") +
      " · 偏好 " + formatU(r.premium_u) + " · 评分 " + formatU(r.score_u))),
  ].join("\n");
}

export function actionText(response, model, previous, current) {
  const book = rows => levels(rows) || "无卖盘";
  const text = [model + " 卖盘  " + book(previous) + "  →  " + book(current)];
  for (const d of response.decisions) {
    const f = d.features;
    let msg = d.account_id + " · 可用 " + formatIC(f.before.free_ic) + " → " + formatIC(f.after.free_ic);
    if (f.forecast_ic != null) msg += " · 预计自用 " + formatIC(f.forecast_ic) + " · 安全库存 " + formatIC(f.safety_ic);
    if (f.target_lots != null) msg += " · 目标库存 " + f.target_lots + " 手";
    text.push(msg + " · " + (f.actions.map(a => (a.kind === "CancelOrder" ? "撤单" :
      (a.side === "SELL" ? "卖 " : "买 ") + a.price_ticks + " × " + a.qty_lots) +
      " " + (a.order_id || a.code)).join("，") || "本轮未挂单"));
  }
  return text.join("\n");
}

export function bindChoices(invalidate) {
  let prefs = {CODE: {}, DOC: {}}, choices = [];
  const comparing = () => el("mode").value === "compare";
  const pref = () => prefs[el("kind").value];
  function updateMode() {
    const compare = comparing(), subjective = el("ranking").value === "PREFERENCE";
    el("options").classList.toggle("hidden", !compare);
    el("comparison").classList.toggle("hidden", !compare);
    el("premium-note").classList.toggle("hidden", !subjective);
    el("estimate").textContent = compare ? "按当前盘口比价" : "估算额度和采购成本";
    if (compare) el("quote-header").append(el("estimate"));
    else el("form").insertBefore(el("estimate"), el("quote"));
    el(compare ? "comparison" : "form").append(el("confirmation"));
    for (const {id, price, check} of choices) {
      price.value = pref()[id] ?? 0;
      price.classList.toggle("hidden", !subjective);
      price.disabled = !compare || !subjective || !check.checked;
    }
  }
  for (const name of ["mode", "kind", "ranking"]) el(name).onchange = updateMode;
  function reset() {
    prefs = {CODE: {}, DOC: {}};
    choices = [];
    el("candidates").replaceChildren();
    updateMode();
  }
  function populate(models) {
    if (models.length !== choices.length || models.some((m, i) => choices[i].id !== m.instrument_id)) {
      invalidate();
      choices = models.map(m => {
        const id = m.instrument_id, line = document.createElement("div"), label = document.createElement("label");
        const check = document.createElement("input"), price = document.createElement("input");
        const caption = document.createElement("span");
        line.className = "live-choice";
        label.className = "live-check";
        check.type = "checkbox";
        check.value = id;
        check.onchange = updateMode;
        price.type = "number";
        price.min = 0;
        price.required = true;
        price.setAttribute("aria-label", m.model + " 主观溢价 u");
        price.oninput = () => { pref()[id] = price.value; };
        label.append(check, caption);
        line.append(label, price);
        return {id, line, check, price, caption};
      });
      el("candidates").replaceChildren(...choices.map(c => c.line));
      updateMode();
    }
    models.forEach((m, i) => {
      choices[i].caption.textContent = m.model + " · " + formatIC(m.position.free_ic) +
        (m.verified ? " · 已核销验证" : " · 仅目录可见");
    });
  }
  function example() {
    invalidate();
    el("mode").value = "compare";
    el("kind").value = "CODE";
    el("ranking").value = "CASH";
    prefs.CODE = {};
    for (const c of choices) c.check.checked = true;
    el("model").value = choices[0].id;
    el("budget").value = 30000;
    el("limit").value = 160;
    el("cap").value = 64;
    el("prompt").value = "Explain order flow";
    el("buy").checked = true;
    updateMode();
  }
  function params() {
    const ids = choices.filter(c => c.check.checked).map(c => c.id);
    return { instrument_ids: ids, task_kind: el("kind").value, ranking: el("ranking").value,
      premiums_u: Object.fromEntries(ids.map(id => [id, el("ranking").value === "CASH" ? 0 : Number(pref()[id] || 0)])) };
  }
  return {reset, populate, comparing, params, example};
}
