"""T18 OHLC/VWAP bars, T20 smoke_market full lifecycle & replay, T21 market100 determinism & exact totals, T26 MM edge cases."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tokenx.config import load_config
from tokenx.data.projections import BarAggregator, bar_bucket_start_ms
from tokenx.runtime.replay import verify_replay
from tokenx.runtime.sequencer import RunRuntime
from tokenx.strategies.agents import MarketMakerStrategy
from tokenx.strategies.base import Level, View

TZ = ZoneInfo("Asia/Shanghai")


class TestSimulationAndMarket(unittest.TestCase):
    def test_t18_bars_ohlc_vwap_dedup_and_shanghai_day_boundary(self):
        agg = BarAggregator("Asia/Shanghai")
        t0 = int(round(datetime(2026, 12, 1, 10, 0, 5, tzinfo=TZ).timestamp() * 1000))
        # §9.2 exact example: (98, 2), (105, 1), (99, 3) -> OHLC 98/105/98/99, 6 lots, 59800 u, VWAP 99.6667
        agg.apply_trade("FAST-202612", "t-1", t0, 98, 2, 19600)
        agg.apply_trade("FAST-202612", "t-2", t0 + 1000, 105, 1, 10500)
        agg.apply_trade("FAST-202612", "t-3", t0 + 2000, 99, 3, 29700)
        # Re-applying duplicate trade MUST NOT double-count!
        agg.apply_trade("FAST-202612", "t-2", t0 + 1000, 105, 1, 10500)

        # Next bucket trade
        t_next = t0 + 60_000
        agg.apply_trade("FAST-202612", "t-4", t_next, 101, 1, 10100)

        bars_1m = agg.get_bars("FAST-202612", "1m")
        self.assertEqual(len(bars_1m), 2)
        b0 = bars_1m[0]
        self.assertEqual((b0["open"], b0["high"], b0["low"], b0["close"]), (98, 105, 98, 99))
        self.assertEqual(b0["volume_lots"], 6)
        self.assertEqual(b0["turnover_u"], 59800)
        self.assertEqual(b0["vwap_ticks"], "99.6667")

        # Empty time window returns [] (no synthetic bars!)
        self.assertEqual(agg.get_bars("FAST-202612", "1m", from_ms=t0 + 600_000, to_ms=t0 + 900_000), [])

        # Shanghai midnight boundary check: 23:59:59 vs 00:00:00 next day fall in different 1d buckets!
        t_before_mid = int(round(datetime(2026, 12, 1, 23, 59, 59, tzinfo=TZ).timestamp() * 1000))
        t_after_mid = int(round(datetime(2026, 12, 2, 0, 0, 0, tzinfo=TZ).timestamp() * 1000))
        self.assertNotEqual(bar_bucket_start_ms(t_before_mid, "1d"), bar_bucket_start_ms(t_after_mid, "1d"))

    def test_t20_smoke_market_exact_balances_expiry_and_replay(self):
        """Exact §8.6 smoke_market scenario verification."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config("smoke_market")
            rt = RunRuntime("smoke-42", cfg, Path(tmp) / "smoke-42")
            day0 = datetime(2026, 12, 1, 0, 0, 0, tzinfo=TZ)
            t_0900 = int(round(day0.replace(hour=9, minute=0, second=0).timestamp() * 1000))
            t_0905 = int(round(day0.replace(hour=9, minute=5, second=0).timestamp() * 1000))

            # 1. After 09:00 FBA clearing: clears 5 lots @90 -> C paid 27000, D paid 18000
            rt.seek_forward(t_0900)
            self.assertEqual(json.loads(rt.engine.account_balances_json("C"))["cash_free_u"], 73_000)
            self.assertEqual(json.loads(rt.engine.account_balances_json("D"))["cash_free_u"], 82_000)

            # 2. After 09:01 CLOB trade (2 lots @92 = 18400 u) and 09:02 consumption (1000 IC):
            #    A=27000, B=36400, C=54600, D=82000; C=4000 IC, D=2000 IC, frozen=0!
            rt.seek_forward(t_0905)
            self.assertEqual(json.loads(rt.engine.account_balances_json("A"))["cash_free_u"], 27_000)
            self.assertEqual(json.loads(rt.engine.account_balances_json("B"))["cash_free_u"], 36_400)
            self.assertEqual(json.loads(rt.engine.account_balances_json("C"))["cash_free_u"], 54_600)
            self.assertEqual(json.loads(rt.engine.account_balances_json("D"))["cash_free_u"], 82_000)
            self.assertEqual(json.loads(rt.engine.account_balances_json("C"))["positions"]["FAST-202612"]["free_ic"], 4000)
            self.assertEqual(json.loads(rt.engine.account_balances_json("D"))["positions"]["FAST-202612"]["free_ic"], 2000)
            audit_mid = json.loads(rt.engine.audit_summary_json())
            self.assertEqual(audit_mid["total_frozen_u"], 0)
            self.assertEqual(audit_mid["total_frozen_ic"], 0)

            # 3. Advance to expiry T -> used_ic=1000, expired_ic=6000, total cash=200000!
            rt.run_until_expiry()
            audit_end = json.loads(rt.engine.audit_summary_json())
            self.assertTrue(audit_end["ok"])
            self.assertEqual(audit_end["accounts_cash_u"], 200_000)
            self.assertEqual(audit_end["instruments"]["FAST-202612"]["used_ic"], 1000)
            self.assertEqual(audit_end["instruments"]["FAST-202612"]["expired_ic"], 6000)
            final_digest = rt.engine.state_digest()

            # 4. Full verification replay produces bit-for-bit identical events & digest!
            diff = verify_replay(rt.journal, "smoke-42", expected_digest=final_digest)
            self.assertTrue(diff.ok, diff)
            self.assertEqual(diff.final_digest, final_digest)
            rt.close()

    def test_t21_market100_exact_totals_and_determinism(self):
        """T21: market100 initial 7,690,000 IC/instrument & 2,000,000,000 u cash; deterministic across two runs."""
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config("market100", seed=42)
            # Run 1 (first 3 days + expiry to keep unit test fast, while also verifying exact full-month totals!)
            rt1 = RunRuntime("m100-run1", cfg, Path(tmp) / "run1", days_override=2)
            audit0 = json.loads(rt1.engine.audit_summary_json())
            self.assertTrue(audit0["ok"])
            self.assertEqual(audit0["initial_cash_u"], 2_000_000_000)
            self.assertEqual(audit0["instruments"]["FAST-202612"]["issued_ic"], 7_690_000)
            self.assertEqual(audit0["instruments"]["PRO-202612"]["issued_ic"], 7_690_000)

            # Verify quote change alone does NOT fabricate trades!
            trades_before = len(rt1.projection.get_trades("FAST-202612"))
            rt1.apply_command(
                "ApplyQuote",
                {"source": "test", "instrument_id": "FAST-202612", "ref_ticks": 85, "quote_id": "q-t"},
                "system", "internal", ts_ms=cfg.start_ms + 1000, idem_key="q-test-1"
            )
            self.assertEqual(len(rt1.projection.get_trades("FAST-202612")), trades_before)

            # Restore ref_ticks to 100 for deterministic run comparison
            rt1.close()

            # Two completely fresh deterministic runs with same seed=42 MUST yield identical state_digest!
            rt_a = RunRuntime("m100-det", cfg, Path(tmp) / "det-a", days_override=2)
            rt_a.run_until_expiry()
            dig_a = rt_a.engine.state_digest()
            trades_a = len(rt_a.projection.get_trades("FAST-202612")) + len(rt_a.projection.get_trades("PRO-202612"))
            audit_a = json.loads(rt_a.engine.audit_summary_json())
            self.assertTrue(audit_a["ok"])
            self.assertGreater(trades_a, 0, "market100 must produce genuine organic trades from strategies!")

            rt_b = RunRuntime("m100-det", cfg, Path(tmp) / "det-b", days_override=2)
            rt_b.set_speed(5000.0)
            rt_b.run_until_expiry()
            dig_b = rt_b.engine.state_digest()

            self.assertEqual(dig_a, dig_b, "Same seed & run_id must produce identical core state_digest!")
            diff = verify_replay(rt_a.journal, "m100-det", expected_digest=dig_a)
            self.assertTrue(diff.ok, diff)
            rt_a.close()
            rt_b.close()

    def test_t26_market_maker_edge_cases(self):
        mm = MarketMakerStrategy("M00", "FAST-202612")
        exp = 1798732800000

        # 1. Missing reference -> cancels open orders and pauses
        v_noref = View(
            ts_ms=exp - 10_000_000, asof_seq=10, account_id="M00", instrument_id="FAST-202612",
            phase="CLOB", expiry_ms=exp, cash_free_u=1_000_000, free_ic=20_000, order_ic=0,
            ref_ticks=None, bids=(), asks=(), open_orders=({"order_id": "o-1"},),
        )
        ints = mm.on_event(v_noref, {})
        self.assertEqual(len(ints), 1)
        self.assertEqual(ints[0].action, "CANCEL")
        self.assertEqual(ints[0].reason_code, "MM_NO_VALID_REF")

        # 2. Last hour (rem_ms = 30 min): MUST NOT buy, only sells!
        v_near = View(
            ts_ms=exp - 1_800_000, asof_seq=11, account_id="M00", instrument_id="FAST-202612",
            phase="CLOB", expiry_ms=exp, cash_free_u=1_000_000, free_ic=10_000, order_ic=0,
            ref_ticks=100, bids=(Level(90, 5),), asks=(Level(98, 5),), open_orders=(),
        )
        ints_near = mm.on_event(v_near, {})
        self.assertTrue(all(i.side != "BUY" for i in ints_near if i.action == "PLACE"))
        self.assertTrue(any(i.side == "SELL" for i in ints_near if i.action == "PLACE"))

        # 3. Last 10 min (rem_ms = 5 min): unwinds via IOC at best_bid!
        v_10m = View(
            ts_ms=exp - 300_000, asof_seq=12, account_id="M00", instrument_id="FAST-202612",
            phase="CLOB", expiry_ms=exp, cash_free_u=1_000_000, free_ic=10_000, order_ic=0,
            ref_ticks=100, bids=(Level(85, 5),), asks=(), open_orders=(),
        )
        ints_10m = mm.on_event(v_10m, {})
        self.assertEqual(len(ints_10m), 1)
        self.assertEqual(ints_10m[0].tif, "IOC")
        self.assertEqual(ints_10m[0].price_ticks, 85)

        # 4. Zero cash & empty book -> only legal ask, never overdraws cash!
        v_nocash = View(
            ts_ms=exp - 5 * 86_400_000, asof_seq=13, account_id="M00", instrument_id="FAST-202612",
            phase="CLOB", expiry_ms=exp, cash_free_u=0, free_ic=5_000, order_ic=0,
            ref_ticks=100, bids=(), asks=(), open_orders=(),
        )
        ints_nc = mm.on_event(v_nocash, {})
        self.assertTrue(all(i.side == "SELL" for i in ints_nc if i.action == "PLACE"))


if __name__ == "__main__":
    unittest.main()
