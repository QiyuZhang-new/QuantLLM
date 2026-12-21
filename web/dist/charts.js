/**
 * High-DPI zero-dependency HTML5 Canvas charts:
 * - Candlestick K-line + Volume + External Reference Price line (separate line style, never mixed into trades!)
 * - Cumulative Bid/Ask Depth Chart
 * - Market Maker Inventory Trajectory Chart
 * - TPI Fixed-Workload Cost Index Trend Chart
 */
import { formatBJTime } from "/format.js";

function prepCanvas(canvas) {
  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(100, Math.floor(rect.width));
  const h = Math.max(80, Math.floor(rect.height));
  if (canvas.width !== Math.floor(w * dpr) || canvas.height !== Math.floor(h * dpr)) {
    canvas.width = Math.floor(w * dpr);
    canvas.height = Math.floor(h * dpr);
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  ctx.clearRect(0, 0, w, h);
  return { ctx, w, h };
}

export function drawKlineChart(canvas, bars, refTicks, shocks = []) {
  if (!canvas) return;
  const { ctx, w, h } = prepCanvas(canvas);
  const padL = 48, padR = 14, padT = 16, padB = 26;
  const plotW = w - padL - padR;
  const priceH = Math.floor((h - padT - padB) * 0.74);
  const volTop = padT + priceH + 8;
  const volH = Math.max(20, h - padB - volTop);

  // Background grid
  ctx.strokeStyle = "#1b2436";
  ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const y = padT + (priceH * i) / 4;
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
  }

  if (!bars || bars.length === 0) {
    ctx.fillStyle = "#8b9bb4";
    ctx.font = "13px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("暂无成交（无买卖交叉时不生成虚构 K 线）", padL + plotW / 2, padT + priceH / 2);
    if (refTicks != null) {
      ctx.fillStyle = "#38bdf8";
      ctx.font = "12px monospace";
      ctx.fillText(`外部参考价 ref = ${refTicks} ticks`, padL + plotW / 2, padT + priceH / 2 + 22);
    }
    return;
  }

  let minP = Infinity, maxP = -Infinity, maxV = 1;
  for (const b of bars) {
    minP = Math.min(minP, b.low);
    maxP = Math.max(maxP, b.high);
    maxV = Math.max(maxV, b.volume_lots || 1);
  }
  if (refTicks != null) {
    minP = Math.min(minP, refTicks);
    maxP = Math.max(maxP, refTicks);
  }
  if (minP === maxP) { minP -= 2; maxP += 2; }
  const margin = Math.max(1, (maxP - minP) * 0.1);
  minP -= margin; maxP += margin;

  const yOf = (p) => padT + priceH - ((p - minP) / (maxP - minP)) * priceH;
  const shown = bars.slice(-60);
  const stepX = plotW / Math.max(1, shown.length);
  const candleW = Math.max(3, Math.min(14, stepX * 0.65));

  // Y-axis ticks
  ctx.fillStyle = "#8b9bb4";
  ctx.font = "11px monospace";
  ctx.textAlign = "right";
  for (let i = 0; i <= 4; i++) {
    const val = maxP - ((maxP - minP) * i) / 4;
    ctx.fillText(val.toFixed(1), padL - 6, padT + (priceH * i) / 4 + 4);
  }

  // Dashed external reference line (distinct from trades!)
  if (refTicks != null) {
    const ry = yOf(refTicks);
    ctx.save();
    ctx.setLineDash([5, 4]);
    ctx.strokeStyle = "#38bdf8";
    ctx.lineWidth = 1.2;
    ctx.beginPath(); ctx.moveTo(padL, ry); ctx.lineTo(w - padR, ry); ctx.stroke();
    ctx.fillStyle = "#38bdf8";
    ctx.textAlign = "left";
    ctx.fillText(`REF ${refTicks}`, padL + 4, Math.max(padT + 10, ry - 4));
    ctx.restore();
  }

  // Candles + Volume
  shown.forEach((b, idx) => {
    const cx = padL + stepX * idx + stepX / 2;
    const up = b.close >= b.open;
    const col = up ? "#22c55e" : "#ef4444";
    ctx.strokeStyle = col;
    ctx.fillStyle = col;
    ctx.lineWidth = 1.2;

    // Wick
    ctx.beginPath();
    ctx.moveTo(cx, yOf(b.high));
    ctx.lineTo(cx, yOf(b.low));
    ctx.stroke();

    // Body
    const yOpen = yOf(b.open);
    const yClose = yOf(b.close);
    const top = Math.min(yOpen, yClose);
    const bh = Math.max(2, Math.abs(yClose - yOpen));
    ctx.fillRect(cx - candleW / 2, top, candleW, bh);

    // Volume bar
    const vh = Math.max(1, ((b.volume_lots || 0) / maxV) * volH);
    ctx.globalAlpha = 0.45;
    ctx.fillRect(cx - candleW / 2, volTop + volH - vh, candleW, vh);
    ctx.globalAlpha = 1.0;

    // X-axis label
    if (idx === 0 || idx === shown.length - 1 || idx % Math.max(1, Math.floor(shown.length / 5)) === 0) {
      ctx.fillStyle = "#8b9bb4";
      ctx.font = "10px monospace";
      ctx.textAlign = "center";
      ctx.fillText(formatBJTime(b.start_ms), cx, h - 8);
    }
  });
}

