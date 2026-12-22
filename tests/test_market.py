"""Competition tests use a fresh local exchange and a loopback-only simulated gateway."""
import http.client
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from tokenx.adapters.classroom import ClassroomHandler, classroom_gateway
from tokenx.adapters.provider import OpenAICompatibleProvider
from tokenx.api.server import TokenXServer
from tokenx.runtime.replay import verify_replay
from tokenx.runtime.service import RunManager
from tokenx.schemas.models import ValidationError
from tokenx.storage.journal import IdempotencyConflict


def confirm_body(req, quote):
    return dict(req, quote_id=quote["quote_id"], instrument_id=quote["recommended_id"],
                max_cost_u=quote["max_cost_u"], confirm_live=True)


class MarketTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.provider, self.gateway = stack.enter_context(classroom_gateway())
        self.manager = RunManager(self.root)
        self.addCleanup(self.manager.shutdown)
        self.open_run()
        self.a, self.b = [i.id for i in self.rt.cfg.instruments]
        self.req = dict(instrument_ids=[self.a, self.b], task_kind="CODE", prompt="Explain order flow",
                        output_cap=64, budget_u=30000, max_price_ticks=160, auto_buy=True)

    def open_run(self):
        self.rt = self.manager.open_paper(self.provider, "case", competition="market-demo")
        self.live = self.rt.live

    def start_api(self):
        self.manager.shutdown()
        self.server = TokenXServer(port=0, storage_root=self.root, initial_scenario="paper_live",
                                   live_provider=self.provider, paper_run_id="case", competition="market-demo")
        self.server.start_background()
        self.addCleanup(self.server.stop)
        self.rt = self.server.run_manager.active_run
        self.live = self.rt.live

    def api(self, path="", body=None, key=None, role="operator", expected=200):
        cred = self.server.auth.get_credential_by_role(role)
        conn = http.client.HTTPConnection("127.0.0.1", self.server.actual_port, timeout=3)
        try:
            conn.request("POST" if body is not None else "GET", "/api/v1/runs/case/live" + path,
                         body=json.dumps(body) if body is not None else None,
                         headers={"Authorization": "Bearer " + cred, "Content-Type": "application/json",
                                  "Idempotency-Key": key or uuid4().hex})
            response = conn.getresponse()
            result = json.loads(response.read())
            self.assertEqual(response.status, expected, result)
            return result
        finally:
            conn.close()

    def quote(self, **params):
        return self.live.quotes.quote(dict(self.req, **params), "BUYER")

    def submit(self, quote, key="once", **params):
        return self.live.submit(confirm_body(dict(self.req, **params), quote), "BUYER", key, comparison=True)

    def wait(self, job, api=False):
        for _ in range(300):
            if job["state"] != "DISPATCHED":
                return job
            time.sleep(.01)
            job = (self.api("/calls/" + job["task_id"]) if api else
                   self.live.status(job["task_id"], "BUYER"))
        self.fail("receipt timeout")

    def order(self, aid, px, qty=1, iid=None, side="SELL"):
        result = self.rt.apply_command("PlaceOrder", {
            "client_order_id": uuid4().hex, "account_id": aid, "instrument_id": iid or self.a,
            "price_ticks": px, "qty_lots": qty, "side": side, "tif": "GTC", "type": "LIMIT"}, aid, "trader")
        self.assertTrue(result["accepted"], result)
        return result["result"]["order_id"]

    def cancel(self, o):
        result = self.rt.apply_command("CancelOrder", {"order_id": o["order_id"], "account_id": o["account_id"]},
                                       o["account_id"], "trader")
        self.assertTrue(result["accepted"], result)

    def totals(self):
        totals = {"cash": 0, self.a: 0, self.b: 0}
        for aid in self.rt.cfg.raw["competition"]["accounts"]:
            b = self.rt.projection.get_account_balances(aid)
            totals["cash"] += b["cash_free_u"] + b["cash_order_u"]
            for iid, pos in b["positions"].items():
                totals[iid] += sum(pos[k] for k in ("free_ic", "order_ic", "call_ic", "used_ic", "expired_ic"))
        return totals

    def test_classroom(self):
        self.start_api()
        market = self.api()
        self.assertTrue(market["simulated_gateway"])
        self.assertFalse(market["autonomous"])
        self.assertEqual(market["models"][0]["light"]["surplus_ic"], 1000)
        self.assertIsNone(self.api(role="trader")["models"][0]["light"])
        self.assertEqual((market["lot_ic"], market["tick_size_u"]), (1000, 100))
        self.assertEqual([m["position"]["free_ic"] for m in market["models"]], [0, 0])
        before = self.totals()
        seq = market["asof_seq"]
        q = self.api("/quotes", self.req)
        b, a = q["candidates"]
        self.assertEqual((a["required_ic"], a["missing_ic"], a["buy_lots"]), (1298, 1298, 2))
        self.assertEqual([o["price_ticks"] for o in a["orders"]], [70, 150])
        self.assertEqual((a["estimated_cost_u"], b["estimated_cost_u"]), (22000, 20000))
        self.assertEqual((q["recommended_id"], q["difference_u"]), (self.b, 2000))
        print(f'① 预留 {a["required_ic"]} IC，A {a["estimated_cost_u"]} u，B {b["estimated_cost_u"]} u，'
              f'选 {b["model"]} 省 {q["difference_u"]} u')
        pref = dict(self.req, ranking="PREFERENCE", premiums_u={self.a: 3000})
        q = self.api("/quotes", pref)
        self.assertEqual((q["recommended_id"], q["max_cost_u"], q["candidates"][0]["score_u"]),
                         (self.a, 22000, 19000))
        price = q["max_cost_u"]
        q = self.api("/quotes", dict(pref, budget_u=21000))
        self.assertEqual((q["recommended_id"], q["candidates"][1]["reason"]), (self.b, "BUDGET_EXCEEDED"))
        print(f'② 偏好 A 3000 u，原价 {price} u，预算 21000 u 时 A {q["candidates"][1]["reason"]}')
        old = self.api("/quotes", self.req)
        self.assertEqual(self.rt.engine.last_seq(), seq)
        self.assertEqual(self.gateway.calls, [])
        action = {"instrument_id": self.a, "action": "RELEASE"}
        release = self.api("/actions", action, "release")
        self.assertEqual(release, self.api("/actions", action, "release"))
        feat = release["decisions"][0]["features"]
        self.assertEqual((feat["forecast_ic"], feat["safety_ic"], feat["surplus_ic"]), (5000, 1000, 1000))
        seq = self.rt.engine.last_seq()
        changed = self.api("/confirm", confirm_body(self.req, old), expected=409)
        self.assertEqual((changed["code"], changed["details"]["reason"]), ("REQUOTE_REQUIRED", "MODEL_CHANGED"))
        self.assertEqual(self.rt.engine.last_seq(), seq)
        self.assertEqual(self.gateway.calls, [])
        new = changed["details"]["quote"]
        self.assertEqual((new["recommended_id"], new["max_cost_u"], new["difference_u"]), (self.a, 16000, 4000))
        self.assertEqual(new["candidates"][1]["estimated_cost_u"], 20000)
        print(f'③ LIGHT 挂 {feat["actions"][0]["price_ticks"]}，旧报价 {changed["code"]}，'
              f'A {new["max_cost_u"]} u，比 B 少 {new["difference_u"]} u')
        request = confirm_body(self.req, new)
        job = self.api("/confirm", request, "accept", expected=202)
        self.assertEqual(job["position"]["call_ic"], 1298)
        result = self.wait(job, api=True)
        self.assertEqual(result["state"], "SETTLED")
        self.assertEqual(result["estimate"]["comparison"], new)
        self.assertEqual(result["cost_u"], 16000)
        self.assertEqual(result["cash_free_u"], market["cash_free_u"] - 16000)
        self.assertEqual([(t["seller_account_id"], t["px_ticks"], t["qty_lots"]) for t in result["trades"]],
                         [("SELLER_1", 70, 1), ("LIGHT", 90, 1)])
        self.assertEqual(sum(t["px_ticks"] for t in result["trades"]) // 2, 80)
        for aid, paid in (("SELLER_1", 7000), ("LIGHT", 9000), ("SELLER_2", 0)):
            self.assertEqual(self.rt.projection.get_account_balances(aid)["cash_free_u"], paid)
        self.assertEqual(self.totals(), before)
        self.assertTrue(json.loads(self.rt.engine.audit_summary_json())["ok"])
        self.assertEqual([m["verified"] for m in self.api()["models"]], [True, False])
        self.assertRegex(result["gateway_request_id"], r"^xid-[0-9a-f]{20}$")
        r = result["reservation"]
        self.assertEqual((r["source"], r["quote_id"]), ("INTERNAL", new["quote_id"]))
        self.assertEqual((r["usage"]["uncached"], r["usage"]["cached"], r["usage"]["output"]), (40, 60, 7))
        self.assertEqual((r["used_ic"], r["released_ic"], r["charged_u"]), (74, 1224, 0))
        self.assertEqual(result["position"]["free_ic"], 1926)
        usage = result["reported"]
        prices = [t["px_ticks"] for t in result["trades"]]
        print(f'④ {prices[0]} + {prices[1]}，均价 {sum(prices) // 2} ticks，输入 {usage["total_input"]} '
              f'含缓存 {usage["cached_input"]}，输出 {usage["output_tokens"]}，核销 {r["used_ic"]} IC，'
              f'释放 {r["released_ic"]} IC，余 {result["position"]["free_ic"]} IC，额外扣费 {r["charged_u"]} u')
        self.assertEqual(self.api("/confirm", request, "accept")["task_id"], job["task_id"])
        self.assertTrue(verify_replay(self.rt.journal, "case", self.rt.engine.state_digest()).ok)
        self.server.run_manager.create_replay("case")
        seq = self.rt.engine.last_seq()
        self.server.run_manager.shutdown()
        self.open_run()
        repeat = self.live.submit(request, "operator-local", "accept", comparison=True)
        self.assertEqual(repeat["task_id"], job["task_id"])
        self.assertEqual(repeat["estimate"]["comparison"], new)
        self.assertEqual(repeat["gateway_request_id"], result["gateway_request_id"])
        self.assertIsNone(repeat["answer"])
        self.live.competition.step(action, "operator-local", "release")
        self.assertEqual(self.rt.engine.last_seq(), seq)
        self.assertEqual(self.gateway.calls, ["sim/A"])
        self.assertEqual(self.rt.projection.get_trades(self.b), [])
        self.assertEqual(len(self.rt.projection.get_trades(self.a)), 2)
        held = self.quote(auto_buy=False)["candidates"][0]
        self.assertEqual((held["instrument_id"], held["buy_lots"], held["estimated_cost_u"]), (self.a, 0, 0))
        print(f'⑤ 再次报价 {held["buy_lots"]} 手 / {held["estimated_cost_u"]} u，'
              f'重启与重放后共 {len(self.gateway.calls)} 次模拟 POST，资金与两种 IC 守恒')
        for path in self.root.rglob("*"):
            if path.is_file():
                for private in (self.req["prompt"], result["answer"], self.gateway.token):
                    self.assertNotIn(private.encode(), path.read_bytes())

    def test_constraints_and_ties(self):
        single = {"instrument_ids": [self.a]}
        self.assertEqual(self.quote(**single, budget_u=22000, max_price_ticks=150)["max_cost_u"], 22000)
        for code, params in [("PRICE_LIMIT", {"max_price_ticks": 149}), ("BUDGET_EXCEEDED", {"budget_u": 21999}),
                             ("INSUFFICIENT_IC", {"auto_buy": False}), ("INSUFFICIENT_DEPTH", {"output_cap": 800})]:
            q = self.quote(**single, **params)
            self.assertIsNone(q["recommended_id"])
            self.assertEqual(q["candidates"][0]["reason"], code)
        tie = self.quote(ranking="PREFERENCE", premiums_u={self.a: 2000})
        self.assertEqual(tie["recommended_id"], self.b)  # same score, better worst price
        for o in list(self.rt.projection.orders.values()):
            if o["instrument_id"] == self.a:
                self.cancel(o)
        self.assertEqual(self.quote(**single)["candidates"][0]["reason"], "INSUFFICIENT_DEPTH")
        self.order("SELLER_2", 100, 2)
        self.assertEqual(self.quote()["recommended_id"], self.a)  # same price, full model ID
        self.assertEqual(self.gateway.calls, [])

    def test_self_trade_blocks_later_order_at_same_price(self):
        self.order("BUYER", 70, side="BUY")
        self.order("SELLER_1", 100)
        self.order("BUYER", 100)
        self.order("SELLER_2", 100, 2)
        before = self.rt.engine.last_seq()
        params = dict(instrument_ids=[self.a])
        q = self.quote(**params)
        a = q["candidates"][0]
        self.assertEqual((a["free_ic"], a["executable_lots"], a["reason"]), (0, 1, "SELF_TRADE"))
        self.assertIsNone(q["recommended_id"])
        with self.assertRaisesRegex(ValidationError, "未下单"):
            self.submit(dict(q, max_cost_u=0, recommended_id=self.a), **params)
        self.assertEqual(self.rt.engine.last_seq(), before)
        self.assertEqual(self.gateway.calls, [])

    def test_stale_tampered_and_cost_increase(self):
        q = self.quote()
        for changes in ({"prompt": "other"}, {"task_kind": "DOC"}, {"budget_u": 30001},
                        {"instrument_ids": [self.b]}, {"premiums_u": {self.b: 1}}):
            with self.assertRaises(ValidationError) as rejected:
                self.submit(q, **changes)
            self.assertEqual(rejected.exception.details["reason"], "REQUEST_CHANGED")
            q = self.quote()
        for tamper in ({"recommended_id": self.a}, {"max_cost_u": 29999}):
            with self.assertRaises(ValidationError) as rejected:
                self.submit(dict(self.quote(), **tamper))
            self.assertEqual(rejected.exception.details["reason"], "REQUEST_CHANGED")
        self.live.quotes.ttl_ms = 0
        with self.assertRaises(ValidationError) as stale:
            self.submit(self.quote())
        self.assertEqual(stale.exception.details["reason"], "QUOTE_EXPIRED")
        self.cancel(next(o for o in self.rt.projection.orders.values() if o["instrument_id"] == self.b))
        self.order("SELLER_2", 105, 2, iid=self.b)
        with self.assertRaises(ValidationError) as stale:
            self.submit(q)
        self.assertEqual(stale.exception.details["reason"], "COST_INCREASED")
        self.assertEqual(stale.exception.details["quote"]["max_cost_u"], 21000)
        self.assertEqual(self.gateway.calls, [])
        self.assertFalse(self.rt.projection.tasks)

    def test_concurrent_confirmation_and_unrelated_order(self):
        q = self.quote()
        self.order("WHALE", 50, side="BUY")
        with ThreadPoolExecutor(max_workers=6) as pool:
            tasks = list(pool.map(self.submit, [q] * 6))
        self.assertEqual(len({t["task_id"] for t in tasks}), 1)
        result = self.wait(tasks[0])
        self.assertEqual(result["state"], "SETTLED")
        self.assertEqual(len(result["trades"]), 1)
        with self.assertRaises(IdempotencyConflict):
            self.submit(q, prompt="changed")
        with self.assertRaises(ValidationError):
            self.submit(q, key="another")
        with patch("time.time_ns", return_value=q["expires_ms"] * 1_000_000):
            self.assertEqual(self.submit(q)["task_id"], result["task_id"])
        self.assertEqual(self.gateway.calls, ["sim/B"])

    def test_permissions_and_invalid_fields(self):
        self.start_api()
        q = self.api("/quotes", self.req)
        self.api("/quotes", self.req, role="observer", expected=403)
        self.api("/actions", dict(instrument_id=self.a, action="RELEASE"), role="trader", expected=403)
        self.api("/actions", dict(instrument_id=self.a, action="DISPATCH"), expected=422)
        self.api("/confirm", confirm_body(self.req, q), role="trader", expected=403)
        self.api("/confirm", dict(confirm_body(self.req, q), confirm_live=False), expected=403)
        for bot in ("LIGHT", "SELLER_1", "SELLER_2", "MAKER", "WHALE"):
            with self.assertRaises(ValidationError) as denied:
                self.live.submit(confirm_body(self.req, q), bot, "bot", comparison=True)
            self.assertEqual(denied.exception.status_code, 403)
        for extra in ({"api_key": "dummy"}, {"base_url": "x"}, {"task_kind": "OTHER"},
                      {"instrument_ids": [self.a, self.a]}, {"premiums_u": {self.b: -1}}):
            self.api("/quotes", dict(self.req, **extra), expected=422)
        self.assertEqual(self.gateway.calls, [])

    def test_health_allowlist_rate_and_context(self):
        ep = self.rt.endpoints["internal:" + self.b]
        for change, code in ((dict(healthy=False), "ENDPOINT_UNHEALTHY"), (dict(rpm=0), "ENDPOINT_RATE_LIMIT_ZERO"),
                             (dict(context_length=1000), "CONTEXT_OR_OUTPUT_CAP")):
            self.rt.endpoints[ep.endpoint_id] = replace(ep, **change)
            self.assertEqual(self.quote()["candidates"][-1]["reason"], code)
        self.rt.endpoints[ep.endpoint_id] = ep
        q = self.quote()
        self.provider.allowed_models.remove(ep.model)
        self.assertEqual(self.quote()["candidates"][-1]["reason"], "NOT_IN_WHITELIST")
        self.provider.enabled = False
        with self.assertRaises(ValidationError) as err:
            self.submit(q)
        self.assertEqual(err.exception.details["reason"], "NO_ROUTE")
        self.assertEqual(self.gateway.calls, [])

    def test_timeout_holds_and_recovery_never_resends(self):
        send = ClassroomHandler._send

        def slow(handler, payload):
            time.sleep(.25)
            try:
                send(handler, payload)
            except OSError:
                pass

        self.provider.timeout = .08
        q = self.quote()
        with patch.object(ClassroomHandler, "_send", slow):
            job = self.wait(self.submit(q))
        self.assertEqual(job["state"], "PENDING_RECONCILIATION")
        self.assertEqual(job["position"]["call_ic"], 1298)
        self.assertEqual(self.quote(instrument_ids=[self.b])["candidates"][0]["free_ic"], 702)
        self.manager.shutdown()
        self.provider.timeout = 3
        self.open_run()
        self.assertEqual(self.submit(q)["state"], "PENDING_RECONCILIATION")
        self.assertEqual(self.gateway.calls, ["sim/B"])

    def test_one_model_and_cross_month(self):
        self.manager.shutdown()
        with classroom_gateway(("sim/A",)) as (p, server):
            self.rt = self.manager.open_paper(p, "only", competition="market-demo")
            self.live = self.rt.live
            self.assertEqual(len(self.live.market()["models"]), 1)
            q = self.quote(instrument_ids=[self.a])
            self.assertEqual(q["recommended_id"], self.a)
            with patch("time.time_ns", return_value=self.rt.cfg.expiry_ms * 1_000_000):
                with self.assertRaises(ValidationError) as stale:
                    self.submit(q, instrument_ids=[self.a])
                self.assertEqual(stale.exception.details["quote"]["candidates"][0]["reason"], "EXPIRED")
            self.assertFalse(self.rt.projection.tasks)
            self.assertEqual(server.calls, [])
            self.manager.shutdown()
        self.open_run()
        q = self.quote()
        self.manager.shutdown()
        self.open_run()
        with self.assertRaises(ValidationError) as stale:
            self.submit(q)
        self.assertEqual(stale.exception.details["reason"], "UNKNOWN_QUOTE")
        self.assertEqual(self.gateway.calls, [])

    def test_finite_trade_only_steps_and_autonomy(self):
        market = self.live.competition
        for action in ("SWEEP", "REQUOTE", "REQUOTE"):
            result = market.step(dict(instrument_id=self.a, action=action), "operator", uuid4().hex)
            decisions = result["decisions"]
            self.assertTrue(1 <= len(decisions) <= 2)
            for decision in decisions:
                self.assertIn("before", decision["features"])
                self.assertIn("after", decision["features"])
                for act in decision["features"]["actions"]:
                    self.assertIn(act["kind"], ("PlaceOrder", "CancelOrder"))
                    self.assertEqual(act["code"], "OK")
        self.assertEqual(self.rt.projection.get_account_balances("WHALE")["positions"][self.a]["free_ic"], 2000)
        seq = self.rt.engine.last_seq()
        market.next_tick = 0
        market.tick()
        self.assertEqual(self.rt.engine.last_seq(), seq)
        market.autonomous = True
        with self.rt._lock:
            market.tick()
        self.assertGreater(self.rt.engine.last_seq(), seq)
        self.assertTrue(json.loads(self.rt.engine.audit_summary_json())["ok"])
        self.assertEqual(self.gateway.calls, [])
        self.assertFalse(self.rt.projection.tasks)

    def test_dynamic_market_fixture_isolation_and_authorization(self):
        self.manager.shutdown()
        settings = {"TOKENX_BASE_URL": self.provider.base_url, "TOKENX_API_KEY": self.gateway.token,
                    "TOKENX_MODEL_ID": "sim/B"}
        with patch("tokenx.adapters.provider.os.getenv", side_effect=settings.get):
            compatible = OpenAICompatibleProvider.from_env(allowed_models={"sim/A", "sim/absent"})
        with self.assertRaises(ValueError):
            self.manager.open_paper(compatible, "case", competition="paper-market")
        with self.assertRaises(ValueError):
            self.manager.open_paper(self.provider, "dynamic", competition="paper-market")
        rt = self.manager.open_paper(compatible, "dynamic", competition="paper-market")
        market = rt.live.market()
        self.assertEqual([m["model"] for m in market["models"]], ["sim/A"])
        self.assertNotIn("classroom", rt.cfg.raw["competition"])
        self.assertEqual(market["models"][0]["position"]["free_ic"], 0)
        sellers = {o["account_id"] for o in rt.projection.orders.values() if o["side"] == "SELL"}
        self.assertTrue({"SELLER_1", "SELLER_2"} <= sellers)
        self.assertFalse(market["models"][0]["verified"])
        self.assertEqual(self.gateway.calls, [])
        self.assertTrue(json.loads(rt.engine.audit_summary_json())["ok"])

    def test_price_improvement_can_execute_and_no_repurchase(self):
        q = self.quote()
        self.order("LIGHT", 95, 2, iid=self.b)
        result = self.wait(self.submit(q))
        self.assertEqual((result["model"], result["cost_u"]), ("sim/B", 19000))
        self.assertEqual(result["estimate"]["comparison"]["max_cost_u"], 20000)
        q = self.quote(auto_buy=False)
        self.assertEqual(q["max_cost_u"], 0)
        held = self.wait(self.submit(q, key="held", auto_buy=False))
        self.assertEqual((held["trades"], held["cost_u"], held["position"]["free_ic"]), ([], 0, 1852))
        self.assertEqual(held["estimate"]["comparison"], q)
        self.assertEqual(self.gateway.calls, ["sim/B", "sim/B"])
