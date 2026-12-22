"""Read-only model comparison and one-use confirmations under the run's writer lock."""
import copy
import json
import time
from uuid import uuid4

from tokenx.schemas.models import ValidationError, validate_comparison


class ModelQuotes:
    def __init__(self, rt):
        self.rt = rt
        self.ttl_ms = rt.cfg.raw.get("competition", {}).get("quote_ttl_ms", 120_000)
        self.pending = {}  # only request digests and sanitized snapshots, never messages

    def _candidate(self, iid, req, balances, now, capacity):
        rt = self.rt
        ep = rt.endpoints.get("internal:" + iid)
        if ep is None:
            raise ValidationError("UNKNOWN_MODEL", "候选合约不属于本次运行。")
        book = rt.projection.get_book(iid)
        row = {"model": ep.model, "instrument_id": iid, "best_ask": next(iter(book["asks"]), None),
               "free_ic": balances["positions"][iid]["free_ic"], "reason": None,
               "premium_u": req["premiums_u"][iid] if req["ranking"] == "PREFERENCE" else 0,
               "estimated_cost_u": None, "score_u": None, "orders": []}
        if rt.stopped or rt.mode != "PAPER" or not rt.provider.enabled or rt.provider.mode != "PAPER":
            row["reason"] = "LIVE_DISABLED"
        elif not balances["active"]:
            row["reason"] = "ACCOUNT_DISABLED"
        elif now >= rt.cfg.expiry_ms or book["status"] == "EXPIRED":
            row["reason"] = "EXPIRED"
        elif ep.model not in rt.provider.allowed_models:
            row["reason"] = "NOT_IN_WHITELIST"
        elif (not ep.healthy or ep.instrument_id != iid or ep.source != "INTERNAL"
              or ep.model != rt.projection.instruments[iid]["model"]):
            row["reason"] = "ENDPOINT_UNHEALTHY"
        elif not capacity:
            row["reason"] = "RESERVATION_LIMIT"
        if row["reason"]:
            return row

        est = rt.provider.estimate(req, ep)
        book["asks"], book["self_trade_ticks"] = rt.router.executable_asks(
            rt.projection.orders.values(), iid, "BUYER")
        plan = rt.task_mgr.plan_live_call(est, balances, book, req["budget_u"],
                                         req["max_price_ticks"], req["auto_buy"])
        row.update(plan)
        tokens = est.input_upper + est.output_cap
        ok, reason = rt.rate_tracker.can_dispatch("BUYER", ep, now, tokens)
        if not est.healthy or est.endpoint_id != ep.endpoint_id:
            row["reason"] = "ENDPOINT_UNHEALTHY"
        elif tokens > ep.context_length or est.output_cap > ep.max_completion_tokens:
            row["reason"] = "CONTEXT_OR_OUTPUT_CAP"
        elif not ok:
            row["reason"] = reason
        elif row["reason"] == "BUDGET_OR_CASH_EXCEEDED":
            row["reason"] = "BUDGET_EXCEEDED" if row["estimated_cost_u"] > req["budget_u"] else "NO_CASH"
        if row["reason"]:
            row["orders"] = []
        else:
            row["score_u"] = row["estimated_cost_u"] - row["premium_u"]
        return row

    def _compare(self, req):
        rt = self.rt
        now = max(rt.queue.now_ms, time.time_ns() // 1_000_000)
        balances = json.loads(rt.engine.account_balances_json("BUYER"))
        count = sum(r["state"] in ("RESERVED", "DISPATCHED", "PENDING_RECONCILIATION")
                    for r in rt.projection.reservations.values() if r["account_id"] == "BUYER")
        rows = [self._candidate(i, req, balances, now, count < rt.cfg.risk["max_reservations_per_account"])
                for i in req["instrument_ids"]]
        rows.sort(key=lambda r: (bool(r["reason"]), r["score_u"] or 0, r.get("worst_ticks") or 0, r["model"]))
        viable = [r for r in rows if not r["reason"]]
        best = viable[0] if viable else None
        diff = None
        if best:
            why = f'{best["model"]} 需新增 {best["estimated_cost_u"]:,} u。'
            for row in viable:
                row["difference_u"] = row["estimated_cost_u"] - best["estimated_cost_u"]
            if len(viable) == 1:
                why += "只有这一项满足约束。"
            else:
                other = viable[1]
                diff = other["difference_u"]
                if diff > 0:
                    why += f'比 {other["model"]} 少花 {diff:,} u。'
                elif diff < 0:
                    why += f'比 {other["model"]} 多花 {-diff:,} u。'
                else:
                    why += "采购支出相同。"
                if best["score_u"] == other["score_u"]:
                    why += "同分时先比最差成交价，再按完整模型 ID 排序。"
            if req["ranking"] == "PREFERENCE":
                why += f'扣除主观溢价 {best["premium_u"]:,} u 后评分 {best["score_u"]:,}，溢价不抵扣预算。'
            if best["buy_lots"] == 0:
                why += "持仓足够，推理仍需核销 IC。"
        else:
            why = "当前没有可完整交割的候选模型。"
        return {"asof_seq": rt.engine.last_seq(), "quoted_ms": now, "expires_ms": min(now + self.ttl_ms, rt.cfg.expiry_ms),
                "run_id": rt.run_id, "account_id": "BUYER", "meter": "meter-v1",
                "task_kind": req["task_kind"], "ranking": req["ranking"], "budget_u": req["budget_u"],
                "max_price_ticks": req["max_price_ticks"], "auto_buy": req["auto_buy"],
                "output_cap": req["output_cap"], "candidates": rows, "explanation": why,
                "recommended_id": best["instrument_id"] if best else None,
                "max_cost_u": best["estimated_cost_u"] if best else None, "difference_u": diff}

    def _digest(self, req, actor):
        return self.rt._compute_fingerprint("Compare", actor,
                                            {"run": self.rt.run_id, "buyer": "BUYER", "params": req})

    def _save(self, snapshot, req, actor):
        qid = "quote-" + uuid4().hex
        snapshot["quote_id"] = qid
        if snapshot["recommended_id"]:
            if len(self.pending) >= 256:
                self.pending.pop(next(iter(self.pending)))
            self.pending[qid] = (actor, self._digest(req, actor), copy.deepcopy(snapshot))
        return snapshot

    def quote(self, body, actor):
        req = validate_comparison(body)
        with self.rt._lock:
            return self._save(self._compare(req), req, actor)

    def confirm(self, params, actor):
        """Caller first resolves durable idempotency, then holds the same lock through execution."""
        req = dict(params)
        qid, iid, limit = req.pop("quote_id"), req.pop("instrument_id"), req.pop("max_cost_u")
        entry = self.pending.get(qid)
        if entry and entry[0] != actor:
            raise ValidationError("FORBIDDEN", "报价属于其他操作人。", status_code=403)
        current = self._compare(req)
        old = entry[2] if entry else None
        reason = None
        if not entry:
            reason = "UNKNOWN_QUOTE"
        elif entry[1] != self._digest(req, actor) or iid != old["recommended_id"] or limit != old["max_cost_u"]:
            reason = "REQUEST_CHANGED"
        elif current["quoted_ms"] >= old["expires_ms"]:
            reason = "QUOTE_EXPIRED"
        elif not current["recommended_id"]:
            reason = "NO_ROUTE"
        elif current["recommended_id"] != iid:
            reason = "MODEL_CHANGED"
        elif current["max_cost_u"] > limit:
            reason = "COST_INCREASED"
        self.pending.pop(qid, None)
        if reason:
            fresh = self._save(current, req, actor)
            raise ValidationError("REQUOTE_REQUIRED", "报价已更新，本次未下单。请核对后重新确认。",
                                  {"reason": reason, "quote": fresh}, status_code=409)
        plan = current["candidates"][0]
        return self.rt.endpoints["internal:" + iid], {**plan, "comparison": old,
                                                      "execution_seq": current["asof_seq"]}
