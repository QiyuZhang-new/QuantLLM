"""§13.3 Real measured performance benchmarks: C++20 Core 100k mixed ops, FBA 100/1k/10k, and E2E market100."""
from __future__ import annotations

import json
import os
import platform
import random
import resource
import sys
import tempfile
import time
from pathlib import Path

from tokenx import _core
from tokenx.config import load_config
from tokenx.runtime.replay import verify_replay
from tokenx.runtime.sequencer import RunRuntime

START_MS = 1796054400000
EXPIRY_MS = 1798732800000


def bench_core_100k() -> dict:
    """10,000 warmup + 100,000 mixed CLOB commands (50% GTC, 25% CANCEL, 20% IOC, 5% REPLACE)."""
    rng = random.Random(42)
    eng = _core.Engine()
    accts = [f"A{i:02d}" for i in range(20)]

    seq = 1
    eng.apply({
        "cmd_seq": seq, "ts_ms": START_MS, "run_id": "bench-core",
        "command_id": "c-1", "actor_id": "sys", "actor_role": "internal",
        "kind": "InitRun",
        "payload": {
            "market_mode": "CLOB_ONLY",
            "risk": {"max_commands_per_second": 0, "max_open_orders_per_account": 100000, "max_qty_lots": 100},
            "instruments": [{"id": "FAST-202612", "model": "fast-v1", "start_ms": START_MS, "expiry_ms": EXPIRY_MS, "ref_ticks": 100}],
        },
    })
    for a in accts:
        seq += 1
        eng.apply({
            "cmd_seq": seq, "ts_ms": START_MS, "run_id": "bench-core",
            "command_id": f"c-{seq}", "actor_id": "sys", "actor_role": "internal",
            "kind": "IssueQuota",
            "payload": {"account_id": a, "cash_u": 5_000_000_000, "instrument_id": "FAST-202612", "qty_ic": 50_000_000},
        })

    # Pre-generate 110,000 operations (10k warmup + 100k measured)
    t_gen0 = time.monotonic()
    total_ops = 110_000
    specs = []
    for i in range(total_ops):
        roll = rng.randrange(100)
        acct = accts[rng.randrange(len(accts))]
        side = "BUY" if rng.randrange(2) == 0 else "SELL"
        px = 95 + rng.randrange(11)
        qty = 1 + rng.randrange(5)
        if roll < 50:
            specs.append(("GTC", acct, side, px, qty, i))
        elif roll < 75:
            specs.append(("CANCEL", acct, side, px, qty, i))
        elif roll < 95:
            specs.append(("IOC", acct, side, px, qty, i))
        else:
            specs.append(("REPLACE", acct, side, px, qty, i))
    gen_sec = time.monotonic() - t_gen0

    live_by_acct = {a: [] for a in accts}
    accepted_cnt = 0
    rejected_cnt = 0
    trade_cnt = 0
    t_meas0 = 0.0

    for idx, (op, acct, side, px, qty, i) in enumerate(specs):
        if idx == 10_000:
            t_meas0 = time.monotonic()
            accepted_cnt = 0
            rejected_cnt = 0
            trade_cnt = 0
        seq += 1
        ts = START_MS + 1000 + idx
        if op == "CANCEL" and live_by_acct[acct]:
            oid = live_by_acct[acct].pop()
            env = {
                "cmd_seq": seq, "ts_ms": ts, "run_id": "bench-core", "command_id": f"c-{seq}",
                "actor_id": acct, "actor_role": "trader", "kind": "CancelOrder",
                "payload": {"account_id": acct, "order_id": oid, "reason": "BENCH_CXL"},
            }
        elif op == "REPLACE" and live_by_acct[acct]:
            oid = live_by_acct[acct].pop()
            env = {
                "cmd_seq": seq, "ts_ms": ts, "run_id": "bench-core", "command_id": f"c-{seq}",
                "actor_id": acct, "actor_role": "trader", "kind": "ReplaceOrder",
                "payload": {
                    "account_id": acct, "old_order_id": oid,
                    "new_order": {
                        "account_id": acct, "client_order_id": f"rep-{i}", "instrument_id": "FAST-202612",
                        "side": side, "type": "LIMIT", "tif": "GTC", "post_only": False,
                        "price_ticks": px, "qty_lots": qty,
                    },
                },
            }
        else:
            tif = "IOC" if op == "IOC" else "GTC"
            env = {
                "cmd_seq": seq, "ts_ms": ts, "run_id": "bench-core", "command_id": f"c-{seq}",
                "actor_id": acct, "actor_role": "trader", "kind": "PlaceOrder",
                "payload": {
                    "account_id": acct, "client_order_id": f"o-{i}", "instrument_id": "FAST-202612",
                    "side": side, "type": "LIMIT", "tif": tif, "post_only": False,
                    "price_ticks": px, "qty_lots": qty,
                },
            }

        res = eng.apply(env)
        if idx >= 10_000:
            if res["accepted"]:
                accepted_cnt += 1
                for ev in res["events"]:
                    if ev["kind"] == "TradeExecuted":
                        trade_cnt += 1
            else:
                rejected_cnt += 1
        if res["accepted"] and env["kind"] in ("PlaceOrder", "ReplaceOrder"):
            rj = json.loads(res["result_json"])
            if rj.get("leaves_lots", 0) > 0:
                live_by_acct[acct].append(rj["order_id"])

    meas_sec = time.monotonic() - t_meas0
    assert eng.check_invariants() is None
    return {
        "warmup_ops": 10_000,
        "measured_ops": 100_000,
        "workload_gen_sec": round(gen_sec, 4),
        "apply_sec": round(meas_sec, 4),
        "ops_per_sec": round(100_000 / meas_sec, 1),
        "accepted": accepted_cnt,
        "rejected": rejected_cnt,
        "invalid_ratio": round(rejected_cnt / 100_000, 4),
        "trades_executed": trade_cnt,
    }


