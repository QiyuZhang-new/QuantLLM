"""T13 task_mix exact 29000 vs 27999 budget accounting & T14 warm-cache switch, outage failover, TPM=0."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tokenx.config import load_config
from tokenx.execution.meter import EndpointSpec, RateTracker, compute_external_cost_u
from tokenx.execution.router import SmartRouter
from tokenx.runtime.sequencer import RunRuntime

TZ = ZoneInfo("Asia/Shanghai")


class TestTasksExecution(unittest.TestCase):
    def _run_task_mix(self, budget_u: int) -> dict:
        """Exact §7.6 task_mix verification (both 29,000 u and 27,999 u budgets)."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config("task_mix", market_mode="HYBRID")
            rt = RunRuntime(f"taskmix-{budget_u}", cfg, Path(tmp) / f"tm-{budget_u}")

            # Fund Buyer U: 100,000 u + 1,000 IC FAST; Seller S: 0 u + 2,000 IC FAST
            rt.apply_command("IssueQuota", {"account_id": "U", "cash_u": 100_000, "instrument_id": "FAST-202612", "qty_ic": 1000}, "system", "internal", idem_key="fund-u")
            rt.apply_command("IssueQuota", {"account_id": "S", "cash_u": 0, "instrument_id": "FAST-202612", "qty_ic": 2000}, "system", "internal", idem_key="fund-s")

            # Set mock-fast flat external price = 10,000 u per §7.6
            rt.shock_manager.base_endpoints["mock-fast"].flat_call_u = 10_000
            rt.shock_manager.effective_endpoints["mock-fast"].flat_call_u = 10_000
            rt.endpoints = dict(rt.shock_manager.effective_endpoints)

            day0 = datetime(2026, 12, 1, 0, 0, 0, tzinfo=TZ)
            t_0855 = int(round(day0.replace(hour=8, minute=55, second=0).timestamp() * 1000))
            t_0856 = int(round(day0.replace(hour=8, minute=56, second=0).timestamp() * 1000))
            t_0900 = int(round(day0.replace(hour=9, minute=0, second=0).timestamp() * 1000))
            t_0930 = int(round(day0.replace(hour=9, minute=30, second=0).timestamp() * 1000))

            # Advance to 08:55 (FBA open) and inject anchor_override=90 per §7.6 (without fake trade!)
            rt.seek_forward(t_0855 - 1)
            # Replace scheduled open auction with anchor_override=90
            rt.queue.cancel_timer("cal:open:20261201:FAST-202612")
            rt.apply_command("OpenAuction", {"instrument_id": "FAST-202612", "auction_id": "fba-tm", "anchor_override_ticks": 90}, "system", "internal", ts_ms=t_0855, idem_key="tm-open")
            rt.seek_forward(t_0856)

            # Create 4-item task with budget_u (29000 or 27999)
            st, r_tk = rt.submit_external_command(
                "CreateTask",
                {
                    "client_task_id": "tm-4",
                    "account_id": "U",
                    "kind": "CODE_EVAL",
                    "workload_id": "task-mix-4",
                    "target_count": 4,
                    "budget_u": budget_u,
                    "deadline_ms": t_0930,
                    "allowed_instruments": ["FAST-202612"],
                    "allowed_external_models": ["mock-fast"],
                    "quality_min_bps": 7000,
                    "allow_external": True,
                    "allow_switch": True,
                    "max_parallel": 2,
                    "policy": "DEADLINE",
                    "max_child_lots": 2,
                    "slippage_bps": 200,
                    "auto_sell_surplus": False,
                },
                "U", "trader", "tm-create", "fp-tm", extra_meta={"scripted_mode": True}
            )
            self.assertEqual(st, 201)
            tk_id = r_tk["result"]["task_id"]

            # 1. Item 1 uses owned 1,000 IC at 08:56!
            rt.seek_forward(t_0856 + 5000)
            bal1 = json.loads(rt.engine.account_balances_json("U"))
            t1 = json.loads(rt.engine.task_json(tk_id))
            self.assertEqual(bal1["cash_free_u"], 100_000)
            self.assertEqual(bal1["positions"]["FAST-202612"]["free_ic"], 0)
            self.assertEqual(t1["completed_count"], 1)

            # 2. Submit 2 lots @95 BATCH buy (task child) + Seller S 2 lots @90 BATCH sell
            r_buy = rt.apply_command(
                "PlaceOrder",
                {"account_id": "U", "client_order_id": "tm-buy-fba", "instrument_id": "FAST-202612",
                 "side": "BUY", "type": "LIMIT", "tif": "BATCH", "post_only": False, "price_ticks": 95, "qty_lots": 2,
                 "task_id": tk_id, "plan_version": 1},
                "system", "internal", ts_ms=t_0856 + 6000, idem_key="tm-buy"
            )
            self.assertTrue(r_buy["accepted"])
            self.assertEqual(json.loads(rt.engine.account_balances_json("U"))["cash_free_u"], 81_000)
            self.assertEqual(json.loads(rt.engine.task_json(tk_id))["committed_u"], 19_000)

            rt.apply_command(
                "PlaceOrder",
                {"account_id": "S", "client_order_id": "tm-sell-fba", "instrument_id": "FAST-202612",
                 "side": "SELL", "type": "LIMIT", "tif": "BATCH", "post_only": False, "price_ticks": 90, "qty_lots": 2},
                "S", "trader", ts_ms=t_0856 + 6001, idem_key="tm-sell"
            )

            # 3. 09:00 FBA clears 2 lots @90 -> refund 1000 u -> cash_free=82000, spent=18000, committed=0, free_ic=2000!
            rt.seek_forward(t_0900)
            bal2 = json.loads(rt.engine.account_balances_json("U"))
            t2 = json.loads(rt.engine.task_json(tk_id))
            self.assertEqual(bal2["cash_free_u"], 82_000)
            self.assertEqual(t2["spent_u"], 18_000)
            self.assertEqual(t2["committed_u"], 0)
            self.assertEqual(bal2["positions"]["FAST-202612"]["free_ic"], 2000)

            # 4. Items 2 & 3 consume the 2,000 IC; then item 4 tries external fallback (10,000 u)!
            # Disable scripted_mode after clearing so planner can finish item 4 via external fallback if budget allows!
            rt.task_mgr.tasks[tk_id].scripted_mode = False
            rt.seek_forward(t_0930 + 5000)

            bal_end = json.loads(rt.engine.account_balances_json("U"))
            t_end = json.loads(rt.engine.task_json(tk_id))
            audit = json.loads(rt.engine.audit_summary_json())
            rt.close()
            return {"bal": bal_end, "task": t_end, "audit": audit}

    def test_t13_task_mix_both_budgets(self):
        # Budget 29,000 u -> completes all 4 items, spent 28,000 u, remaining budget 1,000 u, 3,000 internal IC used, cash=72,000
        res_hi = self._run_task_mix(29_000)
        self.assertTrue(res_hi["audit"]["ok"])
        self.assertEqual(res_hi["task"]["completed_count"], 4)
        self.assertEqual(res_hi["task"]["state"], "COMPLETED")
        self.assertEqual(res_hi["task"]["spent_u"], 28_000)
        self.assertEqual(res_hi["task"]["committed_u"], 0)
        self.assertEqual(res_hi["bal"]["cash_free_u"], 72_000)
        self.assertEqual(res_hi["bal"]["positions"]["FAST-202612"]["used_ic"], 3000)

        # Budget 27,999 u -> completes 3 items, item 4 MUST NOT exceed budget -> PARTIAL, spent 18,000 u, cash=82,000!
        res_lo = self._run_task_mix(27_999)
        self.assertTrue(res_lo["audit"]["ok"])
        self.assertEqual(res_lo["task"]["completed_count"], 3)
        self.assertEqual(res_lo["task"]["state"], "PARTIAL")
        self.assertEqual(res_lo["task"]["spent_u"], 18_000)
        self.assertEqual(res_lo["task"]["committed_u"], 0)
        self.assertEqual(res_lo["bal"]["cash_free_u"], 82_000)
        self.assertEqual(res_lo["bal"]["positions"]["FAST-202612"]["used_ic"], 3000)

    def test_t14_warm_cache_switch_outage_and_tpm_zero(self):
        """Exact §7.4 warm-cache example: A cached=100k/Mtok cold=1M/Mtok, B cold=600k/Mtok, 10,000 input tokens."""
        ep_a = EndpointSpec(
            endpoint_id="ep-A", model="m-code", source="EXTERNAL",
            in_u_per_mtok=1_000_000, cached_u_per_mtok=100_000, out_u_per_mtok=1_000_000,
            quality_code_bps=9000, latency_ms=2000, rpm=60, tpm=120000, max_inflight=4, cache_ttl_ms=300_000,
        )
        ep_b = EndpointSpec(
            endpoint_id="ep-B", model="m-code", source="EXTERNAL",
            in_u_per_mtok=600_000, cached_u_per_mtok=600_000, out_u_per_mtok=1_000_000,
            quality_code_bps=9000, latency_ms=2000, rpm=60, tpm=120000, max_inflight=4, cache_ttl_ms=300_000,
        )
        router = SmartRouter(time_penalty_u_per_sec=0, quality_penalty_u_per_100bps=0, switch_penalty_u=0)
        rt_trk = RateTracker()
        t0 = 1_000_000
        router.mark_warm("U1", "sess-1", "m-code", "ep-A", "pfx-1", t0)
        task = {
            "account_id": "U1", "kind": "CODE_EVAL", "quality_min_bps": 8000,
            "deadline_ms": t0 + 1_000_000, "allow_external": True, "allow_switch": True,
            "max_parallel": 2, "allowed_instruments": [], "allowed_external_models": ["ep-A", "ep-B"],
            "session_id": "sess-1",
        }

        # 1. Warm cache active (t0 + 60s <= 300s TTL): A costs 1,000 u vs B 6,000 u -> KEEP_WARM_CACHE!
        d1 = router.select_route(
            t0 + 60_000, task, 1, 10_000, 0, "pfx-1", [ep_a, ep_b], {}, {}, {}, 100_000, 100_000, rt_trk, current_endpoint_id="ep-A"
        )
        self.assertEqual(d1.selected.endpoint_id, "ep-A")
        self.assertEqual(d1.selected.cash_cost_u, 1000)
        self.assertEqual(d1.reason_code, "KEEP_WARM_CACHE")

        # 2. After TTL expires (t0 + 301s): A cold costs 10,000 u vs B cold 6,000 u -> SWITCH_LOWER_COST to ep-B!
        d2 = router.select_route(
            t0 + 301_000, task, 1, 10_000, 0, "pfx-1", [ep_a, ep_b], {}, {}, {}, 100_000, 100_000, rt_trk, current_endpoint_id="ep-A"
        )
        self.assertEqual(d2.selected.endpoint_id, "ep-B")
        self.assertEqual(d2.selected.cash_cost_u, 6000)
        self.assertEqual(d2.reason_code, "SWITCH_LOWER_COST")

        # 3. Endpoint B outage -> failover back to ep-A with explicit ENDPOINT_UNHEALTHY rejection reason!
        ep_b.healthy = False
        d3 = router.select_route(
            t0 + 302_000, task, 1, 10_000, 0, "pfx-1", [ep_a, ep_b], {}, {}, {}, 100_000, 100_000, rt_trk, current_endpoint_id="ep-B"
        )
        self.assertEqual(d3.selected.endpoint_id, "ep-A")
        self.assertEqual(d3.reason_code, "SWITCH_FAILOVER")
        rej_b = next(c for c in d3.candidates if c.endpoint_id == "ep-B")
        self.assertEqual(rej_b.reject_reason, "ENDPOINT_UNHEALTHY")

        # 4. Endpoint A TPM drops to 0 -> NO_ELIGIBLE_ROUTE with explicit RATE_LIMIT_ZERO (no divide-by-zero!)
        ep_a.tpm = 0
        d4 = router.select_route(
            t0 + 303_000, task, 1, 10_000, 0, "pfx-1", [ep_a, ep_b], {}, {}, {}, 100_000, 100_000, rt_trk, current_endpoint_id="ep-A"
        )
        self.assertIsNone(d4.selected)
        self.assertEqual(d4.reason_code, "NO_ELIGIBLE_ROUTE")
        rej_a = next(c for c in d4.candidates if c.endpoint_id == "ep-A")
        self.assertEqual(rej_a.reject_reason, "RATE_LIMIT_ZERO")


if __name__ == "__main__":
    unittest.main()
