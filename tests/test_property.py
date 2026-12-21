"""§13.2 Property-based tests: independent naive sequential-scan reference book + exhaustive FBA verifier."""
from __future__ import annotations

import json
import random
import unittest
from typing import Dict, List, Optional, Tuple

from tokenx import _core

START_MS = 1796054400000
EXPIRY_MS = 1798732800000


class NaiveOrder:
    def __init__(self, oid: str, acct: str, side: str, tif: str, px: int, qty: int, seq: int):
        self.oid = oid
        self.acct = acct
        self.side = side
        self.tif = tif
        self.px = px
        self.qty = qty
        self.filled = 0
        self.cancelled = 0
        self.leaves = qty
        self.seq = seq
        self.active = True


class NaiveReferenceExchange:
    """Completely independent linear-scan CLOB + brute-force FBA reference implementation."""

    def __init__(self, accounts: List[str], init_cash: int, init_ic: int):
        self.cash_free = {a: init_cash for a in accounts}
        self.cash_order = {a: 0 for a in accounts}
        self.ic_free = {a: init_ic for a in accounts}
        self.ic_order = {a: 0 for a in accounts}
        self.orders: List[NaiveOrder] = []
        self.by_id: Dict[str, NaiveOrder] = {}
        self.next_oid = 1
        self.phase = "CLOB"
        self.last_trade_px: Optional[int] = None
        self.ref_px = 100
        self.anchor = 100

    def place_clob(self, acct: str, side: str, tif: str, post_only: bool, px: int, qty: int) -> Tuple[bool, str, List[Tuple[int, int]], Optional[str]]:
        if post_only and tif != "GTC":
            return False, "BAD_TIF", [], None
        active = [o for o in self.orders if o.active]
        opp_side = "SELL" if side == "BUY" else "BUY"
        opp = [o for o in active if o.side == opp_side]
        if side == "BUY":
            opp.sort(key=lambda o: (o.px, o.seq))
        else:
            opp.sort(key=lambda o: (-o.px, o.seq))

        if post_only and opp:
            best_opp = opp[0].px
            if (side == "BUY" and px >= best_opp) or (side == "SELL" and px <= best_opp):
                return False, "POST_ONLY_CROSS", [], None

        hold_u = px * qty * 100 if side == "BUY" else 0
        hold_ic = qty * 1000 if side == "SELL" else 0
        if side == "BUY" and self.cash_free[acct] < hold_u:
            return False, "NO_CASH", [], None
        if side == "SELL" and self.ic_free[acct] < hold_ic:
            return False, "NO_CREDIT", [], None

        # Simulate fills without mutating yet (for FOK rollback)
        sim_leaves = qty
        sim_fills: List[Tuple[NaiveOrder, int, int]] = []
        hit_stp = False
        for r in opp:
            if sim_leaves == 0:
                break
            if (side == "BUY" and r.px > px) or (side == "SELL" and r.px < px):
                break
            if r.acct == acct:
                hit_stp = True
                break
            f = min(r.leaves, sim_leaves)
            sim_fills.append((r, r.px, f))
            sim_leaves -= f

        if tif == "FOK" and sim_leaves > 0:
            return False, "FOK_UNFILLED", [], None

        # Commit hold
        if side == "BUY":
            self.cash_free[acct] -= hold_u
            self.cash_order[acct] += hold_u
        else:
            self.ic_free[acct] -= hold_ic
            self.ic_order[acct] += hold_ic

        oid = f"o-{self.next_oid:08d}"
        self.next_oid += 1
        inc = NaiveOrder(oid, acct, side, tif, px, qty, self.next_oid)

        trades_out: List[Tuple[int, int]] = []
        for r, fill_px, f in sim_fills:
            buyer = acct if side == "BUY" else r.acct
            seller = r.acct if side == "BUY" else acct
            b_lim = px if side == "BUY" else r.px
            held = b_lim * f * 100
            paid = fill_px * f * 100
            self.cash_order[buyer] -= held
            self.cash_free[buyer] += held - paid
            self.cash_free[seller] += paid
            self.ic_order[seller] -= f * 1000
            self.ic_free[buyer] += f * 1000
            r.filled += f
            r.leaves -= f
            if r.leaves == 0:
                r.active = False
            inc.filled += f
            inc.leaves -= f
            self.last_trade_px = fill_px
            trades_out.append((fill_px, f))

        if inc.leaves == 0:
            inc.active = False
        elif tif == "GTC" and not hit_stp:
            inc.active = True
        else:
            rem = inc.leaves
            if side == "BUY":
                rel = px * rem * 100
                self.cash_order[acct] -= rel
                self.cash_free[acct] += rel
            else:
                rel = rem * 1000
                self.ic_order[acct] -= rel
                self.ic_free[acct] += rel
            inc.cancelled = rem
            inc.leaves = 0
            inc.active = False

        self.orders.append(inc)
        self.by_id[oid] = inc
        return True, "OK", trades_out, oid

    def cancel(self, acct: str, oid: str) -> bool:
        o = self.by_id.get(oid)
        if not o or not o.active or o.acct != acct:
            return False
        rem = o.leaves
        if o.side == "BUY":
            rel = o.px * rem * 100
            self.cash_order[acct] -= rel
            self.cash_free[acct] += rel
        else:
            rel = rem * 1000
            self.ic_order[acct] -= rel
            self.ic_free[acct] += rel
        o.cancelled += rem
        o.leaves = 0
        o.active = False
        return True


