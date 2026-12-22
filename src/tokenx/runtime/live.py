"""PAPER-only delivery. All ledger transitions go through the RunRuntime writer."""
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

from tokenx.config import canonical_json
from tokenx.execution.comparison import ModelQuotes
from tokenx.execution.meter import metered_ic
from tokenx.runtime.competition import Competition
from tokenx.runtime.inventory import InventorySales
from tokenx.schemas.models import ValidationError, validate_comparison, validate_live_request, validate_reconciliation
from tokenx.storage.journal import IdempotencyConflict, JournalWriteError


class LiveExecution:
    def __init__(self, runtime, provider, autonomous=False):
        self.rt = runtime
        self.provider = provider
        self.quotes = ModelQuotes(runtime)
        self.inventory = InventorySales(runtime)
        self.competition = Competition(runtime, autonomous) if "competition" in runtime.cfg.raw else None
        self.pool = ThreadPoolExecutor(max_workers=runtime.cfg.rate["max_inflight"], thread_name_prefix="paper")
        self.answers = {}  # bounded, actor-private and memory-only
        self.receipts = {}
        self.errors = set()

    def shutdown(self):
        self.pool.shutdown(wait=True)

    def _apply(self, kind, **fields):
        return self.rt.apply_command(kind, fields, "delivery", "internal")

    def list_offers(self):
        if self.competition:
            return self.competition.bootstrap()
        for inst in self.rt.cfg.instruments:
            result = self._apply("PlaceOrder", account_id="SELLER", instrument_id=inst.id,
                                 client_order_id="offer-" + inst.id, side="SELL", type="LIMIT",
                                 tif="GTC", price_ticks=inst.ref_ticks, qty_lots=100)
            if not result["accepted"]:
                raise RuntimeError("Offer rejected: " + result["code"])

    def market(self, *, operator=False):
        rt = self.rt
        with rt._lock:
            balances = rt.projection.get_account_balances("BUYER")
            bid = None
            if operator and self.provider.simulated and self.competition:
                spec = self.competition.spec["classroom"].get("inventory_bid")
                if spec and not any(d["reason_code"] == "INVENTORY_BID" for d in rt.projection.decisions):
                    bid = spec
            verified = {r["instrument_id"] for r in rt.projection.reservations.values()
                        if r["state"] == "SETTLED" and self.receipts.get(r["task_id"], {}).get("reported")}
            models = []
            for inst in rt.cfg.instruments:
                if inst.model not in self.provider.allowed_models:
                    continue
                book = rt.projection.get_book(inst.id)
                models.append({"instrument_id": inst.id, "model": inst.model, "asks": book["asks"],
                               "bids": book["bids"], "verified": inst.id in verified,
                               "light": self.competition.supply(inst.id) if operator and self.competition else None,
                               "position": balances["positions"][inst.id]})
            return {"models": models, "cash_free_u": balances["cash_free_u"], "expiry_ms": rt.cfg.expiry_ms,
                    "profile": rt.cfg.raw.get("competition", {}).get("profile", "paper"), "classroom_bid": bid,
                    "autonomous": bool(self.competition and self.competition.autonomous),
                    "asof_seq": rt.engine.last_seq(), "simulated_gateway": self.provider.simulated,
                    "meter": "meter-v1", "lot_ic": rt.cfg.lot_ic, "tick_size_u": rt.cfg.tick_size_u,
                    "recent": list(rt.projection.tasks)[-32:][::-1],
                    "pending": [r["task_id"] for r in rt.projection.reservations.values()
                                if r["state"] == "PENDING_RECONCILIATION"]}

    def _plan(self, req):
        rt = self.rt
        iid = req["instrument_id"]
        ep = rt.endpoints.get("internal:" + iid)
        if not ep or ep.model not in self.provider.allowed_models:
            raise ValidationError("UNKNOWN_MODEL", "模型未在当前网关目录中。")
        est = self.provider.estimate(req, ep)
        plan = rt.task_mgr.plan_live_call(est, rt.projection.get_account_balances("BUYER"),
                                         rt.projection.get_book(iid, depth=1000), req["budget_u"],
                                         req["max_price_ticks"], req["auto_buy"])
        now = max(rt.queue.now_ms, time.time_ns() // 1_000_000)
        ok, reason = rt.rate_tracker.can_dispatch("BUYER", ep, now, est.input_upper + est.output_cap)
        if now >= rt.cfg.expiry_ms:
            plan["reason"] = "EXPIRED"
        elif not ok:
            plan["reason"] = reason
        return ep, plan

    def estimate(self, body):
        req = validate_live_request(body)
        with self.rt._lock:
            return self._plan(req)[1]

    def submit(self, body, actor, key, *, comparison=False):
        if self.competition and actor in self.competition.spec["accounts"] and actor != "BUYER":
            raise ValidationError("FORBIDDEN", "策略账户仅可交易。", status_code=403)
        req = (validate_comparison if comparison else validate_live_request)(body, confirm=True)
        rt = self.rt
        with rt._lock:
            if rt.stopped or rt.mode != "PAPER" or not key:
                raise ValidationError("LIVE_DISABLED", "Live dispatch disabled", status_code=403)
            fp = rt._compute_fingerprint("ConfirmQuote" if comparison else "LiveCall", actor, req)
            prev = rt.journal.lookup_idempotency(rt.run_id, actor, key)
            if prev:
                if prev["fingerprint"] != fp:
                    raise IdempotencyConflict("Different request for the same key")
                return self.status(prev["reply"]["result"]["task_id"], actor)
            rt.sync_paper_clock()
            ep, plan = self.quotes.confirm(req, actor) if comparison else self._plan(req)
            if rt.queue.now_ms >= rt.cfg.expiry_ms:
                raise ValidationError("EXPIRED", "合约已到期。")
            tid = "live-" + uuid4().hex
            # The first durable command claims this key before any purchase. Only
            # the creator continues. Repeats always read the existing task.
            created = rt.apply_command("CreateTask", {
                "account_id": "BUYER", "task_id": tid, "kind": req.get("task_kind", "CHAT"), "workload_id": "paper_live",
                "budget_u": req["budget_u"], "deadline_ms": rt.cfg.expiry_ms, "max_parallel": 1,
                "max_price_ticks": req["max_price_ticks"], "allowed_instruments": [ep.instrument_id],
                "max_child_lots": rt.cfg.risk["max_qty_lots"], "allow_external": False,
            }, actor, "internal", idem_key=key, fingerprint=fp)
            if not created["accepted"]:
                raise ValidationError(created["code"], "Task rejected")
            self._apply("RecordDecision", decision_id=tid, strategy_id="paper-compare" if comparison else "paper-deadline", account_id="BUYER",
                        observed_seq=rt.engine.last_seq(), reason_code=plan["reason"] or "BUY_OR_USE_POSITION",
                        features_json=canonical_json({"task_id": tid, **plan}), intent_ids_json="[]")
            reason = plan["reason"] or self._procure(tid, plan)
            if not reason:
                reason = self._dispatch(tid, ep, plan, req, actor)
            if reason:
                self._finish(tid, "FAILED", reason)
            return self.status(tid, actor)

    def _procure(self, tid, plan):
        for idx, order in enumerate(plan["orders"]):
            self.rt.sync_paper_clock()
            result = self._apply("PlaceOrder", **order, account_id="BUYER", task_id=tid, plan_version=1,
                                 decision_id=tid, client_order_id=f"{tid}-{idx}")
            if not result["accepted"]:
                return result["code"]
            if result["result"]["filled_lots"] != order["qty_lots"]:
                return "PARTIAL_FILL"
        # The definitive check is ReserveCall against the actual free ledger balance.

    def _dispatch(self, tid, ep, plan, req, actor):
        rt = self.rt
        rt.sync_paper_clock()
        rid = "res-" + tid
        reserve = self._apply("ReserveCall", account_id="BUYER", task_id=tid, item_id="chat",
                              reservation_id=rid, source="INTERNAL", instrument_id=ep.instrument_id,
                              endpoint_id=ep.endpoint_id, quote_id=plan.get("comparison", {}).get("quote_id", ep.quote_id),
                              reserved_ic=plan["required_ic"],
                              reserved_u=0, input_upper=plan["input_upper"], output_cap=req["output_cap"],
                              expires_at_ms=rt.cfg.expiry_ms)
        if not reserve["accepted"]:
            return reserve["code"]
        if not rt.rate_tracker.acquire(rid, "BUYER", ep, rt.queue.now_ms, plan["input_upper"] + req["output_cap"]):
            self._fail(rid, "RATE_LIMIT", True)
            return "RATE_LIMIT"
        rt.sync_paper_clock()
        try:
            dispatched = self._apply("MarkDispatched", reservation_id=rid, endpoint_id=ep.endpoint_id)
        except JournalWriteError:
            # No worker was scheduled. A durable PENDING row is safe to release at restart.
            rt.rate_tracker.account_bucket("BUYER").release_undispatched(rid)
            rt.rate_tracker.endpoint_bucket(ep).release_undispatched(rid)
            raise
        if not dispatched["accepted"]:
            rt.rate_tracker.account_bucket("BUYER").release_undispatched(rid)
            rt.rate_tracker.endpoint_bucket(ep).release_undispatched(rid)
            self._fail(rid, dispatched["code"], True)
            return dispatched["code"]
        # MarkDispatched and SENDING have committed in the same FULL WAL transaction.
        try:
            self.pool.submit(self._worker, tid, rid, actor, ep, req)
        except RuntimeError:
            rt.rate_tracker.on_receipt(rid, "BUYER", ep.endpoint_id)
            self._fail(rid, "WORKER_UNAVAILABLE", False)
            self._finish(tid, "DRAINING", "WORKER_UNAVAILABLE")

    def _worker(self, tid, rid, actor, ep, req):
        try:
            receipt = self.provider.build_receipt(req, rid, ep)
        except Exception:
            receipt = {"ok": False, "reason": "PROVIDER_ERROR"}
        rt = self.rt
        with rt._lock:
            rt.rate_tracker.on_receipt(rid, "BUYER", ep.endpoint_id)
            try:
                rt.sync_paper_clock()
                if receipt.get("answer"):
                    self.answers[tid] = (actor, receipt.pop("answer"))
                    if len(self.answers) > 32:
                        self.answers.pop(next(iter(self.answers)))
                self._receive(tid, rid, ep, receipt)
            except Exception:
                # Never re-send a POST when persistence or receipt processing fails.
                self.errors.add(tid)
                if rt.projection.reservations[rid]["state"] == "DISPATCHED":
                    try:
                        self._fail(rid, "RECEIPT_ERROR", False)
                        self._finish(tid, "DRAINING", "RECEIPT_ERROR")
                    except JournalWriteError:
                        pass  # the durable SENDING row will be isolated on recovery

    def _fail(self, rid, reason, known, **metadata):
        self._apply("FailCall", reservation_id=rid, reason=reason, not_executed=known,
                    unknown_outcome=not known, **metadata)

    def _receive(self, tid, rid, ep, receipt):
        r = self.rt.projection.reservations[rid]
        if r["state"] != "DISPATCHED":
            return
        usage = receipt.get("usage")
        meta = {"reported": usage, "upstream_credit": receipt.get("upstream_credit"),
                "gateway_request_id": receipt.get("gateway_request_id")}
        self.receipts[tid] = meta
        reason = receipt.get("reason")
        if receipt["ok"]:
            inp, cached, out = usage["total_input"], usage["cached_input"], usage["output_tokens"]
            over_ic = metered_ic(inp - cached, cached, out) > r["reserved_ic"]
            if not over_ic and (out > r["output_cap"] or inp > r["input_upper"]):
                reason = "TOKEN_BOUND_EXCEEDED"
            else:
                result = self._apply("SettleCall", reservation_id=rid, endpoint_id=ep.endpoint_id,
                                     receipt_id=receipt["receipt_id"], attempt=1, total_input=inp,
                                     cached_input=cached, output_tokens=out, actual_u=0, **meta)
                if result["accepted"]:
                    return self._finish(tid, "COMPLETED", "SETTLED")
                if result["code"] == "OVER_USAGE_RECONCILE":
                    return self._finish(tid, "DRAINING", result["code"])
                reason = result["code"]
        known = receipt.get("not_executed", False)
        self._fail(rid, reason, known, **meta)
        self._finish(tid, "FAILED" if known else "DRAINING", reason)

    def _finish(self, tid, state, reason):
        self._apply("StopTask", task_id=tid, account_id="BUYER", reason=reason, target_state=state,
                    completed_count=1 if state == "COMPLETED" else 0)

    def reconcile(self, tid, body, actor, key):
        used = validate_reconciliation(body)
        with self.rt._lock:
            self.rt.sync_paper_clock()
            result = self.rt.apply_command("ReconcileCall", {
                "reservation_id": "res-" + tid, "operator_id": actor, "used_ic": used,
                "reason": "OPERATOR_VERIFIED",
            }, actor, "operator", idem_key=key)
            if not result["accepted"]:
                raise ValidationError(result["code"], result["message"])
            self.errors.discard(tid)
            if self.rt.projection.tasks[tid]["state"] not in ("COMPLETED", "FAILED"):
                self._finish(tid, "COMPLETED" if used else "FAILED", "OPERATOR_VERIFIED")
            return self.status(tid, actor)

    def status(self, tid, actor):
        with self.rt._lock:
            trace = self.rt.projection.get_task_timeline(tid)
            if not trace:
                raise ValidationError("NOT_FOUND", "Task not found", status_code=404)
            task = trace["task"]
            iid = task["allowed_instruments"][0]
            call = trace["reservations"][0] if trace["reservations"] else {}
            owner, answer = self.answers.get(tid, (None, None))
            bal = self.rt.projection.get_account_balances("BUYER")
            return {"task_id": tid, "model": self.rt.projection.instruments[iid]["model"],
                    "simulated_gateway": self.provider.simulated,
                    "instrument_id": iid, "state": call.get("state", task["state"]),
                    "budget_u": task["budget_u"], "max_price_ticks": task["max_price_ticks"],
                    "reason": "RECEIPT_ERROR" if tid in self.errors else task.get("reason_code"),
                    "estimate": trace["decisions"][0]["features"] if trace["decisions"] else {},
                    "trades": trace["trades"], "orders": trace["child_orders"], "reservation": call,
                    "cost_u": sum(tr["turnover_u"] for tr in trace["trades"]),
                    "position": bal["positions"][iid], "cash_free_u": bal["cash_free_u"],
                    "flows": self.rt.projection.account_flows("BUYER", iid),
                    "inventory_sale": self.inventory.completed.get(tid),
                    "answer": answer if actor == owner else None, **self.receipts.get(tid, {})}

    def recover(self):
        """Never enqueue work from disk, even for a crash just before network I/O."""
        rt = self.rt
        for cmd in rt.journal.load_commands(rt.run_id):
            p = cmd["envelope"]["payload"]
            if cmd["envelope"]["kind"] == "PlaceOrder" and "inventory_decision" in p and cmd["reply"]["accepted"]:
                self.inventory.restore(cmd["reply"], p["inventory_decision"])
            if "reported" in p:
                tid = rt.projection.reservations[p["reservation_id"]]["task_id"]
                self.receipts[tid] = {k: p.get(k) for k in ("reported", "upstream_credit", "gateway_request_id")}
        for row in rt.journal.load_outbox(rt.run_id, ("SENDING", "PENDING")):
            known = row["state"] == "PENDING"
            self._fail(row["reservation_id"], "RECOVERED_UNSENT" if known else "RECOVERED_UNKNOWN", known)
        for tid, task in rt.projection.tasks.items():
            rid = "res-" + tid
            call = rt.projection.reservations.get(rid, {})
            ts = call.get("dispatched_ts_ms", 0)
            if ts // 60000 == rt.queue.now_ms // 60000:
                ep = rt.endpoints[call["endpoint_id"]]
                rt.rate_tracker.acquire(rid, "BUYER", ep, ts, call["input_upper"] + call["output_cap"])
                rt.rate_tracker.on_receipt(rid, "BUYER", ep.endpoint_id)
            if task["state"] in ("FAILED", "COMPLETED"):
                continue
            if call.get("state") == "PENDING_RECONCILIATION":
                if task["state"] != "DRAINING":
                    self._finish(tid, "DRAINING", "RECOVERED_UNKNOWN")
            else:
                self._finish(tid, "COMPLETED" if call.get("state") == "SETTLED" else "FAILED", "RECOVERED")
