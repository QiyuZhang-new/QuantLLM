"""Deterministic discrete-event virtual clock, priority heap, and trading calendar (§4.2)."""
from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from tokenx.config import ResolvedConfig

# Exact §4.2 same-timestamp priority ordering
PRIO_EXPIRY = 0
PRIO_TASK_DEADLINE = 10
PRIO_PHASE = 11
PRIO_PROVIDER_RESULT = 20
PRIO_CALL_TIMEOUT = 21
PRIO_QUOTE_SHOCK = 30
PRIO_ORDER = 40
PRIO_WORKLOAD_STRATEGY = 50


@dataclass(order=True)
class ScheduledItem:
    ts_ms: int
    priority: int
    ingress_seq: int
    timer_id: str = field(compare=False)
    kind: str = field(compare=False)
    payload: Dict[str, Any] = field(compare=False)


class EventQueue:
    """Deterministic min-heap ordered by (ts_ms, priority, ingress_seq)."""

    def __init__(self, start_ms: int):
        self.now_ms = int(start_ms)
        self._heap: List[ScheduledItem] = []
        self._ingress_seq = 0
        self._cancelled_timers: Set[str] = set()
        self._active_timer_ids: Set[str] = set()

    def schedule(
        self,
        ts_ms: int,
        priority: int,
        kind: str,
        payload: Dict[str, Any],
        timer_id: Optional[str] = None,
        allow_same_ts: bool = True,
    ) -> str:
        eff_ts = int(ts_ms)
        if eff_ts < self.now_ms:
            eff_ts = self.now_ms
        elif not allow_same_ts and eff_ts == self.now_ms:
            eff_ts = self.now_ms + 1

        self._ingress_seq += 1
        tid = timer_id or f"tm-{self._ingress_seq:08d}"
        if tid in self._active_timer_ids:
            return tid
        self._active_timer_ids.add(tid)
        self._cancelled_timers.discard(tid)
        heapq.heappush(
            self._heap,
            ScheduledItem(eff_ts, int(priority), self._ingress_seq, tid, kind, payload),
        )
        return tid

    def cancel_timer(self, timer_id: str) -> None:
        self._cancelled_timers.add(timer_id)
        self._active_timer_ids.discard(timer_id)

    def _discard_cancelled_top(self) -> None:
        while self._heap and self._heap[0].timer_id in self._cancelled_timers:
            item = heapq.heappop(self._heap)
            self._cancelled_timers.discard(item.timer_id)

    def peek(self) -> Optional[ScheduledItem]:
        self._discard_cancelled_top()
        return self._heap[0] if self._heap else None

    def pop(self) -> Optional[ScheduledItem]:
        self._discard_cancelled_top()
        if not self._heap:
            return None
        item = heapq.heappop(self._heap)
        self._active_timer_ids.discard(item.timer_id)
        if item.ts_ms > self.now_ms:
            self.now_ms = item.ts_ms
        return item

    def __len__(self) -> int:
        return len(self._active_timer_ids)


def build_market_calendar(cfg: ResolvedConfig) -> List[Dict[str, Any]]:
    """Generate deterministic calendar events (OpenAuction, ClearAuction, ExpireInstrument) in [start_ms, expiry_ms]."""
    tz = ZoneInfo(cfg.timezone)
    inst_ids = sorted(i.id for i in cfg.instruments)
    events: List[Dict[str, Any]] = []

    if cfg.market_mode == "HYBRID":
        oh, om, os_ = [int(x) for x in cfg.auction["daily_open"].split(":")]
        ch, cm, cs_ = [int(x) for x in cfg.auction["daily_close"].split(":")]
        cur_dt = datetime.fromtimestamp(cfg.start_ms / 1000.0, tz=tz)
        end_dt = datetime.fromtimestamp(cfg.expiry_ms / 1000.0, tz=tz)
        day_dt = cur_dt.replace(hour=0, minute=0, second=0, microsecond=0)
        while day_dt < end_dt:
            open_dt = day_dt.replace(hour=oh, minute=om, second=os_, microsecond=0)
            close_dt = day_dt.replace(hour=ch, minute=cm, second=cs_, microsecond=0)
            open_ms = int(round(open_dt.timestamp() * 1000))
            close_ms = int(round(close_dt.timestamp() * 1000))
            day_tag = day_dt.strftime("%Y%m%d")
            if cfg.start_ms <= open_ms < cfg.expiry_ms:
                for iid in inst_ids:
                    events.append({
                        "ts_ms": open_ms,
                        "priority": PRIO_PHASE,
                        "timer_id": f"cal:open:{day_tag}:{iid}",
                        "kind": "OpenAuction",
                        "payload": {"instrument_id": iid, "auction_id": f"fba-{day_tag}-{iid}"},
                    })
            if cfg.start_ms <= close_ms < cfg.expiry_ms:
                for iid in inst_ids:
                    events.append({
                        "ts_ms": close_ms,
                        "priority": PRIO_PHASE,
                        "timer_id": f"cal:clear:{day_tag}:{iid}",
                        "kind": "ClearAuction",
                        "payload": {"instrument_id": iid, "auction_id": f"fba-{day_tag}-{iid}", "next_phase": "CLOB"},
                    })
            day_dt += timedelta(days=1)

    elif cfg.market_mode == "FBA_ONLY":
        step = int(cfg.auction["fba_only_interval_ms"])
        t = cfg.start_ms + step
        batch_no = 1
        while t <= cfg.expiry_ms:
            if t < cfg.expiry_ms:
                for iid in inst_ids:
                    events.append({
                        "ts_ms": t,
                        "priority": PRIO_PHASE,
                        "timer_id": f"cal:fba:{batch_no:06d}:{iid}",
                        "kind": "ClearAuction",
                        "payload": {"instrument_id": iid, "auction_id": f"fba-{batch_no:06d}-{iid}", "next_phase": "FBA"},
                    })
            batch_no += 1
            t += step

    # Expiry boundary (priority 0 overrides any clearing at exact expiry_ms!)
    for iid in inst_ids:
        events.append({
            "ts_ms": cfg.expiry_ms,
            "priority": PRIO_EXPIRY,
            "timer_id": f"cal:expire:{iid}",
            "kind": "ExpireInstrument",
            "payload": {"instrument_id": iid},
        })

    return events