export function drawDepthChart(canvas, book) {
  if (!canvas) return;
  const { ctx, w, h } = prepCanvas(canvas);
  const padL = 36, padR = 10, padT = 14, padB = 24;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;

  const bids = (book?.bids || []).slice().sort((a, b) => b.price_ticks - a.price_ticks);
  const asks = (book?.asks || []).slice().sort((a, b) => a.price_ticks - b.price_ticks);

  if (bids.length === 0 && asks.length === 0) {
    ctx.fillStyle = "#8b9bb4";
    ctx.font = "12px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("当前盘口无挂单", w / 2, h / 2);
    return;
  }

  let cumB = 0;
  const bidPts = bids.map((l) => { cumB += l.qty_lots; return { px: l.price_ticks, cum: cumB }; }).reverse();
  let cumA = 0;
  const askPts = asks.map((l) => { cumA += l.qty_lots; return { px: l.price_ticks, cum: cumA }; });

  const allPx = [...bidPts.map((p) => p.px), ...askPts.map((p) => p.px)];
  let minP = Math.min(...allPx), maxP = Math.max(...allPx);
  if (minP === maxP) { minP -= 2; maxP += 2; }
  const maxCum = Math.max(1, cumB, cumA);

  const xOf = (px) => padL + ((px - minP) / (maxP - minP)) * plotW;
  const yOf = (q) => padT + plotH - (q / maxCum) * plotH;

  // Draw bids area (green)
  if (bidPts.length > 0) {
    ctx.beginPath();
    ctx.moveTo(xOf(bidPts[0].px), padT + plotH);
    bidPts.forEach((p) => ctx.lineTo(xOf(p.px), yOf(p.cum)));
    ctx.lineTo(xOf(bidPts[bidPts.length - 1].px), padT + plotH);
    ctx.closePath();
    ctx.fillStyle = "rgba(34, 197, 94, 0.22)";
    ctx.fill();
    ctx.strokeStyle = "#22c55e";
    ctx.lineWidth = 1.8;
    ctx.beginPath();
    bidPts.forEach((p, i) => i === 0 ? ctx.moveTo(xOf(p.px), yOf(p.cum)) : ctx.lineTo(xOf(p.px), yOf(p.cum)));
    ctx.stroke();
  }

  // Draw asks area (red)
  if (askPts.length > 0) {
    ctx.beginPath();
    ctx.moveTo(xOf(askPts[0].px), padT + plotH);
    askPts.forEach((p) => ctx.lineTo(xOf(p.px), yOf(p.cum)));
    ctx.lineTo(xOf(askPts[askPts.length - 1].px), padT + plotH);
    ctx.closePath();
    ctx.fillStyle = "rgba(239, 68, 68, 0.22)";
    ctx.fill();
    ctx.strokeStyle = "#ef4444";
    ctx.lineWidth = 1.8;
    ctx.beginPath();
    askPts.forEach((p, i) => i === 0 ? ctx.moveTo(xOf(p.px), yOf(p.cum)) : ctx.lineTo(xOf(p.px), yOf(p.cum)));
    ctx.stroke();
  }

  ctx.fillStyle = "#8b9bb4";
  ctx.font = "10px monospace";
  ctx.textAlign = "left";
  ctx.fillText(String(minP), padL, h - 7);
  ctx.textAlign = "right";
  ctx.fillText(String(maxP), w - padR, h - 7);
  ctx.fillText(`${maxCum}手`, padL - 4, padT + 8);
}

export function drawLineSeriesChart(canvas, seriesMap, emptyText = "暂无轨迹数据") {
  if (!canvas) return;
  const { ctx, w, h } = prepCanvas(canvas);
  const padL = 48, padR = 14, padT = 18, padB = 24;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;

  const entries = Object.entries(seriesMap || {}).filter(([, pts]) => pts && pts.length > 0);
  if (entries.length === 0) {
    ctx.fillStyle = "#8b9bb4";
    ctx.font = "12px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText(emptyText, w / 2, h / 2);
    return;
  }

  let minY = Infinity, maxY = -Infinity, maxLen = 1;
  for (const [, pts] of entries) {
    maxLen = Math.max(maxLen, pts.length);
    for (const p of pts) {
      if (p.y != null) {
        minY = Math.min(minY, p.y);
        maxY = Math.max(maxY, p.y);
      }
    }
  }
  if (!isFinite(minY)) { minY = 0; maxY = 100; }
  if (minY === maxY) { minY -= 5; maxY += 5; }

  const colors = ["#38bdf8", "#22c55e", "#f59e0b", "#a78bfa", "#fb7185", "#2dd4bf"];
  ctx.strokeStyle = "#1b2436";
  for (let i = 0; i <= 3; i++) {
    const y = padT + (plotH * i) / 3;
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
    ctx.fillStyle = "#8b9bb4";
    ctx.font = "10px monospace";
    ctx.textAlign = "right";
    ctx.fillText((maxY - ((maxY - minY) * i) / 3).toFixed(1), padL - 6, y + 3);
  }

  entries.forEach(([name, pts], sIdx) => {
    const col = colors[sIdx % colors.length];
    ctx.strokeStyle = col;
    ctx.lineWidth = 2;
    ctx.beginPath();
    let started = false;
    pts.forEach((p, idx) => {
      if (p.y == null) return;
      const x = padL + (pts.length === 1 ? plotW / 2 : (idx / (pts.length - 1)) * plotW);
      const y = padT + plotH - ((p.y - minY) / (maxY - minY)) * plotH;
      if (!started) { ctx.moveTo(x, y); started = true; }
      else ctx.lineTo(x, y);
    });
    ctx.stroke();

    // Legend pill
    ctx.fillStyle = col;
    ctx.font = "11px monospace";
    ctx.textAlign = "left";
    ctx.fillText(`● ${name}`, padL + sIdx * 95, 12);
  });
}
