"""Read-only event-fed projections: L10 book, trades, Asia/Shanghai OHLC+VWAP bars, timelines, metrics (§9.2, §11.2)."""
from __future__ import annotations

import copy
import json
import threading
import time
from collections import defaultdict, deque
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Deque, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from tokenx.execution.router import SmartRouter

INTERVAL_MS = {
    "1m": 60_000,
    "5m": 300_000,
    "1h": 3_600_000,
    "1d": 86_400_000,
}

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def bar_bucket_start_ms(ts_ms: int, interval: str, tz_name: str = "Asia/Shanghai") -> int:
    """Compute left-closed bucket start timestamp per §9.2 (1d aligned to Asia/Shanghai midnight)."""
    if interval == "1d":
        tz = SHANGHAI_TZ if tz_name == "Asia/Shanghai" else ZoneInfo(tz_name)
        dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=tz)
        midnight = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        return int(round(midnight.timestamp() * 1000))
    if interval not in INTERVAL_MS:
        raise ValueError(f"Unsupported bar interval: {interval}")
    step = INTERVAL_MS[interval]
    return (ts_ms // step) * step


class BarAggregator:
    """Deduplicating OHLCV + rational VWAP bar builder per §9.2 (T18)."""

    def __init__(self, tz_name: str = "Asia/Shanghai"):
        self.tz_name = tz_name
        # (instrument_id, interval, bucket_start_ms) -> bar dict
        self._bars: Dict[Tuple[str, str, int], Dict[str, Any]] = {}
        self._seen_trades: Set[Tuple[str, str]] = set()

    def apply_trade(self, instrument_id: str, trade_id: str, ts_ms: int, px_ticks: int, qty_lots: int, turnover_u: int) -> None:
        key = (instrument_id, trade_id)
        if key in self._seen_trades:
            return  # Idempotent deduplication (T18!)
        self._seen_trades.add(key)

        for interval in INTERVAL_MS:
            start_ms = bar_bucket_start_ms(ts_ms, interval, self.tz_name)
            bkey = (instrument_id, interval, start_ms)
            bar = self._bars.get(bkey)
            if bar is None:
                self._bars[bkey] = {
                    "instrument_id": instrument_id,
                    "interval": interval,
                    "start_ms": start_ms,
                    "open": px_ticks,
                    "high": px_ticks,
                    "low": px_ticks,
                    "close": px_ticks,
                    "volume_lots": qty_lots,
                    "turnover_u": turnover_u,
                    "trade_count": 1,
                }
            else:
                if px_ticks > bar["high"]:
                    bar["high"] = px_ticks
                if px_ticks < bar["low"]:
                    bar["low"] = px_ticks
                bar["close"] = px_ticks
                bar["volume_lots"] += qty_lots
                bar["turnover_u"] += turnover_u
                bar["trade_count"] += 1

    def get_bars(
        self,
        instrument_id: str,
        interval: str = "1m",
        from_ms: Optional[int] = None,
        to_ms: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        if interval not in INTERVAL_MS:
            raise ValueError(f"Unsupported interval: {interval}")
        out = []
        for (iid, iv, start_ms), bar in self._bars.items():
            if iid != instrument_id or iv != interval:
                continue
            if from_ms is not None and start_ms < from_ms:
                continue
            if to_ms is not None and start_ms >= to_ms:
                continue
            vol = bar["volume_lots"]
            tu = bar["turnover_u"]
            vwap_dec = (Decimal(tu) / Decimal(100 * vol)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) if vol > 0 else None
            item = dict(bar)
            item["vwap_ticks"] = str(vwap_dec) if vwap_dec is not None else None
            out.append(item)
        out.sort(key=lambda b: b["start_ms"])
        return out


class MarketProjection:
    """Immutable-read projection rebuilt strictly from committed events."""

    def __init__(self, run_id: str, tz_name: str = "Asia/Shanghai"):
        self.run_id = run_id
        self.tz_name = tz_name
        self._lock = threading.RLock()
        self.last_seq = 0
        self.last_cmd_seq = 0
        self.last_ts_ms = 0

        self.instruments: Dict[str, Dict[str, Any]] = {}
        # instrument_id -> {"BUY": {px: lots}, "SELL": {px: lots}}
        self.books: Dict[str, Dict[str, Dict[int, int]]] = {}
        self.indicative: Dict[str, Optional[Dict[str, Any]]] = {}
        self.trades: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        self._trade_ids_seen: Set[str] = set()
        self.bars = BarAggregator(tz_name=tz_name)
        self.auctions: List[Dict[str, Any]] = []

        self.orders: Dict[str, Dict[str, Any]] = {}
        self.accounts: Dict[str, Dict[str, Any]] = {}
        self.positions: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self.initial_cash_by_account: Dict[str, int] = defaultdict(int)
        self.initial_ic_by_account: Dict[Tuple[str, str], int] = defaultdict(int)
        self.ledger_entries: List[Dict[str, Any]] = []
        self.tasks: Dict[str, Dict[str, Any]] = {}
        self.reservations: Dict[str, Dict[str, Any]] = {}
        self.decisions: List[Dict[str, Any]] = []
        self.shocks: Dict[str, Dict[str, Any]] = {}
        self.strategies: Dict[str, Dict[str, Any]] = {}
        self.quotes: List[Dict[str, Any]] = []
        self.indices: List[Dict[str, Any]] = []
        self.reconciliations: List[Dict[str, Any]] = []
        self.rejections: List[Dict[str, Any]] = []
        self.inventory_history: Dict[str, List[Dict[str, Any]]] = defaultdict(list)

        # Pinned snapshots for WS cut_seq handshake (retained 10s per §10.4)
        self._pinned_snapshots: Dict[int, Tuple[float, Dict[str, Any]]] = {}
        self._ws_resyncs = 0
        self._budget_rejects = 0
        self._commit_times_ms: Deque[float] = deque(maxlen=500)

    def seed_instruments(self, instruments: List[Dict[str, Any]]) -> None:
        with self._lock:
            for inst in instruments:
                iid = inst["id"]
                self.instruments[iid] = dict(inst)
                self.books.setdefault(iid, {"BUY": {}, "SELL": {}})
                self.indicative.setdefault(iid, None)

    def record_commit_latency_ms(self, ms: float) -> None:
        with self._lock:
            self._commit_times_ms.append(ms)

    def record_ws_resync(self) -> None:
        with self._lock:
            self._ws_resyncs += 1

    def record_index_snapshot(self, snap: Dict[str, Any]) -> None:
        with self._lock:
            self.indices.append(copy.deepcopy(snap))

    def record_quote_snapshot(self, quote: Dict[str, Any]) -> None:
        with self._lock:
            self.quotes.append(copy.deepcopy(quote))

    def set_indicative(self, instrument_id: str, ind: Optional[Dict[str, Any]]) -> None:
        with self._lock:
            self.indicative[instrument_id] = copy.deepcopy(ind) if ind is not None else None

    def apply_events(self, events: List[Dict[str, Any]]) -> None:
        with self._lock:
            for ev in events:
                seq = int(ev["seq"])
                if seq <= self.last_seq:
                    continue
                self.last_seq = seq
                self.last_cmd_seq = max(self.last_cmd_seq, int(ev["cmd_seq"]))
                self.last_ts_ms = max(self.last_ts_ms, int(ev["ts_ms"]))
                kind = ev["kind"]
                payload = ev["payload"] if "payload" in ev else json.loads(ev["payload_json"])
                self._apply_one(seq, int(ev["cmd_seq"]), int(ev["ts_ms"]), kind, payload)

    def _apply_one(self, seq: int, cmd_seq: int, ts_ms: int, kind: str, p: Dict[str, Any]) -> None:
        if kind == "BookDelta":
            iid = p["instrument_id"]
            side = p["side"]
            px = int(p["price_ticks"])
            rem = int(p["remaining_lots"])
            book = self.books.setdefault(iid, {"BUY": {}, "SELL": {}})
            if rem <= 0:
                book[side].pop(px, None)
            else:
                book[side][px] = rem

        elif kind == "TradeExecuted":
            tid = p["trade_id"]
            if tid not in self._trade_ids_seen:
                self._trade_ids_seen.add(tid)
                rec = dict(p)
                rec["ts_ms"] = ts_ms
                rec["seq"] = seq
                rec["cmd_seq"] = cmd_seq
                iid = rec["instrument_id"]
                self.trades[iid].append(rec)
                if iid in self.instruments:
                    self.instruments[iid]["last_trade_ticks"] = int(rec["px_ticks"])
                self.bars.apply_trade(iid, tid, ts_ms, int(rec["px_ticks"]), int(rec["qty_lots"]), int(rec["turnover_u"]))

        elif kind == "AuctionCleared":
            rec = dict(p)
            rec["ts_ms"] = ts_ms
            rec["seq"] = seq
            self.auctions.append(rec)
            iid = p["instrument_id"]
            self.indicative[iid] = None

        elif kind == "PhaseChanged":
            iid = p["instrument_id"]
            if iid in self.instruments:
                self.instruments[iid]["phase"] = p["phase"]
                if p["phase"] != "FBA":
                    self.indicative[iid] = None

        elif kind == "InstrumentExpired":
            iid = p["instrument_id"]
            if iid in self.instruments:
                self.instruments[iid]["status"] = "EXPIRED"
                self.instruments[iid]["phase"] = "EXPIRED"
                self.indicative[iid] = None

        elif kind == "OrderAccepted":
            rec = dict(p)
            rec["last_seq"] = seq
            self.orders[rec["order_id"]] = rec

        elif kind in ("OrderUpdated", "OrderCancelled"):
            oid = p["order_id"]
            existing = self.orders.get(oid, {})
            if existing.get("last_seq", 0) <= seq:
                merged = dict(existing)
                merged.update(p)
                merged["last_seq"] = seq
                merged["last_ts_ms"] = ts_ms
                self.orders[oid] = merged

        elif kind == "AccountFunded":
            aid = p["account_id"]
            self.initial_cash_by_account[aid] += int(p.get("cash_u", 0))
            acc = self.accounts.setdefault(
                aid,
                {"account_id": aid, "role": p.get("role", "trader"), "cash_free_u": 0, "cash_order_u": 0, "cash_call_u": 0, "cash_total_u": 0},
            )
            acc["role"] = p.get("role", acc["role"])

        elif kind == "QuotaIssued":
            aid = p["account_id"]
            iid = p["instrument_id"]
            self.initial_ic_by_account[(aid, iid)] += int(p.get("qty_ic", 0))

        elif kind == "BalanceChanged":
            aid = p["account_id"]
            acc = self.accounts.setdefault(aid, {"account_id": aid, "role": "trader"})
            acc["cash_free_u"] = int(p["cash_free_u"])
            acc["cash_order_u"] = int(p["cash_order_u"])
            acc["cash_call_u"] = int(p["cash_call_u"])
            acc["cash_total_u"] = int(p["cash_total_u"])
            for pos in p.get("positions", []):
                iid = pos["instrument_id"]
                self.positions[(aid, iid)] = dict(pos)
                if aid.startswith("M"):
                    self.inventory_history[aid].append({
                        "ts_ms": ts_ms,
                        "seq": seq,
                        "instrument_id": iid,
                        "free_ic": int(pos["free_ic"]),
                        "order_ic": int(pos["order_ic"]),
                        "total_lots": (int(pos["free_ic"]) + int(pos["order_ic"])) // 1000,
                        "cash_total_u": acc["cash_total_u"],
                    })

        elif kind == "LedgerPosted":
            rec = dict(p)
            rec["seq"] = seq
            rec["cmd_seq"] = cmd_seq
            rec["ts_ms"] = ts_ms
            self.ledger_entries.append(rec)

        elif kind == "TaskCreated":
            rec = dict(p)
            rec["created_seq"] = seq
            rec["created_ts_ms"] = ts_ms
            self.tasks[rec["task_id"]] = rec

        elif kind in ("TaskUpdated", "PlanSelected"):
            tid = p["task_id"]
            t = self.tasks.setdefault(tid, {"task_id": tid})
            t.update(p)
            t["last_seq"] = seq
            t["last_ts_ms"] = ts_ms

        elif kind == "CallReserved":
            # The core serializes zero-valued snapshot fields before any receipt.
            # Do not expose them next to the actual usage after settlement.
            rec = {k: v for k, v in p.items() if not k.startswith("settled_")}
            rec["reserved_seq"] = seq
            rec["reserved_ts_ms"] = ts_ms
            self.reservations[rec["reservation_id"]] = rec

        elif kind == "CallDispatched":
            rid = p["reservation_id"]
            r = self.reservations.setdefault(rid, {"reservation_id": rid})
            r["state"] = "DISPATCHED"
            r["dispatched_seq"] = seq
            r["dispatched_ts_ms"] = ts_ms

        elif kind == "CallSettled":
            rid = p["reservation_id"]
            r = self.reservations.setdefault(rid, {"reservation_id": rid})
            r["state"] = "SETTLED"
            r.update(p)
            r["settled_seq"] = seq
            r["settled_ts_ms"] = ts_ms

        elif kind == "CallReleased":
            rid = p["reservation_id"]
            r = self.reservations.setdefault(rid, {"reservation_id": rid})
            r["state"] = "RELEASED"
            r.update(p)
            r["released_seq"] = seq
            r["released_ts_ms"] = ts_ms

        elif kind == "ReconciliationNeeded":
            rec = dict(p)
            rec["seq"] = seq
            rec["ts_ms"] = ts_ms
            self.reconciliations.append(rec)
            rid = p.get("reservation_id")
            if rid and rid in self.reservations and p.get("reason") != "RECEIPT_CONFLICT":
                self.reservations[rid]["state"] = "PENDING_RECONCILIATION"
                self.reservations[rid]["reason"] = p.get("reason")
                self.reservations[rid]["reconcile_seq"] = seq
                self.reservations[rid]["reconcile_ts_ms"] = ts_ms

        elif kind == "DecisionRecorded":
            rec = dict(p)
            rec["seq"] = seq
            rec["cmd_seq"] = cmd_seq
            rec["ts_ms"] = ts_ms
            self.decisions.append(rec)

        elif kind == "ShockStarted":
            rec = dict(p)
            rec["active"] = True
            rec["start_seq"] = seq
            self.shocks[rec["shock_id"]] = rec

        elif kind == "ShockEnded":
            sid = p["shock_id"]
            if sid in self.shocks:
                self.shocks[sid]["active"] = False
                self.shocks[sid]["end_seq"] = seq
                self.shocks[sid]["ended_ms"] = ts_ms

        elif kind == "QuoteUpdated":
            iid = p.get("instrument_id")
            if iid and iid in self.instruments:
                self.instruments[iid]["ref_ticks"] = p.get("ref_ticks")
            rec = dict(p)
            rec["seq"] = seq
            rec["ts_ms"] = ts_ms
            self.quotes.append(rec)

        elif kind == "StrategyChanged":
            rec = dict(p)
            rec["last_seq"] = seq
            self.strategies[rec["strategy_id"]] = rec

        elif kind == "CommandRejected":
            rec = dict(p)
            rec["seq"] = seq
            rec["cmd_seq"] = cmd_seq
            rec["ts_ms"] = ts_ms
            self.rejections.append(rec)
            if p.get("code") == "BUDGET_EXCEEDED":
                self._budget_rejects += 1

    # --- Query APIs ---

    def get_book(self, instrument_id: str, depth: int = 10) -> Dict[str, Any]:
        with self._lock:
            inst = self.instruments.get(instrument_id, {})
            book = self.books.get(instrument_id, {"BUY": {}, "SELL": {}})
            bids = [{"price_ticks": px, "qty_lots": qty} for px, qty in sorted(book["BUY"].items(), reverse=True)[:depth]]
            asks = [{"price_ticks": px, "qty_lots": qty} for px, qty in sorted(book["SELL"].items())[:depth]]
            return {
                "instrument_id": instrument_id,
                "phase": inst.get("phase", "CLOB"),
                "status": inst.get("status", "ACTIVE"),
                "ref_ticks": inst.get("ref_ticks"),
                "last_trade_ticks": inst.get("last_trade_ticks"),
                "last_seq": self.last_seq,
                "bids": bids,
                "asks": asks,
                "indicative": copy.deepcopy(self.indicative.get(instrument_id)),
            }

    def get_trades(
        self,
        instrument_id: str,
        from_ms: Optional[int] = None,
        to_ms: Optional[int] = None,
        limit: int = 500,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            items = self.trades.get(instrument_id, [])
            out = []
            for t in items:
                if from_ms is not None and t["ts_ms"] < from_ms:
                    continue
                if to_ms is not None and t["ts_ms"] >= to_ms:
                    continue
                out.append(dict(t))
            return out[-limit:]

    def get_bars(
        self,
        instrument_id: str,
        interval: str = "1m",
        from_ms: Optional[int] = None,
        to_ms: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            return self.bars.get_bars(instrument_id, interval=interval, from_ms=from_ms, to_ms=to_ms)

    def get_account_balances(self, account_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            acc = self.accounts.get(account_id)
            if not acc:
                return None
            pos_map = {}
            for iid in sorted(self.instruments.keys()):
                p = self.positions.get(
                    (account_id, iid),
                    {"instrument_id": iid, "free_ic": 0, "order_ic": 0, "call_ic": 0, "used_ic": 0, "expired_ic": 0},
                )
                pos_map[iid] = dict(p)
            out = dict(acc)
            out["positions"] = pos_map
            return out

    def get_account_ledger(self, account_id: str, instrument_id: Optional[str] = None, ref_id: Optional[str] = None,
                           limit: int = 200) -> List[Dict[str, Any]]:
        with self._lock:
            out = []
            for e in self.ledger_entries:
                if e["owner"] != account_id:
                    continue
                if instrument_id and e["asset"] != instrument_id:
                    continue
                if ref_id and e["ref_id"] != ref_id:
                    continue
                out.append(dict(e))
            return out[-limit:]

    def get_orders(
        self,
        account_id: Optional[str] = None,
        status: Optional[str] = None,
        task_id: Optional[str] = None,
        client_order_id: Optional[str] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            out = []
            for o in self.orders.values():
                if account_id and o.get("account_id") != account_id:
                    continue
                if status and o.get("status") != status:
                    continue
                if task_id and o.get("task_id") != task_id:
                    continue
                if client_order_id and o.get("client_order_id") != client_order_id:
                    continue
                out.append(dict(o))
            out.sort(key=lambda x: x.get("accepted_seq", 0), reverse=True)
            return out[:limit]

    def get_order_detail(self, order_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            o = self.orders.get(order_id)
            if not o:
                return None
            fills = []
            for trs in self.trades.values():
                for tr in trs:
                    if tr.get("buy_order_id") == order_id or tr.get("sell_order_id") == order_id:
                        fills.append(dict(tr))
            trade_ids = {f["trade_id"] for f in fills}
            postings = [
                dict(e)
                for e in self.ledger_entries
                if e["ref_id"] == order_id or e["ref_id"] in trade_ids
            ]
            return {"order": dict(o), "trades": fills, "ledger": postings}

    def get_task_timeline(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Full causal trace: task -> decisions -> child_orders -> trades -> ledger -> reservations/receipts (§10.2, §12.2)."""
        with self._lock:
            t = self.tasks.get(task_id)
            if not t:
                return None
            child_orders = [dict(o) for o in self.orders.values() if o.get("task_id") == task_id]
            child_orders.sort(key=lambda x: x.get("accepted_seq", 0))
            child_oids = {o["order_id"] for o in child_orders}
            decision_ids = {o.get("decision_id") for o in child_orders if o.get("decision_id")}

            trades = []
            for trs in self.trades.values():
                for tr in trs:
                    if tr.get("buy_order_id") in child_oids or tr.get("sell_order_id") in child_oids:
                        trades.append(dict(tr))
            trades.sort(key=lambda x: x["seq"])
            trade_ids = {tr["trade_id"] for tr in trades}

            reservations = [dict(r) for r in self.reservations.values() if r.get("task_id") == task_id]
            reservations.sort(key=lambda x: x.get("reserved_seq", 0))
            res_ids = {r["reservation_id"] for r in reservations}

            decisions = [
                dict(d)
                for d in self.decisions
                if d.get("decision_id") in decision_ids
                or (isinstance(d.get("features"), dict) and d["features"].get("task_id") == task_id)
            ]
            decisions.sort(key=lambda x: x["seq"])

            refs = child_oids | trade_ids | res_ids | {task_id}
            ledger = [dict(e) for e in self.ledger_entries if e["ref_id"] in refs]

            # Unified chronological timeline
            timeline = []
            for d in decisions:
                timeline.append({"seq": d["seq"], "ts_ms": d["ts_ms"], "kind": "DecisionRecorded", "data": d})
            for o in child_orders:
                timeline.append({"seq": o.get("accepted_seq", 0), "ts_ms": o.get("accepted_ts_ms", 0), "kind": "ChildOrder", "data": o})
            for tr in trades:
                timeline.append({"seq": tr["seq"], "ts_ms": tr["ts_ms"], "kind": "TradeExecuted", "data": tr})
            for r in reservations:
                timeline.append({"seq": r.get("settled_seq") or r.get("reserved_seq", 0), "ts_ms": r.get("settled_ts_ms") or r.get("reserved_ts_ms", 0), "kind": "Reservation", "data": r})
            timeline.sort(key=lambda x: (x["seq"], x["kind"]))

            return {
                "task": dict(t),
                "decisions": decisions,
                "child_orders": child_orders,
                "trades": trades,
                "reservations": reservations,
                "ledger": ledger,
                "timeline": timeline,
            }

    def account_flows(self, account_id: str, instrument_id: str) -> Dict[str, Any]:
        """Actual contract cash flows and consumption, including manual fills and frozen inventory."""
        with self._lock:
            trades = self.trades.get(instrument_id, ())
            bought = sum(t["turnover_u"] for t in trades if t["buyer_account_id"] == account_id)
            sold = sum(t["turnover_u"] for t in trades if t["seller_account_id"] == account_id)
            fees = sum(r.get("charged_u", 0) for r in self.reservations.values()
                       if r["account_id"] == account_id and r.get("instrument_id") == instrument_id)
            pos = self.get_account_balances(account_id)["positions"][instrument_id]
            return {"purchases_u": bought, "resale_u": sold, "charged_u": fees,
                    "net_u": bought + fees - sold, **pos}

    def estimate_liquidation_value_u(self, instrument_id: str, total_lots: int, tick_size_u: int = 100,
                                     account_id: Optional[str] = None) -> Tuple[int, int]:
        """Conservative liquidation value sweeping executable bids per §8.5; returns (value_u, uncovered_lots)."""
        with self._lock:
            bids, _ = SmartRouter.executable_bids(self.orders.values(), instrument_id, account_id)
        rem = total_lots
        val_u = 0
        for level in bids:
            take = min(rem, level["qty_lots"])
            val_u += take * level["price_ticks"] * tick_size_u
            rem -= take
            if not rem:
                break
        return val_u, rem

    def get_metrics(self) -> Dict[str, Any]:
        with self._lock:
            inst_metrics = {}
            total_trades = 0
            total_volume_lots = 0
            total_turnover_u = 0

            for iid, inst in self.instruments.items():
                trs = self.trades.get(iid, [])
                vol = sum(t["qty_lots"] for t in trs)
                to_u = sum(t["turnover_u"] for t in trs)
                total_trades += len(trs)
                total_volume_lots += vol
                total_turnover_u += to_u

                book = self.books.get(iid, {"BUY": {}, "SELL": {}})
                best_bid = max(book["BUY"].keys()) if book["BUY"] else None
                best_ask = min(book["SELL"].keys()) if book["SELL"] else None
                spread = (best_ask - best_bid) if (best_bid is not None and best_ask is not None) else None

                issued = sum(v for (_, k_iid), v in self.initial_ic_by_account.items() if k_iid == iid)
                used = sum(p["used_ic"] for (_, k_iid), p in self.positions.items() if k_iid == iid)
                expired = sum(p["expired_ic"] for (_, k_iid), p in self.positions.items() if k_iid == iid)
                free_ic = sum(p["free_ic"] for (_, k_iid), p in self.positions.items() if k_iid == iid)
                order_ic = sum(p["order_ic"] for (_, k_iid), p in self.positions.items() if k_iid == iid)
                call_ic = sum(p["call_ic"] for (_, k_iid), p in self.positions.items() if k_iid == iid)

                inst_metrics[iid] = {
                    "phase": inst.get("phase"),
                    "ref_ticks": inst.get("ref_ticks"),
                    "last_trade_ticks": inst.get("last_trade_ticks"),
                    "best_bid": best_bid,
                    "best_ask": best_ask,
                    "spread_ticks": spread,
                    "trade_count": len(trs),
                    "volume_lots": vol,
                    "turnover_u": to_u,
                    "issued_ic": issued,
                    "used_ic": used,
                    "expired_ic": expired,
                    "free_ic": free_ic,
                    "order_ic": order_ic,
                    "call_ic": call_ic,
                    "utilization_ratio": f"{used / issued:.4f}" if issued > 0 else None,
                    "expiry_ratio": f"{expired / issued:.4f}" if issued > 0 else None,
                }

            # Conservative MM PnL per §8.5
            mm_pnl = {}
            for aid, acc in self.accounts.items():
                if not aid.startswith("M"):
                    continue
                init_cash = self.initial_cash_by_account.get(aid, 0)
                init_eq = init_cash
                cur_eq = acc.get("cash_total_u", 0)
                uncovered_total = 0
                pos_detail = {}
                for iid, inst in self.instruments.items():
                    init_lots = self.initial_ic_by_account.get((aid, iid), 0) // 1000
                    # At issuance the book is empty. Uncovered lots have no executable value.
                    pos = self.positions.get((aid, iid))
                    cur_lots = ((pos["free_ic"] + pos["order_ic"]) // 1000) if pos else 0
                    liq_u, uncov = self.estimate_liquidation_value_u(iid, cur_lots, account_id=aid)
                    cur_eq += liq_u
                    uncovered_total += uncov
                    if cur_lots > 0 or init_lots > 0:
                        pos_detail[iid] = {"lots": cur_lots, "liq_value_u": liq_u, "uncovered_lots": uncov}
                mm_pnl[aid] = {
                    "cash_total_u": acc.get("cash_total_u", 0),
                    "conservative_equity_u": cur_eq,
                    "initial_equity_u": init_eq,
                    "conservative_pnl_u": cur_eq - init_eq,
                    "uncovered_lots": uncovered_total,
                    "positions": pos_detail,
                }

            open_orders = sum(1 for o in self.orders.values() if o.get("status") in ("OPEN", "PARTIALLY_FILLED"))
            tasks_done = sum(1 for t in self.tasks.values() if t.get("state") in ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED"))
            tasks_completed = sum(1 for t in self.tasks.values() if t.get("state") == "COMPLETED")
            tasks_active = len(self.tasks) - tasks_done
            avg_commit_ms = (sum(self._commit_times_ms) / len(self._commit_times_ms)) if self._commit_times_ms else 0.0

            return {
                "run_id": self.run_id,
                "last_seq": self.last_seq,
                "last_cmd_seq": self.last_cmd_seq,
                "last_ts_ms": self.last_ts_ms,
                "open_orders": open_orders,
                "total_trades": total_trades,
                "total_volume_lots": total_volume_lots,
                "total_turnover_u": total_turnover_u,
                "budget_rejects": self._budget_rejects,
                "reconcile_pending": sum(1 for r in self.reservations.values() if r.get("state") == "PENDING_RECONCILIATION"),
                "ws_resyncs": self._ws_resyncs,
                "avg_journal_commit_ms": round(avg_commit_ms, 3),
                "tasks": {
                    "total": len(self.tasks),
                    "completed": tasks_completed,
                    "terminated": tasks_done,
                    "active": tasks_active,
                    "completion_rate": f"{tasks_completed / tasks_done:.4f}" if tasks_done > 0 else None,
                },
                "instruments": inst_metrics,
                "market_makers": mm_pnl,
            }

    # --- WS cut_seq Snapshot Pinning (§10.4) ---

    def build_scoped_snapshot(
        self,
        instrument_id: Optional[str] = None,
        depth: int = 10,
        account_id: Optional[str] = None,
        role: str = "observer",
    ) -> Dict[str, Any]:
        with self._lock:
            inst_list = [instrument_id] if instrument_id else sorted(self.instruments.keys())
            snap: Dict[str, Any] = {
                "run_id": self.run_id,
                "last_seq": self.last_seq,
                "last_cmd_seq": self.last_cmd_seq,
                "ts_ms": self.last_ts_ms,
                "instruments": [dict(self.instruments[iid]) for iid in sorted(self.instruments.keys())],
                "books": {iid: self.get_book(iid, depth=depth) for iid in inst_list if iid in self.instruments},
                "trades": {iid: self.get_trades(iid, limit=100) for iid in inst_list if iid in self.instruments},
                "shocks": list(self.shocks.values()),
                "indices": self.indices[-20:],
            }
            if role in ("trader", "operator") and account_id:
                snap["balances"] = self.get_account_balances(account_id)
                snap["orders"] = self.get_orders(account_id=account_id, limit=200)
                snap["tasks"] = [dict(t) for t in self.tasks.values() if t.get("account_id") == account_id]
            elif role == "operator":
                snap["tasks"] = list(self.tasks.values())
            return snap

    def pin_snapshot(self, ttl_sec: float = 10.0) -> int:
        """Atomically capture current committed projection at cut_seq and retain for 10s (§10.4)."""
        with self._lock:
            now = time.monotonic()
            expired = [seq for seq, (exp, _) in self._pinned_snapshots.items() if exp < now]
            for seq in expired:
                self._pinned_snapshots.pop(seq, None)
            cut_seq = self.last_seq
            if cut_seq not in self._pinned_snapshots:
                raw = {
                    "instruments": copy.deepcopy(self.instruments),
                    "books": copy.deepcopy(self.books),
                    "indicative": copy.deepcopy(self.indicative),
                    "trades": {k: copy.deepcopy(v[-100:]) for k, v in self.trades.items()},
                    "orders": copy.deepcopy(self.orders),
                    "accounts": copy.deepcopy(self.accounts),
                    "positions": copy.deepcopy(self.positions),
                    "tasks": copy.deepcopy(self.tasks),
                    "shocks": copy.deepcopy(self.shocks),
                    "indices": copy.deepcopy(self.indices[-20:]),
                    "last_seq": self.last_seq,
                    "last_cmd_seq": self.last_cmd_seq,
                    "ts_ms": self.last_ts_ms,
                }
                self._pinned_snapshots[cut_seq] = (now + ttl_sec, raw)
            else:
                _, raw = self._pinned_snapshots[cut_seq]
                self._pinned_snapshots[cut_seq] = (now + ttl_sec, raw)
            return cut_seq

    def get_pinned_snapshot(
        self,
        cut_seq: int,
        instrument_id: Optional[str] = None,
        depth: int = 10,
        account_id: Optional[str] = None,
        role: str = "observer",
    ) -> Optional[Dict[str, Any]]:
        with self._lock:
            entry = self._pinned_snapshots.get(cut_seq)
            if not entry:
                return None
            exp, raw = entry
            if time.monotonic() > exp:
                self._pinned_snapshots.pop(cut_seq, None)
                return None

            insts = raw["instruments"]
            inst_list = [instrument_id] if instrument_id else sorted(insts.keys())
            books_out = {}
            for iid in inst_list:
                if iid not in insts:
                    continue
                b = raw["books"].get(iid, {"BUY": {}, "SELL": {}})
                books_out[iid] = {
                    "instrument_id": iid,
                    "phase": insts[iid].get("phase", "CLOB"),
                    "status": insts[iid].get("status", "ACTIVE"),
                    "ref_ticks": insts[iid].get("ref_ticks"),
                    "last_trade_ticks": insts[iid].get("last_trade_ticks"),
                    "last_seq": cut_seq,
                    "bids": [{"price_ticks": px, "qty_lots": qty} for px, qty in sorted(b["BUY"].items(), reverse=True)[:depth]],
                    "asks": [{"price_ticks": px, "qty_lots": qty} for px, qty in sorted(b["SELL"].items())[:depth]],
                    "indicative": raw["indicative"].get(iid),
                }
            snap: Dict[str, Any] = {
                "run_id": self.run_id,
                "last_seq": cut_seq,
                "last_cmd_seq": raw["last_cmd_seq"],
                "ts_ms": raw["ts_ms"],
                "instruments": [dict(insts[iid]) for iid in sorted(insts.keys())],
                "books": books_out,
                "trades": {iid: raw["trades"].get(iid, []) for iid in inst_list if iid in insts},
                "shocks": list(raw["shocks"].values()),
                "indices": raw["indices"],
            }
            if role in ("trader", "operator") and account_id:
                acc = raw["accounts"].get(account_id)
                if acc:
                    bal = dict(acc)
                    bal["positions"] = {
                        iid: dict(raw["positions"].get((account_id, iid), {"instrument_id": iid, "free_ic": 0, "order_ic": 0, "call_ic": 0, "used_ic": 0, "expired_ic": 0}))
                        for iid in sorted(insts.keys())
                    }
                    snap["balances"] = bal
                snap["orders"] = [o for o in raw["orders"].values() if o.get("account_id") == account_id]
                snap["tasks"] = [t for t in raw["tasks"].values() if t.get("account_id") == account_id]
            elif role == "operator":
                snap["tasks"] = list(raw["tasks"].values())
            return snap


class ReplayViewSession:
    """Read-only UI replay folding committed events up to target_seq command boundary (§11.3 rule 1)."""

    def __init__(self, replay_id: str, source_run_id: str, journal, manifest: Dict[str, Any], target_seq: Optional[int] = None):
        self.replay_id = replay_id
        self.source_run_id = source_run_id
        self.journal = journal
        self.manifest = manifest
        run_info = journal.get_run(source_run_id)
        self.max_seq = int(run_info["last_seq"]) if run_info else 0
        self.actual_seq = 0
        self.projection = MarketProjection(source_run_id)
        self.seek(target_seq if target_seq is not None else self.max_seq)

    def seek(self, target_seq: int) -> Dict[str, Any]:
        bounded = max(0, min(int(target_seq), self.max_seq))
        snapped = self.journal.snap_seq_to_command_boundary(self.source_run_id, bounded) if bounded > 0 else 0
        proj = MarketProjection(self.source_run_id)
        cfg = self.manifest.get("config", {})
        insts = []
        for it in cfg.get("instruments", []):
            insts.append({
                "id": it["id"],
                "model": it["model"],
                "ref_ticks": it.get("ref_ticks"),
                "status": "ACTIVE",
                "phase": "FBA" if cfg.get("market_mode") == "FBA_ONLY" else "CLOB",
            })
        proj.seed_instruments(insts)
        events = self.journal.load_events(self.source_run_id, after_seq=0, up_to_seq=snapped)
        proj.apply_events(events)
        self.projection = proj
        self.actual_seq = snapped
        return {
            "replay_id": self.replay_id,
            "source_run_id": self.source_run_id,
            "requested_seq": target_seq,
            "actual_seq": self.actual_seq,
            "max_seq": self.max_seq,
            "ts_ms": proj.last_ts_ms,
        }
