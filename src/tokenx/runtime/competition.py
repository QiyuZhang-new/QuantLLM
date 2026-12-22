"""Bounded, trade-only participant actions on the PAPER writer."""
import time
from dataclasses import replace
from uuid import uuid4

from tokenx.config import canonical_json
from tokenx.schemas.models import ValidationError
from tokenx.storage.journal import IdempotencyConflict
from tokenx.strategies.agents import ConsumerStrategy, MarketMakerStrategy, DAY_MS
from tokenx.strategies.base import Intent


class Competition:
    def __init__(self, rt, autonomous):
        self.rt = rt
        self.spec = rt.cfg.raw["competition"]
        self.autonomous = bool(autonomous and rt.provider.simulated and self.spec["profile"] == "market-demo")
        self.next_tick = time.monotonic() + self.spec["refresh_ms"] / 1000

    def bootstrap(self):
        if "classroom" in self.spec:
            by_model = {inst.model: inst.id for inst in self.rt.cfg.instruments}
            for offer in self.spec["classroom"]["offers"]:
                if offer["model"] in by_model:
                    iid = by_model[offer["model"]]
                    intent = Intent("PLACE", "CLASSROOM_OPEN", self.rt.engine.last_seq(),
                                    side="SELL", price_ticks=offer["price_ticks"], qty_lots=offer["qty_lots"],
                                    tif="GTC", post_only=True)
                    self._trade(offer["seller"], iid, "OPEN", [intent])
        else:
            for inst in self.rt.cfg.instruments:
                self._refresh(inst.id, "OPEN")

    def _refresh(self, iid, trigger):
        for aid in self.spec["sellers"]:
            self._strategy(aid, iid, trigger)
        if trigger == "AUTO":
            self._strategy("LIGHT", iid, trigger)
        self._strategy("MAKER", iid, trigger)

    def tick(self):
        if not self.autonomous or time.monotonic() < self.next_tick:
            return
        self.next_tick = time.monotonic() + self.spec["refresh_ms"] / 1000
        if self.rt.queue.now_ms < self.rt.cfg.expiry_ms:
            for inst in self.rt.cfg.instruments:
                self._refresh(inst.id, "AUTO")

    def step(self, body, actor, key):
        rt = self.rt
        if not isinstance(body, dict) or set(body) != {"action", "instrument_id"}:
            raise ValidationError("BAD_ACTION", "请选择策略和合约。")
        action, iid = body["action"], body["instrument_id"]
        if not rt.provider.simulated or self.spec["profile"] != "market-demo":
            raise ValidationError("FORBIDDEN", "课堂分步操作仅在本机模拟市场开放。", status_code=403)
        if action not in ("RELEASE", "SWEEP", "REQUOTE", "INVENTORY_BID") or not isinstance(iid, str) or iid not in rt.projection.instruments:
            raise ValidationError("BAD_ACTION", "未知策略或合约。")
        with rt._lock:
            fp = rt._compute_fingerprint("MarketAction", actor, body)
            prev = rt.journal.lookup_idempotency(rt.run_id, actor, key)
            if prev and fp != prev["fingerprint"]:
                raise IdempotencyConflict("Market action key reused with different parameters")
            if not prev:
                rt.sync_paper_clock()
                if rt.stopped or rt.queue.now_ms >= rt.cfg.expiry_ms:
                    raise ValidationError("EXPIRED", "市场已关闭。")
                if action == "INVENTORY_BID":
                    bid = self.spec["classroom"].get("inventory_bid")
                    if (not bid or rt.projection.instruments[iid]["model"] != bid["model"] or
                            not any(r["state"] == "SETTLED" and r["instrument_id"] == iid
                                    and r["account_id"] == "BUYER" for r in rt.projection.reservations.values())):
                        raise ValidationError("NOT_READY", "请先在新课堂账本完成指定模型的交割。")
                    if any(d["reason_code"] == action for d in rt.projection.decisions):
                        raise ValidationError("ALREADY_PLACED", "课堂买单已触发。")
                    asks = rt.projection.get_book(iid)["asks"]
                    if asks and asks[0]["price_ticks"] <= bid["price_ticks"]:
                        raise ValidationError("WOULD_CROSS", "买价会立即成交，无法作为课堂挂单。")
                # Claim the operation before any order. Never resume a half-finished
                # set of participant decisions after a process crash.
                marker = self._record(actor, "MARKET_STEP", action, body, key=key, fingerprint=fp)
                trigger = marker["decision_id"]
                if action == "INVENTORY_BID":
                    self._trade("WHALE", iid, trigger, [Intent(
                        "PLACE", "WHALE_INVENTORY_BID", rt.engine.last_seq(), side="BUY", tif="GTC",
                        post_only=True, price_ticks=bid["price_ticks"], qty_lots=bid["qty_lots"])])
                elif action == "SWEEP":
                    params = self.spec["sweep"]
                    self._trade("WHALE", iid, trigger, [Intent(
                        "PLACE", "WHALE_SWEEP", rt.engine.last_seq(), side="BUY", tif="IOC",
                        price_ticks=params["limit_ticks"], qty_lots=params["qty_lots"])])
                else:
                    self._strategy("LIGHT" if action == "RELEASE" else "MAKER", iid, trigger)
            else:
                trigger = prev["reply"]["result"]["decision_id"]
            return {"action": action, "trigger": trigger, "decisions": [
                d for d in rt.projection.decisions if d["features"].get("trigger") == trigger]}

    def _record(self, actor, strategy, reason, features, key=None, fingerprint=None):
        rt = self.rt
        result = rt.apply_command("RecordDecision", {
            "account_id": actor, "strategy_id": strategy, "decision_id": "md-" + uuid4().hex,
            "observed_seq": features.get("observed_seq", rt.engine.last_seq()), "reason_code": reason,
            "features_json": canonical_json(features), "intent_ids_json": canonical_json(features.get("order_ids", [])),
        }, actor, "internal", idem_key=key, fingerprint=fingerprint)
        if not result["accepted"]:
            raise RuntimeError(result["code"])
        return result["result"]

    def _consumer(self, aid, view):
        params = {**self.spec["light"], **self.spec["sellers"].get(aid, {})}
        if "classroom" in self.spec and aid == "LIGHT" and not self.autonomous:
            # Freeze only the classroom forecast. Contract expiry stays on wall time.
            view = replace(view, expiry_ms=view.ts_ms + self.spec["classroom"]["forecast_days"] * DAY_MS)
        return ConsumerStrategy(aid, "L", view.instrument_id, params["daily_lots"], params), view

    def supply(self, iid):
        agent, view = self._consumer("LIGHT", self.rt._build_view("LIGHT", iid))
        return {**agent.light_forecast(view), "free_ic": view.free_ic, "order_ic": view.order_ic}

    def _strategy(self, aid, iid, trigger):
        view = self.rt._build_view(aid, iid, exclude_own_from_book=True)
        if view.open_orders:
            self._trade(aid, iid, trigger, [Intent("CANCEL", "REFRESH_QUOTES", view.asof_seq,
                                                  order_id=o["order_id"]) for o in view.open_orders])
            view = self.rt._build_view(aid, iid, exclude_own_from_book=True)
        if aid == "MAKER":
            agent = MarketMakerStrategy(aid, iid)
            agent.params.update(self.spec["maker"])
        else:
            agent, view = self._consumer(aid, view)
        intents = agent.on_event(view, {}) or [Intent("WAIT", "NO_SURPLUS", view.asof_seq)]
        self._trade(aid, iid, trigger, intents)

    def _balance(self, aid, iid):
        b = self.rt.projection.get_account_balances(aid)
        return {"cash_free_u": b["cash_free_u"], "cash_order_u": b["cash_order_u"], **b["positions"][iid]}

    def _trade(self, aid, iid, trigger, intents):
        before = self._balance(aid, iid)
        ids, actions = [], []
        for it in intents:
            if it.action == "WAIT":
                continue
            if it.action == "CANCEL":
                kind = "CancelOrder"
                fields = {"account_id": aid, "order_id": it.order_id, "reason": it.reason_code}
            elif it.action == "PLACE":
                kind = "PlaceOrder"
                fields = {"account_id": aid, "instrument_id": iid, "client_order_id": "market-" + uuid4().hex,
                          "side": it.side, "type": "LIMIT", "tif": it.tif, "post_only": it.post_only,
                          "price_ticks": it.price_ticks, "qty_lots": it.qty_lots}
            else:
                raise ValueError("Unsupported trading intent")
            result = self.rt.apply_command(kind, fields, aid, "trader")
            oid = result["result"].get("order_id")
            if oid:
                ids.append(oid)
            actions.append({"kind": kind, "code": result["code"], "order_id": oid, "reason": it.reason_code,
                            "side": it.side, "price_ticks": it.price_ticks, "qty_lots": it.qty_lots})
            if not result["accepted"] and trigger == "OPEN":
                raise RuntimeError("Opening order rejected: " + result["code"])
        self._record(aid, "market-" + aid, intents[0].reason_code, {
            "trigger": trigger, "instrument_id": iid, "observed_seq": intents[0].observed_seq,
            "before": before, "after": self._balance(aid, iid), "order_ids": ids,
            "actions": actions, **intents[0].features})
