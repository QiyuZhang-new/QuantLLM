"""BUYER-only inventory quotes and one confirmed, journaled FOK resale."""
import json
import time
from uuid import uuid4

from tokenx.execution.inventory import inventory_plans
from tokenx.execution.meter import compute_worst_case_ic
from tokenx.schemas.models import ValidationError, validate_inventory
from tokenx.storage.journal import IdempotencyConflict


class InventorySales:
    def __init__(self, rt):
        self.rt = rt
        self.ttl_ms = rt.cfg.raw.get("competition", {}).get("quote_ttl_ms", 120_000)
        self.pending = {}
        self.completed = {}

    def _check(self, actor, role):
        if self.rt.mode != "PAPER" or not (role == "operator" or (role == "trader" and actor == "BUYER")):
            raise ValidationError("FORBIDDEN", "仅 BUYER 或操作员可管理该库存。", status_code=403)

    def _snapshot(self, req):
        rt, iid, tid = self.rt, req["instrument_id"], req["task_id"]
        p = rt.projection
        prior = p.reservations.get("res-" + tid)
        if (not prior or prior["account_id"] != "BUYER" or prior["instrument_id"] != iid
                or prior["source"] != "INTERNAL" or prior["state"] != "SETTLED"):
            raise ValidationError("BAD_TASK", "请使用本次运行、同一合约的已核销任务。")
        now = max(rt.queue.now_ms, time.time_ns() // 1_000_000)
        balances = json.loads(rt.engine.account_balances_json("BUYER"))
        flows = p.account_flows("BUYER", iid)
        book = p.get_book(iid)
        problem = None
        if now >= rt.cfg.expiry_ms or book["status"] == "EXPIRED":
            problem = "EXPIRED"
        elif rt.stopped or book["phase"] != "CLOB":
            problem = "MARKET_CLOSED"
        elif not balances["active"]:
            problem = "ACCOUNT_DISABLED"
        elif req["min_price_ticks"] > rt.cfg.risk["max_price_ticks"]:
            problem = "PRICE_OUT_OF_RANGE"
        elif tid in self.completed:
            problem = "ALREADY_SOLD"

        ep = rt.endpoints.get("internal:" + iid)
        future_error = None
        model = p.instruments[iid]["model"]
        if (not ep or ep.model != model or not ep.healthy or ep.source != "INTERNAL"
                or not rt.provider.enabled or rt.provider.mode != "PAPER" or model not in rt.provider.allowed_models):
            future_error = "ENDPOINT_UNAVAILABLE"
        need = prior["reserved_ic"]
        if "next_request" in req:
            if future_error:
                raise ValidationError("ENDPOINT_UNAVAILABLE", "当前模型不可估算其他请求。")
            estimate = rt.provider.estimate(req["next_request"], ep)
            need = compute_worst_case_ic(estimate.input_upper, estimate.output_cap)
            if (estimate.output_cap > ep.max_completion_tokens
                    or estimate.input_upper + estimate.output_cap > ep.context_length):
                future_error = "CONTEXT_OR_OUTPUT_CAP"

        orders = [o for o in p.orders.values() if o["instrument_id"] == iid
                  and o["status"] in ("OPEN", "PARTIALLY_FILLED") and o["leaves_lots"]]
        book["bids"], book["own_bid_ticks"] = rt.router.executable_bids(orders, iid, "BUYER")
        book["asks"], book["self_trade_ticks"] = rt.router.executable_asks(orders, iid, "BUYER")
        constraints = {k: req[k] for k in ("p_bps", "safety_ic", "min_price_ticks", "max_price_ticks", "budget_u")}
        plans = inventory_plans(
            book=book, free_ic=flows["free_ic"], cash_free_u=balances["cash_free_u"], paid_u=flows["net_u"],
            required_ic=need, **constraints, lot_ic=rt.cfg.lot_ic, tick_size_u=rt.cfg.tick_size_u,
            max_lots=rt.cfg.risk["max_qty_lots"], plan_purchase=rt.task_mgr.plan_purchase,
            market_error=problem, future_error=future_error)
        snapshot = {"run_id": rt.run_id, "account_id": "BUYER", "instrument_id": iid, "task_id": tid,
                    "model": model, "required_ic": need, "flows": flows, "cash_free_u": balances["cash_free_u"],
                    "constraints": constraints, "lot_ic": rt.cfg.lot_ic, "tick_size_u": rt.cfg.tick_size_u,
                    "asof_seq": rt.engine.last_seq(), "quoted_ms": now,
                    "expires_ms": min(now + self.ttl_ms, rt.cfg.expiry_ms), **plans}
        # Same-price replacements change queue priority. Do not invalidate on an unrelated event.
        queue = [(o["accepted_seq"], o["leaves_lots"]) for o in orders
                 if (o["side"] == "BUY" and o["price_ticks"] >= req["min_price_ticks"])
                 or (o["side"] == "SELL" and req["p_bps"] and o["price_ticks"] <= req["max_price_ticks"])]
        protected = {"run": rt.run_id, "account": "BUYER", "req": req, "flows": flows,
                     "cash": [balances[k] for k in ("cash_free_u", "cash_order_u", "cash_call_u")],
                     "queue": queue, "plans": plans, "need": need}
        return snapshot, rt._compute_fingerprint("InventorySnapshot", "BUYER", protected)

    def _save(self, snapshot, digest, actor):
        qid = "inv-" + uuid4().hex
        if any(row["sell_lots"] and not row["reason"] for row in snapshot["plans"]):
            if len(self.pending) >= 256:
                self.pending.pop(next(iter(self.pending)))
            self.pending[qid] = (actor, digest, snapshot["expires_ms"], snapshot["asof_seq"])
        return {**snapshot, "quote_id": qid}

    def quote(self, body, actor, role="trader"):
        self._check(actor, role)
        req = validate_inventory(body)
        with self.rt._lock:
            return self._save(*self._snapshot(req), actor)

    def confirm(self, body, actor, key, role="trader"):
        self._check(actor, role)
        req = validate_inventory(body, confirm=True)
        if not key:
            raise ValidationError("MISSING_IDEMPOTENCY_KEY", "卖出需要幂等键。")
        rt = self.rt
        with rt._lock:
            fp = rt._compute_fingerprint("InventorySale", actor, req)
            prev = rt.journal.lookup_idempotency(rt.run_id, actor, key)
            if prev:
                if prev["fingerprint"] != fp:
                    raise IdempotencyConflict("Different request for the same key")
                if not prev["reply"]["accepted"]:
                    raise ValidationError(prev["reply"]["code"], "订单未成交。")
                return self.completed[req["task_id"]]

            qid, lots, floor = req.pop("quote_id"), req.pop("sell_lots"), req.pop("min_proceeds_u")
            saved = self.pending.get(qid)
            if saved and saved[0] != actor:
                raise ValidationError("FORBIDDEN", "报价属于其他操作人。", status_code=403)
            rt.sync_paper_clock()
            fresh, digest = self._snapshot(req)
            row = next((r for r in fresh["plans"] if r["sell_lots"] == lots and not r["reason"]), None)
            reason = None
            if not saved:
                reason = "UNKNOWN_QUOTE"
            elif fresh["quoted_ms"] >= saved[2]:
                reason = "QUOTE_EXPIRED"
            elif saved[1] != digest:
                reason = "SNAPSHOT_CHANGED"
            elif not row or floor != row["proceeds_u"]:
                reason = "PLAN_CHANGED"
            elif time.time_ns() // 1_000_000 >= saved[2]:
                # A very deep book can take us across the deadline during the sweep.
                rt.sync_paper_clock()
                fresh, digest = self._snapshot(req)
                reason = "QUOTE_EXPIRED"
            self.pending.pop(qid, None)
            if reason:
                raise ValidationError("REQUOTE_REQUIRED", "原库存报价已失效，未发委托，请重新核对。",
                                      {"reason": reason, "quote": self._save(fresh, digest, actor)}, status_code=409)

            # Attach only numeric assumptions and identifiers to the PlaceOrder command.
            # Its events and idempotency record are committed in the very same WAL transaction.
            decision = {"quote_id": qid, "task_id": req["task_id"], "asof_seq": saved[3],
                        "instrument_id": req["instrument_id"], "constraints": fresh["constraints"],
                        "required_ic": fresh["required_ic"], "recommended_lots": fresh["recommended_lots"],
                        "expected_net_x10000": row["expected_net_x10000"], "min_proceeds_u": floor,
                        "prior_net_u": fresh["flows"]["net_u"]}
            reply = rt.apply_command("PlaceOrder", {
                "account_id": "BUYER", "instrument_id": req["instrument_id"], "client_order_id": qid,
                "side": "SELL", "type": "LIMIT", "tif": "FOK", "qty_lots": lots,
                "price_ticks": req["min_price_ticks"], "inventory_decision": decision,
            }, actor, role, idem_key=key, fingerprint=fp)
            if not reply["accepted"]:
                raise ValidationError(reply["code"], "整单未成交，请重新试算。")
            return self.restore(reply, decision)

    def restore(self, reply, decision):
        """Return original settled values even if the account has since traded or expired."""
        rt = self.rt
        order_id = reply["result"]["order_id"]
        detail = rt.projection.get_order_detail(order_id)
        events = rt.journal.load_events_for_command(rt.run_id, reply["cmd_seq"])
        balances = [json.loads(e["payload_json"]) for e in events if e["kind"] == "BalanceChanged"]
        balance = next(b for b in balances if b["account_id"] == "BUYER")
        pos = next(p for p in balance["positions"] if p["instrument_id"] == decision["instrument_id"])
        proceeds = sum(t["turnover_u"] for t in detail["trades"])
        receipt = {"decision": decision, "order_id": order_id, "order": detail["order"],
                   "trades": detail["trades"], "proceeds_u": proceeds, "remaining_ic": pos["free_ic"],
                   "cash_free_u": balance["cash_free_u"], "net_u": decision["prior_net_u"] - proceeds}
        self.completed[decision["task_id"]] = receipt
        return receipt
