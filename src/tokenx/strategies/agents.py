"""L/H/B/S demand-forecasting agents and expiry-aware inventory Market Maker (§8.3–8.4, T26)."""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from tokenx.execution.meter import ceil_div
from tokenx.strategies.base import Intent, View

DAY_MS = 86_400_000
HOUR_MS = 3_600_000
TEN_MIN_MS = 600_000


def compute_consumable_cap_ic(free_ic: int, r_ic_per_min: int, rem_ms: int) -> int:
    """§8.3 effective self-consumable IC cap before expiry."""
    if rem_ms <= 0 or r_ic_per_min <= 0:
        return 0
    return min(free_ic, (r_ic_per_min * rem_ms) // 60_000)


def mm_quote(
    q: int,
    rem_ms: int,
    ref: int,
    mid: Optional[int],
    free_lots: int,
    cash_free_u: int,
    tick_size_u: int = 100,
    target_base_lots: int = 20,
    max_inventory_lots: int = 40,
    decay_days: int = 3,
) -> Tuple[int, int, int, int]:
    """Exact §8.4 expiry-aware inventory market maker quote rule."""
    target = target_base_lots * min(max(0, rem_ms), decay_days * DAY_MS) // (decay_days * DAY_MS)
    center = ref * 9 // 10 if mid is None else (3 * mid + ref) // 4
    skew = max(-10, min(20, q - target))
    fair = max(1, center - skew * max(1, ref // 200))
    half = max(1, ref // 50)
    bid = min(fair - half, ref - 2)
    ask = max(1, min(fair + half, ref - 1))
    buy = 0
    if bid > 0 and bid < ask and rem_ms > HOUR_MS:
        buy = max(0, min(2, max_inventory_lots - q, cash_free_u // (bid * tick_size_u)))
    sell = min(2 if rem_ms > HOUR_MS else 6, max(0, free_lots))
    return bid, buy, ask, sell


class MarketMakerStrategy:
    """Expiry-aware two-sided CLOB / one-sided FBA market maker (M accounts; §8.4, T26)."""

    def __init__(self, account_id: str, instrument_id: str):
        self.strategy_id = f"mm:{account_id}"
        self.account_id = account_id
        self.instrument_id = instrument_id
        self.enabled = True
        self.params: Dict[str, Any] = {"target_base_lots": 20, "max_inventory_lots": 40}
        self.last_target_lots = 20
        self.last_fair_ticks: Optional[int] = None

    def dump_state(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "params": dict(self.params),
            "last_target_lots": self.last_target_lots,
            "last_fair_ticks": self.last_fair_ticks,
        }

    def load_state(self, state: Dict[str, Any]) -> None:
        self.enabled = bool(state.get("enabled", True))
        self.params.update(state.get("params", {}))
        self.last_target_lots = int(state.get("last_target_lots", 20))
        self.last_fair_ticks = state.get("last_fair_ticks")

    def on_event(self, view: View, event: Dict[str, Any]) -> List[Intent]:
        if not self.enabled or view.phase == "EXPIRED":
            return []

        rem_ms = max(0, view.expiry_ms - view.ts_ms)
        intents: List[Intent] = []

        # Missing or invalid reference (< 3 ticks): cancel all open quotes & pause (§8.4, T26!)
        if view.ref_ticks is None or view.ref_ticks < 3:
            for o in view.open_orders:
                intents.append(Intent(action="CANCEL", reason_code="MM_NO_VALID_REF", observed_seq=view.asof_seq, order_id=o["order_id"]))
            if not intents:
                intents.append(Intent(action="WAIT", reason_code="MM_NO_VALID_REF", observed_seq=view.asof_seq))
            return intents

        # Cancel existing open orders first; wait for cancel confirmation before requoting if any open
        if view.open_orders and event.get("phase_step") != "POST_CANCEL":
            for o in view.open_orders:
                intents.append(Intent(action="CANCEL", reason_code="MM_REQUOTE_CANCEL", observed_seq=view.asof_seq, order_id=o["order_id"]))
            return intents

        ref = int(view.ref_ticks)
        q = (view.free_ic + view.order_ic) // view.lot_ic
        free_lots = view.free_ic // view.lot_ic

        best_bid = view.bids[0].price_ticks if view.bids else None
        best_ask = view.asks[0].price_ticks if view.asks else None
        mid = ((best_bid + best_ask) // 2) if (best_bid is not None and best_ask is not None) else None

        days = self.params.get("decay_days", 3)
        base = self.params.get("target_base_lots", 20)
        bid, buy, ask, sell = mm_quote(q, rem_ms, ref, mid, free_lots, view.cash_free_u, view.tick_size_u,
                                       base, self.params.get("max_inventory_lots", 40), days)
        target = base * min(rem_ms, days * DAY_MS) // (days * DAY_MS)
        self.last_target_lots = target
        self.last_fair_ticks = (bid + ask) // 2 if bid > 0 else ask

        feats = {
            "q_lots": q,
            "target_lots": target,
            "rem_ms": rem_ms,
            "ref_ticks": ref,
            "mid_ticks": mid,
            "raw_bid": bid,
            "raw_ask": ask,
        }

        if view.phase == "FBA":
            # FBA: strictly ONE side per batch (§8.4)
            if q < target and buy > 0 and rem_ms > HOUR_MS:
                intents.append(Intent(
                    action="PLACE", reason_code="MM_FBA_REBUILD_INV", observed_seq=view.asof_seq,
                    side="BUY", price_ticks=bid, qty_lots=buy, tif="BATCH", features=feats,
                ))
            elif q > target and sell > 0:
                intents.append(Intent(
                    action="PLACE", reason_code="MM_FBA_UNWIND_INV", observed_seq=view.asof_seq,
                    side="SELL", price_ticks=ask, qty_lots=sell, tif="BATCH", features=feats,
                ))
            else:
                intents.append(Intent(action="WAIT", reason_code="MM_FBA_AT_TARGET", observed_seq=view.asof_seq, features=feats))
            return intents

        # CLOB phase
        # Last 10 minutes: allow aggressive IOC sell at best_bid to unwind remaining inventory! (§8.4)
        if rem_ms <= TEN_MIN_MS:
            if sell > 0 and best_bid is not None and best_bid > 0:
                intents.append(Intent(
                    action="PLACE", reason_code="MM_EXPIRY_IOC_UNWIND", observed_seq=view.asof_seq,
                    side="SELL", price_ticks=best_bid, qty_lots=sell, tif="IOC", features=feats,
                ))
            else:
                intents.append(Intent(action="WAIT", reason_code="MM_EXPIRY_HOLD", observed_seq=view.asof_seq, features=feats))
            return intents

        # Normal passive CLOB quoting: never cross opposite best, never self-trade, positive spread
        adj_bid = bid
        if best_ask is not None:
            adj_bid = min(adj_bid, best_ask - 1)
        adj_ask = ask
        if best_bid is not None:
            adj_ask = max(adj_ask, best_bid + 1)
        if adj_bid >= adj_ask:
            # Prefer unwinding side if inventory > target, else skip narrower side
            if q > target:
                buy = 0
            else:
                sell = 0

        if buy > 0 and adj_bid > 0 and rem_ms > HOUR_MS:
            # Re-verify affordability at adj_bid
            aff = view.cash_free_u // (adj_bid * view.tick_size_u)
            buy_qty = min(buy, aff)
            if buy_qty > 0:
                intents.append(Intent(
                    action="PLACE", reason_code="MM_PASSIVE_BID", observed_seq=view.asof_seq,
                    side="BUY", price_ticks=adj_bid, qty_lots=buy_qty, tif="GTC", post_only=True, features=feats,
                ))
        if sell > 0 and adj_ask > 0:
            intents.append(Intent(
                action="PLACE", reason_code="MM_PASSIVE_ASK", observed_seq=view.asof_seq,
                side="SELL", price_ticks=adj_ask, qty_lots=sell, tif="GTC", post_only=True, features=feats,
            ))

        if not intents:
            intents.append(Intent(action="WAIT", reason_code="MM_NO_VALID_QUOTE", observed_seq=view.asof_seq, features=feats))
        return intents


class ConsumerStrategy:
    """L / H / B / S inventory & procurement strategies with EWMA demand forecasting (§8.3)."""

    def __init__(self, account_id: str, kind: str, instrument_id: str, daily_mean_tasks: int, params=None):
        self.params = params or {}
        self.strategy_id = f"{kind.lower()}:{account_id}"
        self.account_id = account_id
        self.kind = kind  # L, H, B, S
        self.instrument_id = instrument_id
        self.enabled = True
        self.forecast_daily_ic = int(daily_mean_tasks) * 1000
        self.today_demand_ic = 0
        self.unsecured_arrived_ic = 0

    def record_demand(self, ic: int) -> None:
        self.today_demand_ic += int(ic)

    def on_day_rollover(self) -> None:
        """§8.3 exact integer EWMA: d = (3*d + yesterday_demand_ic + 2) // 4."""
        self.forecast_daily_ic = (3 * self.forecast_daily_ic + self.today_demand_ic + 2) // 4
        self.today_demand_ic = 0

    def light_forecast(self, view: View) -> Dict[str, int]:
        """The same surplus estimate drives both the operator view and sell intents."""
        rem = max(0, view.expiry_ms - view.ts_ms)
        safety = self.forecast_daily_ic * self.params.get("safety_days", 1) if rem > DAY_MS else 0
        demand = max(1, ceil_div(rem, DAY_MS)) * self.forecast_daily_ic + self.unsecured_arrived_ic
        keep = min(demand + safety, compute_consumable_cap_ic(view.free_ic, view.r_ic_per_min, rem))
        return {"forecast_ic": demand, "safety_ic": safety, "keep_ic": keep,
                "surplus_ic": max(0, view.free_ic - keep)}

    def dump_state(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "forecast_daily_ic": self.forecast_daily_ic,
            "today_demand_ic": self.today_demand_ic,
            "unsecured_arrived_ic": self.unsecured_arrived_ic,
        }

    def load_state(self, state: Dict[str, Any]) -> None:
        self.enabled = bool(state.get("enabled", True))
        self.forecast_daily_ic = int(state.get("forecast_daily_ic", self.forecast_daily_ic))
        self.today_demand_ic = int(state.get("today_demand_ic", 0))
        self.unsecured_arrived_ic = int(state.get("unsecured_arrived_ic", 0))

    def on_event(self, view: View, event: Dict[str, Any]) -> List[Intent]:
        if not self.enabled or view.phase == "EXPIRED" or view.ref_ticks is None or view.ref_ticks <= 0:
            return []

        rem_ms = max(0, view.expiry_ms - view.ts_ms)
        rem_days_ceil = max(1, ceil_div(rem_ms, DAY_MS))
        ref = int(view.ref_ticks)
        intents: List[Intent] = []

        if self.kind == "L":
            forecast = self.light_forecast(view)
            sell_lots = min(self.params.get("max_sell_lots", 4), forecast["surplus_ic"] // view.lot_ic)
            if sell_lots <= 0:
                return []

            early, late = self.params.get("discount_days", (3, 1))
            prices = self.params.get("price_percent", (90, 70, 40))
            pct = prices[0] if rem_ms > early * DAY_MS else prices[1] if rem_ms > late * DAY_MS else prices[2]
            ask_px = max(1, ceil_div(ref * pct, 100))
            tif = "BATCH" if view.phase == "FBA" else "GTC"
            if view.open_orders and event.get("phase_step") != "POST_CANCEL":
                for o in view.open_orders:
                    if o.get("side") == "SELL":
                        intents.append(Intent(action="CANCEL", reason_code="L_REFRESH_ASK", observed_seq=view.asof_seq, order_id=o["order_id"]))
                if intents:
                    return intents
            intents.append(Intent(
                action="PLACE",
                reason_code=f"L_SELL_SURPLUS_{pct}PCT",
                observed_seq=view.asof_seq,
                side="SELL",
                price_ticks=ask_px,
                qty_lots=sell_lots,
                tif=tif,
                features={**forecast, "pct_ref": pct},
            ))
            return intents

        if self.kind == "H":
            # Heavy developer: pre-buy ceil(predicted_deficit / 4), max 6 lots, limit 95% ref
            predicted_need = rem_days_ceil * self.forecast_daily_ic + self.unsecured_arrived_ic
            pending_buy_ic = sum(int(o.get("leaves_lots", 0)) for o in view.open_orders if o.get("side") == "BUY") * view.lot_ic
            deficit_ic = max(0, predicted_need - view.free_ic - pending_buy_ic)
            if deficit_ic <= 0:
                return []
            deficit_lots = ceil_div(deficit_ic, view.lot_ic)
            buy_lots = min(6, ceil_div(deficit_lots, 4))
            bid_px = max(1, (ref * 95) // 100)
            aff = view.cash_free_u // (bid_px * view.tick_size_u)
            buy_lots = min(buy_lots, aff)
            if buy_lots <= 0:
                return []
            tif = "BATCH" if view.phase == "FBA" else "GTC"
            intents.append(Intent(
                action="PLACE",
                reason_code="H_PREBUY_DEFICIT",
                observed_seq=view.asof_seq,
                side="BUY",
                price_ticks=bid_px,
                qty_lots=buy_lots,
                tif=tif,
                features={"deficit_ic": deficit_ic, "buy_lots": buy_lots},
            ))
            return intents

        if self.kind == "B":
            # Opportunistic batch buyer: buy in CLOB only when ask1 <= 75% ref (or in FBA at 75% ref)
            predicted_need = rem_days_ceil * self.forecast_daily_ic + self.unsecured_arrived_ic
            pending_buy_ic = sum(int(o.get("leaves_lots", 0)) for o in view.open_orders if o.get("side") == "BUY") * view.lot_ic
            deficit_ic = max(0, predicted_need - view.free_ic - pending_buy_ic)
            if deficit_ic <= 0:
                return []
            thresh_px = max(1, (ref * 75) // 100)
            if view.phase == "CLOB":
                ask1 = view.asks[0].price_ticks if view.asks else None
                if ask1 is not None and ask1 <= thresh_px:
                    qty = min(4, ceil_div(deficit_ic, view.lot_ic), view.cash_free_u // (ask1 * view.tick_size_u))
                    if qty > 0:
                        intents.append(Intent(
                            action="PLACE", reason_code="B_OPPORTUNISTIC_TAKE", observed_seq=view.asof_seq,
                            side="BUY", price_ticks=ask1, qty_lots=qty, tif="IOC",
                            features={"ask1": ask1, "thresh_px": thresh_px},
                        ))
            elif view.phase == "FBA":
                qty = min(4, ceil_div(deficit_ic, view.lot_ic), view.cash_free_u // (thresh_px * view.tick_size_u))
                if qty > 0:
                    intents.append(Intent(
                        action="PLACE", reason_code="B_FBA_DISCOUNT_BID", observed_seq=view.asof_seq,
                        side="BUY", price_ticks=thresh_px, qty_lots=qty, tif="BATCH",
                        features={"thresh_px": thresh_px},
                    ))
            return intents

        if self.kind == "S":
            # Substitutable consumer: pre-buy conservatively at 88% ref when deficit exists
            predicted_need = rem_days_ceil * self.forecast_daily_ic + self.unsecured_arrived_ic
            pending_buy_ic = sum(int(o.get("leaves_lots", 0)) for o in view.open_orders if o.get("side") == "BUY") * view.lot_ic
            deficit_ic = max(0, predicted_need - view.free_ic - pending_buy_ic)
            if deficit_ic <= 0:
                return []
            bid_px = max(1, (ref * 88) // 100)
            qty = min(3, ceil_div(deficit_ic, view.lot_ic), view.cash_free_u // (bid_px * view.tick_size_u))
            if qty > 0:
                tif = "BATCH" if view.phase == "FBA" else "GTC"
                intents.append(Intent(
                    action="PLACE", reason_code="S_PREBUY_PRIMARY", observed_seq=view.asof_seq,
                    side="BUY", price_ticks=bid_px, qty_lots=qty, tif=tif,
                    features={"deficit_ic": deficit_ic},
                ))
            return intents

        return []
