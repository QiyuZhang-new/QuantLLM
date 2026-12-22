"""Task execution planner & runner: DEADLINE, TWAP, OPPORTUNISTIC, QUALITY_AWARE (§7.1–7.5)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from tokenx.execution.meter import (
    EndpointSpec,
    RateTracker,
    ceil_div,
    compute_external_cost_u,
    compute_worst_case_ic,
)
from tokenx.execution.router import RouteCandidate, RouteDecision, SmartRouter


@dataclass
class TaskItemState:
    item_id: str
    input_tokens: int
    cached_tokens: int
    output_cap: int
    output_tokens: int
    latency_ms: int
    prefix_digest: str
    bound_mode: str = "COLD"
    pass_fast: bool = True
    pass_pro: bool = True
    state: str = "READY"  # READY, RESERVED, DISPATCHED, DONE, FAILED, UNKNOWN
    attempt: int = 0
    reservation_id: Optional[str] = None
    endpoint_id: Optional[str] = None


@dataclass
class ManagedTask:
    task_id: str
    account_id: str
    kind: str
    workload_id: str
    policy: str
    deadline_ms: int
    budget_u: int
    quality_min_bps: int
    allow_external: bool
    allow_switch: bool
    max_parallel: int
    max_child_lots: int
    slippage_bps: int
    max_price_ticks: Optional[int]
    allowed_instruments: List[str]
    allowed_external_models: List[str]
    session_id: str
    auto_sell_surplus: bool
    created_ms: int
    items: List[TaskItemState] = field(default_factory=list)
    plan_version: int = 1
    current_endpoint_id: Optional[str] = None
    state: str = "CREATED"
    twap_slices: int = 4
    scripted_mode: bool = False  # Allows deterministic scripted child orders (e.g. task_mix)
    last_plan_ts_ms: int = 0


class TaskExecutionManager:
    """Orchestrates parent tasks into child limit orders, reservations, dispatches, and settlements."""

    def __init__(
        self,
        router: SmartRouter,
        rate_tracker: RateTracker,
        provider: Any,
        lot_ic: int = 1000,
        tick_size_u: int = 100,
    ):
        self.router = router
        self.rate_tracker = rate_tracker
        self.provider = provider
        self.lot_ic = lot_ic
        self.tick_size_u = tick_size_u
        self.tasks: Dict[str, ManagedTask] = {}
        self.res_to_item: Dict[str, Tuple[str, str]] = {}  # reservation_id -> (task_id, item_id)
        self._res_counter = 0
        self._dec_counter = 0
        self._order_counter = 0

    def register_task(self, task_spec: Dict[str, Any], workload_items: List[Dict[str, Any]], ts_ms: int, scripted_mode: bool = False) -> ManagedTask:
        items: List[TaskItemState] = []
        target = int(task_spec["target_count"])
        for idx in range(target):
            src = workload_items[idx % len(workload_items)]
            items.append(
                TaskItemState(
                    item_id=src.get("item_id") if idx < len(workload_items) else f"{src.get('item_id', 'item')}-{idx+1:04d}",
                    input_tokens=int(src.get("input_tokens", task_spec.get("input_estimate") or 600)),
                    cached_tokens=int(src.get("cached_tokens", 0)),
                    output_cap=int(src.get("output_cap", task_spec.get("output_cap") or 100)),
                    output_tokens=int(src.get("output_tokens", src.get("output_cap", task_spec.get("output_cap") or 100))),
                    latency_ms=int(src.get("latency_ms", 20000)),
                    prefix_digest=str(src.get("prompt_digest", f"item-{idx}")),
                    bound_mode=str(src.get("bound_mode", "COLD")),
                    pass_fast=bool(src.get("pass_fast", True)),
                    pass_pro=bool(src.get("pass_pro", True)),
                )
            )
        mt = ManagedTask(
            task_id=task_spec["task_id"],
            account_id=task_spec["account_id"],
            kind=task_spec.get("kind", "CODE_EVAL"),
            workload_id=task_spec.get("workload_id", "default"),
            policy=task_spec.get("policy", "DEADLINE"),
            deadline_ms=int(task_spec["deadline_ms"]),
            budget_u=int(task_spec["budget_u"]),
            quality_min_bps=int(task_spec.get("quality_min_bps", 7800)),
            allow_external=bool(task_spec.get("allow_external", False)),
            allow_switch=bool(task_spec.get("allow_switch", False)),
            max_parallel=int(task_spec.get("max_parallel", 2)),
            max_child_lots=int(task_spec.get("max_child_lots", 5)),
            slippage_bps=int(task_spec.get("slippage_bps", 200)),
            max_price_ticks=task_spec.get("max_price_ticks"),
            allowed_instruments=list(task_spec.get("allowed_instruments") or []),
            allowed_external_models=list(task_spec.get("allowed_external_models") or []),
            session_id=str(task_spec.get("session_id") or ""),
            auto_sell_surplus=bool(task_spec.get("auto_sell_surplus", False)),
            created_ms=ts_ms,
            items=items,
            scripted_mode=scripted_mode,
        )
        self.tasks[mt.task_id] = mt
        return mt

    def next_reservation_id(self, task_id: str) -> str:
        self._res_counter += 1
        return f"res-{task_id}-{self._res_counter:06d}"

    def next_decision_id(self) -> str:
        self._dec_counter += 1
        return f"dec-{self._dec_counter:06d}"

    def next_client_order_id(self, task_id: str) -> str:
        self._order_counter += 1
        return f"tk-{task_id}-o{self._order_counter:06d}"

    def active_tasks_sorted(self) -> List[ManagedTask]:
        """Priority order by earliest deadline, then task_id (§6.3)."""
        active = [
            t for t in self.tasks.values()
            if t.state not in ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED")
        ]
        active.sort(key=lambda t: (t.deadline_ms, t.task_id))
        return active

    def on_call_settled(self, reservation_id: str, ts_ms: int, is_late: bool = False) -> Optional[ManagedTask]:
        info = self.res_to_item.get(reservation_id)
        if not info:
            return None
        tid, iid = info
        mt = self.tasks.get(tid)
        if not mt:
            return None
        for it in mt.items:
            if it.item_id == iid:
                it.state = "DONE"
                # Warm cache recorded on successful settlement!
                if mt.session_id and it.endpoint_id:
                    self.router.mark_warm(mt.account_id, mt.session_id, it.endpoint_id, it.endpoint_id, it.prefix_digest, ts_ms)
                break
        return mt

    def on_call_released(self, reservation_id: str, can_retry: bool = True) -> Optional[ManagedTask]:
        info = self.res_to_item.get(reservation_id)
        if not info:
            return None
        tid, iid = info
        mt = self.tasks.get(tid)
        if not mt:
            return None
        for it in mt.items:
            if it.item_id == iid:
                # Max 1 retry for explicit not-executed failure per §7.5
                if can_retry and it.attempt < 2:
                    it.state = "READY"
                else:
                    it.state = "FAILED"
                it.reservation_id = None
                break
        return mt

    def on_call_unknown(self, reservation_id: str) -> Optional[ManagedTask]:
        info = self.res_to_item.get(reservation_id)
        if not info:
            return None
        tid, iid = info
        mt = self.tasks.get(tid)
        if not mt:
            return None
        for it in mt.items:
            if it.item_id == iid:
                it.state = "UNKNOWN"
                break
        return mt

    def is_task_finished(self, mt: ManagedTask) -> Tuple[bool, Optional[str]]:
        """Check whether all items reached terminal state (DONE/FAILED) with no UNKNOWN/RESERVED/DISPATCHED."""
        done = sum(1 for it in mt.items if it.state == "DONE")
        ready = sum(1 for it in mt.items if it.state == "READY")
        inflight = sum(1 for it in mt.items if it.state in ("RESERVED", "DISPATCHED"))
        unknown = sum(1 for it in mt.items if it.state == "UNKNOWN")
        if inflight > 0 or unknown > 0:
            return False, None
        if ready == 0:
            if done == len(mt.items):
                return True, "COMPLETED"
            if done > 0:
                return True, "PARTIAL"
            return True, "FAILED"
        return False, None

    def plan_live_call(self, estimate, balances, book, budget_u, max_price_ticks, auto_buy):
        """Single-model DEADLINE execution. One protected IOC per price level.

        A single worst-price order could require more cash on hold than the
        entire sweep costs. Splitting at level boundaries keeps exact budgets usable.
        """
        iid = book["instrument_id"]
        free = balances["positions"][iid]["free_ic"]
        need = compute_worst_case_ic(estimate.input_upper, estimate.output_cap)
        purchase = self.plan_purchase(book, free, need, balances["cash_free_u"], budget_u, max_price_ticks, auto_buy)
        return {**purchase, "input_upper": estimate.input_upper, "output_cap": estimate.output_cap}

    def plan_purchase(self, book, free, need, cash_free_u, budget_u, max_price_ticks, auto_buy=True):
        """Read-only sweep shared by actual delivery planning and inventory counterfactuals."""
        iid = book["instrument_id"]
        lots = ceil_div(max(0, need - free), self.lot_ic)
        asks = [a for a in book["asks"] if a["price_ticks"] <= max_price_ticks]
        filled, cost, worst = self.router.sweep_ask_cost(asks, lots)
        reason = None
        if book["phase"] != "CLOB":
            reason = "MARKET_CLOSED"
        elif lots and not auto_buy:
            reason = "INSUFFICIENT_IC"
        elif filled < lots:
            stop = book.get("self_trade_ticks")
            if stop is not None and stop <= max_price_ticks:
                reason = "SELF_TRADE"
            elif stop is not None or len(asks) < len(book["asks"]):
                reason = "PRICE_LIMIT"
            else:
                reason = "INSUFFICIENT_DEPTH"
        elif cost > min(budget_u, cash_free_u):
            reason = "BUDGET_OR_CASH_EXCEEDED"
        orders = []
        remaining = lots
        for level in asks:
            if reason or not remaining:
                break
            qty = min(level["qty_lots"], remaining)
            orders.append({"instrument_id": iid, "type": "LIMIT", "tif": "IOC", "side": "BUY",
                           "price_ticks": level["price_ticks"], "qty_lots": qty})
            remaining -= qty
        return {"instrument_id": iid,
                "missing_ic": max(0, need - free),
                "average_ticks": {"sum_ticks": cost // self.tick_size_u, "lots": filled} if filled else None,
                "required_ic": need, "free_ic": free, "buy_lots": lots, "executable_lots": filled,
                "estimated_cost_u": cost if filled == lots else None, "worst_ticks": worst,
                "orders": orders, "reason": reason}

    def plan_actions_for_task(
        self,
        mt: ManagedTask,
        ts_ms: int,
        asof_seq: int,
        core_task: Dict[str, Any],
        account_balances: Dict[str, Any],
        instruments_by_id: Dict[str, Dict[str, Any]],
        books_by_inst: Dict[str, Dict[str, Any]],
        open_child_orders: List[Dict[str, Any]],
        endpoints: List[EndpointSpec],
        earmarked_ic: Dict[str, int],
        next_auction_clear_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Compute deterministic actions: decision record, cancel orders, place orders, reserve+dispatch calls."""
        actions: Dict[str, Any] = {
            "decision": None,
            "plan_update": None,
            "cancel_orders": [],
            "place_orders": [],
            "reserve_calls": [],
            "finish_state": None,
        }

        if mt.state in ("COMPLETED", "PARTIAL", "FAILED", "CANCELLED"):
            return actions

        # Check completion
        finished, fin_state = self.is_task_finished(mt)
        if finished and fin_state:
            actions["finish_state"] = fin_state
            return actions

        if ts_ms >= mt.deadline_ms or mt.state == "DRAINING":
            # Past deadline or draining: no new orders or dispatches
            return actions

        ready_items = [it for it in mt.items if it.state == "READY"]
        inflight_count = sum(1 for it in mt.items if it.state in ("RESERVED", "DISPATCHED"))
        if not ready_items:
            return actions

        sample = ready_items[0]
        free_ic_by_inst = {
            iid: max(0, int(pos.get("free_ic", 0)) - earmarked_ic.get(iid, 0))
            for iid, pos in (account_balances.get("positions") or {}).items()
        }
        cash_free_u = int(account_balances.get("cash_free_u", 0))
        budget_left_u = max(0, int(core_task["budget_u"]) - int(core_task["spent_u"]) - int(core_task["committed_u"]))
        releasable_gtc_u = sum(
            int(o.get("leaves_lots", 0)) * int(o.get("price_ticks", 0)) * self.tick_size_u
            for o in open_child_orders
            if o.get("side") == "BUY" and o.get("tif") == "GTC"
        )

        route_dec: RouteDecision = self.router.select_route(
            ts_ms=ts_ms,
            task=core_task,
            remaining_items=len(ready_items),
            sample_input_tokens=sample.input_tokens,
            sample_output_cap=sample.output_cap,
            prefix_digest=sample.prefix_digest,
            endpoints=endpoints,
            books_by_inst=books_by_inst,
            instruments_by_id=instruments_by_id,
            free_ic_by_inst=free_ic_by_inst,
            cash_free_u=cash_free_u + releasable_gtc_u,
            budget_left_u=budget_left_u + releasable_gtc_u,
            rate_tracker=self.rate_tracker,
            current_endpoint_id=mt.current_endpoint_id,
            bound_mode=sample.bound_mode,
            cached_exact=sample.cached_tokens,
        )

        dec_id = self.next_decision_id()
        cand_summary = [
            {
                "endpoint_id": c.endpoint_id,
                "source": c.source,
                "instrument_id": c.instrument_id,
                "eligible": c.eligible,
                "reject_reason": c.reject_reason,
                "cash_cost_u": c.cash_cost_u,
                "opportunity_cost_u": c.opportunity_cost_u,
                "total_score_u": c.total_score_u,
                "warm_cache": c.warm_cache,
            }
            for c in route_dec.candidates
        ]

        if route_dec.selected is None:
            actions["decision"] = {
                "decision_id": dec_id,
                "strategy_id": f"task-{mt.policy.lower()}",
                "account_id": mt.account_id,
                "observed_seq": asof_seq,
                "reason_code": route_dec.reason_code,
                "features": {"task_id": mt.task_id, "ready_items": len(ready_items), "budget_left_u": budget_left_u, "candidates": cand_summary},
                "intent_ids": [],
            }
            if mt.state not in ("WAITING_FUNDS", "WAITING_MARKET"):
                actions["plan_update"] = {"plan_version": mt.plan_version, "state": "WAITING_MARKET", "reason_code": route_dec.reason_code}
            return actions

        sel = route_dec.selected
        ep_map = {e.endpoint_id: e for e in endpoints}
        ep = ep_map[sel.endpoint_id]

        # If switched route, bump plan_version and cancel open child orders of old plan first (§7.2)
        if route_dec.switched and open_child_orders:
            mt.plan_version += 1
            mt.current_endpoint_id = sel.endpoint_id
            for o in open_child_orders:
                actions["cancel_orders"].append({"order_id": o["order_id"], "reason": "ROUTE_SWITCH"})
            actions["plan_update"] = {"plan_version": mt.plan_version, "state": "PLANNING", "reason_code": route_dec.reason_code}
            actions["decision"] = {
                "decision_id": dec_id,
                "strategy_id": f"task-{mt.policy.lower()}",
                "account_id": mt.account_id,
                "observed_seq": asof_seq,
                "reason_code": route_dec.reason_code,
                "features": {"task_id": mt.task_id, "selected": sel.endpoint_id, "switched": True, "candidates": cand_summary},
                "intent_ids": [o["order_id"] for o in open_child_orders],
            }
            return actions

        mt.current_endpoint_id = sel.endpoint_id
        intent_ids: List[str] = []

        # === STEP A: Dispatch READY items that already have guaranteed inventory (or direct external budget) ===
        slots = max(0, mt.max_parallel - inflight_count)
        if sel.source == "INTERNAL" and sel.instrument_id:
            iid = sel.instrument_id
            avail_ic = free_ic_by_inst.get(iid, 0)
            for it in list(ready_items):
                if slots <= 0:
                    break
                req_ic = compute_worst_case_ic(it.input_tokens, it.output_cap, it.bound_mode, it.cached_tokens)
                if avail_ic < req_ic:
                    break
                ok_rate, _ = self.rate_tracker.can_dispatch(mt.account_id, ep, ts_ms, it.input_tokens + it.output_cap)
                if not ok_rate:
                    break
                rid = self.next_reservation_id(mt.task_id)
                actions["reserve_calls"].append({
                    "reservation_id": rid,
                    "task_id": mt.task_id,
                    "item": it,
                    "source": "INTERNAL",
                    "instrument_id": iid,
                    "endpoint": ep,
                    "reserved_ic": req_ic,
                    "reserved_u": 0,
                    "warm_cache": sel.warm_cache,
                })
                intent_ids.append(rid)
                avail_ic -= req_ic
                earmarked_ic[iid] = earmarked_ic.get(iid, 0) + req_ic
                slots -= 1

            # Update remaining ready items after immediate dispatches
            dispatched_ids = {rc["item"].item_id for rc in actions["reserve_calls"]}
            still_ready = [it for it in ready_items if it.item_id not in dispatched_ids]

            # === STEP B: Procure missing IC via market orders (§7.3–7.4) ===
            if still_ready and not mt.scripted_mode:
                inst = instruments_by_id.get(iid, {})
                phase = inst.get("phase", "CLOB")
                last_buy_ms = mt.deadline_ms - sel.remaining_ms
                slack_ms = last_buy_ms - ts_ms

                # If CLOB and inside escalation window (<= 15 min), cancel stale passive GTC orders FIRST
                # so they neither tie up committed_u nor mask missing_ic!
                stale_gtcs = [
                    o for o in open_child_orders
                    if phase == "CLOB" and slack_ms <= 900_000 and o.get("tif") == "GTC"
                ]
                if stale_gtcs:
                    for o in stale_gtcs:
                        actions["cancel_orders"].append({"order_id": o["order_id"], "reason": "DEADLINE_ESCALATE"})
                    actions["decision"] = {
                        "decision_id": dec_id,
                        "strategy_id": f"task-{mt.policy.lower()}",
                        "account_id": mt.account_id,
                        "observed_seq": asof_seq,
                        "reason_code": "DEADLINE_ESCALATE_CANCEL_GTC",
                        "features": {"task_id": mt.task_id, "slack_ms": slack_ms, "cancelled": [o["order_id"] for o in stale_gtcs]},
                        "intent_ids": [o["order_id"] for o in stale_gtcs],
                    }
                    return actions

                need_ic = sum(
                    compute_worst_case_ic(it.input_tokens, it.output_cap, it.bound_mode, it.cached_tokens)
                    for it in still_ready
                )
                pending_ic = sum(
                    int(o.get("leaves_lots", 0))
                    for o in open_child_orders
                    if o.get("instrument_id") == iid and o.get("side") == "BUY"
                ) * self.lot_ic
                missing_ic = max(0, need_ic - avail_ic - pending_ic)

                # Apply TWAP slicing cap if policy == TWAP
                if mt.policy == "TWAP" and missing_ic > 0:
                    total_window = max(1, mt.deadline_ms - mt.created_ms)
                    elapsed = max(0, ts_ms - mt.created_ms)
                    slice_j = min(mt.twap_slices, (elapsed * mt.twap_slices) // total_window + 1)
                    total_need_lots = ceil_div(
                        sum(compute_worst_case_ic(it.input_tokens, it.output_cap, it.bound_mode, it.cached_tokens) for it in mt.items),
                        self.lot_ic,
                    )
                    cum_target_lots = (total_need_lots * slice_j) // mt.twap_slices
                    already_covered = ceil_div(
                        sum(compute_worst_case_ic(it.input_tokens, it.output_cap, it.bound_mode, it.cached_tokens) for it in mt.items if it.state != "READY")
                        + avail_ic
                        + pending_ic,
                        self.lot_ic,
                    )
                    wanted_lots = max(0, min(ceil_div(missing_ic, self.lot_ic), max(1, cum_target_lots - already_covered)))
                else:
                    wanted_lots = ceil_div(missing_ic, self.lot_ic)

                if wanted_lots > 0:
                    ref_ticks = inst.get("ref_ticks")
                    book = books_by_inst.get(iid, {"bids": [], "asks": []})
                    asks = book.get("asks", [])
                    ask1 = int(asks[0]["price_ticks"]) if asks else None

                    # Determine order price, TIF, and whether to buy now or fallback to external
                    order_spec = None
                    if phase == "FBA":
                        # Participate in FBA batch with limit <= ref (or max_price_ticks)
                        cap_px = ref_ticks if ref_ticks else 100
                        if mt.max_price_ticks is not None:
                            cap_px = min(cap_px, mt.max_price_ticks)
                        if cap_px > 0:
                            affordable = min(cash_free_u, budget_left_u) // (cap_px * self.tick_size_u)
                            qty = min(wanted_lots, affordable, mt.max_child_lots)
                            if qty > 0:
                                order_spec = ("LIMIT", "BATCH", cap_px, qty, "FBA_PRE_BUY")
                    elif phase == "CLOB":
                        if mt.policy == "OPPORTUNISTIC" and slack_ms > 900_000:
                            # Opportunistic: only take asks <= 75% of ref when >15m left (§8.3 B)
                            if ask1 is not None and ref_ticks and ask1 <= (ref_ticks * 75) // 100:
                                cap_px = min(ask1, mt.max_price_ticks) if mt.max_price_ticks else ask1
                                affordable = min(cash_free_u, budget_left_u) // (cap_px * self.tick_size_u)
                                qty = min(wanted_lots, affordable, mt.max_child_lots)
                                if qty > 0:
                                    order_spec = ("LIMIT", "IOC", cap_px, qty, "OPPORTUNISTIC_DISCOUNT_BUY")
                        elif slack_ms > 900_000:
                            # > 15 min slack: passive GTC up to 90% ref (or take ask if <= 90% ref) (§7.4)
                            if not open_child_orders:
                                passive_px = max(1, (ref_ticks * 90) // 100) if ref_ticks else (ask1 or 90)
                                if mt.max_price_ticks is not None:
                                    passive_px = min(passive_px, mt.max_price_ticks)
                                affordable = min(cash_free_u, budget_left_u) // (passive_px * self.tick_size_u)
                                qty = min(wanted_lots, affordable, mt.max_child_lots)
                                if qty > 0:
                                    order_spec = ("LIMIT", "GTC", passive_px, qty, "DEADLINE_PASSIVE_GTC")
                        else:
                            # <= 15 min slack: cancel stale GTCs and send protected IOC if ask exists!
                            for o in open_child_orders:
                                if o.get("tif") == "GTC":
                                    actions["cancel_orders"].append({"order_id": o["order_id"], "reason": "DEADLINE_ESCALATE"})
                            if ask1 is not None:
                                prot_cands = [(ask1 * (10000 + mt.slippage_bps)) // 10000]
                                if mt.max_price_ticks is not None:
                                    prot_cands.append(mt.max_price_ticks)
                                if ref_ticks is not None and ref_ticks > 0:
                                    prot_cands.append(ref_ticks)
                                cap_px = max(1, min(prot_cands))
                                if cap_px >= ask1:
                                    affordable = min(cash_free_u, budget_left_u) // (cap_px * self.tick_size_u)
                                    qty = min(wanted_lots, affordable, mt.max_child_lots)
                                    if qty > 0:
                                        order_spec = ("LIMIT", "IOC", cap_px, qty, "DEADLINE_ACTIVE_IOC")
                            elif slack_ms <= 60_000 and mt.allow_external:
                                # <= 1 min slack and no asks: try external fallback if allowed & within budget!
                                ext_eps = [
                                    e for e in endpoints
                                    if e.source == "EXTERNAL"
                                    and e.healthy
                                    and (not mt.allowed_external_models or e.endpoint_id in mt.allowed_external_models or e.model in mt.allowed_external_models)
                                    and e.quality_for_kind(mt.kind) >= mt.quality_min_bps
                                ]
                                if ext_eps:
                                    ext_ep = sorted(ext_eps, key=lambda e: compute_external_cost_u(sample.input_tokens, 0, sample.output_cap, e))[0]
                                    for it in still_ready:
                                        if slots <= 0:
                                            break
                                        worst_u = compute_external_cost_u(it.input_tokens, 0, it.output_cap, ext_ep)
                                        if worst_u <= min(cash_free_u, budget_left_u):
                                            ok_r, _ = self.rate_tracker.can_dispatch(mt.account_id, ext_ep, ts_ms, it.input_tokens + it.output_cap)
                                            if ok_r:
                                                rid = self.next_reservation_id(mt.task_id)
                                                actions["reserve_calls"].append({
                                                    "reservation_id": rid,
                                                    "task_id": mt.task_id,
                                                    "item": it,
                                                    "source": "EXTERNAL",
                                                    "instrument_id": None,
                                                    "endpoint": ext_ep,
                                                    "reserved_ic": 0,
                                                    "reserved_u": worst_u,
                                                    "warm_cache": False,
                                                })
                                                intent_ids.append(rid)
                                                budget_left_u -= worst_u
                                                cash_free_u -= worst_u
                                                slots -= 1

                    if order_spec is not None:
                        otype, tif, px, qty, o_reason = order_spec
                        coid = self.next_client_order_id(mt.task_id)
                        actions["place_orders"].append({
                            "account_id": mt.account_id,
                            "client_order_id": coid,
                            "instrument_id": iid,
                            "side": "BUY",
                            "type": otype,
                            "tif": tif,
                            "post_only": False,
                            "price_ticks": px,
                            "qty_lots": qty,
                            "task_id": mt.task_id,
                            "decision_id": dec_id,
                            "plan_version": mt.plan_version,
                            "order_reason": o_reason,
                        })
                        intent_ids.append(coid)

        else:
            # External endpoint directly selected by SmartRouter!
            for it in ready_items:
                if slots <= 0:
                    break
                # Reserve conservative worst-case cold upper bound unless fixture guaranteed
                if sel.warm_cache and it.bound_mode == "EXACT_FIXTURE":
                    res_u = compute_external_cost_u(0, it.input_tokens, it.output_cap, ep)
                else:
                    res_u = compute_external_cost_u(it.input_tokens, 0, it.output_cap, ep)
                if res_u > min(cash_free_u, budget_left_u):
                    break
                ok_r, _ = self.rate_tracker.can_dispatch(mt.account_id, ep, ts_ms, it.input_tokens + it.output_cap)
                if not ok_r:
                    break
                rid = self.next_reservation_id(mt.task_id)
                actions["reserve_calls"].append({
                    "reservation_id": rid,
                    "task_id": mt.task_id,
                    "item": it,
                    "source": "EXTERNAL",
                    "instrument_id": None,
                    "endpoint": ep,
                    "reserved_ic": 0,
                    "reserved_u": res_u,
                    "warm_cache": sel.warm_cache,
                })
                intent_ids.append(rid)
                budget_left_u -= res_u
                cash_free_u -= res_u
                slots -= 1

        next_state = "RUNNING" if (actions["reserve_calls"] or inflight_count > 0) else ("PLANNING" if actions["place_orders"] else "WAITING_MARKET")
        if mt.state != next_state:
            actions["plan_update"] = {"plan_version": mt.plan_version, "state": next_state, "reason_code": route_dec.reason_code}
            mt.state = next_state

        if intent_ids or mt.last_plan_ts_ms == 0 or route_dec.switched:
            mt.last_plan_ts_ms = ts_ms
            actions["decision"] = {
                "decision_id": dec_id,
                "strategy_id": f"task-{mt.policy.lower()}",
                "account_id": mt.account_id,
                "observed_seq": asof_seq,
                "reason_code": route_dec.reason_code,
                "features": {
                    "task_id": mt.task_id,
                    "selected_endpoint": sel.endpoint_id,
                    "selected_source": sel.source,
                    "warm_cache": sel.warm_cache,
                    "ready_items": len(ready_items),
                    "budget_left_u": budget_left_u,
                    "candidates": cand_summary,
                },
                "intent_ids": intent_ids,
            }
        return actions