def brute_force_fba_clearing(buys: List[Tuple[int, int]], sells: List[Tuple[int, int]], anchor: int) -> Tuple[Optional[int], int, int]:
    """Exhaustive candidate price check over every distinct limit price."""
    cands = sorted(set([p for p, _ in buys] + [p for p, _ in sells]))
    best_key = None
    best_res = (None, 0, abs(sum(q for _, q in buys) - sum(q for _, q in sells)))
    for p in cands:
        d = sum(q for bp, q in buys if bp >= p)
        s = sum(q for sp, q in sells if sp <= p)
        v = min(d, s)
        imb = abs(d - s)
        if v > 0:
            key = (-v, imb, abs(p - anchor), p)
            if best_key is None or key < best_key:
                best_key = key
                best_res = (p, v, imb)
    return best_res


class TestPropertyVerification(unittest.TestCase):
    def test_ten_seeds_500_mixed_clob_commands_vs_naive(self):
        accounts = ["U0", "U1", "U2", "U3", "U4"]
        init_cash = 500_000
        init_ic = 20_000

        for seed in range(10):
            rng = random.Random(1000 + seed)
            eng = _core.Engine()
            seq = 1
            res = eng.apply({
                "cmd_seq": seq,
                "ts_ms": START_MS,
                "run_id": f"prop-{seed}",
                "command_id": "cmd-1",
                "actor_id": "sys",
                "actor_role": "internal",
                "kind": "InitRun",
                "payload": {
                    "market_mode": "CLOB_ONLY",
                    "lot_ic": 1000,
                    "tick_size_u": 100,
                    "fee_bps": 0,
                    "risk": {"max_commands_per_second": 0, "max_open_orders_per_account": 500, "max_qty_lots": 50},
                    "instruments": [{"id": "FAST-202612", "model": "fast-v1", "start_ms": START_MS, "expiry_ms": EXPIRY_MS, "ref_ticks": 100}],
                },
            })
            self.assertTrue(res["accepted"])
            for a in accounts:
                seq += 1
                eng.apply({
                    "cmd_seq": seq,
                    "ts_ms": START_MS,
                    "run_id": f"prop-{seed}",
                    "command_id": f"cmd-{seq}",
                    "actor_id": "sys",
                    "actor_role": "internal",
                    "kind": "IssueQuota",
                    "payload": {"account_id": a, "cash_u": init_cash, "instrument_id": "FAST-202612", "qty_ic": init_ic},
                })

            ref = NaiveReferenceExchange(accounts, init_cash, init_ic)
            live_oids: List[Tuple[str, str]] = []

            for step in range(520):
                seq += 1
                ts = START_MS + 1000 + step
                roll = rng.random()
                if roll < 0.25 and live_oids:
                    idx = rng.randrange(len(live_oids))
                    acct, oid = live_oids.pop(idx)
                    r_eng = eng.apply({
                        "cmd_seq": seq,
                        "ts_ms": ts,
                        "run_id": f"prop-{seed}",
                        "command_id": f"cmd-{seq}",
                        "actor_id": acct,
                        "actor_role": "trader",
                        "kind": "CancelOrder",
                        "payload": {"account_id": acct, "order_id": oid, "reason": "USER_CANCEL"},
                    })
                    r_ref = ref.cancel(acct, oid)
                    self.assertEqual(r_eng["accepted"], r_ref, f"seed={seed} step={step} cancel mismatch")
                else:
                    acct = rng.choice(accounts)
                    side = rng.choice(["BUY", "SELL"])
                    tif = rng.choices(["GTC", "IOC", "FOK"], weights=[60, 25, 15])[0]
                    post_only = (tif == "GTC") and (rng.random() < 0.15)
                    px = rng.randint(92, 108)
                    qty = rng.randint(1, 5)
                    r_eng = eng.apply({
                        "cmd_seq": seq,
                        "ts_ms": ts,
                        "run_id": f"prop-{seed}",
                        "command_id": f"cmd-{seq}",
                        "actor_id": acct,
                        "actor_role": "trader",
                        "kind": "PlaceOrder",
                        "payload": {
                            "account_id": acct,
                            "client_order_id": f"co-{step}",
                            "instrument_id": "FAST-202612",
                            "side": side,
                            "type": "LIMIT",
                            "tif": tif,
                            "post_only": post_only,
                            "price_ticks": px,
                            "qty_lots": qty,
                        },
                    })
                    ok_ref, code_ref, trades_ref, oid_ref = ref.place_clob(acct, side, tif, post_only, px, qty)
                    self.assertEqual(r_eng["accepted"], ok_ref, f"seed={seed} step={step} accept mismatch: eng={r_eng['code']} ref={code_ref}")
                    if ok_ref:
                        trades_eng = [
                            (json.loads(e["payload_json"])["px_ticks"], json.loads(e["payload_json"])["qty_lots"])
                            for e in r_eng["events"]
                            if e["kind"] == "TradeExecuted"
                        ]
                        self.assertEqual(trades_eng, trades_ref, f"seed={seed} step={step} trade mismatch")
                        rj = json.loads(r_eng["result_json"])
                        self.assertEqual(rj["order_id"], oid_ref)
                        if rj["leaves_lots"] > 0:
                            live_oids.append((acct, oid_ref))

            # Compare EVERY account balance & book level after 520 commands!
            for a in accounts:
                bal = json.loads(eng.account_balances_json(a))
                self.assertEqual(bal["cash_free_u"], ref.cash_free[a], f"seed={seed} {a} cash_free mismatch")
                self.assertEqual(bal["cash_order_u"], ref.cash_order[a], f"seed={seed} {a} cash_order mismatch")
                pos = bal["positions"]["FAST-202612"]
                self.assertEqual(pos["free_ic"], ref.ic_free[a], f"seed={seed} {a} free_ic mismatch")
                self.assertEqual(pos["order_ic"], ref.ic_order[a], f"seed={seed} {a} order_ic mismatch")

            self.assertIsNone(eng.check_invariants())

    def test_exhaustive_fba_clearing_price_and_volume_property(self):
        rng = random.Random(202612)
        for trial in range(40):
            eng = _core.Engine()
            seq = 1
            eng.apply({
                "cmd_seq": seq,
                "ts_ms": START_MS,
                "run_id": f"fba-{trial}",
                "command_id": "cmd-1",
                "actor_id": "sys",
                "actor_role": "internal",
                "kind": "InitRun",
                "payload": {
                    "market_mode": "HYBRID",
                    "risk": {"max_commands_per_second": 0},
                    "instruments": [{"id": "FAST-202612", "model": "fast-v1", "start_ms": START_MS, "expiry_ms": EXPIRY_MS, "ref_ticks": 100}],
                },
            })
            anchor = rng.randint(90, 110)
            seq += 1
            eng.apply({
                "cmd_seq": seq, "ts_ms": START_MS + 1, "run_id": f"fba-{trial}",
                "command_id": f"cmd-{seq}", "actor_id": "sys", "actor_role": "internal",
                "kind": "OpenAuction", "payload": {"instrument_id": "FAST-202612", "auction_id": "a1", "anchor_override_ticks": anchor},
            })
            n_buyers = rng.randint(1, 6)
            n_sellers = rng.randint(1, 6)
            buys: List[Tuple[int, int]] = []
            sells: List[Tuple[int, int]] = []
            for i in range(n_buyers):
                aid = f"B{i}"
                seq += 1
                eng.apply({"cmd_seq": seq, "ts_ms": START_MS + 2, "run_id": f"fba-{trial}", "command_id": f"cmd-{seq}", "actor_id": "sys", "actor_role": "internal", "kind": "IssueQuota", "payload": {"account_id": aid, "cash_u": 10_000_000, "instrument_id": "FAST-202612", "qty_ic": 0}})
                for k in range(rng.randint(1, 3)):
                    px, qty = rng.randint(85, 115), rng.randint(1, 7)
                    buys.append((px, qty))
                    seq += 1
                    r = eng.apply({"cmd_seq": seq, "ts_ms": START_MS + 3, "run_id": f"fba-{trial}", "command_id": f"cmd-{seq}", "actor_id": aid, "actor_role": "trader", "kind": "PlaceOrder", "payload": {"account_id": aid, "client_order_id": f"b-{i}-{k}", "instrument_id": "FAST-202612", "side": "BUY", "type": "LIMIT", "tif": "BATCH", "price_ticks": px, "qty_lots": qty}})
                    self.assertTrue(r["accepted"])
            for i in range(n_sellers):
                aid = f"S{i}"
                seq += 1
                eng.apply({"cmd_seq": seq, "ts_ms": START_MS + 2, "run_id": f"fba-{trial}", "command_id": f"cmd-{seq}", "actor_id": "sys", "actor_role": "internal", "kind": "IssueQuota", "payload": {"account_id": aid, "cash_u": 0, "instrument_id": "FAST-202612", "qty_ic": 100_000}})
                for k in range(rng.randint(1, 3)):
                    px, qty = rng.randint(85, 115), rng.randint(1, 7)
                    sells.append((px, qty))
                    seq += 1
                    r = eng.apply({"cmd_seq": seq, "ts_ms": START_MS + 3, "run_id": f"fba-{trial}", "command_id": f"cmd-{seq}", "actor_id": aid, "actor_role": "trader", "kind": "PlaceOrder", "payload": {"account_id": aid, "client_order_id": f"s-{i}-{k}", "instrument_id": "FAST-202612", "side": "SELL", "type": "LIMIT", "tif": "BATCH", "price_ticks": px, "qty_lots": qty}})
                    self.assertTrue(r["accepted"])

            exp_px, exp_qty, exp_imb = brute_force_fba_clearing(buys, sells, anchor)
            seq += 1
            clr = eng.apply({"cmd_seq": seq, "ts_ms": START_MS + 10, "run_id": f"fba-{trial}", "command_id": f"cmd-{seq}", "actor_id": "sys", "actor_role": "internal", "kind": "ClearAuction", "payload": {"instrument_id": "FAST-202612", "auction_id": "a1", "next_phase": "CLOB"}})
            self.assertTrue(clr["accepted"])
            rj = json.loads(clr["result_json"])
            self.assertEqual(rj["px_ticks"], exp_px, f"trial={trial} px mismatch")
            self.assertEqual(rj["qty_lots"], exp_qty, f"trial={trial} qty mismatch")
            self.assertEqual(rj["imbalance_lots"], exp_imb, f"trial={trial} imb mismatch")
            # All holds must be 0 after clearing
            audit = json.loads(eng.audit_summary_json())
            self.assertTrue(audit["ok"])
            self.assertEqual(audit["total_frozen_u"], 0)
            self.assertEqual(audit["total_frozen_ic"], 0)


if __name__ == "__main__":
    unittest.main()
