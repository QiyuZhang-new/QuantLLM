"""T23 OpenRouter normalizer + TPI 70 ticks / 120.0000 + stale/missing/overrides & T24 LocalProvider disabled + over-usage reconciliation."""
from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from tokenx.adapters.openrouter import (
    OpenRouterNormalizer,
    TpiCalculator,
    load_offline_openrouter_fixture,
)
from tokenx.adapters.provider import LocalProvider, ProviderDisabledError
from tokenx.config import load_config
from tokenx.execution.meter import EndpointSpec
from tokenx.runtime.sequencer import RunRuntime


class TestQuotesTpiAndLocalProvider(unittest.TestCase):
    def test_t23_openrouter_fixture_tpi_and_ref_ticks(self):
        fx = load_offline_openrouter_fixture()
        norm = OpenRouterNormalizer(source_kind="fixture")
        calc = TpiCalculator("tpi-v1", ["acme/fast-v1", "acme/pro-v1"], fx_virtual_yuan_per_usd=Decimal("7"))

        # Batch 0: base snapshot
        b0 = fx["batches"][0]
        res0 = norm.ingest_batch(b0)
        obs0 = res0["observed_at_ms"]
        # Check exclusions: duplicate, missing price, unsupported overrides all caught!
        reasons = {e["reason"] for e in res0["exclusions"]}
        self.assertIn("DUPLICATE_ENDPOINT", reasons)
        self.assertIn("MISSING_OR_INVALID_PRICE", reasons)
        self.assertIn("UNSUPPORTED_OVERRIDES", reasons)

        # §9.4 exact regression 1: fast-v1 (1 USD/M in, 4 USD/M out) -> 7000 micro-USD, F=7 -> 70 ticks!
        self.assertEqual(calc.mapped_ref_ticks("acme/fast-v1", obs0, norm.all_quotes()), 70)

        # Set base: fast=7000, pro=14000 -> base basket = 10500
        calc.set_base_from_quotes(obs0, norm.all_quotes())
        idx0 = calc.compute_all_indices(obs0, norm.all_quotes())
        self.assertEqual(idx0["values"]["TPI-ALL"], "100.0000")

        # Batch 1: pro-v1 rises to 18200 micro-USD -> basket=(7000+18200)/2=12600 -> TPI-ALL = 120.0000 exact (§9.4)!
        b1 = fx["batches"][1]
        res1 = norm.ingest_batch(b1)
        obs1 = res1["observed_at_ms"]
        idx1 = calc.compute_all_indices(obs1, norm.all_quotes())
        self.assertEqual(idx1["values"]["TPI-ALL"], "120.0000")

        # Batch 2: fast-v1 gets HTTP 429 (preserves old quote!), pro-v1 gets HTTP 200 empty list (removes endpoints!)
        b2 = fx["batches"][2]
        norm.ingest_batch(b2)
        obs2 = int(b2["observed_at_ms"])
        # Because pro-v1 has no valid provider now, TPI-ALL MUST be None (missing component), while fast-v1 remains 70 ticks!
        self.assertEqual(calc.mapped_ref_ticks("acme/fast-v1", obs2, norm.all_quotes()), 70)
        self.assertIsNone(calc.mapped_ref_ticks("acme/pro-v1", obs2, norm.all_quotes()))
        idx2 = calc.compute_all_indices(obs2, norm.all_quotes())
        self.assertIsNone(idx2["values"]["TPI-ALL"])

        # Batch 3: stale check (> 900s after last valid observation) -> stale=True and ref_ticks becomes None!
        obs3 = int(fx["batches"][3]["observed_at_ms"])
        self.assertIsNone(calc.mapped_ref_ticks("acme/fast-v1", obs3, norm.all_quotes()))
        for q in norm.all_quotes():
            self.assertTrue(q.is_stale(obs3))

    def test_t24_local_provider_disabled_and_over_usage_reconcile(self):
        # 1. LocalProvider disabled -> strictly zero outbound calls!
        lp = LocalProvider(enabled=False)
        ep = EndpointSpec(endpoint_id="local-1", model="fast-v1", source="EXTERNAL")
        with self.assertRaises(ProviderDisabledError):
            lp.estimate({"input_tokens": 100, "output_cap": 50}, ep)
        with self.assertRaises(ProviderDisabledError):
            lp.build_receipt({}, "res-1", ep)
        self.assertEqual(lp.outbound_calls, 0)

        # 2. Over-usage receipt -> frozen in PENDING_RECONCILIATION, ReconciliationNeeded emitted; duplicate receipt idempotent!
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config("golden")
            rt = RunRuntime("t24-rec", cfg, Path(tmp) / "t24-rec")
            rt.apply_command(
                "CreateTask",
                {"task_id": "tk-24", "client_task_id": "tk-24", "account_id": "A", "target_count": 2,
                 "budget_u": 10000, "deadline_ms": cfg.expiry_ms, "allowed_instruments": ["FAST-202612"]},
                "A", "trader", idem_key="t24-tk"
            )
            # Item 1: Reserve 1000 IC, dispatch, then receive OVER-USAGE (1500 IC) -> stays frozen in call_ic!
            rt.apply_command(
                "ReserveCall",
                {"reservation_id": "res-over", "account_id": "A", "task_id": "tk-24", "item_id": "i1", "attempt": 1,
                 "source": "INTERNAL", "instrument_id": "FAST-202612", "endpoint_id": "internal:FAST-202612",
                 "quote_id": "q1", "reserved_ic": 1000, "reserved_u": 0, "input_upper": 600, "output_cap": 100,
                 "expires_at_ms": cfg.expiry_ms},
                "system", "internal", idem_key="t24-r1"
            )
            rt.apply_command("MarkDispatched", {"reservation_id": "res-over", "endpoint_id": "internal:FAST-202612"}, "system", "internal", idem_key="t24-d1")
            r_over = rt.apply_command(
                "SettleCall",
                {"reservation_id": "res-over", "receipt_id": "rcpt-over", "endpoint_id": "internal:FAST-202612",
                 "attempt": 1, "total_input": 1200, "cached_input": 0, "output_tokens": 100, "actual_u": 0},
                "system", "internal", idem_key="t24-s1"
            )
            self.assertFalse(r_over["accepted"])
            self.assertEqual(r_over["code"], "OVER_USAGE_RECONCILE")
            self.assertEqual(json.loads(rt.engine.reservation_json("res-over"))["state"], "PENDING_RECONCILIATION")
            self.assertEqual(json.loads(rt.engine.account_balances_json("A"))["positions"]["FAST-202612"]["call_ic"], 1000)

            # Item 2: Normal settle + duplicate receipt -> settled at most once!
            rt.apply_command(
                "ReserveCall",
                {"reservation_id": "res-ok", "account_id": "A", "task_id": "tk-24", "item_id": "i2", "attempt": 1,
                 "source": "INTERNAL", "instrument_id": "FAST-202612", "endpoint_id": "internal:FAST-202612",
                 "quote_id": "q1", "reserved_ic": 1000, "reserved_u": 0, "input_upper": 600, "output_cap": 100,
                 "expires_at_ms": cfg.expiry_ms},
                "system", "internal", idem_key="t24-r2"
            )
            rt.apply_command("MarkDispatched", {"reservation_id": "res-ok", "endpoint_id": "internal:FAST-202612"}, "system", "internal", idem_key="t24-d2")
            s_ok = rt.apply_command(
                "SettleCall",
                {"reservation_id": "res-ok", "receipt_id": "rcpt-ok", "endpoint_id": "internal:FAST-202612",
                 "attempt": 1, "total_input": 600, "cached_input": 0, "output_tokens": 100, "actual_u": 0},
                "system", "internal", idem_key="t24-s2"
            )
            self.assertTrue(s_ok["accepted"])
            s_dup = rt.apply_command(
                "SettleCall",
                {"reservation_id": "res-ok", "receipt_id": "rcpt-ok", "endpoint_id": "internal:FAST-202612",
                 "attempt": 1, "total_input": 600, "cached_input": 0, "output_tokens": 100, "actual_u": 0},
                "system", "internal", idem_key="t24-s2-dup"
            )
            self.assertTrue(s_dup["accepted"])
            self.assertEqual(s_dup["code"], "IDEMPOTENT_REPLAY")
            self.assertEqual(json.loads(rt.engine.account_balances_json("A"))["positions"]["FAST-202612"]["used_ic"], 1000)
            rt.close()


if __name__ == "__main__":
    unittest.main()