def bench_fba_scaling() -> dict:
    results = {}
    for n_orders in (100, 1000, 10000):
        rng = random.Random(n_orders)
        eng = _core.Engine()
        seq = 1
        eng.apply({
            "cmd_seq": seq, "ts_ms": START_MS, "run_id": f"fba-{n_orders}",
            "command_id": "c-1", "actor_id": "sys", "actor_role": "internal",
            "kind": "InitRun",
            "payload": {
                "market_mode": "HYBRID",
                "risk": {"max_commands_per_second": 0, "max_open_orders_per_account": 20000, "max_qty_lots": 100},
                "instruments": [{"id": "FAST-202612", "model": "fast-v1", "start_ms": START_MS, "expiry_ms": EXPIRY_MS, "ref_ticks": 100}],
            },
        })
        seq += 1
        eng.apply({"cmd_seq": seq, "ts_ms": START_MS + 1, "run_id": f"fba-{n_orders}", "command_id": "c-2", "actor_id": "sys", "actor_role": "internal", "kind": "OpenAuction", "payload": {"instrument_id": "FAST-202612", "auction_id": "a1", "anchor_override_ticks": 100}})
        for aid, cash, ic in (("BUYER", 10_000_000_000, 0), ("SELLER", 0, 100_000_000)):
            seq += 1
            eng.apply({"cmd_seq": seq, "ts_ms": START_MS + 2, "run_id": f"fba-{n_orders}", "command_id": f"c-{seq}", "actor_id": "sys", "actor_role": "internal", "kind": "IssueQuota", "payload": {"account_id": aid, "cash_u": cash, "instrument_id": "FAST-202612", "qty_ic": ic}})
        for i in range(n_orders):
            is_buy = (i % 2 == 0)
            aid = "BUYER" if is_buy else "SELLER"
            seq += 1
            eng.apply({
                "cmd_seq": seq, "ts_ms": START_MS + 10 + i, "run_id": f"fba-{n_orders}", "command_id": f"c-{seq}",
                "actor_id": aid, "actor_role": "trader", "kind": "PlaceOrder",
                "payload": {
                    "account_id": aid, "client_order_id": f"f-{i}", "instrument_id": "FAST-202612",
                    "side": "BUY" if is_buy else "SELL", "type": "LIMIT", "tif": "BATCH", "post_only": False,
                    "price_ticks": 85 + rng.randrange(31), "qty_lots": 1 + rng.randrange(5),
                },
            })
        t0 = time.monotonic()
        seq += 1
        clr = eng.apply({
            "cmd_seq": seq, "ts_ms": START_MS + 50000, "run_id": f"fba-{n_orders}", "command_id": f"c-{seq}",
            "actor_id": "sys", "actor_role": "internal", "kind": "ClearAuction",
            "payload": {"instrument_id": "FAST-202612", "auction_id": "a1", "next_phase": "CLOB"},
        })
        clear_ms = (time.monotonic() - t0) * 1000.0
        rj = json.loads(clr["result_json"])
        results[str(n_orders)] = {
            "clear_ms": round(clear_ms, 3),
            "px_ticks": rj["px_ticks"],
            "qty_lots": rj["qty_lots"],
            "trade_count": rj["trade_count"],
        }
    return results


def bench_e2e_market100(days: int = 3) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        cfg = load_config("market100", seed=42)
        rdir = Path(tmp) / "m100-bench"
        t0 = time.monotonic()
        rt = RunRuntime("m100-bench", cfg, rdir, days_override=days)
        rt.run_until_expiry()
        run_sec = time.monotonic() - t0

        audit = json.loads(rt.engine.audit_summary_json())
        metrics = rt.projection.get_metrics()
        db_bytes = (rdir / "journal.sqlite").stat().st_size

        t_rep0 = time.monotonic()
        diff = verify_replay(rt.journal, "m100-bench", expected_digest=audit["state_digest"])
        rep_sec = time.monotonic() - t_rep0
        assert diff.ok
        rt.close()
        return {
            "days_simulated": days,
            "run_sec": round(run_sec, 3),
            "commands": audit["last_cmd_seq"],
            "events": audit["last_seq"],
            "commands_per_sec": round(audit["last_cmd_seq"] / max(0.001, run_sec), 1),
            "trades": metrics["total_trades"],
            "volume_lots": metrics["total_volume_lots"],
            "journal_sqlite_kib": round(db_bytes / 1024.0, 1),
            "replay_verify_sec": round(rep_sec, 3),
            "replay_cmds_per_sec": round(diff.commands_replayed / max(0.001, rep_sec), 1),
            "state_digest": audit["state_digest"],
        }


def main():
    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    report = {
        "machine": {
            "platform": platform.platform(),
            "machine": platform.machine(),
            "python": sys.version.split()[0],
        },
        "core_100k_clob": bench_core_100k(),
        "fba_clearing": bench_fba_scaling(),
        "e2e_market100_wal": bench_e2e_market100(days=2),
        "max_rss_raw": rss_kb,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
