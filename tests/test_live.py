"""Loopback-only PAPER tests. Never load user credentials or the real gateway."""
import http.client
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tokenx.adapters.provider import MockProvider, OpenAICompatibleProvider, PREFERRED, ProviderDisabledError
from tokenx.api.server import TokenXServer
from tokenx.cli import main
from tokenx.config import load_config
from tokenx.runtime.replay import verify_replay
from tokenx.runtime.sequencer import RunRuntime
from tokenx.runtime.service import RunManager
from tokenx.storage.journal import IdempotencyConflict, JournalWriteError

PROMPT = "private-user-input"
ANSWER = "<script>private-answer</script>"
USAGE = {"prompt_tokens": 100, "completion_tokens": 7, "total_tokens": 107,
         "prompt_tokens_details": {"cached_tokens": 60}, "credit": 0.125}


class FakeGateway(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        if self.headers.get("Authorization") != "Bearer fake-local-only":
            status, body = 401, {}
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        try:
            self.wfile.write(json.dumps(body).encode())
        except OSError:
            pass

    def do_GET(self):
        self.reply(200 if self.path == "/v1/models" else 404,
                   {"data": [{"id": m} for m in ("other", "trae/abc", *reversed(PREFERRED), "workbuddy/x")]})

    def do_POST(self):
        s = self.server
        s.posts.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
        s.arrived.set()
        s.release.wait(3)
        if s.status:
            self.reply(s.status, {"choices": [{"message": {"role": "assistant", "content": ANSWER}}],
                                  "usage": s.usage})


class TestLive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        g = self.g = ThreadingHTTPServer(("127.0.0.1", 0), FakeGateway)
        g.posts = []
        g.status = 200
        g.usage = USAGE
        g.arrived = threading.Event()
        g.release = threading.Event()
        g.release.set()
        threading.Thread(target=g.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(g.server_close)
        self.addCleanup(g.shutdown)
        self.provider = OpenAICompatibleProvider(enabled=True, mode="PAPER", api_key="fake-local-only",
            base_url=f"http://127.0.0.1:{g.server_port}/v1", timeout=2)
        self.manager = RunManager(self.root)
        self.addCleanup(self.manager.shutdown)
        self.addCleanup(g.release.set)
        self.rt = self.manager.open_paper(self.provider, "test")
        self.live = self.rt.live
        self.iid = self.rt.cfg.instruments[0].id
        self.req = dict(instrument_id=self.iid, prompt=PROMPT, budget_u=20000, max_price_ticks=100,
                        auto_buy=True, output_cap=64, confirm_live=True)

    def submit(self, key="k", **kwargs):
        return self.live.submit({**self.req, **kwargs}, "BUYER", key)

    def wait(self, task):
        for _ in range(300):
            result = self.live.status(task["task_id"], "BUYER")
            if result["state"] != "DISPATCHED":
                return result
            time.sleep(.01)
        self.fail("No receipt")

    def order(self, account="SELLER", **spec):
        r = self.rt.apply_command("PlaceOrder", dict(account_id=account, instrument_id=self.iid,
            side="SELL", type="LIMIT", tif="GTC", **spec), account, "trader")
        self.assertTrue(r["accepted"], r)

    def test_trade_freeze_receipt_privacy_idempotency_and_replay(self):
        g = self.g
        g.release.clear()
        m = self.live.market()
        self.assertEqual([i["model"] for i in m["models"]], [*PREFERRED, "trae/abc", "workbuddy/x"])
        self.assertTrue(self.iid.endswith(datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m")))
        self.assertEqual(m["models"][0]["position"]["free_ic"], 0)
        job = self.submit()
        self.assertTrue(g.arrived.wait(1))
        self.assertEqual(job["state"], "DISPATCHED")
        self.assertEqual(job["position"]["call_ic"], 1024 + len(PROMPT) + 256)
        with sqlite3.connect(self.rt.journal.db_path) as db:
            self.assertEqual(db.execute("SELECT state FROM outbox").fetchone()[0], "SENDING")
        self.assertEqual(self.submit()["task_id"], job["task_id"])
        with self.assertRaises(IdempotencyConflict):
            self.submit(prompt="changed")
        # The gateway is still blocked, and the writer refuses to sell held inventory.
        denied = self.rt.apply_command("PlaceOrder", dict(account_id="BUYER", instrument_id=self.iid,
            side="SELL", type="LIMIT", tif="GTC", client_order_id="concurrent",
            qty_lots=1, price_ticks=150), "BUYER", "trader")
        self.assertEqual(denied["code"], "NO_CREDIT")
        g.release.set()
        result = self.wait(job)
        self.assertEqual(g.posts, [("/v1/chat/completions", {"model": PREFERRED[0], "max_tokens": 64,
                        "stream": False, "messages": [{"role": "user", "content": PROMPT}]})])
        self.assertEqual(result["answer"], ANSWER)
        self.assertEqual(result["state"], "SETTLED")
        self.assertEqual(result["cost_u"], 20000)
        self.assertEqual(result["cash_free_u"], m["cash_free_u"] - 20000)
        self.assertEqual(result["upstream_credit"], .125)
        self.assertEqual(result["reservation"]["used_ic"], 74)
        self.assertEqual(result["reservation"]["charged_u"], 0)
        self.assertEqual(result["reservation"]["released_ic"], job["position"]["call_ic"] - 74)
        self.assertEqual(result["position"]["free_ic"], 1926)
        self.assertEqual(result["trades"][0]["seller_account_id"], "SELLER")
        self.assertTrue(json.loads(self.rt.engine.audit_summary_json())["ok"])
        self.assertTrue(verify_replay(self.rt.journal, "test", self.rt.engine.state_digest()).ok)
        self.manager.create_replay("test")
        self.manager.shutdown()
        self.live = self.manager.open_paper(self.provider, "test").live
        self.assertEqual(self.submit()["state"], "SETTLED")
        self.assertIsNone(self.submit()["answer"])
        self.assertEqual(len(g.posts), 1)
        for path in self.root.rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                for private in (PROMPT, ANSWER, "fake-local-only"):
                    self.assertFalse(private.encode() in data)

    def test_insufficient_and_owned_inventory(self):
        for i, changes in enumerate(({"budget_u": 19999}, {"auto_buy": False}, {"max_price_ticks": 99})):
            job = self.submit(str(i), **changes)
            self.assertEqual(job["state"], "FAILED")
            self.assertEqual(job["cost_u"], 0)
        self.assertEqual(self.g.posts, [])
        self.wait(self.submit())
        r = self.wait(self.submit("held", auto_buy=False, budget_u=1))
        self.assertEqual(r["cost_u"], 0)
        self.assertEqual(r["position"]["free_ic"], 1852)
        self.assertEqual(len(self.g.posts), 2)

    def test_partial_fill_self_trade_prevention(self):
        # Place one seller lot ahead of BUYER's own ask and expose STP on the next fill.
        self.wait(self.submit())
        self.order("BUYER", client_order_id="own", qty_lots=1, price_ticks=100)
        offer = next(o for o in self.rt.projection.orders.values()
                     if o["account_id"] == "SELLER" and o["instrument_id"] == self.iid)
        self.rt.apply_command("CancelOrder", {"account_id": "SELLER", "order_id": offer["order_id"]},
                              "SELLER", "trader")
        self.order(client_order_id="one", qty_lots=1, price_ticks=99)
        partial = self.submit("partial", output_cap=300)
        self.assertEqual(partial["state"], "FAILED")
        self.assertEqual(partial["reason"], "PARTIAL_FILL")
        self.assertEqual(partial["cost_u"], 9900)
        self.assertEqual(partial["position"]["free_ic"], 1926)
        self.assertEqual(len(self.g.posts), 1)

    def test_invalid_usage_overage_and_reconciliation(self):
        for i, usage in enumerate([None, {}, {"prompt_tokens": 0, "completion_tokens": 0},
                                  {**USAGE, "estimated": True}, {**USAGE, "completion_tokens": True},
                                  {**USAGE, "cached_tokens": 999}, {**USAGE, "total_tokens": 55},
                                  {"prompt_tokens": 1, "completion_tokens": 65},
                                  {"prompt_tokens": 99999, "completion_tokens": 2}]):
            self.g.usage = usage
            job = self.wait(self.submit(str(i)))
            self.assertEqual(job["state"], "PENDING_RECONCILIATION")
            self.assertEqual(job["position"]["call_ic"], job["estimate"]["required_ic"])
            self.assertEqual(self.rt.journal.load_outbox("test")[-1]["state"], "RECONCILE")
            for _ in range(2):
                fixed = self.live.reconcile(job["task_id"], {"confirmed": True, "used_ic": 10}, "op", f"r{i}")
                self.assertEqual(fixed["position"]["call_ic"], 0)
                self.assertEqual(fixed["position"]["used_ic"], (i + 1) * 10)
        self.assertTrue(verify_replay(self.rt.journal, "test").ok)

    def test_timeout_disconnect_and_rejection_no_retry(self):
        self.provider.timeout = .15
        self.g.release.clear()
        self.assertEqual(self.wait(self.submit())["state"], "PENDING_RECONCILIATION")
        self.g.release.set()
        for status in [0, 500, 302, 429]:
            self.g.status = status
            task = self.wait(self.submit(str(status)))
            self.assertEqual(task["state"], "RELEASED" if status == 429 else "PENDING_RECONCILIATION")
        self.assertEqual(len(self.g.posts), 5)

    def test_crash_after_dispatch_and_before_dispatch(self):
        with patch.object(self.live.pool, "submit"):
            first = self.submit()
        def fail_mark(stage):
            if stage == "before_command" and any(r["state"] == "RESERVED"
                                                  for r in self.rt.projection.reservations.values()):
                raise RuntimeError("simulated dispatch write failure")
        with patch.object(self.rt.journal, "fault_hook", fail_mark):
            with self.assertRaises(JournalWriteError):
                self.submit("other")
        self.assertEqual([x["state"] for x in self.rt.journal.load_outbox("test")], ["SENDING", "PENDING"])
        self.manager.shutdown()
        rt = self.manager.open_paper(self.provider, "test")
        self.live = rt.live
        self.assertEqual(self.submit()["task_id"], first["task_id"])
        self.assertEqual(self.submit()["state"], "PENDING_RECONCILIATION")
        self.assertEqual(self.submit("other")["state"], "RELEASED")
        self.assertEqual([x["state"] for x in rt.journal.load_outbox("test")], ["RECONCILE", "RELEASED"])
        self.assertEqual(self.g.posts, [])

    def test_failed_receipt_commit_preserves_held_inventory(self):
        self.g.release.clear()
        job = self.submit()
        def fail_once(stage):
            if stage == "mid_events":
                self.rt.journal.fault_hook = None
                raise RuntimeError("simulated receipt write failure")
        self.rt.journal.fault_hook = fail_once
        self.g.release.set()
        result = self.wait(job)
        self.assertEqual(result["state"], "PENDING_RECONCILIATION")
        self.assertEqual(result["position"]["call_ic"], job["estimate"]["required_ic"])
        self.assertEqual(self.rt.journal.load_outbox("test")[0]["state"], "RECONCILE")
        self.assertEqual(len(self.g.posts), 1)
        self.assertTrue(verify_replay(self.rt.journal, "test", self.rt.engine.state_digest()).ok)

    def test_expiry_during_generation(self):
        self.g.release.clear()
        job = self.submit()
        self.assertTrue(self.g.arrived.wait(1))
        with patch("time.time_ns", return_value=self.rt.cfg.expiry_ms * 1000000):
            self.g.release.set()
            result = self.wait(job)
        self.assertEqual(result["position"]["expired_ic"], 1926)
        self.assertEqual(result["position"]["free_ic"], 0)
        self.assertEqual(result["reservation"]["used_ic"], 74)
        self.assertEqual(result["reservation"]["released_ic"], 0)
        self.assertTrue(json.loads(self.rt.engine.audit_summary_json())["ok"])

    def test_generic_model_selection_and_non_paper_provider(self):
        self.provider.model_id = "other"
        self.assertEqual(self.provider.discover(), ["other"])
        self.provider.model_id = "missing"
        with self.assertRaises(ProviderDisabledError):
            self.provider.discover()
        self.provider.mode = "SIM"
        with self.assertRaises(ProviderDisabledError):
            self.provider.discover()
        self.assertEqual(self.g.posts, [])

    def test_smoke_requires_confirmation_and_sends_one_request(self):
        output = io.StringIO()
        with patch.dict(os.environ, {"CONFIRM_LIVE": "0"}, clear=True), \
                patch("tokenx.cli.OpenAICompatibleProvider.from_env", return_value=self.provider), \
                patch("tokenx.adapters.gateway.LOCAL", self.provider.base_url), \
                patch("tokenx.cli.RunManager", return_value=RunManager(self.root)), \
                redirect_stdout(output), redirect_stderr(output):
            self.assertEqual(main(["live-smoke"]), 2)
            self.assertEqual(self.g.posts, [])
            os.environ["CONFIRM_LIVE"] = "1"
            # Our fake returns a different answer. The CLI must not claim success or retry.
            self.assertEqual(main(["live-smoke"]), 1)
        self.assertEqual(len(self.g.posts), 1)
        self.assertEqual(self.g.posts[0][1], {"messages": [{"role": "user", "content": "只回复 TOKENX_OK"}],
                                             "stream": False, "max_tokens": 64, "model": PREFERRED[0]})
        self.assertNotIn(ANSWER, output.getvalue())

    def test_mode_gate_and_api_permissions(self):
        for mode in ["SIM", "REPLAY"]:
            with self.assertRaises(ProviderDisabledError):
                RunRuntime("no", self.rt.cfg, self.root / "no", mode=mode, live_provider=self.provider)
        sim = RunRuntime("offline", load_config("golden"), self.root / "offline")
        self.assertIsInstance(sim.provider, MockProvider)
        sim.close()
        srv = TokenXServer(port=0, initial_scenario="paper_live", storage_root=self.root,
                           live_provider=self.provider, paper_run_id="api")
        srv.start_background()
        self.addCleanup(srv.stop)
        def request(auth, path, data=None):
            c = http.client.HTTPConnection("127.0.0.1", srv.actual_port, timeout=3)
            headers = {"Authorization": "Bearer " + auth, "Idempotency-Key": "api-k"}
            c.request("POST" if data is not None else "GET", "/api/v1/runs/api/" + path,
                      None if data is None else json.dumps(data), headers)
            response = c.getresponse()
            body = json.loads(response.read())
            c.close()
            return response.status, body
        buyer = srv.auth.get_credential_by_role("trader")
        op = srv.auth.get_credential_by_role("operator")
        for token in [srv.auth.register_trader_credential("SELLER"), srv.auth.get_credential_by_role("observer")]:
            self.assertEqual(request(token, "live")[0], 403)
            self.assertEqual(request(token, "live/calls", self.req)[0], 403)
        self.assertEqual(request(op, "control", {"action": "STEP"})[0], 403)
        self.assertEqual(request(buyer, "live/calls", {**self.req, "confirm_live": False})[0], 403)
        self.assertEqual(request(buyer, "live/calls", {**self.req, "base_url": "arbitrary"})[0], 422)
        self.assertEqual(len(self.g.posts), 0)
        status, job = request(buyer, "live/calls", self.req)
        self.assertEqual(status, 202)
        path = "live/calls/" + job["task_id"]
        srv.run_manager.active_run.live.shutdown()
        self.assertEqual(request(buyer, path)[1]["answer"], ANSWER)
        self.assertIsNone(request(op, path)[1]["answer"])
        self.assertEqual(request(buyer, path + "/reconcile", {"confirmed": True, "used_ic": 0})[0], 403)
        self.assertEqual(request(buyer, "live/calls", {**self.req, "prompt": "different"})[0], 409)
        self.assertEqual(len(self.g.posts), 1)
