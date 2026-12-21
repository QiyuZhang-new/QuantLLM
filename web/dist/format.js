/**
 * Exact integer BigInt formatting, strict tick validation, and Asia/Shanghai clock formatting (§3.1, §12.2).
 */

export const TICK_SIZE_U = 100n;
export const LOT_IC = 1000n;
export const YUAN_U = 1000000n;
export const MAX_SAFE_BIG = 9007199254740991n;

export function parseStrictPositiveInt(raw) {
  const s = String(raw ?? "").trim();
  if (!/^[1-9][0-9]*$/.test(s)) return null;
  const v = BigInt(s);
  if (v <= 0n || v > MAX_SAFE_BIG) return null;
  return v;
}

export function notionalU(priceTicksBig, qtyLotsBig) {
  return priceTicksBig * qtyLotsBig * TICK_SIZE_U;
}

export function formatYuan(uVal) {
  const b = BigInt(uVal ?? 0);
  const neg = b < 0n;
  const abs = neg ? -b : b;
  const whole = abs / YUAN_U;
  const frac = (abs % YUAN_U).toString().padStart(6, "0").replace(/0+$/, "");
  const body = frac ? `${whole}.${frac}` : `${whole}.00`;
  return `${neg ? "-" : ""}${body} 元`;
}

export function formatU(uVal) {
  const n = Number(uVal ?? 0);
  return `${n.toLocaleString("en-US")} u`;
}

export function formatIC(icVal) {
  const n = Number(icVal ?? 0);
  return `${n.toLocaleString("en-US")} IC`;
}

const bjFormatter = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});

const bjTimeOnly = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});

export function formatBJ(tsMs) {
  if (!tsMs) return "--";
  return bjFormatter.format(new Date(Number(tsMs)));
}

export function formatBJTime(tsMs) {
  if (!tsMs) return "--";
  return bjTimeOnly.format(new Date(Number(tsMs)));
}

export function formatRemaining(remMs) {
  if (remMs == null) return "--";
  if (remMs <= 0) return "已到期";
  const totalSec = Math.floor(remMs / 1000);
  const d = Math.floor(totalSec / 86400);
  const h = Math.floor((totalSec % 86400) / 3600);
  const m = Math.floor((totalSec % 3600) / 60);
  const s = totalSec % 60;
  if (d > 0) return `${d}天 ${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}`;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export function newIdemKey(prefix = "web") {
  const rand = Math.random().toString(36).slice(2, 10);
  return `${prefix}-${Date.now()}-${rand}`;
}

export function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}
