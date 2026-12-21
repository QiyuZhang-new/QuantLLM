"""T10 calendar boundary priority, T15 idempotency/queued, T16 fault injection & outbox, T17 replay & corrupt snapshot fallback."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from tokenx.config import load_config
from tokenx.runtime.clock import PRIO_EXPIRY, PRIO_PHASE, PRIO_TASK_DEADLINE
from tokenx.runtime.replay import recover_engine_from_journal, verify_replay
from tokenx.runtime.sequencer import RunRuntime
from tokenx.storage.journal import EventJournal, IdempotencyConflict, JournalWriteError

TZ = ZoneInfo("Asia/Shanghai")


class TestJournalAndRecovery(unittest.TestCase):
    def test_t10_calendar_and_deadline_coincident_with_clearing_and_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config("golden", market_mode="HYBRID")
            rt = RunRuntime("t10-cal", cfg, Path(tmp) / "t10-cal")
            day0 = datetime(2026, 12, 1, 0, 0, 0, tzinfo=TZ)
            t_0854 = int(round(day0.replace(hour=8, minute=54, second=0).timestamp() * 1000))
            t_0855 = int(round(day0.replace(hour=8, minute=55, second=0).timestamp() * 1000))
            t_0856 = int(round(day0.replace(hour=8, minute=56, second=0).timestamp() * 1000))
            t_0900 = int(round(day0.replace(hour=9, minute=0, second=0).timestamp() * 1000))

            # Advance to 08:54 (CLOB), place a GTC order by A
            rt.seek_forward(t_0854)
            r_gtc = rt.apply_command(
                "PlaceOrder",
                {"account_id": "A", "client_order_id": "a-gtc", "instrument_id": "FAST-202612",
                 "side": "SELL", "type": "LIMIT", "tif": "GTC", "post_only": False, "price_ticks": 95, "qty_lots": 2},
                "A", "trader", ts_ms=t_0854, idem_key="k1"
            )
            self.assertTrue(r_gtc["accepted"])
            oid_gtc = r_gtc["result"]["order_id"]

            # Advance to 08:55 -> OpenAuction MUST cancel GTC with PHASE_CHANGE & enter FBA!
            rt.seek_forward(t_0855)
            o_after = json.loads(rt.engine.order_json(oid_gtc))
            self.assertEqual(o_after["status"], "CANCELLED")
            self.assertEqual(o_after["last_reason"], "PHASE_CHANGE")
            self.assertEqual(rt.projection.instruments["FAST-202612"]["phase"], "FBA")

            # At 08:56 create a task with deadline == EXACTLY 09:00:00 (coincident with ClearAuction!)
            rt.seek_forward(t_0856)
            st, r_tk = rt.submit_external_command(
                "CreateTask",
                {
                    "client_task_id": "tk-0900",
                    "account_id": "C",
                    "kind": "CODE_EVAL",
                    "workload_id": "task-mix-4",
                    "target_count": 1,
                    "budget_u": 20000,
                    "deadline_ms": t_0900,
                    "allowed_instruments": ["FAST-202612"],
                    "allowed_external_models": [],
                    "quality_min_bps": 7000,
                    "allow_external": False,
                    "allow_switch": False,
                    "max_parallel": 1,
                    "policy": "DEADLINE",
                    "max_child_lots": 2,
                    "slippage_bps": 200,
                    "auto_sell_surplus": False,
                },
                "C", "trader", "tk-k1", "fp-tk1", extra_meta={"scripted_mode": True}
            )
            self.assertEqual(st, 201)
            tk_id = r_tk["result"]["task_id"]

            # Submit matching BATCH orders: A sells 2@90, C's task buys 2@95
            rt.apply_command(
                "PlaceOrder",
                {"account_id": "A", "client_order_id": "a-fba", "instrument_id": "FAST-202612",
                 "side": "SELL", "type": "LIMIT", "tif": "BATCH", "post_only": False, "price_ticks": 90, "qty_lots": 2},
                "A", "trader", ts_ms=t_0856 + 1, idem_key="k2"
            )
            r_cb = rt.apply_command(
                "PlaceOrder",
                {"account_id": "C", "client_order_id": "c-fba", "instrument_id": "FAST-202612",
                 "side": "BUY", "type": "LIMIT", "tif": "BATCH", "post_only": False, "price_ticks": 95, "qty_lots": 2,
                 "task_id": tk_id, "plan_version": 1},
                "system", "internal", ts_ms=t_0856 + 2, idem_key="k3"
            )
            self.assertTrue(r_cb["accepted"])

            # Advance to 09:00 -> Priority 10 TaskDeadline MUST cancel C's BATCH order BEFORE Priority 11 ClearAuction!
            rt.seek_forward(t_0900)
            self.assertEqual(len(rt.projection.get_trades("FAST-202612")), 0, "Expired task must NOT participate in 09:00 clearing")
            self.assertEqual(rt.projection.instruments["FAST-202612"]["phase"], "CLOB")

            # Also verify expiry overrides clearing at exact expiry_ms in FBA_ONLY mode!
            cfg_fba = load_config("golden", market_mode="FBA_ONLY")
            rt2 = RunRuntime("t10-fba", cfg_fba, Path(tmp) / "t10-fba")
            rt2.seek_forward(cfg_fba.expiry_ms - 1000)
            rt2.apply_command(
                "PlaceOrder",
                {"account_id": "A", "client_order_id": "a-exp", "instrument_id": "FAST-202612",
                 "side": "SELL", "type": "LIMIT", "tif": "BATCH", "post_only": False, "price_ticks": 90, "qty_lots": 2},
                "A", "trader", ts_ms=cfg_fba.expiry_ms - 1000, idem_key="e1"
            )
            rt2.apply_command(
                "PlaceOrder",
                {"account_id": "C", "client_order_id": "c-exp", "instrument_id": "FAST-202612",
                 "side": "BUY", "type": "LIMIT", "tif": "BATCH", "post_only": False, "price_ticks": 95, "qty_lots": 2},
                "C", "trader", ts_ms=cfg_fba.expiry_ms - 999, idem_key="e2"
            )
            rt2.seek_forward(cfg_fba.expiry_ms)
            self.assertEqual(len(rt2.projection.get_trades("FAST-202612")), 0, "Expiry at T must cancel without trading")
            self.assertEqual(rt2.projection.instruments["FAST-202612"]["phase"], "EXPIRED")
            rt.close()
            rt2.close()

    def test_t15_idempotency_queued_conflict_and_replay(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config("golden")
            rt = RunRuntime("t15-idem", cfg, Path(tmp) / "t15-idem")
            rt.paused = True
            p1 = {"account_id": "A", "client_order_id": "a1", "instrument_id": "FAST-202612",
                  "side": "SELL", "type": "LIMIT", "tif": "GTC", "post_only": False, "price_ticks": 96, "qty_lots": 2}
            # Submit while paused -> 202 QUEUED
            st1, body1 = rt.submit_external_command("PlaceOrder", p1, "A", "trader", "key-1", "fp-1", queue_if_paused=True)
            self.assertEqual(st1, 202)
            cid = body1["command_id"]
            self.assertEqual(rt.get_command_status(command_id=cid)["status"], "QUEUED")

            # Retry with same key & fingerprint while queued -> same 202 & command_id
            st2, body2 = rt.submit_external_command("PlaceOrder", p1, "A", "trader", "key-1", "fp-1", queue_if_paused=True)
            self.assertEqual(st2, 202)
            self.assertEqual(body2["command_id"], cid)

            # Different fingerprint with same key -> IdempotencyConflict (409)!
            with self.assertRaises(IdempotencyConflict):
                rt.submit_external_command("PlaceOrder", dict(p1, qty_lots=1), "A", "trader", "key-1", "fp-DIFF", queue_if_paused=True)

            # Step executes queued command -> COMMITTED
            rt.step_one()
            st_after = rt.get_command_status(actor_id="A", idem_key="key-1")
            self.assertEqual(st_after["status"], "COMMITTED")
            oid = st_after["reply"]["result"]["order_id"]

            # Re-submitting same key & fp after commit returns identical original result without creating second order
            st3, body3 = rt.submit_external_command("PlaceOrder", p1, "A", "trader", "key-1", "fp-1", queue_if_paused=False)
            self.assertEqual(st3, 200)
            self.assertEqual(body3["result"]["order_id"], oid)

            # Different fingerprint after commit -> IdempotencyConflict!
            with self.assertRaises(IdempotencyConflict):
                rt.submit_external_command("PlaceOrder", dict(p1, qty_lots=1), "A", "trader", "key-1", "fp-DIFF", queue_if_paused=False)
            rt.close()

    def test_t16_fault_injection_before_and_mid_commit_and_outbox(self):
        for stage in ("before_command", "mid_events"):
            with tempfile.TemporaryDirectory() as tmp:
                cfg = load_config("golden")
                rt = RunRuntime(f"t16-{stage}", cfg, Path(tmp) / f"t16-{stage}")
                dig_before = rt.engine.state_digest()
                seq_before = rt.engine.last_seq()

                def fail_once(st: str) -> None:
                    if st == stage:
                        raise RuntimeError(f"Injected disk fault at {stage}")

                rt.journal.fault_hook = fail_once
                with self.assertRaises(JournalWriteError):
                    rt.apply_command(
                        "PlaceOrder",
                        {"account_id": "A", "client_order_id": "a-fail", "instrument_id": "FAST-202612",
                         "side": "SELL", "type": "LIMIT", "tif": "GTC", "post_only": False, "price_ticks": 96, "qty_lots": 2},
                        "A", "trader", idem_key="fail-k1"
                    )
                # Engine MUST be recovered back to pre-fault state with zero leaked mutation!
                self.assertEqual(rt.engine.state_digest(), dig_before)
                self.assertEqual(rt.engine.last_seq(), seq_before)
                self.assertEqual(len(rt.projection.orders), 0)

                # Clear fault -> retrying with same idem_key now succeeds cleanly!
                rt.journal.fault_hook = None
                res = rt.apply_command(
                    "PlaceOrder",
                    {"account_id": "A", "client_order_id": "a-fail", "instrument_id": "FAST-202612",
                     "side": "SELL", "type": "LIMIT", "tif": "GTC", "post_only": False, "price_ticks": 96, "qty_lots": 2},
                    "A", "trader", idem_key="fail-k1"
                )
                self.assertTrue(res["accepted"])
                rt.close()

        # Verify outbox SENDING state persists on crash after MarkDispatched (T16!)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config("golden")
            rdir = Path(tmp) / "t16-outbox"
            rt = RunRuntime("t16-outbox", cfg, rdir)
            rt.apply_command(
                "CreateTask",
                {"task_id": "tk-ob", "client_task_id": "tk-ob", "account_id": "C", "target_count": 1,
                 "budget_u": 20000, "deadline_ms": cfg.expiry_ms, "allow_external": True,
                 "allowed_instruments": ["FAST-202612"], "allowed_external_models": ["mock-fast"]},
                "C", "trader", idem_key="ob-tk"
            )
            rt.apply_command(
                "ReserveCall",
                {"reservation_id": "res-ob-1", "account_id": "C", "task_id": "tk-ob", "item_id": "i1", "attempt": 1,
                 "source": "EXTERNAL", "instrument_id": None, "endpoint_id": "mock-fast", "quote_id": "q1",
                 "reserved_ic": 0, "reserved_u": 10000, "input_upper": 600, "output_cap": 100, "expires_at_ms": cfg.expiry_ms},
                "system", "internal", idem_key="ob-res"
            )
            rt.apply_command(
                "MarkDispatched",
                {"reservation_id": "res-ob-1", "endpoint_id": "mock-fast"},
                "system", "internal", idem_key="ob-disp"
            )
            rt.close()

            # Reopen journal after simulated crash: outbox has SENDING and cash_call_u stays frozen (10000 u)!
            j = EventJournal(rdir)
            sending = j.load_outbox("t16-outbox", states=("SENDING",))
            self.assertEqual(len(sending), 1)
            self.assertEqual(sending[0]["reservation_id"], "res-ob-1")
            eng_rec, _ = recover_engine_from_journal(j, "t16-outbox")
            bal_c = json.loads(eng_rec.account_balances_json("C"))
            self.assertEqual(bal_c["cash_call_u"], 10000)
            self.assertEqual(bal_c["cash_free_u"], 70000)
            j.close()

    def test_t17_replay_verify_snapshot_recovery_and_corrupt_snapshot_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = load_config("golden")
            rdir = Path(tmp) / "t17-rec"
            rt = RunRuntime("t17-rec", cfg, rdir)

            # Run commands with an intermediate valid snapshot, then more commands, then a corrupted latest snapshot!
            rt.apply_command(
                "PlaceOrder",
                {"account_id": "A", "client_order_id": "a1", "instrument_id": "FAST-202612",
                 "side": "SELL", "type": "LIMIT", "tif": "GTC", "post_only": False, "price_ticks": 96, "qty_lots": 2},
                "A", "trader", idem_key="r1"
            )
            rt.take_snapshot()
            rt.apply_command(
                "PlaceOrder",
                {"account_id": "B", "client_order_id": "b1", "instrument_id": "FAST-202612",
                 "side": "SELL", "type": "LIMIT", "tif": "GTC", "post_only": False, "price_ticks": 99, "qty_lots": 3},
                "B", "trader", idem_key="r2"
            )
            rt.apply_command(
                "PlaceOrder",
                {"account_id": "C", "client_order_id": "c1", "instrument_id": "FAST-202612",
                 "side": "BUY", "type": "LIMIT", "tif": "GTC", "post_only": False, "price_ticks": 100, "qty_lots": 6},
                "C", "trader", idem_key="r3"
            )
            bad_snap_path = rt.take_snapshot()
            expected_digest = rt.engine.state_digest()
            rt.close()

            # Corrupt the latest snapshot file on disk!
            bad_snap_path.write_text("{CORRUPT_JSON!!!", encoding="utf-8")

            j = EventJournal(rdir)
            # 1. Full genesis verification replay
            diff = verify_replay(j, "t17-rec", expected_digest=expected_digest)
            self.assertTrue(diff.ok, diff)
            self.assertEqual(diff.final_digest, expected_digest)

            # 2. Recovery falls back cleanly to earlier valid snapshot + tail replay -> identical digest!
            eng_rec, info = recover_engine_from_journal(j, "t17-rec")
            self.assertEqual(eng_rec.state_digest(), expected_digest)
            self.assertEqual(len(info["corrupted_snapshots"]), 1)
            self.assertIsNotNone(info["used_snapshot"])
            j.close()


if __name__ == "__main__":
    unittest.main()
