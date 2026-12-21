"""Core C++20 unit tests, Python binding contract, golden.jsonl, and T01-T12 + T25."""
from __future__ import annotations

import hashlib
import json
import unittest
from pathlib import Path

from tokenx import _core, _core_tests
from tokenx.config import FIXTURES_DIR, MAX_SAFE_INT, load_config
from tokenx.schemas.models import ValidationError, validate_run_id

START_MS = 1796054400000
EXPIRY_MS = 1798732800000


def make_env(cmd_seq: int, ts_ms: int, kind: str, payload: dict, actor_id: str = "system",
             actor_role: str = "internal", run_id: str = "test-01") -> dict:
    return {
        "cmd_seq": cmd_seq,
        "ts_ms": ts_ms,
        "run_id": run_id,
        "command_id": f"cmd-{cmd_seq}",
        "actor_id": actor_id,
        "actor_role": actor_role,
        "kind": kind,
        "payload": payload,
    }


def make_engine(market_mode: str = "CLOB_ONLY", run_id: str = "test-01",
                instruments=None) -> tuple:
    eng = _core.Engine()
    insts = instruments or [
        {"id": "FAST-202612", "model": "fast-v1", "start_ms": START_MS, "expiry_ms": EXPIRY_MS, "ref_ticks": 100}
    ]
    res = eng.apply(
        make_env(
            1,
            START_MS,
            "InitRun",
            {
                "market_mode": market_mode,
                "lot_ic": 1000,
                "tick_size_u": 100,
                "fee_bps": 0,
                "instruments": insts,
            },
            run_id=run_id,
        )
    )
    assert res["accepted"], res
    return eng, 1


