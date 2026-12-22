"""Smart execution router: filtering, multi-level book sweep, warm-cache TTL=300s, penalties & hysteresis (§7.4)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from tokenx.execution.meter import (
    EndpointSpec,
    RateTracker,
    ceil_div,
    compute_external_cost_u,
    compute_worst_case_ic,
)


@dataclass
class RouteCandidate:
    endpoint_id: str
    source: str  # "INTERNAL" or "EXTERNAL"
    instrument_id: Optional[str]
    model: str
    eligible: bool
    reject_reason: Optional[str] = None
    cash_cost_u: int = 0
    opportunity_cost_u: int = 0
    time_penalty_u: int = 0
    quality_penalty_u: int = 0
    switch_penalty_u: int = 0
    total_score_u: int = 0
    warm_cache: bool = False
    usable_parallel: int = 0
    remaining_ms: int = 0
    executable_lots: int = 0
    worst_ask_ticks: Optional[int] = None


@dataclass
class RouteDecision:
    selected: Optional[RouteCandidate]
    reason_code: str
    candidates: List[RouteCandidate] = field(default_factory=list)
    switched: bool = False


class SmartRouter:
    """Filters and ranks internal + external endpoints with warm-cache awareness and 5% switching hysteresis."""

    def __init__(
        self,
        time_penalty_u_per_sec: int = 100,
        quality_penalty_u_per_100bps: int = 10,
        switch_penalty_u: int = 0,
        hysteresis_bps: int = 500,  # 5% minimum savings required to switch
        lot_ic: int = 1000,
        tick_size_u: int = 100,
    ):
        self.time_penalty_u_per_sec = time_penalty_u_per_sec
        self.quality_penalty_u_per_100bps = quality_penalty_u_per_100bps
        self.switch_penalty_u = switch_penalty_u
        self.hysteresis_bps = hysteresis_bps
        self.lot_ic = lot_ic
        self.tick_size_u = tick_size_u
        # (account_id, session_id, model, endpoint_id, prefix_digest) -> last_warm_ts_ms
        self.warm_cache_map: Dict[Tuple[str, str, str, str, str], int] = {}

    def mark_warm(self, account_id: str, session_id: str, model: str, endpoint_id: str, prefix_digest: str, ts_ms: int) -> None:
        if session_id:
            self.warm_cache_map[(account_id, session_id, model, endpoint_id, prefix_digest)] = ts_ms

    def is_warm(self, account_id: str, session_id: str, model: str, endpoint_id: str, prefix_digest: str, ts_ms: int, ttl_ms: int) -> bool:
        if not session_id:
            return False
        last_ts = self.warm_cache_map.get((account_id, session_id, model, endpoint_id, prefix_digest))
        if last_ts is None:
            return False
        return (ts_ms - last_ts) <= ttl_ms

    @staticmethod
    def executable_asks(orders, iid, account_id):
        return SmartRouter._executable(orders, iid, account_id, "SELL", 1)

    @staticmethod
    def executable_bids(orders, iid, account_id):
        return SmartRouter._executable(orders, iid, account_id, "BUY", -1)

    @staticmethod
    def _executable(orders, iid, account_id, side, direction):
        """Only the FIFO prefix before an own order is executable, even at the same price."""
        resting = sorted((o for o in orders if o["instrument_id"] == iid and o["side"] == side
                          and o["leaves_lots"] and o["status"] in ("OPEN", "PARTIALLY_FILLED")),
                         key=lambda o: (direction * o["price_ticks"], o["accepted_seq"]))
        levels = []
        for order in resting:
            price = order["price_ticks"]
            if order["account_id"] == account_id:
                return levels, price
            if not levels or levels[-1]["price_ticks"] != price:
                levels.append({"price_ticks": price, "qty_lots": 0})
            levels[-1]["qty_lots"] += order["leaves_lots"]
        return levels, None

    def sweep_ask_cost(self, asks: List[Dict[str, int]], wanted_lots: int) -> Tuple[int, int, Optional[int]]:
        """Sweep executable ask book across 10+ levels; returns (filled_lots, total_cost_u, worst_px_ticks)."""
        rem = wanted_lots
        filled = 0
        cost = 0
        worst_px = None
        for lvl in asks:
            if rem <= 0:
                break
            px = int(lvl["price_ticks"])
            qty = int(lvl["qty_lots"])
            take = min(rem, qty)
            if take > 0:
                filled += take
                cost += take * px * self.tick_size_u
                worst_px = px
                rem -= take
        return filled, cost, worst_px

    def estimate_bid_opportunity_cost(self, bids: List[Dict[str, int]], use_ic: int, ref_ticks: Optional[int]) -> int:
        """Opportunity cost of owned IC using executable bid sweep (prorated to use_ic)."""
        if use_ic <= 0:
            return 0
        lots_needed = ceil_div(use_ic, self.lot_ic)
        rem = lots_needed
        total_u = 0
        covered = 0
        for lvl in bids:
            if rem <= 0:
                break
            px = int(lvl["price_ticks"])
            qty = int(lvl["qty_lots"])
            take = min(rem, qty)
            total_u += take * px * self.tick_size_u
            covered += take
            rem -= take
        if covered == 0:
            if ref_ticks:
                return (use_ic * ref_ticks * self.tick_size_u) // self.lot_ic
            return 0
        avg_per_lot = total_u // covered
        return (avg_per_lot * use_ic) // self.lot_ic

    def select_route(
        self,
        ts_ms: int,
        task: Dict[str, Any],
        remaining_items: int,
        sample_input_tokens: int,
        sample_output_cap: int,
        prefix_digest: str,
        endpoints: List[EndpointSpec],
        books_by_inst: Dict[str, Dict[str, Any]],
        instruments_by_id: Dict[str, Dict[str, Any]],
        free_ic_by_inst: Dict[str, int],
        cash_free_u: int,
        budget_left_u: int,
        rate_tracker: RateTracker,
        current_endpoint_id: Optional[str] = None,
        bound_mode: str = "COLD",
        cached_exact: int = 0,
    ) -> RouteDecision:
        account_id = task["account_id"]
        kind = task.get("kind", "CODE_EVAL")
        quality_min = int(task.get("quality_min_bps", 0))
        deadline_ms = int(task["deadline_ms"])
        allow_external = bool(task.get("allow_external", False))
        allow_switch = bool(task.get("allow_switch", False))
        max_parallel = int(task.get("max_parallel", 2))
        allowed_insts = set(task.get("allowed_instruments") or [])
        allowed_ext = set(task.get("allowed_external_models") or [])
        session_id = task.get("session_id") or ""
        tokens_per_item = sample_input_tokens + sample_output_cap

        candidates: List[RouteCandidate] = []
        eligible_list: List[RouteCandidate] = []

        for ep in sorted(endpoints, key=lambda e: e.endpoint_id):
            cand = RouteCandidate(
                endpoint_id=ep.endpoint_id,
                source=ep.source,
                instrument_id=ep.instrument_id,
                model=ep.model,
                eligible=False,
            )

            # 1. Whitelist filter
            if ep.source == "INTERNAL":
                if not ep.instrument_id or (allowed_insts and ep.instrument_id not in allowed_insts):
                    cand.reject_reason = "NOT_IN_WHITELIST"
                    candidates.append(cand)
                    continue
                inst = instruments_by_id.get(ep.instrument_id, {})
                if inst.get("status") == "EXPIRED" or inst.get("phase") == "EXPIRED":
                    cand.reject_reason = "INSTRUMENT_EXPIRED"
                    candidates.append(cand)
                    continue
            else:
                if not allow_external:
                    cand.reject_reason = "EXTERNAL_DISABLED"
                    candidates.append(cand)
                    continue
                if allowed_ext and ep.endpoint_id not in allowed_ext and ep.model not in allowed_ext:
                    cand.reject_reason = "NOT_IN_EXTERNAL_WHITELIST"
                    candidates.append(cand)
                    continue

            # 2. Switch constraint if already locked onto a healthy endpoint
            if current_endpoint_id and not allow_switch and ep.endpoint_id != current_endpoint_id:
                cand.reject_reason = "SWITCH_DISALLOWED"
                candidates.append(cand)
                continue

            # 3. Capability, quality & health filters
            if not ep.healthy:
                cand.reject_reason = "ENDPOINT_UNHEALTHY"
                candidates.append(cand)
                continue
            if sample_input_tokens > ep.context_length or sample_output_cap > ep.max_completion_tokens:
                cand.reject_reason = "CONTEXT_OR_OUTPUT_CAP"
                candidates.append(cand)
                continue
            q_bps = ep.quality_for_kind(kind)
            if q_bps < quality_min:
                cand.reject_reason = "QUALITY_BELOW_MIN"
                candidates.append(cand)
                continue

            # 4. Rate capacity & usable parallel check (avoid division by zero per §7.3!)
            if ep.rpm <= 0 or ep.tpm <= 0 or ep.max_inflight <= 0:
                cand.reject_reason = "RATE_LIMIT_ZERO"
                candidates.append(cand)
                continue
            acc_b = rate_tracker.account_bucket(account_id)
            ep_b = rate_tracker.endpoint_bucket(ep)
            avail_parallel = min(
                max_parallel,
                max(0, acc_b.max_inflight - acc_b.inflight),
                max(0, ep_b.max_inflight - ep_b.inflight),
            )
            usable_parallel = min(max_parallel, acc_b.max_inflight, ep_b.max_inflight)
            if usable_parallel <= 0:
                cand.reject_reason = "ZERO_USABLE_PARALLEL"
                candidates.append(cand)
                continue
            if tokens_per_item > ep.tpm or tokens_per_item > acc_b.tpm:
                cand.reject_reason = "TPM_TOO_LOW"
                candidates.append(cand)
                continue

            # Estimate remaining execution time
            rpm_cap = min(ep.rpm, acc_b.rpm)
            tpm_cap = min(ep.tpm, acc_b.tpm)
            items_per_min_rpm = rpm_cap
            items_per_min_tpm = max(1, tpm_cap // max(1, tokens_per_item))
            eff_items_per_min = max(1, min(items_per_min_rpm, items_per_min_tpm))
            batches = ceil_div(max(1, remaining_items), usable_parallel)
            latency_time_ms = batches * ep.latency_ms
            rate_time_ms = ceil_div(max(0, remaining_items - 1) * 60_000, eff_items_per_min)
            rem_ms = max(latency_time_ms, rate_time_ms)
            cand.usable_parallel = avail_parallel if avail_parallel > 0 else usable_parallel
            cand.remaining_ms = rem_ms

            if ts_ms + ep.latency_ms > deadline_ms:
                cand.reject_reason = "DEADLINE_TOO_CLOSE"
                candidates.append(cand)
                continue

            # 5. Cache warmth check
            warm = self.is_warm(account_id, session_id, ep.model, ep.endpoint_id, prefix_digest, ts_ms, ep.cache_ttl_ms)
            cand.warm_cache = warm

            # 6. Cost computation in micro-yuan
            if ep.source == "INTERNAL" and ep.instrument_id:
                need_ic_one = compute_worst_case_ic(sample_input_tokens, sample_output_cap, bound_mode, cached_exact)
                own_ic = free_ic_by_inst.get(ep.instrument_id, 0)
                book = books_by_inst.get(ep.instrument_id, {"bids": [], "asks": []})
                inst = instruments_by_id.get(ep.instrument_id, {})
                ref_ticks = inst.get("ref_ticks")

                use_own = min(own_ic, need_ic_one)
                missing_ic = max(0, need_ic_one - use_own)
                opp_u = self.estimate_bid_opportunity_cost(book.get("bids", []), use_own, ref_ticks)

                cash_u = 0
                if missing_ic > 0:
                    wanted_lots = ceil_div(missing_ic, self.lot_ic)
                    filled_lots, sweep_u, worst_px = self.sweep_ask_cost(book.get("asks", []), wanted_lots)
                    cand.executable_lots = filled_lots
                    cand.worst_ask_ticks = worst_px
                    if filled_lots == 0:
                        # No immediate ask depth: allow waiting/bidding at ref price if budget permits
                        est_px = ref_ticks if ref_ticks else 100
                        cash_u = wanted_lots * est_px * self.tick_size_u
                    else:
                        # Executable depth cost + remaining estimated at worst_px or ref
                        rem_lots = wanted_lots - filled_lots
                        est_tail_px = worst_px if worst_px is not None else (ref_ticks or 100)
                        cash_u = sweep_u + rem_lots * est_tail_px * self.tick_size_u

                    if cash_u > min(cash_free_u, budget_left_u):
                        cand.cash_cost_u = cash_u
                        cand.reject_reason = "BUDGET_OR_CASH_EXCEEDED"
                        candidates.append(cand)
                        continue
                cand.cash_cost_u = cash_u
                cand.opportunity_cost_u = opp_u
            else:
                # External direct cost: warm cache uses cached price for prefix, cold uses uncached!
                if warm:
                    ext_u = compute_external_cost_u(0, sample_input_tokens, sample_output_cap, ep)
                else:
                    ext_u = compute_external_cost_u(sample_input_tokens, 0, sample_output_cap, ep)
                # Budget check uses worst-case cold upper bound for reservation safety!
                worst_ext_u = compute_external_cost_u(sample_input_tokens, 0, sample_output_cap, ep)
                cand.cash_cost_u = ext_u
                if worst_ext_u > min(cash_free_u, budget_left_u) and not warm:
                    cand.reject_reason = "BUDGET_OR_CASH_EXCEEDED"
                    candidates.append(cand)
                    continue
                if ext_u > min(cash_free_u, budget_left_u):
                    cand.reject_reason = "BUDGET_OR_CASH_EXCEEDED"
                    candidates.append(cand)
                    continue

            # 7. Penalties (per §7.4 rule 4: do NOT double-count cold-cache input cost in switch_penalty!)
            time_pen = (ep.latency_ms // 1000) * self.time_penalty_u_per_sec
            qual_pen = ((10000 - q_bps) // 100) * self.quality_penalty_u_per_100bps
            sw_pen = self.switch_penalty_u if (current_endpoint_id and ep.endpoint_id != current_endpoint_id) else 0
            cand.time_penalty_u = time_pen
            cand.quality_penalty_u = qual_pen
            cand.switch_penalty_u = sw_pen
            cand.total_score_u = cand.cash_cost_u + cand.opportunity_cost_u + time_pen + qual_pen + sw_pen
            cand.eligible = True
            candidates.append(cand)
            eligible_list.append(cand)

        if not eligible_list:
            return RouteDecision(selected=None, reason_code="NO_ELIGIBLE_ROUTE", candidates=candidates)

        # Deterministic sort: score ASC, prefer current endpoint on tie, then endpoint_id ASC
        eligible_list.sort(
            key=lambda c: (c.total_score_u, 0 if c.endpoint_id == current_endpoint_id else 1, c.endpoint_id)
        )
        best = eligible_list[0]

        # Check switching hysteresis (5% savings required unless current endpoint became ineligible/unhealthy)
        if current_endpoint_id:
            cur_cand = next((c for c in eligible_list if c.endpoint_id == current_endpoint_id), None)
            if cur_cand is not None:
                if best.endpoint_id == current_endpoint_id:
                    reason = "KEEP_WARM_CACHE" if cur_cand.warm_cache else "KEEP_CURRENT_BEST"
                    return RouteDecision(selected=cur_cand, reason_code=reason, candidates=candidates, switched=False)
                # Compare savings percentage against 5% hysteresis
                threshold = cur_cand.total_score_u * (10000 - self.hysteresis_bps) // 10000
                if best.total_score_u > threshold:
                    reason = "KEEP_WARM_CACHE" if cur_cand.warm_cache else "HYSTERESIS_HOLD"
                    return RouteDecision(selected=cur_cand, reason_code=reason, candidates=candidates, switched=False)
                return RouteDecision(selected=best, reason_code="SWITCH_LOWER_COST", candidates=candidates, switched=True)
            else:
                return RouteDecision(selected=best, reason_code="SWITCH_FAILOVER", candidates=candidates, switched=True)

        reason = "SELECT_WARM_CACHE" if best.warm_cache else ("SELECT_INTERNAL" if best.source == "INTERNAL" else "SELECT_EXTERNAL")
        return RouteDecision(selected=best, reason_code=reason, candidates=candidates, switched=False)
