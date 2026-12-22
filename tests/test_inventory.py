"""Real CLOB fills, simulated inference, and real expiry commands on independent ledgers."""
import http.client
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from tokenx.adapters.classroom import ClassroomHandler, classroom_gateway
from tokenx.adapters.provider import OpenAICompatibleProvider
from tokenx.api.server import TokenXServer
from tokenx.execution.inventory import inventory_plans
from tokenx.runtime.replay import verify_replay
from tokenx.runtime.service import RunManager
from tokenx.schemas.models import ValidationError
from tokenx.storage.journal import IdempotencyConflict


class InventoryTest(unittest.TestCase):
    def market(self, api=False):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.provider, self.gateway = stack.enter_context(classroom_gateway())
        if api:
            self.server = TokenXServer(port=0, storage_root=self.root, initial_scenario="paper_live",
                                       live_provider=self.provider, paper_run_id="inventory", competition="market-demo")
            self.server.start_background()
            stack.callback(self.server.stop)
            self.manager = self.server.run_manager
        else:
            self.manager = RunManager(self.root)
            stack.callback(self.manager.shutdown)
            self.manager.open_paper(self.provider, "inventory", competition="market-demo")
        self.rt = self.manager.active_run
        self.a, self.b = [i.id for i in self.rt.cfg.instruments]
        self.request = dict(instrument_ids=[self.a, self.b], task_kind="CODE", prompt="Explain order flow",
                            output_cap=64, budget_u=30000, max_price_ticks=160, auto_buy=True)
        self.initial = self.totals()

    def totals(self):
        accounts = [self.rt.projection.get_account_balances(a) for a in self.rt.cfg.raw["competition"]["accounts"]]
        return {"cash": sum(a["cash_total_u"] for a in accounts),
                **{iid: sum(a["positions"][iid][k] for a in accounts
                            for k in ("free_ic", "order_ic", "call_ic", "used_ic", "expired_ic"))
                   for iid in (self.a, self.b)}}

    def step(self, action):
        return self.rt.live.competition.step(dict(instrument_id=self.a, action=action), "operator-local", uuid4().hex)

    def call(self, followup=False):
        live = self.rt.live
        req = dict(self.request)
        if followup:
            req["instrument_ids"] = [self.a]
        q = live.quotes.quote(req, "BUYER")
        self.assertEqual(q["recommended_id"], self.a)
        job = live.submit(dict(req, quote_id=q["quote_id"], instrument_id=self.a, max_cost_u=q["max_cost_u"],
                               confirm_live=True), "BUYER", uuid4().hex, comparison=True)
        for _ in range(300):
            job = live.status(job["task_id"], "BUYER")
            if job["state"] == "SETTLED":
                break
            time.sleep(.01)
        self.assertEqual(job["state"], "SETTLED")
        self.assertEqual(job["reservation"]["reserved_ic"], 1298)
        self.assertEqual(job["reservation"]["used_ic"], 74)
        self.assertEqual(job["cost_u"], q["max_cost_u"])
        return job

    def begin(self, bid=True):
        self.market()
        self.step("RELEASE")
        job = self.call()
        self.assertEqual([t["px_ticks"] for t in job["trades"]], [70, 90])
        self.assertEqual((job["cost_u"], job["position"]["free_ic"]), (16000, 1926))
        self.params = dict(instrument_id=self.a, task_id=job["task_id"], p_bps=2000, safety_ic=0,
                           min_price_ticks=80, max_price_ticks=160, budget_u=30000)
        if bid:
            self.step("INVENTORY_BID")

    def quote(self, **updates):
        return self.rt.live.inventory.quote(dict(self.params, **updates), "BUYER")

    def confirmation(self, q, lots=1):
        return dict(self.params, quote_id=q["quote_id"], sell_lots=lots,
                    min_proceeds_u=q["plans"][lots]["proceeds_u"], confirm_sale=True)

    def confirm(self, body, key="resale"):
        return self.rt.live.inventory.confirm(body, "BUYER", key)

    def test_four_paths(self):
        outcomes = []
        accounts = []
        for sell, again, spend, expired in ((False, False, 16000, 1926), (True, False, 7500, 926),
                                             (False, True, 16000, 1852), (True, True, 22500, 1852)):
            with self.subTest(sell=sell, again=again):
                self.begin(bid=False)
                before = self.rt.engine.last_seq()
                no_bid = self.quote()
                self.assertEqual((no_bid["sell_block"], no_bid["recommended_lots"]), ("NO_BIDS", 0))
                self.assertEqual(self.rt.engine.last_seq(), before)
                self.step("INVENTORY_BID")
                book = self.rt.projection.get_book(self.a)
                self.assertEqual(book["bids"], [{"price_ticks": 85, "qty_lots": 1}])
                self.assertEqual(book["asks"], [{"price_ticks": 150, "qty_lots": 2}])
                seq = self.rt.engine.last_seq()
                for p, choice, diff in [(2000, 1, -5500), (8000, 0, 3500), (5666, 1, -1), (5667, 0, 0.5)]:
                    q = self.quote(p_bps=p)
                    self.assertEqual(q["recommended_lots"], choice)
                    self.assertEqual(q["break_even"], {"numerator": 17, "denominator": 30})
                    hold, sale = q["plans"]
                    self.assertEqual(hold["expected_net_x10000"], 16000 * 10000)
                    self.assertEqual(sale["expected_net_x10000"], 7500 * 10000 + p * 15000)
                    self.assertEqual(sale["vs_hold_x10000"], int(diff * 10000))
                self.params["p_bps"] = 2000 if sell else 8000
                q = self.quote()
                self.assertEqual(q["recommended_lots"], int(sell))
                self.assertEqual(self.rt.engine.last_seq(), seq)
                if sell:
                    receipt = self.confirm(self.confirmation(q))
                    self.assertEqual((receipt["proceeds_u"], receipt["remaining_ic"]), (8500, 926))
                    self.assertEqual(receipt["trades"][0]["buyer_account_id"], "WHALE")
                self.assertEqual(self.gateway.calls, ["sim/A"])
                if again:
                    second = self.call(followup=True)
                    self.assertEqual(second["cost_u"], 15000 if sell else 0)
                    self.assertEqual([t["px_ticks"] for t in second["trades"]], [150] if sell else [])
                self.assertEqual(self.totals(), self.initial)
                with self.rt._lock, patch("time.time_ns", return_value=self.rt.cfg.expiry_ms * 1_000_000):
                    self.rt.sync_paper_clock()
                self.assertEqual(self.totals(), self.initial)
                proj = self.rt.projection
                flow = proj.account_flows("BUYER", self.a)
                self.assertEqual((flow["net_u"], flow["expired_ic"], flow["used_ic"]),
                                 (spend, expired, 74 * (1 + again)))
                self.assertEqual(flow["charged_u"], 0)
                self.assertEqual(flow["purchases_u"], 16000 + (15000 if sell and again else 0))
                self.assertEqual(flow["resale_u"], 8500 if sell else 0)
                self.assertEqual(proj.get_account_balances("BUYER")["cash_total_u"],
                                 proj.initial_cash_by_account["BUYER"] - spend)
                self.assertEqual(proj.account_flows("WHALE", self.a)["expired_ic"], 1000 if sell else 0)
                metrics = proj.get_metrics()["instruments"]
                for iid, m in metrics.items():
                    self.assertEqual(m["phase"], "EXPIRED")
                    self.assertEqual(m["used_ic"] + m["expired_ic"], self.initial[iid])
                consumed = sum(m["used_ic"] for m in metrics.values())
                waste = sum(m["expired_ic"] for m in metrics.values())
                self.assertEqual(consumed, flow["used_ic"])
                ledger = []
                for aid in sorted(self.rt.cfg.raw["competition"]["accounts"]):
                    positions = [proj.account_flows(aid, iid) for iid in metrics]
                    total = {k: sum(item[k] for item in positions) for k in (
                        "purchases_u", "resale_u", "charged_u", "net_u", "used_ic", "expired_ic")}
                    self.assertEqual(proj.initial_cash_by_account[aid] - total["net_u"],
                                     proj.get_account_balances(aid)["cash_total_u"])
                    ledger.append((aid, total))
                self.assertEqual(sum(f["net_u"] for _, f in ledger), 0)
                accounts.append(ledger)
                self.assertTrue(json.loads(self.rt.engine.audit_summary_json())["ok"])
                self.assertTrue(verify_replay(self.rt.journal, self.rt.run_id, self.rt.engine.state_digest()).ok)
                self.assertEqual(self.gateway.calls, ["sim/A"] * (1 + again))
                outcomes.append((sell, again, flow, consumed, waste, len(self.gateway.calls)))
                self.manager.shutdown()
        self.assertEqual(len(outcomes), 4)
        self.assertEqual(outcomes[0][3:5], outcomes[1][3:5])
        self.assertEqual(outcomes[2][3:5], outcomes[3][3:5])
        print("\n单户 BUYER（现金单位为虚拟 u，额度单位为 IC）                 全市场（A + B）")
        print("选择   再来  采购    回款   额外扣费  净支出  核销  作废  POST   consumed   expired")
        for sell, again, f, consumed, waste, posts in outcomes:
            print("卖出" if sell else "保留", "  是" if again else "  否",
                  f'{f["purchases_u"]:6d} {f["resale_u"]:6d} {f["charged_u"]:7d} {f["net_u"]:7d}'
                  f' {f["used_ic"]:4d} {f["expired_ic"]:5d} {posts:4d} {consumed:10d} {waste:9d}')
        print("转售将额度转给 WHALE，未被消费的部分仍会作废。上游账单未知，本测试仅使用回环模拟网关。")
        print("\n逐户核对（两份合约合计，负净支出表示场内净收款）")
        print("分支  账户        采购    卖出回款   额外扣费  净支出   核销     作废")
        for index, ledger in enumerate(accounts, 1):
            for aid, f in ledger:
                print(f'{index:3d}   {aid:9} {f["purchases_u"]:6d} {f["resale_u"]:9d} {f["charged_u"]:8d}'
                      f' {f["net_u"]:7d} {f["used_ic"]:5d} {f["expired_ic"]:8d}')

    def order(self, aid, side, price, qty=1, iid=None):
        result = self.rt.apply_command("PlaceOrder", {
            "account_id": aid, "instrument_id": iid or self.a, "client_order_id": uuid4().hex,
            "price_ticks": price, "qty_lots": qty, "side": side, "type": "LIMIT", "tif": "GTC"},
            aid, "trader")
        self.assertTrue(result["accepted"], result)
        return result["result"]["order_id"]

    def cancel(self, oid):
        aid = self.rt.projection.orders[oid]["account_id"]
        r = self.rt.apply_command("CancelOrder", {"account_id": aid, "order_id": oid}, aid, "trader")
        self.assertTrue(r["accepted"], r)

    def reject_stale(self, data, key="rejected"):
        before = (len(self.rt.projection.orders), len(self.gateway.calls))
        with self.assertRaises(ValidationError) as caught:
            self.confirm(data, key)
        self.assertEqual(caught.exception.code, "REQUOTE_REQUIRED")
        self.assertEqual(before, (len(self.rt.projection.orders), len(self.gateway.calls)))
        return caught.exception.details

    def test_maker_bid_valuation_and_fifo_self_trade(self):
        self.market()
        p = self.rt.projection
        def value():
            return p.get_metrics()["market_makers"]["MAKER"]["positions"][self.a]
        own = self.order("MAKER", "BUY", 65)
        self.assertEqual(value()["liq_value_u"], 0)
        self.assertEqual(value()["uncovered_lots"], value()["lots"])
        self.cancel(own)
        self.order("WHALE", "BUY", 65)
        self.order("MAKER", "BUY", 65)
        self.order("BUYER", "BUY", 65)
        self.order("BUYER", "BUY", 64)
        self.order("WHALE", "BUY", 66)
        self.assertEqual(value()["liq_value_u"], 13100)
        self.assertEqual(value()["uncovered_lots"], value()["lots"] - 2)
        blocked = self.rt.apply_command("PlaceOrder", dict(
            account_id="MAKER", instrument_id=self.a, side="SELL", type="LIMIT", tif="FOK",
            price_ticks=64, qty_lots=3, client_order_id="blocked"), "MAKER", "trader")
        self.assertFalse(blocked["accepted"])
        self.assertFalse(p.get_trades(self.a))
        self.assertEqual(self.gateway.calls, [])

    def test_bid_limits_safety_and_frozen_orders(self):
        self.begin(bid=False)
        self.order("BUYER", "BUY", 85)
        self.order("WHALE", "BUY", 85)
        self.order("WHALE", "BUY", 84)
        self.assertEqual(self.quote()["sell_block"], "SELF_TRADE")
        self.order("MAKER", "BUY", 86)
        self.assertEqual(self.quote()["bid_depth_lots"], 1)
        self.assertEqual(self.quote(min_price_ticks=87)["sell_block"], "SELL_PRICE_LIMIT")
        self.assertEqual(self.quote(safety_ic=927)["sell_block"], "SAFETY_STOCK")
        self.assertEqual(self.quote(safety_ic=926)["plans"][1]["proceeds_u"], 8600)
        self.order("BUYER", "SELL", 149)
        q = self.quote()
        self.assertEqual((q["flows"]["order_ic"], q["flows"]["free_ic"]), (1000, 926))
        self.assertEqual(q["sell_block"], "NO_WHOLE_LOT")
        self.assertEqual(q["plans"][0]["reason"], "SELF_TRADE")
        self.assertIsNone(q["recommended_lots"])
        self.assertEqual(self.totals(), self.initial)

    def test_multiple_levels_partial_inventory_one_fok(self):
        self.begin(bid=False)
        self.order("SELLER_2", "SELL", 110, 2)
        self.order("BUYER", "BUY", 110, 2)
        for price, lots in [(120, 1), (115, 1), (60, 3)]:
            self.order("WHALE", "BUY", price, lots)
        self.params.update(min_price_ticks=60, p_bps=8000)
        q = self.quote()
        self.assertEqual([r["proceeds_u"] for r in q["plans"]], [0, 12000, 23500, 29500])
        self.assertEqual([r["rebuy_u"] for r in q["plans"]], [0, 0, 0, 15000])
        self.assertEqual(q["recommended_lots"], 2)
        self.assertIsNone(q["break_even"])
        count = len(self.rt.projection.orders)
        sale = self.confirm(self.confirmation(q, 2))
        self.assertEqual(len(self.rt.projection.orders), count + 1)
        self.assertEqual((sale["order"]["tif"], sale["order"]["price_ticks"]), ("FOK", 60))
        self.assertEqual([t["px_ticks"] for t in sale["trades"]], [120, 115])
        self.assertEqual((sale["remaining_ic"], sale["proceeds_u"], sale["net_u"]), (1926, 23500, 14500))
        self.assertEqual(self.gateway.calls, ["sim/A"])
        self.assertEqual(self.totals(), self.initial)

    def test_tie_and_break_even_exceptions(self):
        self.begin(bid=False)
        self.order("WHALE", "BUY", 90)
        q = self.quote(p_bps=6000)
        self.assertEqual(q["plans"][1]["vs_hold_x10000"], 0)
        self.assertEqual(q["recommended_lots"], 0)
        self.assertEqual(q["break_even"], {"numerator": 3, "denominator": 5})
        self.order("BUYER", "BUY", 150)
        q = self.quote()
        self.assertIsNone(q["break_even"])
        self.assertEqual(q["threshold_case"], "NO_ADDED_COST")
        self.assertEqual(q["recommended_lots"], 1)
        self.assertEqual(self.gateway.calls, ["sim/A"])

    def test_rebuy_cost_cash_limits_depth_and_zero_probability(self):
        self.begin()
        q = self.quote(budget_u=14999)
        self.assertEqual(q["plans"][1]["reason"], "BUDGET_EXCEEDED")
        self.assertEqual(q["recommended_lots"], 0)
        self.assertIsNone(q["break_even"])
        self.assertEqual(self.quote(budget_u=15000, max_price_ticks=150)["recommended_lots"], 1)
        self.assertEqual(self.quote(max_price_ticks=149)["plans"][1]["reason"], "PRICE_LIMIT")
        book = self.rt.projection.get_book(self.a)
        def evaluate(cash, need=1298, risk=1):
            return inventory_plans(book=book, free_ic=1926, paid_u=16000, required_ic=need,
                                   p_bps=2000, safety_ic=0, min_price_ticks=80, max_price_ticks=160, budget_u=30000,
                                   lot_ic=1000, tick_size_u=100, max_lots=risk, cash_free_u=cash,
                                   plan_purchase=self.rt.task_mgr.plan_purchase)
        self.assertEqual(evaluate(6499)["plans"][1]["reason"], "NO_CASH")
        self.assertEqual(evaluate(6500)["recommended_lots"], 1)
        self.assertEqual(evaluate(30000, need=2100)["plans"][1]["reason"], "ORDER_SIZE_LIMIT")
        # Pure arithmetic edge case. An out-of-range crossing must not be presented as a probability.
        book["bids"] = [{"price_ticks": 151, "qty_lots": 1}]
        self.assertEqual(evaluate(30000)["threshold_case"], "ABOVE_ONE")
        self.cancel(next(o["order_id"] for o in self.rt.projection.orders.values()
                         if o["instrument_id"] == self.a and o["side"] == "SELL" and o["leaves_lots"]))
        self.assertEqual(self.quote()["plans"][1]["reason"], "INSUFFICIENT_DEPTH")
        other = {"prompt": "x" * 2048, "output_cap": 64}
        q = self.quote(next_request=other)
        self.assertEqual(q["required_ic"], 3328)
        self.assertIsNone(q["recommended_lots"])
        self.assertTrue(all(r["reason"] for r in q["plans"]))
        self.params.update(p_bps=0, next_request=other, budget_u=0)
        q = self.quote()
        self.assertEqual(q["recommended_lots"], 1)
        self.assertEqual(q["plans"][1]["expected_net_x10000"], 75000000)
        self.confirm(self.confirmation(q))
        self.assertEqual(self.gateway.calls, ["sim/A"])
        for f in self.root.rglob("*"):
            if f.is_file():
                self.assertNotIn(other["prompt"].encode(), f.read_bytes())

    def test_concurrent_double_click_restart_original_receipt(self):
        self.begin()
        body = self.confirmation(self.quote())
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(self.confirm, [body] * 6))
        self.assertTrue(all(r == results[0] for r in results))
        with self.assertRaises(IdempotencyConflict):
            self.confirm(dict(body, min_proceeds_u=9000))
        self.reject_stale(body, "other-key")
        self.assertEqual(self.rt.projection.account_flows("BUYER", self.a)["resale_u"], 8500)
        self.call(followup=True)
        self.manager.shutdown()
        self.rt = self.manager.open_paper(self.provider, "inventory", competition="market-demo")
        seq = self.rt.engine.last_seq()
        self.assertEqual(self.confirm(body), results[0])
        job = self.rt.live.status(self.params["task_id"], "BUYER")
        self.assertEqual(job["inventory_sale"], results[0])
        self.assertEqual(job["flows"]["net_u"], 22500)
        self.assertEqual(job["inventory_sale"]["remaining_ic"], 926)
        self.assertEqual(job["flows"]["free_ic"], 1852)
        self.reject_stale(body, "after-restart")
        self.assertEqual(self.rt.engine.last_seq(), seq)
        self.assertEqual(self.gateway.calls, ["sim/A", "sim/A"])

    def test_quote_changes_expiry_and_month_end(self):
        self.begin()
        old = self.confirmation(self.quote())
        self.order("WHALE", "BUY", 88)
        self.assertEqual(self.reject_stale(old)["quote"]["plans"][1]["proceeds_u"], 8800)
        q = self.quote()
        self.order("BUYER", "BUY", 50, iid=self.b)  # other book but cash is frozen
        self.assertEqual(self.reject_stale(self.confirmation(q))["reason"], "SNAPSHOT_CHANGED")
        q = self.quote()
        self.order("LIGHT", "SELL", 100)
        self.assertEqual(self.reject_stale(self.confirmation(q))["quote"]["plans"][1]["rebuy_u"], 10000)
        for changed in ({"min_proceeds_u": 1}, {"sell_lots": 2}, {"safety_ic": 10}, {"p_bps": 9000},
                        {"min_price_ticks": 50}, {"max_price_ticks": 99}, {"budget_u": 1}):
            self.reject_stale(dict(self.confirmation(self.quote()), **changed))
        old = self.confirmation(self.quote())
        self.rt.live.inventory.ttl_ms = 0
        self.assertEqual(self.reject_stale(self.confirmation(self.quote()))["reason"], "QUOTE_EXPIRED")
        with self.rt._lock, patch("time.time_ns", return_value=self.rt.cfg.expiry_ms * 1_000_000):
            fresh = self.reject_stale(old)["quote"]
            self.assertEqual(fresh["sell_block"], "EXPIRED")
            self.assertIsNone(fresh["recommended_lots"])
        self.assertEqual(self.gateway.calls, ["sim/A"])

    def test_timeout_ic_excluded(self):
        self.begin()
        self.provider.timeout = .06
        req = dict(self.request, instrument_ids=[self.a])
        q = self.rt.live.quotes.quote(req, "BUYER")
        with patch.object(ClassroomHandler, "_send", lambda *args: time.sleep(.15)):
            job = self.rt.live.submit(dict(req, quote_id=q["quote_id"], instrument_id=self.a,
                max_cost_u=q["max_cost_u"], confirm_live=True), "BUYER", "timeout", comparison=True)
            self.rt.live.shutdown()
        self.assertEqual(self.rt.live.status(job["task_id"], "BUYER")["state"], "PENDING_RECONCILIATION")
        frozen = self.quote()
        self.assertEqual((frozen["flows"]["call_ic"], frozen["flows"]["free_ic"]), (1298, 628))
        self.assertEqual(frozen["sell_block"], "NO_WHOLE_LOT")
        self.assertEqual(self.gateway.calls, ["sim/A", "sim/A"])

    def api(self, path, body=None, role="operator", status=200, key=None):
        token = self.server.auth.get_credential_by_role(role) if role else ""
        conn = http.client.HTTPConnection("127.0.0.1", self.server.actual_port, timeout=3)
        try:
            conn.request("POST" if body is not None else "GET", "/api/v1/runs/inventory/live/" + path,
                         None if body is None else json.dumps(body),
                         {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                          "Idempotency-Key": key or uuid4().hex})
            resp = conn.getresponse()
            result = json.loads(resp.read())
            self.assertEqual(resp.status, status, result)
            return result
        finally:
            conn.close()

    def test_no_injection_in_paper_market_even_for_operator(self):
        self.market()
        self.manager.shutdown()
        provider = OpenAICompatibleProvider(enabled=True, mode="PAPER", api_key=self.gateway.token,
                                            allowed_models={"sim/A"}, base_url=self.provider.base_url)
        self.server = TokenXServer(port=0, storage_root=self.root / "isolated", initial_scenario="paper_live",
                                   live_provider=provider, paper_run_id="inventory", competition="paper-market",
                                   autonomous=True)
        self.server.start_background()
        self.addCleanup(self.server.stop)
        live = self.server.run_manager.active_run.live
        self.assertFalse(live.competition.autonomous)
        self.assertIsNone(live.market(operator=True)["classroom_bid"])
        for action in ("INVENTORY_BID", "RELEASE", "SWEEP", "REQUOTE"):
            self.api("actions", dict(instrument_id=self.a, action=action), status=403)
        self.assertEqual(self.gateway.calls, [])

    def test_replaced_fifo_and_nonrecommended_user_choice(self):
        self.begin(bid=False)
        first = self.order("WHALE", "BUY", 85)
        before = self.confirmation(self.quote())
        self.cancel(first)
        self.order("WHALE", "BUY", 85)
        self.assertEqual(self.reject_stale(before)["reason"], "SNAPSHOT_CHANGED")
        self.params["p_bps"] = 10000
        q = self.quote()
        self.assertEqual(q["recommended_lots"], 0)
        self.order("LIGHT", "SELL", 120, iid=self.b)
        sale = self.confirm(self.confirmation(q))
        self.assertEqual(sale["proceeds_u"], 8500)
        self.assertEqual(sale["decision"]["recommended_lots"], 0)
        self.assertEqual(self.gateway.calls, ["sim/A"])

    def test_http_end_to_end_permissions_tampering_and_followup(self):
        self.market(api=True)
        def task(req):
            q = self.api("quotes", req)
            self.assertEqual(q["recommended_id"], self.a)
            data = dict(req, quote_id=q["quote_id"], instrument_id=self.a, max_cost_u=q["max_cost_u"],
                        confirm_live=True)
            job = self.api("confirm", data, status=202)
            for _ in range(100):
                job = self.api("calls/" + job["task_id"])
                if job["state"] == "SETTLED":
                    return job
                time.sleep(.01)
            self.fail("No receipt")
        inject = dict(instrument_id=self.a, action="INVENTORY_BID")
        self.api("actions", inject, status=422)
        self.api("actions", dict(inject, action="RELEASE"))
        job = task(self.request)
        self.params = dict(task_id=job["task_id"], instrument_id=self.a, p_bps=2000, safety_ic=0,
                           min_price_ticks=80, max_price_ticks=160, budget_u=30000)
        quote, confirm = "inventory/quote", "inventory/confirm"
        self.assertEqual(self.api(quote, self.params)["sell_block"], "NO_BIDS")
        self.api("actions", inject, role="trader", status=403)
        self.api("actions", inject, key="inject")
        self.api("actions", inject, key="inject")
        self.api("actions", inject, status=422)
        self.api(quote, self.params, role="observer", status=403)
        self.api(quote, self.params, role=None, status=401)
        for bad in ({"account_id": "MAKER"}, {"p_bps": -1}, {"p_bps": 10001}, {"p_bps": 0.1},
                    {"safety_ic": True}, {"min_price_ticks": 0}, {"budget_u": -1}, {"instrument_id": self.b},
                    {"next_request": {"api_key": "x"}}, {"required_ic": 1}):
            self.api(quote, dict(self.params, **bad), status=422)
        request = self.confirmation(self.api(quote, self.params))
        self.api(confirm, request, role="trader", status=403)
        self.api(confirm, dict(request, confirm_sale=False), status=403)
        self.api(confirm, dict(request, proceeds_u=123), status=422)
        self.api(confirm, dict(request, sell_lots=0), status=422)
        changed = self.api(confirm, dict(request, min_proceeds_u=1), status=409)
        self.assertEqual(changed["code"], "REQUOTE_REQUIRED")
        self.assertEqual(self.gateway.calls, ["sim/A"])
        request = self.confirmation(changed["details"]["quote"])
        result = self.api(confirm, request, key="sell")
        self.assertEqual(self.api(confirm, request, key="sell"), result)
        self.assertEqual(result["net_u"], 7500)
        self.assertEqual(self.gateway.calls, ["sim/A"])
        self.assertEqual(self.api(confirm, request, status=409)["code"], "REQUOTE_REQUIRED")
        self.assertEqual(self.api(confirm, dict(request, p_bps=0), status=409, key="sell")["code"],
                         "IDEMPOTENCY_CONFLICT")
        second = task(dict(self.request, instrument_ids=[self.a]))
        self.assertEqual((second["cost_u"], second["flows"]["net_u"]), (15000, 22500))
        self.assertEqual(self.gateway.calls, ["sim/A", "sim/A"])