class TestCoreUnit(unittest.TestCase):
    def test_cpp_native_suite(self):
        self.assertTrue(_core_tests.run_all())

    def test_t01_fixed_point_and_sha256_parity(self):
        self.assertEqual(_core.notional_u(98, 3, 100), 29400)
        self.assertEqual([_core.metered_ic(0, c, 0) for c in (0, 1, 9, 10, 11)], [0, 1, 1, 1, 2])
        self.assertEqual(_core.metered_ic(500, 1000, 100), 1000)
        for sample in ("", "abc", "TokenX-202612", "x" * 1000):
            self.assertEqual(_core.sha256_hex(sample), hashlib.sha256(sample.encode()).hexdigest())

    def test_golden_jsonl_exact(self):
        eng, seq = make_engine("CLOB_ONLY", run_id="golden-01")
        cid_to_oid = {}
        trades = []
        with open(FIXTURES_DIR / "golden.jsonl", "r", encoding="utf-8") as f:
            for line in f:
                op = json.loads(line)
                seq += 1
                if op["op"] == "fund":
                    res = eng.apply(
                        make_env(
                            seq,
                            START_MS,
                            "IssueQuota",
                            {
                                "account_id": op["account_id"],
                                "role": "trader",
                                "cash_u": op["cash_u"],
                                "instrument_id": op["instrument_id"],
                                "qty_ic": op["qty_ic"],
                            },
                            run_id="golden-01",
                        )
                    )
                    self.assertTrue(res["accepted"], res)
                elif op["op"] == "place":
                    res = eng.apply(
                        make_env(
                            seq,
                            op["at_ms"],
                            "PlaceOrder",
                            {
                                "account_id": op["account_id"],
                                "client_order_id": op["client_order_id"],
                                "instrument_id": op["instrument_id"],
                                "side": op["side"],
                                "type": op["type"],
                                "tif": op["tif"],
                                "post_only": False,
                                "price_ticks": op["price_ticks"],
                                "qty_lots": op["qty_lots"],
                            },
                            actor_id=op["account_id"],
                            actor_role="trader",
                            run_id="golden-01",
                        )
                    )
                    self.assertTrue(res["accepted"], res)
                    rj = json.loads(res["result_json"])
                    cid_to_oid[(op["account_id"], op["client_order_id"])] = rj["order_id"]
                    for ev in res["events"]:
                        if ev["kind"] == "TradeExecuted":
                            p = json.loads(ev["payload_json"])
                            trades.append({"px_ticks": p["px_ticks"], "qty_lots": p["qty_lots"], "turnover_u": p["turnover_u"]})
                elif op["op"] == "cancel":
                    oid = cid_to_oid[(op["account_id"], op["client_order_id"])]
                    res = eng.apply(
                        make_env(
                            seq,
                            op["at_ms"],
                            "CancelOrder",
                            {"account_id": op["account_id"], "order_id": oid, "reason": "USER_CANCEL"},
                            actor_id=op["account_id"],
                            actor_role="trader",
                            run_id="golden-01",
                        )
                    )
                    self.assertTrue(res["accepted"], res)

        expected = json.loads((FIXTURES_DIR / "golden.expected.json").read_text(encoding="utf-8"))
        self.assertEqual(len(trades), expected["trade_count"])
        self.assertEqual(sum(t["turnover_u"] for t in trades), expected["turnover_u"])
        self.assertEqual([{"px_ticks": t["px_ticks"], "qty_lots": t["qty_lots"]} for t in trades], expected["trades"])

        for acct_id, exp_bal in expected["accounts"].items():
            bal = json.loads(eng.account_balances_json(acct_id))
            self.assertEqual(bal["cash_free_u"], exp_bal["cash_free_u"])
            self.assertEqual(bal["positions"]["FAST-202612"]["free_ic"], exp_bal["free_ic"])

        c1_order = json.loads(eng.order_json(cid_to_oid[("C", "c1")]))
        for k, v in expected["c1"].items():
            self.assertEqual(c1_order[k], v)

        audit = json.loads(eng.audit_summary_json())
        self.assertTrue(audit["ok"])
        self.assertEqual(audit["open_orders"], expected["open_orders"])
        self.assertEqual(audit["total_frozen_u"], expected["total_frozen_u"])
        self.assertEqual(audit["total_frozen_ic"], expected["total_frozen_ic"])

    def test_t11_sell_vs_reserve_race_both_orders(self):
        # T11: 10000 IC simultaneously competing for Sell 8 lots (8000 IC) and Reserve 3000 IC
        for sell_first in (True, False):
            eng, seq = make_engine("CLOB_ONLY", run_id=f"race-{int(sell_first)}")
            t = START_MS + 1000
            seq += 1
            eng.apply(
                make_env(
                    seq,
                    t,
                    "IssueQuota",
                    {"account_id": "U", "cash_u": 0, "instrument_id": "FAST-202612", "qty_ic": 10000},
                    run_id=eng.run_id(),
                )
            )
            seq += 1
            eng.apply(
                make_env(
                    seq,
                    t,
                    "CreateTask",
                    {
                        "task_id": "tk-race",
                        "client_task_id": "ctk-race",
                        "account_id": "U",
                        "target_count": 1,
                        "budget_u": 10000,
                        "deadline_ms": EXPIRY_MS,
                        "allowed_instruments": ["FAST-202612"],
                    },
                    actor_id="U",
                    actor_role="trader",
                    run_id=eng.run_id(),
                )
            )

            sell_cmd = (
                "PlaceOrder",
                {
                    "account_id": "U",
                    "client_order_id": "s1",
                    "instrument_id": "FAST-202612",
                    "side": "SELL",
                    "type": "LIMIT",
                    "tif": "GTC",
                    "post_only": False,
                    "price_ticks": 95,
                    "qty_lots": 8,
                },
                "U",
                "trader",
            )
            res_cmd = (
                "ReserveCall",
                {
                    "reservation_id": "r1",
                    "account_id": "U",
                    "task_id": "tk-race",
                    "item_id": "item-1",
                    "attempt": 1,
                    "source": "INTERNAL",
                    "instrument_id": "FAST-202612",
                    "endpoint_id": "mock-fast",
                    "quote_id": "q1",
                    "reserved_ic": 3000,
                    "reserved_u": 0,
                    "input_upper": 3000,
                    "output_cap": 0,
                    "expires_at_ms": EXPIRY_MS,
                },
                "system",
                "internal",
            )
            pair = (sell_cmd, res_cmd) if sell_first else (res_cmd, sell_cmd)
            seq += 1
            r1 = eng.apply(make_env(seq, t + 10, pair[0][0], pair[0][1], pair[0][2], pair[0][3], eng.run_id()))
            seq += 1
            r2 = eng.apply(make_env(seq, t + 10, pair[1][0], pair[1][1], pair[1][2], pair[1][3], eng.run_id()))
            self.assertTrue(r1["accepted"])
            self.assertFalse(r2["accepted"])
            self.assertEqual(r2["code"], "NO_CREDIT")
            bal = json.loads(eng.account_balances_json("U"))["positions"]["FAST-202612"]
            self.assertEqual(bal["free_ic"] + bal["order_ic"] + bal["call_ic"], 10000)
            self.assertIsNone(eng.check_invariants())

    def test_t09_fba_empty_and_no_cross_and_side_switch_after_cancel(self):
        eng, seq = make_engine("HYBRID", run_id="fba-t09")
        t = START_MS + 1000
        for aid, cash, ic in (("A", 0, 5000), ("B", 50000, 5000)):
            seq += 1
            eng.apply(make_env(seq, t, "IssueQuota", {"account_id": aid, "cash_u": cash, "instrument_id": "FAST-202612", "qty_ic": ic}, run_id="fba-t09"))
        seq += 1
        eng.apply(make_env(seq, t + 1, "OpenAuction", {"instrument_id": "FAST-202612", "auction_id": "fba-1"}, run_id="fba-t09"))
        # Non-crossing: B bids 80, A asks 90
        seq += 1
        rb = eng.apply(make_env(seq, t + 2, "PlaceOrder", {"account_id": "B", "client_order_id": "b1", "instrument_id": "FAST-202612", "side": "BUY", "type": "LIMIT", "tif": "BATCH", "price_ticks": 80, "qty_lots": 2}, "B", "trader", "fba-t09"))
        self.assertTrue(rb["accepted"])
        # B cannot place SELL while BUY active
        seq += 1
        rb_opp = eng.apply(make_env(seq, t + 3, "PlaceOrder", {"account_id": "B", "client_order_id": "b-s", "instrument_id": "FAST-202612", "side": "SELL", "type": "LIMIT", "tif": "BATCH", "price_ticks": 90, "qty_lots": 1}, "B", "trader", "fba-t09"))
        self.assertFalse(rb_opp["accepted"])
        self.assertEqual(rb_opp["code"], "BATCH_SIDE_CONFLICT")
        # After cancelling BUY, B CAN switch to SELL
        oid_b1 = json.loads(rb["result_json"])["order_id"]
        seq += 1
        self.assertTrue(eng.apply(make_env(seq, t + 4, "CancelOrder", {"account_id": "B", "order_id": oid_b1}, "B", "trader", "fba-t09"))["accepted"])
        seq += 1
        rb_s = eng.apply(make_env(seq, t + 5, "PlaceOrder", {"account_id": "B", "client_order_id": "b-s2", "instrument_id": "FAST-202612", "side": "SELL", "type": "LIMIT", "tif": "BATCH", "price_ticks": 90, "qty_lots": 1}, "B", "trader", "fba-t09"))
        self.assertTrue(rb_s["accepted"])
        # Clear single-sided auction -> px_ticks is null, qty_lots == 0, all holds released
        seq += 1
        clr = eng.apply(make_env(seq, t + 6, "ClearAuction", {"instrument_id": "FAST-202612", "auction_id": "fba-1", "next_phase": "CLOB"}, run_id="fba-t09"))
        self.assertTrue(clr["accepted"])
        cj = json.loads(clr["result_json"])
        self.assertIsNone(cj["px_ticks"])
        self.assertEqual(cj["qty_lots"], 0)
        audit = json.loads(eng.audit_summary_json())
        self.assertEqual(audit["total_frozen_u"], 0)
        self.assertEqual(audit["total_frozen_ic"], 0)

    def test_t25_security_bounds_and_authz(self):
        eng, seq = make_engine("CLOB_ONLY", run_id="sec-25")
        t = START_MS + 1000
        for aid in ("A", "B"):
            seq += 1
            eng.apply(make_env(seq, t, "IssueQuota", {"account_id": aid, "cash_u": 100000, "instrument_id": "FAST-202612", "qty_ic": 5000}, run_id="sec-25"))
        seq += 1
        ra = eng.apply(make_env(seq, t + 1, "PlaceOrder", {"account_id": "A", "client_order_id": "a1", "instrument_id": "FAST-202612", "side": "SELL", "type": "LIMIT", "tif": "GTC", "price_ticks": 95, "qty_lots": 1}, "A", "trader", "sec-25"))
        oid = json.loads(ra["result_json"])["order_id"]
        # Unauthorized cancel by B
        seq += 1
        r_forb = eng.apply(make_env(seq, t + 2, "CancelOrder", {"account_id": "A", "order_id": oid}, "B", "trader", "sec-25"))
        self.assertFalse(r_forb["accepted"])
        self.assertEqual(r_forb["code"], "FORBIDDEN")
        # Huge int overflow
        seq += 1
        r_ov = eng.apply(make_env(seq, t + 3, "PlaceOrder", {"account_id": "B", "client_order_id": "b-ov", "instrument_id": "FAST-202612", "side": "BUY", "type": "LIMIT", "tif": "GTC", "price_ticks": MAX_SAFE_INT + 100, "qty_lots": 1}, "B", "trader", "sec-25"))
        self.assertFalse(r_ov["accepted"])
        self.assertEqual(r_ov["code"], "NUMERIC_OVERFLOW")
        # Negative price
        seq += 1
        r_neg = eng.apply(make_env(seq, t + 4, "PlaceOrder", {"account_id": "B", "client_order_id": "b-neg", "instrument_id": "FAST-202612", "side": "BUY", "type": "LIMIT", "tif": "GTC", "price_ticks": -5, "qty_lots": 1}, "B", "trader", "sec-25"))
        self.assertFalse(r_neg["accepted"])
        self.assertEqual(r_neg["code"], "BAD_TICK")
        # Illegal run_id path traversal rejected
        with self.assertRaises(ValidationError):
            validate_run_id("../etc/passwd")


if __name__ == "__main__":
    unittest.main()
